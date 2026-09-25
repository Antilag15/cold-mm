"""Read-only checks against the real public testnets.

    pytest -m live            (needs internet; skipped otherwise)

Each adapter talks to a real node: chain id, token decimals on chain, fee
parameters, and a full deposit check of a freshly generated, never-used
address - which proves the response parsing matches reality, something the
fake nodes cannot. Nothing is signed or sent.
"""
from __future__ import annotations

import time

import pytest

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    import os
    from mnemonic import Mnemonic
    phrase = Mnemonic("english").generate(128)            # throwaway, never funded
    env = {"APP_ENV": "test", "MOCK_CHAINS": "false", "NETWORK": "testnet",
           "LTC_MNEMONIC": phrase, "EVM_MNEMONIC": phrase, "SOLANA_MNEMONIC": phrase,
           "SECRET_KEY": "x" * 40, "DATA_DIR": str(tmp_path_factory.mktemp("live")),
           "ENV_FILE": str(tmp_path_factory.mktemp("live") / "none.env"),
           "LOG_LEVEL": "WARNING", "LTC_PROVIDERS": "esplora"}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    from app.config import Config
    from app.chains.registry import Chains
    from app import db, runtime
    config = Config()
    db.init(config.db_path)
    chains = Chains(config)
    runtime.init(config, chains, None)
    yield config, chains
    for key, value in old.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def enabled(config):
    return [a.id for a in config.enabled_assets()]


def test_testnet_assets_enabled(live):
    config, _ = live
    ids = enabled(config)
    # USDT has no official Tether token on Amoy, so it is off there by design.
    assert {"LTC", "ETH", "SOL", "USDC-POLYGON", "USDT-BSC", "USDC-BSC"} <= set(ids)
    assert "USDT-POLYGON" not in ids


@pytest.mark.parametrize("asset_id", ["LTC", "ETH", "SOL", "USDC-POLYGON", "USDT-BSC", "USDC-BSC"])
def test_live_ready_and_empty_deposit(live, asset_id):
    _, chains = live
    adapter = chains.adapter(asset_id)
    assert adapter.check_ready() == [], adapter.check_ready()
    address = adapter.derive_address(987_654)            # never used by anyone
    state = adapter.check_deposits(address, 10 ** 6, {}, since=time.time() - 120)
    assert state.received == 0 and state.confirmed == 0 and not state.wrong
    assert state.required >= 1
    balance = adapter.get_balance(address)
    assert balance.total == 0
    # the watcher's one-call check for empty invoices
    assert adapter.quick_received(address) in (0, None)
    assert (adapter.quick_received(address) is None) == (asset_id == "LTC")


@pytest.mark.parametrize("asset_id", ["ETH", "USDC-POLYGON", "USDT-BSC"])
def test_live_evm_fee_parameters(live, asset_id):
    _, chains = live
    params, max_fee = chains.adapter(asset_id)._fee_params()
    assert max_fee > 0
    assert ("gasPrice" in params) == (asset_id == "USDT-BSC")


def test_live_solana_blockhash_and_rent(live):
    _, chains = live
    sol = chains.adapter("SOL")
    assert sol._rent_minimum() > 0
    latest = sol._q("getLatestBlockhash", {"commitment": "confirmed"})
    assert latest["value"]["blockhash"]


def test_live_litecoin_testnet_addresses(live):
    _, chains = live
    ltc = chains.adapter("LTC")
    assert ltc.derive_address(0)[0] in "mn"              # testnet P2PKH
    assert ltc.validate_address(ltc.derive_address(1)).ok
    assert not ltc.validate_address("LQepn6kFpewfzHnDNuztsrUVdChaFi64nQ").ok   # mainnet refused
