"""Encrypting wallet seeds at rest.

A seed can be given to the app three ways, checked in this order:

    EVM_MNEMONIC_ENCRYPTED=amm1:...     ciphertext made by tools/seedcrypt.py
    EVM_MNEMONIC_FILE=/run/secrets/x    a file holding the plain value
    EVM_MNEMONIC=word word ...          the plain value

The encrypted form is AES-256-GCM under a key stretched with scrypt from
SEED_ENCRYPTION_KEY (or the file named by SEED_ENCRYPTION_KEY_FILE). Keep that
key somewhere other than the .env file - a systemd credential, a Docker secret,
a password manager - so a leaked .env or backup alone does not leak the seed.
"""
from __future__ import annotations

import base64
import os

PREFIX = "amm1:"
_SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}


class SeedCryptError(Exception):
    pass


def _key(passphrase: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    return Scrypt(salt=salt, length=32, **_SCRYPT).derive(passphrase.encode())


def encrypt(plaintext: str, passphrase: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if len(passphrase) < 12:
        raise SeedCryptError("Use an encryption key of at least 12 characters.")
    salt, nonce = os.urandom(16), os.urandom(12)
    sealed = AESGCM(_key(passphrase, salt)).encrypt(nonce, plaintext.encode(), b"automm-seed")
    return PREFIX + base64.urlsafe_b64encode(salt + nonce + sealed).decode()


def decrypt(token: str, passphrase: str) -> str:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    token = token.strip()
    if not token.startswith(PREFIX):
        raise SeedCryptError("Encrypted values start with 'amm1:'.")
    try:
        raw = base64.urlsafe_b64decode(token[len(PREFIX):].encode())
    except (ValueError, TypeError):
        raise SeedCryptError("The encrypted value is not valid base64.") from None
    if len(raw) < 16 + 12 + 16:
        raise SeedCryptError("The encrypted value is truncated.")
    salt, nonce, sealed = raw[:16], raw[16:28], raw[28:]
    try:
        return AESGCM(_key(passphrase, salt)).decrypt(nonce, sealed, b"automm-seed").decode()
    except InvalidTag:
        raise SeedCryptError("Wrong SEED_ENCRYPTION_KEY, or the value was altered.") from None
