"""Despacho idempotente de eventos operativos fuera de la transacción web."""
from __future__ import annotations

import logging
import time
from typing import Any

import requests

from app.core.config import OUTBOX_WEBHOOK_URL
from app.core.database import get_conn

log = logging.getLogger(__name__)


def claim_batch(limit: int = 25) -> list[dict[str, Any]]:
    """Toma eventos disponibles con bloqueo corto y los marca processing."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH claimed AS (
                    SELECT id FROM livre_trip_event_outbox
                    WHERE (status IN ('pending', 'failed') AND available_at <= now())
                       OR (status = 'processing' AND processing_at < now() - interval '5 minutes')
                    ORDER BY id
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                )
                UPDATE livre_trip_event_outbox o
                   SET status = 'processing', processing_at = now(), attempts = attempts + 1
                  FROM claimed
                 WHERE o.id = claimed.id
                RETURNING o.id, o.trip_id, o.event_key, o.event_type, o.payload, o.attempts
                """,
                [limit],
            )
            rows = cur.fetchall()
            columns = [desc[0] for desc in (cur.description or [])]
            return [dict(zip(columns, row)) for row in rows]


def mark_sent(event_id: int) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE livre_trip_event_outbox
                   SET status = 'sent', sent_at = now(), processing_at = NULL,
                       last_error = NULL
                 WHERE id = %s AND status = 'processing'""",
                [event_id],
            )


def mark_failed(event_id: int, error: str, attempts: int) -> None:
    delay_seconds = min(3600, 2 ** min(max(attempts, 1), 10))
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE livre_trip_event_outbox
                   SET status = 'failed', processing_at = NULL, last_error = %s,
                       available_at = now() + (%s * interval '1 second')
                 WHERE id = %s AND status = 'processing'""",
                [error[:1000], delay_seconds, event_id],
            )


from app.voice.elevenlabs_admin import send_arrival_whatsapp

def dispatch_event(event: dict[str, Any]) -> None:
    """Entrega al sink configurado; los viajes de prueba no generan avisos externos."""
    if not event.get("event_key"):
        raise RuntimeError(f"outbox event {event.get('id')} missing event_key")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT activity_type FROM livi_trips WHERE id = %s", (event.get("trip_id"),))
            trip = cur.fetchone()
    activity_type = trip.get("activity_type") if isinstance(trip, dict) else trip[0] if trip else None
    if activity_type == "test":
        log.info("[OUTBOX TRACE] stage=test_event_suppressed trip_id=%s event_type=%s", event.get("trip_id"), event.get("event_type"))
        return
    log.info("[OUTBOX TRACE] stage=dispatch_start event_id=%s event_key=%s trip_id=%s event_type=%s", event.get("id"), str(event.get("event_key"))[:12], event.get("trip_id"), event.get("event_type"))
    if event["event_type"] == "status_changed":
        # Manejo de formato híbrido: el nuevo payload tiene estructura anidada, el viejo no
        payload = event.get("payload", {})
        new_status = payload.get("new_status")
        if not new_status and isinstance(payload, dict) and "payload" in payload:
             new_status = payload["payload"].get("new_status")
        
        log.info("[OUTBOX DIAGNOSTIC] Evento recibido: trip=%s, status=%s", event.get("trip_id"), new_status)
        if new_status == "arriving":
            log.info("[DIAGNOSTICO OUTBOX] Evento arriving detectado para trip=%s. Intentando enviar aviso.", event.get("trip_id"))
            send_arrival_whatsapp(event.get("trip_id"))
            log.info("[OUTBOX TRACE] stage=arrival_dispatch_accepted trip_id=%s", event.get("trip_id"))

    if not OUTBOX_WEBHOOK_URL:
        # El envío de llegada ya fue procesado; no hay sink externo obligatorio.
        return
    response = requests.post(
        OUTBOX_WEBHOOK_URL,
        json={
            "event_key": event["event_key"],
            "event_type": event["event_type"],
            "payload": event["payload"],
        },
        timeout=10,
    )
    response.raise_for_status()


def run_once(limit: int = 25) -> dict[str, int]:
    events = claim_batch(limit)
    sent = failed = 0
    for event in events:
        try:
            dispatch_event(event)
        except Exception as exc:  # noqa: BLE001 - worker must continue the batch
            failed += 1
            log.warning("outbox event %s failed: %s", event["id"], exc)
            mark_failed(event["id"], str(exc), event["attempts"])
            log.warning("[OUTBOX TRACE] stage=retry_scheduled event_id=%s attempts=%s error_type=%s", event["id"], event["attempts"], type(exc).__name__)
        else:
            sent += 1
            mark_sent(event["id"])
            log.info("[OUTBOX TRACE] stage=marked_sent event_id=%s attempts=%s", event["id"], event["attempts"])
    return {"claimed": len(events), "sent": sent, "failed": failed}


def run_forever(interval: float = 5.0, limit: int = 25) -> None:
    while True:
        run_once(limit)
        time.sleep(interval)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_forever()
