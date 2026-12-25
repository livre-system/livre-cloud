"""Aviso quincenal de comisión a propietarios de vehículos por WhatsApp (plantilla aprobada por Meta).

Período: día 1 informa 16 a fin del mes anterior; día 16 informa 1 al 15 del mes.
Comisión: 15% del total de viajes Express completados del chofer.
Modos (variable DRIVER_COMMISSION_MODE):
  - off   : no envía nada (valor por defecto).
  - test  : envía todos los avisos al número DRIVER_COMMISSION_TEST_RECIPIENT.
  - live  : envía a cada propietario a su número registrado.
Cada envío queda en livre_driver_commission_notices; no se reenvía si ya existe.
"""

import asyncio
import calendar
import logging
import os
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from app.core.names import display_name
from app.core.database import get_cursor
from app.voice.elevenlabs_trip import (
    ELEVENLABS_AGENT_ID,
    ELEVENLABS_API_URL,
    ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID,
    ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
    _normalize_e164,
)

log = logging.getLogger("uvicorn.error")
BA_TZ = ZoneInfo("America/Argentina/Buenos_Aires")
COMMISSION_RATE = Decimal("0.15")
MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
          "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def _template_name() -> str:
    return os.getenv("ELEVENLABS_DRIVER_COMMISSION_TEMPLATE_NAME", "comision_chofer_quincenal").strip()


def _mode() -> str:
    mode = os.getenv("DRIVER_COMMISSION_MODE", "off").strip().lower()
    return mode if mode in {"off", "test", "live"} else "off"


def period_for_run(today: date) -> tuple[date, date] | None:
    """Devuelve el período que corresponde informar en la fecha dada."""
    if today.day == 1:
        last_prev = today - timedelta(days=1)
        return last_prev.replace(day=16), last_prev
    if today.day == 16:
        return today.replace(day=1), today.replace(day=15)
    return None


def period_label(start: date, end: date) -> str:
    """Texto del período para la plantilla: la plantilla ya dice "del período" antes de la variable."""
    if start.month == end.month and start.year == end.year:
        return f"{start.day} al {end.day} de {MONTHS[end.month - 1]}"
    return f"{start.day} de {MONTHS[start.month - 1]} al {end.day} de {MONTHS[end.month - 1]}"


def _money(value) -> str:
    amount = Decimal(str(value or 0)).quantize(Decimal("1"))
    return "$" + f"{int(amount):,}".replace(",", ".")


def _bounds(start: date, end: date) -> tuple[datetime, datetime]:
    begin = datetime(start.year, start.month, start.day, tzinfo=BA_TZ)
    stop = datetime(end.year, end.month, end.day, tzinfo=BA_TZ) + timedelta(days=1)
    return begin, stop


