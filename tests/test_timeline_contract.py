from datetime import datetime, timezone

from app.crm.router import _trip_timeline_payload


def test_trip_timeline_payload_is_ordered_and_sanitized():
    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    payload = _trip_timeline_payload(
        {
            "id": 7,
            "origen": "Terrada 1",
            "destino": "Sarmiento 2",
            "status": "cancelled",
            "passenger_name": "Pasajero",
            "whatsapp_user": "5492912345678",
            "created_at": created,
            "updated_at": created,
            "conflict_reason": "motivo",
        },
        [{"event_type": "status_changed", "new_status": "cancelled", "created_at": created}],
    )
    assert payload["trip"]["id"] == 7
    assert payload["trip"]["passenger_phone"] == "5492912345678"
    assert payload["events"][0]["new_status"] == "cancelled"
    assert payload["trip"]["created_at"] == created.isoformat()
