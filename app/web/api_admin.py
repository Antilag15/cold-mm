"""Moderator API. Every route is behind admin_required (a server-side role
check), rate limited, and every action that changes something is audited."""
from __future__ import annotations

import csv
import io
import os
import sqlite3
import time

from flask import Blueprint, jsonify, send_file

from .. import db, models, runtime, uploads
from ..domain import states
from ..errors import NotFound
from ..security import client_ip, limit
from ..services import moderation, serialise
from ..services.auth import admin_required, current_user
from ..services.users import completed_counts
from .helpers import arg_int, arg_str, body, flag, text

bp = Blueprint("api_admin", __name__)
BACKUPS_KEPT = 10


def _rating(row):
    return round(row["rating_sum"] / row["rating_count"], 2) if row["rating_count"] else None


def _parties(user_ids) -> dict:
    rows = models.users_by_ids(user_ids)
    done = completed_counts(rows)
    return {uid: {"id": r["id"], "username": r["username"], "email": r["email"],
                  "deals_done": done.get(uid, 0), "rating": _rating(r),
                  "banned": bool(r["banned"]), "joined": r["created_at"],
                  "last_seen": r["last_seen_at"]} for uid, r in rows.items()}


# ---------------------------------------------------------------- dashboard --
@bp.get("/api/admin/overview")
@admin_required
@limit("admin")
def overview():
    from ..services import overview as stats
    return jsonify(stats.platform(fresh=arg_str("fresh") == "1"))


@bp.get("/api/admin/gas")
@admin_required
@limit("admin_chain")
def gas():
    from ..services import overview as stats
    return jsonify({"wallets": stats.gas_wallets()})


# -------------------------------------------------------------------- deals --
ADMIN_DEAL_SQL = """
    SELECT d.*, s.username AS sender_name, r.username AS receiver_name
    FROM deals d LEFT JOIN users s ON s.id = d.sender_id LEFT JOIN users r ON r.id = d.receiver_id
"""


def _deal_row(r) -> dict:
    asset = runtime.config.asset(r["asset"])
    fmt = (lambda u: serialise._fmt(asset, u))
    return {"code": r["code"], "status": r["status"], "asset": r["asset"],
            "asset_label": asset.label if asset else r["asset"],
            "symbol": asset.symbol if asset else "",
            "amount_usd": f"{r['amount_usd_cents'] / 100:.2f}" if r["amount_usd_cents"] else None,
            "amount": fmt(r["amount_units"]), "received": fmt(r["received_units"]),
            "funded_ltc": fmt(r["funded_units"]),
            "sender": r["sender_name"], "receiver": r["receiver_name"],
            "dispute_reason": r["dispute_reason"], "deposit_address": r["deposit_address"],
            "updated_at": r["updated_at"], "archived": bool(r["deleted_at"])}


@bp.get("/api/admin/deals")
@admin_required
@limit("admin")
def deals_list():
    status = arg_str("status", 30)
    asset = arg_str("asset", 30).upper()
    term = arg_str("q", 80)
    where = ["d.deleted_at IS NOT NULL" if arg_str("archived") == "1" else "d.deleted_at IS NULL"]
    args: list = []
    if status:
        where.append("d.status = ?")
        args.append(status)
    if asset:
        where.append("d.asset = ?")
        args.append(asset)
    if term:
        where.append("(d.code LIKE ? OR s.username LIKE ? OR r.username LIKE ? OR d.deposit_address = ?)")
        args += [f"%{term}%"] * 3 + [term]
    rows = db.query(f"{ADMIN_DEAL_SQL} WHERE {' AND '.join(where)} ORDER BY d.updated_at DESC "
                    f"LIMIT 300", tuple(args))
    return jsonify({"deals": [_deal_row(r) for r in rows]})


