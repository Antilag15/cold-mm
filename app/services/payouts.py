"""Release, refund and the payout executor.

    funded -> release_confirm -> payout_address -> paying -> completed
    (both cancel) ----------------> payout_address -> paying -> refunded

Idempotency is structural, not a matter of disabling a button:

  1. `confirm()` flips payout_address -> paying and inserts the payout job in
     one transaction. A unique index allows one active job per deal, so a
     double click, two tabs or two moderators cannot create a second one.
  2. The worker asks the chain adapter for the next signed transaction and
     stores the signed bytes *before* broadcasting them.
  3. Broadcasting stored bytes is idempotent (same txid). After a crash the
     executor re-broadcasts what it stored; it never signs a second payment.
  4. The deal is settled only when every step has landed (EVM and Solana
     transactions can still fail on chain; a Litecoin transaction spending
     only our own coins cannot, so it counts once a node accepts it).
"""
from __future__ import annotations

import time
from decimal import Decimal

from .. import db, log, models, runtime
from ..chains.base import ChainError, PayoutJobView, PayoutTxView
from ..domain.fees import PayoutSpec
from ..errors import Conflict, Forbidden, ValidationError
from ..net import NetError
from . import notify

POLL_SECONDS = 4               # while a payout transaction is in flight
WAIT_FUNDS_SECONDS = 20        # funds still confirming
UNKNOWN_REBROADCAST = 90       # a tx the node forgot is pushed again after this
MAX_RETRIES = 25               # then a human looks at it
ALERT_EVERY = 72               # operator-fixable waits re-alert about every 6 hours
VALUE_PURPOSES = ("payout", "fee", "excess")
_logger = log.get("payouts")


def cfg():
    return runtime.config


def _adapter(deal_or_asset: str):
    return runtime.chains.adapter(deal_or_asset, allow_disabled=True)


def recipient_of(deal: dict):
    return deal["receiver_id"] if deal["action"] == "release" else deal["sender_id"]


# ------------------------------------------------------------------ release --
def request_release(deal_id: int, user) -> dict:
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if deal["status"] != "funded":
            raise Conflict("Funds are not in the escrow release stage.")
        if user["id"] != deal["sender_id"]:
            raise Forbidden("Only the sender can release the funds.")
        deal = models.move(deal, "release_confirm", action="release")
        models.event(deal["id"], "release.requested", {
            "user": user["username"], "receiver": models.username(deal["receiver_id"])}, user["id"])
        return deal


def cancel_release(deal_id: int, user) -> dict:
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if deal["status"] != "release_confirm":
            raise Conflict("Nothing to go back from.")
        if user["id"] != deal["sender_id"]:
            raise Forbidden("Only the sender can change the release.")
        deal = models.move(deal, "funded", action="")
        models.event(deal["id"], "release.aborted", {"user": user["username"]}, user["id"])
        return deal


def overpaid_units(deal: dict) -> int:
    flags = models.json_field(deal, "flags")
    try:
        return int(flags.get("overpaid") or 0)
    except (TypeError, ValueError):
        return 0


def final_release(deal_id: int, user, excess_choice: str = "", excess_address: str = "") -> dict:
    """The sender's final word. When the deal was overpaid beyond the
    tolerance they also decide where the excess goes."""
    excess_choice = str(excess_choice or "").strip().lower()
    excess_address = str(excess_address or "").strip()
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if deal["status"] != "release_confirm":
            raise Conflict("Release is not pending confirmation.")
        if user["id"] != deal["sender_id"]:
            raise Forbidden("Only the sender can confirm the release.")
        fields = {"release_confirmed": 1, "action": "release", "payout_address": "",
                  "excess_choice": "", "excess_address": ""}
        if overpaid_units(deal):
            if excess_choice not in ("receiver", "return"):
                raise ValidationError("You sent more than the invoice. Choose whether the extra "
                                      "goes to the receiver or back to you.")
            fields["excess_choice"] = excess_choice
            if excess_choice == "return":
                fields["excess_address"] = _checked_address(deal, excess_address,
                                                            "your return address")
        deal = models.move(deal, "payout_address", **fields)
        models.event(deal["id"], "release.confirmed", {
            "user": user["username"], "receiver": models.username(deal["receiver_id"]),
            "excess": excess_choice or None}, user["id"])
        models.event(deal["id"], "payout.prompt", {
            "who": models.username(deal["receiver_id"]), "action": "Release"})
        return deal


