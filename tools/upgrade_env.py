"""Bring an older .env up to the current layout, keeping every value.

    python tools/upgrade_env.py                  # show the plan (no values printed)
    python tools/upgrade_env.py --write          # apply it
    python tools/upgrade_env.py --write --set WALLET_EXPOSE_KEYS=false

The new file follows .env.example (every section and its explanations),
filled with your values. Old names are renamed (WALLET_MNEMONIC ->
LTC_MNEMONIC, PLATFORM_FEE_ADDRESS -> LTC_FEE_ADDRESS, ...), obsolete ones
are dropped, CHAIN_PROVIDER becomes MOCK_CHAINS + LTC_PROVIDERS with the
free esplora first, and anything the tool does not know is carried over at
the end. Values are never printed and no backup copy is written (a second
plaintext copy of a seed is a liability); instead the new file is re-read
and compared value by value before it atomically replaces the old one.
"""
from __future__ import annotations

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import BASE_DIR, parse_env_file      # noqa: E402

RENAMED = {
    "WALLET_MNEMONIC": "LTC_MNEMONIC",
    "WALLET_PASSPHRASE": "LTC_PASSPHRASE",
    "WALLET_SEED_HEX": "LTC_SEED_HEX",
    "DERIVATION_ACCOUNT": "LTC_ACCOUNT",
    "FEE_RATE_LITOSHI_PER_VBYTE": "LTC_FEE_RATE",
    "PLATFORM_FEE_ADDRESS": "LTC_FEE_ADDRESS",
    "LTC_PRICE_FALLBACK": "PRICE_FALLBACK_LTC",
}
OBSOLETE = {"SCAN_WINDOW_SECONDS", "SCAN_POLL_SECONDS", "SCAN_MAX_PER_HOUR",
            "CHAIN_PROVIDER", "CHAIN_FALLBACK"}
LINE = re.compile(r"^(#\s*)?([A-Z][A-Z0-9_]*)=(.*)$")


def plan(old: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """New values by key, and a human-readable list of what happened."""
    new: dict[str, str] = {}
    notes: list[str] = []
    for key, value in old.items():
        if key in RENAMED:
            target = RENAMED[key]
            if target in old:
                notes.append(f"dropped {key} (you also have {target}, which wins)")
                continue
            if target == "PRICE_FALLBACK_LTC" and value.strip() in ("", "0"):
                notes.append(f"dropped {key} (0 = no fallback, the default)")
                continue
            new[target] = value
            notes.append(f"renamed {key} -> {target}")
        elif key in OBSOLETE:
            if key not in ("CHAIN_PROVIDER", "CHAIN_FALLBACK"):
                notes.append(f"dropped {key} (no longer used)")
        else:
            new[key] = value
    provider = old.get("CHAIN_PROVIDER", "").strip().lower()
    if provider:
        if "MOCK_CHAINS" not in old:
            new["MOCK_CHAINS"] = "true" if provider == "mock" else "false"
            notes.append(f"CHAIN_PROVIDER -> MOCK_CHAINS={new['MOCK_CHAINS']}")
        if "LTC_PROVIDERS" not in old:
            chain = ["esplora"] + [p.strip().lower() for p in
                                   (provider, *old.get("CHAIN_FALLBACK", "").split(","))
                                   if p.strip() and p.strip().lower() not in ("mock", "esplora")]
            chain += [p for p in ("blockcypher", "blockchair") if p not in chain]
            new["LTC_PROVIDERS"] = ",".join(dict.fromkeys(chain))
            notes.append("CHAIN_PROVIDER/CHAIN_FALLBACK -> LTC_PROVIDERS=" + new["LTC_PROVIDERS"]
                         + " (the free esplora first; keyed APIs only as fallbacks)")
    return new, notes


def quote(value: str) -> str:
    """Write a value so parse_env_file reads it back exactly."""
    needs = (value != value.strip() or re.search(r"\s#", value) or value[:1] in ("'", '"', "#"))
    if not needs:
        return value
    return f'"{value}"' if '"' not in value else f"'{value}'"


def render(template: list[str], values: dict[str, str]) -> str:
    out: list[str] = []
    used: set[str] = set()
    for raw in template:
        line = raw.rstrip("\n")
        match = LINE.match(line)
        if not match:
            out.append(line)
            continue
        commented, key = match.group(1), match.group(2)
        if key in values and key not in used:
            out.append(f"{key}={quote(values[key])}")
            used.add(key)
        elif commented or key in used:
            out.append(line)
        else:
            out.append(line)            # template default for a setting you never had
    extra = [k for k in values if k not in used]
    if extra:
        out += ["", "# ----------------------------------------------------------------------------",
                "#  Carried over from your previous .env (not in .env.example)",
                "# ----------------------------------------------------------------------------"]
        out += [f"{k}={quote(values[k])}" for k in extra]
    return "\n".join(out).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--env", default=os.path.join(BASE_DIR, ".env"))
    parser.add_argument("--write", action="store_true", help="replace the file (default: show the plan)")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="also set a value, e.g. --set WALLET_EXPOSE_KEYS=false")
    args = parser.parse_args()

    if not os.path.exists(args.env):
        print(f"no file at {args.env}", file=sys.stderr)
        return 1
    old = parse_env_file(args.env)
    values, notes = plan(old)
    for item in args.set:
        key, _, value = item.partition("=")
        key = key.strip().upper()
        if not LINE.match(f"{key}=x"):
            print(f"bad --set {item!r}", file=sys.stderr)
            return 2
        values[key] = value.strip()
        notes.append(f"set {key}")
    with open(os.path.join(BASE_DIR, ".env.example"), encoding="utf-8") as handle:
        text = render(handle.readlines(), values)

    print(f"\n  {len(old)} settings read from {args.env}")
    for note in notes:
        print(f"  - {note}")
    kept = sorted(k for k in values if k in old and not any(n.startswith(f"set {k}") for n in notes))
    print(f"  - kept as they were: {', '.join(kept) if kept else 'none'}")
    if not args.write:
        print("\n  Nothing written. Run again with --write to apply.\n")
        return 0

    tmp = args.env + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    try:
        check = parse_env_file(tmp)
        wrong = [k for k, v in values.items() if check.get(k) != v]
        lost = [k for k in old if k not in RENAMED and k not in OBSOLETE and k not in check]
        if wrong or lost:
            raise SystemExit(f"verification failed for {wrong + lost} - the old .env is untouched")
        os.replace(tmp, args.env)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    print(f"\n  Wrote {args.env} - every value re-read and verified.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
