"""The moderator console's API: dashboard numbers, gas wallets, the case
view's decision flags, settings audit trail, and role checks."""
from __future__ import annotations

from app import db
from tests.conftest import Trader, open_deal, run_worker
from tests.test_flow_multichain import EVM_FEES, EVM_RECEIVER, fake, fund_and_release, pay, settle

ADMIN = "admin@example.com"


def test_overview_reports_volume_fees_and_holdings(make_app):
    app = make_app(EVM_FEE_ADDRESS=EVM_FEES, FEE_PERCENT_USDT_POLYGON="1")
    buyer, seller, admin = Trader(app, "ov-b@example.com"), Trader(app, "ov-s@example.com"), Trader(app, ADMIN)

    released = open_deal(buyer, seller, usd="100", asset="USDT-POLYGON")
    fund_and_release(buyer, seller, released, "USDT-POLYGON", EVM_RECEIVER, 64)
    settle("USDT-POLYGON")
    assert seller.deal(released)["status"] == "completed"

    held = open_deal(buyer, seller, usd="40", asset="USDT-POLYGON")
    pay(buyer.deal(held))
    fake("USDT-POLYGON").mine(70)
    run_worker()
    assert buyer.deal(held)["status"] == "funded"

    response = admin.get("/api/admin/overview?fresh=1")
    assert response.status_code == 200
    o = response.get_json()
    assert o["counts"]["completed"] == 1 and o["counts"]["holding"] == 1
    assert o["counts"]["active"] == 1 and o["counts"]["success_rate"] == 100.0
    coin = next(c for c in o["coins"] if c["asset"] == "USDT-POLYGON")
    assert coin["deals"] == 1 and coin["volume"] == "100.00" and coin["volume_usd"] == "100.00"
    assert coin["fee"] == "1.00" and coin["network_fee"] == "0.10"         # 1% + flat token fee
    assert coin["held"] == "40.00" and coin["held_usd"] == "40.00" and coin["held_deals"] == 1
    assert o["volume_usd"] == "100.00" and o["held_usd"] == "40.00"
    assert len(o["series"]) == 30 and o["series"][-1]["released_usd"] == 100.0
    assert o["series"][-1]["opened"] == 2 and o["attention"] == []
    assert o["users"]["total"] == 3

    # traders never see it
    assert buyer.get("/api/admin/overview").status_code == 403


def test_gas_wallets_reports_balance_and_threshold(make_app):
    app = make_app(GAS_WALLET_MIN_POLYGON="5000")
    admin = Trader(app, ADMIN)
    for asset_id in ("ETH", "USDT-POLYGON", "USDT-BSC"):
        fake(asset_id).mine(1)                  # the starting float shows once mined
    wallets = {w["network"]: w for w in admin.get("/api/admin/gas").get_json()["wallets"]}
    assert set(wallets) == {"ethereum", "polygon", "bsc"}
    polygon = wallets["polygon"]
    assert polygon["used_by_tokens"] and polygon["address"].startswith("0x")
    assert polygon["balance"] == "1000" and polygon["minimum"] == "5000"      # the fake node's float
    assert polygon["low"] is True and wallets["bsc"]["low"] is False
    assert wallets["ethereum"]["used_by_tokens"] is False                    # no token on Ethereum
    assert Trader(app, "gas-t@example.com").get("/api/admin/gas").status_code == 403


def test_case_view_says_what_a_moderator_can_do(make_app):
    app = make_app()
    buyer, seller, admin = Trader(app, "cv-b@example.com"), Trader(app, "cv-s@example.com"), Trader(app, ADMIN)
    code = open_deal(buyer, seller, usd="50", asset="ETH")
    case = admin.get(f"/api/admin/deals/{code}/case").get_json()
    assert case["resolvable"] is False and case["dismissable"] is False    # nothing received yet
    assert {a["id"] for a in case["recovery_assets"]} >= {"ETH", "USDT-POLYGON", "USDC-BSC"}

    pay(buyer.deal(code))
    fake("ETH").mine(20)
    run_worker()
    buyer.act(code, "dispute.open", reason="Not delivered")
    case = admin.get(f"/api/admin/deals/{code}/case").get_json()
    assert case["deal"]["status"] == "disputed" and case["archived"] is False
    assert case["resolvable"] is True and case["dismissable"] is True
    deposit = case["deposits"][0]
    assert deposit["asset"] == "ETH" and deposit["network"] == "Ethereum"
    assert deposit["other_network"] is False and deposit["raw_units"] is False

    admin.act(code, "admin.dismiss", reason="Sorted it out in chat")
    case = admin.get(f"/api/admin/deals/{code}/case").get_json()
    assert case["deal"]["status"] == "funded" and case["dismissable"] is False


def test_settings_changes_are_audited_with_before_and_after(make_app):
    app = make_app()
    admin = Trader(app, ADMIN)
    assert admin.post("/api/admin/settings", changes={"fee_percent.LTC": "1.5",
                                                      "confirmations.litecoin": "6"}).status_code == 200
    assert admin.post("/api/admin/settings", changes={"fee_percent.LTC": None}).status_code == 200
    details = [r["detail"] for r in db.query(
        "SELECT detail FROM audit_log WHERE action = 'settings.changed' ORDER BY id")]
    assert details[0] == "0% → 1.5%"
    assert details[1].endswith("→ 6")
    assert details[2] == "1.5% → default"
    bad = admin.post("/api/admin/settings", changes={"fee_percent.LTC": "90"})
    assert bad.status_code == 400


def test_users_list_carries_volume(make_app):
    app = make_app()
    buyer, seller, admin = Trader(app, "vol-b@example.com"), Trader(app, "vol-s@example.com"), Trader(app, ADMIN)
    code = open_deal(buyer, seller, usd="30", asset="ETH")
    db.execute("UPDATE deals SET status = 'completed' WHERE code = ?", (code,))
    users = {u["username"]: u for u in admin.get("/api/admin/users").get_json()["users"]}
    assert users[buyer.user["username"]]["volume_usd"] == "30.00"
    assert users[seller.user["username"]]["volume_usd"] == "30.00"
