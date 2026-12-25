"""El chofer (tarjeta y Livi) ve el nombre de quien espera el auto, no el del dueño del teléfono."""
import inspect

import pytest

from app.mobility import router
from app.voice import elevenlabs_trip as trip
from app.voice.agent_rules_patch import NEW_QUESTION, WHATSAPP_RULES, _fix_who_rules, _replace_in
from app.voice.whatsapp_tool_vars import _ensure_who


@pytest.mark.parametrize("body, quoted, expected", [
    ({"passenger_name": "Roberto"}, "Sergio", "Roberto"),
    ({"passenger_name": "Sergio", "nombre_pasajero": "Maria", "viaja_otra_persona": True}, "Sergio", "Maria"),
    ({"passenger_name": "Sergio", "nombre_pasajero": "Maria", "viaja_otra_persona": False}, "", "Sergio"),
    ({}, "Roberto", "Roberto"),
    ({"passenger_name": "yo"}, "", ""),
])
def test_waiting_name(body, quoted, expected):
    assert trip._waiting_name(body, quoted) == expected


@pytest.mark.parametrize("fn", [router._driver_trip_or_404, router.driver_trips])
def test_driver_queries_prefer_trip_name_over_phone_contact(fn):
    sql = inspect.getsource(fn)
    block = sql[:sql.index("AS passenger_name")]
    assert block.rindex("TRIM(t.passenger_name)") < block.rindex("passenger.first_name")


def test_requested_by_only_when_it_is_another_person():
    assert router._requested_by({"contact_name": "Sergio", "passenger_name": "Roberto Gómez"}) == "Sergio"
    assert router._requested_by({"contact_name": "Sergio", "passenger_name": "sergio"}) is None
    assert router._requested_by({"contact_name": None, "passenger_name": "Ana"}) is None


def test_contact_is_only_renamed_when_trip_is_for_who_writes():
    for fn in (trip.elevenlabs_quote, trip.elevenlabs_trip):
        src = inspect.getsource(fn)
        before = src[:src.index("_upsert_crm_passenger(passenger_name")]
        assert before.rstrip().endswith("if _for_other_person(body) is False:")


def test_whatsapp_question_and_variables():
    assert NEW_QUESTION == "¿El viaje es para vos o para otra persona?"
    assert NEW_QUESTION in WHATSAPP_RULES
    assert "{{livre_passenger_name}}" in WHATSAPP_RULES
    assert _replace_in("Preguntá ¿Quién espera el auto?", []) == f"Preguntá {NEW_QUESTION}"


def test_tools_always_say_who_travels():
    cfg = {"name": "registrar_viaje", "api_schema": {"request_body_schema": {"properties": {}, "required": ["origen"]}}}
    assert _ensure_who(cfg) == 3
    assert "viaja_otra_persona" in cfg["api_schema"]["request_body_schema"]["required"]
    assert _ensure_who(cfg) == 0


def test_name_already_given_is_not_asked_again():
    old = (
        "PREGUNTA SOBRE QUIÉN VIAJA:\nx\n  1. Pedí SOLO el nombre de esa persona: \"¿Cómo se llama la persona que viaja?\"\n"
        "DIRECCIONES\nEl usuario debe escribir\n"
        "IDENTIFICACIÓN DEL PASAJERO\nEsperá la respuesta del pasajero.\nREGLA OBLIGATORIA PARA EL NOMBRE DEL PASAJERO\n"
        "- Pedí únicamente el NOMBRE del pasajero (por ejemplo)\n"
        "- Si livre_passenger_name contiene un nombre, usalo como passenger_name y no vuelvas a pedir nombre ni apellido.\n"
    )
    new = _fix_who_rules(old)
    assert "¿Cómo se llama la persona que viaja?" not in new
    assert "ya tenés el nombre de quien viaja" in new
    assert "Cómo se llama" not in new
    assert "DIRECCIONES\nEl usuario debe escribir" in new
    assert "Si es para otra persona, passenger_name es el nombre de esa persona" in new
    assert "llamás a cotizar_viaje en ese mismo turno" in new
    assert "Esperá la respuesta del pasajero." not in new
    assert "REGLA OBLIGATORIA PARA EL NOMBRE DEL PASAJERO" in new
    assert _fix_who_rules(new) == new
