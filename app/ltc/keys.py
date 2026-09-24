"""Litecoin key material: BIP39 seed -> BIP32 derivation -> addresses.

Depends only on `coincurve` (libsecp256k1) plus the stdlib. Standards
compliant, so the same mnemonic restores in any BIP44 wallet using the
Litecoin coin type (m/44'/2'/0').
"""
from __future__ import annotations

import hashlib
import hmac
import unicodedata
from dataclasses import dataclass

from coincurve import PrivateKey

B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
HARDENED = 0x80000000
CURVE_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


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


MAINNET = Network(
    name="mainnet",
    p2pkh=0x30,
    p2sh=0x32,
    p2sh_legacy=0x05,
    wif=0xB0,
    bech32_hrp="ltc",
    xprv=bytes.fromhex("0488ADE4"),
    xpub=bytes.fromhex("0488B21E"),
    coin_type=2,
)

TESTNET = Network(
    name="testnet",
    p2pkh=0x6F,
    p2sh=0x3A,
    p2sh_legacy=0xC4,
    wif=0xEF,
    bech32_hrp="tltc",
    xprv=bytes.fromhex("04358394"),
    xpub=bytes.fromhex("043587CF"),
    coin_type=1,
)

NETWORKS = {"mainnet": MAINNET, "testnet": TESTNET}


# ---------------------------------------------------------------------------
# base58 / base58check
# ---------------------------------------------------------------------------
def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n > 0:
        n, rem = divmod(n, 58)
        out = B58_ALPHABET[rem] + out
    pad = 0
    for byte in data:
        if byte == 0:
            pad += 1
        else:
            break
    return "1" * pad + out


def b58decode(text: str) -> bytes:
    n = 0
    for char in text:
        idx = B58_ALPHABET.find(char)
        if idx < 0:
            raise ValueError("invalid base58 character")
        n = n * 58 + idx
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = 0
    for char in text:
        if char == "1":
            pad += 1
        else:
            break
    return b"\x00" * pad + body


def double_sha256(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def b58check_encode(payload: bytes) -> str:
    return b58encode(payload + double_sha256(payload)[:4])


def b58check_decode(text: str) -> bytes:
    raw = b58decode(text)
    if len(raw) < 5:
        raise ValueError("base58 payload too short")
    payload, checksum = raw[:-4], raw[-4:]
    if double_sha256(payload)[:4] != checksum:
        raise ValueError("bad base58 checksum")
    return payload


def hash160(data: bytes) -> bytes:
    return hashlib.new("ripemd160", hashlib.sha256(data).digest()).digest()


# ---------------------------------------------------------------------------
# BIP39 seed
# ---------------------------------------------------------------------------
def mnemonic_to_seed(mnemonic: str, passphrase: str = "") -> bytes:
    phrase = unicodedata.normalize("NFKD", " ".join(mnemonic.strip().split()))
    salt = unicodedata.normalize("NFKD", "mnemonic" + passphrase)
    return hashlib.pbkdf2_hmac("sha512", phrase.encode(), salt.encode(), 2048, 64)


# ---------------------------------------------------------------------------
# BIP32
# ---------------------------------------------------------------------------
class ExtendedKey:
    """A BIP32 extended private key."""

    def __init__(self, key: bytes, chain_code: bytes, depth: int = 0,
                 fingerprint: bytes = b"\x00\x00\x00\x00", child_number: int = 0):
        self.key = key
        self.chain_code = chain_code
        self.depth = depth
        self.fingerprint = fingerprint
        self.child_number = child_number
        self._public: bytes | None = None

    @classmethod
    def from_seed(cls, seed: bytes) -> "ExtendedKey":
        digest = hmac.new(b"Bitcoin seed", seed, hashlib.sha512).digest()
        secret, chain_code = digest[:32], digest[32:]
        if not 0 < int.from_bytes(secret, "big") < CURVE_N:
            raise ValueError("invalid master key derived from seed")
        return cls(secret, chain_code)

    @property
    def private_key(self) -> PrivateKey:
        return PrivateKey(self.key)

    @property
    def public_key(self) -> bytes:
        """Derived once. Deriving a child asks for it twice on its own, and
        the address and the xpub ask again."""
        if self._public is None:
            self._public = PrivateKey(self.key).public_key.format(compressed=True)
        return self._public

    def child(self, index: int) -> "ExtendedKey":
        if index >= HARDENED:
            data = b"\x00" + self.key + index.to_bytes(4, "big")
        else:
            data = self.public_key + index.to_bytes(4, "big")
        digest = hmac.new(self.chain_code, data, hashlib.sha512).digest()
        tweak, chain_code = digest[:32], digest[32:]
        if int.from_bytes(tweak, "big") >= CURVE_N:
            raise ValueError("derived tweak out of range; skip this index")
        # child = (IL + kpar) mod n, exactly BIP32 CKDpriv
        child_key = PrivateKey(self.key).add(tweak).secret
        return ExtendedKey(
            key=child_key,
            chain_code=chain_code,
            depth=self.depth + 1,
            fingerprint=hash160(self.public_key)[:4],
            child_number=index,
        )

    def derive_path(self, path: str) -> "ExtendedKey":
        node = self
        for part in path.strip().split("/"):
            if part in ("m", ""):
                continue
            hardened = part[-1] in "'hH"
            index = int(part.rstrip("'hH"))
            node = node.child(index + HARDENED if hardened else index)
        return node

    def to_xprv(self, network: Network) -> str:
        payload = (network.xprv + bytes([self.depth]) + self.fingerprint
                   + self.child_number.to_bytes(4, "big") + self.chain_code
                   + b"\x00" + self.key)
        return b58check_encode(payload)

    def to_xpub(self, network: Network) -> str:
        payload = (network.xpub + bytes([self.depth]) + self.fingerprint
                   + self.child_number.to_bytes(4, "big") + self.chain_code
                   + self.public_key)
        return b58check_encode(payload)

    def wif(self, network: Network) -> str:
        return b58check_encode(bytes([network.wif]) + self.key + b"\x01")

    def address(self, network: Network) -> str:
        return p2pkh_address(hash160(self.public_key), network)


def p2pkh_address(pubkey_hash: bytes, network: Network) -> str:
    return b58check_encode(bytes([network.p2pkh]) + pubkey_hash)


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
