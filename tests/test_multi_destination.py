import pytest
from fastapi import HTTPException

from app.mobility import router as mobility_router
from app.mobility.schemas import TripQuoteRequest


def _fake_leg(origin, destination):
    return {
        "fare": 1000.0,
        "currency": "ARS",
        "service_type_id": 2,
        "options": [
            {"service_type_id": 1, "name": "Livre Express", "fare": 1500.0, "currency": "ARS"},
            {"service_type_id": 2, "name": "Livre Ahorro", "fare": 1000.0, "currency": "ARS"},
        ],
        "distance_km": 2.0,
        "origin": origin,
        "destination": destination,
        "locations": {"origin": {}, "destination": {}},
        "route": None,
    }


def test_multi_stop_quote_sums_each_leg(monkeypatch):
    monkeypatch.setattr(mobility_router, "compute_trip_quote", lambda p: _fake_leg(p.origin, p.destination))
    payload = TripQuoteRequest(
        origin="Alem 100, Bahía Blanca",
        destination="Brown 200, Bahía Blanca",
        extra_destinations=["Chiclana 300, Bahía Blanca", "Rondeau 400, Bahía Blanca"],
    )
    result = mobility_router.compute_multi_stop_quote(payload)
    assert result["fare"] == 3000.0  # 3 tramos × 1000 (Ahorro, el default)
    assert result["destination"] == "Rondeau 400, Bahía Blanca"
    assert result["stops"] == ["Brown 200, Bahía Blanca", "Chiclana 300, Bahía Blanca"]


def test_extra_destinations_rejects_repeated_address(monkeypatch):
    monkeypatch.setattr(mobility_router, "compute_trip_quote", lambda p: _fake_leg(p.origin, p.destination))
    payload = TripQuoteRequest(
        origin="Alem 100, Bahía Blanca",
        destination="Brown 200, Bahía Blanca",
        extra_destinations=["alem 100, bahía blanca"],
    )
    with pytest.raises(HTTPException) as exc:
        mobility_router.compute_multi_stop_quote(payload)
    assert exc.value.status_code == 422


def test_empty_extra_destinations_uses_single_leg_path():
    assert mobility_router._clean_extra_destinations(["  ", ""]) == []
