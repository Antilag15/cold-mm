"""SQLite storage layer."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager

_local = threading.local()
_db_path: str | None = None
_init_lock = threading.Lock()
_initialised = False

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT UNIQUE NOT NULL,
    username      TEXT UNIQUE NOT NULL,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL,
    last_login    REAL,
    telegram      TEXT DEFAULT '',
    discord       TEXT DEFAULT '',
    instagram     TEXT DEFAULT '',
    deals_done    INTEGER NOT NULL DEFAULT 0,
    volume_usd    REAL NOT NULL DEFAULT 0,
    rating_sum    INTEGER NOT NULL DEFAULT 0,
    rating_count  INTEGER NOT NULL DEFAULT 0,
    banned        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS login_codes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    email       TEXT NOT NULL,
    code_hash   TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL,
    used        INTEGER NOT NULL DEFAULT 0,
    attempts    INTEGER NOT NULL DEFAULT 0,
    ip          TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_codes_email ON login_codes(email);

CREATE TABLE IF NOT EXISTS deals (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    code                TEXT UNIQUE NOT NULL,
    ticket              INTEGER NOT NULL,
    status              TEXT NOT NULL,
    details             TEXT NOT NULL DEFAULT '',
    creator_id          INTEGER NOT NULL,
    partner_id          INTEGER,
    invite_email        TEXT DEFAULT '',
    sender_id           INTEGER,
    receiver_id         INTEGER,
    role_picks          TEXT NOT NULL DEFAULT '{}',
    role_confirms       TEXT NOT NULL DEFAULT '{}',
    tos_text            TEXT NOT NULL DEFAULT '',
    tos_edits           INTEGER NOT NULL DEFAULT 0,
    tos_accepts         TEXT NOT NULL DEFAULT '{}',
    amount_usd          REAL,
    amount_litoshi      INTEGER,
    amount_proposals    TEXT NOT NULL DEFAULT '{}',
    amount_confirms     TEXT NOT NULL DEFAULT '{}',
    rate_usd            REAL,
    deposit_index       INTEGER,
    deposit_address     TEXT,
    funding_txid        TEXT DEFAULT '',
    funded_litoshi      INTEGER NOT NULL DEFAULT 0,
    confirmations       INTEGER NOT NULL DEFAULT 0,
    funded_at           REAL,
    release_confirmed   INTEGER NOT NULL DEFAULT 0,
    payout_address      TEXT DEFAULT '',
    payout_txid         TEXT DEFAULT '',
    payout_litoshi      INTEGER NOT NULL DEFAULT 0,
    platform_fee        INTEGER NOT NULL DEFAULT 0,
    network_fee         INTEGER NOT NULL DEFAULT 0,
    action              TEXT DEFAULT '',
    cancel_requests     TEXT NOT NULL DEFAULT '{}',
    dispute_reason      TEXT DEFAULT '',
    resolved_by         INTEGER,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL,
    expires_at          REAL,
    closed_at           REAL
);
CREATE INDEX IF NOT EXISTS idx_deals_status ON deals(status);
CREATE INDEX IF NOT EXISTS idx_deals_creator ON deals(creator_id);
CREATE INDEX IF NOT EXISTS idx_deals_partner ON deals(partner_id);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id    INTEGER NOT NULL,
    user_id    INTEGER,
    kind       TEXT NOT NULL,
    body       TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_deal ON events(deal_id, id);

CREATE TABLE IF NOT EXISTS ratings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id    INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    target_id  INTEGER,
    stars      INTEGER NOT NULL,
    comment    TEXT DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(deal_id, user_id)
);

CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS attachments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id      INTEGER NOT NULL,
    event_id     INTEGER,
    user_id      INTEGER NOT NULL,
    filename     TEXT NOT NULL,
    stored_name  TEXT NOT NULL,
    mime         TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL DEFAULT 'file',
    size         INTEGER NOT NULL DEFAULT 0,
    sha256       TEXT NOT NULL DEFAULT '',
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attach_deal ON attachments(deal_id, id);
CREATE INDEX IF NOT EXISTS idx_attach_event ON attachments(event_id);

CREATE TABLE IF NOT EXISTS mod_notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id    INTEGER NOT NULL,
    admin_id   INTEGER NOT NULL,
    note       TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_deal ON mod_notes(deal_id, id);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id    INTEGER,
    action      TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT '',
    target_id   TEXT NOT NULL DEFAULT '',
    detail      TEXT NOT NULL DEFAULT '',
    ip          TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_log(id DESC);
"""

