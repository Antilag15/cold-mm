"""Invoices and deposit detection.

The watcher (app/worker.py) calls `run_check()` for every deal whose
`next_check_at` has come. The chain is read outside any transaction; the
result is then applied under the write lock by `apply()`, which re-reads the
deal so a button press in between is never overwritten.

What a check can do to a deal
    awaiting_payment  -> confirming   a payment is seen (any depth)
                      -> expired      nothing arrived and the quote ran out;
                                      only decided by a check made *after* the
                                      expiry time, so it is never done blind
    confirming        -> funded       the confirmed amount reaches the invoice
                                      (minus UNDERPAY_TOLERANCE_PERCENT)
                      -> awaiting_payment  the seen payment vanished (reorg,
                                      double spend, replaced transaction)
                      (stays)         underpaid: the room shows the shortfall
                                      and the sender tops up the same address
    cancelled/expired -> disputed     a payment arrived late; frozen for a
                                      moderator, never silently kept or lost
    any               (flag)          a wrong token or coin was sent
"""
from __future__ import annotations

import threading
import time
from decimal import Decimal, InvalidOperation

from .. import db, log, models, runtime
from ..assets import confirmations as network_confirmations, fee_percent
from ..chains.base import ChainError, DepositState
from ..chains.registry import Chains
from ..domain import states
from ..domain.amounts import format_units, percent_of, units_to_cents, usd_to_units
from ..domain.fees import excess_units
from ..errors import Conflict, Forbidden, RateLimited
from ..net import NetError
from . import notify

MANUAL_CHECK_GAP = 10          # seconds between "Check now" presses per deal
LATE_WATCH_SECONDS = 600       # a closed deal's address: every 10 min for the first 2 h,
LATE_WATCH_TIERS = ((2 * 3600, 600), (24 * 3600, 1800))   # then 30 min to 24 h, then hourly
LATE_WATCH_SLOWEST = 3600
FAST_POLL_SECONDS = 600        # an invoice is polled at the network's pace for 10 minutes,
SLOW_POLL_CAP = 120            # then at half that pace (capped at 2 minutes)
MAX_BACKOFF = 900
FULL_SCAN_EVERY = 6            # while an invoice is empty: one cheap balance call per visit,
CROSS_NETWORK_EVERY = 6        # a full scan (and the other EVM networks) every 6th visit
_manual: dict[int, float] = {}
_manual_lock = threading.Lock()
_logger = log.get("funding")


def cfg():
    return runtime.config


def payment_uri(asset, address: str, units: int) -> str:
    """What the invoice QR code encodes: BIP21 for LTC, Solana Pay for SOL,
    EIP-681 for EVM coins and tokens (chain id included, so a wallet on the
    wrong network is told to switch)."""
    net = asset.network
    amount = format_units(units, asset.decimals)
    if asset.family == "litecoin":
        return f"litecoin:{address}?amount={amount}"
    if asset.family == "solana":
        return f"solana:{address}?amount={amount}"
    if asset.is_token:
        return f"ethereum:{asset.contract}@{net.chain_id}/transfer?address={address}&uint256={units}"
    return f"ethereum:{address}@{net.chain_id}?value={units}"


# ------------------------------------------------------------------ invoice --
def issue_invoice(deal: dict, asset, price, price_source: str) -> dict:
    """Give the deal its deposit address and the exact amount to send. Runs
    inside the caller's transaction (confirm_amount)."""
    config = cfg()
    adapter = runtime.chains.adapter(asset.id)
    index = db.next_counter(Chains.counter(asset.family))
    address = adapter.derive_address(index)
    clash = db.scalar("SELECT code FROM deals WHERE deposit_address = ? AND id != ?",
                      (address, deal["id"]))
    if clash:                          # never: the counter only goes up
        raise Conflict("Could not allocate a fresh deposit address. Try again.")
    units = usd_to_units(deal["amount_usd_cents"], price, asset.decimals, asset.invoice_decimals)
    now = time.time()
    window = config.PAYMENT_WINDOW_MINUTES * 60
    deal = models.move(
        deal, "awaiting_payment", deposit_family=asset.family, deposit_index=index,
        deposit_address=address, amount_units=str(units), price_usd=str(price),
        fee_percent=str(fee_percent(asset)), confirmations_required=adapter.required_confirmations,
        invoiced_at=now, invoice_expires_at=now + window, expires_at=None,
        next_check_at=now + min(asset.network.poll_seconds, 20), check_failures=0,
        check_error="", scan_cursor={}, flags={}, received_units="0", funded_units="0")
    amount = asset.fmt(units)
    models.event(deal["id"], "invoice", {
        "address": address, "asset": asset.id, "symbol": asset.symbol,
        "label": asset.label, "network": asset.network.name,
        "amount": amount, "amount_units": str(units), "decimals": asset.decimals,
        "amount_usd": str(deal["amount_usd_cents"] / 100),
        "rate": str(price.quantize(Decimal("0.01")) if price >= 1 else price.normalize()),
        "price_source": price_source, "sender": models.username(deal["sender_id"]),
        "expires_minutes": config.PAYMENT_WINDOW_MINUTES, "expires_at": now + window,
        "contract": asset.contract, "token": asset.is_token,
        "native_symbol": asset.network.native_symbol,
        "uri": payment_uri(asset, address, units),
        # read by transcripts rendered before the multi-coin release
        **({"amount_ltc": amount} if asset.family == "litecoin" else {}),
    })
    models.event(deal["id"], "invoice.reminder", {"sender": models.username(deal["sender_id"])})
    notify.deal_event(deal, "invoiced")
    log.event("money", f"deal {deal['code']} invoiced ${deal['amount_usd_cents'] / 100:.2f}",
              f"{amount} {asset.symbol} to {address} (index {index})", deal=deal["code"])
    return deal


