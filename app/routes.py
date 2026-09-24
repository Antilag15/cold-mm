"""HTTP routes: pages + JSON API."""
from __future__ import annotations

import csv
import functools
import io
import json
import os
import queue
import re
import sqlite3
import time
from html import escape

import qrcode
from flask import (Blueprint, Response, current_app, jsonify, redirect,
                   render_template, request, send_file, session,
                   stream_with_context)

from . import bus, db, escrow, uploads
from .auth import (admin_required, current_user, login_required, public_user,
                   request_code, verify_code)
from .escrow import EscrowError
from .ltc import rates
from .ltc.chain import ChainError
from .ltc.tx import to_ltc

bp = Blueprint("main", __name__)


def cfg():
    return current_app.config["APP_CONFIG"]


def client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    return (forwarded.split(",")[0] or request.remote_addr or "").strip()


def body() -> dict:
    """The JSON request body as a dict. Anything else - no body, bad JSON, a
    bare list or string - reads as empty, so a handler can always .get()."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def text(data: dict, key: str, default: str = "") -> str:
    """A string field from a JSON body. JSON may carry a number or null where
    text belongs; handlers should never have to care."""
    value = data.get(key)
    return default if value is None else str(value)


def flag(data: dict, key: str, default: bool = False) -> bool:
    value = data.get(key, default)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def arg_int(name: str, default: int = 0, low: int | None = None,
            high: int | None = None) -> int:
    """A query string is user input like any other: a page=abc must answer
    'page 1', not a 500."""
    try:
        value = int(request.args.get(name, default) or default)
    except (TypeError, ValueError):
        value = default
    if low is not None:
        value = max(value, low)
    if high is not None:
        value = min(value, high)
    return value


def rating_of(row) -> float | None:
    return round(row["rating_sum"] / row["rating_count"], 2) if row["rating_count"] else None


# ---------------------------------------------------------------------------
# pages
# ---------------------------------------------------------------------------
@bp.get("/")
def index():
    if current_user():
        return redirect("/dashboard")
    return render_template("index.html")


@bp.get("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html",
                           user=public_user(current_user(), private=True))


@bp.get("/deal/<code>")
@login_required
def deal_page(code):
    deal = escrow.load(code)
    return render_template("deal.html", deal_code=deal["code"],
                           user=public_user(current_user(), private=True))


@bp.get("/admin")
@login_required
def admin_page():
    if not current_user()["is_admin"]:
        return redirect("/dashboard")
    return render_template("admin.html",
                           user=public_user(current_user(), private=True))


@bp.get("/tos")
def tos_page():
    return render_template("tos.html")


# ---------------------------------------------------------------------------
# auth API
# ---------------------------------------------------------------------------
@bp.post("/api/auth/request")
def api_auth_request():
    return jsonify(request_code(text(body(), "email"), client_ip()))


@bp.post("/api/auth/verify")
def api_auth_verify():
    data = body()
    return jsonify(verify_code(text(data, "email"), text(data, "code")))


@bp.post("/api/auth/logout")
def api_auth_logout():
    session.clear()
    return jsonify({"ok": True})


@bp.get("/api/me")
def api_me():
    user = current_user()
    if user is None:
        return jsonify({"user": None})
    return jsonify({"user": public_user(user, private=True)})


@bp.post("/api/me")
@login_required
def api_me_update():
    user = current_user()
    data = body()
    updates = {}

    if "username" in data:
        name = re.sub(r"[^A-Za-z0-9_.]", "", text(data, "username"))[:20].lower()
        if len(name) < 3:
            return jsonify({"error": "Username needs 3+ letters or digits."}), 400
        clash = db.query("SELECT id FROM users WHERE lower(username) = ? AND id != ?",
                         (name, user["id"]), one=True)
        if clash:
            return jsonify({"error": "That username is taken."}), 400
        updates["username"] = name

    for field in escrow.BACKUP_FIELDS:
        if field in data:
            updates[field] = text(data, field).strip()[:80]

    if updates:
        assignments = ", ".join(f"{k} = ?" for k in updates)
        try:
            db.execute(f"UPDATE users SET {assignments} WHERE id = ?",
                       (*updates.values(), user["id"]))
        except sqlite3.IntegrityError:
            # Someone claimed the name between the check above and now.
            return jsonify({"error": "That username is taken."}), 400
    return jsonify({"user": public_user(escrow.user_row(user["id"]), private=True)})


# ---------------------------------------------------------------------------
# deals API
# ---------------------------------------------------------------------------
@bp.get("/api/deals")
@login_required
def api_deals():
    """The dashboard list. One query with the two usernames joined in: looking
    each one up per row turned a page refresh into a few hundred round trips."""
    user = current_user()
    rows = db.query(
        "SELECT d.*, cu.username AS creator_name, pu.username AS partner_name "
        "FROM deals d "
        "LEFT JOIN users cu ON cu.id = d.creator_id "
        "LEFT JOIN users pu ON pu.id = d.partner_id "
        "WHERE (d.creator_id = ? OR d.partner_id = ? "
        "  OR (d.invite_user_id = ? AND d.partner_id IS NULL)) "
        "AND d.deleted_at IS NULL ORDER BY d.updated_at DESC LIMIT 100",
        (user["id"], user["id"], user["id"]))
    deals = []
    now = time.time()
    for row in rows:
        record = dict(row)
        # Pulled out first: expiring a ticket reloads the plain deal row, which
        # does not carry the joined names.
        names = {record["creator_id"]: record.pop("creator_name"),
                 record["partner_id"]: record.pop("partner_name")}
        deal = record
        if record["expires_at"] and record["expires_at"] <= now:
            deal = escrow.expire_stale(record)
        partner_id = escrow.other_party(deal, user["id"])
        invited = (user["id"] not in escrow.participants(deal)
                   and deal["invite_user_id"] == user["id"])
        deals.append({
            "code": deal["code"], "ticket": deal["ticket"],
            "status": deal["status"], "details": deal["details"][:140],
            "amount_usd": deal["amount_usd"],
            "role": escrow.role_of(deal, user["id"]),
            "partner": names.get(partner_id),
            "invited": invited,
            "invited_by": names.get(deal["creator_id"]) if invited else None,
            "updated_at": deal["updated_at"], "created_at": deal["created_at"],
        })
    return jsonify({"deals": deals})


@bp.get("/api/me/stats")
@login_required
def api_me_stats():
    return jsonify(escrow.profile_stats(current_user()["id"]))


@bp.post("/api/me/avatar")
@login_required
def api_me_avatar():
    file = request.files.get("photo")
    if file is None or not file.filename:
        return jsonify({"error": "Choose an image first."}), 400
    user = current_user()
    stored = uploads.store_avatar(file, user["id"], cfg())
    return jsonify(escrow.set_avatar(user, stored))


@bp.get("/api/users/<username>/avatar")
def api_user_avatar(username):
    """Public avatar by username; falls back to a generated initial tile."""
    handle = (username or "").strip().lstrip("@").lower()
    row = db.query("SELECT avatar, username FROM users WHERE lower(username) = ?",
                   (handle,), one=True)
    if row and row["avatar"]:
        path = uploads.avatar_path(row["avatar"], cfg())
        if os.path.exists(path):
            response = send_file(path, mimetype="image/jpeg", conditional=True)
            response.headers["Cache-Control"] = "public, max-age=300"
            return response
    name = row["username"] if row else (username or "?")
    return Response(_initial_tile(name), mimetype="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=600"})


@functools.lru_cache(maxsize=1024)
def _initial_tile(name: str) -> str:
    # The letter comes from the URL for unknown names, so it is escaped: this
    # is served as SVG from our own origin.
    letter = escape((name or "?")[:1].upper())
    hue = (sum(ord(c) for c in name.lower()) * 37) % 360
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128">'
            f'<rect width="128" height="128" rx="64" fill="hsl({hue} 70% 45%)"/>'
            f'<text x="50%" y="50%" dy=".35em" text-anchor="middle" fill="#fff" '
            f'font-family="Segoe UI,Arial" font-size="58" font-weight="700">'
            f'{letter}</text></svg>')


@bp.get("/api/users/lookup")
@login_required
def api_user_lookup():
    """Check a @username exists before inviting them."""
    row = escrow.find_user(request.args.get("q", ""))
    if row is None or row["banned"]:
        return jsonify({"found": False})
    return jsonify({"found": True, "username": row["username"],
                    "deals_done": row["deals_done"], "rating": rating_of(row)})


@bp.post("/api/deals")
@login_required
def api_create_deal():
    data = body()
    deal = escrow.create_deal(current_user(), text(data, "details"),
                              text(data, "invite_email"))
    return jsonify({"deal": {"code": deal["code"]},
                    "url": f"/deal/{deal['code']}"}), 201


def _viewable(deal: dict, user) -> bool:
    """Participants and moderators always; anyone signed in while the deal is
    still looking for a partner, so an invite link can be opened."""
    return (user["id"] in escrow.participants(deal) or bool(user["is_admin"])
            or deal["status"] == "awaiting_partner")


@bp.get("/api/deals/<code>")
@login_required
def api_deal(code):
    user = current_user()
    deal = escrow.load(code)
    if not _viewable(deal, user):
        return jsonify({"error": "You are not part of this deal."}), 403
    if deal["expires_at"] and deal["expires_at"] <= time.time():
        deal = escrow.expire_stale(deal)
    # Opening or refreshing the room never costs a chain lookup - only an
    # open scan window does, and only a button press opens one. `after` lets
    # the room ask for the events it has not seen instead of the whole
    # transcript on every poll.
    return jsonify(escrow.serialise(deal, user, after_id=arg_int("after", 0, low=0)))


@bp.post("/api/deals/<code>/message")
@login_required
def api_deal_message(code):
    """Accepts JSON {text} or multipart form (text + up to N files)."""
    deal = escrow.load(code)
    user = current_user()
    escrow.require_member(deal, user)

    if not (request.content_type or "").startswith("multipart/"):
        return jsonify(escrow.post_message(deal, user, text(body(), "text")))

    message = request.form.get("text", "")
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if len(files) > cfg().UPLOAD_MAX_FILES:
        return jsonify({"error": f"Attach at most {cfg().UPLOAD_MAX_FILES} "
                                 f"files per message."}), 400
    # Validate the text before anything touches the disk, so a rejected
    # message cannot leave orphan uploads behind.
    escrow.check_message(message, bool(files))

    stored: list[dict] = []
    try:
        for item in files:
            stored.append(uploads.store(item, deal["id"], cfg()))
    except Exception:
        # One bad file fails the whole message; do not keep the good ones
        # that were already written for it.
        for entry in stored:
            uploads.remove(uploads.path_for(
                {"deal_id": deal["id"], "stored_name": entry["stored_name"]}, cfg()))
        raise

    rows = [escrow.attach_file(deal, user, entry) for entry in stored]
    return jsonify(escrow.post_message(deal, user, message, rows))


@bp.get("/api/deals/<code>/files/<int:attachment_id>")
@login_required
def api_deal_file(code, attachment_id):
    deal = escrow.load(code)
    user = current_user()
    escrow.require_member(deal, user)          # admins pass, strangers do not
    row = escrow.load_attachment(deal, attachment_id)
    path = uploads.path_for(row, cfg())
    if not os.path.exists(path):
        return jsonify({"error": "That file is no longer on the server."}), 410
    inline = row["kind"] == "image"
    response = send_file(path, mimetype=row["mime"],
                         as_attachment=not inline,
                         download_name=row["filename"],
                         conditional=True)
    if inline:
        # safe_filename() limits names to [A-Za-z0-9._ -], so no quoting issue.
        response.headers["Content-Disposition"] = \
            f'inline; filename="{row["filename"]}"'
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@bp.get("/api/deals/<code>/stream")
@login_required
def api_deal_stream(code):
    """Server-sent events: push the deal room the moment anything changes."""
    if not cfg().SSE_ENABLED:
        return jsonify({"error": "Live updates are disabled."}), 404

    user = current_user()
    deal = escrow.load(code)
    if not _viewable(deal, user):
        return jsonify({"error": "You are not part of this deal."}), 403

    deal_id = deal["id"]
    deadline = time.time() + cfg().SSE_TIMEOUT_SECONDS

    def emit():
        channel = bus.subscribe(deal_id)
        try:
            yield "retry: 3000\n\n"
            yield "event: ready\ndata: {}\n\n"
            while time.time() < deadline:
                try:
                    payload = channel.get(timeout=20)
                except queue.Empty:
                    yield ": keepalive\n\n"        # keeps proxies from closing
                    continue
                yield f"event: change\ndata: {json.dumps(payload)}\n\n"
        finally:
            bus.unsubscribe(deal_id, channel)

    response = Response(stream_with_context(emit()), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache, no-transform"
    response.headers["X-Accel-Buffering"] = "no"
    # No "Connection: keep-alive" here: it is a hop-by-hop header, and a WSGI
    # server is entitled to refuse it - waitress, which deploy/ uses, raises
    # on it and every deal room's stream would fail with a 500.
    return response


# ---------------------------------------------------------------------------
# deal actions: one POST endpoint, dispatched by name
# ---------------------------------------------------------------------------
ACTIONS = {}


def action(name):
    def decorator(func):
        ACTIONS[name] = func
        return func
    return decorator


@action("deal.join")
def _act_join(deal, user, data):
    return escrow.join_deal(user, deal["code"])


@action("deal.invite")
def _act_invite(deal, user, data):
    handle = text(data, "who") or text(data, "username") or text(data, "email")
    return escrow.invite_partner(deal, user, handle)


@action("deal.cancel")
def _act_cancel(deal, user, data):
    return escrow.request_cancel(deal, user, text(data, "reason"))


@action("role.sending")
def _act_role_sending(deal, user, data):
    return escrow.pick_role(deal, user, "sending")


@action("role.receiving")
def _act_role_receiving(deal, user, data):
    return escrow.pick_role(deal, user, "receiving")


@action("role.reset")
def _act_role_reset(deal, user, data):
    return escrow.pick_role(deal, user, "reset")


@action("roles.correct")
def _act_roles_ok(deal, user, data):
    return escrow.confirm_roles(deal, user, True)


@action("roles.incorrect")
def _act_roles_no(deal, user, data):
    return escrow.confirm_roles(deal, user, False)


@action("tos.set")
def _act_tos_set(deal, user, data):
    return escrow.set_tos(deal, user, text(data, "text"))


@action("tos.skip")
def _act_tos_skip(deal, user, data):
    return escrow.skip_tos(deal, user)


@action("tos.accept")
def _act_tos_accept(deal, user, data):
    return escrow.accept_tos(deal, user, True)


@action("tos.reject")
def _act_tos_reject(deal, user, data):
    return escrow.accept_tos(deal, user, False)


@action("amount.propose")
def _act_amount(deal, user, data):
    return escrow.propose_amount(deal, user, data.get("amount"))


@action("amount.correct")
def _act_amount_ok(deal, user, data):
    return escrow.confirm_amount(deal, user, True)


@action("amount.incorrect")
def _act_amount_no(deal, user, data):
    return escrow.confirm_amount(deal, user, False)


@action("payment.scan")
def _act_scan(deal, user, data):
    """Open a 2-minute scan window - the only thing that reads the chain."""
    return escrow.start_scan(deal, user)


@action("release.request")
def _act_release(deal, user, data):
    return escrow.request_release(deal, user)


@action("release.back")
def _act_release_back(deal, user, data):
    return escrow.cancel_release(deal, user)


@action("release.final")
def _act_release_final(deal, user, data):
    return escrow.final_release(deal, user)


@action("cancel.approve")
def _act_cancel_approve(deal, user, data):
    return escrow.request_cancel(deal, user, text(data, "reason", "agreed"))


@action("cancel.withdraw")
def _act_cancel_withdraw(deal, user, data):
    return escrow.withdraw_cancel(deal, user)


@action("payout.address")
def _act_payout_address(deal, user, data):
    escrow.check_payout_address(deal, user, text(data, "address"))
    return escrow.load(deal["id"])


@action("payout.confirm")
def _act_payout_confirm(deal, user, data):
    return escrow.confirm_payout(deal, user)


@action("dispute.open")
def _act_dispute(deal, user, data):
    return escrow.open_dispute(deal, user, text(data, "reason"))


@action("rate")
def _act_rate(deal, user, data):
    escrow.rate_deal(deal, user, data.get("stars"), text(data, "comment"))
    return escrow.load(deal["id"])


@action("backup.set")
def _act_backup(deal, user, data):
    field = text(data, "field")
    escrow.set_backup(user, field, text(data, "value"))
    escrow.event(deal["id"], "backup.added",
                 {"user": user["username"], "field": field}, user["id"])
    return escrow.load(deal["id"])


@action("admin.release")
def _act_admin_release(deal, user, data):
    return escrow.admin_resolve(deal, user, "release", text(data, "address"))


@action("admin.refund")
def _act_admin_refund(deal, user, data):
    return escrow.admin_resolve(deal, user, "refund", text(data, "address"))


@action("dev.fund")
def _act_dev_fund(deal, user, data):
    if not cfg().DEV_MODE or cfg().CHAIN_PROVIDER != "mock":
        raise EscrowError("Simulation is only available in mock mode.", 403)
    escrow.require_member(deal, user)
    if not deal["deposit_address"]:
        raise EscrowError("No invoice has been issued yet.")
    try:
        amount = int(data.get("litoshi") or deal["amount_litoshi"] or 0)
    except (TypeError, ValueError):
        raise EscrowError("litoshi must be a whole number.") from None
    if amount <= 0:
        raise EscrowError("Nothing to simulate: the amount is zero.")
    current_app.config["CHAIN"].credit(deal["deposit_address"], amount)
    escrow.event(deal["id"], "dev.simulated",
                 {"amount_ltc": to_ltc(amount)}, user["id"])
    return escrow.poll_funding(escrow.load(deal["id"]), force=True)


@bp.post("/api/deals/<code>/action")
@login_required
def api_deal_action(code):
    data = body()
    name = text(data, "action")
    handler = ACTIONS.get(name)
    if handler is None:
        return jsonify({"error": f"Unknown action {name!r}."}), 400

    user = current_user()
    deal_id = escrow.load(code)["id"]
    # One action at a time per deal, working from the row as it is once the
    # lock is held - never from a snapshot taken before another action landed.
    with escrow.deal_lock(deal_id):
        deal = escrow.load(deal_id)
        if name != "deal.join":
            escrow.require_member(deal, user)
        result = handler(deal, user, data)

    if isinstance(result, dict) and "code" in result and "status" in result:
        # The room tells us the last event it has, so the reply carries only
        # what the action actually produced.
        try:
            after = max(int(data.get("after") or 0), 0)
        except (TypeError, ValueError):
            after = 0
        return jsonify(escrow.serialise(result, current_user(), after_id=after))
    return jsonify(result if isinstance(result, dict) else {"ok": True})


# ---------------------------------------------------------------------------
# misc API
# ---------------------------------------------------------------------------
@bp.get("/api/price")
def api_price():
    price = rates.get_price(cfg().LTC_PRICE_FALLBACK)
    return jsonify({"usd": round(price["price"], 2), "source": price["source"],
                    "stale": price["stale"]})


@bp.get("/api/stats")
def api_stats():
    row = db.query(
        "SELECT COUNT(*) AS deals, COALESCE(SUM(amount_usd),0) AS volume "
        "FROM deals WHERE status IN ('completed','refunded') "
        "AND deleted_at IS NULL", one=True)
    users = db.query("SELECT COUNT(*) AS n FROM users", one=True)["n"]
    return jsonify({"deals": row["deals"], "volume_usd": round(row["volume"], 2),
                    "users": users, "network": cfg().NETWORK,
                    "provider": cfg().CHAIN_PROVIDER})


@functools.lru_cache(maxsize=256)
def _qr_png(data: str) -> bytes:
    """A deal's payment URI never changes, and the invoice card is redrawn on
    every refresh - render each one once."""
    buffer = io.BytesIO()
    qrcode.make(data).save(buffer, format="PNG")
    return buffer.getvalue()


@bp.get("/api/qr")
def api_qr():
    data = request.args.get("data", "")[:512]
    if not data:
        return jsonify({"error": "Nothing to encode."}), 400
    response = send_file(io.BytesIO(_qr_png(data)), mimetype="image/png")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


# ---------------------------------------------------------------------------
# moderation
# ---------------------------------------------------------------------------
# Deal rows for the admin lists with both parties' names joined in, instead of
# one username query per name per row.
ADMIN_DEAL_SQL = """
    SELECT d.*, s.username AS sender_name, r.username AS receiver_name
    FROM deals d
    LEFT JOIN users s ON s.id = d.sender_id
    LEFT JOIN users r ON r.id = d.receiver_id
