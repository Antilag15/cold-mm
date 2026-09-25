"""Escrow fees and payout planning.

Who pays what
-------------
* Release: the escrow fee (a percentage of the *invoiced* amount, never of an
  overpayment) is deducted from what the receiver gets and paid to the
  platform's fee address.
* Refund: no escrow fee.
* Network costs: for native coins (LTC, ETH, SOL) the chain fee is paid from
  the deposit itself, so it comes out of the recipient's line. For tokens the
  gas is paid by the operator's gas wallet; a flat `network_fee` in the token
  is deducted instead and sent to the fee address, so the gas wallet is paid
  back on average. It is charged once per payout, release or refund.
* Overpayment: an excess within OVERPAY_TOLERANCE_PERCENT of the invoice just
  goes to the receiver. Above it the sender decides at release time: give it
  to the receiver, or have it returned to an address they supply. A refund
  always returns everything.

Every function here is pure; adapters call `plan_payout` with the balance they
actually see on chain at signing time.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .amounts import percent_of


class PayoutPlanError(Exception):
    """The funds cannot be paid out as asked (balance too small, etc.)."""


@dataclass(frozen=True)
class PayoutLine:
    label: str                 # recipient | fee | excess
    address: str
    amount: int | None         # None: "whatever is left" (native coins only)


@dataclass(frozen=True)
class PayoutSpec:
    """Everything decided when the payout was requested. Stored with the job
    so an admin changing fees later does not touch a payout in flight."""
    kind: str                  # release | refund | recovery
    recipient: str
    invoice_units: int
    fee_percent: Decimal
    fee_address: str
    network_fee_units: int     # tokens only
    is_token: bool
    excess_choice: str = ""    # "" | receiver | return
    excess_address: str = ""
    overpay_tolerance: Decimal = Decimal("0.5")
    dust_units: int = 0
    token_contract: str = ""   # recovery of a wrong token: move this contract instead

    def to_json(self) -> dict:
        return {"kind": self.kind, "recipient": self.recipient,
                "invoice_units": str(self.invoice_units),
                "fee_percent": str(self.fee_percent), "fee_address": self.fee_address,
                "network_fee_units": str(self.network_fee_units),
                "is_token": self.is_token, "excess_choice": self.excess_choice,
                "excess_address": self.excess_address,
                "overpay_tolerance": str(self.overpay_tolerance),
                "dust_units": str(self.dust_units), "token_contract": self.token_contract}

    @classmethod
    def from_json(cls, data: dict) -> "PayoutSpec":
        return cls(kind=data["kind"], recipient=data["recipient"],
                   invoice_units=int(data.get("invoice_units") or 0),
                   fee_percent=Decimal(str(data.get("fee_percent") or "0")),
                   fee_address=data.get("fee_address") or "",
                   network_fee_units=int(data.get("network_fee_units") or 0),
                   is_token=bool(data.get("is_token")),
                   excess_choice=data.get("excess_choice") or "",
                   excess_address=data.get("excess_address") or "",
                   overpay_tolerance=Decimal(str(data.get("overpay_tolerance") or "0")),
                   dust_units=int(data.get("dust_units") or 0),
                   token_contract=data.get("token_contract") or "")


def escrow_fee(invoice_units: int, percent: Decimal) -> int:
    return percent_of(invoice_units, percent) if percent > 0 else 0


def excess_units(balance: int, invoice_units: int, tolerance_percent: Decimal) -> int:
    """How much of `balance` counts as an overpayment worth asking about.
    Zero when it is within the tolerance (it simply goes to the receiver)."""
    excess = balance - invoice_units
    if excess <= 0 or invoice_units <= 0:
        return 0
    if excess <= percent_of(invoice_units, tolerance_percent):
        return 0
    return excess


def shortfall_units(received: int, invoice_units: int, tolerance_percent: Decimal) -> int:
    """How much is still missing, after the underpayment tolerance."""
    allowed = percent_of(invoice_units, tolerance_percent)
    return max(invoice_units - allowed - received, 0)


def preview(invoice_units: int, percent: Decimal, network_fee_units: int,
            is_token: bool, has_fee_address: bool) -> dict:
    """Shown before a deal starts: what the receiver will get on release
    (before the chain fee, for native coins)."""
    fee = escrow_fee(invoice_units, percent) if has_fee_address else 0
    network = network_fee_units if (is_token and has_fee_address) else 0
    return {"escrow_fee_units": fee, "network_fee_units": network,
            "receiver_units": max(invoice_units - fee - network, 0)}


def plan_payout(spec: PayoutSpec, balance: int) -> list[PayoutLine]:
    """The outputs to pay from a deposit address holding `balance`.

    Tokens get exact amounts on every line. Native coins leave the recipient
    line as None so the adapter can take the chain fee out of it once it knows
    the transaction's size."""
    if balance <= 0:
        raise PayoutPlanError("There are no funds at the escrow address.")
    dust = spec.dust_units
    lines: list[PayoutLine] = []
    fixed = 0

    fee = 0
    if spec.fee_address:
        if spec.kind == "release":
            fee += escrow_fee(spec.invoice_units, spec.fee_percent)
        if spec.is_token and spec.kind in ("release", "refund"):
            fee += spec.network_fee_units
    if fee > dust and fee < balance:
        lines.append(PayoutLine("fee", spec.fee_address, fee))
        fixed += fee

    if spec.kind == "release" and spec.excess_choice == "return" and spec.excess_address:
        excess = excess_units(balance, spec.invoice_units, spec.overpay_tolerance)
        if excess > dust and fixed + excess < balance:
            lines.append(PayoutLine("excess", spec.excess_address, excess))
            fixed += excess

    if spec.is_token:
        rest = balance - fixed
        if rest <= dust:
            raise PayoutPlanError("The balance is too small to cover the fees.")
        lines.append(PayoutLine("recipient", spec.recipient, rest))
    else:
        if balance - fixed <= dust:
            raise PayoutPlanError("The balance is too small to cover the fees.")
        lines.append(PayoutLine("recipient", spec.recipient, None))
    return lines


def without_fee(lines: list[PayoutLine]) -> list[PayoutLine]:
    """The fallback when a small native payout cannot also afford the fee
    output: drop it rather than fail (the old LTC behaviour)."""
    return [line for line in lines if line.label != "fee"]
