"""The handful of ERC-20 ABI encodings the escrow needs, by hand.

    transfer(address,uint256)   a9059cbb
    balanceOf(address)          70a08231
    decimals()                  313ce567
    symbol()                    95d89b41
    Transfer(address,address,uint256) topic ddf252ad...
"""
from __future__ import annotations

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SEL_TRANSFER = "a9059cbb"
SEL_BALANCE_OF = "70a08231"
SEL_DECIMALS = "313ce567"
SEL_SYMBOL = "95d89b41"


def pad_address(address: str) -> str:
    return address.lower().removeprefix("0x").rjust(64, "0")


def topic_address(address: str) -> str:
    return "0x" + pad_address(address)


def address_from_topic(topic: str) -> str:
    return "0x" + topic[-40:]


def encode_uint(value: int) -> str:
    if value < 0 or value >= 2 ** 256:
        raise ValueError("uint256 out of range")
    return f"{value:064x}"


def transfer_data(to: str, amount: int) -> str:
    return "0x" + SEL_TRANSFER + pad_address(to) + encode_uint(amount)


def balance_of_data(owner: str) -> str:
    return "0x" + SEL_BALANCE_OF + pad_address(owner)


def decode_uint(hex_value: str | None) -> int:
    text = (hex_value or "0x0").removeprefix("0x") or "0"
    return int(text[:64] if len(text) >= 64 else text, 16)


def decode_transfer_data(data: str) -> tuple[str, int] | None:
    """(to, amount) from transfer() calldata, or None."""
    body = (data or "").removeprefix("0x")
    if not body.startswith(SEL_TRANSFER) or len(body) < 8 + 128:
        return None
    return "0x" + body[8 + 24:8 + 64], int(body[8 + 64:8 + 128], 16)


def decode_string(hex_value: str | None) -> str:
    """ABI string (or the bytes32 some old tokens return)."""
    raw = bytes.fromhex((hex_value or "0x").removeprefix("0x") or "")
    if len(raw) >= 96:
        length = int.from_bytes(raw[32:64], "big")
        return raw[64:64 + length].decode("utf-8", "replace")
    return raw.rstrip(b"\x00").decode("utf-8", "replace")