"""


@bp.get("/api/admin/deals")
@admin_required
def api_admin_deals():
    status = request.args.get("status", "")
    archived = request.args.get("archived") == "1"
    where = ["d.deleted_at IS NOT NULL" if archived else "d.deleted_at IS NULL"]
    args: list = []
    if status:
        where.append("d.status = ?")
        args.append(status)
    rows = db.query(f"{ADMIN_DEAL_SQL} WHERE {' AND '.join(where)} "
                    "ORDER BY d.updated_at DESC LIMIT 200", tuple(args))
    return jsonify({"deals": [{
        "code": r["code"], "status": r["status"],
        "amount_usd": r["amount_usd"],
        "funded_ltc": to_ltc(r["funded_litoshi"]) if r["funded_litoshi"] else None,
        "sender": r["sender_name"],
        "receiver": r["receiver_name"],
        "dispute_reason": r["dispute_reason"],
        "deposit_address": r["deposit_address"],
        "updated_at": r["updated_at"],
        "archived": bool(r["deleted_at"]),
    } for r in rows]})


@bp.get("/api/admin/wallet")
@admin_required
def api_admin_wallet():
    info = current_app.config["WALLET"].describe()
    info.update({"provider": cfg().CHAIN_PROVIDER,
                 "required_confirmations": cfg().REQUIRED_CONFIRMATIONS,
                 "fee_rate": cfg().FEE_RATE,
                 "platform_fee_percent": cfg().PLATFORM_FEE_PERCENT,
                 "keys_exposed": cfg().WALLET_EXPOSE_KEYS})
    return jsonify(info)


@bp.get("/api/admin/wallet/addresses")
@admin_required
def api_admin_addresses():
    return jsonify({"addresses": escrow.wallet_addresses(current_user()),
                    "keys_exposed": cfg().WALLET_EXPOSE_KEYS,
                    "network": cfg().NETWORK})


@bp.post("/api/admin/wallet/key")
@admin_required
def api_admin_reveal_key():
    """Reveal one private key. Off unless WALLET_EXPOSE_KEYS is set."""
    result = escrow.reveal_private_key(current_user(), body().get("index"),
                                       client_ip())
    response = jsonify(result)
    # Belt and braces: never let a key sit in a cache or a proxy.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    return response


@bp.get("/api/admin/wallet/balance/<int:index>")
@admin_required
def api_admin_address_balance(index):
    """On-demand balance for one derived address (no automatic polling)."""
    address = current_app.config["WALLET"].address(index)   # WalletError -> 400
    try:
        info = current_app.config["CHAIN"].get_address(address)
    except ChainError as exc:
        return jsonify({"error": f"Could not reach the chain: {exc}"}), 502
    return jsonify({"index": index, "address": address,
                    "balance_ltc": to_ltc(info["balance"]),
                    "balance_litoshi": info["balance"],
                    "utxos": len(info["utxos"])})


def _party_summaries(user_ids) -> dict:
    """Moderator-facing summaries for several accounts in one query."""
    return {uid: {
        "id": row["id"], "username": row["username"], "email": row["email"],
        "deals_done": row["deals_done"], "volume_usd": round(row["volume_usd"], 2),
        "rating": rating_of(row),
        "banned": bool(row["banned"]),
        "joined": row["created_at"],
    } for uid, row in escrow.user_rows(user_ids).items()}


@bp.get("/api/admin/disputes")
@admin_required
def api_admin_disputes():
    """Open cases, worst first: most money held, then longest waiting."""
    rows = db.query(
        "SELECT d.*, "
        "  (SELECT COUNT(*) FROM mod_notes n WHERE n.deal_id = d.id) AS note_count, "
        "  (SELECT COUNT(*) FROM attachments a WHERE a.deal_id = d.id) AS file_count "
        "FROM deals d WHERE d.status IN ('disputed','cancel_requested') "
        "AND d.deleted_at IS NULL ORDER BY d.funded_litoshi DESC, d.updated_at ASC "
        "LIMIT 200")
    parties = _party_summaries({r["sender_id"] for r in rows}
                               | {r["receiver_id"] for r in rows})
    now = time.time()
    return jsonify({"disputes": [{
        "code": r["code"], "status": r["status"],
        "amount_usd": r["amount_usd"],
        "held_ltc": to_ltc(r["funded_litoshi"]) if r["funded_litoshi"] else None,
        "reason": r["dispute_reason"],
        "details": r["details"][:160],
        "opened_ago": now - r["updated_at"],
        "sender": parties.get(r["sender_id"]),
        "receiver": parties.get(r["receiver_id"]),
        "notes": r["note_count"],
        "evidence": r["file_count"],
    } for r in rows]})


@bp.get("/api/admin/deals/<code>/balance")
@admin_required
def api_admin_balance(code):
    """Manual, explicit chain lookup. Nothing else queries the chain for you."""
    return jsonify(escrow.check_balance(escrow.load(code), current_user()))


@bp.delete("/api/admin/deals/<code>")
@admin_required
def api_admin_delete_deal(code):
    """Archive (reversible) or purge (permanent) one deal."""
    data = body()
    deal_id = escrow.load(code)["id"]
    with escrow.deal_lock(deal_id):
        result = escrow.delete_deal(
            escrow.load(deal_id), current_user(),
            purge=flag(data, "purge"),
            reason=text(data, "reason"),
            check_chain=flag(data, "check_chain"),
            force=flag(data, "force"))
    if result.get("mode") == "purged":
        escrow.reset_index_counter()
    return jsonify(result)


@bp.post("/api/admin/deals/<code>/restore")
@admin_required
def api_admin_restore_deal(code):
    return jsonify(escrow.restore_deal(escrow.load(code), current_user()))


@bp.post("/api/admin/deals/cleanup")
@admin_required
def api_admin_cleanup():
    """Bulk delete. Defaults to a dry run so you always see it first."""
    data = body()
    return jsonify(escrow.cleanup_deals(
        current_user(),
        statuses=data.get("statuses") or [],
        purge=flag(data, "purge"),
        dry_run=flag(data, "dry_run", True),
        check_chain=flag(data, "check_chain"),
        reason=text(data, "reason"),
        force=flag(data, "force")))


@bp.get("/api/admin/deals/<code>/case")
@admin_required
def api_admin_case(code):
    deal = escrow.load(code)
    files = escrow.deal_attachments(deal["id"])
    audit = db.query(
        "SELECT a.action, a.detail, a.created_at, u.username AS moderator "
        "FROM audit_log a LEFT JOIN users u ON u.id = a.admin_id "
        "WHERE a.target_type = 'deal' AND a.target_id = ? "
        "ORDER BY a.id DESC LIMIT 50", (deal["code"],))
    people = escrow.user_rows({f["user_id"] for f in files})
    parties = _party_summaries({deal["sender_id"], deal["receiver_id"]})
    return jsonify({
        "deal": escrow.serialise(deal, current_user()),
        "notes": escrow.notes_for(deal["id"]),
        "attachments": [{
            "id": f["id"], "filename": f["filename"], "kind": f["kind"],
            "size": f["size"], "created_at": f["created_at"],
            "by": people[f["user_id"]]["username"] if f["user_id"] in people
                  else "unknown",
            "url": f"/api/deals/{deal['code']}/files/{f['id']}",
        } for f in files],
        "sender": parties.get(deal["sender_id"]),
        "receiver": parties.get(deal["receiver_id"]),
        "audit": [{"action": r["action"], "detail": r["detail"],
                   "moderator": r["moderator"] or "unknown",
                   "created_at": r["created_at"]} for r in audit],
    })


@bp.post("/api/admin/deals/<code>/notes")
@admin_required
def api_admin_add_note(code):
    deal = escrow.load(code)
    escrow.add_note(deal, current_user(), text(body(), "note"))
    return jsonify({"notes": escrow.notes_for(deal["id"])})


@bp.get("/api/admin/users")
@admin_required
def api_admin_users():
    term = (request.args.get("q") or "").strip()
    open_statuses = db.placeholders(escrow.OPEN_STATUSES)
    sql = ("SELECT u.*, (SELECT COUNT(*) FROM deals d "
           "  WHERE (d.creator_id = u.id OR d.partner_id = u.id) "
           f"  AND d.status IN ({open_statuses})) AS open_deals "
           "FROM users u")
    args: list = list(escrow.OPEN_STATUSES)
    if term:
        sql += " WHERE u.username LIKE ? OR u.email LIKE ?"
        args += [f"%{term}%", f"%{term}%"]
    rows = db.query(sql + " ORDER BY u.id DESC LIMIT 200", tuple(args))
    return jsonify({"users": [{
        "id": r["id"], "username": r["username"], "email": r["email"],
        "deals_done": r["deals_done"], "volume_usd": round(r["volume_usd"], 2),
        "rating": rating_of(r),
        "banned": bool(r["banned"]),
        "joined": r["created_at"],
        "banned_reason": r["banned_reason"],
        "open_deals": r["open_deals"],
        "is_admin": bool(r["is_admin"]),
    } for r in rows]})


@bp.post("/api/admin/users/<int:user_id>/ban")
@admin_required
def api_admin_ban(user_id):
    data = body()
    return jsonify(escrow.set_banned(current_user(), user_id,
                                     flag(data, "banned", True),
                                     text(data, "reason")))


@bp.delete("/api/admin/users/<int:user_id>")
@admin_required
def api_admin_delete_user(user_id):
    return jsonify(escrow.delete_user(current_user(), user_id,
                                      text(body(), "reason")))


@bp.post("/api/admin/users/cleanup")
@admin_required
def api_admin_cleanup_users():
    """Bulk-remove accounts with no deals. Dry run unless told otherwise."""
    data = body()
    return jsonify(escrow.cleanup_users(
        current_user(),
        dry_run=flag(data, "dry_run", True),
        pattern=text(data, "pattern").strip()[:60],
        reason=text(data, "reason")))


@bp.get("/api/admin/audit")
@admin_required
def api_admin_audit():
    rows = db.query(
        "SELECT a.*, u.username AS moderator FROM audit_log a "
        "LEFT JOIN users u ON u.id = a.admin_id ORDER BY a.id DESC LIMIT 200")
    return jsonify({"audit": [{
        "id": r["id"], "action": r["action"], "target_type": r["target_type"],
        "target_id": r["target_id"], "detail": r["detail"],
        "moderator": (r["moderator"] or "unknown") if r["admin_id"] else "system",
        "created_at": r["created_at"]} for r in rows]})


# ---------------------------------------------------------------------------
# database browser
# ---------------------------------------------------------------------------
BROWSE_TABLES = {
    "deals": {
        "sql": """SELECT d.code, d.status, d.details, d.amount_usd,
                         d.funded_litoshi, d.deposit_address, d.payout_txid,
                         cu.username AS creator, pu.username AS partner,
                         d.created_at, d.updated_at
                  FROM deals d
                  LEFT JOIN users cu ON cu.id = d.creator_id
                  LEFT JOIN users pu ON pu.id = d.partner_id
                  WHERE d.deleted_at IS NULL""",
        "search": ["d.code", "d.details", "cu.username", "pu.username", "d.status"],
        "order": "d.id DESC",
        "has_where": True,
    },
    "users": {
        "sql": """SELECT id, username, email, deals_done, volume_usd,
                         rating_sum, rating_count, banned, is_admin, created_at
                  FROM users""",
        "search": ["username", "email"],
        "order": "id DESC",
    },
    "messages": {
        "sql": """SELECT e.id, d.code AS deal, u.username AS author,
                         json_extract(e.body, '$.text') AS text,
                         json_extract(e.body, '$.staff') AS staff,
                         e.created_at
                  FROM events e
                  JOIN deals d ON d.id = e.deal_id
                  LEFT JOIN users u ON u.id = e.user_id
                  WHERE e.kind = 'chat'""",
        "search": ["json_extract(e.body, '$.text')", "u.username", "d.code"],
        "order": "e.id DESC",
        "has_where": True,
    },
    "payouts": {
        "sql": """SELECT d.code, d.action, d.amount_usd, d.payout_litoshi,
                         d.platform_fee, d.network_fee, d.payout_address,
                         d.payout_txid, d.closed_at
                  FROM deals d WHERE d.payout_txid != ''""",
        "search": ["d.code", "d.payout_address", "d.payout_txid"],
        "order": "d.closed_at DESC",
        "has_where": True,
    },
    "audit_log": {
        "sql": """SELECT a.id, u.username AS moderator, a.action, a.target_type,
                         a.target_id, a.detail, a.created_at
                  FROM audit_log a LEFT JOIN users u ON u.id = a.admin_id""",
        "search": ["a.action", "a.target_id", "a.detail", "u.username"],
        "order": "a.id DESC",
    },
}


def _browse(table: str, term: str, limit: int, offset: int):
    spec = BROWSE_TABLES[table]
    sql = spec["sql"]
    args: list = []
    if term:
        clause = " OR ".join(f"{col} LIKE ?" for col in spec["search"])
        joiner = " AND (" if spec.get("has_where") else " WHERE ("
        sql += joiner + clause + ")"
        args = [f"%{term}%"] * len(spec["search"])
    total = db.query(f"SELECT COUNT(*) AS n FROM ({sql})", tuple(args), one=True)["n"]
    rows = db.query(f"{sql} ORDER BY {spec['order']} LIMIT ? OFFSET ?",
                    (*args, limit, offset))
    return [dict(r) for r in rows], total


@bp.get("/api/admin/db/<table>")
@admin_required
def api_admin_browse(table):
    if table not in BROWSE_TABLES:
        return jsonify({"error": "Unknown table."}), 404
    term = (request.args.get("q") or "").strip()[:120]
    page = arg_int("page", 1, low=1)
    per_page = arg_int("per_page", 40, low=1, high=200)
    rows, total = _browse(table, term, per_page, (page - 1) * per_page)

    # Searching private chat is a real power - leave a trail when it is used.
    if table == "messages" and term:
        escrow.audit(current_user(), "db.search_messages", "table", table,
                     f"query={term!r}", client_ip())

    return jsonify({
        "table": table, "rows": rows, "total": total, "page": page,
        "pages": max((total + per_page - 1) // per_page, 1),
        "columns": list(rows[0].keys()) if rows else [],
    })


@bp.get("/api/admin/db/<table>/export.csv")
@admin_required
def api_admin_export(table):
    if table not in BROWSE_TABLES:
        return jsonify({"error": "Unknown table."}), 404
    term = (request.args.get("q") or "").strip()[:120]
    rows, _ = _browse(table, term, 5000, 0)
    buffer = io.StringIO()
    if rows:
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    escrow.audit(current_user(), "db.export", "table", table,
                 f"{len(rows)} rows", client_ip())
    data = io.BytesIO(buffer.getvalue().encode("utf-8-sig"))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return send_file(data, mimetype="text/csv", as_attachment=True,
                     download_name=f"{table}-{stamp}.csv")


@bp.get("/api/admin/db/backup")
@admin_required
def api_admin_backup():
    """Consistent snapshot of the live database, safe to take while running."""
    directory = os.path.join(cfg().DATA_DIR, "backups")
    os.makedirs(directory, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(directory, f"automm-{stamp}.sqlite3")

    try:
        destination = sqlite3.connect(path)
        try:
            db.get().backup(destination)
        finally:
            destination.close()
    except sqlite3.Error as exc:
        # Half a database is worse than none: do not leave it lying in the
        # backups folder looking like a good one.
        uploads.remove(path)
        return jsonify({"error": f"The snapshot failed: {exc}"}), 500

    escrow.audit(current_user(), "db.backup", "file", os.path.basename(path),
                 "", client_ip())
    return send_file(path, mimetype="application/x-sqlite3", as_attachment=True,
                     download_name=f"automm-{stamp}.sqlite3")


@bp.get("/healthz")
def healthz():
    return jsonify({"ok": True, "time": time.time(),
                    "network": cfg().NETWORK, "provider": cfg().CHAIN_PROVIDER})
