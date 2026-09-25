"""Deal API: list, create, read, act, chat, files, live stream."""
from __future__ import annotations

import json
import os
import queue
import time

from flask import Blueprint, Response, jsonify, request, send_file, stream_with_context

from .. import db, log, models, runtime, uploads
from ..errors import Forbidden, NotFound, Unavailable, ValidationError
from ..security import limit
from ..services import bus, deals, funding, moderation, payouts, serialise
from ..services.auth import current_user, login_required
from ..security import client_ip
from .helpers import arg_int, body, is_member, text, viewable_deal

bp = Blueprint("api_deals", __name__)


@bp.get("/api/deals")
@login_required
@limit("read")
def list_deals():
    """The dashboard list: one query, both usernames joined in."""
    user = current_user()
    rows = db.query(
        "SELECT d.*, cu.username AS creator_name, pu.username AS partner_name FROM deals d "
        "LEFT JOIN users cu ON cu.id = d.creator_id LEFT JOIN users pu ON pu.id = d.partner_id "
        "WHERE (d.creator_id = ? OR d.partner_id = ? "
        "       OR (d.invite_user_id = ? AND d.partner_id IS NULL AND d.status = 'awaiting_partner')) "
        "AND d.deleted_at IS NULL ORDER BY d.updated_at DESC LIMIT 200",
        (user["id"], user["id"], user["id"]))
    items = []
    for row in rows:
        record = dict(row)
        names = {record["creator_id"]: record.pop("creator_name"),
                 record["partner_id"]: record.pop("partner_name")}
        items.append(serialise.list_item(record, user, names))
    return jsonify({"deals": items})


@bp.post("/api/deals")
@login_required
@limit("deal_create")
def create_deal():
    data = body()
    deal = deals.create(current_user(), text(data, "details", max_len=2100),
                        text(data, "invite", text(data, "invite_email"), max_len=200),
                        text(data, "asset", max_len=40))
    return jsonify({"deal": {"code": deal["code"]}, "url": f"/deal/{deal['code']}"}), 201


@bp.get("/api/deals/<code>")
@login_required
@limit("read")
def get_deal(code):
    user = current_user()
    deal, full = viewable_deal(code, user)
    if not full:
        return jsonify(serialise.preview(deal, user))
    return jsonify(serialise.deal_payload(deal, user, after_id=arg_int("after", 0, low=0)))


# ------------------------------------------------------------------ actions --
ACTIONS = {}


def action(name, *, members_only: bool = True):
    def decorator(func):
        ACTIONS[name] = (func, members_only)
        return func
    return decorator


@action("deal.join", members_only=False)
def _join(deal, user, data):
    return deals.join(deal["id"], user)


@action("deal.invite")
def _invite(deal, user, data):
    handle = text(data, "who") or text(data, "username") or text(data, "email")
    return deals.invite(deal["id"], user, handle[:200])


@action("asset.set")
def _asset(deal, user, data):
    return deals.set_asset(deal["id"], user, text(data, "asset", max_len=40))


@action("deal.cancel")
def _cancel(deal, user, data):
    return deals.request_cancel(deal["id"], user, text(data, "reason", max_len=400))


@action("role.sending")
def _role_sending(deal, user, data):
    return deals.pick_role(deal["id"], user, "sending")


@action("role.receiving")
def _role_receiving(deal, user, data):
    return deals.pick_role(deal["id"], user, "receiving")


@action("role.reset")
def _role_reset(deal, user, data):
    return deals.pick_role(deal["id"], user, "reset")


@action("roles.correct")
def _roles_ok(deal, user, data):
    return deals.confirm_roles(deal["id"], user, True)


@action("roles.incorrect")
def _roles_no(deal, user, data):
    return deals.confirm_roles(deal["id"], user, False)


@action("tos.set")
def _tos_set(deal, user, data):
    return deals.set_tos(deal["id"], user, text(data, "text", max_len=4100))


@action("tos.skip")
def _tos_skip(deal, user, data):
    return deals.skip_tos(deal["id"], user)


@action("tos.accept")
def _tos_accept(deal, user, data):
    return deals.accept_tos(deal["id"], user, True)


