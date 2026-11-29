from pathlib import Path


def test_cloud_propagates_request_id_for_incident_correlation():
    source = (Path(__file__).resolve().parents[1] / "app/main.py").read_text()
    assert '@app.middleware("http")' in source
    assert 'request.headers.get("X-Request-ID")' in source
    assert 'response.headers["X-Request-ID"]' in source
