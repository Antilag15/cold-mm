"""End-to-end deals on the EVM chains and Solana, through the HTTP API.

The fake nodes execute the real signed transactions, so these cover the
adapters' signing, nonces, gas top-ups, token transfers, log scanning,
rent rules and blockhash expiry - everything but the network.
"""
from __future__ import annotations

import pytest
from solders.keypair import Keypair

from app import db, runtime
from app.chains.evm.keys import EvmKeys
from tests.conftest import open_deal, run_worker

EVM_RECEIVER = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"      # EIP-55 test vectors
EVM_SENDER = "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359"
EVM_FEES = "0x52908400098527886E0F7030069857D2E4169EE7"
SOL_RECEIVER = str(Keypair.from_seed(bytes([9] * 32)).pubkey())
SOL_SENDER = str(Keypair.from_seed(bytes([8] * 32)).pubkey())
USDC_E = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"          # bridged USDC on Polygon


def adapter(asset_id):
    return runtime.chains.adapter(asset_id)


def fake(asset_id):
    return adapter(asset_id).fake


def pay(deal: dict, units: int | None = None) -> str:
    return adapter(deal["asset"]["id"]).simulate_deposit(deal["deposit_address"],
                                                        units or int(deal["amount_units"]))


def settle(asset_id: str, rounds: int = 12, blocks: int = 1) -> None:
    """Let the worker and the chain take turns until nothing moves."""
    for _ in range(rounds):
        run_worker()
        fake(asset_id).mine(blocks)
    run_worker()


def fund_and_release(buyer, seller, code, asset_id, receiver, confirmations):
    pay(buyer.deal(code))
    fake(asset_id).mine(1)                  # a real chain shows it once mined
    run_worker()
    assert buyer.deal(code)["status"] == "confirming"
    fake(asset_id).mine(confirmations)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "funded", (deal["status"], deal["confirmations"])
    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    seller.act(code, "payout.address", address=receiver)
    seller.act(code, "payout.confirm")


# ---------------------------------------------------------------- keys --
def test_standard_wallet_vectors():
    from app.chains.hd import mnemonic_to_seed
    from app.chains.solana.adapter import SolanaKeys
    seed = mnemonic_to_seed("abandon abandon abandon abandon abandon abandon abandon abandon "
                            "abandon abandon abandon about")
    assert EvmKeys(seed).address(0) == "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"   # MetaMask
    assert SolanaKeys(seed).address(0) == "HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk"  # Phantom


def test_evm_deals_share_one_index_counter(trader):
    buyer, seller = trader("idx-b@example.com"), trader("idx-s@example.com")
    a = buyer.deal(open_deal(buyer, seller, usd="50", asset="USDT-POLYGON"))
    b = buyer.deal(open_deal(buyer, seller, usd="50", asset="USDC-BSC"))
    assert a["deposit_address"] != b["deposit_address"]
    assert db.scalar("SELECT value FROM counters WHERE name = 'evm_deposit_index'") == 1


# ------------------------------------------------------------------ ETH --
def test_eth_release(trader):
    buyer, seller = trader("eth-b@example.com"), trader("eth-s@example.com")
    code = open_deal(buyer, seller, usd="100", asset="ETH")
    deal = buyer.deal(code)
    assert deal["amount"] == "0.04"                      # $100 at $2500
    assert deal["payment_uri"].startswith(f"ethereum:{deal['deposit_address']}@1?value=")
    fund_and_release(buyer, seller, code, "ETH", EVM_RECEIVER, 12)
    settle("ETH")
    deal = seller.deal(code)
    assert deal["status"] == "completed", deal["status"]
    received = fake("ETH").balance(EVM_RECEIVER)
    # the recipient's line pays the gas (budgeted at the max fee)
    assert 0.0395 * 10 ** 18 < received < 0.04 * 10 ** 18
    assert int(deal["network_fee_paid"].replace(".", "")) > 0


