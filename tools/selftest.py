"""Cryptography self-test: published BIP32/BIP39 vectors + transaction checks.

    python tools/selftest.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from coincurve import PublicKey  # noqa: E402

from app.ltc import keys, tx  # noqa: E402
from app.ltc.keys import (MAINNET, Network, ExtendedKey, b58check_decode,
                          mnemonic_to_seed)  # noqa: E402

BITCOIN = Network(name="bitcoin", p2pkh=0x00, p2sh=0x05, p2sh_legacy=0x05,
                  wif=0x80, bech32_hrp="bc",
                  xprv=bytes.fromhex("0488ADE4"), xpub=bytes.fromhex("0488B21E"),
                  coin_type=0)

PASS, FAIL = 0, 0


def check(label, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
        print(f"  ok   {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}\n       got  {got}\n       want {want}")


def info(label, value):
    print(f"  ..   {label}: {value}")


def read_varint(buf, pos):
    first = buf[pos]
    if first < 0xFD:
        return first, pos + 1
    if first == 0xFD:
        return int.from_bytes(buf[pos + 1:pos + 3], "little"), pos + 3
    if first == 0xFE:
        return int.from_bytes(buf[pos + 1:pos + 5], "little"), pos + 5
    return int.from_bytes(buf[pos + 1:pos + 9], "little"), pos + 9


def parse_tx(raw: bytes) -> dict:
    """A deliberately separate deserialiser, so the test does not reuse the
    same code that produced the bytes."""
    pos = 0
    version = int.from_bytes(raw[pos:pos + 4], "little"); pos += 4
    n_in, pos = read_varint(raw, pos)
    inputs = []
    for _ in range(n_in):
        txid = raw[pos:pos + 32][::-1].hex(); pos += 32
        vout = int.from_bytes(raw[pos:pos + 4], "little"); pos += 4
        length, pos = read_varint(raw, pos)
        script = raw[pos:pos + length].hex(); pos += length
        sequence = int.from_bytes(raw[pos:pos + 4], "little"); pos += 4
        inputs.append({"txid": txid, "vout": vout, "script": script,
                       "sequence": sequence})
    n_out, pos = read_varint(raw, pos)
    outputs = []
    for _ in range(n_out):
        value = int.from_bytes(raw[pos:pos + 8], "little"); pos += 8
        length, pos = read_varint(raw, pos)
        outputs.append({"value": value, "script": raw[pos:pos + length].hex()})
        pos += length
    locktime = int.from_bytes(raw[pos:pos + 4], "little"); pos += 4
    return {"version": version, "inputs": inputs, "outputs": outputs,
            "locktime": locktime, "trailing": len(raw) - pos}


def bech32_encode(hrp: str, witver: int, program: bytes) -> str:
    """Reference BIP173 encoder - only used by this test to build fixtures."""
    data = [witver] + keys._convertbits(list(program), 8, 5)
    values = keys._bech32_hrp_expand(hrp) + data
    polymod = keys._bech32_polymod(values + [0, 0, 0, 0, 0, 0]) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(keys.BECH32_CHARSET[d] for d in data + checksum)


def split_scriptsig(script: bytes):
    """scriptSig for P2PKH is: push(sig+hashtype) push(pubkey)"""
    size = script[0]
    signature = script[1:1 + size]
    rest = script[1 + size:]
    return signature, rest[1:1 + rest[0]]


print("\nBIP32 test vector 1 (github.com/bitcoin/bips/blob/master/bip-0032)")
seed = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
master = ExtendedKey.from_seed(seed)
check("m xprv", master.to_xprv(BITCOIN),
      "xprv9s21ZrQH143K3QTDL4LXw2F7HEK3wJUD2nW2nRk4stbPy6cq3jPPqjiChkVvvNK"
      "mPGJxWUtg6LnF5kejMRNNU3TGtRBeJgk33yuGBxrMPHi")
check("m xpub", master.to_xpub(BITCOIN),
      "xpub661MyMwAqRbcFtXgS5sYJABqqG9YLmC4Q1Rdap9gSE8NqtwybGhePY2gZ29ESFj"
      "qJoCu1Rupje8YtGqsefD265TMg7usUDFdp6W1EGMcet8")
check("m/0' xprv", master.derive_path("m/0'").to_xprv(BITCOIN),
      "xprv9uHRZZhk6KAJC1avXpDAp4MDc3sQKNxDiPvvkX8Br5ngLNv1TxvUxt4cV1rGL5h"
      "j6KCesnDYUhd7oWgT11eZG7XnxHrnYeSvkzY7d2bhkJ7")
check("m/0'/1 xpub", master.derive_path("m/0'/1").to_xpub(BITCOIN),
      "xpub6ASuArnXKPbfEwhqN6e3mwBcDTgzisQN1wXN9BJcM47sSikHjJf3UFHKkNAWbWM"
      "iGj7Wf5uMash7SyYq527Hqck2AxYysAA7xmALppuCkwQ")
check("m/0'/1/2'/2/1000000000 xprv",
      master.derive_path("m/0'/1/2'/2/1000000000").to_xprv(BITCOIN),
      "xprvA41z7zogVVwxVSgdKUHDy1SKmdb533PjDz7J6N6mV6uS3ze1ai8FHa8kmHScGpW"
      "mj4WggLyQjgPie1rFSruoUihUZREPSL39UNdE3BBDu76")

print("\nBIP32 test vector 3 (leading-zero edge case)")
master3 = ExtendedKey.from_seed(bytes.fromhex(
    "4b381541583be4423346c643850da4b320e46a87ae3d2a4e6da11eba819cd4acba45d239319ac14f863b8d5ab5a0d0c64d2e8a1e7d1457df2e5a3c51c73235be"))
check("m xprv", master3.to_xprv(BITCOIN),
      "xprv9s21ZrQH143K25QhxbucbDDuQ4naNntJRi4KUfWT7xo4EKsHt2QJDu7KXp1A3u7"
      "Bi1j8ph3EGsZ9Xvz9dGuVrtHHs7pXeTzjuxBrCmmhgC6")

print("\nBIP39 test vector (trezor)")
phrase = ("abandon abandon abandon abandon abandon abandon abandon abandon "
          "abandon abandon abandon about")
check("seed", mnemonic_to_seed(phrase).hex(),
      "5eb00bbddcf069084889a8ab9155568165f5c453ccb85e70811aaed6f6da5fc1"
      "9a5ac40b389cd370d086206dec8aa6c43daea6690f20ad3d8d48b2d2ce9e38e4")

bip39_master = ExtendedKey.from_seed(mnemonic_to_seed(phrase))
check("BIP44 BTC m/44'/0'/0'/0/0 address",
      bip39_master.derive_path("m/44'/0'/0'/0/0").address(BITCOIN),
      "1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA")
info("BIP44 LTC m/44'/2'/0'/0/0 address",
     bip39_master.derive_path("m/44'/2'/0'/0/0").address(MAINNET))

print("\nLitecoin address encoding")
reference = "LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvT"       # from a live escrow invoice
payload = b58check_decode(reference)
check("reference address version byte", payload[0], MAINNET.p2pkh)
check("re-encode round trip", keys.p2pkh_address(payload[1:], MAINNET), reference)
check("legacy P2PKH detected",
      tx.validate_address(reference, MAINNET)["type"], "Legacy P2PKH")
check("P2PKH scriptPubKey",
      tx.address_to_script(reference, MAINNET).hex(),
      "76a914" + payload[1:].hex() + "88ac")

print("\nAddress validation")
for bad in ["", "not-an-address", "1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA",
            "LLdEL6LCXFKvkksUeoZFxLdvG7MtgmLQvX"]:
    try:
        tx.validate_address(bad, MAINNET)
        print(f"  FAIL accepted invalid address {bad!r}")
        FAIL += 1
    except tx.TxError:
        PASS += 1
        print(f"  ok   rejected {bad[:24]!r}")

P2SH_ADDRESS = keys.b58check_encode(bytes([MAINNET.p2sh]) + payload[1:])
BECH32_ADDRESS = bech32_encode("ltc", 0, payload[1:])
for good in [P2SH_ADDRESS, BECH32_ADDRESS]:
    try:
        result = tx.validate_address(good, MAINNET)
        PASS += 1
        print(f"  ok   accepted {good[:24]}... -> {result['type']}")
    except tx.TxError as exc:
        FAIL += 1
        print(f"  FAIL rejected valid address {good}: {exc}")

print("\nbech32 checksum vs published BIP173 vectors")
BITCOIN_BECH32 = Network(name="bitcoin", p2pkh=0x00, p2sh=0x05, p2sh_legacy=0x05,
                         wif=0x80, bech32_hrp="bc", xprv=BITCOIN.xprv,
                         xpub=BITCOIN.xpub, coin_type=0)
decoded = keys.bech32_decode("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4", "bc")
check("BIP173 P2WPKH decodes", decoded is not None and decoded[0] == 0, True)
check("BIP173 P2WPKH scriptPubKey",
      tx.address_to_script("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4",
                           BITCOIN_BECH32).hex(),
      "0014751e76e8199196d454941c45d1b3a323f1433bd6")
check("BIP173 P2WSH scriptPubKey",
      tx.address_to_script(
          "bc1qrp33g0q5c5txsp9arysrx4k6zdkfs4nce4xj0gdcccefvpysxf3qccfmv3",
          BITCOIN_BECH32).hex(),
      "0020" + "1863143c14c5166804bd19203356da136c985678cd4d27a1b8c6329604903262")
for bad_bech32 in ["bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5",   # bad checksum
                   "bc1rw5uspcuh",                                  # too short
                   "tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx"]:   # wrong hrp
    if keys.bech32_decode(bad_bech32, "bc") is None:
        PASS += 1
        print(f"  ok   rejected {bad_bech32[:26]}")
    else:
        FAIL += 1
        print(f"  FAIL accepted invalid bech32 {bad_bech32}")

print("\nTransaction building and signing")
node = bip39_master.derive_path("m/44'/2'/0'/0/0")
utxos = [tx.Utxo(txid="a" * 64, vout=0, value=5_000_000, address=node.address(MAINNET),
                 confirmations=6),
         tx.Utxo(txid="b" * 64, vout=1, value=3_000_000, address=node.address(MAINNET),
                 confirmations=6)]
signed = tx.create_sweep_transaction(
    utxos=utxos, privkey_hex=node.key.hex(), destination=reference,
    network=MAINNET, fee_rate=15,
    extra_outputs=[(P2SH_ADDRESS, 80_000)])

raw = bytes.fromhex(signed["raw_hex"])
check("two inputs consumed", signed["inputs"], 2)
check("outputs balance", signed["sent"] + signed["platform_fee"] + signed["fee"],
      8_000_000)
check("txid is 32 bytes hex", len(signed["txid"]), 64)
check("raw starts with version 1", raw[:4].hex(), "01000000")
check("raw ends with locktime 0", raw[-4:].hex(), "00000000")
info("size", f"{len(raw)} bytes, fee {signed['fee']} litoshi")

print("\nIndependent re-parse of the signed transaction")
parsed = parse_tx(raw)
check("parser consumed the whole buffer", parsed["trailing"], 0)
check("input count", len(parsed["inputs"]), 2)
check("output count", len(parsed["outputs"]), 2)
check("input 0 txid (little endian in the wire format)",
      parsed["inputs"][0]["txid"], "a" * 64)
check("input 1 vout", parsed["inputs"][1]["vout"], 1)
check("output 0 = platform fee", parsed["outputs"][0]["value"], 80_000)
check("output 1 = payout", parsed["outputs"][1]["value"], signed["sent"])
check("output 1 script is the destination",
      parsed["outputs"][1]["script"],
      tx.address_to_script(reference, MAINNET).hex())

script_code = tx.address_to_script(node.address(MAINNET), MAINNET)
outputs = [(tx.address_to_script(P2SH_ADDRESS, MAINNET), 80_000),
           (tx.address_to_script(reference, MAINNET), signed["sent"])]
pubkey = PublicKey(node.public_key)
all_valid = True
for index, vin in enumerate(parsed["inputs"]):
    sig, pub = split_scriptsig(bytes.fromhex(vin["script"]))
    digest = tx._sighash(utxos, outputs, index, script_code)
    valid = (pub == node.public_key
             and sig[-1] == 0x01                       # SIGHASH_ALL
             and pubkey.verify(sig[:-1], digest, hasher=None))
    all_valid = all_valid and valid
check("every input signature verifies against its own sighash", all_valid, True)

print(f"\n{PASS} passed, {FAIL} failed\n")
sys.exit(1 if FAIL else 0)
