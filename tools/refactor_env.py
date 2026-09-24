"""Rewrite .env into documented sections without changing any value.

Reads the existing file with the app's own parser, backs it up, then emits a
tidy version: every key you already set keeps its exact value, the settings you
never set appear with their current effective default, and each section opens
with a short legend of what its keys do. Values are never printed.

    python tools/refactor_env.py            # show what would change
    python tools/refactor_env.py --write    # do it
    python tools/refactor_env.py --example  # regenerate .env.example

Before anything is written, the new text is parsed back with the same parser
and compared with the old values; if a single value would differ, nothing is
written at all.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.config import parse_env_file                            # noqa: E402

ENV = os.path.join(ROOT, ".env")
EXAMPLE = os.path.join(ROOT, ".env.example")
WIDTH = 78
KEY_COL = 24

SECRET_KEYS = {"WALLET_MNEMONIC", "WALLET_PASSPHRASE", "WALLET_SEED_HEX",
               "SMTP_PASS", "BLOCKCYPHER_TOKEN", "BLOCKCHAIR_KEY", "SECRET_KEY"}

# Settings the app no longer reads. Listed so the file loses them instead of
# carrying dead keys forward under "other" for ever.
RETIRED_KEYS = {
    "AUTO_WATCH": "the chain is only read during a scan window now",
    "WATCH_INTERVAL_SECONDS": "replaced by SCAN_POLL_SECONDS",
    "WATCH_MAX_AGE_MINUTES": "nothing chases an invoice on a timer any more",
    "CHAIN_POLL_SECONDS": "replaced by SCAN_POLL_SECONDS",
    "SUPPORT_URL": "no page ever rendered it",
}

# (title, tag, note, [(key, default, what it does)])
#
# Ordered by how much each section matters: the money first, cosmetics last.
# A default of None means the app derives the value from another setting, so
# it is written commented out unless you set it. Pinning a literal would
# quietly change behaviour - DEV_MODE=false in mock mode, for instance, is not
# the same as leaving it unset - and this rewrite promises to change nothing.
LAYOUT = [
    ("WALLET", "SECRET - this is the money", None, [
        ("WALLET_MNEMONIC", "", "BIP39 phrase; deposit addresses m/44'/2'/0'/0/n"),
        ("WALLET_PASSPHRASE", "", "optional BIP39 passphrase; blank means none"),
        ("DERIVATION_ACCOUNT", "0", "the account in m/44'/2'/<account>'"),
        ("WALLET_EXPOSE_KEYS", "false", "true lets moderators reveal keys in a browser"),
        ("WALLET_SEED_HEX", None, "raw seed instead of a phrase; the phrase wins"),
    ]),
    ("CHAIN", "where Litecoin is read and paid out", None, [
        ("CHAIN_PROVIDER", "mock", "mock | blockcypher | blockchair"),
        ("NETWORK", "mainnet", "mainnet | testnet"),
        ("BLOCKCYPHER_TOKEN", "", "free token; the tokenless tier throttles fast"),
        ("BLOCKCHAIR_KEY", "", "optional; raises Blockchair's rate limit"),
        ("CHAIN_FALLBACK", "blockchair", "tried when the primary API is down or throttled"),
        ("REQUIRED_CONFIRMATIONS", "1", "blocks before a deal counts as funded; 2+ is safer"),
        ("FEE_RATE_LITOSHI_PER_VBYTE", "15", "network fee paid on every payout"),
        ("LTC_PRICE_FALLBACK", "0", "USD price if every rate feed is down; 0 = refuse"),
        ("MOCK_BLOCK_SECONDS", "15", "mock chain only: seconds per fake block"),
        ("DEV_MODE", None, "Simulate payment; on by default with the mock chain"),
    ]),
    ("EMAIL", "sign-in codes",
     "With SMTP_HOST empty, codes print to the console and only you can sign\n"
     "in. Check a change with:  python tools/mailtest.py you@example.com", [
        ("SMTP_HOST", "", "e.g. smtp.gmail.com; empty = console only"),
        ("SMTP_PORT", "587", "587 with SMTP_TLS, or 465 with SMTP_SSL"),
        ("SMTP_USER", "", "the account you sign in to the mail server as"),
        ("SMTP_PASS", "", "Gmail needs an App Password, not your password"),
        ("SMTP_TLS", "true", "STARTTLS, for port 587"),
        ("SMTP_SSL", "false", "implicit TLS, for port 465"),
        ("MAIL_FROM", "Cold MM <no-reply@localhost>",
         "most providers only allow the SMTP_USER account"),
        ("LOGIN_CODE_TTL_MINUTES", "15", "how long a sign-in code works"),
        ("DEV_SHOW_CODES", None, "show codes on the page; on while SMTP_HOST is empty"),
    ]),
    ("SITE", "how the site presents itself", None, [
        ("SITE_NAME", "Cold MM", "shown in the nav, emails and the console"),
        ("SITE_TAGLINE", "Automated Litecoin Escrow", "shown beside the name"),
        ("BASE_URL", "http://127.0.0.1:5000", "public address; https:// marks cookies Secure"),
        ("HOST", "127.0.0.1", "127.0.0.1 behind a proxy; 0.0.0.0 = listen publicly"),
        ("PORT", "5000", "port the app listens on"),
        ("DEAL_PREFIX", "CMM", "deal codes look like PREFIX-12-XXXXXXXXXXXX"),
        ("SESSION_DAYS", "14", "how long a sign-in lasts"),
        ("SECRET_KEY", None, "signs cookies; generated into data/secret_key"),
        ("DATA_DIR", None, "database, uploads and backups; default ./data"),
    ]),
    ("STAFF", "who moderates", None, [
        ("ADMIN_EMAILS", "", "comma separated; these accounts get /admin"),
        ("MOD_ALERT_EMAILS", "", "dispute alerts; blank = ADMIN_EMAILS"),
    ]),
    ("MONEY", "deal limits and your cut", None, [
        ("MIN_DEAL_USD", "1", "smallest deal, in USD"),
        ("MAX_DEAL_USD", "10000", "largest deal, in USD"),
        ("PLATFORM_FEE_PERCENT", "0", "your cut, charged on release only"),
        ("PLATFORM_FEE_ADDRESS", "", "where that fee is paid; any LTC address of yours"),
    ]),
    ("PAYMENT SCANS", "the chain API budget",
     "Nothing reads the chain on a timer. One press of Check for payments\n"
     "looks every SCAN_POLL_SECONDS for SCAN_WINDOW_SECONDS, then stops.", [
        ("SCAN_WINDOW_SECONDS", "120", "how long one press keeps looking"),
        ("SCAN_POLL_SECONDS", "15", "gap between looks"),
        ("SCAN_MAX_PER_HOUR", "12", "presses allowed per deal per hour; 0 = no cap"),
        ("PAYMENT_WINDOW_MINUTES", "30", "how long an invoice is quoted for"),
    ]),
    ("CHAT ATTACHMENTS", "evidence uploads", None, [
        ("UPLOAD_MAX_MB", "8", "largest file"),
        ("UPLOAD_MAX_FILES", "4", "files per message"),
        ("UPLOAD_ALLOWED", "png,jpg,jpeg,webp,gif,pdf,txt,log", "allowed extensions"),
        ("UPLOADS_DIR", None, "default <DATA_DIR>/uploads"),
    ]),
    ("LIVE UPDATES", "deal rooms",
     "Each open deal room holds one server thread for its event stream,\n"
     "so give your WSGI server enough threads (see deploy/coldmm.service).", [
        ("SSE_ENABLED", "true", "push updates instantly; false = rooms poll"),
        ("SSE_TIMEOUT_SECONDS", "900", "reconnect a stream after this long"),
    ]),
    ("CONSOLE", "the server log", None, [
        ("LOG_REQUESTS", "normal", "quiet | normal | verbose"),
        ("LOG_COLOR", "auto", "auto | always | never"),
    ]),
]

LIVE_HEADER = [
    "This file holds real secrets: the wallet phrase that controls every",
    "deal's funds, the mail password and the API tokens. Never commit it,",
    "share it, or paste it into a chat.",
    "",
    "Restart the server after any change:   .\\restart.ps1",
]

EXAMPLE_HEADER = [
    "Copy this to .env and fill it in. Every setting has a working default",
    "except the wallet, which you must set before pointing the site at a",
    "live chain provider. Restart the server after any change.",
]

COMMON_HEADER = [
    "",
    "A line starting with # is ignored, so a commented-out setting uses its",
    "default. Wrap a value in quotes if it must keep a ' #' inside it.",
    "",
    "Laid out by tools/refactor_env.py  (python tools/refactor_env.py --write)",
]


# ---------------------------------------------------------------------------
# writing
# ---------------------------------------------------------------------------
def encode(value: str) -> str:
    """The value as it must be written so the app's parser reads it back
    unchanged. Unquoted values lose a trailing ' # comment', a leading '#'
    and surrounding spaces, so values with any of those are quoted."""
    needs_quotes = (value != value.strip()
                    or value.startswith("#")
                    or re.search(r"\s#", value)
                    or (len(value) > 1 and value[0] in "'\"" and value[-1] == value[0]))
    if not needs_quotes:
        return value
    quote = "'" if '"' in value else '"'
    return f"{quote}{value}{quote}"


def section_rule(number: int, title: str, tag: str) -> list[str]:
    left = f"#  {number}  {title}"
    right = f"{tag}  " if tag else ""
    gap = max(WIDTH - len(left) - len(right), 2)
    return ["# " + "-" * (WIDTH - 2), left + " " * gap + right.rstrip(),
            "# " + "-" * (WIDTH - 2)]


def legend(key: str, text: str) -> list[str]:
    if len(key) <= KEY_COL - 2:
        return [f"#  {key.ljust(KEY_COL)}{text}"]
    # A key too long for the column gets its note on the next line.
    return [f"#  {key}", f"#  {' ' * KEY_COL}{text}"]


def build(existing: dict, example: bool = False) -> tuple[str, list, list, list]:
    """Return (text, kept, added, dropped)."""
    known, kept, added = set(), [], []
    dropped = [k for k in existing if k in RETIRED_KEYS]
    name = existing.get("SITE_NAME") or "Cold MM"
    out = ["# " + "=" * (WIDTH - 2),
           f"#  {name}  -  configuration",
           "# " + "=" * (WIDTH - 2),
           "#"]
    out += [f"#  {line}".rstrip() for line in
            (EXAMPLE_HEADER if example else LIVE_HEADER) + COMMON_HEADER]
    out.append("# " + "=" * (WIDTH - 2))

    for number, (title, tag, note, entries) in enumerate(LAYOUT, 1):
        out += ["", ""] + section_rule(number, title, tag)
        if note:
            out += [f"#  {line}" for line in note.splitlines()] + ["#"]
        for key, _, text in entries:
            out += legend(key, text)
        out.append("#")
        for key, default, _ in entries:
            known.add(key)
            if key in existing:
                kept.append(key)
                out.append(f"{key}={encode(existing[key])}")
            elif default is None:
                out.append(f"# {key}=")
            else:
                added.append(key)
                out.append(f"{key}={encode(default)}")

    extra = [k for k in existing if k not in known and k not in RETIRED_KEYS]
    if extra:
        out += ["", ""] + section_rule(len(LAYOUT) + 1, "OTHER", "not recognised")
        out += ["#  Settings this rewrite did not recognise, kept exactly as they were.", "#"]
        out += [f"{key}={encode(existing[key])}" for key in extra]
    out.append("")
    return "\n".join(out), kept, added, dropped


# ---------------------------------------------------------------------------
# safety
# ---------------------------------------------------------------------------
def verify(text: str, existing: dict, dropped: list) -> list[str]:
    """Parse the new text back and name every key whose value would change.
    Empty means the rewrite is exact."""
    probe = ENV + ".verify"
    with open(probe, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    try:
        after = parse_env_file(probe)
    finally:
        os.remove(probe)
    return [key for key, value in existing.items()
            if key not in dropped and after.get(key) != value]


def write_atomically(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(tmp, path)


def write_example() -> None:
    """Regenerate .env.example from the same layout, so the blank file and the
    real one can never drift apart."""
    text, _, _, _ = build({}, example=True)
    write_atomically(EXAMPLE, text)
    print("\n  .env.example rewritten from the same layout.\n")


def main() -> None:
    if "--example" in sys.argv:
        write_example()
        return

    write = "--write" in sys.argv
    existing = parse_env_file(ENV)
    text, kept, added, dropped = build(existing)

    changed = verify(text, existing, dropped)
    if changed:
        print(f"\n  Refusing: {len(changed)} value(s) would not survive the rewrite: "
              + ", ".join(changed) + "\n  Nothing was written.\n")
        sys.exit(1)

    print(f"\n  {len(kept)} setting(s) kept exactly as they are (verified)")
    if added:
        print(f"  {len(added)} added with their current default: " + ", ".join(added))
    for key in dropped:
        print(f"  dropping {key} - {RETIRED_KEYS[key]}")
    secrets_present = [k for k in existing if k in SECRET_KEYS and existing[k]]
    if secrets_present:
        print(f"  {len(secrets_present)} secret(s) carried over untouched: "
              + ", ".join(secrets_present))

    if not write:
        print("\n  Dry run. Re-run with --write to replace .env "
              "(a backup is taken first).\n")
        return

    if not os.path.exists(ENV):
        write_atomically(ENV, text)
        print("\n  No .env existed; wrote a fresh one with the defaults.\n")
        return

    backup = os.path.join(ROOT, "data", "backups")
    os.makedirs(backup, exist_ok=True)
    target = os.path.join(backup, f"env-{time.strftime('%Y%m%d-%H%M%S')}.bak")
    shutil.copy2(ENV, target)
    write_atomically(ENV, text)
    print(f"\n  .env rewritten. Previous version: {os.path.relpath(target, ROOT)}")
    print("  That backup holds your secrets in plain text - delete it once "
          "you have checked the new file.\n")


if __name__ == "__main__":
    main()