# --------------------------------------------------------------- scheduling --
def watching(deal: dict, now: float | None = None) -> bool:
    now = now or time.time()
    if not deal.get("deposit_address"):
        return False
    if deal["status"] in states.WATCHED:
        return True
    return deal["status"] in states.LATE_WATCH and (deal.get("watch_until") or 0) > now


def next_delay(deal: dict, failures: int = 0) -> float | None:
    """Seconds until the next visit. Chain API quota is spent where it
    matters: at the network's pace while a buyer is most likely paying (the
    first minutes of an invoice) and while confirmations are counting, less
    often later, and rarely for a closed deal kept under watch for late
    payments."""
    if not watching(deal):
        return None
    asset = cfg().asset(deal["asset"])
    poll = asset.network.poll_seconds if asset else 60
    now = time.time()
    status = deal["status"]
    if status == "confirming":
        base = poll
    elif status == "awaiting_payment":
        age = now - (deal.get("invoiced_at") or now)
        base = poll if age < FAST_POLL_SECONDS else min(poll * 2, max(poll, SLOW_POLL_CAP))
    else:
        watched_for = cfg().LATE_PAYMENT_WATCH_HOURS * 3600 - ((deal.get("watch_until") or now) - now)
        base = next((every for until, every in LATE_WATCH_TIERS if watched_for < until),
                    LATE_WATCH_SLOWEST)
        base = max(base, poll)
    if failures:
        base = min(base * (2 ** min(failures, 6)), max(MAX_BACKOFF, base))
    return base


def check_now(deal_id: int, user) -> dict:
    """The "Check now" button: move this deal to the front of the watcher's
    queue. Rate limited per deal; the watcher does the actual lookup."""
    now = time.time()
    with _manual_lock:
        last = _manual.get(deal_id, 0)
        if now - last < MANUAL_CHECK_GAP:
            raise RateLimited("Already checking - give it a few seconds.",
                              retry_after=int(MANUAL_CHECK_GAP - (now - last)) + 1)
        _manual[deal_id] = now
        if len(_manual) > 2048:
            for key in [k for k, t in _manual.items() if now - t > 600]:
                _manual.pop(key, None)
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if user["id"] not in models.participants(deal) and not user["is_admin"]:
            raise Forbidden("You are not part of this deal.")
        if not watching(deal):
            raise Conflict("There is no payment to look for right now.")
        deal = models.update(deal, next_check_at=now)
    from .. import worker
    worker.wake()
    return deal


def schedule_now(deal_id: int) -> None:
    """Ask the watcher to look at a deal at once (internal: no rate limit)."""
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if watching(deal):
            models.update(deal, next_check_at=time.time())
    from .. import worker
    worker.wake()


# -------------------------------------------------------------------- check --
def due(limit: int = 50) -> list[int]:
    return [row["id"] for row in db.query(
        "SELECT id FROM deals WHERE next_check_at IS NOT NULL AND next_check_at <= ? "
        "AND deleted_at IS NULL ORDER BY next_check_at LIMIT ?", (time.time(), limit))]


