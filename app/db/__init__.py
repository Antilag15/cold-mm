"""SQLite storage.

Connections run in autocommit mode; anything that must land together goes
through `transaction()`, which opens `BEGIN IMMEDIATE`. That takes SQLite's
single write lock up front, so a transaction's reads and writes are serialised
against every other writer - in this process or another one (the watcher runs
as its own process in production). It is the deal lock: read the deal inside
the transaction, decide, write, commit. Network calls never happen inside one.

Work that must only happen once the data is durable - waking live deal rooms,
sending mail - is registered with `after_commit()`.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager

from .. import log

_local = threading.local()
_db_path: str | None = None
_logger = log.get("db")

BUSY_TIMEOUT_MS = 15000


def configure(path: str) -> None:
    global _db_path
    _db_path = path


def path() -> str | None:
    return _db_path


def connect(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or _db_path, timeout=BUSY_TIMEOUT_MS / 1000,
                           isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    return conn


def get() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None or getattr(_local, "path", None) != _db_path:
        conn = connect()
        _local.conn = conn
        _local.path = _db_path
    return conn


def close_thread_connection() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        finally:
            _local.conn = None


def query(sql: str, args=(), one: bool = False):
    cur = get().execute(sql, args)
    rows = cur.fetchall()
    cur.close()
    if one:
        return rows[0] if rows else None
    return rows


def scalar(sql: str, args=(), default=None):
    row = query(sql, args, one=True)
    return row[0] if row is not None and row[0] is not None else default


def execute(sql: str, args=()) -> sqlite3.Cursor:
    """One statement. Inside transaction() it joins it; outside it is
    committed on its own (autocommit)."""
    return get().execute(sql, args)


def in_transaction() -> bool:
    return get().in_transaction


@contextmanager
def transaction():
    """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on any exception. Re-entrant:
    a nested call joins the outer transaction."""
    conn = get()
    if conn.in_transaction:
        yield conn
        return
    _local.after = []
    started = time.perf_counter()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        _local.after = []
        raise
    conn.execute("COMMIT")
    held = (time.perf_counter() - started) * 1000
    if held > 500:
        _logger.warning("write lock held for %.0f ms", held)
    callbacks, _local.after = getattr(_local, "after", []), []
    for callback in callbacks:
        try:
            callback()
        except Exception:
            _logger.exception("after-commit callback failed")


def after_commit(callback) -> None:
    """Run `callback` once the current transaction commits (immediately when
    there is none). Dropped if it rolls back."""
    if get().in_transaction:
        _local.after.append(callback)
    else:
        callback()


def placeholders(values) -> str:
    """'?,?,?' for an IN (...) clause over `values`."""
    return ",".join("?" * len(values))


def next_counter(name: str, start: int = -1) -> int:
    """Increment and return a named counter atomically. Joins the current
    transaction when there is one."""
    with transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO counters(name, value) VALUES (?, ?)", (name, start))
        conn.execute("UPDATE counters SET value = value + 1 WHERE name = ?", (name,))
        return int(conn.execute("SELECT value FROM counters WHERE name = ?",
                                (name,)).fetchone()[0])


def loads(value, default=None):
    if default is None:
        default = {}
    try:
        out = json.loads(value) if value else default
    except (json.JSONDecodeError, TypeError):
        return default
    return out if isinstance(out, type(default)) else default


def dumps(value) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)


def now() -> float:
    return time.time()


def init(db_path: str) -> None:
    configure(db_path)
    from . import migrations
    migrations.run(get())
