"""Operations: health endpoints, the worker's container healthcheck, the
backup tool, and the start-up warnings an operator relies on."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time

from app import db
from app.config import Config
from tests.conftest import ROOT


def _beat(at: float) -> None:
    db.execute("INSERT INTO worker_state(name, value, updated_at) VALUES ('heartbeat', ?, ?) "
               "ON CONFLICT(name) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
               (json.dumps({"at": at, "owner": "test", "leader": True}), at))


def test_healthz_readiness_needs_the_worker_but_liveness_does_not(app):
    from app import worker
    client = app.test_client()
    assert client.get("/healthz").status_code == 503               # no heartbeat yet
    live = client.get("/healthz?live=1")
    assert live.status_code == 200 and live.get_json()["ok"] is True
    _beat(time.time())
    worker._hb_cache["at"] = 0                                     # skip the 2 s cache
    ready = client.get("/healthz")
    assert ready.status_code == 200 and ready.get_json()["worker"]["alive"] is True


def test_worker_healthcheck_command(make_app, tmp_path):
    make_app()
    env = {**os.environ, "DATA_DIR": str(tmp_path / "data"), "ENV_FILE": str(tmp_path / "no.env")}

    def check() -> int:
        return subprocess.run([sys.executable, "-m", "app.worker", "--healthcheck"], cwd=ROOT,
                              env=env, capture_output=True, timeout=60).returncode

    assert check() == 1                                            # never beat
    _beat(time.time() - 300)
    assert check() == 1                                            # stale
    _beat(time.time())
    assert check() == 0


def test_backup_tool_writes_a_consistent_snapshot(make_app, tmp_path):
    make_app()
    db.execute("INSERT INTO settings(key, value, updated_at, updated_by) VALUES ('probe', '1', 0, NULL)")
    env = {**os.environ, "DATA_DIR": str(tmp_path / "data"), "ENV_FILE": str(tmp_path / "no.env")}
    out = tmp_path / "snaps"
    for _ in range(3):
        result = subprocess.run([sys.executable, "tools/backup_db.py", "--dir", str(out), "--keep", "2"],
                                cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        time.sleep(1.1)                                            # distinct timestamps
    snaps = sorted(out.iterdir())
    assert len(snaps) == 2                                         # --keep honoured
    conn = sqlite3.connect(snaps[-1])
    try:
        assert conn.execute("SELECT value FROM settings WHERE key = 'probe'").fetchone() == ("1",)
    finally:
        conn.close()


def test_obsolete_settings_are_named_at_start(make_app, monkeypatch):
    make_app()
    monkeypatch.setenv("SCAN_WINDOW_SECONDS", "600")
    warnings = Config().problems()[1]
    assert any(w.startswith("SCAN_WINDOW_SECONDS is no longer used") for w in warnings)


def test_production_warns_without_a_trusted_proxy(make_app, monkeypatch):
    make_app()
    for key, value in {"APP_ENV": "production", "MOCK_CHAINS": "false", "BASE_URL": "https://e.example",
                       "SMTP_HOST": "localhost", "TRUSTED_PROXIES": "0",
                       "LTC_MNEMONIC": " ".join(["abandon"] * 11 + ["about"])}.items():
        monkeypatch.setenv(key, value)
    errors, warnings = Config().problems()
    assert errors == []
    assert any(w.startswith("TRUSTED_PROXIES is 0") for w in warnings)


def test_existing_database_is_copied_before_an_upgrade(make_app, tmp_path, monkeypatch):
    make_app()
    from app.db import migrations
    db.execute("INSERT INTO settings(key, value, updated_at, updated_by) VALUES ('probe', 'x', 0, NULL)")
    monkeypatch.setattr(migrations, "MIGRATIONS",
                        [*migrations.MIGRATIONS, (99, "test step", lambda conn: None)])
    assert migrations.run(db.get()) == [99]
    copies = list((tmp_path / "data" / "backups").glob("pre-upgrade-v99-*.sqlite3"))
    assert len(copies) == 1
    conn = sqlite3.connect(copies[0])
    try:
        assert conn.execute("SELECT value FROM settings WHERE key = 'probe'").fetchone() == ("x",)
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone() == (2,)
    finally:
        conn.close()
    assert migrations.run(db.get()) == []                          # nothing pending, no copy
    assert len(list((tmp_path / "data" / "backups").glob("pre-upgrade-*"))) == 1


def test_brand_new_database_is_not_copied(make_app, tmp_path):
    make_app()
    assert not (tmp_path / "data" / "backups").exists()
