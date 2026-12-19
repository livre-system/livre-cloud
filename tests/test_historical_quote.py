from decimal import Decimal

from app.integrations.historical_quote import calculate_quote, historical_options, validate_tariff_configuration
from app.integrations import google_maps


def test_calculates_price_from_historical_rate_and_distance():
    quote = calculate_quote(
        distance_km=Decimal("2.63"),
        price_per_km=Decimal("1046.5"),
        fixed_cost=Decimal("1399.3"),
    )

    assert quote["price"] == 4152
    assert quote["distance"] == 2.63
    assert quote["source"] == "historical_quotes"


def test_exposes_historical_service_options():
    profiles = [
        {"rate_id": 6243, "transport_type_id": "1", "price_per_km": "1610", "fixed_cost": "2153.1"},
        {"rate_id": 6243, "transport_type_id": "2", "price_per_km": "1046.5", "fixed_cost": "1399.3"},
        {"rate_id": 6243, "transport_type_id": "3", "price_per_km": "1449", "fixed_cost": "1937.8"},
        {"rate_id": 6243, "transport_type_id": "81", "price_per_km": "1610", "fixed_cost": "2153.1"},
    ]
    options = historical_options(Decimal("2.63"), profiles)

    assert [item["transportTypeId"] for item in options] == ["1", "2", "3", "81"]
    assert options[0]["serviceName"] == "Livre Premium"
    assert options[1]["serviceName"] == "Livre Ahorro"
    assert options[0]["pricePointToPoint"] > options[1]["pricePointToPoint"]
    assert all(item["serviceStatus"] == "AVAILABLE" for item in options)


def test_ahorro_is_25_percent_below_premium():
    options = historical_options(Decimal("2.63"), [
        {"rate_id": 6243, "transport_type_id": "1", "price_per_km": "1610", "fixed_cost": "2153.1"},
        {"rate_id": 6243, "transport_type_id": "2", "price_per_km": "1046.5", "fixed_cost": "1399.3"},
    ])
    premium, ahorro = options
    assert premium["price"] == 6387
    assert ahorro["price"] == 4790
    assert ahorro["pricePointToPoint"] == 4790
    assert ahorro["totalCostPrice"] == 4790


def test_whatsapp_quote_options_are_gross_and_split_is_not_embedded():
    options = historical_options(Decimal("2.63"), [{
        "rate_id": 6243,
        "transport_type_id": "2",
        "price_per_km": "1046.5",
        "fixed_cost": "1399.3",
    }])

    assert options[0]["price"] == 4152
    assert options[0]["pricePointToPoint"] == 4152
    assert "finalFare" not in options[0]
    assert "discountAmount" not in options[0]


def test_whatsapp_local_quote_does_not_apply_driver_split(monkeypatch):
    import app.voice.elevenlabs_trip as trip

    monkeypatch.setattr(trip, "geocode_address", lambda address: {"address": address})
    monkeypatch.setattr(trip, "route_distance_km", lambda origin, destination: 2.63)
    monkeypatch.setattr(trip, "historical_options", lambda distance: [{
        "price": 4152,
        "pricePointToPoint": 4152,
        "transportTypeId": "2",
        "serviceName": "Livre Ahorro",
        "serviceStatus": "AVAILABLE",
    }])

    quote = trip._run_local_quote("Origen", "Destino")

    assert quote["options"][0]["price"] == 4152
    assert "finalFare" not in quote["options"][0]
    assert "discountAmount" not in quote["options"][0]


def test_rejects_invalid_distance():
    try:
        calculate_quote(
            distance_km=Decimal("0"),
            price_per_km=Decimal("1046.5"),
            fixed_cost=Decimal("1399.3"),
        )
    except ValueError as exc:
        assert "distance" in str(exc)
    else:
        raise AssertionError("expected invalid distance to fail")


def test_google_zero_results_falls_back_to_nominatim(monkeypatch):
    monkeypatch.setattr(google_maps, "GOOGLE_MAPS_API_KEY", "configured")

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"status": "ZERO_RESULTS", "results": []}

    monkeypatch.setattr("httpx.get", lambda *args, **kwargs: Response())
    monkeypatch.setattr(
        "app.integrations.nominatim.geocode_address",
        lambda address: {"latitude": -38.7, "longitude": -62.2, "placeId": None},
    )

    assert google_maps.geocode_address("Alsina 65")["latitude"] == -38.7