@bp.get("/api/admin/disputes")
@admin_required
@limit("admin")
def disputes():
    """Open cases, worst first: most money held, then longest waiting."""
    rows = db.query(
        "SELECT d.*, (SELECT COUNT(*) FROM mod_notes n WHERE n.deal_id = d.id) AS note_count, "
        "(SELECT COUNT(*) FROM attachments a WHERE a.deal_id = d.id) AS file_count "
        "FROM deals d WHERE d.status IN ('disputed', 'cancel_requested') AND d.deleted_at IS NULL "
        "ORDER BY d.amount_usd_cents DESC, d.updated_at ASC LIMIT 200")
    parties = _parties({r["sender_id"] for r in rows} | {r["receiver_id"] for r in rows})
    now = time.time()
    out = []
    for r in rows:
        asset = runtime.config.asset(r["asset"])
        out.append({"code": r["code"], "status": r["status"], "asset": r["asset"],
                    "amount_usd": f"{r['amount_usd_cents'] / 100:.2f}" if r["amount_usd_cents"] else None,
                    "held": serialise._fmt(asset, r["received_units"]),
                    "held_ltc": serialise._fmt(asset, r["received_units"]),
                    "symbol": asset.symbol if asset else "", "reason": r["dispute_reason"],
                    "late": bool(models.json_field(dict(r), "flags").get("late")),
                    "details": r["details"][:160], "opened_ago": now - r["updated_at"],
                    "sender": parties.get(r["sender_id"]), "receiver": parties.get(r["receiver_id"]),
                    "notes": r["note_count"], "evidence": r["file_count"]})
    return jsonify({"disputes": out})


@bp.get("/api/admin/deals/<code>/case")
@admin_required
@limit("admin")
def case(code):
    deal = models.deal_by_code(code)
    files = db.query("SELECT * FROM attachments WHERE deal_id = ? ORDER BY id", (deal["id"],))
    audit = db.query("SELECT a.action, a.detail, a.created_at, u.username AS moderator "
                     "FROM audit_log a LEFT JOIN users u ON u.id = a.admin_id "
                     "WHERE a.target_type = 'deal' AND a.target_id = ? ORDER BY a.id DESC LIMIT 50",
                     (deal["code"],))
    people = models.users_by_ids({f["user_id"] for f in files})
    parties = _parties({deal["sender_id"], deal["receiver_id"]})
    deposits = db.query("SELECT * FROM deposits WHERE deal_id = ? ORDER BY id", (deal["id"],))
    jobs = moderation.payout_jobs(deal_id=deal["id"])
    asset = runtime.config.asset(deal["asset"])
    return jsonify({
        "deal": serialise.deal_payload(deal, current_user()),
        "notes": moderation.notes_for(deal["id"]),
        "attachments": [{"id": f["id"], "filename": f["filename"], "kind": f["kind"],
                         "size": f["size"], "created_at": f["created_at"],
                         "by": people[f["user_id"]]["username"] if f["user_id"] in people else "unknown",
                         "url": f"/api/deals/{deal['code']}/files/{f['id']}"} for f in files],
        "deposits": [_deposit_row(d, asset) for d in deposits],
        "archived": bool(deal["deleted_at"]),
        "resolvable": deal["status"] in moderation.RESOLVABLE
        and int(deal["received_units"] or 0) > 0,
        "dismissable": deal["status"] == "disputed"
        and not models.json_field(deal, "flags").get("late"),
        "recovery_assets": [{"id": a.id, "label": a.label} for a in runtime.config.ASSETS.values()
                            if asset and a.family == asset.family],
        "payouts": jobs,
        "sender": parties.get(deal["sender_id"]),
        "receiver": parties.get(deal["receiver_id"]),
        "audit": [{"action": r["action"], "detail": r["detail"], "moderator": r["moderator"] or "unknown",
                   "created_at": r["created_at"]} for r in audit],
    })


