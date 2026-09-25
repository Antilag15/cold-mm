"""Encrypt a wallet phrase (or any secret) for storage in .env.

    python tools/seedcrypt.py encrypt EVM_MNEMONIC
    python tools/seedcrypt.py check EVM_MNEMONIC_ENCRYPTED

`encrypt` asks for the secret and the encryption key without echoing them and
prints a line to put in .env:

    EVM_MNEMONIC_ENCRYPTED=amm1:...

Give the app the key separately - SEED_ENCRYPTION_KEY_FILE pointing at a file
only the service user can read (a Docker/systemd secret), not in .env - so a
leaked .env or backup alone reveals nothing. Lose the key and the encrypted
value is useless: keep the plain phrase written down offline regardless.

`check` reads the value from .env / the environment and confirms the key in
SEED_ENCRYPTION_KEY(_FILE) opens it (it never prints the secret).
"""
from __future__ import annotations

import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import seedcrypt                       # noqa: E402
from app.config import load_dotenv              # noqa: E402


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in ("encrypt", "check"):
        print(__doc__)
        return 2
    command, name = sys.argv[1], sys.argv[2].upper()
    if command == "encrypt":
        secret = getpass.getpass(f"{name} (not shown): ").strip()
        if not secret:
            sys.exit("nothing entered")
        key = getpass.getpass("encryption key (12+ chars, not shown): ")
        if key != getpass.getpass("again: "):
            sys.exit("the keys do not match")
        token = seedcrypt.encrypt(secret, key)
        assert seedcrypt.decrypt(token, key) == secret
        print(f"\n{name}_ENCRYPTED={token}\n")
        print("Remove the plain value from .env, and provide the key through "
              "SEED_ENCRYPTION_KEY_FILE.")
        return 0
    load_dotenv()
    token = os.environ.get(name if name.endswith("_ENCRYPTED") else f"{name}_ENCRYPTED", "")
    if not token:
        sys.exit(f"{name} is not set")
    key_file = os.environ.get("SEED_ENCRYPTION_KEY_FILE")
    key = open(key_file, encoding="utf-8").read().strip() if key_file else \
        os.environ.get("SEED_ENCRYPTION_KEY", "")
    if not key:
        key = getpass.getpass("encryption key (not shown): ")
    try:
        words = seedcrypt.decrypt(token, key)
    except seedcrypt.SeedCryptError as exc:
        sys.exit(f"cannot open it: {exc}")
    print(f"ok - it opens ({len(words.split())} words)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