# ------------------------------------------------------------ payout address --
def _checked_address(deal: dict, address: str, what: str = "that address",
                     asset_id: str | None = None) -> str:
    asset = cfg().asset(asset_id or deal["asset"])
    check = _adapter(asset.id).validate_address(address)
    if not check.ok:
        raise ValidationError(check.message or f"That is not a valid {asset.network.name} address.")
    normalised = check.address
    if normalised.lower() == (deal["deposit_address"] or "").lower():
        raise ValidationError("That is the escrow deposit address, not your wallet.")
    if db.scalar("SELECT 1 FROM deals WHERE lower(deposit_address) = lower(?)", (normalised,)):
        raise ValidationError(f"{what.capitalize()} is an escrow deposit address. "
                              f"Use your own wallet.")
    contracts = {a.contract.lower() for a in cfg().ASSETS.values() if a.contract}
    if normalised.lower() in contracts:
        raise ValidationError("That is a token contract, not a wallet address.")
    return normalised


def submit_address(deal_id: int, user, address: str) -> dict:
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if deal["status"] != "payout_address":
            raise Conflict("The deal is not waiting for a payout address.")
        if user["id"] != recipient_of(deal) and not user["is_admin"]:
            raise Forbidden("Only the party being paid provides the payout address.")
        normalised = _checked_address(deal, address)
        check = _adapter(deal["asset"]).validate_address(normalised)
        asset = cfg().asset(deal["asset"])
        deal = models.update(deal, payout_address=normalised)
        models.event(deal["id"], "payout.address", {
            "address": normalised, "type": check.kind, "network": asset.network.name,
            "symbol": asset.symbol,
            "action": "Release" if deal["action"] == "release" else "Refund"}, user["id"])
        return deal


# ------------------------------------------------------------------- queue --
def _spec(deal: dict, kind: str, recipient: str, asset_id: str | None = None,
          token_contract: str = "") -> PayoutSpec:
    asset = cfg().asset(asset_id or deal["asset"])
    return PayoutSpec(
        kind=kind, recipient=recipient, invoice_units=int(deal["amount_units"] or 0),
        fee_percent=Decimal(deal["fee_percent"] or "0"),
        fee_address=cfg().fee_address(asset.family),
        network_fee_units=asset.network_fee_units if asset.is_token else 0,
        is_token=asset.is_token or bool(token_contract),
        excess_choice=deal["excess_choice"] or "",
        excess_address=deal["excess_address"] or "",
        overpay_tolerance=cfg().OVERPAY_TOLERANCE_PERCENT,
        dust_units=_adapter(asset.id).dust_units(), token_contract=token_contract)


def _queue(deal: dict, kind: str, recipient: str, requested_by: int | None,
           asset_id: str | None = None, token_contract: str = "") -> int:
    """Insert the job. Caller holds the transaction."""
    now = time.time()
    asset_id = asset_id or deal["asset"]
    try:
        cur = db.execute(
            "INSERT INTO payout_jobs(deal_id, kind, asset, from_index, from_address, spec, state,"
            " requested_by, created_at, updated_at, next_attempt_at)"
            " VALUES (?,?,?,?,?,?,'queued',?,?,?,?)",
            (deal["id"], kind, asset_id, deal["deposit_index"], deal["deposit_address"],
             db.dumps(_spec(deal, kind, recipient, asset_id, token_contract).to_json()),
             requested_by, now, now, now))
    except Exception as exc:
        if "UNIQUE" in str(exc):
            raise Conflict("A payout is already in progress for this deal.") from None
        raise
    return cur.lastrowid


