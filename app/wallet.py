"""HD wallet: one derived deposit address per deal."""
from __future__ import annotations

import os
import secrets

from .ltc.keys import NETWORKS, ExtendedKey, mnemonic_to_seed


class WalletError(Exception):
    pass


class Wallet:
    """BIP44 wallet: m/44'/<coin>'/<account>'/0/<index>."""

    def __init__(self, config):
        self.config = config
        self.network = NETWORKS.get(config.NETWORK)
        if self.network is None:
            raise WalletError(f"unknown NETWORK {config.NETWORK!r}")
        self.master = ExtendedKey.from_seed(self._seed())
        self.account_path = (f"m/44'/{self.network.coin_type}'/"
                             f"{config.DERIVATION_ACCOUNT}'")
        self.account = self.master.derive_path(self.account_path)
        # Derivation is elliptic-curve work. The moderator's address list asks
        # for the same handful of indexes several times over, so keep them.
        self._nodes: dict[int, ExtendedKey] = {}

    # -- seed material ------------------------------------------------------
    def _seed(self) -> bytes:
        cfg = self.config
        if cfg.WALLET_MNEMONIC:
            words = cfg.WALLET_MNEMONIC.split()
            if len(words) not in (12, 15, 18, 21, 24):
                raise WalletError(
                    "WALLET_MNEMONIC must be a 12-24 word BIP39 phrase.")
            return mnemonic_to_seed(cfg.WALLET_MNEMONIC, cfg.WALLET_PASSPHRASE)
        if cfg.WALLET_SEED_HEX:
            try:
                seed = bytes.fromhex(cfg.WALLET_SEED_HEX)
            except ValueError:
                raise WalletError("WALLET_SEED_HEX is not valid hex.") from None
            if len(seed) < 16:
                raise WalletError("WALLET_SEED_HEX must be at least 32 hex chars.")
            return seed
        if cfg.CHAIN_PROVIDER == "mock":
            return self._dev_seed()
        raise WalletError(
            "No wallet configured. Set WALLET_MNEMONIC (or WALLET_SEED_HEX) in .env "
            "before running against a live chain provider.")

    def _dev_seed(self) -> bytes:
        """Throwaway seed for mock mode, persisted so addresses stay stable."""
        path = os.path.join(self.config.DATA_DIR, "dev_seed.hex")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                value = handle.read().strip()
            if value:
                try:
                    return bytes.fromhex(value)
                except ValueError:
                    raise WalletError(f"{path} is corrupt; delete it to start "
                                      f"a fresh mock wallet.") from None
        seed = secrets.token_bytes(32)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(seed.hex())
        from . import console
        console.event("warn", "mock mode: generated a throwaway wallet seed", path)
        return seed

    # -- derivation ---------------------------------------------------------
    def node(self, index: int) -> ExtendedKey:
        try:
            index = int(index)
        except (TypeError, ValueError):
            raise WalletError("derivation index must be a whole number")
        if index < 0 or index >= 0x80000000:
            raise WalletError("derivation index out of range")
        node = self._nodes.get(index)
        if node is None:
            node = self.account.derive_path(f"0/{index}")
            if len(self._nodes) > 1024:
                self._nodes.clear()
            self._nodes[index] = node
        return node

    def address(self, index: int) -> str:
        return self.node(index).address(self.network)

    def private_key_hex(self, index: int) -> str:
        return self.node(index).key.hex()

    def path(self, index: int) -> str:
        return f"{self.account_path}/0/{index}"

    def account_xpub(self) -> str:
        return self.account.to_xpub(self.network)

    def describe(self) -> dict:
        return {
            "network": self.network.name,
            "path": self.account_path,
            "xpub": self.account_xpub(),
            "first_address": self.address(0),
        }
