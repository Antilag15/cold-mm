"""Litecoin transaction construction and signing (legacy P2PKH inputs).

Escrow deposit addresses are P2PKH, so every input we ever spend is P2PKH and
pre-segwit signing is all we need. Payouts may go to P2PKH, P2SH or bech32
(v0/v1) addresses.
"""
from __future__ import annotations

from dataclasses import dataclass

from coincurve import PrivateKey

from .keys import (Network, b58check_decode, bech32_decode, double_sha256,
                   hash160)

SIGHASH_ALL = 0x01
DUST_LITOSHI = 10_000          # 0.0001 LTC - well above litecoin relay dust
COIN = 100_000_000


class TxError(Exception):
    pass


@dataclass
class Utxo:
    txid: str
    vout: int
    value: int              # litoshi
    address: str
    confirmations: int = 0

    @property
    def key(self) -> str:
        return f"{self.txid}:{self.vout}"


# ---------------------------------------------------------------------------
# script helpers
# ---------------------------------------------------------------------------
def _push(data: bytes) -> bytes:
    length = len(data)
    if length < 0x4C:
        return bytes([length]) + data
    if length <= 0xFF:
        return b"\x4c" + bytes([length]) + data
    if length <= 0xFFFF:
        return b"\x4d" + length.to_bytes(2, "little") + data
    return b"\x4e" + length.to_bytes(4, "little") + data


def _varint(n: int) -> bytes:
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + n.to_bytes(2, "little")
    if n <= 0xFFFFFFFF:
        return b"\xfe" + n.to_bytes(4, "little")
    return b"\xff" + n.to_bytes(8, "little")


def address_to_script(address: str, network: Network) -> bytes:
    """Return the scriptPubKey for a litecoin address, or raise TxError."""
    address = address.strip()
    if not address:
        raise TxError("empty address")

    decoded = bech32_decode(address, network.bech32_hrp)
    if decoded is not None:
        version, program = decoded
        opcode = 0x00 if version == 0 else 0x50 + version
        return bytes([opcode]) + _push(program)

    try:
        payload = b58check_decode(address)
    except ValueError as exc:
        raise TxError(f"not a valid {network.name} litecoin address") from exc
    if len(payload) != 21:
        raise TxError("unexpected address payload length")
    version, digest = payload[0], payload[1:]
    if version == network.p2pkh:
        return b"\x76\xa9" + _push(digest) + b"\x88\xac"
    if version in (network.p2sh, network.p2sh_legacy):
        return b"\xa9" + _push(digest) + b"\x87"
    raise TxError("address does not belong to the configured network")


def validate_address(address: str, network: Network) -> dict:
    """Validate and classify an address. Raises TxError when invalid."""
    address = (address or "").strip()
    decoded = bech32_decode(address, network.bech32_hrp)
    if decoded is not None:
        version, program = decoded
        kind = {0: "SegWit P2WPKH" if len(program) == 20 else "SegWit P2WSH",
                1: "Taproot P2TR"}.get(version, f"Witness v{version}")
        return {"address": address.lower(), "type": kind, "script_hex": address_to_script(address, network).hex()}
    payload = None
    try:
        payload = b58check_decode(address)
    except ValueError as exc:
        raise TxError("Invalid address: checksum or characters are wrong.") from exc
    if len(payload) != 21:
        raise TxError("Invalid address length.")
    version = payload[0]
    if version == network.p2pkh:
        kind = "Legacy P2PKH"
    elif version in (network.p2sh, network.p2sh_legacy):
        kind = "P2SH"
    else:
        raise TxError("That address is not a Litecoin address for this network.")
    return {"address": address, "type": kind, "script_hex": address_to_script(address, network).hex()}


# ---------------------------------------------------------------------------
# size / fee estimation
# ---------------------------------------------------------------------------
def estimate_size(n_inputs: int, n_outputs: int) -> int:
    return 10 + 148 * n_inputs + 34 * n_outputs


def estimate_fee(n_inputs: int, n_outputs: int, rate_per_vbyte: int) -> int:
    return max(estimate_size(n_inputs, n_outputs) * rate_per_vbyte, 1000)


