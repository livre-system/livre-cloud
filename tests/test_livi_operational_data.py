"""Livi cuenta a los choferes con el mismo criterio que el panel."""
import inspect

from app.chat import admin_lookup
from app.chat import operational as router


def test_disponible_exige_app_conectada_y_sin_viaje():
    assert "2 minutes" in admin_lookup.AVAILABLE_NOW and "NOT EXISTS" in admin_lookup.AVAILABLE_NOW
    source = inspect.getsource(admin_lookup)
    assert "WHERE active\n" not in source and "FILTER (WHERE active AND operational_status = 'available')" not in source


def test_el_contexto_general_consulta_con_la_conexion_abierta(monkeypatch):
    state = {"open": False, "queries": 0}

    class Cursor:
        def __enter__(self):
            state["open"] = True
            return self

        def __exit__(self, *args):
            state["open"] = False

        def execute(self, *args):
            assert state["open"], "consulta con la conexión cerrada"
            state["queries"] += 1

        def fetchall(self):
            return []

        def fetchone(self):
            return {"total": 0}

    monkeypatch.setattr(router, "get_cursor", lambda: Cursor())
    assert "Choferes registrados" in router._get_operational_context("Lucas")
    assert state["queries"] >= 10