@action("tos.reject")
def _tos_reject(deal, user, data):
    return deals.accept_tos(deal["id"], user, False)


@action("amount.propose")
def _amount(deal, user, data):
    value = data.get("amount")
    if isinstance(value, (dict, list, bool)):
        raise ValidationError("Enter the amount in USD, for example 100.50")
    return deals.propose_amount(deal["id"], user, value)


@action("amount.correct")
def _amount_ok(deal, user, data):
    return deals.confirm_amount(deal["id"], user, True)


@action("amount.incorrect")
def _amount_no(deal, user, data):
    return deals.confirm_amount(deal["id"], user, False)


@action("payment.scan")
def _check_now(deal, user, data):
    return funding.check_now(deal["id"], user)


@action("release.request")
def _release(deal, user, data):
    return payouts.request_release(deal["id"], user)


@action("release.back")
def _release_back(deal, user, data):
    return payouts.cancel_release(deal["id"], user)


@action("release.final")
def _release_final(deal, user, data):
    return payouts.final_release(deal["id"], user, text(data, "excess", max_len=20),
                                 text(data, "excess_address", max_len=120))


@action("cancel.approve")
def _cancel_approve(deal, user, data):
    return deals.request_cancel(deal["id"], user, text(data, "reason", "agreed", max_len=400))


@action("cancel.withdraw")
def _cancel_withdraw(deal, user, data):
    return deals.withdraw_cancel(deal["id"], user)


@action("payout.address")
def _payout_address(deal, user, data):
    return payouts.submit_address(deal["id"], user, text(data, "address", max_len=120))


@action("payout.confirm")
def _payout_confirm(deal, user, data):
    return payouts.confirm(deal["id"], user)


@action("dispute.open")
def _dispute(deal, user, data):
    return deals.open_dispute(deal["id"], user, text(data, "reason", max_len=1000))


@action("rate")
def _rate(deal, user, data):
    return deals.rate(deal["id"], user, data.get("stars"), text(data, "comment", max_len=500))


@action("admin.release")
def _admin_release(deal, user, data):
    return moderation.resolve(deal["id"], user, "release", text(data, "address", max_len=120),
                              client_ip())


@action("admin.refund")
def _admin_refund(deal, user, data):
    return moderation.resolve(deal["id"], user, "refund", text(data, "address", max_len=120),
                              client_ip())


@action("admin.dismiss")
def _admin_dismiss(deal, user, data):
    return moderation.dismiss_dispute(deal["id"], user, text(data, "reason", max_len=300),
                                      client_ip())


@action("dev.fund")
def _dev_fund(deal, user, data):
    if not runtime.config.DEV_MODE:
        raise Forbidden("Simulation is only available with the mock chains.")
    if not deal["deposit_address"]:
        raise ValidationError("No invoice has been issued yet.")
    asset = runtime.config.asset(deal["asset"])
    raw = data.get("amount")
    if raw not in (None, ""):
        from ..domain.amounts import to_units
        units = to_units(raw, asset.decimals)
    else:
        units = int(deal["amount_units"] or 0)
    if units <= 0:
        raise ValidationError("Nothing to simulate: the amount is zero.")
    adapter = runtime.chains.adapter(deal["asset"], allow_disabled=True)
    adapter.simulate_deposit(deal["deposit_address"], units)
    with db.transaction():
        models.event(deal["id"], "dev.simulated", {
            "amount": asset.fmt(units), "units": str(units),
            "symbol": asset.symbol}, user["id"])
    funding.schedule_now(deal["id"])
    return models.deal_by_id(deal["id"])


@bp.post("/api/deals/<code>/action")
@login_required
@limit("deal_action")
def deal_action(code):
    data = body()
    name = text(data, "action", max_len=40)
    entry = ACTIONS.get(name)
    if entry is None:
        raise ValidationError("Unknown action.")
    handler, members_only = entry
    user = current_user()
    deal = models.deal_by_code(code)
    if members_only and not is_member(deal, user):
        raise Forbidden("You are not part of this deal.")
    with log.context(deal=deal["code"], action=name):
        result = handler(deal, user, data)
    fresh = models.deal_by_id(deal["id"]) if isinstance(result, dict) else deal
    try:
        after = max(int(data.get("after") or 0), 0)
    except (TypeError, ValueError):
        after = 0
    if not is_member(fresh, user):
        return jsonify(serialise.preview(fresh, user))
    return jsonify(serialise.deal_payload(fresh, user, after_id=after))


