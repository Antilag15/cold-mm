"""Hierarchical-deterministic key derivation shared by every chain family.

    BIP39   mnemonic -> 64-byte seed
    BIP32   secp256k1 derivation (Litecoin, every EVM chain)
    SLIP-10 ed25519 derivation, hardened only (Solana, m/44'/501'/n'/0')

Plus the base58 and hash helpers the address encoders need. Depends only on
coincurve (libsecp256k1) and the standard library; covered by the published
BIP32 / SLIP-10 test vectors in tests/test_hd.py.
"""
from __future__ import annotations

import hashlib
import hmac
import unicodedata

from coincurve import PrivateKey

HARDENED = 0x80000000
CURVE_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


# ---------------------------------------------------------------- hashes --
def double_sha256(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()


def hash160(data: bytes) -> bytes:
    return hashlib.new("ripemd160", hashlib.sha256(data).digest()).digest()


# ---------------------------------------------------------------- base58 --
def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n > 0:
        n, rem = divmod(n, 58)
        out = B58_ALPHABET[rem] + out
    pad = len(data) - len(data.lstrip(b"\x00"))
    return "1" * pad + out


def b58decode(text: str) -> bytes:
    n = 0
    for char in text:
        idx = B58_ALPHABET.find(char)
        if idx < 0:
            raise ValueError("invalid base58 character")
        n = n * 58 + idx
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(text) - len(text.lstrip("1"))
    return b"\x00" * pad + body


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


# ----------------------------------------------------------------- BIP39 --
def mnemonic_to_seed(mnemonic: str, passphrase: str = "") -> bytes:
    phrase = unicodedata.normalize("NFKD", " ".join(mnemonic.strip().split()))
    salt = unicodedata.normalize("NFKD", "mnemonic" + (passphrase or ""))
    return hashlib.pbkdf2_hmac("sha512", phrase.encode(), salt.encode(), 2048, 64)


def mnemonic_problem(mnemonic: str) -> str | None:
    """Why this is not a valid English BIP39 phrase, or None. The checksum
    is verified when the optional `mnemonic` package is installed."""
    words = mnemonic.split()
    if len(words) not in (12, 15, 18, 21, 24):
        return "must be 12, 15, 18, 21 or 24 words"
    try:
        from mnemonic import Mnemonic
    except ImportError:
        return None
    checker = Mnemonic("english")
    unknown = [w for w in words if w not in checker.wordlist]
    if unknown:
        return f"{len(unknown)} word(s) are not in the BIP39 English list"
    if not checker.check(" ".join(words)):
        return "the checksum does not match (a word is probably mistyped)"
    return None


# ----------------------------------------------------------------- BIP32 --
class ExtendedKey:
    """A BIP32 extended private key on secp256k1."""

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
    def public_key(self) -> bytes:
        """Compressed; derived once."""
        if self._public is None:
            self._public = PrivateKey(self.key).public_key.format(compressed=True)
        return self._public

    @property
    def public_key_uncompressed(self) -> bytes:
        return PrivateKey(self.key).public_key.format(compressed=False)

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
        return ExtendedKey(key=child_key, chain_code=chain_code, depth=self.depth + 1,
                           fingerprint=hash160(self.public_key)[:4], child_number=index)

    def derive_path(self, path: str) -> "ExtendedKey":
        node = self
        for index in parse_path(path):
            node = node.child(index)
        return node

    def serialize(self, version: bytes, private: bool) -> str:
        payload = (version + bytes([self.depth]) + self.fingerprint
                   + self.child_number.to_bytes(4, "big") + self.chain_code
                   + (b"\x00" + self.key if private else self.public_key))
        return b58check_encode(payload)


def parse_path(path: str) -> list[int]:
    out = []
    for part in path.strip().split("/"):
        if part in ("m", ""):
            continue
        hardened = part[-1] in "'hH"
        index = int(part.rstrip("'hH"))
        if not 0 <= index < HARDENED:
            raise ValueError(f"path index out of range: {part}")
        out.append(index + HARDENED if hardened else index)
    return out


# --------------------------------------------------------------- SLIP-10 --
def slip10_ed25519(seed: bytes, path: str) -> bytes:
    """32-byte ed25519 private seed at `path`. SLIP-10 allows only hardened
    derivation on ed25519; a non-hardened segment is an error, not a guess."""
    digest = hmac.new(b"ed25519 seed", seed, hashlib.sha512).digest()
    key, chain_code = digest[:32], digest[32:]
    for index in parse_path(path):
        if index < HARDENED:
            raise ValueError("ed25519 derivation supports hardened indexes only")
        data = b"\x00" + key + index.to_bytes(4, "big")
        digest = hmac.new(chain_code, data, hashlib.sha512).digest()
        key, chain_code = digest[:32], digest[32:]
    return key