def _deposit_row(d, deal_asset) -> dict:
    """A deposit as the case view shows it. Wrong-token amounts stay in base
    units unless the token is one we know (its decimals are then certain)."""
    seen_on = runtime.config.asset(d["asset"])
    known = None
    if d["wrong_asset"] and d["token"]:
        known = next((a for a in runtime.config.ASSETS.values()
                      if a.contract and a.contract.lower() == d["token"].lower()), None)
    shown = known or (seen_on if not d["wrong_asset"] or not d["token"] else None)
    return {"txid": d["txid"], "asset": d["asset"],
            "network": seen_on.network.name if seen_on else d["asset"],
            "amount": serialise._fmt(shown, d["amount_units"]) if shown else d["amount_units"],
            "raw_units": not shown,
            "confirmations": d["confirmations"], "status": d["status"],
            "wrong_asset": bool(d["wrong_asset"]), "token": d["token"],
            "symbol": d["symbol"] or (seen_on.symbol if seen_on else ""),
            "url": runtime.chains.adapter(d["asset"], allow_disabled=True).tx_url(d["txid"])
            if seen_on else "",
            "other_network": bool(deal_asset and seen_on and seen_on.network.id != deal_asset.network.id),
            "token_url": seen_on.network.token_url(d["token"]) if seen_on and d["token"] else ""}


@bp.post("/api/admin/deals/<code>/notes")
@admin_required
@limit("admin")
def add_note(code):
    deal = models.deal_by_code(code)
    moderation.add_note(deal["id"], current_user(), text(body(), "note", max_len=2100))
    return jsonify({"notes": moderation.notes_for(deal["id"])})


@bp.get("/api/admin/deals/<code>/balance")
@admin_required
@limit("admin_chain")
def balance(code):
    return jsonify(moderation.check_balance(models.deal_by_code(code), current_user()))


@bp.delete("/api/admin/deals/<code>")
@admin_required
@limit("admin")
def delete_deal(code):
    data = body()
    deal = models.deal_by_code(code)
    return jsonify(moderation.delete_deal(deal["id"], current_user(), purge=flag(data, "purge"),
                                          reason=text(data, "reason", max_len=300),
                                          check_chain=flag(data, "check_chain"),
                                          force=flag(data, "force"), ip=client_ip()))


@bp.post("/api/admin/deals/<code>/restore")
@admin_required
def restore_deal(code):
    return jsonify(moderation.restore_deal(models.deal_by_code(code)["id"], current_user(),
                                           client_ip()))


@bp.post("/api/admin/deals/<code>/recover")
@admin_required
@limit("admin_chain")
def recover(code):
    deal = models.deal_by_code(code)
    data = body()
    job = moderation.recover_funds(current_user(), deal["id"], text(data, "address", max_len=120),
                                   client_ip(), asset_id=text(data, "asset", max_len=40).upper(),
                                   token_contract=text(data, "token", max_len=42))
    return jsonify({"ok": True, "job": job})


@bp.post("/api/admin/deals/cleanup")
@admin_required
@limit("admin_chain")
def cleanup_deals():
    data = body()
    return jsonify(moderation.cleanup_deals(
        current_user(), statuses=data.get("statuses") or [], purge=flag(data, "purge"),
        dry_run=flag(data, "dry_run", True), check_chain=flag(data, "check_chain"),
        reason=text(data, "reason", max_len=300), force=flag(data, "force"), ip=client_ip()))


# -------------------------------------------------------------------- users --
@bp.get("/api/admin/users")
@admin_required
@limit("admin")
def users():
    term = arg_str("q", 80)
    open_marks = db.placeholders(states.OPEN)
    sql = ("SELECT u.*, (SELECT COUNT(*) FROM deals d WHERE (d.creator_id = u.id OR d.partner_id = u.id)"
           f" AND d.status IN ({open_marks})) AS open_deals, "
           "(SELECT COALESCE(SUM(d.amount_usd_cents), 0) FROM deals d WHERE d.status = 'completed'"
           " AND d.deleted_at IS NULL AND (d.creator_id = u.id OR d.partner_id = u.id)) AS cents "
           "FROM users u")
    args: list = list(states.OPEN)
    if term:
        sql += " WHERE u.username LIKE ? OR u.email LIKE ?"
        args += [f"%{term}%", f"%{term}%"]
    rows = db.query(sql + " ORDER BY u.id DESC LIMIT 200", tuple(args))
    done = completed_counts([r["id"] for r in rows])
    return jsonify({"users": [{
        "id": r["id"], "username": r["username"], "email": r["email"],
        "deals_done": done.get(r["id"], 0), "rating": _rating(r), "banned": bool(r["banned"]),
        "joined": r["created_at"], "last_seen": r["last_seen_at"],
        "banned_reason": r["banned_reason"], "open_deals": r["open_deals"],
        "volume_usd": f"{(r['cents'] or 0) / 100:.2f}",
        "is_admin": bool(r["is_admin"])} for r in rows]})