def run_check(deal_id: int) -> None:
    """One watcher visit. Never raises for chain trouble - that is recorded
    on the deal and retried with backoff."""
    deal = models.deal_by_id(deal_id)
    if not watching(deal):
        with db.transaction():
            fresh = models.deal_by_id(deal_id)
            if not watching(fresh):
                models.update(fresh, next_check_at=None)
        return
    adapter = runtime.chains.adapter(deal["asset"], allow_disabled=True)
    started = time.time()
    cursor = dict(db.loads(deal["scan_cursor"]) or {})
    visit = int(cursor.get("visits", 0))
    cursor["visits"] = visit + 1
    with log.context(deal=deal["code"]):
        try:
            if _can_skim(deal, visit, started):
                seen = adapter.quick_received(deal["deposit_address"])
                if seen is not None and seen <= 0:
                    _skimmed(deal_id, cursor)
                    return
            state = adapter.check_deposits(deal["deposit_address"], int(deal["amount_units"] or 0),
                                           cursor, since=deal.get("invoiced_at"))
        except (ChainError, NetError) as exc:
            _record_failure(deal_id, exc)
            return
        if adapter.family == "evm" and visit % CROSS_NETWORK_EVERY == 0:
            state.wrong.extend(_other_networks(deal, adapter.asset))
        apply(deal_id, state, started)


def _can_skim(deal: dict, visit: int, now: float) -> bool:
    """May this visit be a single balance call instead of a full scan? Only
    while nothing has arrived (a deal with money always gets the full scan),
    never on the visit that decides an invoice has expired, and never on
    every FULL_SCAN_EVERY-th visit, which still looks for wrong tokens,
    other networks and keeps the scan position current."""
    if visit % FULL_SCAN_EVERY == 0 or int(deal.get("received_units") or 0) > 0:
        return False
    if deal["status"] == "awaiting_payment":
        expires = deal.get("invoice_expires_at") or 0
        return not expires or now < expires
    return deal["status"] in states.LATE_WATCH


def _skimmed(deal_id: int, cursor: dict) -> None:
    """Record an empty cheap visit and schedule the next one."""
    now = time.time()
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        delay = next_delay(deal)
        stored = dict(db.loads(deal["scan_cursor"]) or {})
        stored["visits"] = cursor.get("visits", 0)
        models.update(deal, last_checked_at=now, check_failures=0, check_error="",
                      scan_cursor=stored, next_check_at=(now + delay) if delay else None)


def _other_networks(deal: dict, asset) -> list:
    """The same EVM key controls the deal's address on every EVM chain, so a
    payment sent on the wrong network (USDT on BSC for a Polygon deal - a
    common slip) is recoverable. One balance call per other network, every
    few visits; found coins are flagged for a moderator. Never raises."""
    from ..chains.base import Deposit
    found = []
    for other in cfg().ASSETS.values():
        if (other.family != "evm" or other.network.id == asset.network.id
                or other.symbol != asset.symbol or not other.network.rpc_urls):
            continue
        try:
            balance = runtime.chains.adapter(other.id, allow_disabled=True).quick_received(
                deal["deposit_address"]) or 0
        except (ChainError, NetError):
            continue
        except Exception:
            _logger.exception("cross-network check failed for %s", other.id)
            continue
        if balance > 0:
            found.append(Deposit(ref=f"network:{other.id}", txid="", amount=balance,
                                 confirmations=0, wrong_asset=True, token=other.contract,
                                 symbol=f"{other.symbol} on {other.network.name}", asset=other.id))
    return found


def _record_failure(deal_id: int, exc: Exception) -> None:
    public = getattr(exc, "public", "") or "The blockchain could not be reached. Retrying."
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        failures = (deal["check_failures"] or 0) + 1
        delay = next_delay(deal, failures)
        models.update(deal, check_failures=failures, check_error=public[:200],
                      next_check_at=(time.time() + delay) if delay else None)
        db.after_commit(lambda: _wake_room(deal_id, "check"))
    level = log.get("funding").warning if failures >= 3 else log.get("funding").info
    level("deposit check failed (%d in a row): %s", failures, exc, extra={"deal": deal["code"]})


def _wake_room(deal_id: int, kind: str) -> None:
    from . import bus
    bus.publish(deal_id, {"event_id": 0, "kind": kind})