def test_eth_confirmation_counter_counts_up(trader):
    buyer, seller = trader("eth2-b@example.com"), trader("eth2-s@example.com")
    code = open_deal(buyer, seller, usd="100", asset="ETH")
    pay(buyer.deal(code))
    fake("ETH").mine(1)
    run_worker()
    first = buyer.deal(code)
    fake("ETH").mine(5)
    run_worker()
    later = buyer.deal(code)
    assert first["status"] == later["status"] == "confirming"
    assert later["confirmations"] == first["confirmations"] + 5
    assert later["funding_txid"].startswith("0x")


# --------------------------------------------------------------- tokens --
def test_usdt_polygon_release_with_gas_topup_and_fees(make_app):
    from tests.conftest import Trader
    app = make_app(EVM_FEE_ADDRESS=EVM_FEES, FEE_PERCENT_USDT_POLYGON="1")
    buyer = Trader(app, "usdt-b@example.com")
    seller = Trader(app, "usdt-s@example.com")
    code = open_deal(buyer, seller, usd="100", asset="USDT-POLYGON")
    deal = buyer.deal(code)
    assert deal["amount"] == "100.00" and deal["amount_units"] == "100000000"      # 6 decimals
    assert deal["fees"]["escrow_fee"] == "1.00" and deal["fees"]["network_fee"] == "0.10"
    assert deal["fees"]["receiver"] == "98.90"
    fund_and_release(buyer, seller, code, "USDT-POLYGON", EVM_RECEIVER, 64)
    settle("USDT-POLYGON")
    deal = seller.deal(code)
    assert deal["status"] == "completed", deal["status"]
    contract = adapter("USDT-POLYGON").asset.contract
    assert fake("USDT-POLYGON").token_balance(contract, EVM_RECEIVER) == 98_900_000
    assert fake("USDT-POLYGON").token_balance(contract, EVM_FEES) == 1_100_000
    assert deal["payout"] == "98.90" and deal["fee_paid"] == "1.00" and deal["network_fee_paid"] == "0.10"
    purposes = [r["purpose"] for r in db.query("SELECT purpose FROM payout_txs ORDER BY seq")]
    assert purposes[0] == "topup" and "payout" in purposes and "fee" in purposes


def test_usdc_bsc_refund_uses_legacy_transactions(trader):
    buyer, seller = trader("bsc-b@example.com"), trader("bsc-s@example.com")
    code = open_deal(buyer, seller, usd="40", asset="USDC-BSC")
    deal = buyer.deal(code)
    assert deal["amount_units"] == str(40 * 10 ** 18)                         # 18 decimals on BSC
    pay(deal)
    fake("USDC-BSC").mine(15)
    run_worker()
    assert buyer.deal(code)["status"] == "funded"
    buyer.act(code, "deal.cancel")
    seller.act(code, "cancel.approve")
    buyer.act(code, "payout.address", address=EVM_SENDER)
    buyer.act(code, "payout.confirm")
    settle("USDC-BSC")
    assert buyer.deal(code)["status"] == "refunded"
    contract = adapter("USDC-BSC").asset.contract
    assert fake("USDC-BSC").token_balance(contract, EVM_SENDER) == 40 * 10 ** 18   # no fee address set
    raw = db.scalar("SELECT raw FROM payout_txs WHERE purpose = 'payout'")
    assert not raw.startswith("0x02")                                           # legacy, not EIP-1559


def test_wrong_token_is_flagged_not_counted(trader):
    buyer, seller = trader("wt-b@example.com"), trader("wt-s@example.com")
    code = open_deal(buyer, seller, usd="25", asset="USDC-POLYGON")
    deal = buyer.deal(code)
    node = fake("USDC-POLYGON")
    node.register_token(USDC_E, 6, "USDC")                   # same symbol, other contract
    node.credit_token(USDC_E, deal["deposit_address"], 25_000_000)
    node.mine(70)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "awaiting_payment"
    assert deal["wrong_asset"] is True
    assert any(e["kind"] == "payment.wrong_asset" for e in deal["events"])
    wrong = db.query("SELECT * FROM deposits WHERE wrong_asset = 1", one=True)
    assert wrong["token"] == USDC_E.lower() and wrong["amount_units"] == "25000000"