@bp.get("/api/admin/users/<int:user_id>")
@admin_required
@limit("admin")
def user_profile(user_id):
    """Everything about one trader: profile, linked contacts, stats, history."""
    from ..services.users import public_user, stats
    row = models.user_by_id(user_id)
    if row is None:
        raise NotFound("User not found.")
    history = db.query(f"{ADMIN_DEAL_SQL} WHERE d.creator_id = ? OR d.partner_id = ? "
                       f"ORDER BY d.updated_at DESC LIMIT 200", (user_id, user_id))
    return jsonify({"user": {**public_user(row, private=True), "email": row["email"],
                             "banned": bool(row["banned"]), "banned_reason": row["banned_reason"],
                             "last_login": row["last_login"], "last_seen": row["last_seen_at"]},
                    "stats": stats(user_id), "deals": [_deal_row(r) for r in history]})


@bp.post("/api/admin/users/<int:user_id>/ban")
@admin_required
@limit("admin")
def ban(user_id):
    data = body()
    return jsonify(moderation.set_banned(current_user(), user_id, flag(data, "banned", True),
                                         text(data, "reason", max_len=500), client_ip()))


@bp.delete("/api/admin/users/<int:user_id>")
@admin_required
@limit("admin")
def delete_user(user_id):
    return jsonify(moderation.delete_user(current_user(), user_id,
                                          text(body(), "reason", max_len=300), client_ip()))


@bp.post("/api/admin/users/cleanup")
@admin_required
@limit("admin")
def cleanup_users():
    data = body()
    return jsonify(moderation.cleanup_users(current_user(), dry_run=flag(data, "dry_run", True),
                                            pattern=text(data, "pattern", max_len=60).strip(),
                                            reason=text(data, "reason", max_len=300),
                                            ip=client_ip()))


# ------------------------------------------------------------------- wallet --
@bp.get("/api/admin/wallet")
@admin_required
@limit("admin")
def wallet():
    config = runtime.config
    families = {}
    for asset in config.ASSETS.values():
        fam = families.setdefault(asset.family, {"family": asset.family, "assets": [],
                                                 "configured": config.has_wallet(asset.family),
                                                 "fee_address": config.fee_address(asset.family)})
        fam["assets"].append({"id": asset.id, "label": asset.label, "enabled": asset.enabled,
                              "reason": asset.disabled_reason})
    ltc = moderation._family_adapter("litecoin")
    return jsonify({"network": config.NETWORK, "mock": config.MOCK_CHAINS,
                    "keys_exposed": config.WALLET_EXPOSE_KEYS, "families": list(families.values()),
                    "path": ltc.account_path if ltc else None,
                    "xpub": ltc.xpub() if ltc else None,
                    "first_address": ltc.derive_address(0) if ltc else None,
                    "provider": "+".join(config.LTC_PROVIDERS),
                    "required_confirmations": ltc.required_confirmations if ltc else None,
                    "fee_rate": config.LTC_FEE_RATE,
                    "platform_fee_percent": str(config.DEFAULT_FEE_PERCENT)})


@bp.get("/api/admin/wallet/addresses")
@admin_required
@limit("admin")
def wallet_addresses():
    return jsonify({"addresses": moderation.wallet_addresses(current_user()),
                    "keys_exposed": runtime.config.WALLET_EXPOSE_KEYS,
                    "network": runtime.config.NETWORK})


@bp.post("/api/admin/wallet/key")
@admin_required
@limit("key_reveal")
def reveal_key():
    data = body()
    result = moderation.reveal_private_key(current_user(), text(data, "family", "litecoin"),
                                           data.get("index"), client_ip())
    result["wif"] = result["private_key"]            # the pre-multi-coin admin page reads this
    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


