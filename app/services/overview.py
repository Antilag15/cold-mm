"""Numbers for the moderator dashboard.

`platform()` reads only the database and is cached for a few seconds, so
the dashboard can refresh freely. `gas_wallets()` asks the chains and is
rate limited by its route. Amounts are summed as Python integers: base-unit
columns are TEXT because 18-decimal tokens overflow SQLite's int64.
"""
from __future__ import annotations

import threading
import time

from .. import db, runtime
from ..chains.base import ChainError
from ..domain import states
from . import health

CACHE_SECONDS = 10
DAY = 86400
SERIES_DAYS = 30
_cache: dict = {"at": 0.0, "value": None}
_lock = threading.Lock()


def platform(fresh: bool = False) -> dict:
    with _lock:
        if not fresh and _cache["value"] is not None and time.time() - _cache["at"] < CACHE_SECONDS:
            return _cache["value"]
    value = _compute()
    with _lock:
        _cache.update(at=time.time(), value=value)
    return value


def _compute() -> dict:
    config = runtime.config
    now = time.time()
    by_status = {r["status"]: r["n"] for r in db.query(
        "SELECT status, COUNT(*) AS n FROM deals WHERE deleted_at IS NULL GROUP BY status")}
    count = lambda group: sum(by_status.get(s, 0) for s in group)  # noqa: E731

    coins: dict[str, dict] = {}

    def coin(asset_id: str) -> dict:
        if asset_id not in coins:
            asset = config.asset(asset_id)
            coins[asset_id] = {
                "asset": asset_id, "symbol": asset.symbol if asset else asset_id,
                "label": asset.label if asset else asset_id,
                "network": asset.network.name if asset else "", "kind": asset.kind if asset else "",
                "deals": 0, "volume_units": 0, "volume_cents": 0, "fee_units": 0,
                "network_fee_units": 0, "held_units": 0, "held_cents": 0, "held_deals": 0}
        return coins[asset_id]

    # Released trades: what changed hands, and what the escrow earned on them.
    for r in db.query("SELECT asset, funded_units, amount_usd_cents, fee_units, network_fee_units "
                      "FROM deals WHERE status = 'completed' AND deleted_at IS NULL"):
        c = coin(r["asset"])
        asset = config.asset(r["asset"])
        c["deals"] += 1
        c["volume_units"] += _int(r["funded_units"])
        c["volume_cents"] += r["amount_usd_cents"] or 0
        c["fee_units"] += _int(r["fee_units"])
        if asset and asset.is_token:          # the flat token fee repays the gas wallet
            c["network_fee_units"] += _int(r["network_fee_units"])

    # Coins sitting at deal addresses right now.
    held_marks = db.placeholders(states.FUNDED)
    for r in db.query(f"SELECT asset, received_units, amount_usd_cents FROM deals "
                      f"WHERE status IN ({held_marks}) AND deleted_at IS NULL", tuple(states.FUNDED)):
        c = coin(r["asset"])
        c["held_units"] += _int(r["received_units"])
        c["held_cents"] += r["amount_usd_cents"] or 0
        c["held_deals"] += 1

    volume_cents = sum(c["volume_cents"] for c in coins.values())
    held_cents = sum(c["held_cents"] for c in coins.values())
    for c in coins.values():
        asset = config.asset(c["asset"])
        for key in ("volume", "fee", "network_fee", "held"):
            units = c.pop(f"{key}_units")
            c[key] = asset.fmt(units) if asset else str(units)
        c["volume_usd"] = _usd(c.pop("volume_cents"))
        c["held_usd"] = _usd(c.pop("held_cents"))

    users = db.query("SELECT COUNT(*) AS total, SUM(banned) AS banned, "
                     "SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS week, "
                     "SUM(CASE WHEN last_seen_at >= ? THEN 1 ELSE 0 END) AS active "
                     "FROM users", (now - 7 * DAY, now - DAY), one=True)
    closed = count(("completed", "refunded", "cancelled", "expired"))
    attention = db.query("SELECT j.id, j.kind, j.state, j.asset, j.attempts, j.last_error, "
                         "j.updated_at, d.code FROM payout_jobs j JOIN deals d ON d.id = j.deal_id "
                         "WHERE j.state IN ('attention', 'failed') "
                         "OR (j.state IN ('queued', 'running') AND j.last_error != '') "
                         "ORDER BY j.updated_at DESC LIMIT 20")
    from .. import worker
    heartbeat = worker.heartbeat()
    return {
        "generated_at": now,
        "counts": {
            "active": count(states.OPEN), "setup": count(states.SETUP),
            "awaiting_payment": by_status.get("awaiting_payment", 0),
            "confirming": by_status.get("confirming", 0),
            "holding": count(states.HOLDING), "disputes": by_status.get("disputed", 0),
            "cancel_requests": by_status.get("cancel_requested", 0),
            "completed": by_status.get("completed", 0), "refunded": by_status.get("refunded", 0),
            "cancelled": by_status.get("cancelled", 0), "expired": by_status.get("expired", 0),
            "closed": closed, "total": sum(by_status.values()),
            "success_rate": round(100 * by_status.get("completed", 0) / closed, 1) if closed else None,
        },
        "by_status": by_status,
        "users": {"total": users["total"] or 0, "banned": users["banned"] or 0,
                  "new_7d": users["week"] or 0, "active_24h": users["active"] or 0},
        "coins": sorted(coins.values(), key=lambda c: (-c["deals"], c["asset"])),
        "volume_usd": _usd(volume_cents),
        "held_usd": _usd(held_cents),
        "series": _series(now),
        "attention": [dict(r) for r in attention],
        "health": health.snapshot(),
        "worker": {"alive": bool(heartbeat and now - heartbeat.get("at", 0) < 90),
                   "at": heartbeat.get("at") if heartbeat else None,
                   "owner": heartbeat.get("owner") if heartbeat else None,
                   "leader": bool(heartbeat and heartbeat.get("leader"))},
        "api_calls": _api_calls(heartbeat, config),
        "network": config.NETWORK, "mock": config.MOCK_CHAINS,
    }


