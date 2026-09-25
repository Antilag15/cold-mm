"""End-to-end Litecoin deal flows on the mock chain, through the HTTP API.

These are the regression tests for the original single-coin product: every
path a real deal can take, driven the way the browser drives it.
"""
from __future__ import annotations

import threading

from app import db, runtime
from app.chains.litecoin.tx import parse_outpoints
from tests.conftest import open_deal, run_worker

LTC_RECEIVER = "LQepn6kFpewfzHnDNuztsrUVdChaFi64nQ"      # any valid mainnet P2PKH
LTC_SENDER = "Lejx3sENnuaK7SQzAAmwMFnD14uuYgmAw5"


def bech32_address(hrp: str, program: bytes) -> str:
    """A valid segwit v0 address (the app only ever decodes bech32)."""
    from app.chains.litecoin.keys import BECH32_CHARSET, _bech32_hrp_expand, _bech32_polymod, _convertbits
    data = [0] + _convertbits(program, 8, 5)
    polymod = _bech32_polymod(_bech32_hrp_expand(hrp) + data + [0] * 6) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(BECH32_CHARSET[d] for d in data + checksum)


def adapter():
    return runtime.chains.adapter("LTC")


def pay(deal: dict, units: int | None = None) -> None:
    adapter().simulate_deposit(deal["deposit_address"], units or int(deal["amount_units"]))


def mine(blocks: int) -> None:
    adapter().provider.mine(blocks)


def test_release_flow(trader):
    buyer, seller = trader("buyer@example.com"), trader("seller@example.com")
    code = open_deal(buyer, seller, usd="100")
    deal = buyer.deal(code)
    assert deal["asset"]["id"] == "LTC"
    assert deal["amount"] == "2" and deal["amount_ltc"] == "2"        # $100 at $50
    assert deal["deposit_address"].startswith("L")
    assert deal["payment_uri"] == f"litecoin:{deal['deposit_address']}?amount=2"

    pay(deal)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "confirming" and deal["confirmations"] == 0

    mine(2)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "funded", deal["status"]
    assert deal["funded"] == "2"

    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    seller.act(code, "payout.address", address=LTC_RECEIVER)
    deal = seller.act(code, "payout.confirm")
    assert deal["status"] == "paying"

    run_worker()
    deal = seller.deal(code)
    assert deal["status"] == "completed", deal["status"]
    assert deal["payout_txid"] and deal["payout"]
    assert int(deal["network_fee_paid"].replace(".", "").lstrip("0") or 0) > 0
    kinds = [e["kind"] for e in deal["events"]]
    for kind in ("invoice", "payment.detected", "payment.received", "payout.processing",
                 "payout.sent", "deal.closed"):
        assert kind in kinds, kind
    # the payout transaction spends exactly the deposit
    raw = db.scalar("SELECT raw FROM payout_txs")
    assert len(parse_outpoints(raw)) == 1


def test_refund_flow(trader):
    buyer, seller = trader("b2@example.com"), trader("s2@example.com")
    code = open_deal(buyer, seller, usd="50")
    pay(buyer.deal(code))
    mine(3)
    run_worker()
    assert buyer.deal(code)["status"] == "funded"
    buyer.act(code, "deal.cancel", reason="changed my mind")
    deal = seller.act(code, "cancel.approve")
    assert deal["status"] == "payout_address" and deal["action"] == "refund"
    # only the sender (the one being refunded) may give the address
    seller.act(code, "payout.address", expect=403, address=LTC_SENDER)
    buyer.act(code, "payout.address", address=LTC_SENDER)
    buyer.act(code, "payout.confirm")
    run_worker()
    assert buyer.deal(code)["status"] == "refunded"


def test_dispute_and_moderator_release(trader):
    buyer, seller = trader("b3@example.com"), trader("s3@example.com")
    admin = trader("admin@example.com")
    code = open_deal(buyer, seller, usd="20")
    pay(buyer.deal(code))
    mine(2)
    run_worker()
    deal = buyer.act(code, "dispute.open", reason="seller stopped replying")
    assert deal["status"] == "disputed"
    # traders cannot force anything
    buyer.act(code, "admin.release", expect=403)
    deal = admin.act(code, "admin.release", address=LTC_RECEIVER)
    assert deal["status"] == "paying"
    run_worker()
    assert buyer.deal(code)["status"] == "completed"
    audit = admin.get("/api/admin/audit").get_json()["audit"]
    assert any(a["action"] == "deal.force_release" for a in audit)


