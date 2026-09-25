"""Litecoin network parameters and address encodings.

Derivation is BIP44 at m/44'/2'/<account>'/0/<n> (coin type 1 on testnet), so
the same mnemonic restores in any Litecoin wallet. The generic BIP32/BIP39
code lives in app/chains/hd.py.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..hd import ExtendedKey, b58check_decode, b58check_encode, double_sha256, hash160

# Re-exported for tx.py and the providers.
__all__ = ["Network", "MAINNET", "TESTNET", "NETWORKS", "ExtendedKey", "b58check_decode",
           "b58check_encode", "double_sha256", "hash160", "p2pkh_address", "node_address",
           "node_wif", "to_xpub", "bech32_decode"]


@dataclass(frozen=True)
class Network:
    name: str
    p2pkh: int          # base58 version byte for L... addresses
    p2sh: int           # base58 version byte for M... addresses
    p2sh_legacy: int    # deprecated litecoin P2SH prefix (3...)
    wif: int
    bech32_hrp: str
    xprv: bytes
    xpub: bytes
    coin_type: int


MAINNET = Network(name="mainnet", p2pkh=0x30, p2sh=0x32, p2sh_legacy=0x05, wif=0xB0,
                  bech32_hrp="ltc", xprv=bytes.fromhex("0488ADE4"),
                  xpub=bytes.fromhex("0488B21E"), coin_type=2)

TESTNET = Network(name="testnet", p2pkh=0x6F, p2sh=0x3A, p2sh_legacy=0xC4, wif=0xEF,
                  bech32_hrp="tltc", xprv=bytes.fromhex("04358394"),
                  xpub=bytes.fromhex("043587CF"), coin_type=1)

NETWORKS = {"mainnet": MAINNET, "testnet": TESTNET}


def p2pkh_address(pubkey_hash: bytes, network: Network) -> str:
    return b58check_encode(bytes([network.p2pkh]) + pubkey_hash)


def node_address(node: ExtendedKey, network: Network) -> str:
    return p2pkh_address(hash160(node.public_key), network)


def node_wif(node: ExtendedKey, network: Network) -> str:
    return b58check_encode(bytes([network.wif]) + node.key + b"\x01")


def to_xpub(node: ExtendedKey, network: Network) -> str:
    return node.serialize(network.xpub, private=False)


# ---------------------------------------------------------------------------
# bech32 (BIP173/BIP350) - needed to pay out to ltc1... addresses
# ---------------------------------------------------------------------------
BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _bech32_polymod(values):
    generator = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for value in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ value
        for i in range(5):
            chk ^= generator[i] if ((top >> i) & 1) else 0
    return chk


def _bech32_hrp_expand(hrp: str):
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _bech32_verify(hrp: str, data):
    const = _bech32_polymod(_bech32_hrp_expand(hrp) + list(data))
    if const == 1:
        return "bech32"
    if const == 0x2BC830A3:
        return "bech32m"
    return None


def _convertbits(data, frombits, tobits, pad=True):
    acc = 0
    bits = 0
    ret = []
    maxv = (1 << tobits) - 1
    for value in data:
        if value < 0 or (value >> frombits):
            return None
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad:
        if bits:
            ret.append((acc << (tobits - bits)) & maxv)
    elif bits >= frombits or ((acc << (tobits - bits)) & maxv):
        return None
    return ret


def bech32_decode(address: str, hrp: str):
    """Return (witness_version, witness_program) or None if invalid."""
    if any(ord(c) < 33 or ord(c) > 126 for c in address):
        return None
    if address.lower() != address and address.upper() != address:
        return None
    address = address.lower()
    pos = address.rfind("1")
    if pos < 1 or pos + 7 > len(address) or len(address) > 90:
        return None
    if address[:pos] != hrp:
        return None
    if any(c not in BECH32_CHARSET for c in address[pos + 1:]):
        return None
    data = [BECH32_CHARSET.find(c) for c in address[pos + 1:]]
    spec = _bech32_verify(hrp, data)
    if spec is None:
        return None
    decoded = _convertbits(data[:-6][1:], 5, 8, False)
    if decoded is None or not 2 <= len(decoded) <= 40:
        return None
    version = data[0]
    if version > 16:
        return None
    if version == 0 and len(decoded) not in (20, 32):
        return None
    if (version == 0) != (spec == "bech32"):
        return None
    return version, bytes(decoded)
