"""How the watcher spends chain API calls: one cheap balance call per visit
while an invoice is empty, a full scan every few visits and the moment
anything arrives, slower polling as an invoice ages, and a tiered schedule
for closed deals kept under watch."""
from __future__ import annotations

import time

import pytest

from app import db, runtime
from app.net import Usage
from app.services import funding
from tests.conftest import open_deal
from tests.test_flow_multichain import fake, pay


def _visit(code: str) -> None:
    deal_id = db.scalar("SELECT id FROM deals WHERE code = ?", (code,))
    db.execute("UPDATE deals SET next_check_at = ? WHERE id = ?", (time.time() - 1, deal_id))
    funding.run_check(deal_id)


@pytest.mark.parametrize("asset_id", ["USDT-POLYGON", "ETH", "SOL"])
def test_empty_invoice_is_skimmed_with_one_call(trader, monkeypatch, asset_id):
    buyer, seller = trader(f"sk-b-{asset_id}@example.com"), trader(f"sk-s-{asset_id}@example.com")
    code = open_deal(buyer, seller, usd="20", asset=asset_id)
    adapter = runtime.chains.adapter(asset_id)
    calls = {"full": 0, "quick": 0}
    full, quick = adapter.check_deposits, adapter.quick_received

    def counting_full(*args, **kwargs):
        calls["full"] += 1
        return full(*args, **kwargs)

    def counting_quick(*args, **kwargs):
        calls["quick"] += 1
        return quick(*args, **kwargs)

    monkeypatch.setattr(adapter, "check_deposits", counting_full)
    monkeypatch.setattr(adapter, "quick_received", counting_quick)
    for _ in range(funding.FULL_SCAN_EVERY * 2):
        _visit(code)
    # visits 0 and 6 are full scans, the other ten are one balance call each
    assert calls == {"full": 2, "quick": 10}
    deal = buyer.deal(code)
    assert deal["status"] == "awaiting_payment" and deal["watch"]["last_checked_at"]

    # a payment turns the very next cheap visit into a full scan
    pay(deal)
    fake(asset_id).mine(1)
    _visit(code)
    assert calls["full"] == 3 and buyer.deal(code)["status"] == "confirming"


def test_litecoin_has_no_cheaper_call_and_always_scans(trader, monkeypatch):
    buyer, seller = trader("lt-b@example.com"), trader("lt-s@example.com")
    code = open_deal(buyer, seller, usd="20", asset="LTC")
    adapter = runtime.chains.adapter("LTC")
    assert adapter.quick_received("ltc1qexample") is None          # one esplora call is the scan
    seen = []
    full = adapter.check_deposits
    monkeypatch.setattr(adapter, "check_deposits", lambda *a, **k: seen.append(1) or full(*a, **k))
    for _ in range(3):
        _visit(code)
    assert len(seen) == 3


def test_expiry_visit_is_always_a_full_scan(trader):
    buyer, seller = trader("ex-b@example.com"), trader("ex-s@example.com")
    code = open_deal(buyer, seller, usd="20", asset="USDT-POLYGON")
    _visit(code)                                                    # visit 0: full
    db.execute("UPDATE deals SET invoice_expires_at = ? WHERE code = ?", (time.time() - 5, code))
    _visit(code)                                                    # would be cheap, but expired
    assert buyer.deal(code)["status"] == "expired"


def test_poll_interval_adapts_to_invoice_age_and_late_watch(app):
    config = runtime.config
    polygon = config.asset("USDT-POLYGON").network.poll_seconds
    ltc = config.asset("LTC").network.poll_seconds
    now = time.time()
    fresh = {"status": "awaiting_payment", "asset": "USDT-POLYGON", "deposit_address": "0x1",
             "invoiced_at": now - 60}
    assert funding.next_delay(fresh) == polygon
    assert funding.next_delay({**fresh, "invoiced_at": now - 900}) == polygon * 2
    assert funding.next_delay({**fresh, "asset": "LTC", "invoiced_at": now - 900}) ==         min(ltc * 2, max(ltc, funding.SLOW_POLL_CAP))            # 60 s -> 120 s on real chains
    assert funding.next_delay({**fresh, "asset": "LTC"}) == ltc
    assert funding.next_delay({**fresh, "status": "confirming", "invoiced_at": now - 5000}) == polygon
    hours = config.LATE_PAYMENT_WATCH_HOURS * 3600
    late = {"status": "expired", "asset": "USDT-POLYGON", "deposit_address": "0x1"}
    assert funding.next_delay({**late, "watch_until": now + hours - 600}) == 600          # just closed
    assert funding.next_delay({**late, "watch_until": now + hours - 5 * 3600}) == 1800   # 5 h later
    assert funding.next_delay({**late, "watch_until": now + hours - 30 * 3600}) == 3600  # next day
    assert funding.next_delay({**late, "watch_until": now - 1}) is None                  # watch over
    assert funding.next_delay(fresh, failures=3) == polygon * 8                          # backoff


def test_usage_counts_requests_per_client():
    usage = Usage()
    for _ in range(3):
        usage.add("rpc.polygon")
    usage.add("ltc.esplora")
    clients = usage.snapshot()["clients"]
    assert clients["rpc.polygon"] == {"hour": 3, "total": 3}
    assert clients["ltc.esplora"] == {"hour": 1, "total": 1}