# Columns added after the first release. Existing databases are upgraded in
# place - CREATE TABLE IF NOT EXISTS cannot do this on its own.
MIGRATIONS = {
    "users": [
        ("banned_reason", "TEXT NOT NULL DEFAULT ''"),
        ("banned_at", "REAL"),
        ("banned_by", "INTEGER"),
        ("avatar", "TEXT NOT NULL DEFAULT ''"),
    ],
    "deals": [
        ("last_message_at", "REAL"),
        ("deleted_at", "REAL"),
        ("deleted_by", "INTEGER"),
        ("invite_user_id", "INTEGER"),
        ("last_checked_at", "REAL"),
        # A scan window: set when someone presses "Check for payments", cleared
        # when it closes. Living in the database means a scan survives a restart
        # and is shared by both sides of the deal rather than by one browser.
        ("scan_until", "REAL"),
        ("scan_started_at", "REAL"),
        ("scan_started_by", "INTEGER"),
        ("scan_count", "INTEGER NOT NULL DEFAULT 0"),
        ("scan_error", "TEXT NOT NULL DEFAULT ''"),
    ],
}

# Indexes for the hot queries. Some cover columns that only exist once
# MIGRATIONS has run, so they are created after it rather than in SCHEMA.
INDEXES = """
-- the scan worker asks for open windows every few seconds
CREATE INDEX IF NOT EXISTS idx_deals_scan ON deals(scan_until)
    WHERE scan_until IS NOT NULL;
-- the expiry sweep
CREATE INDEX IF NOT EXISTS idx_deals_expiry ON deals(expires_at)
    WHERE expires_at IS NOT NULL;
-- invitations on the dashboard, key reveals and the wallet listing
CREATE INDEX IF NOT EXISTS idx_deals_invite ON deals(invite_user_id);
CREATE INDEX IF NOT EXISTS idx_deals_deposit ON deals(deposit_index);
-- usernames and emails are matched case-insensitively (avatars, lookups)
CREATE INDEX IF NOT EXISTS idx_users_username_lower ON users(lower(username));
CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users(lower(email));
-- the audit trail shown on a moderator's case view
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_log(target_type, target_id);
"""


def init(path: str) -> None:
    global _db_path, _initialised
    _db_path = path
    with _init_lock:
        if _initialised:
            return
        conn = get()
        # A brand-new database gets the later columns too, but that is not an
        # upgrade worth announcing - only an existing one being brought forward.
        existed = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                               "AND name = 'deals'").fetchone() is not None
        conn.executescript(SCHEMA)
        conn.commit()
        _migrate(conn, announce=existed)
        conn.executescript(INDEXES)
        conn.commit()
        _initialised = True


def _migrate(conn: sqlite3.Connection, announce: bool = True) -> None:
    """Add any columns missing from an older database, in place."""
    from . import console

    added = []
    for table, columns in MIGRATIONS.items():
        existing = {row["name"] for row in
                    conn.execute(f"PRAGMA table_info({table})")}
        if not existing:
            continue                      # table not created yet
        for name, definition in columns:
            if name in existing:
                continue
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            added.append(f"{table}.{name}")
    conn.commit()
    if added and announce:
        console.event("info", f"database upgraded: {len(added)} column(s) added",
                      ", ".join(added))


def get() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(_db_path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=8000")
        _local.conn = conn
    return conn


def query(sql: str, args: tuple = (), one: bool = False):
    cur = get().execute(sql, args)
    rows = cur.fetchall()
    cur.close()
    if one:
        return rows[0] if rows else None
    return rows


def execute(sql: str, args: tuple = ()) -> sqlite3.Cursor:
    conn = get()
    cur = conn.execute(sql, args)
    conn.commit()
    return cur


@contextmanager
def transaction():
    """Several writes that must land together or not at all. Use the yielded
    connection directly: execute() commits after every statement."""
    conn = get()
    with conn:                        # commits on success, rolls back on error
        yield conn


def placeholders(values) -> str:
    """'?,?,?' for an IN (...) clause over `values`."""
    return ",".join("?" * len(values))


def next_counter(name: str, start: int = 1000) -> int:
    conn = get()
    with conn:
        conn.execute("INSERT OR IGNORE INTO counters(name, value) VALUES (?, ?)",
                     (name, start))
        conn.execute("UPDATE counters SET value = value + 1 WHERE name = ?", (name,))
        row = conn.execute("SELECT value FROM counters WHERE name = ?", (name,)).fetchone()
    return int(row["value"])


def loads(value: str) -> dict:
    try:
        return json.loads(value or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


def dumps(value) -> str:
    return json.dumps(value, separators=(",", ":"))


def now() -> float:
    return time.time()
