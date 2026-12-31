import inspect

import pytest

from app.core.names import passenger_label
from app.demo import seed, simulator


class Cursor:
    def __init__(self, state=None):
        self.state, self.sql = state, []

    def execute(self, sql, params=()):
        self.sql.append(" ".join(sql.split()))

    def fetchone(self):
        return self.state

    def fetchall(self):
        return [{"id": 1}]


def test_ni_el_simulador_ni_la_carga_inicial_crean_viajes():
    assert "INSERT INTO livi_trips" not in inspect.getsource(simulator)
    assert "INSERT INTO livi_trips" not in inspect.getsource(seed)


def test_vacia_una_sola_vez_y_no_toca_cuentas_ni_choferes():
    cur = Cursor()
    seed.reset(cur)
    deleted = " ".join(sql for sql in cur.sql if sql.startswith("DELETE"))
    assert "FROM livi_trips WHERE created_at < %s" in deleted
    for table in ("livre_users", "livre_driver_accounts", "livre_crm_vehicles"):
        assert table not in deleted
    assert "FROM livre_crm_passengers WHERE COALESCE(email, '') NOT LIKE %s" in deleted
    again = Cursor({"value": seed.RESET_AT})
    seed.reset(again)
    assert not any(sql.startswith("DELETE") for sql in again.sql)


@pytest.mark.parametrize("trip,shown", [
    ({"passenger_name": "Valentina Pérez", "whatsapp_user": "291"}, "Valentina"),
    ({"passenger_name": "Pasajero web", "whatsapp_user": "2910000091"}, "2910000091"),
    ({"passenger_name": "2910000091", "whatsapp_user": "2910000091"}, "2910000091"),
    ({"source": "street", "whatsapp_user": None}, "Pasajero de la calle"),
    ({"passenger_name": None}, None),
])
def test_nombre_del_pasajero_en_el_panel(trip, shown):
    assert passenger_label(trip) == shown
