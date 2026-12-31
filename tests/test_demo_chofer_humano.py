"""En la demo, un viaje es del chofer de prueba conectado; los autos simulados no se lo sacan."""
from app.demo import presence, simulator


class Cursor:
    def __init__(self, humans, excluded=(), recent=True):
        self.humans, self.excluded, self.recent, self.last, self.taken = humans, excluded, recent, "", []

    def execute(self, sql, params=()):
        self.last = " ".join(sql.split())
        if self.last.startswith("UPDATE livi_trips t SET assigned_driver_user_id"):
            self.taken.append(params)

    def fetchall(self):
        if "FROM livre_driver_accounts a" in self.last:
            return [{"user_id": h} for h in self.humans]
        if "livre_trip_driver_exclusions" in self.last:
            return [{"driver_user_id": d} for d in self.excluded]
        return [{"id": 7, "status": "searching", "origen_latitude": -38.71, "origen_longitude": -62.26, "recent": self.recent}]

    def fetchone(self):
        return None


def taken(monkeypatch, **kw):
    monkeypatch.setattr(simulator, "record_trip_event", lambda *a, **k: None)
    sim = simulator.Simulator([])
    sim.cars = [simulator.Car("demo-sim-01", (-38.7, -62.2))]
    cur = Cursor(**kw)
    sim._take_waiting(cur, {"demo-sim-01": "available"})
    return bool(cur.taken)


def test_no_le_saca_el_viaje_al_chofer_conectado(monkeypatch):
    assert not taken(monkeypatch, humans=["demo-chofer-1"])


def test_lo_toma_un_auto_si_no_hay_nadie_si_no_lo_quiso_o_si_paso_mucho(monkeypatch):
    assert taken(monkeypatch, humans=[])
    assert taken(monkeypatch, humans=["demo-chofer-1"], excluded=["demo-chofer-1"])
    assert taken(monkeypatch, humans=["demo-chofer-1"], recent=False)


def test_conectado_es_quien_consulta_aunque_no_mande_ubicacion(monkeypatch):
    monkeypatch.setattr(presence, "_seen", {})
    cur = Cursor([])
    presence.seen(cur, "demo-chofer-1")
    assert "SET operational_status = 'available'" in cur.last
    cur.last = ""
    presence.seen(cur, "demo-chofer-1")
    assert not cur.last  # si después se pone Fuera de servicio, se respeta
    assert presence.connected() == ["demo-chofer-1"]
    presence._seen["demo-chofer-1"] -= presence.ALIVE + 1
    assert presence.connected() == []
