"""Shared state for the mock chains (MOCK_CHAINS=true, and the test suite).

One JSON document per chain in a small SQLite file, updated under
BEGIN IMMEDIATE, so the web process (which credits a simulated deposit) and a
separate worker process (which watches for it) always agree.
"""
from __future__ import annotations

import json
import sqlite3
import threading


class MockStore:
    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        with self._conn() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS chains (name TEXT PRIMARY KEY, state TEXT NOT NULL)")

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=15, isolation_level=None,
                                   check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            self._local.conn = conn
        return conn

    def read(self, name: str) -> dict:
        row = self._conn().execute("SELECT state FROM chains WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0]) if row else {}

    def update(self, name: str, apply):
        """Run apply(state) on the current document and store the result
        atomically. Returns whatever apply returns."""
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT state FROM chains WHERE name = ?", (name,)).fetchone()
            state = json.loads(row[0]) if row else {}
            result = apply(state)
            conn.execute("INSERT INTO chains(name, state) VALUES (?, ?) "
                         "ON CONFLICT(name) DO UPDATE SET state = excluded.state",
                         (name, json.dumps(state)))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return result