def _api_calls(heartbeat: dict | None, config) -> list[dict]:
    """Outbound requests per provider: the worker's (from its heartbeat -
    that is where deposit watching and payouts happen) plus this web
    process's own (price feeds, admin chain checks) when they are separate
    processes. Shows what the site costs against free API quotas."""
    from ..net import usage
    merged: dict[str, dict] = {}
    sources = [((heartbeat or {}).get("calls") or {}).get("clients") or {}]
    if not config.RUN_WORKER_IN_PROCESS:
        sources.append(usage.snapshot()["clients"])
    for clients in sources:
        for name, counts in clients.items():
            entry = merged.setdefault(name, {"client": name, "hour": 0, "total": 0})
            entry["hour"] += int(counts.get("hour", 0))
            entry["total"] += int(counts.get("total", 0))
    return sorted(merged.values(), key=lambda e: (-e["hour"], e["client"]))


def _series(now: float) -> list[dict]:
    """Deals opened and released per UTC day, and the USD they released."""
    start_day = int(now // DAY) - SERIES_DAYS + 1
    start = start_day * DAY
    days = {start_day + i: {"day": (start_day + i) * DAY, "opened": 0, "released": 0,
                            "released_usd": 0.0} for i in range(SERIES_DAYS)}
    for r in db.query("SELECT CAST(created_at / 86400 AS INTEGER) AS d, COUNT(*) AS n FROM deals "
                      "WHERE created_at >= ? AND deleted_at IS NULL GROUP BY d", (start,)):
        if r["d"] in days:
            days[r["d"]]["opened"] = r["n"]
    for r in db.query("SELECT CAST(closed_at / 86400 AS INTEGER) AS d, COUNT(*) AS n, "
                      "SUM(amount_usd_cents) AS cents FROM deals WHERE status = 'completed' "
                      "AND closed_at >= ? AND deleted_at IS NULL GROUP BY d", (start,)):
        if r["d"] in days:
            days[r["d"]].update(released=r["n"], released_usd=round((r["cents"] or 0) / 100, 2))
    return list(days.values())


def gas_wallets() -> list[dict]:
    """The EVM gas wallet on every network that has token assets: its
    native balance and whether it is below the configured minimum."""
    config = runtime.config
    seen: dict[str, dict] = {}
    for asset in config.enabled_assets():
        net = asset.network
        if asset.family != "evm" or net.id in seen:
            continue
        uses_gas = any(a.network.id == net.id and a.is_token for a in config.enabled_assets())
        entry = {"network": net.id, "name": net.name, "symbol": net.native_symbol,
                 "used_by_tokens": uses_gas, "address": None, "balance": None,
                 "minimum": _fmt_native(net.gas_wallet_min_units, net.native_decimals),
                 "low": False, "error": None, "explorer": None}
        seen[net.id] = entry
        try:
            adapter = runtime.chains.adapter(asset.id)
            entry["address"] = adapter.gas_wallet
            entry["explorer"] = adapter.address_url(adapter.gas_wallet)
            units = adapter.native_balance(adapter.gas_wallet)
            entry["balance"] = _fmt_native(units, net.native_decimals)
            entry["low"] = uses_gas and units < net.gas_wallet_min_units
        except ChainError as exc:
            entry["error"] = exc.public or "The node did not answer."
        except Exception:                      # never let one chain break the dashboard
            entry["error"] = "The node did not answer."
    return list(seen.values())


def _fmt_native(units: int, decimals: int) -> str:
    from ..domain.amounts import format_units
    return format_units(units, decimals)


def _usd(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