@bp.get("/api/admin/wallet/balance/<int:index>")
@admin_required
@limit("admin_chain")
def address_balance(index):
    family = arg_str("family", 20) or "litecoin"
    adapter = moderation._family_adapter(family)
    if adapter is None:
        raise NotFound("No wallet is configured for that chain family.")
    address = adapter.derive_address(index)
    bal = adapter.get_balance(address)
    return jsonify({"index": index, "address": address, "family": family,
                    "balance": serialise._fmt(adapter.asset, bal.total) or "0",
                    "balance_ltc": serialise._fmt(adapter.asset, bal.total) or "0",
                    "symbol": adapter.asset.symbol})


# ----------------------------------------------------------------- settings --
@bp.get("/api/admin/settings")
@admin_required
def get_settings():
    from ..assets import confirmations, fee_percent
    config = runtime.config
    networks = {}
    for asset in config.ASSETS.values():
        networks.setdefault(asset.network.id, {"id": asset.network.id, "name": asset.network.name,
                                                "confirmations": confirmations(asset.network),
                                                "default": asset.network.confirmations})
    return jsonify({"assets": [{"id": a.id, "label": a.label, "enabled": a.enabled,
                                "fee_percent": str(fee_percent(a)),
                                "default": str(a.fee_percent_default)} for a in config.ASSETS.values()],
                    "networks": list(networks.values())})


@bp.post("/api/admin/settings")
@admin_required
@limit("admin")
def put_settings():
    changes = body().get("changes")
    if not isinstance(changes, dict):
        changes = {}
    return jsonify({"applied": moderation.update_settings(current_user(), changes, client_ip())})


@bp.get("/api/admin/payouts")
@admin_required
@limit("admin")
def payouts_list():
    return jsonify({"jobs": moderation.payout_jobs(arg_str("state", 20) or None)})


@bp.post("/api/admin/payouts/<int:job_id>/retry")
@admin_required
@limit("admin")
def payout_retry(job_id):
    moderation.retry_payout(current_user(), job_id, client_ip())
    return jsonify({"ok": True})


@bp.get("/api/admin/audit")
@admin_required
@limit("admin")
def audit():
    rows = db.query("SELECT a.*, u.username AS moderator FROM audit_log a "
                    "LEFT JOIN users u ON u.id = a.admin_id ORDER BY a.id DESC LIMIT 300")
    return jsonify({"audit": [{"id": r["id"], "action": r["action"], "target_type": r["target_type"],
                               "target_id": r["target_id"], "detail": r["detail"], "ip": r["ip"],
                               "moderator": (r["moderator"] or "unknown") if r["admin_id"] else "system",
                               "created_at": r["created_at"]} for r in rows]})


# ---------------------------------------------------------- database browser --
BROWSE_TABLES = {
    "deals": {
        "sql": """SELECT d.code, d.status, d.asset, d.details, d.amount_usd_cents,
                         d.amount_units, d.received_units, d.deposit_address, d.payout_txid,
                         cu.username AS creator, pu.username AS partner, d.created_at, d.updated_at
                  FROM deals d LEFT JOIN users cu ON cu.id = d.creator_id
                  LEFT JOIN users pu ON pu.id = d.partner_id WHERE d.deleted_at IS NULL""",
        "search": ["d.code", "d.details", "cu.username", "pu.username", "d.status", "d.asset"],
        "order": "d.id DESC", "has_where": True},
    "users": {
        "sql": """SELECT id, username, email, rating_sum, rating_count, banned, is_admin,
                         created_at, last_seen_at FROM users""",
        "search": ["username", "email"], "order": "id DESC"},
    "messages": {
        "sql": """SELECT e.id, d.code AS deal, u.username AS author,
                         json_extract(e.body, '$.text') AS text,
                         json_extract(e.body, '$.staff') AS staff, e.created_at
                  FROM events e JOIN deals d ON d.id = e.deal_id
                  LEFT JOIN users u ON u.id = e.user_id WHERE e.kind = 'chat'""",
        "search": ["json_extract(e.body, '$.text')", "u.username", "d.code"],
        "order": "e.id DESC", "has_where": True},
    "payouts": {
        "sql": """SELECT d.code, d.asset, d.action, d.amount_usd_cents, d.payout_units, d.fee_units,
                         d.network_fee_units, d.payout_address, d.payout_txid, d.closed_at
                  FROM deals d WHERE d.payout_txid != ''""",
        "search": ["d.code", "d.payout_address", "d.payout_txid"],
        "order": "d.closed_at DESC", "has_where": True},
    "audit_log": {
        "sql": """SELECT a.id, u.username AS moderator, a.action, a.target_type, a.target_id,
                         a.detail, a.created_at FROM audit_log a
                  LEFT JOIN users u ON u.id = a.admin_id""",
        "search": ["a.action", "a.target_id", "a.detail", "u.username"], "order": "a.id DESC"},
}