def build_owner_summaries(start: date, end: date) -> list[dict]:
    """Comisión por propietario: 15% de los viajes Express completados de los vehículos de cada propietario.

    El vehículo del viaje es el del chofer: primero la asignación activa (principal), y si no hay,
    la patente de livre_driver_vehicles cruzada con el CRM. Si el viaje ya tiene vehículo o propietario, se usa ese.
    """
    begin, stop = _bounds(start, end)
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT o.id AS owner_id,
                   TRIM(CONCAT_WS(' ', o.first_name, o.last_name)) AS owner_name,
                   o.phone AS phone_number,
                   COUNT(*) AS trips,
                   COALESCE(SUM(COALESCE(t.original_fare, t.fare)), 0) AS total
            FROM livi_trips t
            LEFT JOIN LATERAL (
                SELECT a.vehicle_id
                FROM livre_vehicle_driver_assignments a
                WHERE a.driver_user_id = t.assigned_driver_user_id AND a.active
                ORDER BY a.is_primary DESC, a.assigned_at DESC
                LIMIT 1
            ) pa ON TRUE
            LEFT JOIN LATERAL (
                SELECT cv.id AS vehicle_id
                FROM livre_driver_vehicles dv
                JOIN livre_crm_vehicles cv ON UPPER(cv.plate) = UPPER(dv.vehicle_label)
                WHERE dv.driver_user_id = t.assigned_driver_user_id
                ORDER BY dv.is_primary DESC, dv.updated_at DESC
                LIMIT 1
            ) lv ON TRUE
            JOIN livre_crm_vehicles v ON v.id = COALESCE(t.vehicle_id, pa.vehicle_id, lv.vehicle_id)
            JOIN livre_crm_vehicle_owners o ON o.id = COALESCE(t.owner_id, v.owner_id)
            WHERE t.status = 'completed'
              AND t.service_type_id = '1'
              AND COALESCE(t.updated_at, t.created_at) >= %s
              AND COALESCE(t.updated_at, t.created_at) < %s
            GROUP BY o.id, o.first_name, o.last_name, o.phone
            HAVING COUNT(*) > 0
            ORDER BY owner_name
            """,
            (begin, stop),
        )
        rows = cur.fetchall()
    summaries = []
    for row in rows:
        total = Decimal(str(row["total"]))
        summaries.append({
            # La clave de aviso es el propietario (la tabla la guarda en driver_user_id con este prefijo).
            "driver_user_id": f"owner:{row['owner_id']}",
            "driver_name": row["owner_name"] or "Propietario",
            "phone": _normalize_e164(str(row["phone_number"] or "")),
            "trips": int(row["trips"]),
            "total": total,
            "commission": (total * COMMISSION_RATE).quantize(Decimal("0.01")),
        })
    return summaries


def _send_template(recipient: str, summary: dict, start: date, end: date) -> int:
    api_key = os.getenv("ELEVENLABS_API_KEY", "")
    if not api_key:
        raise RuntimeError("ELEVENLABS_API_KEY no configurada")
    params = [
        display_name(summary["driver_name"]),
        period_label(start, end),
        str(summary["trips"]),
        _money(summary["total"]),
        _money(summary["commission"]),
    ]
    payload = {
        "whatsapp_phone_number_id": ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID,
        "whatsapp_user_id": recipient,
        "template_name": _template_name(),
        "template_language_code": ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
        "template_params": [
            {"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}
        ],
        "agent_id": ELEVENLABS_AGENT_ID,
    }
    from app.voice.elevenlabs_trip import _wa_post
    response = _wa_post(
        ELEVENLABS_API_URL,
        headers={"xi-api-key": api_key, "Content-Type": "application/json"},
        json=payload,
        timeout=20.0,
    )
    return response.status_code


def _claim(summary: dict, start: date, end: date, mode: str, recipient: str) -> bool:
    """Reserva el aviso antes de enviarlo: evita duplicados aunque se repita la corrida."""
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO livre_driver_commission_notices
                (driver_user_id, driver_name, period_start, period_end, mode, recipient, trips, total, commission, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')
            ON CONFLICT (driver_user_id, period_start, mode) DO NOTHING
            RETURNING id
            """,
            (summary["driver_user_id"], summary["driver_name"], start, end, mode, recipient,
             summary["trips"], summary["total"], summary["commission"]),
        )
        return cur.fetchone() is not None


def _finish(summary: dict, start: date, mode: str, status: str, provider_status: int | None, error: str | None) -> None:
    with get_cursor() as cur:
        cur.execute(
            """
            UPDATE livre_driver_commission_notices
            SET status = %s, provider_status = %s, error = %s,
                sent_at = CASE WHEN %s = 'sent' THEN now() ELSE sent_at END
            WHERE driver_user_id = %s AND period_start = %s AND mode = %s
            """,
            (status, provider_status, error, status, summary["driver_user_id"], start, mode),
        )


