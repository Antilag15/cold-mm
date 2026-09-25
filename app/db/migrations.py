"""Numbered, forward-only schema migrations.

`schema_migrations` records what has run. Each migration runs inside one
transaction (SQLite DDL is transactional), so a failure leaves the database
exactly as it was. Migration 1 is the pre-multi-coin schema and is idempotent,
which is how an existing database created before this table existed is
brought under version control without losing anything.
"""
from __future__ import annotations

import os
import sqlite3
import time

from .. import log

_logger = log.get("db")

BASELINE = """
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

BASELINE_COLUMNS = {
    "users": [("banned_reason", "TEXT NOT NULL DEFAULT ''"), ("banned_at", "REAL"),
              ("banned_by", "INTEGER"), ("avatar", "TEXT NOT NULL DEFAULT ''")],
    "deals": [("last_message_at", "REAL"), ("deleted_at", "REAL"), ("deleted_by", "INTEGER"),
              ("invite_user_id", "INTEGER"), ("last_checked_at", "REAL"),
              ("scan_until", "REAL"), ("scan_started_at", "REAL"),
              ("scan_started_by", "INTEGER"), ("scan_count", "INTEGER NOT NULL DEFAULT 0"),
              ("scan_error", "TEXT NOT NULL DEFAULT ''")],
}

BASELINE_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_deals_scan ON deals(scan_until) WHERE scan_until IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_deals_expiry ON deals(expires_at) WHERE expires_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_deals_invite ON deals(invite_user_id);
CREATE INDEX IF NOT EXISTS idx_deals_deposit ON deals(deposit_index);
CREATE INDEX IF NOT EXISTS idx_users_username_lower ON users(lower(username));
CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users(lower(email));
CREATE INDEX IF NOT EXISTS idx_audit_target ON audit_log(target_type, target_id);
"""