# ---------------------------------------------------------------------------
# transaction building
# ---------------------------------------------------------------------------
def _serialize(inputs, outputs, script_sigs) -> bytes:
    raw = (1).to_bytes(4, "little")
    raw += _varint(len(inputs))
    for idx, utxo in enumerate(inputs):
        raw += bytes.fromhex(utxo.txid)[::-1]
        raw += utxo.vout.to_bytes(4, "little")
        script = script_sigs[idx]
        raw += _varint(len(script)) + script
        raw += b"\xff\xff\xff\xff"
    raw += _varint(len(outputs))
    for script, value in outputs:
        raw += value.to_bytes(8, "little")
        raw += _varint(len(script)) + script
    raw += (0).to_bytes(4, "little")
    return raw


def _sighash(inputs, outputs, index: int, script_code: bytes) -> bytes:
    scripts = [b"" for _ in inputs]
    scripts[index] = script_code
    preimage = _serialize(inputs, outputs, scripts) + SIGHASH_ALL.to_bytes(4, "little")
    return double_sha256(preimage)


def create_sweep_transaction(utxos, privkey_hex: str, destination: str,
                             network: Network, fee_rate: int,
                             extra_outputs=None):
    """Spend every UTXO, paying `extra_outputs` in full and the remainder
    (minus the network fee) to `destination`.

    extra_outputs: list of (address, litoshi) - the fee and a returned
    overpayment. Raises TxError when the remainder would be dust; the caller
    decides whether to retry without the fee output.
    Returns dict(raw_hex, txid, fee, sent, platform_fee, outputs).
    """
    utxos = list(utxos)
    if not utxos:
        raise TxError("No unspent outputs available to spend.")
    extra_outputs = list(extra_outputs or [])

    key = PrivateKey(bytes.fromhex(privkey_hex))
    pubkey = key.public_key.format(compressed=True)
    our_script = b"\x76\xa9" + _push(hash160(pubkey)) + b"\x88\xac"

    total_in = sum(u.value for u in utxos)
    fixed = []
    for address, amount in extra_outputs:
        if amount >= DUST_LITOSHI:
            fixed.append((address_to_script(address, network), int(amount)))
    fixed_total = sum(v for _, v in fixed)

    n_out = len(fixed) + 1
    fee = estimate_fee(len(utxos), n_out, fee_rate)
    payout = total_in - fixed_total - fee
    if payout < DUST_LITOSHI:
        raise TxError(
            f"Balance {total_in} litoshi is too small to cover the outputs "
            f"({fixed_total}) and the network fee ({fee} litoshi).")

    outputs = fixed + [(address_to_script(destination, network), payout)]

    script_sigs = []
    for index in range(len(utxos)):
        digest = _sighash(utxos, outputs, index, our_script)
        signature = key.sign(digest, hasher=None)      # DER, low-S
        script_sigs.append(_push(signature + bytes([SIGHASH_ALL])) + _push(pubkey))

    raw = _serialize(utxos, outputs, script_sigs)
    txid = double_sha256(raw)[::-1].hex()
    return {
        "raw_hex": raw.hex(),
        "txid": txid,
        "fee": fee,
        "sent": payout,
        "platform_fee": fixed_total,
        "vsize": len(raw),
        "inputs": len(utxos),
    }


def parse_outpoints(raw_hex: str) -> list[tuple[str, int]]:
    """(txid, vout) of every input of a legacy (non-witness) transaction -
    what it spends. Used by the mock chain to mark coins spent."""
    raw = bytes.fromhex(raw_hex)
    pos = 4

    def varint(pos):
        first = raw[pos]
        if first < 0xFD:
            return first, pos + 1
        width = {0xFD: 2, 0xFE: 4, 0xFF: 8}[first]
        return int.from_bytes(raw[pos + 1:pos + 1 + width], "little"), pos + 1 + width

    count, pos = varint(pos)
    out = []
    for _ in range(count):
        txid = raw[pos:pos + 32][::-1].hex()
        vout = int.from_bytes(raw[pos + 32:pos + 36], "little")
        pos += 36
        script_len, pos = varint(pos)
        pos += script_len + 4
        out.append((txid, vout))
    return out


def to_ltc(litoshi: int) -> str:
    """Exact decimal string. Integer arithmetic, because a float cannot hold
    every litoshi amount and money must never be rounded on display."""
    litoshi = int(litoshi)
    sign = "-" if litoshi < 0 else ""
    whole, frac = divmod(abs(litoshi), COIN)
    return f"{sign}{whole}.{frac:08d}"
