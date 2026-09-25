"""Amounts, fees, payout planning and the state machine - pure functions."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.domain import amounts, fees, states
from app.domain.fees import PayoutSpec


# ---------------------------------------------------------------- amounts --
@pytest.mark.parametrize("value,decimals,units", [
    ("1.5", 8, 150_000_000), ("0.00000001", 8, 1), ("100", 18, 100 * 10 ** 18),
    ("123456.789012", 6, 123_456_789_012), (Decimal("0.1"), 18, 10 ** 17), (7, 9, 7 * 10 ** 9),
])
def test_to_units_exact(value, decimals, units):
    assert amounts.to_units(value, decimals) == units


def test_to_units_refuses_extra_precision():
    with pytest.raises(amounts.AmountError):
        amounts.to_units("0.000000001", 8)


@pytest.mark.parametrize("units,decimals,text", [
    (150_000_000, 8, "1.5"), (1, 8, "0.00000001"), (100 * 10 ** 18, 18, "100"),
    (0, 6, "0"), (10 ** 30, 18, "1000000000000"), (-5, 2, "-0.05"),
])
def test_format_units(units, decimals, text):
    assert amounts.format_units(units, decimals) == text


def test_format_units_min_dp():
    assert amounts.format_units(100_000_000, 6, min_dp=2) == "100.00"


@pytest.mark.parametrize("value,cents", [("100.59", 10059), (100.59, 10059), ("1,000", 100000),
                                         ("$5", 500), (0.1, 10), ("0.30", 30)])
def test_parse_usd(value, cents):
    assert amounts.parse_usd(value) == cents


@pytest.mark.parametrize("bad", ["nan", float("nan"), "inf", float("inf"), "-1", "1.001", "abc",
                                 None, True, "1e400"])
def test_parse_usd_rejects(bad):
    """Audit B1: NaN used to be stored as a deal amount."""
    with pytest.raises(amounts.AmountError):
        amounts.parse_usd(bad)


def test_usd_to_units_rounds_up_to_invoice_precision():
    # $100 of ETH at $3000 = 0.0333... ETH, invoiced at 6 dp -> rounded UP
    assert amounts.usd_to_units(10000, Decimal("3000"), 18, 6) == 33_334 * 10 ** 12
    # stablecoin at the peg: exact
    assert amounts.usd_to_units(10059, Decimal("1"), 6, 2) == 100_590_000
    assert amounts.usd_to_units(10059, Decimal("1"), 18, 2) == 10059 * 10 ** 16
    # 18-decimal amounts far beyond 64-bit integers stay exact
    assert amounts.usd_to_units(1_000_000_000, Decimal("1"), 18, 2) == 10 ** 25


def test_units_to_cents_and_percent():
    assert amounts.units_to_cents(150_000_000, 8, Decimal("50")) == 7500
    assert amounts.percent_of(1000, Decimal("1.5")) == 15
    assert amounts.percent_of(999, Decimal("1.5")) == 14            # rounds down


# ------------------------------------------------------------------- fees --
def spec(**kw):
    base = dict(kind="release", recipient="R", invoice_units=1_000_000, fee_percent=Decimal("1"),
                fee_address="F", network_fee_units=100_000, is_token=True,
                overpay_tolerance=Decimal("0.5"), dust_units=0)
    base.update(kw)
    return PayoutSpec(**base)


def lines(plan):
    return {line.label: (line.address, line.amount) for line in plan}


def test_token_release_charges_escrow_and_network_fee():
    plan = lines(fees.plan_payout(spec(), 1_000_000))
    assert plan["fee"] == ("F", 10_000 + 100_000)
    assert plan["recipient"] == ("R", 1_000_000 - 110_000)


def test_token_refund_charges_only_network_fee():
    plan = lines(fees.plan_payout(spec(kind="refund"), 1_000_000))
    assert plan["fee"] == ("F", 100_000)
    assert plan["recipient"] == ("R", 900_000)


def test_no_fee_address_means_no_fee():
    plan = lines(fees.plan_payout(spec(fee_address=""), 1_000_000))
    assert "fee" not in plan and plan["recipient"] == ("R", 1_000_000)


def test_native_release_leaves_remainder_to_adapter():
    plan = lines(fees.plan_payout(spec(is_token=False, network_fee_units=0), 1_000_000))
    assert plan["fee"] == ("F", 10_000) and plan["recipient"] == ("R", None)


def test_overpayment_goes_to_receiver_unless_returned():
    plan = lines(fees.plan_payout(spec(fee_address=""), 1_500_000))
    assert plan["recipient"][1] == 1_500_000 and "excess" not in plan
    plan = lines(fees.plan_payout(spec(fee_address="", excess_choice="return",
                                       excess_address="S"), 1_500_000))
    assert plan["excess"] == ("S", 500_000) and plan["recipient"][1] == 1_000_000


def test_overpayment_within_tolerance_is_not_returned():
    plan = lines(fees.plan_payout(spec(fee_address="", excess_choice="return",
                                       excess_address="S"), 1_004_000))
    assert "excess" not in plan


def test_fee_is_on_invoice_not_overpayment():
    """Audit B12."""
    plan = lines(fees.plan_payout(spec(network_fee_units=0), 2_000_000))
    assert plan["fee"][1] == 10_000


def test_balance_too_small():
    with pytest.raises(fees.PayoutPlanError):
        fees.plan_payout(spec(), 0)


def test_shortfall_and_excess_helpers():
    assert fees.shortfall_units(900, 1000, Decimal("0")) == 100
    assert fees.shortfall_units(990, 1000, Decimal("1")) == 0
    assert fees.excess_units(1004, 1000, Decimal("0.5")) == 0
    assert fees.excess_units(1100, 1000, Decimal("0.5")) == 100


def test_payout_spec_round_trip():
    original = spec(excess_choice="return", excess_address="S")
    assert PayoutSpec.from_json(original.to_json()) == original


# ----------------------------------------------------------------- states --
def test_every_status_has_a_transition_entry():
    assert set(states.TRANSITIONS) == set(states.ALL)


def test_legal_and_illegal_transitions():
    assert states.can("awaiting_payment", "confirming")
    assert states.can("confirming", "awaiting_payment")          # dropped payment
    assert states.can("expired", "disputed")                       # late payment
    assert not states.can("awaiting_partner", "funded")
    assert not states.can("completed", "refunded")
    assert not states.can("paying", "disputed")
    with pytest.raises(states.TransitionError):
        states.check("funded", "completed")


def test_terminal_states():
    assert not states.TRANSITIONS["completed"] and not states.TRANSITIONS["refunded"]


@pytest.mark.parametrize("status,phase", [
    ("roles", "created"), ("awaiting_payment", "awaiting_payment"), ("confirming", "confirming"),
    ("release_confirm", "funded"), ("paying", "funded"), ("completed", "released"),
    ("refunded", "refunded"), ("disputed", "disputed"), ("expired", "expired")])
def test_phase(status, phase):
    assert states.phase(status) == phase
