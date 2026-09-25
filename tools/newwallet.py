"""Generate escrow wallet phrases - one per chain family.

    python tools/newwallet.py                    # Litecoin, EVM and Solana
    python tools/newwallet.py --family evm       # just one
    python tools/newwallet.py --words 12 --network testnet
    python tools/newwallet.py --save             # create the missing ones and put them in .env

--save only creates phrases for chain families whose seed is still empty in
.env (it never replaces a seed - an existing one controls deal funds), asks
you to confirm you have written them down, then writes and re-checks .env.

Prints each BIP39 phrase, the addresses it derives and the .env lines.
WRITE THE PHRASES DOWN OFFLINE before anything is paid to these addresses:
each one is the only way to recover every deal on its chain family.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.chains.evm.keys import EvmKeys                              # noqa: E402
from app.chains.hd import ExtendedKey, mnemonic_to_seed              # noqa: E402
from app.chains.litecoin.keys import NETWORKS, node_address, to_xpub  # noqa: E402
from app.chains.solana.adapter import SolanaKeys                     # noqa: E402
from app.config import BASE_DIR, parse_env_file                      # noqa: E402

FAMILIES = {"litecoin": "LTC_MNEMONIC", "evm": "EVM_MNEMONIC", "solana": "SOLANA_MNEMONIC"}


def show_litecoin(seed: bytes, network: str) -> None:
    net = NETWORKS[network]
    path = f"m/44'/{net.coin_type}'/0'"
    account = ExtendedKey.from_seed(seed).derive_path(path)
    print(f"  derivation  {path}/0/n")
    print(f"  xpub        {to_xpub(account, net)}   (watch-only in Electrum-LTC)")
    for i in range(3):
        print(f"  {path}/0/{i}  {node_address(account.derive_path(f'0/{i}'), net)}")


def show_evm(seed: bytes, _network: str) -> None:
    keys = EvmKeys(seed)
    print("  derivation  m/44'/60'/0'/0/n   (same addresses on Ethereum, Polygon, BSC)")
    for i in range(3):
        print(f"  {keys.path(i)}  {keys.address(i)}")
    print(f"  gas wallet  m/44'/60'/1'/0/0  {keys.gas_address}")
    print("              fund it with POL (Polygon) and BNB (BSC) - it pays the gas")
    print("              for USDT/USDC payouts")


def show_solana(seed: bytes, _network: str) -> None:
    keys = SolanaKeys(seed)
    print("  derivation  m/44'/501'/n'/0'   (Phantom / Solflare compatible)")
    for i in range(3):
        print(f"  {keys.path(i)}  {keys.address(i)}")


SEED_SOURCES = {"litecoin": ("LTC_MNEMONIC", "WALLET_MNEMONIC", "LTC_SEED_HEX", "WALLET_SEED_HEX"),
                "evm": ("EVM_MNEMONIC",), "solana": ("SOLANA_MNEMONIC",)}


def has_seed(env: dict, family: str) -> bool:
    names = SEED_SOURCES[family]
    return any(env.get(n) or env.get(f"{n}_FILE") or env.get(f"{n}_ENCRYPTED") for n in names)


def save_to_env(path: str, values: dict[str, str]) -> None:
    """Set KEY=value lines in .env (replacing empty ones), then re-read the
    file and compare before replacing it atomically."""
    lines = open(path, encoding="utf-8-sig").read().splitlines() if os.path.exists(path) else []
    pending = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else ""
        if key in pending:
            lines[i] = f"{key}={pending.pop(key)}"
    lines += [f"{k}={v}" for k, v in pending.items()]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines).rstrip() + "\n")
    try:
        check = parse_env_file(tmp)
        if any(check.get(k) != v for k, v in values.items()):
            raise SystemExit("could not verify the new .env - nothing was changed")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--family", choices=list(FAMILIES), action="append")
    parser.add_argument("--words", type=int, default=24, choices=[12, 15, 18, 21, 24])
    parser.add_argument("--network", default="mainnet", choices=["mainnet", "testnet"])
    parser.add_argument("--save", action="store_true",
                        help="write new phrases into .env for families that have no seed yet")
    parser.add_argument("--env", default=os.path.join(BASE_DIR, ".env"))
    args = parser.parse_args()
    families = args.family or list(FAMILIES)
    if args.save:
        env = parse_env_file(args.env)
        skipped = [f for f in families if has_seed(env, f)]
        families = [f for f in families if f not in skipped]
        for family in skipped:
            print(f"  {family}: .env already has a seed - left alone (it controls deal funds)")
        if not families:
            print("  Nothing to create: every chain family already has a seed in .env.")
            return
    try:
        from mnemonic import Mnemonic
    except ImportError:
        sys.exit("pip install mnemonic")
    strength = {12: 128, 15: 160, 18: 192, 21: 224, 24: 256}[args.words]
    lines = []
    for family in families:
        phrase = Mnemonic("english").generate(strength=strength)
        print("\n" + "=" * 76)
        print(f"  {family.upper()} - WRITE THIS DOWN OFFLINE")
        print("=" * 76)
        print(f"\n  {phrase}\n")
        {"litecoin": show_litecoin, "evm": show_evm, "solana": show_solana}[family](
            mnemonic_to_seed(phrase), args.network)
        lines.append(f"{FAMILIES[family]}={phrase}")
    print("\n" + "-" * 76)
    if args.save:
        print("  Write every phrase above on paper (two copies, kept apart) BEFORE saving.")
        print("  Whoever has a phrase can take every deal's funds on that chain.\n")
        answer = input("  Type SAVED once they are written down (anything else cancels): ").strip()
        if answer.upper() != "SAVED":
            print("  Cancelled - nothing written. The phrases above are not used anywhere.")
            return
        save_to_env(args.env, dict(line.split("=", 1) for line in lines))
        print(f"\n  Saved to {args.env} and verified. Restart the app to enable these coins.")
        print("  Optional: encrypt them at rest with  python tools/seedcrypt.py encrypt EVM_MNEMONIC\n")
        return
    print("  Add to .env (or encrypt them first: python tools/seedcrypt.py):\n")
    for line in lines:
        print(f"  {line}")
    print(f"  NETWORK={args.network}\n")


if __name__ == "__main__":
    main()
