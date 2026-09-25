"""Moderator actions. Every one of them is written to the audit log.

Authorisation is checked twice: by the route decorator (admin_required) and
again here, so a service called from anywhere else cannot skip it.
"""
from __future__ import annotations

import os
import time

from .. import db, log, models, runtime
from ..assets import FAMILIES
from ..chains.base import ChainError
from ..domain import states
from ..errors import Conflict, Forbidden, NotFound, ValidationError
from ..net import NetError
from .. import uploads
from . import notify, payouts, settings

RESOLVABLE = ("disputed", "funded", "release_confirm", "cancel_requested", "payout_address",
              "confirming")
MAX_CHAIN_CHECKS_PER_REQUEST = 25


def _admin(user) -> None:
    if not user or not user["is_admin"]:
        raise Forbidden("Moderators only.")


def audit(admin, action: str, target_type: str = "", target_id: str = "", detail: str = "",
          ip: str = "") -> None:
    db.execute("INSERT INTO audit_log(admin_id, action, target_type, target_id, detail, ip,"
               " created_at) VALUES (?,?,?,?,?,?,?)",
               (admin["id"] if admin else None, action, target_type, str(target_id),
                str(detail)[:1000], ip, time.time()))


# ----------------------------------------------------------------- disputes --
def resolve(deal_id: int, admin, action: str, address: str = "", ip: str = "") -> dict:
    """Force a release or a refund. With an address the payout is queued at
    once; without one the recipient is asked for theirs."""
    _admin(admin)
    if action not in ("release", "refund"):
        raise ValidationError("Action must be release or refund.")
    address = str(address or "").strip()
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if deal["status"] not in RESOLVABLE:
            raise Conflict(f"A deal that is {deal['status'].replace('_', ' ')} cannot be "
                           f"resolved this way.")
        if not deal["deposit_address"] or int(deal["received_units"] or 0) <= 0:
            raise Conflict("Nothing has been received at this deal's address.")
        if action == "release" and not deal["receiver_id"]:
            raise Conflict("This deal has no receiver to release to.")
        if address:
            address = payouts._checked_address(deal, address)
        deal = models.move(deal, "payout_address", action=action, resolved_by=admin["id"],
                           payout_address=address, next_check_at=None,
                           excess_choice="" if action == "refund" else deal["excess_choice"])
        models.event(deal["id"], "dispute.resolved", {"moderator": admin["username"],
                                                      "action": action}, admin["id"])
        audit(admin, f"deal.force_{action}", "deal", deal["code"],
              f"to {address}" if address else "awaiting the recipient's address", ip)
        if not address:
            models.event(deal["id"], "payout.prompt", {
                "who": models.username(payouts.recipient_of(deal)), "action": action.title()})
            return deal
    log.event("warn", f"moderator {admin['username']} forced a {action} on {deal['code']}",
              deal=deal["code"])
    return payouts.confirm(deal["id"], admin)


def dismiss_dispute(deal_id: int, admin, note: str = "", ip: str = "") -> dict:
    """Close a dispute without moving funds: the deal goes back to where the
    traders can finish it themselves."""
    _admin(admin)
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if deal["status"] != "disputed":
            raise Conflict("This deal is not disputed.")
        if models.json_field(deal, "flags").get("late"):
            raise Conflict("A late payment must be refunded or released, not dismissed.")
        target = "funded" if deal["funded_at"] else "confirming"
        fields = {"dispute_reason": ""}
        if target == "confirming":
            fields["next_check_at"] = time.time()
        deal = models.move(deal, target, **fields)
        models.event(deal["id"], "dispute.dismissed", {"moderator": admin["username"],
                                                       "note": note[:300]}, admin["id"])
        audit(admin, "deal.dispute_dismissed", "deal", deal["code"], note[:200], ip)
        return deal