def _browse(table: str, term: str, limit_rows: int, offset: int):
    spec = BROWSE_TABLES[table]
    sql, args = spec["sql"], []
    if term:
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clause = " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in spec["search"])
        sql += (" AND (" if spec.get("has_where") else " WHERE (") + clause + ")"
        args = [like] * len(spec["search"])
    total = db.scalar(f"SELECT COUNT(*) FROM ({sql})", tuple(args), 0)
    rows = db.query(f"{sql} ORDER BY {spec['order']} LIMIT ? OFFSET ?", (*args, limit_rows, offset))
    return [dict(r) for r in rows], total


@bp.get("/api/admin/db/<table>")
@admin_required
@limit("admin")
def browse(table):
    if table not in BROWSE_TABLES:
        raise NotFound("Unknown table.")
    term = arg_str("q", 120)
    page = arg_int("page", 1, low=1, high=10000)
    per_page = arg_int("per_page", 40, low=1, high=200)
    rows, total = _browse(table, term, per_page, (page - 1) * per_page)
    if table == "messages" and term:
        moderation.audit(current_user(), "db.search_messages", "table", table,
                         f"query={term!r}", client_ip())
    return jsonify({"table": table, "rows": rows, "total": total, "page": page,
                    "pages": max((total + per_page - 1) // per_page, 1),
                    "columns": list(rows[0].keys()) if rows else []})


@bp.get("/api/admin/db/<table>/export.csv")
@admin_required
@limit("admin")
def export(table):
    if table not in BROWSE_TABLES:
        raise NotFound("Unknown table.")
    rows, _ = _browse(table, arg_str("q", 120), 5000, 0)
    buffer = io.StringIO()
    if rows:
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        for row in rows:
            # Neutralise spreadsheet formulas in user-written text (CSV injection).
            writer.writerow({k: ("'" + v if isinstance(v, str) and v[:1] in "=+-@\t\r" else v)
                             for k, v in row.items()})
    moderation.audit(current_user(), "db.export", "table", table, f"{len(rows)} rows", client_ip())
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return send_file(io.BytesIO(buffer.getvalue().encode("utf-8-sig")), mimetype="text/csv",
                     as_attachment=True, download_name=f"{table}-{stamp}.csv")


@bp.get("/api/admin/db/backup")
@admin_required
@limit("admin")
def backup():
    """Consistent snapshot of the live database (SQLite online backup API).
    Only the newest BACKUPS_KEPT are kept on disk."""
    directory = os.path.join(runtime.config.DATA_DIR, "backups")
    os.makedirs(directory, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(directory, f"automm-{stamp}.sqlite3")
    try:
        destination = sqlite3.connect(path)
        try:
            db.get().backup(destination)
        finally:
            destination.close()
    except sqlite3.Error:
        uploads.remove(path)
        raise
    old = sorted(f for f in os.listdir(directory) if f.startswith("automm-") and f.endswith(".sqlite3"))
    for name in old[:-BACKUPS_KEPT]:
        uploads.remove(os.path.join(directory, name))
    moderation.audit(current_user(), "db.backup", "file", os.path.basename(path), "", client_ip())
    return send_file(path, mimetype="application/x-sqlite3", as_attachment=True,
                     download_name=f"automm-{stamp}.sqlite3")
