"""Chat chofer ↔ central: qué se guarda, quién entra y qué prepara Livi."""
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.chat import livi_drivers
from app.chat.livi_admin_actions import PROPOSALS
from app.mobility import central_chat as chat


class Cursor:
    def __init__(self, *answers):
        self.answers, self.sql = list(answers), []

    def execute(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.answers.pop(0) if self.answers else None

    def fetchall(self):
        return self.answers.pop(0) if self.answers else []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_mensaje_vacio_no_pasa():
    with pytest.raises(ValidationError):
        chat.CentralMessage(body="   ")


def test_reintento_devuelve_el_mismo_mensaje():
    cur = Cursor(None, {"id": 7, "body": "hola"})
    row = chat.add_message(cur, "u1", "driver", "u1", chat.CentralMessage(body="hola", client_message_id="abcdefgh"))
    assert row["id"] == 7


def test_la_central_no_marca_urgente():
    cur = Cursor({"id": 1})
    chat.add_message(cur, "u1", "central", "op", chat.CentralMessage(body="hola", urgent=True))
    assert cur.sql[0][1][4] is False


def test_leer_marca_solo_lo_del_otro_y_hasta_lo_visto():
    cur = Cursor()
    chat.driver_read(chat.ReadUpTo(up_to=9), cur, {"id": "u1"})
    assert cur.sql[0][1] == ("u1", "central", 9)
    chat.central_read("u1", chat.ReadUpTo(up_to=9), cur, {"id": "op"})
    assert cur.sql[1][1] == ("u1", "driver", 9)


def test_el_aviso_lleva_solo_el_primer_nombre():
    cur = Cursor({"last_id": 3, "unread": 1}, [{"id": 3, "driver_user_id": "u1", "driver_name": "PEREZ LUCAS", "body": "x"}])
    assert chat.inbox(0, cur, {"id": "op"})["messages"][0]["driver_name"] == "Lucas"


def _db(monkeypatch, drivers, *answers):
    cur = Cursor(*answers)
    monkeypatch.setattr(livi_drivers, "get_cursor", lambda: cur)
    monkeypatch.setattr("app.chat.livi_admin_actions._find", lambda c, kind, name: drivers)
    return cur


def test_livi_no_envia_sin_confirmar(monkeypatch):
    cur = _db(monkeypatch, [{"id": "u1", "label": "Lucas Perez"}])
    reply, pending = PROPOSALS["proponer_mensaje_chofer"]({"chofer": "Lucas", "mensaje": "Vení a la base"})
    assert "todavía sin enviar" in reply and pending["message"] == "Vení a la base" and not cur.sql


def test_livi_pregunta_si_hay_dos_choferes_iguales(monkeypatch):
    _db(monkeypatch, [{"id": "u1", "label": "Lucas Perez"}, {"id": "u2", "label": "Lucas Gomez"}])
    reply, pending = PROPOSALS["proponer_mensaje_chofer"]({"chofer": "Lucas", "mensaje": "Hola"})
    assert pending is None and "Decime cuál" in reply


def test_livi_no_reasigna_un_viaje_tomado(monkeypatch):
    _db(monkeypatch, [{"id": "u1", "label": "Lucas Perez"}],
        {"origen": "A", "destino": "B", "status": "assigned", "assigned_driver_user_id": "u9"})
    reply, pending = PROPOSALS["asignar_viaje"]({"viaje_id": 5, "chofer": "Lucas"})
    assert pending is None and "ya no está buscando" in reply


def test_livi_lee_los_avisos(monkeypatch):
    now = datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc)
    _db(monkeypatch, [], [{"name": "Lucas Perez", "sender_role": "driver", "body": "Me tomo el día", "urgent": False, "created_at": now, "read_at": None}])
    reply = livi_drivers.driver_messages(unread_only=True)
    assert "Lucas a la central (sin leer): Me tomo el día" in reply