def confirm(deal_id: int, user) -> dict:
    """Recipient (or a moderator) confirms the address: the payout is queued."""
    with db.transaction():
        deal = models.deal_by_id(deal_id)
        if deal["status"] == "paying":
            raise Conflict("The payout is already being sent.")
        if deal["status"] != "payout_address":
            raise Conflict("The deal is not waiting for a payout.")
        if user["id"] != recipient_of(deal) and not user["is_admin"]:
            raise Forbidden("Only the party being paid confirms the payout.")
        if not deal["payout_address"]:
            raise ValidationError("Submit a payout address first.")
        kind = "release" if deal["action"] == "release" else "refund"
        deal = models.move(deal, "paying")
        job_id = _queue(deal, kind, deal["payout_address"], user["id"])
        asset = cfg().asset(deal["asset"])
        models.event(deal["id"], "payout.processing", {
            "address": deal["payout_address"], "symbol": asset.symbol,
            "network": asset.network.name, "job": job_id})
    from .. import worker
    worker.wake()
    return deal


def queue_recovery(deal: dict, address: str, admin, asset_id: str | None = None,
                   token_contract: str = "") -> int:
    """Moderator sweep of funds found at a deal's address that the deal
    itself will not pay out: a stray deposit after the deal closed, a coin
    sent on the wrong EVM network (`asset_id` of that network - the deal's
    key controls the same address there), or a wrong token
    (`token_contract`). Does not change the deal's status."""
    asset_id = asset_id or deal["asset"]
    target = cfg().asset(asset_id)
    if target is None or target.family != (deal["deposit_family"] or cfg().asset(deal["asset"]).family):
        raise ValidationError("Funds can only be recovered on a chain that uses the deal's key.")
    if token_contract and target.family != "evm":
        raise ValidationError("Token recovery by contract is only possible on EVM chains.")
    normalised = _checked_address(deal, address, asset_id=asset_id)
    with db.transaction():
        job_id = _queue(deal, "recovery", normalised, admin["id"], asset_id, token_contract.lower())
        models.event(deal["id"], "recovery.queued", {"address": normalised, "asset": asset_id,
                                                     "moderator": admin["username"]}, admin["id"])
    from .. import worker
    worker.wake()
    return job_id


# ---------------------------------------------------------------- executor --
def _job_view(job) -> PayoutJobView:
    txs = [PayoutTxView(seq=r["seq"], purpose=r["purpose"], txid=r["txid"], raw=r["raw"],
                        status=r["status"], confirmations=r["confirmations"], nonce=r["nonce"],
                        meta=db.loads(r["meta"]), created_at=r["created_at"])
           for r in db.query("SELECT * FROM payout_txs WHERE job_id = ? ORDER BY seq, attempt",
                             (job["id"],))]
    return PayoutJobView(id=job["id"], kind=job["kind"], from_index=job["from_index"],
                         from_address=job["from_address"],
                         spec=PayoutSpec.from_json(db.loads(job["spec"])), txs=txs)


def due_jobs(limit: int = 10) -> list[int]:
    return [r["id"] for r in db.query(
        "SELECT id FROM payout_jobs WHERE state IN ('queued', 'running') AND next_attempt_at <= ? "
        "ORDER BY id LIMIT ?", (time.time(), limit))]


def _set_tx(job_id: int, seq: int, txid: str, **fields) -> None:
    fields["updated_at"] = time.time()
    assignments = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE payout_txs SET {assignments} WHERE job_id = ? AND seq = ? AND txid = ?",
               (*fields.values(), job_id, seq, txid))


def _set_job(job_id: int, **fields) -> None:
    fields["updated_at"] = time.time()
    assignments = ", ".join(f"{k} = ?" for k in fields)
    db.execute(f"UPDATE payout_jobs SET {assignments} WHERE id = ?", (*fields.values(), job_id))


