"""Row access for deals, users and deal events.

State changes go through `move()`: it checks the transition against the state
machine and writes with `WHERE status = <the status we read>`, so a change
based on a stale read fails loudly instead of overwriting someone else's.
Inside `db.transaction()` the read and the write are already serialised; the
compare-and-swap is the second lock, for code paths that are not.
"""
from __future__ import annotations

import time

from . import db
from .domain import states
from .errors import Conflict, NotFound

JSON_COLUMNS = ("role_picks", "role_confirms", "tos_accepts", "amount_proposals",
                "amount_confirms", "cancel_requests", "flags", "scan_cursor")


# ---------------------------------------------------------------------- deals --
def deal_by_id(deal_id: int) -> dict:
    row = db.query("SELECT * FROM deals WHERE id = ?", (int(deal_id),), one=True)
    if row is None:
        raise NotFound("Deal not found.")
    return dict(row)


def deal_by_code(code: str) -> dict:
    """Deals are addressed by their random code only. A numeric id is never
    accepted from outside: ids are sequential, and the code is what keeps an
    invitation private (audit S4)."""
    code = str(code or "").strip()
    if not code or len(code) > 64:
        raise NotFound("Deal not found.")
    row = db.query("SELECT * FROM deals WHERE code = ? COLLATE NOCASE", (code,), one=True)
    if row is None:
        raise NotFound("Deal not found.")
    return dict(row)


def json_field(deal: dict, name: str) -> dict:
    return db.loads(deal.get(name))


def update(deal: dict, **fields) -> dict:
    """Write fields on a deal read inside the current transaction."""
    if not fields:
        return deal
    fields["updated_at"] = time.time()
    for key, value in list(fields.items()):
        if key in JSON_COLUMNS and not isinstance(value, str):
            fields[key] = db.dumps(value)
    assignments = ", ".join(f"{key} = ?" for key in fields)
    cur = db.execute(f"UPDATE deals SET {assignments}, version = version + 1 "
                     f"WHERE id = ? AND version = ?",
                     (*fields.values(), deal["id"], deal.get("version", 0)))
    if cur.rowcount == 0:
        raise Conflict("This deal changed while you were acting on it. Refresh and try again.",
                       code="stale")
    merged = {**deal, **fields}
    merged["version"] = deal.get("version", 0) + 1
    return merged


def move(deal: dict, target: str, **fields) -> dict:
    """Change status - only along an edge the state machine allows."""
    states.check(deal["status"], target)
    return update(deal, status=target, **fields)


def event(deal_id: int, kind: str, body: dict | None = None, user_id: int | None = None) -> int:
    """Append to the deal's transcript and wake its open rooms once committed."""
    cur = db.execute("INSERT INTO events(deal_id, user_id, kind, body, created_at) "
                     "VALUES (?,?,?,?,?)",
                     (deal_id, user_id, kind, db.dumps(body or {}), time.time()))
    event_id = cur.lastrowid

    def wake():
        from .services import bus
        bus.publish(deal_id, {"event_id": event_id, "kind": kind})
    db.after_commit(wake)
    return event_id


def has_event(deal_id: int, kind: str, key: str | None = None, value=None) -> bool:
    if key is None:
        return db.scalar("SELECT 1 FROM events WHERE deal_id = ? AND kind = ? LIMIT 1",
                         (deal_id, kind)) is not None
    return db.scalar("SELECT 1 FROM events WHERE deal_id = ? AND kind = ? AND "
                     "json_extract(body, ?) = ? LIMIT 1",
                     (deal_id, kind, f"$.{key}", value)) is not None


def participants(deal: dict) -> list[int]:
    return [i for i in (deal["creator_id"], deal["partner_id"]) if i]


def other_party(deal: dict, user_id: int):
    for pid in participants(deal):
        if pid != user_id:
            return pid
    return None


def role_of(deal: dict, user_id) -> str:
    if user_id and deal["sender_id"] == user_id:
        return "sender"
    if user_id and deal["receiver_id"] == user_id:
        return "receiver"
    return "member" if user_id in participants(deal) else "guest"


# ---------------------------------------------------------------------- users --
def user_by_id(user_id):
    if not user_id:
        return None
    return db.query("SELECT * FROM users WHERE id = ?", (int(user_id),), one=True)


def users_by_ids(user_ids) -> dict:
    wanted = {int(i) for i in user_ids if i}
    if not wanted:
        return {}
    rows = db.query(f"SELECT * FROM users WHERE id IN ({db.placeholders(wanted)})",
                    tuple(wanted))
    return {row["id"]: row for row in rows}


def username(user_id) -> str:
    row = user_by_id(user_id)
    return row["username"] if row else "unknown"


def find_user(handle: str):
    """@username or email, case-insensitively."""
    handle = str(handle or "").strip().lstrip("@").lower()
    if not handle or len(handle) > 190:
        return None
    return db.query("SELECT * FROM users WHERE lower(username) = ? OR lower(email) = ?",
                    (handle, handle), one=True)