def _record_deposits(deal: dict, state: DepositState) -> list:
    """Upsert what the adapter saw; return wrong-asset deposits not seen before."""
    now = time.time()
    known = {row["ref"] for row in db.query("SELECT ref FROM deposits WHERE deal_id = ?",
                                            (deal["id"],))}
    fresh_wrong = []
    for dep in list(state.deposits) + list(state.wrong):
        if dep.wrong_asset and dep.ref not in known:
            fresh_wrong.append(dep)
        db.execute(
            "INSERT INTO deposits(deal_id, asset, ref, txid, amount_units, confirmations, block,"
            " wrong_asset, token, symbol, status, first_seen_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(deal_id, ref) DO UPDATE SET amount_units = excluded.amount_units,"
            " confirmations = excluded.confirmations, block = excluded.block,"
            " status = excluded.status, updated_at = excluded.updated_at",
            (deal["id"], dep.asset or deal["asset"], dep.ref, dep.txid, str(dep.amount), dep.confirmations,
             dep.block, 1 if dep.wrong_asset else 0, dep.token, dep.symbol,
             "confirmed" if dep.confirmations >= state.required else "seen", now, now))
    if deal["status"] in states.WATCHED:
        seen = {d.ref for d in state.deposits}
        for ref in known - seen - {d.ref for d in state.wrong}:
            db.execute("UPDATE deposits SET status = 'dropped', updated_at = ? "
                       "WHERE deal_id = ? AND ref = ? AND wrong_asset = 0", (now, deal["id"], ref))
    return fresh_wrong


def _money(asset, units: int, price) -> dict:
    cents = units_to_cents(units, asset.decimals, price) if price else None
    return {"amount": asset.fmt(units), "symbol": asset.symbol,
            "amount_usd": f"{cents / 100:.2f}" if cents is not None else None}