def test_token_deposit_removed_by_reorg(trader):
    buyer, seller = trader("rg-b@example.com"), trader("rg-s@example.com")
    code = open_deal(buyer, seller, usd="30", asset="USDT-BSC")
    txid = pay(buyer.deal(code))
    fake("USDT-BSC").mine(1)
    run_worker()
    assert buyer.deal(code)["status"] == "confirming"
    fake("USDT-BSC").drop(txid)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "awaiting_payment"
    assert any(e["kind"] == "payment.dropped" for e in deal["events"])


def test_token_underpayment_then_top_up(trader):
    buyer, seller = trader("up-b@example.com"), trader("up-s@example.com")
    code = open_deal(buyer, seller, usd="50", asset="USDT-POLYGON")
    deal = buyer.deal(code)
    pay(deal, 30_000_000)
    fake("USDT-POLYGON").mine(64)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "confirming" and deal["shortfall"] == "20.00"
    pay(deal, 20_000_000)
    fake("USDT-POLYGON").mine(64)
    run_worker()
    assert buyer.deal(code)["status"] == "funded"


def test_empty_gas_wallet_waits_and_alerts(trader):
    buyer, seller = trader("gw-b@example.com"), trader("gw-s@example.com")
    trader("admin@example.com")                 # a moderator to receive the alert
    code = open_deal(buyer, seller, usd="20", asset="USDC-POLYGON")
    node = fake("USDC-POLYGON")
    gas_wallet = adapter("USDC-POLYGON").gas_wallet
    node.mine(1)                               # the start-up funding lands first
    node.credit_native(gas_wallet, -node.balance(gas_wallet))           # drain it
    fund_and_release(buyer, seller, code, "USDC-POLYGON", EVM_RECEIVER, 64)
    settle("USDC-POLYGON", rounds=3)
    assert seller.deal(code)["status"] == "paying"                     # waiting, not failed
    assert db.scalar("SELECT COUNT(*) FROM notifications WHERE kind = 'admin'") >= 1
    job = db.query("SELECT * FROM payout_jobs", one=True)
    assert job["state"] == "running" and "gas wallet" in job["last_error"]
    node.credit_native(gas_wallet, 10 ** 20)                           # operator funds it
    settle("USDC-POLYGON")
    assert seller.deal(code)["status"] == "completed"


def test_token_decimals_mismatch_is_detected(app):
    assert adapter("USDT-POLYGON").check_ready() == []
    node = fake("USDT-POLYGON")
    from dataclasses import replace
    bad = replace(adapter("USDT-POLYGON").asset, decimals=18)
    from app.chains.evm.adapter import EvmAdapter
    wrong = EvmAdapter(bad, adapter("USDT-POLYGON").keys, node, node)
    assert any("decimals" in p for p in wrong.check_ready())


# ---------------------------------------------------------------- Solana --
def test_sol_release(trader):
    buyer, seller = trader("sol-b@example.com"), trader("sol-s@example.com")
    code = open_deal(buyer, seller, usd="150", asset="SOL")
    deal = buyer.deal(code)
    assert deal["amount"] == "1" and deal["amount_units"] == str(10 ** 9)
    assert deal["payment_uri"] == f"solana:{deal['deposit_address']}?amount=1"
    pay(deal)
    fake("SOL").mine(2)
    run_worker()
    deal = buyer.deal(code)
    assert deal["status"] == "confirming" and deal["required_confirmations"] == 32
    fake("SOL").mine(40)
    run_worker()
    assert buyer.deal(code)["status"] == "funded"
    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    seller.act(code, "payout.address", address=SOL_RECEIVER)
    seller.act(code, "payout.confirm")
    settle("SOL", blocks=2)
    deal = seller.deal(code)
    assert deal["status"] == "completed", deal["status"]
    assert fake("SOL").balance(SOL_RECEIVER) == 10 ** 9 - 5000
    assert fake("SOL").balance(deal["deposit_address"]) == 0           # swept to zero


