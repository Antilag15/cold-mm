"""Direct control of the escrow wallets, without the web app.

The admin panel can force a release or refund and recover stray funds. This
is the layer underneath it, for when the site is down, a deal is stuck, or
you want to move coins yourself. It reads the same .env and database as the
site, so it derives exactly the same addresses.

    python tools/wallet_tool.py preflight              # safe to take real money?
    python tools/wallet_tool.py info                   # paths, xpub, gas wallet
    python tools/wallet_tool.py deals [--balances]     # every deal address (+ on chain)
    python tools/wallet_tool.py key CMM-3-XXXX         # that deal's private key
    python tools/wallet_tool.py sweep CMM-3-XXXX <to>  # dry run: what would be sent
    python tools/wallet_tool.py sweep CMM-3-XXXX <to> --yes            # sign + broadcast
    python tools/wallet_tool.py sweep CMM-3-XXXX <to> --asset USDT-BSC --yes
                                              # a coin sent on the wrong EVM network
    python tools/wallet_tool.py sweep CMM-3-XXXX <to> --token 0x2791... --yes
                                              # a wrong token (EVM)

`sweep` stops the deal from being paid twice only if the site is also not
paying it: check the admin panel first, and mark the deal closed afterwards.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def boot():
    from app import db, log, runtime
    from app.chains.registry import Chains
    from app.config import Config
    config = Config()
    log.setup("pretty", "WARNING", "auto")
    if not os.path.exists(config.db_path):
        sys.exit(f"No database at {config.db_path} - has the site run yet?")
    db.init(config.db_path)
    chains = Chains(config)
    runtime.init(config, chains, None)
    return config, chains


def deal_row(code: str):
    from app import models
    try:
        deal = models.deal_by_code(code)
    except Exception:
        sys.exit(f"No deal {code!r}")
    if deal["deposit_index"] is None:
        sys.exit(f"{deal['code']} never issued an invoice, so it has no address.")
    return deal


def verified_adapter(chains, deal, asset_id: str | None = None):
    adapter = chains.adapter(asset_id or deal["asset"], allow_disabled=True)
    derived = adapter.derive_address(deal["deposit_index"])
    if derived.lower() != deal["deposit_address"].lower():
        sys.exit(f"STOP: the configured seed derives {derived} at index {deal['deposit_index']},\n"
                 f"but the deal's address is {deal['deposit_address']}. Wrong seed in .env?")
    return adapter


# ---------------------------------------------------------------- commands --
def cmd_preflight(config, chains, args) -> int:
    from app.services import pricing
    failures = 0

    def report(ok: bool, text: str):
        nonlocal failures
        failures += 0 if ok else 1
        print(f"  {'ok  ' if ok else 'FAIL'}  {text}")

    print()
    problems, warnings = config.problems()
    report(not config.MOCK_CHAINS, "real chains (MOCK_CHAINS=false)")
    report(config.NETWORK == "mainnet" or args.testnet_ok, f"network {config.NETWORK}")
    report(config.MAIL_CONFIGURED, "SMTP configured")
    report(config.SECURE_COOKIES, f"https BASE_URL ({config.BASE_URL})")
    for problem in problems:
        report(False, problem)
    for asset in config.ASSETS.values():
        if not asset.enabled:
            print(f"  --    {asset.id} disabled: {asset.disabled_reason}")
            continue
        adapter = chains.adapter(asset.id)
        issues = adapter.check_ready()
        report(not issues, f"{asset.id} chain ready" + (f": {'; '.join(issues)}" if issues else ""))
        quote = pricing.quote(asset.symbol)
        report(bool(quote.price) and not quote.stale,
               f"{asset.symbol} price {quote.price} from {quote.source}")
    evm = [a for a in config.enabled_assets() if a.family == "evm" and a.is_token]
    seen = set()
    for asset in evm:
        if asset.network.id in seen:
            continue
        seen.add(asset.network.id)
        adapter = chains.adapter(asset.id)
        balance = adapter.native_balance(adapter.gas_wallet)
        minimum = max(asset.network.gas_wallet_min_units, 1)
        from app.domain.amounts import format_units
        native = lambda units: format_units(units, asset.network.native_decimals)  # noqa: E731
        report(balance >= minimum, f"gas wallet on {asset.network.name}: {native(balance)} "
                                   f"{asset.network.native_symbol} (minimum {native(minimum)})"
                                   f"  {adapter.gas_wallet}")
    for warning in warnings:
        print(f"  warn  {warning}")
    print(f"\n  {'READY' if not failures else f'{failures} problem(s) - not ready for real money'}\n")
    return 1 if failures else 0


def cmd_info(config, chains, args) -> int:
    print(f"\n  network  {config.NETWORK}{'  (MOCK CHAINS)' if config.MOCK_CHAINS else ''}")
    done = set()
    for asset in config.ASSETS.values():
        if asset.family in done or not config.has_wallet(asset.family):
            continue
        done.add(asset.family)
        adapter = chains.adapter(asset.id, allow_disabled=True)
        print(f"\n  {asset.family}")
        print(f"    derivation   {adapter.derivation_path(0)}  (deal index 0; one index per deal)")
        print(f"    first addr   {adapter.derive_address(0)}")
        if hasattr(adapter, "xpub"):
            print(f"    xpub         {adapter.xpub()}")
        if hasattr(adapter, "gas_wallet"):
            print(f"    gas wallet   {adapter.gas_wallet}")
    print()
    return 0


def cmd_deals(config, chains, args) -> int:
    from app import db
    from app.domain.amounts import format_units
    rows = db.query("SELECT * FROM deals WHERE deposit_index IS NOT NULL "
                    "ORDER BY deposit_family, deposit_index")
    print()
    for row in rows:
        asset = config.asset(row["asset"])
        line = (f"  {row['code']:24} {row['asset']:13} {row['status']:16} "
                f"{row['deposit_family']}/{row['deposit_index']:<5} {row['deposit_address']}")
        if args.balances and asset:
            try:
                bal = chains.adapter(asset.id, allow_disabled=True).get_balance(row["deposit_address"])
                line += f"  {format_units(bal.total, asset.decimals)} {asset.symbol}"
            except Exception as exc:
                line += f"  (lookup failed: {str(exc)[:40]})"
            time.sleep(0.2)
        print(line)
    print(f"\n  {len(rows)} address(es)\n")
    return 0


def cmd_key(config, chains, args) -> int:
    deal = deal_row(args.code)
    adapter = verified_adapter(chains, deal)
    print(f"\n  {deal['code']}  {deal['asset']}  {deal['deposit_address']}")
    print(f"  path {adapter.derivation_path(deal['deposit_index'])}")
    typed = input("  Type the deal code again to reveal its private key: ").strip()
    if typed.lower() != deal["code"].lower():
        sys.exit("  not revealed")
    print(f"\n  private key: {adapter.export_key(deal['deposit_index'])}\n")
    print("  Anyone with this key can move the funds. Clear your terminal history.\n")
    return 0


def cmd_sweep(config, chains, args) -> int:
    from app.chains.base import PayoutJobView, PayoutTxView
    from app.domain.amounts import format_units
    from app.domain.fees import PayoutSpec
    deal = deal_row(args.code)
    adapter = verified_adapter(chains, deal, args.asset)
    check = adapter.validate_address(args.destination)
    if not check.ok:
        sys.exit(f"  destination refused: {check.message}")
    asset = adapter.asset
    spec = PayoutSpec(kind="recovery", recipient=check.address, invoice_units=0,
                      fee_percent=Decimal(0), fee_address="", network_fee_units=0,
                      is_token=asset.is_token or bool(args.token), dust_units=adapter.dust_units(),
                      token_contract=(args.token or "").lower())
    view = PayoutJobView(id=0, kind="recovery", from_index=deal["deposit_index"],
                         from_address=deal["deposit_address"], spec=spec, txs=[])
    balance = adapter.get_balance(deal["deposit_address"])
    print(f"\n  {deal['code']} on {asset.network.name}: "
          f"{format_units(balance.total, asset.decimals)} {asset.symbol} "
          f"({format_units(balance.confirmed, asset.decimals)} confirmed)")
    if not args.yes:
        planned = adapter.next_payout_txs(view)
        for tx in planned or []:
            print(f"  would send ({tx.purpose}): {tx.meta.get('amounts') or tx.meta}")
            print(f"    txid {tx.txid}")
        print("\n  dry run - nothing broadcast. Add --yes to send.\n")
        return 0
    settle = adapter.settle_confirmations()
    while True:
        planned = adapter.next_payout_txs(view)
        if planned is None:
            break
        if not planned:
            print("  waiting for funds to confirm...")
            time.sleep(15)
            continue
        for tx in planned:
            stored = PayoutTxView(seq=len(view.txs), purpose=tx.purpose, txid=tx.txid, raw=tx.raw,
                                  status="signed", confirmations=0, nonce=tx.nonce, meta=tx.meta,
                                  created_at=time.time())
            view.txs.append(stored)
            print(f"  {tx.purpose}: broadcast {adapter.broadcast(stored)}")
            print(f"    {adapter.tx_url(tx.txid)}")
            while True:
                status = adapter.tx_status(stored)
                if status.state == "failed":
                    sys.exit(f"  FAILED on chain: {status.error}")
                if status.state == "dropped":
                    stored.status = "dropped"
                    break
                if (status.state == "confirmed" and status.confirmations >= settle) or \
                        (settle == 0 and status.state == "pending"):
                    stored.status = "confirmed"
                    break
                time.sleep(4)
    print("\n  swept. Record it on the deal in the admin panel (note + archive/restore as needed).\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    pre = sub.add_parser("preflight")
    pre.add_argument("--testnet-ok", action="store_true")
    sub.add_parser("info")
    deals = sub.add_parser("deals")
    deals.add_argument("--balances", action="store_true")
    key = sub.add_parser("key")
    key.add_argument("code")
    sweep = sub.add_parser("sweep")
    sweep.add_argument("code")
    sweep.add_argument("destination")
    sweep.add_argument("--asset", default=None, help="another EVM network's asset, e.g. USDT-BSC")
    sweep.add_argument("--token", default="", help="an ERC-20 contract to move instead")
    sweep.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    config, chains = boot()
    return {"preflight": cmd_preflight, "info": cmd_info, "deals": cmd_deals, "key": cmd_key,
            "sweep": cmd_sweep}[args.command](config, chains, args)


if __name__ == "__main__":
    raise SystemExit(main())
