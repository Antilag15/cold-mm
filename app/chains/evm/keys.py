"""EVM key derivation (BIP44, MetaMask-compatible).

    deposit addresses   m/44'/60'/0'/0/<n>     one index per deal, shared
                                              counter across every EVM chain
    gas wallet          m/44'/60'/1'/0/0       tops up token deposit addresses
                                              with POL/BNB/ETH for gas

The same private key controls the same address on Ethereum, Polygon and BSC.
That is why EVM deals share one index counter (two deals never share an
address on any chain), and why coins sent on the wrong EVM network are still
recoverable with the deal's key.
"""
from __future__ import annotations

import threading

from coincurve import PrivateKey
from eth_utils import keccak, to_checksum_address

from ..hd import ExtendedKey

DEPOSIT_ACCOUNT = "m/44'/60'/0'"
GAS_WALLET_PATH = "m/44'/60'/1'/0/0"


def address_of(private_key: bytes) -> str:
    public = PrivateKey(private_key).public_key.format(compressed=False)
    return to_checksum_address(keccak(public[1:])[-20:])


class EvmKeys:
    def __init__(self, seed: bytes):
        root = ExtendedKey.from_seed(seed)
        self._account = root.derive_path(DEPOSIT_ACCOUNT)
        self._gas = root.derive_path(GAS_WALLET_PATH)
        self.gas_address = address_of(self._gas.key)
        self._cache: dict[int, tuple[bytes, str]] = {}
        self._lock = threading.Lock()

    def _entry(self, index: int) -> tuple[bytes, str]:
        index = int(index)
        if not 0 <= index < 0x80000000:
            raise ValueError("derivation index out of range")
        with self._lock:
            entry = self._cache.get(index)
            if entry is None:
                key = self._account.derive_path(f"0/{index}").key
                entry = self._cache[index] = (key, address_of(key))
                if len(self._cache) > 4096:
                    self._cache.clear()
                    self._cache[index] = entry
            return entry

    def address(self, index: int) -> str:
        return self._entry(index)[1]

    def private_key(self, index: int) -> bytes:
        return self._entry(index)[0]

    def gas_private_key(self) -> bytes:
        return self._gas.key

    @staticmethod
    def path(index: int) -> str:
        return f"{DEPOSIT_ACCOUNT}/0/{int(index)}"