def test_sol_fee_below_rent_minimum_is_dropped(make_app):
    from tests.conftest import Trader
    app = make_app(SOLANA_FEE_ADDRESS=SOL_SENDER, FEE_PERCENT_SOL="0.5")
    buyer, seller = Trader(app, "rent-b@example.com"), Trader(app, "rent-s@example.com")
    code = open_deal(buyer, seller, usd="15", asset="SOL")             # 0.1 SOL, fee 0.0005
    pay(buyer.deal(code))
    fake("SOL").mine(40)
    run_worker()
    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    seller.act(code, "payout.address", address=SOL_RECEIVER)
    seller.act(code, "payout.confirm")
    settle("SOL", blocks=2)
    assert seller.deal(code)["status"] == "completed"
    assert fake("SOL").balance(SOL_SENDER) == 0                        # fee skipped, not failed


def test_sol_expired_blockhash_is_replanned(trader, monkeypatch):
    from app.chains.base import ChainError
    buyer, seller = trader("bh-b@example.com"), trader("bh-s@example.com")
    code = open_deal(buyer, seller, usd="150", asset="SOL")
    pay(buyer.deal(code))
    fake("SOL").mine(40)
    run_worker()
    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    seller.act(code, "payout.address", address=SOL_RECEIVER)
    sol = adapter("SOL")
    original = sol.broadcast
    calls = {"n": 0}

    def flaky(tx):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ChainError("Blockhash not found", retryable=True)
        return original(tx)

    monkeypatch.setattr(sol, "broadcast", flaky)
    seller.act(code, "payout.confirm")
    from app.services import payouts
    job_id = db.scalar("SELECT id FROM payout_jobs")
    assert payouts.advance(job_id) == "running"                        # signed, push refused
    fake("SOL").mine(300)                                              # the blockhash expires
    settle("SOL", blocks=2)
    assert seller.deal(code)["status"] == "completed"
    statuses = [r["status"] for r in db.query("SELECT status FROM payout_txs ORDER BY id")]
    assert statuses[0] == "dropped" and statuses[-1] == "confirmed"
    assert fake("SOL").balance(SOL_RECEIVER) == 10 ** 9 - 5000         # paid exactly once


# ---------------------------------------------------- address validation --
@pytest.mark.parametrize("asset_id,bad", [
    ("ETH", "LQepn6kFpewfzHnDNuztsrUVdChaFi64nQ"),                     # Litecoin
    ("ETH", SOL_RECEIVER),                                              # Solana
    ("ETH", "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAeD"),             # bad EIP-55 checksum
    ("ETH", "0x0000000000000000000000000000000000000000"),             # burn address
    ("USDT-POLYGON", "0x1234"),
    ("SOL", EVM_RECEIVER),
    ("SOL", "11111111111111111111111111111111"),                        # a program id
    ("SOL", "LQepn6kFpewfzHnDNuztsrUVdChaFi64nQ"),
])
def test_payout_address_must_match_the_network(app, asset_id, bad):
    assert not adapter(asset_id).validate_address(bad).ok


def test_evm_address_is_normalised_to_checksum(app):
    check = adapter("USDC-BSC").validate_address(EVM_RECEIVER.lower())
    assert check.ok and check.address == EVM_RECEIVER


def test_token_contract_refused_as_payout_address(trader):
    buyer, seller = trader("tc-b@example.com"), trader("tc-s@example.com")
    code = open_deal(buyer, seller, usd="20", asset="USDT-BSC")
    pay(buyer.deal(code))
    fake("USDT-BSC").mine(15)
    run_worker()
    buyer.act(code, "release.request")
    buyer.act(code, "release.final")
    seller.act(code, "payout.address", expect=400, address=adapter("USDT-BSC").asset.contract)