def apply(deal_id: int, state: DepositState, started_at: float) -> dict:
    config = cfg()
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        asset = config.asset(deal["asset"])
        now = time.time()
        status = deal["status"]
        base = {"last_checked_at": now, "check_failures": 0, "check_error": "",
                "scan_cursor": state.cursor or {}}
        if not watching(deal, now):
            return models.update(deal, next_check_at=None, **base)

        flags = models.json_field(deal, "flags")
        for dep in _record_deposits(deal, state):
            flags["wrong_asset"] = True
            models.event(deal["id"], "payment.wrong_asset", {
                "symbol": dep.symbol or "an unknown token", "token": dep.token,
                "amount_units": str(dep.amount), "txid": dep.txid,
                "url": runtime.chains.adapter(dep.asset or deal["asset"],
                                              allow_disabled=True).tx_url(dep.txid),
                "expected": asset.label})
            code, sym = deal["code"], dep.symbol or "unknown token"
            db.after_commit(lambda: notify.admin_alert(
                f"Wrong asset sent to {code}",
                f"{sym} ({dep.token or 'native coin'}) arrived at a {asset.label} deal address. "
                f"Recover it from the admin wallet tools.", deal_id))

        price = _price(deal)
        target = int(deal["amount_units"] or 0)
        required = state.required
        txid = state.txid or deal["funding_txid"] or ""
        adapter = runtime.chains.adapter(deal["asset"], allow_disabled=True)
        body = {"txid": txid, "url": adapter.tx_url(txid), "confirmations": state.confirmations,
                "required": required, "sender": models.username(deal["sender_id"]),
                "receiver": models.username(deal["receiver_id"])}

        # -- a closed deal's address received money: freeze it for a moderator
        if status in states.LATE_WATCH:
            if state.received > 0:
                flags["late"] = True
                deal = models.move(
                    deal, "disputed", flags=flags, funding_txid=txid,
                    received_units=str(state.received), funded_units=str(state.confirmed),
                    confirmations=state.confirmations, next_check_at=None, watch_until=None,
                    dispute_reason=f"A payment arrived after the deal was {status}. "
                                   f"A moderator will return it or settle it with both traders.",
                    **base)
                models.event(deal["id"], "payment.late", {**body, **_money(asset, state.received, price),
                                                          "previous": status})
                notify.deal_event(deal, "late")
                code = deal["code"]
                db.after_commit(lambda: notify.alert_moderators(
                    code, "the watcher", f"Late payment after the deal was {status}."))
                log.event("warn", f"late payment on {deal['code']}",
                          f"{asset.fmt(state.received)} {asset.symbol}",
                          deal=deal["code"])
                return deal
            delay = next_delay(deal)
            return models.update(deal, flags=flags, next_check_at=(now + delay) if delay else None,
                                 **base)

        # -- awaiting payment
        if status == "awaiting_payment":
            if state.received <= 0:
                expires = deal["invoice_expires_at"] or 0
                if expires and now > expires and started_at > expires:
                    deal = models.move(
                        deal, "expired", closed_at=now, flags=flags,
                        watch_until=now + config.LATE_PAYMENT_WATCH_HOURS * 3600,
                        next_check_at=now + LATE_WATCH_SECONDS, **base)
                    models.event(deal["id"], "deal.expired", {"reason": "invoice",
                                 "watch_hours": config.LATE_PAYMENT_WATCH_HOURS})
                    notify.deal_event(deal, "expired")
                    return deal
                delay = next_delay(deal)
                return models.update(deal, flags=flags, next_check_at=now + delay, **base)
            deal = models.move(deal, "confirming", funding_txid=txid,
                               received_units=str(state.received),
                               confirmations=state.confirmations, flags=flags, **base)
            models.event(deal["id"], "payment.detected", {**body, **_money(asset, state.received, price),
                         **({"amount_ltc": format_units(state.received, 8)}
                            if asset.family == "litecoin" else {})})
            notify.deal_event(deal, "payment_detected")
            log.event("money", f"payment seen for {deal['code']}",
                      f"{asset.fmt(state.received)} {asset.symbol}, "
                      f"{state.confirmations}/{required} conf", deal=deal["code"])
            status = "confirming"

        # -- confirming
        if state.received <= 0:
            deal = models.move(deal, "awaiting_payment", received_units="0", confirmations=0,
                               funding_txid="", flags=flags,
                               next_check_at=now + next_delay({**deal, "status": "awaiting_payment"}),
                               **base)
            models.event(deal["id"], "payment.dropped", {"txid": deal.get("funding_txid") or ""})
            log.event("warn", f"payment vanished on {deal['code']}", "back to awaiting payment",
                      deal=deal["code"])
            return deal

        needed = target - percent_of(target, config.UNDERPAY_TOLERANCE_PERCENT)
        if state.confirmed >= needed > 0:
            excess = excess_units(state.confirmed, target, config.OVERPAY_TOLERANCE_PERCENT)
            if excess:
                flags["overpaid"] = str(excess)
            if state.confirmed < target:
                flags["short_accepted"] = str(target - state.confirmed)
            flags.pop("shortfall", None)
            deal = models.move(deal, "funded", funded_units=str(state.confirmed),
                               received_units=str(state.received),
                               confirmations=state.confirmations, funded_at=now,
                               funding_txid=txid, next_check_at=None, flags=flags, **base)
            models.event(deal["id"], "payment.received", {**body, **_money(asset, state.confirmed, price),
                         **({"amount_ltc": format_units(state.confirmed, 8)}
                            if asset.family == "litecoin" else {})})
            if excess:
                models.event(deal["id"], "payment.overpaid", {
                    "excess": asset.fmt(excess), "symbol": asset.symbol,
                    "sender": body["sender"]})
            models.event(deal["id"], "backup.reminder", {})
            notify.deal_event(deal, "funded")
            log.event("ok", f"deal {deal['code']} funded",
                      f"{asset.fmt(state.confirmed)} {asset.symbol} held",
                      deal=deal["code"])
            return deal

        shortfall = needed - state.received
        if shortfall > 0 and state.confirmed >= state.received:
            # Everything sent so far has confirmed and it is not enough.
            if flags.get("underpaid_at") != str(state.received):
                flags["underpaid_at"] = str(state.received)
                models.event(deal["id"], "payment.underpaid", {
                    "received": asset.fmt(state.received),
                    "expected": asset.fmt(target),
                    "shortfall": asset.fmt(shortfall),
                    "symbol": asset.symbol, "address": deal["deposit_address"],
                    **({"received_ltc": format_units(state.received, 8),
                        "expected_ltc": format_units(target, 8)}
                       if asset.family == "litecoin" else {})})
                notify.deal_event(deal, "underpaid")
            flags["shortfall"] = str(shortfall)
        else:
            flags.pop("shortfall", None)
        changed = (str(state.received) != deal["received_units"]
                   or state.confirmations != deal["confirmations"])
        deal = models.update(deal, received_units=str(state.received),
                             confirmations=state.confirmations, funding_txid=txid, flags=flags,
                             next_check_at=now + next_delay(deal), **base)
        if changed:
            db.after_commit(lambda: _wake_room(deal_id, "confirmations"))
        return deal


def _price(deal: dict):
    try:
        return Decimal(deal["price_usd"]) if deal.get("price_usd") else None
    except (InvalidOperation, ValueError):
        return None


def required_confirmations(deal: dict) -> int:
    if deal.get("confirmations_required") is not None:
        return int(deal["confirmations_required"])
    asset = cfg().asset(deal["asset"])
    return network_confirmations(asset.network) if asset else 1
