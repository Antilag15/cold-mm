"""Runtime settings an admin can change without a restart.

Currently: an asset's escrow fee (`fee_percent.<ASSET>`) and a network's
confirmation depth (`confirmations.<network>`). Values are cached for a few
seconds, so a change reaches the worker process without a restart and without
a query per lookup. Every change is written to the audit log by the caller.
"""
from __future__ import annotations

import sqlite3
import threading
import time

from .. import db

TTL = 5.0
_lock = threading.Lock()
_cache: dict = {"at": 0.0, "values": {}}


def _load() -> dict:
    if db.path() is None:
        return {}
    try:
        return {row["key"]: row["value"] for row in db.query("SELECT key, value FROM settings")}
    except sqlite3.Error:
        return {}                     # before the migration created the table


def all_values() -> dict:
    with _lock:
        if time.time() - _cache["at"] > TTL:
            _cache["values"] = _load()
            _cache["at"] = time.time()
        return dict(_cache["values"])


def get(key: str, default=None):
    return all_values().get(key, default)


def put(key: str, value, admin_id: int | None) -> None:
    if value is None:
        db.execute("DELETE FROM settings WHERE key = ?", (key,))
    else:
        db.execute("INSERT INTO settings(key, value, updated_at, updated_by) VALUES (?,?,?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                   "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
                   (key, str(value), time.time(), admin_id))
    invalidate()


def invalidate() -> None:
    with _lock:
        _cache["at"] = 0.0
