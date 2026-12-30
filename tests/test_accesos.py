import os
import time
from types import SimpleNamespace

os.environ.setdefault("JWT_SECRET", "testsecret-testsecret-testsecret-12")

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.core.staff as staff
from app.core.jwt import create_token
from app.main import app
from app.voice import telnyx


class Cursor:
    def __init__(self, roles, username):
        self.row = {"username": username, "roles": roles}

    def execute(self, *_):
        pass

    def fetchone(self):
        return self.row


def _as(monkeypatch, roles, username="x@y.com"):
    class Ctx:
        def __enter__(self):
            return Cursor(roles, username)

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(staff, "get_cursor", lambda: Ctx())
    return {"Authorization": "Bearer " + create_token(id="u1", name="Ana", email="x@y.com", roles=roles)}


@pytest.mark.parametrize("method,path", [
    ("post", "/chat"), ("post", "/chat/stream"), ("get", "/chat/verified?query=hola"), ("post", "/chat/voice-query"),
    ("post", "/chat/actions/confirm"), ("get", "/chat/voice-token"), ("get", "/memory"), ("get", "/compiler/livre"),
    ("get", "/mobility/trips/1"), ("post", "/voice-telnyx/call"),
])
@pytest.mark.parametrize("roles", [["passenger"], ["driver"]])
def test_pasajero_y_chofer_no_entran_a_lo_del_panel(monkeypatch, method, path, roles):
    headers = _as(monkeypatch, roles)
    app.dependency_overrides[__import__("app.core.database", fromlist=["x"]).get_cursor_dep] = lambda: None
    try:
        kwargs = {"json": {}} if method == "post" else {}
        response = getattr(TestClient(app), method)(path, headers=headers, **kwargs)
        anon = getattr(TestClient(app), method)(path, **kwargs)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 403
    assert anon.status_code == 401


def test_el_operador_sigue_entrando(monkeypatch):
    headers = _as(monkeypatch, ["admin"])
    with staff.get_cursor() as cur:
        assert cur
    assert staff.require_staff(user={"id": "u1", "roles": ["admin"]})["id"] == "u1"
    assert headers


def test_no_hay_alta_abierta_ni_llamadas_sin_clave():
    client = TestClient(app)
    body = {"username": "LivreUser", "password": "123456", "name": "X"}
    assert client.post("/auth/register", json=body).status_code == 410
    for path in ("/voice/call", "/voice-eleven/call", "/voice-gemini/call"):
        assert client.post(path, json={"to": "+1"}).status_code == 404
    assert client.post("/webhooks/elevenlabs/custom-channel/message", json={"text": "a", "whatsapp_user": "1"}).status_code == 403
    assert client.post("/elevenlabs/memory", json={"message": "a"}).status_code == 401


def test_pase_del_audio_de_telnyx(monkeypatch):
    good = telnyx._stream_pass()
    assert telnyx._valid_stream_pass(good)
    assert not telnyx._valid_stream_pass("") and not telnyx._valid_stream_pass(good[:-1] + "x")
    now = time.time()
    monkeypatch.setattr(telnyx, "time", SimpleNamespace(time=lambda: now + 400))
    assert not telnyx._valid_stream_pass(good)