def advance(job_id: int) -> str:
    """Move one payout job forward as far as it can go without waiting.
    Returns the job's state afterwards."""
    job = db.query("SELECT * FROM payout_jobs WHERE id = ?", (job_id,), one=True)
    if job is None or job["state"] not in ("queued", "running"):
        return job["state"] if job else "missing"
    deal = models.deal_by_id(job["deal_id"])
    adapter = _adapter(job["asset"])
    with log.context(deal=deal["code"], job=job_id):
        if job["state"] == "queued":
            _set_job(job_id, state="running")
        try:
            for _ in range(8):                      # a few steps per visit at most
                view = _job_view(job)
                waiting = _drive(job_id, view, adapter)
                if waiting:
                    _set_job(job_id, next_attempt_at=time.time() + POLL_SECONDS, last_error="")
                    return "running"
                planned = adapter.next_payout_txs(_job_view(job))
                if planned is None:
                    _finish(job_id)
                    return "done"
                if not planned:
                    _set_job(job_id, next_attempt_at=time.time() + WAIT_FUNDS_SECONDS)
                    return "running"
                _store(job_id, view, planned, adapter)
            return "running"
        except (ChainError, NetError) as exc:
            return _failure(job_id, exc)


def _store(job_id: int, view: PayoutJobView, planned, adapter) -> None:
    """Persist signed transactions before any of them is broadcast."""
    seq = max((t.seq for t in view.txs), default=-1) + 1
    now = time.time()
    with db.transaction():
        for offset, tx in enumerate(planned):
            db.execute(
                "INSERT INTO payout_txs(job_id, seq, attempt, purpose, network, from_address, txid,"
                " raw, nonce, meta, status, created_at, updated_at)"
                " VALUES (?,?,0,?,?,?,?,?,?,?,'signed',?,?)",
                (job_id, seq + offset, tx.purpose, adapter.network.id, tx.from_address, tx.txid,
                 tx.raw, tx.nonce, db.dumps(tx.meta), now, now))
    for tx in planned:
        _logger.info("signed %s tx %s", tx.purpose, tx.txid)


def _drive(job_id: int, view: PayoutJobView, adapter) -> bool:
    """Broadcast / follow every live transaction. True while any of them is
    still in flight."""
    settle = adapter.settle_confirmations()
    in_flight = False
    for tx in view.live():
        if tx.status in ("confirmed", "failed"):
            if tx.status == "failed":
                raise ChainError(f"{tx.purpose} transaction {tx.txid} failed on chain",
                                 public="A payout transaction failed on chain.", retryable=False)
            continue
        if tx.status == "signed":
            try:
                pushed = adapter.broadcast(tx)
            except ChainError:
                # Refused - perhaps only because it is already in a block
                # (a crash after the broadcast, before it was recorded), or
                # because it expired unsent (Solana), which is safe to re-plan.
                state = adapter.tx_status(tx).state
                if state == "dropped":
                    _set_tx(job_id, tx.seq, tx.txid, status="dropped")
                    continue
                if state not in ("pending", "confirmed"):
                    raise
                pushed = tx.txid
            if pushed and pushed != tx.txid:
                _logger.warning("node reported txid %s for stored %s", pushed, tx.txid)
            _set_tx(job_id, tx.seq, tx.txid, status="broadcast")
            tx.status = "broadcast"
            _logger.info("broadcast %s tx %s", tx.purpose, tx.txid)
        status = adapter.tx_status(tx)
        settled = ((status.state == "confirmed" and status.confirmations >= settle)
                   or (settle == 0 and status.state in ("pending", "confirmed")))
        if settled:
            fields = {"status": "confirmed", "confirmations": status.confirmations}
            if status.meta:
                fields["meta"] = db.dumps({**tx.meta, **status.meta})
            _set_tx(job_id, tx.seq, tx.txid, **fields)
            continue
        if status.state == "failed":
            _set_tx(job_id, tx.seq, tx.txid, status="failed", error=status.error[:300])
            raise ChainError(f"{tx.purpose} transaction {tx.txid} failed: {status.error}",
                             public="A payout transaction failed on chain.", retryable=False)
        if status.state == "dropped":
            # Only adapters for which re-planning is provably safe report
            # "dropped" (Solana: blockhash expired and the tx never landed).
            _set_tx(job_id, tx.seq, tx.txid, status="dropped")
            continue
        if status.state == "unknown" and time.time() - tx.created_at > UNKNOWN_REBROADCAST:
            try:
                adapter.broadcast(tx)
            except ChainError as exc:
                _logger.info("rebroadcast of %s refused: %s", tx.txid, exc)
        _set_tx(job_id, tx.seq, tx.txid, confirmations=status.confirmations)
        in_flight = True
    return in_flight


