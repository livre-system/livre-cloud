"""Un segundo toque en «Aceptar» sobre un viaje ya propio devuelve el viaje, sin 409."""
from app.mobility import router as mobility_router


class _NoQueryCursor:
    def execute(self, *args, **kwargs):  # pragma: no cover - no debe consultar nada más
        raise AssertionError("no debería tocar la base")


def test_repeated_accept_returns_trip(monkeypatch):
    trip = {"id": 645, "status": "assigned"}
    monkeypatch.setattr(mobility_router, "_driver_trip_or_404", lambda cur, trip_id, user, **kw: trip)
    monkeypatch.setattr(mobility_router, "_driver_trip", lambda row: {"wrapped": row})
    payload = mobility_router.StatusUpdate(status="assigned")
    result = mobility_router.driver_update_status(645, payload, cur=_NoQueryCursor(), user={"id": 7})
    assert result == {"wrapped": trip}