# --------------------------------------------------------------------- chat --
@bp.post("/api/deals/<code>/message")
@login_required
@limit("message")
def post_message(code):
    """JSON {text} or multipart (text + up to UPLOAD_MAX_FILES files)."""
    user = current_user()
    deal = models.deal_by_code(code)
    if not is_member(deal, user):
        raise Forbidden("You are not part of this deal.")
    if not (request.content_type or "").startswith("multipart/"):
        return jsonify(deals.post_message(deal["id"], user, text(body(), "text", max_len=2000)))

    message = (request.form.get("text") or "")[:2000]
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if len(files) > runtime.config.UPLOAD_MAX_FILES:
        raise ValidationError(f"Attach at most {runtime.config.UPLOAD_MAX_FILES} files per message.")
    deals.check_message(message, bool(files))
    stored: list[dict] = []
    try:
        for item in files:
            stored.append(uploads.store(item, deal["id"], runtime.config))
        return jsonify(deals.post_message(deal["id"], user, message, stored))
    except Exception:
        # One bad file fails the whole message; keep none of its files.
        for entry in stored:
            uploads.remove(uploads.path_for({"deal_id": deal["id"],
                                             "stored_name": entry["stored_name"]}, runtime.config))
        raise


@bp.get("/api/deals/<code>/files/<int:attachment_id>")
@login_required
@limit("read")
def get_file(code, attachment_id):
    user = current_user()
    deal = models.deal_by_code(code)
    if not is_member(deal, user):
        raise Forbidden("You are not part of this deal.")
    row = db.query("SELECT * FROM attachments WHERE id = ? AND deal_id = ?",
                   (attachment_id, deal["id"]), one=True)
    if row is None:
        raise NotFound("File not found.")
    path = uploads.path_for(row, runtime.config)
    if not os.path.exists(path):
        return jsonify({"error": "That file is no longer on the server.", "code": "gone"}), 410
    inline = row["kind"] == "image"
    response = send_file(path, mimetype=row["mime"], as_attachment=not inline,
                         download_name=row["filename"], conditional=True)
    if inline:
        # safe_filename() limits names to [A-Za-z0-9._ -]
        response.headers["Content-Disposition"] = f'inline; filename="{row["filename"]}"'
    response.headers["Cache-Control"] = "private, max-age=3600"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


# ------------------------------------------------------------------ stream --
@bp.get("/api/deals/<code>/stream")
@login_required
def stream(code):
    """Server-sent events: a nudge whenever the deal changes. The browser
    then fetches what it has not seen. Bounded per user and overall."""
    config = runtime.config
    if not config.SSE_ENABLED:
        raise NotFound("Live updates are disabled.")
    user = current_user()
    deal, full = viewable_deal(code, user)
    deal_id, user_id = deal["id"], user["id"]
    try:
        channel = bus.subscribe(deal_id, user_id, config.SSE_MAX_STREAMS, config.SSE_MAX_PER_USER)
    except bus.TooManyStreams:
        raise Unavailable("Live updates are busy; this page will refresh itself instead.") from None
    deadline = time.time() + config.SSE_TIMEOUT_SECONDS

    def emit():
        try:
            yield "retry: 4000\n\n"
            yield "event: ready\ndata: {}\n\n"
            while time.time() < deadline:
                try:
                    payload = channel.get(timeout=20)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                yield f"event: change\ndata: {json.dumps(payload)}\n\n"
        finally:
            bus.unsubscribe(deal_id, user_id, channel)
            db.close_thread_connection()

    response = Response(stream_with_context(emit()), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache, no-transform"
    response.headers["X-Accel-Buffering"] = "no"
    return response
