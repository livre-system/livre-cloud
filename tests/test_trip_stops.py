from decimal import Decimal

from app.mobility import trip_stops as ts


def test_premium_fare_is_km_times_price_plus_fixed():
    assert ts.fare_for_km(10, "300", "500") == Decimal("3500.00")


def test_ahorro_applies_discount():
    assert ts.fare_for_km(10, "300", "500", ahorro=True, ahorro_discount_pct=10) == Decimal("3150.00")


def test_extra_stop_is_positive_difference():
    diff = ts.stop_difference(10, 12, "300", "500")
    assert diff == Decimal("600.00")
    assert ts.settlement_for(diff) == "charge_now"


def test_shorter_route_is_credit_even_for_cents():
    diff = ts.stop_difference(10, 9.99, "300", "500")
    assert diff < 0
    assert ts.settlement_for(diff) == "credit_wallet"
    assert ts.settlement_for(Decimal("-0.01")) == "credit_wallet"


def test_small_difference_is_carried_not_charged():
    assert ts.settlement_for(Decimal("20.00")) == "carry_owed"
    assert ts.settlement_for(Decimal("49.99")) == "carry_owed"
    assert ts.settlement_for(Decimal("50.00")) == "charge_now"


def test_no_change_is_none():
    assert ts.settlement_for(Decimal("0")) == "none"
