"""Builds one adapter per enabled asset from the configuration.

    chains = Chains(config)
    adapter = chains.adapter("USDT-POLYGON")

Adapters are built lazily and cached. Assets of one family share their key
material and, for EVM, their RPC client per network.
"""
from __future__ import annotations

import os
import threading

from .base import ChainAdapter, ChainError
from .mockstore import MockStore
from .wallets import COUNTERS, SeedVault


class Chains:
    def __init__(self, config):
        self.config = config
        self.vault = SeedVault(config)
        self.mock_store = MockStore(os.path.join(config.DATA_DIR, "mock_chain.sqlite3")) \
            if config.MOCK_CHAINS else None
        self._adapters: dict[str, ChainAdapter] = {}
        self._shared: dict[str, object] = {}
        self._lock = threading.RLock()

    # -- lookup ------------------------------------------------------------------
    def asset(self, asset_id: str):
        asset = self.config.asset(asset_id)
        if asset is None:
            raise ChainError(f"unknown asset {asset_id!r}", public="Unknown coin.", retryable=False)
        return asset

    def adapter(self, asset_id: str, allow_disabled: bool = False) -> ChainAdapter:
        """The adapter for an asset. Disabled assets are still available to
        code that manages existing deals (allow_disabled) - switching a coin
        off must never strand the deals already holding it."""
        asset = self.asset(asset_id)
        if not asset.enabled and not allow_disabled:
            raise ChainError(f"{asset.id} is disabled: {asset.disabled_reason}",
                             public=f"{asset.label} is not available right now.",
                             retryable=False)
        with self._lock:
            adapter = self._adapters.get(asset.id)
            if adapter is None:
                adapter = self._adapters[asset.id] = self._build(asset)
            return adapter

    def warm(self) -> threading.Thread:
        """Build every enabled adapter in the background, so the first
        request for an EVM deal doesn't pay for importing eth-account."""
        def run():
            from .. import log
            for asset in self.config.enabled_assets():
                try:
                    self.adapter(asset.id)
                except Exception:   # a broken asset is reported by health checks
                    log.get("chains").debug("warm-up of %s failed", asset.id, exc_info=True)
        thread = threading.Thread(target=run, name="chains-warm", daemon=True)
        thread.start()
        return thread

    def enabled(self) -> list:
        return self.config.enabled_assets()

    @staticmethod
    def counter(family: str) -> str:
        return COUNTERS[family]

    def shared(self, key: str, factory):
        with self._lock:
            if key not in self._shared:
                self._shared[key] = factory()
            return self._shared[key]

    # -- construction --------------------------------------------------------------
    def _build(self, asset) -> ChainAdapter:
        cfg = self.config
        family = asset.family
        if family == "litecoin":
            from .litecoin.adapter import LitecoinAdapter
            from .litecoin import providers
            provider = self.shared(f"ltc-provider:{asset.network.id}", lambda: providers.build(
                cfg.LTC_PROVIDERS, cfg.NETWORK, asset.network.esplora_url, cfg, self.mock_store))
            return LitecoinAdapter(asset, self.vault.seed("litecoin"), cfg.LTC_ACCOUNT,
                                   provider, cfg.LTC_FEE_RATE, cfg.NETWORK)
        if family == "evm":
            from .evm.adapter import build as build_evm
            return build_evm(asset, self)
        if family == "solana":
            from .solana.adapter import build as build_solana
            return build_solana(asset, self)
        raise ChainError(f"no adapter for chain family {family!r}", retryable=False)
