"""Chain health: is each coin safe to invoice right now?

The worker runs every enabled adapter's `check_ready()` at start and every
half hour - the RPC answers with the right chain id, a token contract reports
the decimals assets.toml claims - and stores the result. A coin with a
*blocking* problem (wrong chain, wrong decimals) cannot be picked for a new
deal until it is fixed; the admin dashboard shows why. A node that is merely
unreachable does not block: the watcher retries, and nothing is lost.
"""
from __future__ import annotations

import json
import threading
import time

from .. import db, log, runtime

BLOCKING = ("decimals", "chain id")
CACHE_SECONDS = 30
_cache = {"at": 0.0, "value": {}}
_lock = threading.Lock()
_logger = log.get("health")


def run_checks() -> dict:
    """Worker: check every enabled asset (network calls)."""
    results = {}
    for asset in runtime.config.enabled_assets():
        try:
            problems = runtime.chains.adapter(asset.id).check_ready()
        except Exception as exc:                    # a check must never kill the worker
            problems = [f"{asset.id}: check failed ({type(exc).__name__}: {exc})"]
        blocked = [p for p in problems if any(word in p for word in BLOCKING)]
        results[asset.id] = {"ok": not problems, "blocked": bool(blocked),
                             "problems": problems, "at": time.time()}
        if blocked:
            log.event("error", f"{asset.id} blocked", blocked[0][:120])
            from .notify import admin_alert
            admin_alert(f"{asset.label} blocked", "; ".join(blocked)[:500])
        elif problems:
            _logger.warning("%s: %s", asset.id, "; ".join(problems))
    db.execute("INSERT INTO worker_state(name, value, updated_at) VALUES ('asset_health', ?, ?) "
               "ON CONFLICT(name) DO UPDATE SET value = excluded.value, "
               "updated_at = excluded.updated_at", (json.dumps(results), time.time()))
    with _lock:
        _cache.update(at=time.time(), value=results)
    return results


def snapshot() -> dict:
    with _lock:
        if time.time() - _cache["at"] < CACHE_SECONDS:
            return dict(_cache["value"])
    try:
        row = db.query("SELECT value FROM worker_state WHERE name = 'asset_health'", one=True)
        value = json.loads(row["value"]) if row else {}
    except Exception:
        value = {}
    with _lock:
        _cache.update(at=time.time(), value=value)
    return value


def blocked_reason(asset_id: str) -> str | None:
    entry = snapshot().get(asset_id)
    if entry and entry.get("blocked"):
        return "; ".join(entry.get("problems") or [])[:300]
    return None