def add_note(deal_id: int, admin, note: str) -> None:
    _admin(admin)
    note = str(note or "").strip()
    if not note:
        raise ValidationError("Write the note first.")
    deal = models.deal_by_id(deal_id)
    with db.transaction():
        db.execute("INSERT INTO mod_notes(deal_id, admin_id, note, created_at) VALUES (?,?,?,?)",
                   (deal_id, admin["id"], note[:2000], time.time()))
        audit(admin, "note.added", "deal", deal["code"], note[:200])


def notes_for(deal_id: int) -> list[dict]:
    rows = db.query(
        "SELECT n.id, n.note, n.created_at, COALESCE(u.username, 'unknown') AS moderator "
        "FROM mod_notes n LEFT JOIN users u ON u.id = n.admin_id "
        "WHERE n.deal_id = ? ORDER BY n.id DESC", (deal_id,))
    return [dict(r) for r in rows]


# -------------------------------------------------------------------- users --
def set_banned(admin, target_id: int, banned: bool, reason: str = "", ip: str = "") -> dict:
    _admin(admin)
    target = models.user_by_id(target_id)
    if target is None:
        raise NotFound("User not found.")
    if target["id"] == admin["id"]:
        raise ValidationError("You cannot ban yourself.")
    reason = str(reason or "").strip()[:500]
    with db.transaction():
        if banned:
            # Never strand coins: settle anything this user has money riding on.
            open_funded = db.query(
                "SELECT code FROM deals WHERE (sender_id = ? OR receiver_id = ?) "
                f"AND status IN ({db.placeholders(states.FUNDED)})",
                (target_id, target_id, *states.FUNDED))
            if open_funded:
                raise Conflict("Resolve their funded deals first, then ban: "
                               + ", ".join(r["code"] for r in open_funded))
            db.execute("UPDATE users SET banned = 1, banned_reason = ?, banned_at = ?, banned_by = ?"
                       " WHERE id = ?", (reason, time.time(), admin["id"], target_id))
        else:
            db.execute("UPDATE users SET banned = 0, banned_reason = '', banned_at = NULL, "
                       "banned_by = NULL WHERE id = ?", (target_id,))
        audit(admin, "user.ban" if banned else "user.unban", "user", target["username"],
              reason[:200], ip)
    return {"ok": True, "banned": banned, "username": target["username"]}


def user_deletion_blocker(admin, target) -> str | None:
    if target["id"] == admin["id"]:
        return "you cannot delete your own account"
    if target["is_admin"]:
        return f"@{target['username']} is a moderator - remove them from ADMIN_EMAILS first"
    rows = db.query("SELECT code FROM deals WHERE creator_id = ? OR partner_id = ?",
                    (target["id"], target["id"]))
    if rows:
        codes = ", ".join(r["code"] for r in rows[:4])
        more = f" (+{len(rows) - 4} more)" if len(rows) > 4 else ""
        return (f"@{target['username']} appears in {len(rows)} deal(s): {codes}{more}. "
                f"Suspend the account instead so the record stays intact.")
    return None


