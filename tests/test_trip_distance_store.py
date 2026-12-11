from app.voice import elevenlabs_trip as et


def test_store_route_distance_geocodes_text_addresses(monkeypatch):
    calls = {}

    def fake_geocode(text):
        return {"latitude": -38.7, "longitude": -62.2, "formatted_address": text}

    def fake_route(origin, destination):
        calls["origin"] = origin
        calls["destination"] = destination
        return 4.5

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params):
            calls["params"] = params

    monkeypatch.setattr("app.integrations.google_maps.geocode_address", fake_geocode)
    monkeypatch.setattr("app.integrations.google_maps.route_distance_km", fake_route)
    monkeypatch.setattr(et, "geocode_address", fake_geocode)
    monkeypatch.setattr(et, "get_cursor", lambda: FakeCursor())

    et.store_route_distance("trip-1", "Alem 123, Bahía Blanca", "Av. Colón 456, Bahía Blanca")

    assert calls["origin"]["latitude"] == -38.7
    assert calls["destination"]["formatted_address"] == "Av. Colón 456, Bahía Blanca"
    assert calls["params"] == (4.5, None, "trip-1")
