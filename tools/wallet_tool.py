"""Direct control of the escrow wallet, without the web app.

The admin panel can already force a release or a refund. This is the layer
underneath it, for when the site is down, a deal is stuck, or you simply want
to move coins yourself:

    python tools/wallet_tool.py preflight            # is this safe to take money?
    python tools/wallet_tool.py info                 # wallet identity + xpub
    python tools/wallet_tool.py deals                # every deal address + on-chain balance
    python tools/wallet_tool.py key AMM-3-XXXX       # that deal's address + private key (WIF)
    python tools/wallet_tool.py sweep AMM-3-XXXX <destination>       # dry run
    python tools/wallet_tool.py sweep AMM-3-XXXX <destination> --yes # sign + broadcast

Reads the same .env as the site, so it always derives the same addresses.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Config                                    # noqa: E402
from app.ltc.chain import ChainError, build_provider             # noqa: E402
from app.ltc.tx import (TxError, create_sweep_transaction, to_ltc,  # noqa: E402
                        validate_address)
from app.wallet import Wallet, WalletError                       # noqa: E402


def open_db(config):
    if not os.path.exists(config.db_path):
        sys.exit(f"No database at {config.db_path} - has the site run yet?")
    conn = sqlite3.connect(config.db_path)
    conn.row_factory = sqlite3.Row
    return conn


def find_deal(conn, config, code: str):
    # Case-insensitive, like the site: DEAL_PREFIX may be mixed case.
    row = conn.execute("SELECT * FROM deals WHERE code = ? COLLATE NOCASE",
                       (code.strip(),)).fetchone()
    if row is None:
        sys.exit(f"No deal with code {code!r} in {config.db_path}")
    if row["deposit_index"] is None:
        sys.exit(f"{row['code']} never issued an invoice, so it has no address.")
    return row


def cmd_info(config, wallet, args):
    print()
    print(f"  network        : {wallet.network.name}")
    print(f"  provider       : {config.CHAIN_PROVIDER}")
    print(f"  derivation     : {wallet.account_path}/0/<index>")
    print(f"  account xpub   : {wallet.account_xpub()}")
    source = ("WALLET_MNEMONIC" if config.WALLET_MNEMONIC else
              "WALLET_SEED_HEX" if config.WALLET_SEED_HEX else
              "throwaway dev seed (data/dev_seed.hex)")
    print(f"  seed source    : {source}")

    conn = open_db(config)
    row = conn.execute("SELECT value FROM counters WHERE name = 'deposit_index'").fetchone()
    used = (row["value"] + 1) if row else 0
    print(f"  addresses used : {used}")
    print("\n  Import that account xpub (watch-only) or the mnemonic itself into")
    print(f"  Electrum-LTC with derivation path {wallet.account_path} to see and")
    print("  spend every deal address from a normal wallet.\n")


def cmd_preflight(config, wallet, args):
    """Check everything that must be true before real money is accepted."""
    import requests
    from app.ltc import rates

    results = []

    def record(level, label, detail=""):
        results.append((level, label, detail))
        mark = {"ok": "  ok  ", "warn": " warn ", "fail": " FAIL "}[level]
        print(f"[{mark}] {label}" + (f"\n            {detail}" if detail else ""))

    print("\nPreflight\n" + "-" * 68)

    # --- wallet ------------------------------------------------------------
    if config.WALLET_MNEMONIC:
        words = len(config.WALLET_MNEMONIC.split())
        record("ok", f"Wallet seed: WALLET_MNEMONIC ({words} words)")
    elif config.WALLET_SEED_HEX:
        record("ok", "Wallet seed: WALLET_SEED_HEX")
    else:
        record("fail", "No wallet configured",
               "Deposits would go to a throwaway dev seed. Run "
               "tools/newwallet.py and set WALLET_MNEMONIC in .env.")

    address = wallet.address(0)
    record("ok", f"First deposit address derives: {address}",
           f"path {wallet.path(0)} on {wallet.network.name}")

    # --- chain provider ----------------------------------------------------
    if config.CHAIN_PROVIDER == "mock":
        record("fail", "CHAIN_PROVIDER=mock",
               "The simulator does not watch the real blockchain. Set "
               "CHAIN_PROVIDER=blockcypher (or blockchair) to accept payments.")
    else:
        record("ok", f"Chain provider: {config.CHAIN_PROVIDER}")
        try:
            provider = build_provider(config)
            info = provider.get_address(address)
            record("ok", "Chain provider reachable",
                   f"{address} -> {to_ltc(info['balance'])} LTC, "
                   f"{len(info['utxos'])} utxo(s)")
        except ChainError as exc:
            record("fail", "Chain provider unreachable", str(exc))

    # --- blockcypher token -------------------------------------------------
    if config.CHAIN_PROVIDER == "blockcypher":
        if not config.BLOCKCYPHER_TOKEN:
            record("warn", "No BLOCKCYPHER_TOKEN",
                   "The tokenless tier allows ~100 requests/hour, which is "
                   "only a dozen or so scans; get a free token.")
        else:
            try:
                resp = requests.get(
                    f"https://api.blockcypher.com/v1/tokens/{config.BLOCKCYPHER_TOKEN}",
                    timeout=20)
                if resp.status_code == 200:
                    data = resp.json()
                    hourly = data.get("limits", {}).get("api/hour", 0)
                    record("ok", "BlockCypher token valid",
                           f"limit {hourly or '?'}/hour, "
                           f"{data.get('hits', {}).get('api/hour', 0)} used this hour")

                    # Nothing polls on a timer: the budget is spent by
                    # people pressing Check for payments, one window at a time.
                    looks = max(config.SCAN_WINDOW_SECONDS
                                // max(config.SCAN_POLL_SECONDS, 1), 1)
                    cap = config.SCAN_MAX_PER_HOUR
                    budget = (f"{looks} lookups per press "
                              f"({config.SCAN_WINDOW_SECONDS}s window, one every "
                              f"{config.SCAN_POLL_SECONDS}s)")
                    if not cap:
                        record("warn", "Scans are uncapped",
                               f"{budget}, and SCAN_MAX_PER_HOUR=0 means nothing "
                               f"stops the {hourly or '?'}/hour limit being used "
                               f"up. A cap of {max((hourly or 100) // looks, 1)} "
                               f"would fit.")
                    elif hourly and looks * cap > hourly:
                        record("warn", "A busy deal could exhaust the API limit",
                               f"{budget} and SCAN_MAX_PER_HOUR={cap} allow "
                               f"{looks * cap}/hour against a {hourly}/hour "
                               f"limit. Lower the cap to {max(hourly // looks, 1)} "
                               f"or raise SCAN_POLL_SECONDS.")
                    else:
                        record("ok", f"Scan budget: {budget}",
                               f"at most {looks * cap}/hour for one deal "
                               f"(SCAN_MAX_PER_HOUR={cap}) against a "
                               f"{hourly or '?'}/hour limit")
                else:
                    record("fail", "BlockCypher token rejected",
                           f"HTTP {resp.status_code}: {resp.text[:120]}")
            except requests.RequestException as exc:
                record("warn", "Could not verify the token", str(exc))

    # --- pricing -----------------------------------------------------------
    price = rates.get_price(config.LTC_PRICE_FALLBACK)
    if price["price"]:
        record("ok", f"LTC price feed: ${price['price']:,.2f} from {price['source']}")
    else:
        record("fail", "No LTC price available",
               "Invoices cannot be issued without a USD->LTC rate.")

    # --- money settings ----------------------------------------------------
    if config.REQUIRED_CONFIRMATIONS < 1:
        record("fail", "REQUIRED_CONFIRMATIONS is 0",
               "Unconfirmed payments can be reversed. Use 1-3.")
    else:
        record("ok", f"Confirmations required: {config.REQUIRED_CONFIRMATIONS}")

    if config.PLATFORM_FEE_PERCENT > 0:
        if config.PLATFORM_FEE_ADDRESS:
            try:
                kind = validate_address(config.PLATFORM_FEE_ADDRESS, wallet.network)
                record("ok", f"Service fee {config.PLATFORM_FEE_PERCENT}% -> "
                             f"{config.PLATFORM_FEE_ADDRESS} [{kind['type']}]")
            except TxError as exc:
                record("fail", "PLATFORM_FEE_ADDRESS is not valid", str(exc))
        else:
            record("warn", "PLATFORM_FEE_PERCENT set without PLATFORM_FEE_ADDRESS",
                   "The fee will be skipped.")

    # --- site --------------------------------------------------------------
    if not config.MAIL_CONFIGURED:
        record("fail", "No SMTP configured",
               "Sign-in codes only print to the console, so nobody else can "
               "sign in. Set SMTP_* in .env, then check it with "
               "tools/mailtest.py.")
    else:
        record("ok", f"SMTP: {config.SMTP_HOST}:{config.SMTP_PORT}")

    if not config.BASE_URL.startswith("https://"):
        record("warn", f"BASE_URL is {config.BASE_URL}",
               "Use https in production so the session cookie is marked Secure.")
    else:
        record("ok", f"BASE_URL: {config.BASE_URL}")

    if not config.ADMIN_EMAILS:
        record("warn", "No ADMIN_EMAILS", "Nobody can moderate disputes.")
    else:
        record("ok", f"Moderators: {', '.join(config.ADMIN_EMAILS)}")

    fails = sum(1 for level, _, _ in results if level == "fail")
    warns = sum(1 for level, _, _ in results if level == "warn")
    print("-" * 68)
    if fails:
        print(f"\n  {fails} blocker(s), {warns} warning(s) - NOT ready for real money.\n")
        sys.exit(1)
    print(f"\n  Ready. {warns} warning(s).")
    print("  Do one small real deal end to end before opening it to anyone else.\n")


def cmd_deals(config, wallet, args):
    conn = open_db(config)
    rows = conn.execute(
        "SELECT * FROM deals WHERE deposit_index IS NOT NULL ORDER BY deposit_index"
    ).fetchall()
    if not rows:
        print("\n  No deal has issued an invoice yet.\n")
        return

    provider = build_provider(config) if args.balances else None
    print(f"\n  {'DEAL':<22}{'IDX':>4}  {'STATUS':<16}{'ADDRESS':<36}", end="")
    print("BALANCE" if provider else "")
    print("  " + "-" * (78 if provider else 78))
    total = 0
    for row in rows:
        address = wallet.address(row["deposit_index"])
        if address != row["deposit_address"]:
            print(f"  !! {row['code']}: derived {address} but the database says "
                  f"{row['deposit_address']} - wrong seed in .env?")
            continue
        balance = ""
        if provider:
            try:
                info = provider.get_address(address)
                total += info["balance"]
                balance = f"{to_ltc(info['balance'])} LTC" if info["balance"] else "-"
            except ChainError as exc:
                balance = f"({exc})"
        print(f"  {row['code']:<22}{row['deposit_index']:>4}  {row['status']:<16}"
              f"{address:<36}{balance}")
    if provider:
        print(f"\n  total held on-chain: {to_ltc(total)} LTC\n")
    else:
        print("\n  (add --balances to query the chain for each address)\n")


def cmd_key(config, wallet, args):
    conn = open_db(config)
    row = find_deal(conn, config, args.code)
    index = row["deposit_index"]
    node = wallet.node(index)
    print()
    print(f"  deal        : {row['code']}  ({row['status']})")
    print(f"  path        : {wallet.path(index)}")
    print(f"  address     : {node.address(wallet.network)}")
    print(f"  expected    : {row['deposit_address']}")
    if node.address(wallet.network) != row["deposit_address"]:
        sys.exit("\n  MISMATCH - the .env seed does not match this database.\n")
    if args.private:
        print(f"  private key : {node.wif(wallet.network)}")
        print("\n  Anyone with that key can spend this deal's funds. Import it into")
        print("  Electrum-LTC (Sweep) only on a machine you trust, then delete it.")
    else:
        print("\n  Re-run with --private to also print the private key (WIF).")
    print()


def cmd_sweep(config, wallet, args):
    conn = open_db(config)
    row = find_deal(conn, config, args.code)
    index = row["deposit_index"]
    address = wallet.address(index)
    if address != row["deposit_address"]:
        sys.exit("Derived address does not match the database - wrong seed in .env.")

    try:
        destination = validate_address(args.destination, wallet.network)
    except TxError as exc:
        sys.exit(f"Destination rejected: {exc}")

    provider = build_provider(config)
    try:
        info = provider.get_address(address)
    except ChainError as exc:
        sys.exit(f"Could not read {address} from the chain: {exc}")
    if not info["utxos"]:
        sys.exit(f"Nothing to sweep: {address} holds no unspent outputs.")

    try:
        signed = create_sweep_transaction(
            utxos=info["utxos"], privkey_hex=wallet.private_key_hex(index),
            destination=destination["address"], network=wallet.network,
            fee_rate=args.fee_rate or config.FEE_RATE)
    except TxError as exc:
        sys.exit(f"Could not build the transaction: {exc}")

    print()
    print(f"  deal        : {row['code']}  ({row['status']})")
    print(f"  from        : {address}   ({wallet.path(index)})")
    print(f"  to          : {destination['address']}  [{destination['type']}]")
    print(f"  inputs      : {signed['inputs']} utxo(s), "
          f"{to_ltc(sum(u.value for u in info['utxos']))} LTC")
    print(f"  network fee : {to_ltc(signed['fee'])} LTC "
          f"({args.fee_rate or config.FEE_RATE} litoshi/vB, {signed['vsize']} bytes)")
    print(f"  payout      : {to_ltc(signed['sent'])} LTC")
    print(f"  txid        : {signed['txid']}")

    if not args.yes:
        print("\n  Dry run. Nothing was broadcast. Re-run with --yes to send it.\n")
        print(f"  raw transaction:\n  {signed['raw_hex']}\n")
        return

    try:
        txid = provider.broadcast(signed["raw_hex"]) or signed["txid"]
    except ChainError as exc:
        print(f"\n  BROADCAST FAILED: {exc}")
        print("  Nothing was changed. The raw transaction, to broadcast elsewhere:")
        sys.exit(f"  {signed['raw_hex']}\n")
    print(f"\n  BROADCAST {txid}")
    print(f"  {provider.tx_url(txid)}")

    if args.mark_closed:
        status = "completed" if row["action"] == "release" else "refunded"
        now = time.time()
        conn.execute(
            "UPDATE deals SET status = ?, payout_txid = ?, payout_address = ?,"
            " payout_litoshi = ?, network_fee = ?, closed_at = ?, updated_at = ?"
            " WHERE id = ?",
            (status, txid, destination["address"], signed["sent"], signed["fee"],
             now, now, row["id"]))
        conn.commit()
        print(f"  database updated: {row['code']} marked {status}")
    else:
        print("  (the deal row was NOT changed - add --mark-closed to update it)")
    print()


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("info", help="wallet identity, derivation path and xpub")
    sub.add_parser("preflight", help="check the setup before accepting real money")

    p_deals = sub.add_parser("deals", help="every deal address")
    p_deals.add_argument("--balances", action="store_true",
                         help="query the chain for each address (slower)")

    p_key = sub.add_parser("key", help="one deal's address and private key")
    p_key.add_argument("code")
    p_key.add_argument("--private", action="store_true", help="also print the WIF")

    p_sweep = sub.add_parser("sweep", help="move a deal's funds yourself")
    p_sweep.add_argument("code")
    p_sweep.add_argument("destination")
    p_sweep.add_argument("--yes", action="store_true", help="actually broadcast")
    p_sweep.add_argument("--fee-rate", type=int, default=0, help="litoshi per vByte")
    p_sweep.add_argument("--mark-closed", action="store_true",
                         help="also mark the deal settled in the database")

    args = parser.parse_args()
    config = Config()
    try:
        wallet = Wallet(config)
    except WalletError as exc:
        sys.exit(f"Wallet: {exc}")
    {"info": cmd_info, "preflight": cmd_preflight, "deals": cmd_deals,
     "key": cmd_key, "sweep": cmd_sweep}[args.command](config, wallet, args)


if __name__ == "__main__":
    main()
