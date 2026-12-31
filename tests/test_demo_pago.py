"""En la demo el viaje Ahorro espera el «Ya pagué»."""
from contextlib import contextmanager

import pytest
from fastapi import HTTPException

from app.demo import payments


class Cursor:
    def __init__(self, trip):
        self.trip, self.sql = trip, []

    def execute(self, sql, params=()):
        self.sql.append(" ".join(sql.split()))

    def fetchone(self):
        return self.trip


def use(monkeypatch, trip):
    cur = Cursor(trip)

    @contextmanager
    def cursor():
        yield cur
    monkeypatch.setattr(payments, "get_cursor", cursor)
    monkeypatch.setenv("PASSENGER_APP_URL", "https://demo.test/")
    return cur


TRIP = {"id": 5, "status": "pending", "tracking_token": "tok", "origen": "A", "destino": "B", "amount": 100}


def test_pedir_el_link_no_aprueba_el_viaje(monkeypatch):
    cur = use(monkeypatch, TRIP)
    assert payments.demo_trip_payment("tok")["payment_url"] == "https://demo.test/pago-demo.html?p=tok"
    assert not any(sql.startswith("UPDATE") for sql in cur.sql)


def test_ya_pague_libera_el_viaje(monkeypatch):
    cur = use(monkeypatch, TRIP)
    assert payments.paid("tok") == {"url": "/?token=tok"}
    assert any("SET status = 'searching'" in sql for sql in cur.sql)


def test_un_viaje_que_ya_no_espera_pago(monkeypatch):
    use(monkeypatch, {**TRIP, "status": "cancelled"})
    with pytest.raises(HTTPException):
        payments.demo_trip_payment("tok")