def _moved_value(job_id: int) -> bool:
    return db.scalar(
        f"SELECT 1 FROM payout_txs WHERE job_id = ? AND purpose IN "
        f"({db.placeholders(VALUE_PURPOSES)}) AND status IN ('broadcast', 'confirmed') LIMIT 1",
        (job_id, *VALUE_PURPOSES)) is not None


def _failure(job_id: int, exc: Exception) -> str:
    job = db.query("SELECT * FROM payout_jobs WHERE id = ?", (job_id,), one=True)
    retryable = getattr(exc, "retryable", True)
    attempts = job["attempts"] + 1
    public = getattr(exc, "public", "") or "The payout could not be sent."
    if getattr(exc, "alert", False):
        # Only the operator can fix this (fund the gas wallet...). Never give
        # up: keep the payout queued, check every few minutes, and resume on
        # its own the moment it can. Remind the moderators every few hours.
        if job["attempts"] % ALERT_EVERY == 0:
            code = models.deal_by_id(job["deal_id"])["code"]
            notify.admin_alert(f"Payout on {code} needs you", str(exc)[:400], job["deal_id"])
        _set_job(job_id, attempts=attempts, last_error=str(exc)[:500],
                 next_attempt_at=time.time() + min(60 * (2 ** min(attempts, 3)), 300))
        _logger.warning("payout waiting on the operator: %s", exc)
        return "running"
    if retryable and attempts < MAX_RETRIES:
        delay = min(5 * (2 ** min(attempts, 7)), 600)
        _set_job(job_id, attempts=attempts, last_error=str(exc)[:500],
                 next_attempt_at=time.time() + delay)
        _logger.warning("payout attempt %d failed, retrying in %ds: %s", attempts, delay, exc)
        return "running"

    deal_id = job["deal_id"]
    if not _moved_value(job_id) and job["kind"] in ("release", "refund"):
        # Nothing left the escrow address: put the deal back so the
        # recipient can fix the address and try again.
        with db.transaction():
            _set_job(job_id, state="failed", attempts=attempts, last_error=str(exc)[:500],
                     finished_at=time.time())
            deal = models.deal_by_id(deal_id)
            if deal["status"] == "paying":
                models.move(deal, "payout_address")
            models.event(deal_id, "payout.failed", {
                "error": f"{public} Nothing was sent - check the address and confirm again."})
        _logger.error("payout failed, nothing sent: %s", exc)
        return "failed"
    with db.transaction():
        _set_job(job_id, state="attention", attempts=attempts, last_error=str(exc)[:500])
        models.event(deal_id, "payout.delayed", {
            "error": "The payout needs a moderator's attention. Your funds are safe at the "
                     "escrow address or already on their way."})
    code = models.deal_by_id(deal_id)["code"]
    notify.admin_alert(f"Payout needs attention on {code}",
                       f"Job {job_id}: {str(exc)[:300]}", deal_id)
    _logger.error("payout job %d needs attention: %s", job_id, exc)
    return "attention"