def run_period(start: date, end: date, mode: str | None = None, dry_run: bool = False, only_driver: str | None = None) -> dict:
    """Envía (o simula) los avisos del período. Devuelve un resumen."""
    mode = mode or _mode()
    test_recipient = _normalize_e164(os.getenv("DRIVER_COMMISSION_TEST_RECIPIENT", ""))
    summaries = build_owner_summaries(start, end)
    if only_driver:
        summaries = [x for x in summaries if only_driver.upper() in str(x["driver_name"]).upper()]
    result = {"period_start": str(start), "period_end": str(end), "mode": mode,
              "dry_run": dry_run, "items": []}
    for summary in summaries:
        if mode == "test":
            recipient = test_recipient
        else:
            recipient = summary["phone"]
        item = {
            "driver_name": summary["driver_name"],
            "trips": summary["trips"],
            "total": str(summary["total"]),
            "commission": str(summary["commission"]),
            "recipient_known": bool(recipient),
        }
        if dry_run:
            item["status"] = "dry_run"
            result["items"].append(item)
            continue
        if mode == "off":
            item["status"] = "off"
            result["items"].append(item)
            continue
        if not recipient:
            item["status"] = "sin_telefono"
            result["items"].append(item)
            if _claim(summary, start, end, mode, ""):
                _finish(summary, start, mode, "sin_telefono", None, "El chofer no tiene teléfono registrado")
            continue
        if not _claim(summary, start, end, mode, recipient):
            item["status"] = "ya_enviado"
            result["items"].append(item)
            continue
        try:
            code = _send_template(recipient, summary, start, end)
            status = "sent" if code < 400 else "error"
            _finish(summary, start, mode, status, code, None if status == "sent" else f"HTTP {code}")
            item["status"] = status
        except Exception as exc:
            log.exception("[DRIVER COMMISSION] fallo envío driver=%s", summary["driver_user_id"])
            _finish(summary, start, mode, "error", None, str(exc)[:300])
            item["status"] = "error"
        result["items"].append(item)
    return result


def _reset_notice_for_driver(name_part: str, start: date, mode: str) -> None:
    """Borra el registro previo de un chofer (solo para la corrida puntual con filtro), así se puede reenviar."""
    with get_cursor() as cur:
        cur.execute(
            """DELETE FROM livre_driver_commission_notices
               WHERE period_start = %s AND mode = %s AND UPPER(driver_name) LIKE %s""",
            (start, mode, f"%{name_part.upper()}%"),
        )
        log.info("[DRIVER COMMISSION] registro previo borrado para reenvío filtro=%s", name_part)


def run_due_period_now(today: date | None = None) -> dict | None:
    today = today or datetime.now(BA_TZ).date()
    period = period_for_run(today)
    if not period:
        return None
    return run_period(*period)


_ONE_OFF_DONE = False


def one_off_period_due(now: datetime) -> tuple[date, date] | None:
    """Corrida puntual para pruebas: DRIVER_COMMISSION_RUN_AT="AAAA-MM-DDTHH:MM" (hora de Buenos Aires).
    Usa el período del 1 al 15 del mes de esa fecha. Se ejecuta una sola vez por proceso."""
    raw = os.getenv("DRIVER_COMMISSION_RUN_AT", "").strip()
    if not raw or _ONE_OFF_DONE:
        return None
    at = datetime.fromisoformat(raw).replace(tzinfo=BA_TZ)
    if now < at:
        return None
    return period_for_run(date(at.year, at.month, 16))


async def commission_notice_loop():
    """Revisa cada minuto si corresponde enviar un aviso (corrida puntual o días 1 y 16 desde las 9 h)."""
    global _ONE_OFF_DONE
    while True:
        try:
            now = datetime.now(BA_TZ)
            one_off = one_off_period_due(now) if _mode() != "off" else None
            if one_off:
                _ONE_OFF_DONE = True
                only = os.getenv("DRIVER_COMMISSION_ONLY_DRIVER", "").strip() or None
                if only:
                    await asyncio.to_thread(_reset_notice_for_driver, only, one_off[0], _mode())
                result = await asyncio.to_thread(run_period, one_off[0], one_off[1], None, False, only)
                log.info("[DRIVER COMMISSION] corrida puntual mode=%s items=%s", result["mode"], len(result["items"]))
            elif _mode() != "off" and now.day in (1, 16) and now.hour >= 9:
                result = await asyncio.to_thread(run_due_period_now, now.date())
                if result and result["items"]:
                    log.info("[DRIVER COMMISSION] corrida mode=%s items=%s", result["mode"], len(result["items"]))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("[DRIVER COMMISSION] error en la revisión")
        await asyncio.sleep(60)
