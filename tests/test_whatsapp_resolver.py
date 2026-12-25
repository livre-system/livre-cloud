"""Reconocimiento del pasajero por WhatsApp: no se puede volver a romper.

Caso real (2026-12-25): el pasajero responde a un mensaje que mandó Livre y ElevenLabs
informa como caller_id el ID de la empresa. Livi decía "no tenés ningún viaje activo".
"""
import inspect
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.mobility import trip_stops_router
from app.payments import router as payments
from app.voice import driver_message_tool, elevenlabs_trip as trip, passenger_name_tool, trip_check_tool
from app.voice.whatsapp_tool_vars import _ensure_conversation_id

BUSINESS = "1364913613361192"
PASSENGER = "5492915550000"
CONV = "conv_prueba"
BODY = {"whatsapp_phone": BUSINESS, "whatsapp_user": BUSINESS, "conversation_id": CONV,
        "name": "Ana", "message": "Estoy afuera", "address": "Alem 100"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID", BUSINESS)
    monkeypatch.setenv("ELEVENLABS_CANCEL_TOOL_SECRET", "s")
    monkeypatch.setattr(trip, "_get_saved_identity_db", lambda c: ("", ""))
    monkeypatch.setattr(trip, "_save_conversation_identity", lambda *a: None)
    monkeypatch.setattr(trip, "_identity_from_elevenlabs",
                        lambda c: (PASSENGER, "+" + PASSENGER) if c == CONV else ("", ""))
    app = FastAPI()
    app.include_router(trip.router)
    app.include_router(trip_stops_router.voice_router)
    return TestClient(app, headers={"x-livre-tool-secret": "s"})


class Cur:
    def __init__(self, row):
        self.row, self.calls, self.rowcount = row, [], 1

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchone(self):
        return self.row


def use_cursor(monkeypatch, module, row):
    cur = Cur(row)

    @contextmanager
    def ctx(*a, **k):
        yield cur
    monkeypatch.setattr(module, "get_cursor", ctx)
    return cur


def test_trip_check_finds_trip_when_caller_is_business(client, monkeypatch):
    cur = use_cursor(monkeypatch, trip, {"id": 702, "origen": "A", "destino": "B", "status": "in_progress"})
    r = client.post("/elevenlabs/passenger-trip-check", json=BODY).json()
    assert r["has_open_trip"] is True and r["trip_id"] == 702
    assert cur.calls[0][1][0] == PASSENGER[-10:]


def test_cancel_uses_real_passenger(client, monkeypatch):
    cur = use_cursor(monkeypatch, trip, None)
    client.post("/elevenlabs/cancel", json=BODY)
    assert cur.calls[-1][1][0] == PASSENGER[-10:]
    assert "in_progress" in cur.calls[-1][1][2]


def test_name_is_not_saved_on_business_id(client, monkeypatch):
    saved = []
    monkeypatch.setattr(trip, "_upsert_crm_passenger", lambda *a, **k: saved.append(a))
    client.post("/elevenlabs/passenger-name", json=BODY)
    assert saved == [("Ana", PASSENGER, PASSENGER)]
    client.post("/elevenlabs/passenger-name", json={**BODY, "conversation_id": ""})
    assert len(saved) == 1


def test_add_stop_uses_real_passenger(client, monkeypatch):
    cur = use_cursor(monkeypatch, trip_stops_router, None)
    client.post("/elevenlabs/passenger-add-stop", json=BODY)
    assert cur.calls[0][1] == (PASSENGER[-10:],)


def test_payment_link_uses_real_passenger(client, monkeypatch):
    seen = []
    monkeypatch.setattr(payments, "_require_bot_auth", lambda r: None)
    monkeypatch.setattr(payments, "create_mercadopago_link",
                        lambda p, r: seen.append(p) or {"payment_url": "https://mp"})
    client.app.include_router(payments.whatsapp_router)
    path = next(r.path for r in payments.whatsapp_router.routes if r.path.endswith("/payment-link"))
    assert client.post(path, json={**BODY, "quote_id": "q", "service_type_id": "2"}).status_code == 200
    assert seen[0]["whatsapp_user"] == PASSENGER and seen[0]["conversation_id"] == CONV


def test_unknown_passenger_is_never_guessed(client):
    assert trip.resolve_passenger({"whatsapp_phone": BUSINESS}) == ("", "", "")


def test_initiation_uses_other_end_when_caller_is_business(client, monkeypatch):
    monkeypatch.setattr(trip, "_saved_passenger_name", lambda *a: "")
    monkeypatch.setattr(trip, "_get_open_trip_for_passenger", lambda *a: None)
    r = client.post("/elevenlabs/initiation", json={
        "caller_id": BUSINESS, "called_number": PASSENGER, "conversation_id": CONV}).json()
    assert r["dynamic_variables"]["livre_whatsapp_phone"] == "+" + PASSENGER


@pytest.mark.parametrize("endpoint", [
    trip.elevenlabs_quote, trip.elevenlabs_trip, trip.elevenlabs_trip_status, trip.elevenlabs_cancel,
    trip.elevenlabs_passenger_trip_check, trip.elevenlabs_passenger_name, trip.elevenlabs_passenger_message,
    trip_stops_router.elevenlabs_passenger_add_stop,
])
def test_every_tool_uses_the_single_resolver(endpoint):
    src = inspect.getsource(endpoint)
    assert "resolve_passenger(body, request.headers)" in src
    assert "_whatsapp_user(body" not in src and "_whatsapp_phone(body" not in src


@pytest.mark.parametrize("payload", [
    trip_check_tool._check_payload("https://x", "s"), passenger_name_tool._payload("https://x", "s"),
    driver_message_tool._tool_payload("https://x", "s"),
])
def test_tools_send_conversation_id(payload):
    cfg = payload["tool_config"]
    assert _ensure_conversation_id(cfg) == 0
    del cfg["api_schema"]["request_body_schema"]["properties"]["conversation_id"]
    assert _ensure_conversation_id(cfg) == 1