def test_underpayment_then_top_up(trader):
    buyer, seller = trader("b4@example.com"), trader("s4@example.com")
    code = open_deal(buyer, seller, usd="100")          # 2 LTC
    deal = buyer.deal(code)
    pay(deal, 150_000_000)                               # 1.5 LTC
    mine(3)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "confirming"
    assert deal["shortfall"] == "0.5"
    assert any(e["kind"] == "payment.underpaid" for e in deal["events"])
    pay(deal, 50_000_000)                                # the rest
    run_worker()
    assert buyer.deal(code)["status"] == "confirming"    # top-up not confirmed yet
    mine(2)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "funded" and deal["funded"] == "2"


def test_dust_after_payment_cannot_block_funding(trader):
    """Audit B2: confirmations are those of the funds that reach the
    invoice, so dust sent afterwards cannot hold the deal back."""
    buyer, seller = trader("b5@example.com"), trader("s5@example.com")
    code = open_deal(buyer, seller, usd="100")
    deal = buyer.deal(code)
    pay(deal)
    mine(2)
    pay(deal, 20_000)                                    # unconfirmed dust
    run_worker()
    assert buyer.deal(code)["status"] == "funded"


def test_overpayment_sender_chooses_return(trader):
    buyer, seller = trader("b6@example.com"), trader("s6@example.com")
    code = open_deal(buyer, seller, usd="100")           # 2 LTC
    pay(buyer.deal(code), 250_000_000)                   # 2.5 LTC
    mine(2)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "funded" and deal["overpaid"] == "0.5"
    buyer.act(code, "release.request")
    # must choose what happens to the extra
    buyer.act(code, "release.final", expect=400)
    buyer.act(code, "release.final", excess="return", excess_address=LTC_SENDER)
    seller.act(code, "payout.address", address=LTC_RECEIVER)
    seller.act(code, "payout.confirm")
    run_worker()
    deal = seller.deal(code)
    assert deal["status"] == "completed"
    sent = next(e for e in deal["events"] if e["kind"] == "payout.sent")["body"]
    assert sent["excess"] == "0.5" and sent["excess_address"] == LTC_SENDER


def test_expired_invoice_then_late_payment_is_frozen(trader, monkeypatch):
    buyer, seller = trader("b7@example.com"), trader("s7@example.com")
    code = open_deal(buyer, seller, usd="30")
    db.execute("UPDATE deals SET invoice_expires_at = ?, invoiced_at = ?",
               (1.0, 0.0))                              # the quote ran out long ago
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "expired"
    pay(deal)                                            # money arrives anyway
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "disputed" and deal["late_payment"] is True


def test_cancel_before_payment_keeps_watching(trader):
    """Audit B4/B6: cancelling an unpaid invoice never abandons the address."""
    buyer, seller = trader("b8@example.com"), trader("s8@example.com")
    code = open_deal(buyer, seller, usd="30")
    deal = buyer.act(code, "deal.cancel")
    assert deal["status"] == "cancelled"
    pay(deal)
    run_worker()
    assert buyer.deal(code)["status"] == "disputed"


def test_payout_confirm_is_idempotent_under_concurrency(app, trader):
    buyer, seller = trader("b9@example.com"), trader("s9@example.com")
    code = open_deal(buyer, seller, usd="40")
    pay(buyer.deal(code))
    mine(2)
    run_worker()
    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    seller.act(code, "payout.address", address=LTC_RECEIVER)
    results = []

    def press():
        with app.app_context():
            response = seller.post(f"/api/deals/{code}/action", action="payout.confirm")
            results.append(response.status_code)

    threads = [threading.Thread(target=press) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(200) == 1, results
    assert db.scalar("SELECT COUNT(*) FROM payout_jobs") == 1
    run_worker()
    assert db.scalar("SELECT COUNT(*) FROM payout_txs") == 1
    assert seller.deal(code)["status"] == "completed"


def test_payout_address_validation(trader):
    buyer, seller = trader("b10@example.com"), trader("s10@example.com")
    code = open_deal(buyer, seller, usd="40")
    deal = buyer.deal(code)
    pay(deal)
    mine(2)
    run_worker()
    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    for bad in ("0x52908400098527886E0F7030069857D2E4169EE7", "not an address",
                deal["deposit_address"], "LQepn6kFpewfzHnDNuztsrUVdChaFi64nX"):
        seller.act(code, "payout.address", expect=400, address=bad)
    segwit = bech32_address("ltc", bytes(range(20)))
    deal = seller.act(code, "payout.address", address=segwit)
    assert deal["payout_address"] == segwit
    # the same program on the wrong network (testnet hrp) is refused
    seller.act(code, "payout.address", expect=400, address=bech32_address("tltc", bytes(range(20))))
