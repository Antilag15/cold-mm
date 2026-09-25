"""Profiles, trader statistics, avatars and backup contacts.

Statistics are always counted from the deals themselves (the old denormalised
counters disagreed with them after purges - audit B14). Volume is kept per
coin in base units, and in USD from the invoice amount.
"""
from __future__ import annotations

import os
import re
import sqlite3

from .. import db, runtime
from ..errors import Conflict, ValidationError

BACKUP_FIELDS = ("telegram", "discord", "instagram")
USERNAME_RE = re.compile(r"^[a-z0-9_.]{3,20}$")


def completed_counts(user_ids) -> dict[int, int]:
    wanted = [int(u) for u in {u for u in user_ids if u}]
    if not wanted:
        return {}
    marks = db.placeholders(wanted)
    rows = db.query(
        f"SELECT uid, COUNT(*) AS n FROM ("
        f"  SELECT sender_id AS uid FROM deals WHERE status = 'completed' AND deleted_at IS NULL"
        f"    AND sender_id IN ({marks})"
        f"  UNION ALL SELECT receiver_id FROM deals WHERE status = 'completed' AND deleted_at IS NULL"
        f"    AND receiver_id IN ({marks})) GROUP BY uid", (*wanted, *wanted))
    return {row["uid"]: row["n"] for row in rows}


def public_user(row, private: bool = False, completed: int | None = None) -> dict | None:
    if row is None:
        return None
    if completed is None:
        completed = completed_counts([row["id"]]).get(row["id"], 0)
    data = {
        "id": row["id"],
        "username": row["username"],
        "avatar_url": f"/api/users/{row['username']}/avatar",
        "has_avatar": bool(row["avatar"]),
        "is_admin": bool(row["is_admin"]),
        "deals_done": completed,
        "rating": round(row["rating_sum"] / row["rating_count"], 2) if row["rating_count"] else None,
        "rating_count": row["rating_count"],
        "created_at": row["created_at"],
    }
    if private:
        data.update({"email": row["email"], "telegram": row["telegram"] or "",
                     "discord": row["discord"] or "", "instagram": row["instagram"] or ""})
    return data


def stats(user_id: int) -> dict:
    """Totals, per-status counts, and volume per coin and in USD."""
    row = db.query(
        """SELECT COUNT(*) AS total,
             SUM(status = 'completed') AS completed,
             SUM(status = 'refunded') AS refunded,
             SUM(status IN ('cancelled', 'expired')) AS cancelled,
             SUM(status = 'disputed' OR dispute_reason != '') AS disputed,
             SUM(sender_id = :me) AS sent,
             SUM(receiver_id = :me) AS received,
             COALESCE(SUM(CASE WHEN status = 'completed' THEN amount_usd_cents END), 0) AS cents,
             COALESCE(SUM(CASE WHEN status = 'completed' AND sender_id = :me
                               THEN amount_usd_cents END), 0) AS cents_sent,
             COALESCE(SUM(CASE WHEN status = 'completed' AND receiver_id = :me
                               THEN amount_usd_cents END), 0) AS cents_received,
             MAX(CASE WHEN status = 'completed' THEN amount_usd_cents END) AS largest,
             MAX(updated_at) AS last_deal_at
           FROM deals WHERE (creator_id = :me OR partner_id = :me) AND deleted_at IS NULL""",
        {"me": user_id}, one=True)
    total = row["total"] or 0
    completed = row["completed"] or 0
    cancelled = row["cancelled"] or 0
    refunded = row["refunded"] or 0
    decided = completed + cancelled + refunded
    per_coin = {}
    for coin in db.query(
            "SELECT asset, amount_units FROM deals WHERE status = 'completed' AND deleted_at IS NULL"
            " AND (creator_id = ? OR partner_id = ?)", (user_id, user_id)):
        per_coin[coin["asset"]] = per_coin.get(coin["asset"], 0) + int(coin["amount_units"] or 0)
    closed_all = completed + refunded + cancelled
    return {
        "total_deals": total,
        "completed": completed,
        "refunded": refunded,
        "cancelled": cancelled,
        "disputed": row["disputed"] or 0,
        "open": total - closed_all,
        "deals_sent": row["sent"] or 0,
        "deals_received": row["received"] or 0,
        "volume_usd": f"{(row['cents'] or 0) / 100:.2f}",
        "volume_sent_usd": f"{(row['cents_sent'] or 0) / 100:.2f}",
        "volume_received_usd": f"{(row['cents_received'] or 0) / 100:.2f}",
        "largest_deal_usd": f"{row['largest'] / 100:.2f}" if row["largest"] else None,
        "volume_by_coin": {asset_id: _fmt(asset_id, units) for asset_id, units in per_coin.items()},
        "completion_rate": round(completed / decided * 100) if decided else 0,
        "success_rate": round(completed / decided * 100) if decided else None,
        "last_deal_at": row["last_deal_at"],
    }


def _fmt(asset_id: str, units: int) -> str:
    asset = runtime.config.asset(asset_id) if runtime.config else None
    return asset.fmt(units) if asset else str(units)


def update_profile(user, data: dict) -> dict:
    updates = {}
    if "username" in data:
        name = str(data.get("username") or "").strip().lstrip("@").lower()
        if not USERNAME_RE.match(name):
            raise ValidationError("Usernames are 3-20 letters, digits, dots or underscores.")
        clash = db.query("SELECT id FROM users WHERE lower(username) = ? AND id != ?",
                         (name, user["id"]), one=True)
        if clash:
            raise Conflict("That username is taken.")
        updates["username"] = name
    for field in BACKUP_FIELDS:
        if field in data:
            value = str(data.get(field) or "").strip()[:80]
            if value and not re.fullmatch(r"[@A-Za-z0-9_.#\-/: ]{1,80}", value):
                raise ValidationError(f"That {field} handle has characters it cannot contain.")
            updates[field] = value
    if updates:
        assignments = ", ".join(f"{key} = ?" for key in updates)
        try:
            db.execute(f"UPDATE users SET {assignments} WHERE id = ?", (*updates.values(), user["id"]))
        except sqlite3.IntegrityError:
            raise Conflict("That username is taken.") from None
    return public_user(db.query("SELECT * FROM users WHERE id = ?", (user["id"],), one=True),
                       private=True)


def set_avatar(user, stored: dict) -> dict:
    previous = user["avatar"] or ""
    db.execute("UPDATE users SET avatar = ? WHERE id = ?", (stored["stored_name"], user["id"]))
    if previous and previous != stored["stored_name"]:
        try:
            os.remove(os.path.join(runtime.config.UPLOADS_DIR, "avatars", os.path.basename(previous)))
        except OSError:
            pass
    return {"ok": True, "avatar": stored["stored_name"]}
