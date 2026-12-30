"""El puente con la demo sólo atiende a los teléfonos de prueba; para el resto no hace nada."""
import asyncio

from starlette.requests import Request

from app.demo import bridge


def _request(path, body=b"{}", headers=()):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    return Request({"type": "http", "method": "POST", "path": path, "query_string": b"", "headers": list(headers), "scheme": "http",
                    "server": ("x", 80), "client": ("x", 1)}, receive)


def _configure(monkeypatch, numbers="+54 9 291 555-0001"):
    monkeypatch.delenv("LIVRE_DEMO", raising=False)
    monkeypatch.setenv("LIVRE_DEMO_TESTERS", numbers)
    monkeypatch.setenv("LIVRE_DEMO_URL", "http://demo.invalid")
    monkeypatch.setenv("LIVRE_DEMO_RELAY_SECRET", "s")
    monkeypatch.setattr(bridge, "_registered_testers", lambda: frozenset())
    bridge._verdicts.clear()


def test_sin_configurar_no_hace_nada(monkeypatch):
    for name in ("LIVRE_DEMO_TESTERS", "LIVRE_DEMO_URL", "LIVRE_DEMO_RELAY_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert asyncio.run(bridge.divert(_request("/elevenlabs/trip"))) is None


def test_cliente_comun_sigue_en_la_suite_real(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr("app.voice.elevenlabs_trip.resolve_passenger", lambda body, headers=None: ("5492915559999", "+5492915559999", "c1"))
    assert asyncio.run(bridge.divert(_request("/elevenlabs/trip", b'{"conversation_id":"c1"}'))) is None


def test_telefono_de_prueba_nunca_cae_en_la_real(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr("app.voice.elevenlabs_trip.resolve_passenger", lambda body, headers=None: ("5492915550001", "+5492915550001", "c2"))
    response = asyncio.run(bridge.divert(_request("/elevenlabs/trip", b'{"conversation_id":"c2"}')))
    assert response is not None and "no est" in response.body.decode()


def test_si_falla_la_revision_atiende_la_real(monkeypatch):
    _configure(monkeypatch)
    assert asyncio.run(bridge.divert(_request("/elevenlabs/trip", b"no es json"))) is None


def test_numeros_se_comparan_por_los_ultimos_diez_digitos(monkeypatch):
    _configure(monkeypatch, "2915550001, , 123")
    assert bridge.testers() == frozenset({"2915550001"})
    assert bridge.is_tester("+5492915550001") and not bridge.is_tester("", None, "5492915550002")


def test_anotar_telefonos_exige_la_clave_del_puente(monkeypatch):
    import pytest
    from fastapi import HTTPException
    _configure(monkeypatch)
    for secret in ("", "otra", "ñ"):
        with pytest.raises(HTTPException) as error:
            bridge.add_tester({"phone": "2915550003"}, x_livre_demo_relay=secret)
        assert error.value.status_code == 404


def test_la_pagina_probar_no_existe_en_la_suite_real(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from app.demo import try_page
    monkeypatch.delenv("LIVRE_DEMO", raising=False)
    with pytest.raises(HTTPException) as error:
        try_page.try_page()
    assert error.value.status_code == 404
