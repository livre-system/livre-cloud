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


def test_settle_open_stop_debt_marks_rows_settled(monkeypatch):
    from decimal import Decimal
    import app.mobility.trip_stops as ts

    calls = []

    class Cur:
        def __init__(self):
            self._rows = [{"amount": Decimal("30.00")}, {"amount": Decimal("12.50")}]

        def execute(self, sql, params=None):
            calls.append((" ".join(sql.split()), params))

        def fetchall(self):
            return self._rows

        def fetchone(self):
            return {"total": Decimal("42.50")}

    class Ctx:
        def __enter__(self):
            return Cur()

        def __exit__(self, *a):
            return False

    import app.core.database as db
    monkeypatch.setattr(db, "get_cursor", lambda: Ctx())

    total = ts.settle_open_stop_debt("u1", 77)
    assert total == Decimal("42.50")
    sql, params = calls[0]
    assert "status = 'settled'" in sql and "kind = 'stop_debt'" in sql
    assert params == (77, "u1")

    assert ts.open_stop_debt("u1") == Decimal("42.50")


def test_create_stop_charge_payment_returns_mp_link(monkeypatch):
    import app.mobility.trip_stops_router as sr

    captured = {}

    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"init_point": "https://mp.test/pay/abc", "id": "pref"}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json
        return Resp()

    monkeypatch.setenv("MERCADOPAGO_ACCESS_TOKEN", "t")
    monkeypatch.setattr(sr.httpx, "post", fake_post)
    out = sr.create_stop_charge_payment(55, 75.5, "u1")
    assert out["payment_url"] == "https://mp.test/pay/abc"
    assert captured["json"]["external_reference"] == "livre_stop_charge:55"
    assert captured["json"]["items"][0]["unit_price"] == 75.5