def test_small_deals_refused_where_fees_or_rent_would_eat_them(trader):
    buyer, seller = trader("min-b@example.com"), trader("min-s@example.com")
    for asset_id in ("SOL", "USDT-BSC"):
        created = buyer.post("/api/deals", details="tiny", asset=asset_id)
        code = created.get_json()["deal"]["code"]
        seller.act(code, "deal.join")
        buyer.act(code, "role.sending")
        seller.act(code, "role.receiving")
        buyer.act(code, "roles.correct")
        seller.act(code, "roles.correct")
        seller.act(code, "tos.skip")
        buyer.act(code, "tos.accept")
        refused = buyer.act(code, "amount.propose", expect=400, amount="0.50")
        assert "$1.00" in refused["error"]
        buyer.act(code, "amount.propose", amount="1")


def test_bsc_links_go_to_bsctrace_and_polygon_to_polygonscan(app):
    bsc = runtime.config.asset("USDT-BSC")
    polygon = runtime.config.asset("USDC-POLYGON")
    assert runtime.config.MOCK_CHAINS                                # mock links point at /dev
    from app.assets import load
    from decimal import Decimal
    real = load(runtime.config.ASSETS_FILE, "mainnet", {}, Decimal("0"), None)
    real = real if isinstance(real, dict) else real[1]
    assert real["USDT-BSC"].network.tx_url("0xabc") == "https://bsctrace.com/tx/0xabc"
    assert real["USDT-BSC"].network.address_url("0x1") == "https://bsctrace.com/address/0x1"
    assert real["USDC-POLYGON"].network.tx_url("0xabc") == "https://polygonscan.com/tx/0xabc"
    assert bsc.public()["token_url"].endswith(f"/token/{bsc.contract}")
    assert "polygonscan.com/token/" in polygon.public()["token_url"]
    testnet = load(runtime.config.ASSETS_FILE, "testnet", {}, Decimal("0"), None)
    testnet = testnet if isinstance(testnet, dict) else testnet[1]
    assert testnet["USDT-BSC"].network.tx_url("0x1").startswith("https://testnet.bsctrace.com/")


def test_upgrade_env_maps_legacy_names_and_puts_esplora_first():
    from tools.upgrade_env import plan, quote
    values, notes = plan({"WALLET_MNEMONIC": "w o r d s", "CHAIN_PROVIDER": "blockcypher",
                          "CHAIN_FALLBACK": "blockchair", "SCAN_POLL_SECONDS": "15",
                          "PLATFORM_FEE_ADDRESS": "Laddr", "LTC_PRICE_FALLBACK": "0", "PORT": "5000"})
    assert values == {"LTC_MNEMONIC": "w o r d s", "LTC_FEE_ADDRESS": "Laddr", "PORT": "5000",
                      "MOCK_CHAINS": "false", "LTC_PROVIDERS": "esplora,blockcypher,blockchair"}
    assert any("SCAN_POLL_SECONDS" in n for n in notes)
    assert quote("pa ss #1") == '"pa ss #1"' and quote("plain") == "plain"


class _Provider:
    def __init__(self, name, fail=False):
        self.name, self.fail, self.calls = name, fail, 0

    def get_address(self, address):
        self.calls += 1
        if self.fail:
            from app.chains.base import ChainError
            raise ChainError(f"{self.name}: timed out")
        return {"balance": 0, "unconfirmed": 0, "utxos": [], "by": self.name}


def test_litecoin_fallback_cools_down_a_provider_that_stopped_answering(monkeypatch):
    from app.chains.litecoin.providers import FallbackProvider
    esplora, blockcypher = _Provider("esplora", fail=True), _Provider("blockcypher")
    chain = FallbackProvider([esplora, blockcypher])
    assert chain.get_address("L1")["by"] == "blockcypher" and esplora.calls == 1
    # during the cool-down the stalled provider is not waited on again
    assert chain.get_address("L1")["by"] == "blockcypher" and esplora.calls == 1
    # after it, the main provider is first again - and stays first once it answers
    esplora.fail = False
    monkeypatch.setattr(time, "time", lambda: 10 ** 12)
    assert chain.get_address("L1")["by"] == "esplora" and esplora.calls == 2
    assert chain.get_address("L1")["by"] == "esplora" and blockcypher.calls == 2


def test_litecoin_fallback_still_tries_a_cooling_provider_as_last_resort():
    from app.chains.base import ChainError
    from app.chains.litecoin.providers import FallbackProvider
    esplora, blockcypher = _Provider("esplora", fail=True), _Provider("blockcypher", fail=True)
    chain = FallbackProvider([esplora, blockcypher])
    with pytest.raises(ChainError):
        chain.get_address("L1")
    esplora.fail = False
    assert chain.get_address("L1")["by"] == "esplora"               # both cooling: still tried


def test_litecoin_cooldown_grows_while_a_provider_stays_down(monkeypatch):
    from app.chains.litecoin.providers import FallbackProvider
    esplora, blockcypher = _Provider("esplora", fail=True), _Provider("blockcypher")
    chain = FallbackProvider([esplora, blockcypher])
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    pauses = []
    for _ in range(5):
        chain.get_address("L1")
        pauses.append(chain._down_until["esplora"] - clock[0])
        clock[0] = chain._down_until["esplora"] + 1                # wait it out, esplora fails again
    assert pauses == [120, 240, 480, 600, 600]
    esplora.fail = False
    chain.get_address("L1")
    assert "esplora" not in chain._failures                         # healthy again: back to 2 min
