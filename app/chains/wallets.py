"""Seed material, one seed per chain family.

    litecoin  LTC_MNEMONIC (+ LTC_PASSPHRASE)  - or the legacy WALLET_MNEMONIC
    evm       EVM_MNEMONIC (+ EVM_PASSPHRASE)  - Ethereum, Polygon and BSC share it
    solana    SOLANA_MNEMONIC (+ SOLANA_PASSPHRASE)

Seeds come from the environment, a *_FILE, or an *_ENCRYPTED value (see
app/seedcrypt.py). They are derived into keys on demand and never stored,
logged or sent to a browser. With MOCK_CHAINS a throwaway development seed is
generated in DATA_DIR instead.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets

from .. import log
from .hd import mnemonic_problem, mnemonic_to_seed

# The counter each family draws deposit indexes from. EVM chains share one:
# the same key controls the same address on every EVM chain, so two deals on
# different EVM networks must never be given the same index.
COUNTERS = {"litecoin": "deposit_index", "evm": "evm_deposit_index",
            "solana": "solana_deposit_index"}


class WalletError(Exception):
    pass


class SeedVault:
    def __init__(self, config):
        self.config = config
        self._seeds: dict[str, bytes] = {}

    def seed(self, family: str) -> bytes:
        seed = self._seeds.get(family)
        if seed is None:
            seed = self._seeds[family] = self._load(family)
        return seed

    def _load(self, family: str) -> bytes:
        cfg = self.config
        prefix = {"litecoin": "LTC", "evm": "EVM", "solana": "SOLANA"}[family]
        phrase = cfg.secret(f"{prefix}_MNEMONIC")
        if phrase:
            problem = mnemonic_problem(phrase)
            if problem and len(phrase.split()) not in (12, 15, 18, 21, 24):
                raise WalletError(f"{prefix}_MNEMONIC {problem}.")
            if problem:
                log.event("warn", f"{prefix}_MNEMONIC: {problem}",
                          "addresses are still derived from it exactly as written")
            return mnemonic_to_seed(phrase, cfg.secret(f"{prefix}_PASSPHRASE"))
        if family == "litecoin" and cfg.secret("LTC_SEED_HEX"):
            try:
                seed = bytes.fromhex(cfg.secret("LTC_SEED_HEX"))
            except ValueError:
                raise WalletError("LTC_SEED_HEX is not valid hex.") from None
            if len(seed) < 16:
                raise WalletError("LTC_SEED_HEX must be at least 32 hex characters.")
            return seed
        if cfg.MOCK_CHAINS:
            return self._dev_seed(family)
        raise WalletError(f"No {family} wallet configured: set {prefix}_MNEMONIC.")

    def _dev_seed(self, family: str) -> bytes:
        """Throwaway seed for the mock chains, persisted so addresses stay
        stable across restarts. dev_seed.hex predates multi-coin and is kept."""
        path = os.path.join(self.config.DATA_DIR, "dev_seed.hex")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                value = handle.read().strip()
            try:
                base = bytes.fromhex(value)
            except ValueError:
                raise WalletError(f"{path} is corrupt; delete it for a fresh mock wallet.") from None
        else:
            base = secrets.token_bytes(32)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(base.hex())
            log.event("warn", "mock chains: generated a throwaway wallet seed", path)
        if family == "litecoin":
            return base
        return hmac.new(base, family.encode(), hashlib.sha512).digest()