def test_google_route_denied_falls_back_to_osrm(monkeypatch):
    monkeypatch.setattr(google_maps, "GOOGLE_MAPS_API_KEY", "configured")

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"status": "REQUEST_DENIED"}

    monkeypatch.setattr("httpx.post", lambda *args, **kwargs: type("R", (), {"status_code": 403, "json": lambda self: {}})())
    monkeypatch.setattr(
        google_maps,
        "_osrm_route_distance_km",
        lambda origin, destination: 3.2,
    )

    assert google_maps.route_distance_km(
        {"latitude": -38.7, "longitude": -62.2},
        {"latitude": -38.69, "longitude": -62.21},
    ) == 3.2


def test_tariff_configuration_changes_premium_and_ahorro_together():
    config = {
        "rate_id": 7000,
        "premium_price_per_km": "1000",
        "premium_fixed_cost": "500",
        "ahorro_discount_percentage": "20",
    }
    normalized = validate_tariff_configuration(config)
    options = historical_options(Decimal("10"), [
        {"rate_id": 6243, "transport_type_id": "1", "price_per_km": "1", "fixed_cost": "1"},
        {"rate_id": 6243, "transport_type_id": "2", "price_per_km": "1", "fixed_cost": "1"},
    ], normalized)
    premium, ahorro = options
    assert premium["price"] == 10500
    assert ahorro["price"] == 8400
    assert ahorro["tariffDiscountPercentage"] == 20.0
    assert premium["rateId"] == 7000


def test_tariff_configuration_rejects_invalid_values():
    for key, value in (("premium_price_per_km", "0"), ("premium_fixed_cost", "-1"), ("ahorro_discount_percentage", "101")):
        try:
            validate_tariff_configuration({key: value})
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected {key} to fail")


def test_routes_api_returns_street_distance_in_km(monkeypatch):
    monkeypatch.setattr(google_maps, "GOOGLE_MAPS_API_KEY", "configured")
    seen = {}

    class Response:
        status_code = 200

        def json(self):
            return {"routes": [{"distanceMeters": 2572}]}

    def fake_post(url, **kwargs):
        seen["url"] = url
        seen["headers"] = kwargs["headers"]
        return Response()

    monkeypatch.setattr("httpx.post", fake_post)
    assert google_maps.route_distance_km(
        {"latitude": -38.7196, "longitude": -62.2724},
        {"latitude": -38.7350, "longitude": -62.2650},
    ) == 2.572
    assert seen["url"].endswith("computeRoutes")
    assert seen["headers"]["X-Goog-FieldMask"] == "routes.distanceMeters"


def test_missing_house_number_uses_nearby_number(monkeypatch):
    monkeypatch.setattr(google_maps, "GOOGLE_MAPS_API_KEY", "configured")

    class Response:
        def __init__(self, url):
            self.url = url

        def raise_for_status(self):
            return None

        def json(self):
            if "Terrada+125" in self.url:
                return {"status": "OK", "results": [{"formatted_address": "Terrada 125, B8000 Bahía Blanca", "geometry": {"location": {"lat": -38.72, "lng": -62.27}}}]}
            return {"status": "OK", "results": [{"formatted_address": "Terrada, B8000 Bahía Blanca", "geometry": {"location": {"lat": -38.0, "lng": -62.0}}}]}

    monkeypatch.setattr("httpx.get", lambda url, *args, **kwargs: Response(url))

    def nominatim_fails(address):
        raise RuntimeError("sin resultado")

    monkeypatch.setattr("app.integrations.nominatim.geocode_address", nominatim_fails)

    result = google_maps.geocode_address("Terrada 123, Bahía Blanca")
    assert result["latitude"] == -38.72
    assert result["formatted_address"] == "Terrada 123, Bahía Blanca"


def test_ambiguous_results_keep_the_one_with_requested_number():
    data = {"status": "OK", "results": [
        {"formatted_address": "Terrada 123, Bahía Blanca", "geometry": {"location": {"lat": -38.7, "lng": -62.2}}},
        {"formatted_address": "Terrada, Bahía Blanca", "geometry": {"location": {"lat": -38.0, "lng": -62.0}}},
    ]}
    assert google_maps.parse_geocode_response(data, "Terrada 123")["latitude"] == -38.7