def delete_user(admin, user_id: int, reason: str = "", ip: str = "") -> dict:
    _admin(admin)
    target = models.user_by_id(user_id)
    if target is None:
        raise NotFound("User not found.")
    blocker = user_deletion_blocker(admin, target)
    if blocker:
        raise Conflict(blocker)
    with db.transaction():
        db.execute("DELETE FROM login_codes WHERE email = ?", (target["email"],))
        db.execute("DELETE FROM ratings WHERE user_id = ? OR target_id = ?", (user_id, user_id))
        db.execute("DELETE FROM notifications WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        audit(admin, "user.deleted", "user", target["username"], str(reason or "")[:200], ip)
    return {"ok": True, "deleted": target["username"]}


def cleanup_users(admin, dry_run: bool = True, pattern: str = "", reason: str = "",
                  ip: str = "") -> dict:
    _admin(admin)
    if pattern:
        like = "%" + pattern.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = db.query("SELECT * FROM users WHERE username LIKE ? ESCAPE '\\' "
                        "OR email LIKE ? ESCAPE '\\'", (like, like))
    else:
        rows = db.query("SELECT * FROM users")
    eligible, blocked = [], []
    for row in rows:
        blocker = user_deletion_blocker(admin, row)
        entry = {"id": row["id"], "username": row["username"], "email": row["email"],
                 "reason": blocker}
        (blocked if blocker else eligible).append(entry)
    if dry_run:
        return {"dry_run": True, "would_delete": len(eligible), "eligible": eligible,
                "blocked": blocked}
    done = 0
    for entry in eligible:
        try:
            delete_user(admin, entry["id"], reason, ip)
            done += 1
        except (Conflict, NotFound):
            continue
    audit(admin, "user.cleanup", "users", f"{done} account(s)", str(reason or "")[:200], ip)
    return {"dry_run": False, "deleted": done, "blocked": blocked}


# -------------------------------------------------------------------- deals --
def check_balance(deal: dict, admin) -> dict:
    """On-demand chain lookup for one deal. Only ever called explicitly."""
    _admin(admin)
    if not deal["deposit_address"]:
        raise Conflict("This deal never issued a deposit address.")
    adapter = runtime.chains.adapter(deal["asset"], allow_disabled=True)
    asset = adapter.asset
    try:
        balance = adapter.get_balance(deal["deposit_address"])
    except (ChainError, NetError) as exc:
        raise Conflict(f"Could not reach the chain: {getattr(exc, 'public', exc)}") from None
    try:
        derived = adapter.derive_address(deal["deposit_index"])
    except Exception:
        derived = None
    return {"code": deal["code"], "address": deal["deposit_address"], "asset": asset.id,
            "symbol": asset.symbol, "balance": asset.fmt(balance.total),
            "confirmed": asset.fmt(balance.confirmed),
            "balance_units": str(balance.total), "empty": balance.total == 0,
            "belongs_to_wallet": derived is not None and
                                 derived.lower() == deal["deposit_address"].lower(),
            "explorer": adapter.address_url(deal["deposit_address"])}


def deletion_blocker(deal: dict, admin, check_chain: bool = False, force: bool = False) -> str | None:
    """Why this deal must not be deleted, or None. The deal row is the only
    map from a deal to its derivation index; losing one that holds coins
    would strand them."""
    if deal["status"] in states.FUNDED and not force:
        return (f"{deal['code']} is {deal['status']} and may hold funds - release, refund or "
                f"resolve it first, or force the delete.")
    if deal["status"] == "paying" or db.scalar(
            "SELECT 1 FROM payout_jobs WHERE deal_id = ? AND state IN ('queued','running','attention')",
            (deal["id"],)):
        return f"{deal['code']} has a payout in progress."
    if not deal["deposit_address"] or not check_chain:
        return None
    info = check_balance(deal, admin)
    if not info["empty"]:
        return (f"{deal['code']} still holds {info['balance']} {info['symbol']} at "
                f"{deal['deposit_address']} - move it before deleting.")
    return None


def _delete_note(deal: dict, check_chain: bool, force: bool) -> str:
    marks = []
    if force and deal["status"] in states.FUNDED:
        marks.append("forced")
    if deal["deposit_address"] and not deal["payout_txid"]:
        marks.append("chain-verified" if check_chain else "not chain-verified")
    return f" [{', '.join(marks)}]" if marks else ""


def delete_deal(deal_id: int, admin, purge: bool = False, reason: str = "",
                check_chain: bool = False, force: bool = False, ip: str = "") -> dict:
    """Archive (reversible) or purge (permanent) one deal."""
    _admin(admin)
    deal = models.deal_by_id(deal_id)
    blocker = deletion_blocker(deal, admin, check_chain, force)
    if blocker:
        raise Conflict(blocker)
    reason = str(reason or "").strip()
    note = _delete_note(deal, check_chain, force)
    if not purge:
        with db.transaction():
            fresh = models.deal_by_id(deal_id)
            models.update(fresh, deleted_at=time.time(), deleted_by=admin["id"], next_check_at=None)
            audit(admin, "deal.archived", "deal", deal["code"], reason[:170] + note, ip)
        return {"ok": True, "mode": "archived", "code": deal["code"]}
    files = [uploads.path_for(row, runtime.config) for row in
             db.query("SELECT * FROM attachments WHERE deal_id = ?", (deal_id,))]
    with db.transaction():
        for table in ("events", "attachments", "ratings", "mod_notes", "deposits",
                      "notifications"):
            db.execute(f"DELETE FROM {table} WHERE deal_id = ?", (deal_id,))
        db.execute("DELETE FROM payout_txs WHERE job_id IN "
                   "(SELECT id FROM payout_jobs WHERE deal_id = ?)", (deal_id,))
        db.execute("DELETE FROM payout_jobs WHERE deal_id = ?", (deal_id,))
        db.execute("DELETE FROM deals WHERE id = ?", (deal_id,))
        audit(admin, "deal.purged", "deal", deal["code"], f"{reason[:130]}{note}", ip)
    removed = sum(uploads.remove(path) for path in files)
    folder = os.path.join(runtime.config.UPLOADS_DIR, str(deal_id))
    if os.path.isdir(folder) and not os.listdir(folder):
        try:
            os.rmdir(folder)
        except OSError:
            pass
    # The address counter is never wound back: an index handed out once is
    # never handed out again, so a late payment to a purged deal's address can
    # never be mistaken for another deal's payment.
    return {"ok": True, "mode": "purged", "code": deal["code"], "files_removed": removed}


def restore_deal(deal_id: int, admin, ip: str = "") -> dict:
    _admin(admin)
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        models.update(deal, deleted_at=None, deleted_by=None)
        audit(admin, "deal.restored", "deal", deal["code"], "", ip)
    return {"ok": True, "code": deal["code"]}


def cleanup_deals(admin, statuses, purge: bool = False, dry_run: bool = True,
                  check_chain: bool = False, reason: str = "", force: bool = False,
                  ip: str = "") -> dict:
    _admin(admin)
    allowed = set(states.CLOSED) | set(states.SETUP) | {"awaiting_payment"}
    if force:
        allowed |= set(states.FUNDED) - {"paying"}
    statuses = [s for s in (statuses if isinstance(statuses, (list, tuple)) else [])
                if isinstance(s, str) and s in allowed]
    if not statuses:
        raise ValidationError("Pick at least one status that is safe to delete.")
    visibility = "" if purge else " AND deleted_at IS NULL"
    rows = db.query(f"SELECT * FROM deals WHERE status IN ({db.placeholders(statuses)})"
                    f"{visibility} ORDER BY id LIMIT 500", tuple(statuses))
    eligible, blocked, checked = [], [], 0
    for row in rows:
        deal = dict(row)
        wants_chain = check_chain and deal["deposit_address"] and not deal["payout_txid"]
        if wants_chain and checked >= MAX_CHAIN_CHECKS_PER_REQUEST:
            blocked.append({"code": deal["code"], "status": deal["status"],
                            "reason": "not checked this round - run the cleanup again"})
            continue
        checked += 1 if wants_chain else 0
        try:
            blocker = deletion_blocker(deal, admin, bool(wants_chain), force)
        except Conflict as exc:
            blocker = exc.message
        entry = {"code": deal["code"], "status": deal["status"],
                 "amount_usd": f"{deal['amount_usd_cents'] / 100:.2f}"
                 if deal["amount_usd_cents"] else None, "reason": blocker, "id": deal["id"]}
        (blocked if blocker else eligible).append(entry)
    if dry_run:
        return {"dry_run": True, "would_delete": len(eligible), "eligible": eligible,
                "blocked": blocked, "purge": purge}
    done = 0
    for entry in eligible:
        try:
            delete_deal(entry["id"], admin, purge=purge, reason=reason,
                        check_chain=False, force=force, ip=ip)
            done += 1
        except (Conflict, NotFound):
            continue
    audit(admin, "deal.cleanup", "deals", f"{done} deal(s)",
          f"{'purged' if purge else 'archived'}: {str(reason or '')[:160]}", ip)
    return {"dry_run": False, "deleted": done, "blocked": blocked, "purge": purge}


# ------------------------------------------------------------------- wallet --
def _family_adapter(family: str):
    for asset in runtime.config.ASSETS.values():
        if asset.family == family and runtime.config.has_wallet(family):
            try:
                return runtime.chains.adapter(asset.id, allow_disabled=True)
            except ChainError:
                continue
    return None


def wallet_addresses(admin) -> list[dict]:
    """Every issued deposit address, checked against the configured seeds.
    Addresses only - never keys."""
    _admin(admin)
    adapters = {family: _family_adapter(family) for family in FAMILIES}
    out = []
    for row in db.query("SELECT * FROM deals WHERE deposit_index IS NOT NULL "
                        "ORDER BY deposit_family, deposit_index"):
        family = row["deposit_family"] or "litecoin"
        adapter = adapters.get(family)
        derived = adapter.derive_address(row["deposit_index"]) if adapter else None
        deal_adapter = runtime.chains.adapter(row["asset"], allow_disabled=True) \
            if runtime.config.asset(row["asset"]) else adapter
        out.append({
            "family": family, "index": row["deposit_index"],
            "path": adapter.derivation_path(row["deposit_index"]) if adapter else "",
            "address": row["deposit_address"], "derived": derived,
            "matches_wallet": derived is not None and derived.lower() == (row["deposit_address"] or "").lower(),
            "code": row["code"], "status": row["status"], "asset": row["asset"],
            "archived": bool(row["deleted_at"]),
            "amount_usd": f"{row['amount_usd_cents'] / 100:.2f}" if row["amount_usd_cents"] else None,
            "received": row["received_units"], "payout_txid": row["payout_txid"],
            "explorer": deal_adapter.address_url(row["deposit_address"]) if deal_adapter else "",
        })
    return out


def reveal_private_key(admin, family: str, index, ip: str = "") -> dict:
    """One key, one request, always audited. Off unless WALLET_EXPOSE_KEYS."""
    _admin(admin)
    if not runtime.config.WALLET_EXPOSE_KEYS:
        raise Forbidden("Key export is switched off. Set WALLET_EXPOSE_KEYS=true and restart, "
                        "or use tools/wallet_tool.py on the server instead.")
    if family not in FAMILIES:
        raise ValidationError("Unknown chain family.")
    try:
        index = int(index)
    except (TypeError, ValueError):
        raise ValidationError("Give the address's derivation index.") from None
    if index < 0:
        raise ValidationError("Derivation index cannot be negative.")
    adapter = _family_adapter(family)
    if adapter is None or not hasattr(adapter, "export_key"):
        raise Conflict("No wallet is configured for that chain family.")
    address = adapter.derive_address(index)
    deal = db.query("SELECT code FROM deals WHERE deposit_family = ? AND deposit_index = ?",
                    (family, index), one=True)
    # The key itself never reaches a log - only the fact that it was shown.
    log.event("warn", f"private key revealed to {admin['username']}", f"{family} index {index}")
    audit(admin, "wallet.key_revealed", "address", address,
          f"{family} index {index}" + (f", deal {deal['code']}" if deal else ""), ip)
    return {"family": family, "index": index, "path": adapter.derivation_path(index),
            "address": address, "private_key": adapter.export_key(index),
            "code": deal["code"] if deal else None}


# ----------------------------------------------------------------- settings --
def update_settings(admin, changes: dict, ip: str = "") -> dict:
    """Escrow fee per asset and confirmation depth per network, live."""
    _admin(admin)
    config = runtime.config
    applied = {}
    from ..assets import confirmations, fee_percent
    for key, value in (changes or {}).items():
        kind, _, target = str(key).partition(".")
        network = next((a.network for a in config.ASSETS.values() if a.network.id == target), None)
        if kind == "fee_percent" and config.asset(target):
            before = f"{fee_percent(config.asset(target))}%"
        elif kind == "confirmations" and network:
            before = str(confirmations(network))
        else:
            before = "?"
        if kind == "fee_percent" and config.asset(target):
            if value in (None, ""):
                settings.put(key, None, admin["id"])
            else:
                from decimal import Decimal, InvalidOperation
                try:
                    pct = Decimal(str(value))
                except (InvalidOperation, ValueError):
                    raise ValidationError(f"{target}: fee must be a number.") from None
                if not pct.is_finite() or not 0 <= pct <= 20:
                    raise ValidationError(f"{target}: fee must be between 0 and 20%.")
                settings.put(key, str(pct), admin["id"])
        elif kind == "confirmations" and any(a.network.id == target for a in config.ASSETS.values()):
            if value in (None, ""):
                settings.put(key, None, admin["id"])
            else:
                try:
                    confs = int(value)
                except (TypeError, ValueError):
                    raise ValidationError(f"{target}: confirmations must be a whole number.") from None
                if not 1 <= confs <= 500:
                    raise ValidationError(f"{target}: confirmations must be 1-500.")
                settings.put(key, str(confs), admin["id"])
        else:
            raise ValidationError(f"Unknown setting {key!r}.")
        applied[key] = value
        after = "default" if value in (None, "") else (f"{value}%" if kind == "fee_percent" else str(value))
        audit(admin, "settings.changed", "setting", key, f"{before} → {after}", ip)
    return applied


def payout_jobs(state: str | None = None, limit: int = 100, deal_id: int | None = None) -> list[dict]:
    clauses, args = [], []
    if state:
        clauses.append("j.state = ?")
        args.append(state)
    if deal_id is not None:
        clauses.append("j.deal_id = ?")
        args.append(deal_id)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.query(f"SELECT j.*, d.code FROM payout_jobs j JOIN deals d ON d.id = j.deal_id "
                    f"{where} ORDER BY j.id DESC LIMIT ?", (*args, limit))
    return [{**payouts.job_summary(r), "code": r["code"]} for r in rows]


def retry_payout(admin, job_id: int, ip: str = "") -> None:
    _admin(admin)
    payouts.retry(job_id, admin)
    audit(admin, "payout.retry", "job", str(job_id), "", ip)


def recover_funds(admin, deal_id: int, address: str, ip: str = "", asset_id: str = "",
                  token_contract: str = "") -> int:
    """Sweep funds the deal will not pay out itself: a stray deposit after
    it closed, a coin sent on the wrong EVM network, or a wrong token."""
    _admin(admin)
    deal = models.deal_by_id(deal_id)
    if not deal["deposit_address"]:
        raise Conflict("This deal never had a deposit address.")
    same_coin = (asset_id or deal["asset"]) == deal["asset"] and not token_contract
    if same_coin and deal["status"] not in states.CLOSED:
        raise Conflict("Use release/refund for an open deal's own coin.")
    job_id = payouts.queue_recovery(deal, address, admin, asset_id or None, token_contract)
    audit(admin, "wallet.recovery", "deal", deal["code"],
          f"{asset_id or deal['asset']}{' token ' + token_contract if token_contract else ''} "
          f"to {address}", ip)
    notify.admin_alert(f"Recovery queued on {deal['code']}", f"By {admin['username']} to {address}",
                       deal_id)
    return job_id
