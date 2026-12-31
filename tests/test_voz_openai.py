"""Voz de Livi con OpenAI: qué se le manda, y que apagada o con error la app siga con la voz anterior."""
import json

import httpx
import pytest
from fastapi import HTTPException

from app.voice import openai_live as live

SDP = "v=0\r\n" + "x" * 40


def test_apagada_por_defecto(monkeypatch):
    monkeypatch.delenv("LIVI_VOICE_PROVIDER", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    assert not live.enabled()
    with pytest.raises(HTTPException) as error:
        live.ensure_enabled()
    assert error.value.status_code == 503


def test_sin_clave_no_se_prende(monkeypatch):
    monkeypatch.setenv("LIVI_VOICE_PROVIDER", "openai")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert not live.enabled()


@pytest.mark.parametrize("session,tools", [
    (live.driver_session("Lucas", "u1")[0], {"get_current_trip", "send_passenger_message", "reassign_trip", "handle_in_progress_incident",
                                                "trip_step", "notify_central", "get_central_messages", "set_availability", "get_earnings"}),
    (live.dashboard_session("u1")[0], {"ask_livi"}),
])
def test_cada_app_tiene_sus_herramientas(session, tools):
    assert {t["name"] for t in session["delegation"]["responses"]["tools"]} == tools
    assert session["audio"]["output"]["voice"] == "calandria"
    assert session["store"] is False


def test_pasajeros_usa_las_mismas_herramientas_de_la_app():
    from app.voice.passenger_voice import TOOLS
    session, greeting = live.passenger_session("Ana", "u1")
    tools = {t["name"]: t for t in session["delegation"]["responses"]["tools"]}
    assert set(tools) == {t["name"] for t in TOOLS}
    assert set(tools["get_quote"]["parameters"]["properties"]) == {"origin", "destination"}
    assert greeting.startswith("Hola, soy Livi")


def test_pasajero_con_viaje_abierto_arranca_por_ese_viaje():
    session, greeting = live.passenger_session("Ana", "u1", "VIAJE ABIERTO. Va Paula", "Hola, soy Livi. Va Paula.")
    assert "Va Paula" in session["instructions"] and "Va Paula" in session["delegation"]["responses"]["instructions"]
    assert greeting == "Hola, soy Livi. Va Paula."


def test_no_se_usa_la_pausa_paga_de_openai():
    assert not {"wake_policy", "idle_timeout_s"} & set(live.driver_session("Lucas", "u1")[0])


def test_saludo_del_chofer():
    assert live.driver_session("Lucas", "u1")[1] == "Hola Lucas, ¿qué problema estás teniendo?"


def test_no_se_manda_el_usuario_en_claro():
    assert "usuario-123" not in json.dumps(live.dashboard_session("usuario-123")[0])


def _answer(monkeypatch, status, body):
    sent = {}

    def post(url, **kwargs):
        sent.update(url=url, **kwargs)
        return httpx.Response(status, json=body)
    monkeypatch.setattr(live.httpx, "post", post)
    return sent


def test_devuelve_la_respuesta_y_nunca_la_clave(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "clave-secreta")
    sent = _answer(monkeypatch, 201, {"session": {"id": "s1"}, "transport": {"type": "webrtc", "sdp": "respuesta"}})
    session, greeting = live.dashboard_session("u1")
    result = live.open_session("panel", session, greeting, SDP)
    assert result == {"sdp": "respuesta", "greeting": greeting}
    assert sent["json"]["transport"] == {"type": "webrtc", "sdp": SDP}


def test_si_openai_rechaza_la_app_recibe_error_y_usa_la_otra_voz(monkeypatch):
    _answer(monkeypatch, 429, {"error": {"message": "sin saldo"}})
    with pytest.raises(HTTPException) as error:
        live.open_session("panel", *live.dashboard_session("u1"), SDP)
    assert error.value.status_code == 502
