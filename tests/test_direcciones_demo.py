import httpx
import pytest

from app import demo
from app.demo import guard
from app.integrations import google_maps


@pytest.fixture
def demo_sin_google(monkeypatch):
    monkeypatch.setattr(google_maps, "GOOGLE_MAPS_API_KEY", "")
    monkeypatch.setattr(demo, "enabled", lambda: True)
    monkeypatch.setenv("LIVRE_DEMO_MAIN_URL", "https://real.test")


def test_la_demo_muestra_las_direcciones_de_la_suite_real(monkeypatch, demo_sin_google):
    seen = []

    def get(url, **kwargs):
        seen.append((url, kwargs["params"]["address"]))
        body = {"suggestions": [{"label": "Alsina 65, Bahía Blanca"}]} if url.endswith("suggestions") else {
            "latitude": -38.7, "longitude": -62.2, "formatted_address": "Alsina 65"}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    assert google_maps.geocode_suggestions("alsina 65")[0]["label"].startswith("Alsina 65")
    assert google_maps.geocode_address("Alsina 65")["latitude"] == -38.7
    assert [u for u, _ in seen] == ["https://real.test/mobility/geocode/suggestions", "https://real.test/mobility/geocode"]


def test_si_la_suite_real_no_responde_no_se_rompe(monkeypatch, demo_sin_google):
    def get(url, **_):
        raise httpx.ConnectError("x")

    monkeypatch.setattr(httpx, "get", get)
    assert google_maps.geocode_suggestions("alsina 65") == []


def test_el_candado_sigue_cerrado_para_lo_demas(monkeypatch):
    monkeypatch.setenv("LIVRE_DEMO_MAIN_URL", "https://real.test")
    guard._check("real.test", "/mobility/geocode/suggestions")
    for path in ("/crm/clients", "/elevenlabs/trip", "/mobility/requests"):
        with pytest.raises(guard.DemoBlocked):
            guard._check("real.test", path)


def test_la_altura_separada_por_google_no_se_pierde():
    label = google_maps._label_with_number
    assert label("Brown, 1700, B8000 Bahía Blanca, Argentina", "Bahía Blanca") == "Brown 1700, Bahía Blanca"
    assert label("Bahía Blanca, Provincia de Buenos Aires, Argentina", None) is None
