"""Validate the legacy sighash algorithm against real on-chain transactions.

Signing correctly is the one thing this project cannot get wrong, and a locally
self-consistent signature would still verify even if the preimage were wrong.
So this pulls real confirmed Litecoin P2PKH transactions off the chain and
checks that OUR sighash reproduces the digest their signatures commit to.

    python tools/verify_sighash.py [--count 3]
"""
from __future__ import annotations

import argparse
import os
import sys

import requests
from coincurve import PublicKey

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.chains.litecoin import tx as txmod  # noqa: E402
from app.chains.hd import b58check_decode  # noqa: E402

API = "https://api.blockcypher.com/v1/ltc/main"
TIMEOUT = 25


def get(path, **params):
    resp = requests.get(f"{API}{path}", params=params, timeout=TIMEOUT)
    if resp.status_code == 429:
        sys.exit("blockcypher rate limit hit - try again in a minute")
    resp.raise_for_status()
    return resp.json()


def read_varint(buf, pos):
    first = buf[pos]
    if first < 0xFD:
        return first, pos + 1
    if first == 0xFD:
        return int.from_bytes(buf[pos + 1:pos + 3], "little"), pos + 3
    if first == 0xFE:
        return int.from_bytes(buf[pos + 1:pos + 5], "little"), pos + 5
    return int.from_bytes(buf[pos + 1:pos + 9], "little"), pos + 9


def parse(raw: bytes) -> dict:
    pos = 0
    version = int.from_bytes(raw[0:4], "little"); pos = 4
    if raw[pos] == 0x00:                       # segwit marker
        return {"segwit": True}
    n_in, pos = read_varint(raw, pos)
    vin = []
    for _ in range(n_in):
        txid = raw[pos:pos + 32][::-1].hex(); pos += 32
        vout = int.from_bytes(raw[pos:pos + 4], "little"); pos += 4
        n, pos = read_varint(raw, pos)
        script = raw[pos:pos + n]; pos += n
        seq = int.from_bytes(raw[pos:pos + 4], "little"); pos += 4
        vin.append({"txid": txid, "vout": vout, "script": script, "sequence": seq})
    n_out, pos = read_varint(raw, pos)
    vout_list = []
    for _ in range(n_out):
        value = int.from_bytes(raw[pos:pos + 8], "little"); pos += 8
        n, pos = read_varint(raw, pos)
        vout_list.append((raw[pos:pos + n], value)); pos += n
    locktime = int.from_bytes(raw[pos:pos + 4], "little")
    return {"segwit": False, "version": version, "vin": vin,
            "vout": vout_list, "locktime": locktime}


def split_scriptsig(script: bytes):
    size = script[0]
    sig = script[1:1 + size]
    rest = script[1 + size:]
    return sig, rest[1:1 + rest[0]]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=3)
    args = parser.parse_args()

    print("fetching recent litecoin blocks...")
    tip = get("")["height"]
    checked = inputs_checked = 0
    failures = 0

    for offset in range(0, 40):
        if checked >= args.count:
            break
        block = get(f"/blocks/{tip - offset}", txstart=0, limit=60)
        for txid in block.get("txids", []):
            if checked >= args.count:
                break
            try:
                data = get(f"/txs/{txid}", includeHex="true", limit=50)
            except requests.HTTPError:
                continue
            raw = bytes.fromhex(data.get("hex", ""))
            if not raw:
                continue
            parsed = parse(raw)
            if parsed.get("segwit") or parsed["version"] != 1 or parsed["locktime"] != 0:
                continue
            if any(v["sequence"] != 0xFFFFFFFF for v in parsed["vin"]):
                continue
            addresses = [i.get("addresses", [None])[0] for i in data["inputs"]]
            if not all(a and a.startswith("L") for a in addresses):
                continue      # legacy P2PKH inputs only
            if len(addresses) != len(parsed["vin"]):
                continue

            # Rebuild the objects our signer works with...
            utxos = [txmod.Utxo(txid=v["txid"], vout=v["vout"], value=0,
                                address=addresses[i])
                     for i, v in enumerate(parsed["vin"])]
            outputs = parsed["vout"]

            good = True
            for index, vin in enumerate(parsed["vin"]):
                try:
                    sig, pub = split_scriptsig(vin["script"])
                except IndexError:
                    good = False
                    break
                prevout_script = (b"\x76\xa9" + bytes([20])
                                  + b58check_decode(addresses[index])[1:]
                                  + b"\x88\xac")
                # ...and hash them with the production sighash code.
                digest = txmod._sighash(utxos, outputs, index, prevout_script)
                try:
                    valid = PublicKey(pub).verify(sig[:-1], digest, hasher=None)
                except Exception:
                    valid = False
                inputs_checked += 1
                if not valid:
                    good = False
                    print(f"  FAIL {txid} input {index}")
            if good:
                checked += 1
                print(f"  ok   {txid}  ({len(parsed['vin'])} inputs, "
                      f"{len(outputs)} outputs)")
            else:
                failures += 1

    print(f"\n{checked} real transactions reproduced exactly "
          f"({inputs_checked} input signatures verified), {failures} failed")
    sys.exit(1 if failures or not checked else 0)


if __name__ == "__main__":
    main()
