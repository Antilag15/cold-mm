"""Generate a fresh escrow wallet.

    python tools/newwallet.py            # 24 words
    python tools/newwallet.py --words 12

Prints the BIP39 phrase, the account xpub and the first few deposit
addresses. Back the phrase up offline before putting it in .env.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.ltc.keys import NETWORKS, ExtendedKey, mnemonic_to_seed  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--words", type=int, default=24, choices=[12, 15, 18, 21, 24])
    parser.add_argument("--network", default="mainnet", choices=list(NETWORKS))
    parser.add_argument("--passphrase", default="")
    parser.add_argument("--account", type=int, default=0)
    args = parser.parse_args()

    try:
        from mnemonic import Mnemonic
    except ImportError:
        sys.exit("pip install mnemonic  (needed only for this helper)")

    strength = {12: 128, 15: 160, 18: 192, 21: 224, 24: 256}[args.words]
    phrase = Mnemonic("english").generate(strength=strength)

    network = NETWORKS[args.network]
    master = ExtendedKey.from_seed(mnemonic_to_seed(phrase, args.passphrase))
    path = f"m/44'/{network.coin_type}'/{args.account}'"
    account = master.derive_path(path)

    print("\n" + "=" * 72)
    print("  WRITE THIS DOWN OFFLINE - it is the only way to recover escrowed funds")
    print("=" * 72)
    print(f"\n  {phrase}\n")
    print("=" * 72)
    print(f"network        : {network.name}")
    print(f"derivation     : {path}/0/n")
    print(f"account xpub   : {account.to_xpub(network)}")
    if args.passphrase:
        print("passphrase     : (set - it is required alongside the phrase)")
    print("\nfirst deposit addresses:")
    for index in range(5):
        node = account.derive_path(f"0/{index}")
        print(f"  {path}/0/{index}  {node.address(network)}")
    print("\nAdd to .env:")
    print(f'  WALLET_MNEMONIC={phrase}')
    if args.passphrase:
        print(f"  WALLET_PASSPHRASE={args.passphrase}")
    print(f"  DERIVATION_ACCOUNT={args.account}")
    print(f"  NETWORK={network.name}\n")


if __name__ == "__main__":
    main()
