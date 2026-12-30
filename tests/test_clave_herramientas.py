import pytest
from fastapi.testclient import TestClient

from app.main import _AGENT_TOOL_PATHS, app
from app.voice.whatsapp_tool_vars import _ensure_key


@pytest.mark.parametrize("path", sorted(_AGENT_TOOL_PATHS))
def test_sin_clave_no_entra_y_con_clave_llega_a_la_herramienta(monkeypatch, path):
    monkeypatch.setenv("LIVRE_TOOL_AUTH", "1")
    monkeypatch.setenv("ELEVENLABS_CANCEL_TOOL_SECRET", "clave-de-prueba")
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post(path, json={}).status_code == 401
    assert client.post(path, json={}, headers={"x-livre-tool-secret": "otra"}).status_code == 401
    # JSON inválido: responde la herramienta, no el control de clave.
    assert client.post(path, content=b"{", headers={"x-livre-tool-secret": "clave-de-prueba"}).status_code in (400, 422)


def test_apagado_no_corta_nada(monkeypatch):
    monkeypatch.delenv("LIVRE_TOOL_AUTH", raising=False)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post("/elevenlabs/quote", json={"origen": ""}).status_code == 200


def test_repone_la_clave_sin_pisar_otras(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_CANCEL_TOOL_SECRET", "k")
    cfg = {"type": "webhook", "api_schema": {"url": "https://x/elevenlabs/quote", "request_headers": {"a": "b"}}}
    assert _ensure_key(cfg) == 1 and cfg["api_schema"]["request_headers"] == {"a": "b", "x-livre-tool-secret": "k"}
    assert _ensure_key(cfg) == 0
