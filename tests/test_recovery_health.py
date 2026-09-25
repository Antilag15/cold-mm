"""Chain health gating, wrong-network detection and moderator recovery."""
from __future__ import annotations

import json
import time

from app import db
from tests.conftest import open_deal, run_worker
from tests.test_flow_multichain import EVM_RECEIVER, USDC_E, adapter, fake, settle

ADMIN = "admin@example.com"


def test_blocked_asset_cannot_be_picked(trader):
    buyer = trader("h-b@example.com")
    health = {"USDT-BSC": {"ok": False, "blocked": True, "at": time.time(),
                           "problems": ["USDT-BSC: contract reports 6 decimals, config says 18"]}}
    db.execute("INSERT INTO worker_state(name, value, updated_at) VALUES ('asset_health', ?, ?)",
               (json.dumps(health), time.time()))
    from app.services import health as health_service
    health_service._cache["at"] = 0
    response = buyer.post("/api/deals", details="blocked coin", asset="USDT-BSC")
    assert response.status_code == 503
    assets = [a["id"] for a in buyer.get("/api/assets").get_json()["assets"]]
    assert "USDT-BSC" not in assets and "USDC-BSC" in assets


def test_health_checks_pass_on_mock_chains(app):
    from app.services import health
    results = health.run_checks()
    assert results and all(entry["ok"] for entry in results.values()), results


def test_wrong_network_is_detected_and_recovered(trader):
    buyer, seller, admin = trader("wn-b@example.com"), trader("wn-s@example.com"), trader(ADMIN)
    code = open_deal(buyer, seller, usd="30", asset="USDT-POLYGON")
    deal = buyer.deal(code)
    # The buyer sends USDT on BSC instead of Polygon - to the same address.
    bsc = adapter("USDT-BSC")
    bsc.simulate_deposit(deal["deposit_address"], 30 * 10 ** 18)
    fake("USDT-BSC").mine(20)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "awaiting_payment" and deal["wrong_asset"] is True
    event = next(e for e in deal["events"] if e["kind"] == "payment.wrong_asset")
    assert "BNB Smart Chain" in event["body"]["symbol"]
    # stored against the network it is really on, so the case view says so
    case = admin.get(f"/api/admin/deals/{code}/case").get_json()
    stray = next(d for d in case["deposits"] if d["wrong_asset"])
    assert stray["asset"] == "USDT-BSC" and stray["network"] == "BNB Smart Chain"
    assert stray["other_network"] is True and stray["amount"] == "30.00"
    # A moderator recovers it on BSC with the deal's own key.
    response = admin.post(f"/api/admin/deals/{code}/recover", address=EVM_RECEIVER, asset="USDT-BSC")
    assert response.status_code == 200, response.get_json()
    settle("USDT-BSC")
    assert fake("USDT-BSC").token_balance(bsc.asset.contract, EVM_RECEIVER) == 30 * 10 ** 18
    job = db.query("SELECT * FROM payout_jobs", one=True)
    assert job["kind"] == "recovery" and job["state"] == "done" and job["asset"] == "USDT-BSC"
    assert buyer.deal(code)["status"] == "awaiting_payment"          # the deal itself is untouched
    audit = admin.get("/api/admin/audit").get_json()["audit"]
    assert any(a["action"] == "wallet.recovery" for a in audit)


def test_wrong_token_recovered_by_contract(trader):
    buyer, seller, admin = trader("wr-b@example.com"), trader("wr-s@example.com"), trader(ADMIN)
    code = open_deal(buyer, seller, usd="25", asset="USDC-POLYGON")
    deal = buyer.deal(code)
    node = fake("USDC-POLYGON")
    node.register_token(USDC_E, 6, "USDC")
    node.credit_token(USDC_E, deal["deposit_address"], 25_000_000)
    node.mine(3)
    run_worker()
    response = admin.post(f"/api/admin/deals/{code}/recover", address=EVM_RECEIVER, token=USDC_E)
    assert response.status_code == 200, response.get_json()
    settle("USDC-POLYGON", rounds=3)
    assert node.token_balance(USDC_E, EVM_RECEIVER) == 0          # waits for 64 confirmations
    node.mine(70)
    settle("USDC-POLYGON")
    assert node.token_balance(USDC_E, EVM_RECEIVER) == 25_000_000


def test_recovery_refuses_a_foreign_chain_family(trader):
    buyer, seller, admin = trader("wf-b@example.com"), trader("wf-s@example.com"), trader(ADMIN)
    code = open_deal(buyer, seller, usd="25", asset="USDC-POLYGON")
    response = admin.post(f"/api/admin/deals/{code}/recover", address=EVM_RECEIVER, asset="SOL")
    assert response.status_code == 400


def test_recovery_of_own_coin_needs_a_closed_deal(trader):
    buyer, seller, admin = trader("wo-b@example.com"), trader("wo-s@example.com"), trader(ADMIN)
    code = open_deal(buyer, seller, usd="25", asset="USDC-POLYGON")
    response = admin.post(f"/api/admin/deals/{code}/recover", address=EVM_RECEIVER)
    assert response.status_code == 409


def test_traders_cannot_recover(trader):
    buyer, seller = trader("wt2-b@example.com"), trader("wt2-s@example.com")
    code = open_deal(buyer, seller, usd="25", asset="USDC-POLYGON")
    assert buyer.post(f"/api/admin/deals/{code}/recover", address=EVM_RECEIVER).status_code == 403