def _columns(conn, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_columns(conn, table: str, columns) -> None:
    existing = _columns(conn, table)
    for name, definition in columns:
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def _statements(script: str):
    for statement in script.split(";"):
        if statement.strip():
            yield statement


def m001_baseline(conn: sqlite3.Connection) -> None:
    for statement in _statements(BASELINE):
        conn.execute(statement)
    for table, columns in BASELINE_COLUMNS.items():
        _add_columns(conn, table, columns)
    for statement in _statements(BASELINE_INDEXES):
        conn.execute(statement)


def m002_multi_asset(conn: sqlite3.Connection) -> None:
    """Multi-coin escrow, the automatic watcher, queued payouts, notifications.

    Amounts move from INTEGER litoshi columns to TEXT base units: an
    18-decimal token overflows SQLite's 64-bit integers at ~9.2 whole tokens."""
    _add_columns(conn, "deals", [
        ("asset", "TEXT NOT NULL DEFAULT 'LTC'"),
        ("deposit_family", "TEXT"),
        ("amount_usd_cents", "INTEGER"),
        ("amount_units", "TEXT"),
        ("received_units", "TEXT NOT NULL DEFAULT '0'"),
        ("funded_units", "TEXT NOT NULL DEFAULT '0'"),
        ("payout_units", "TEXT NOT NULL DEFAULT '0'"),
        ("fee_units", "TEXT NOT NULL DEFAULT '0'"),
        ("network_fee_units", "TEXT NOT NULL DEFAULT '0'"),
        ("price_usd", "TEXT"),
        ("fee_percent", "TEXT"),
        ("confirmations_required", "INTEGER"),
        ("invoiced_at", "REAL"),
        ("invoice_expires_at", "REAL"),
        ("next_check_at", "REAL"),
        ("check_failures", "INTEGER NOT NULL DEFAULT 0"),
        ("check_error", "TEXT NOT NULL DEFAULT ''"),
        ("watch_until", "REAL"),
        ("scan_cursor", "TEXT NOT NULL DEFAULT '{}'"),
        ("flags", "TEXT NOT NULL DEFAULT '{}'"),
        ("excess_choice", "TEXT NOT NULL DEFAULT ''"),
        ("excess_address", "TEXT NOT NULL DEFAULT ''"),
        ("version", "INTEGER NOT NULL DEFAULT 0"),
    ])
    _add_columns(conn, "users", [("last_seen_at", "REAL")])

    conn.execute("""
        UPDATE deals SET
          amount_units = CASE WHEN amount_litoshi IS NOT NULL
                              THEN CAST(amount_litoshi AS TEXT) END,
          received_units = CAST(COALESCE(funded_litoshi, 0) AS TEXT),
          funded_units = CAST(CASE WHEN funded_at IS NOT NULL
                                   THEN COALESCE(funded_litoshi, 0) ELSE 0 END AS TEXT),
          payout_units = CAST(COALESCE(payout_litoshi, 0) AS TEXT),
          fee_units = CAST(COALESCE(platform_fee, 0) AS TEXT),
          network_fee_units = CAST(COALESCE(network_fee, 0) AS TEXT),
          amount_usd_cents = CASE WHEN amount_usd IS NOT NULL
                                  THEN CAST(ROUND(amount_usd * 100) AS INTEGER) END,
          price_usd = CASE WHEN rate_usd IS NOT NULL THEN CAST(rate_usd AS TEXT) END,
          deposit_family = CASE WHEN deposit_index IS NOT NULL THEN 'litecoin' END,
          invoiced_at = CASE WHEN deposit_index IS NOT NULL THEN created_at END,
          invoice_expires_at = CASE WHEN status IN ('awaiting_payment', 'confirming')
                                    THEN COALESCE(expires_at, updated_at) END
    """)
    # Amount proposals were stored as float dollars; they are integer cents now.
    for row in conn.execute("SELECT id, amount_proposals FROM deals "
                            "WHERE amount_proposals NOT IN ('', '{}')").fetchall():
        import json
        try:
            proposals = json.loads(row["amount_proposals"])
            fixed = {k: int(round(float(v) * 100)) for k, v in proposals.items()}
        except (ValueError, TypeError, AttributeError):
            fixed = {}
        conn.execute("UPDATE deals SET amount_proposals = ? WHERE id = ?",
                     (json.dumps(fixed), row["id"]))
    # Open invoices from before the watcher existed are checked straight away.
    conn.execute("UPDATE deals SET next_check_at = 0 "
                  "WHERE status IN ('awaiting_payment', 'confirming') AND deposit_address IS NOT NULL")

    conn.execute("DROP INDEX IF EXISTS idx_deals_scan")
    conn.execute("DROP INDEX IF EXISTS idx_deals_deposit")
    for column in ("scan_until", "scan_started_at", "scan_started_by", "scan_count",
                   "scan_error", "amount_litoshi", "funded_litoshi", "payout_litoshi",
                   "platform_fee", "network_fee", "rate_usd", "amount_usd"):
        if column in _columns(conn, "deals"):
            conn.execute(f"ALTER TABLE deals DROP COLUMN {column}")
    for column in ("deals_done", "volume_usd"):
        if column in _columns(conn, "users"):
            conn.execute(f"ALTER TABLE users DROP COLUMN {column}")

    for statement in _statements("""
    CREATE TABLE IF NOT EXISTS deposits (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        deal_id        INTEGER NOT NULL,
        asset          TEXT NOT NULL,
        ref            TEXT NOT NULL,
        txid           TEXT NOT NULL,
        amount_units   TEXT NOT NULL,
        confirmations  INTEGER NOT NULL DEFAULT 0,
        block          INTEGER,
        wrong_asset    INTEGER NOT NULL DEFAULT 0,
        token          TEXT NOT NULL DEFAULT '',
        symbol         TEXT NOT NULL DEFAULT '',
        status         TEXT NOT NULL DEFAULT 'seen',
        first_seen_at  REAL NOT NULL,
        updated_at     REAL NOT NULL,
        UNIQUE(deal_id, ref)
    );
    CREATE INDEX IF NOT EXISTS idx_deposits_deal ON deposits(deal_id);
    CREATE TABLE IF NOT EXISTS payout_jobs (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        deal_id         INTEGER NOT NULL,
        kind            TEXT NOT NULL,
        asset           TEXT NOT NULL,
        from_index      INTEGER NOT NULL,
        from_address    TEXT NOT NULL,
        spec            TEXT NOT NULL,
        state           TEXT NOT NULL,
        attempts        INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL NOT NULL DEFAULT 0,
        last_error      TEXT NOT NULL DEFAULT '',
        result          TEXT NOT NULL DEFAULT '{}',
        requested_by    INTEGER,
        created_at      REAL NOT NULL,
        updated_at      REAL NOT NULL,
        finished_at     REAL
    );
    CREATE INDEX IF NOT EXISTS idx_jobs_state ON payout_jobs(state, next_attempt_at);
    CREATE INDEX IF NOT EXISTS idx_jobs_deal ON payout_jobs(deal_id);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_one_active ON payout_jobs(deal_id)
        WHERE state IN ('queued', 'running', 'attention');
    CREATE TABLE IF NOT EXISTS payout_txs (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id        INTEGER NOT NULL,
        seq           INTEGER NOT NULL,
        attempt       INTEGER NOT NULL DEFAULT 0,
        purpose       TEXT NOT NULL,
        network       TEXT NOT NULL,
        from_address  TEXT NOT NULL,
        txid          TEXT NOT NULL,
        raw           TEXT NOT NULL,
        nonce         INTEGER,
        meta          TEXT NOT NULL DEFAULT '{}',
        status        TEXT NOT NULL,
        confirmations INTEGER NOT NULL DEFAULT 0,
        error         TEXT NOT NULL DEFAULT '',
        created_at    REAL NOT NULL,
        updated_at    REAL NOT NULL,
        UNIQUE(job_id, seq, attempt)
    );
    CREATE INDEX IF NOT EXISTS idx_ptx_job ON payout_txs(job_id, seq);
    CREATE TABLE IF NOT EXISTS notifications (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     INTEGER NOT NULL,
        deal_id     INTEGER,
        kind        TEXT NOT NULL,
        title       TEXT NOT NULL,
        body        TEXT NOT NULL DEFAULT '',
        created_at  REAL NOT NULL,
        read_at     REAL
    );
    CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, id);
    CREATE INDEX IF NOT EXISTS idx_notif_unread ON notifications(user_id) WHERE read_at IS NULL;
    CREATE TABLE IF NOT EXISTS settings (
        key         TEXT PRIMARY KEY,
        value       TEXT NOT NULL,
        updated_at  REAL NOT NULL,
        updated_by  INTEGER
    );
    CREATE TABLE IF NOT EXISTS worker_state (
        name        TEXT PRIMARY KEY,
        value       TEXT NOT NULL,
        updated_at  REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_deals_code_nocase ON deals(code COLLATE NOCASE);
    CREATE INDEX IF NOT EXISTS idx_deals_sender ON deals(sender_id);
    CREATE INDEX IF NOT EXISTS idx_deals_receiver ON deals(receiver_id);
    CREATE INDEX IF NOT EXISTS idx_deals_updated ON deals(updated_at);
    CREATE INDEX IF NOT EXISTS idx_deals_asset ON deals(asset, status);
    CREATE INDEX IF NOT EXISTS idx_deals_watch ON deals(next_check_at)
        WHERE next_check_at IS NOT NULL;
    CREATE UNIQUE INDEX IF NOT EXISTS idx_deals_address ON deals(deposit_family, deposit_index)
        WHERE deposit_index IS NOT NULL;
    CREATE INDEX IF NOT EXISTS idx_codes_email_time ON login_codes(email, created_at);
    """):
        conn.execute(statement)


MIGRATIONS = [
    (1, "baseline schema", m001_baseline),
    (2, "multi-asset escrow, watcher, payout jobs, notifications", m002_multi_asset),
]


def snapshot_before_upgrade(conn: sqlite3.Connection, version: int) -> str | None:
    """Copy a database that already holds data before migrating it, into
    backups/ next to it. A failed or unwanted upgrade can then be undone by
    putting the copy back. The database holds no keys or seeds."""
    row = conn.execute("PRAGMA database_list").fetchone()
    path = row[2] if row else ""
    if not path or not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                                    "AND name = 'users'").fetchone():
        return None                     # in-memory or brand new: nothing to protect
    directory = os.path.join(os.path.dirname(path), "backups")
    os.makedirs(directory, exist_ok=True)
    target = os.path.join(directory, f"pre-upgrade-v{version}-{time.strftime('%Y%m%d-%H%M%S')}.sqlite3")
    copy = sqlite3.connect(target)
    try:
        conn.backup(copy)
    finally:
        copy.close()
    _logger.warning("database copied to %s before upgrading it to version %d", target, version)
    return target


def run(conn: sqlite3.Connection) -> list[int]:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                 "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at REAL NOT NULL)")
    done = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    applied = []
    pending = [version for version, _, _ in MIGRATIONS if version not in done]
    if pending:
        snapshot_before_upgrade(conn, pending[0])
    for version, name, migrate in MIGRATIONS:
        if version in done:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Another process may have applied it while this one waited.
            if conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?",
                            (version,)).fetchone():
                conn.execute("ROLLBACK")
                continue
            migrate(conn)
            conn.execute("INSERT INTO schema_migrations(version, name, applied_at) VALUES (?,?,?)",
                         (version, name, time.time()))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        applied.append(version)
        _logger.info("database migrated to version %d (%s)", version, name)
    return applied
