"""End-to-end escrow test on a real TESTNET, one coin at a time.

    python tools/testnet_e2e.py SOL --airdrop            # fully automatic (devnet faucet)
    python tools/testnet_e2e.py LTC --amount 0.01
    python tools/testnet_e2e.py ETH --amount 0.001       # Sepolia
    python tools/testnet_e2e.py USDC-POLYGON --amount 1  # Amoy (gas wallet needs POL)
    python tools/testnet_e2e.py USDT-BSC --amount 1      # BSC testnet (gas wallet needs tBNB)

What it does, with the real chain adapter the site uses:
  1. derives a fresh deposit address (a high index no deal uses)
  2. waits for you to send the amount there from a faucet wallet
     (SOL: requests a devnet airdrop instead)
  3. watches it confirm, showing the counter the deal room shows
  4. signs, stores and broadcasts the payout exactly like a real release -
     including the gas top-up for tokens - and waits for it to land

Refuses to run unless NETWORK=testnet. Uses the seeds from your .env, or a
fresh throwaway phrase with --throwaway (printed, so you can recover coins).
Faucets: Litecoin testnet (litecointf.salmen.website), Sepolia/Amoy/BSC
testnet faucets from the chains' official docs, Solana devnet (built in).
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("asset")
    parser.add_argument("--amount", default="", help="amount to send, in the coin (default: small)")
    parser.add_argument("--to", default="", help="payout address (default: the escrow's own next address)")
    parser.add_argument("--airdrop", action="store_true", help="SOL only: fund from the devnet faucet")
    parser.add_argument("--throwaway", action="store_true", help="use a fresh random seed for every family")
    parser.add_argument("--index", type=int, default=0, help="derivation index (default: random high)")
    parser.add_argument("--timeout", type=int, default=1800, help="seconds to wait for each step")
    args = parser.parse_args()

    os.environ["NETWORK"] = "testnet"
    os.environ["MOCK_CHAINS"] = "false"
    os.environ.setdefault("LOG_LEVEL", "WARNING")
    if args.throwaway:
        from mnemonic import Mnemonic
        phrase = Mnemonic("english").generate(128)
        for name in ("LTC_MNEMONIC", "EVM_MNEMONIC", "SOLANA_MNEMONIC"):
            os.environ[name] = phrase
        print(f"\nthrowaway seed (keep it until the test coins are recovered):\n  {phrase}\n")

    from app import db, log, runtime
    from app.chains.base import PayoutJobView, PayoutTxView
    from app.chains.registry import Chains
    from app.config import Config
    from app.domain.amounts import format_units, to_units
    from app.domain.fees import PayoutSpec

    config = Config()
    if config.NETWORK != "testnet":
        sys.exit("refusing: this tool only runs with NETWORK=testnet")
    log.setup("pretty", "WARNING", "auto")
    db.init(config.db_path)
    chains = Chains(config)
    runtime.init(config, chains, None)
    asset = config.asset(args.asset)
    if asset is None or not asset.enabled:
        sys.exit(f"{args.asset} is not enabled on testnet: "
                 f"{asset.disabled_reason if asset else 'unknown asset'}")
    adapter = chains.adapter(asset.id)
    problems = adapter.check_ready()
    if problems:
        sys.exit("not ready: " + "; ".join(problems))

    index = args.index or 2_000_000 + int.from_bytes(os.urandom(2), "big")
    address = adapter.derive_address(index)
    default = {"LTC": "0.01", "ETH": "0.001", "SOL": "0.05"}.get(asset.id, "1")
    amount = to_units(Decimal(args.amount or default), asset.decimals)
    human = f"{format_units(amount, asset.decimals)} {asset.symbol}"
    print(f"{asset.label} on {asset.network.name}")
    print(f"  deposit address  {address}   (index {index}, {adapter.derivation_path(index)})")
    print(f"  explorer         {adapter.address_url(address)}")
    if asset.is_token:
        print(f"  gas wallet       {adapter.gas_wallet}  (needs {asset.network.native_symbol} for the payout)")

    funded_by_airdrop = False
    if args.airdrop:
        if asset.family != "solana":
            sys.exit("--airdrop is only available for SOL on devnet")
        try:
            print(f"  airdrop requested: {adapter._q('requestAirdrop', address, amount)}")
            funded_by_airdrop = True
        except Exception as exc:                          # rate limited, faucet dry...
            print(f"  airdrop refused ({str(exc)[:120]}) - fund it by hand instead:")
            print("  https://faucet.solana.com (devnet), then paste the address above")
    if not funded_by_airdrop:
        print(f"\n>>> send exactly {human} to {address} on {asset.network.name} now\n")

    deadline = time.time() + args.timeout
    cursor: dict = {}
    since = time.time() - 60
    last = None
    while True:
        state = adapter.check_deposits(address, amount, cursor, since=since)
        cursor = state.cursor
        line = (f"  received {format_units(state.received, asset.decimals)} · confirmed "
                f"{format_units(state.confirmed, asset.decimals)} · "
                f"{state.confirmations}/{state.required}")
        if line != last:
            print(line)
            last = line
        if state.wrong:
            print(f"  ! wrong asset seen: {[(w.symbol, w.amount) for w in state.wrong]}")
        if state.confirmed >= amount:
            break
        if time.time() > deadline:
            sys.exit("timed out waiting for the deposit")
        time.sleep(max(min(asset.network.poll_seconds, 15), 3))
    print("  funded ✓")

    recipient = args.to or adapter.derive_address(index + 1)
    check = adapter.validate_address(recipient)
    if not check.ok:
        sys.exit(f"payout address refused: {check.message}")
    spec = PayoutSpec(kind="refund", recipient=check.address, invoice_units=amount,
                      fee_percent=Decimal(0), fee_address="", network_fee_units=0,
                      is_token=asset.is_token, dust_units=adapter.dust_units())
    view = PayoutJobView(id=0, kind="refund", from_index=index, from_address=address, spec=spec, txs=[])
    print(f"\npaying out to {check.address}")
    settle = adapter.settle_confirmations()
    while True:
        planned = adapter.next_payout_txs(view)
        if planned is None:
            break
        if not planned:
            time.sleep(10)
            continue
        for tx in planned:
            seq = len(view.txs)
            stored = PayoutTxView(seq=seq, purpose=tx.purpose, txid=tx.txid, raw=tx.raw,
                                  status="signed", confirmations=0, nonce=tx.nonce, meta=tx.meta,
                                  created_at=time.time())
            view.txs.append(stored)
            pushed = adapter.broadcast(stored)
            print(f"  {tx.purpose:7} broadcast {pushed}\n          {adapter.tx_url(tx.txid)}")
            stored.status = "broadcast"
            while True:
                status = adapter.tx_status(stored)
                if status.state == "failed":
                    sys.exit(f"  {tx.purpose} FAILED on chain: {status.error}")
                if status.state == "dropped":
                    print("  expired unsent; re-planning")
                    stored.status = "dropped"
                    break
                if (status.state == "confirmed" and status.confirmations >= settle) or \
                        (settle == 0 and status.state == "pending"):
                    stored.status = "confirmed"
                    stored.meta.update(status.meta)
                    print(f"  {tx.purpose:7} landed ({status.confirmations} conf)")
                    break
                if time.time() > deadline:
                    sys.exit("timed out waiting for the payout to land")
                time.sleep(4)
    print("\npayout complete ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
