"""Deal statuses and the only transitions the server will make between them.

The fine-grained statuses drive the deal room's buttons; `phase()` maps them
onto the eight stages a person sees:

    Created -> Awaiting payment -> Payment detected -> Funded
            -> Released | Refunded | Disputed | Cancelled | Expired
"""
from __future__ import annotations

SETUP = ("awaiting_partner", "roles", "role_confirm", "tos", "amount")
WATCHED = ("awaiting_payment", "confirming")
HOLDING = ("funded", "release_confirm", "payout_address", "paying", "cancel_requested")
CLOSED = ("completed", "refunded", "cancelled", "expired")
ALL = SETUP + WATCHED + HOLDING + ("disputed",) + CLOSED

OPEN = SETUP + WATCHED + HOLDING + ("disputed",)
# May hold coins that are not ours to lose: never delete, never ban a party.
FUNDED = HOLDING + ("disputed",)
# A dispute makes sense where coins are (or may be) at the address and
# nothing is already moving them. `confirming` covers an underpaid deal.
DISPUTABLE = ("confirming", "funded", "release_confirm", "payout_address",
              "cancel_requested")
# Closed deals whose address is still watched for a while, so a payment that
# arrives late is noticed instead of sitting there unseen.
LATE_WATCH = ("cancelled", "expired")

TRANSITIONS: dict[str, frozenset[str]] = {
    "awaiting_partner": frozenset({"roles", "cancelled", "expired"}),
    "roles": frozenset({"role_confirm", "cancelled", "expired"}),
    "role_confirm": frozenset({"roles", "tos", "cancelled", "expired"}),
    "tos": frozenset({"amount", "cancelled", "expired"}),
    "amount": frozenset({"awaiting_payment", "cancelled", "expired"}),
    "awaiting_payment": frozenset({"confirming", "funded", "cancelled", "expired"}),
    # back to awaiting_payment when a seen payment vanishes (reorg, double
    # spend); to payout_address only through a moderator
    "confirming": frozenset({"awaiting_payment", "funded", "cancel_requested",
                             "disputed", "payout_address"}),
    "funded": frozenset({"release_confirm", "cancel_requested", "disputed",
                         "payout_address"}),
    "release_confirm": frozenset({"funded", "payout_address", "disputed"}),
    "cancel_requested": frozenset({"funded", "confirming", "payout_address",
                                   "disputed"}),
    "payout_address": frozenset({"paying", "disputed"}),
    # back to payout_address when a payout fails before any coins moved
    "paying": frozenset({"completed", "refunded", "payout_address"}),
    "disputed": frozenset({"payout_address", "funded", "confirming"}),
    # a payment that arrives after the deal closed freezes it for a moderator
    "cancelled": frozenset({"disputed"}),
    "expired": frozenset({"disputed"}),
    "completed": frozenset(),
    "refunded": frozenset(),
}


class TransitionError(Exception):
    """A code path tried a move the state machine does not allow. This is a
    bug or a race, never user error, so it is reported as a conflict."""

    def __init__(self, current: str, target: str):
        super().__init__(f"illegal deal transition {current} -> {target}")
        self.current = current
        self.target = target


def can(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, ())


def check(current: str, target: str) -> None:
    if current != target and not can(current, target):
        raise TransitionError(current, target)


PHASES = ("created", "awaiting_payment", "confirming", "funded", "released")


def phase(status: str) -> str:
    """The stage shown in the progress bar."""
    if status in SETUP:
        return "created"
    if status in ("awaiting_payment", "confirming"):
        return status
    if status in HOLDING:
        return "funded"
    return {"completed": "released"}.get(status, status)
