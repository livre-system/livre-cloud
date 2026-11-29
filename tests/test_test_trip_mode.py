from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_test_trip_cleanup_is_admin_only_and_terminal_by_default():
    source = (ROOT / "app/crm/router.py").read_text()
    assert '@router.post("/test-trips/cleanup")' in source
    assert "Depends(_require_crm_admin)" in source
    assert "activity_type = 'test'" in source
    assert "status IN ('completed', 'cancelled', 'lost')" in source


def test_outbox_suppresses_external_delivery_for_test_trips():
    source = (ROOT / "app/core/outbox.py").read_text()
    assert "test_event_suppressed" in source
    assert 'activity_type = trip.get("activity_type")' in source