def _finish(job_id: int) -> None:
    job = db.query("SELECT * FROM payout_jobs WHERE id = ?", (job_id,), one=True)
    view = _job_view(job)
    asset = cfg().asset(job["asset"])
    adapter = _adapter(job["asset"])
    totals: dict[str, int] = {}
    network_fee = 0
    main = None
    for tx in view.confirmed():
        for label, value in (tx.meta.get("amounts") or {}).items():
            totals[label] = totals.get(label, 0) + int(value)
        network_fee += int(tx.meta.get("network_fee_paid") or tx.meta.get("network_fee") or 0)
        if "recipient" in (tx.meta.get("amounts") or {}):
            main = tx
    if asset.is_token:
        # The fee line carried the escrow fee plus the flat network fee that
        # repays the gas wallet; the gas itself was paid from that wallet.
        collected = totals.get("fee", 0)
        network_fee = min(view.spec.network_fee_units if view.spec.fee_address else 0, collected)
        escrow_fee = collected - network_fee
    else:
        escrow_fee = totals.get("fee", 0)
    main_txid = main.txid if main else ""
    result = {"txid": main_txid, "amounts": {k: str(v) for k, v in totals.items()},
              "network_fee": str(network_fee)}
    fmt = lambda units: asset.fmt(units)  # noqa: E731

    with db.transaction():
        _set_job(job_id, state="done", finished_at=time.time(), result=db.dumps(result),
                 last_error="")
        deal = models.deal_by_id(job["deal_id"])
        if job["kind"] == "recovery":
            models.event(deal["id"], "recovery.sent", {
                "txid": main_txid, "url": adapter.tx_url(main_txid),
                "amount": fmt(totals.get("recipient", 0)), "symbol": asset.symbol,
                "address": view.spec.recipient})
            return
        final = "completed" if job["kind"] == "release" else "refunded"
        fee = escrow_fee
        deal = models.move(deal, final, payout_txid=main_txid,
                           payout_units=str(totals.get("recipient", 0)),
                           fee_units=str(max(fee, 0)), network_fee_units=str(network_fee),
                           closed_at=time.time())
        action = "Release" if final == "completed" else "Refund"
        models.event(deal["id"], "payout.sent", {
            "txid": main_txid, "url": adapter.tx_url(main_txid),
            "amount": fmt(totals.get("recipient", 0)), "symbol": asset.symbol,
            "address": view.spec.recipient, "network_fee": fmt(network_fee),
            "platform_fee": fmt(max(fee, 0)), "action": action,
            "excess": fmt(totals["excess"]) if totals.get("excess") else None,
            "excess_address": view.spec.excess_address if totals.get("excess") else None,
            **({"amount_ltc": fmt(totals.get("recipient", 0)),
                "network_fee_ltc": fmt(network_fee), "platform_fee_ltc": fmt(max(fee, 0))}
               if asset.family == "litecoin" else {})})
        models.event(deal["id"], "deal.closed", {"status": final, "code": deal["code"],
                                                 "amount": fmt(totals.get("recipient", 0)),
                                                 "symbol": asset.symbol})
        models.event(deal["id"], "rating.prompt", {})
        notify.deal_event(deal, "released" if final == "completed" else "refunded")
    log.event("ok" if final == "completed" else "info", f"deal {deal['code']} {final}",
              f"sent {fmt(totals.get('recipient', 0))} {asset.symbol} · tx {main_txid[:16]}…",
              deal=deal["code"])


# ------------------------------------------------------------- moderation --
def retry(job_id: int, admin) -> None:
    job = db.query("SELECT * FROM payout_jobs WHERE id = ?", (job_id,), one=True)
    if job is None or job["state"] not in ("attention", "failed"):
        raise Conflict("That payout is not waiting for a retry.")
    with db.transaction():
        if job["state"] == "failed":
            deal = models.deal_by_id(job["deal_id"])
            if deal["status"] != "payout_address":
                raise Conflict("Confirm the payout again from the deal instead.")
        _set_job(job_id, state="running", attempts=0, next_attempt_at=time.time(), last_error="")
    from .. import worker
    worker.wake()


def job_summary(job) -> dict:
    return {"id": job["id"], "kind": job["kind"], "state": job["state"], "asset": job["asset"],
            "attempts": job["attempts"], "last_error": job["last_error"],
            "created_at": job["created_at"], "updated_at": job["updated_at"],
            "txs": [{"seq": r["seq"], "purpose": r["purpose"], "txid": r["txid"],
                     "status": r["status"], "confirmations": r["confirmations"],
                     "url": _adapter(job["asset"]).tx_url(r["txid"])}
                    for r in db.query("SELECT * FROM payout_txs WHERE job_id = ? ORDER BY seq",
                                      (job["id"],))]}


def preview_excess(deal: dict) -> str | None:
    """Formatted overpayment the sender must decide about, or None."""
    units = overpaid_units(deal)
    if not units:
        return None
    asset = cfg().asset(deal["asset"])
    return asset.fmt(units)

