"""Paradas adicionales del viaje: desde el link de seguimiento (app de pasajeros) y desde WhatsApp."""

import hmac
import logging
import os

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import demo
from app.core.database import get_cursor
from app.core.jwt import require_driver
from app.crm.router import _tariff_payload
from app.integrations.google_maps import GeocodingError, geocode_address, route_distance_km
from app.mobility.router import PUBLIC_TRACKING_TOKEN_TTL_HOURS
from app.mobility.trip_stops import mark_stop_charge_paid, record_difference, stop_difference

STOP_CHARGE_REFERENCE_PREFIX = "livre_stop_charge:"
MERCADOPAGO_API = "https://api.mercadopago.com"

log = logging.getLogger(__name__)
router = APIRouter(prefix="/mobility/tracking", tags=["trip-stops"])
voice_router = APIRouter(prefix="/elevenlabs", tags=["trip-stops-voice"])

ALLOWED_STATUSES = ("searching", "pending", "assigned", "accepted", "arriving", "in_progress")


class StopCreate(BaseModel):
    address: str = Field(min_length=3, max_length=200)


def _route_km(points: list[dict]) -> float:
    return sum(float(route_distance_km(a, b)) for a, b in zip(points, points[1:]))


def apply_trip_stop(trip_id: int, address: str) -> dict:
    """Agrega una parada antes del destino, recalcula la ruta y registra la diferencia."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT id, status, whatsapp_user, service_type_id,
                      origen_latitude, origen_longitude, destino_latitude, destino_longitude
               FROM livi_trips WHERE id = %s""",
            (trip_id,),
        )
        trip = cur.fetchone()
        if not trip:
            raise HTTPException(status_code=404, detail="Viaje no encontrado")
        if trip["status"] not in ALLOWED_STATUSES:
            raise HTTPException(status_code=409, detail="El viaje ya no admite paradas")
        cur.execute(
            "SELECT address, latitude, longitude FROM livre_trip_stops WHERE trip_id = %s ORDER BY position",
            (trip_id,),
        )
        stops = cur.fetchall()
        tariff = _tariff_payload(cur)

    origin = {"latitude": trip["origen_latitude"], "longitude": trip["origen_longitude"]}
    destination = {"latitude": trip["destino_latitude"], "longitude": trip["destino_longitude"]}
    if None in origin.values() or None in destination.values():
        raise HTTPException(status_code=422, detail="El viaje no tiene coordenadas de origen o destino")
    try:
        point = geocode_address(address.strip())
    except GeocodingError as exc:
        raise HTTPException(status_code=422, detail="No pudimos ubicar esa dirección exacta") from exc
    new_stop = {"latitude": point["latitude"], "longitude": point["longitude"]}

    current_points = [origin] + [{"latitude": s["latitude"], "longitude": s["longitude"]} for s in stops] + [destination]
    new_points = current_points[:-1] + [new_stop, destination]
    try:
        current_km = _route_km(current_points)
        new_km = _route_km(new_points)
    except GeocodingError as exc:
        raise HTTPException(status_code=503, detail="No pudimos calcular la ruta") from exc

    price = tariff.get("premium_price_per_km")
    fixed = tariff.get("premium_fixed_cost")
    if price is None or fixed is None:
        raise HTTPException(status_code=503, detail="La tarifa todavía no está configurada")
    difference = stop_difference(
        current_km, new_km, price, fixed,
        ahorro=str(trip["service_type_id"] or "") == "2",
        ahorro_discount_pct=tariff.get("ahorro_discount_percentage") or 0,
    )

    position = len(stops) + 1
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO livre_trip_stops (trip_id, position, address, latitude, longitude)
               VALUES (%s, %s, %s, %s, %s)""",
            (trip_id, position, point.get("formatted_address") or address.strip(),
             new_stop["latitude"], new_stop["longitude"]),
        )
    ledger = record_difference(str(trip["whatsapp_user"] or trip_id), trip_id, difference)
    log.info("[TRIP STOP] trip=%s position=%s km=%.2f->%.2f action=%s", trip_id, position, current_km, new_km, ledger["action"])
    return {
        "position": position,
        "km_before": round(current_km, 2),
        "km_after": round(new_km, 2),
        "difference": str(difference),
        "action": ledger["action"],
        "charge_id": ledger.get("charge_id"),
    }


@router.post("/{tracking_token}/stops", status_code=201)
def add_trip_stop(tracking_token: str, payload: StopCreate):
    with get_cursor() as cur:
        cur.execute(
            """SELECT id FROM livi_trips
               WHERE tracking_token = %s
                 AND created_at > NOW() - (%s * INTERVAL '1 hour')""",
            (tracking_token, PUBLIC_TRACKING_TOKEN_TTL_HOURS),
        )
        trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Seguimiento no encontrado")
    return apply_trip_stop(trip["id"], payload.address)


@voice_router.post("/passenger-add-stop")
async def elevenlabs_passenger_add_stop(request: Request):
    """Herramienta del agente de WhatsApp: agrega una parada al viaje abierto del número."""
    secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    if not secret or not hmac.compare_digest(request.headers.get("x-livre-tool-secret", ""), secret):
        raise HTTPException(status_code=401, detail="Firma inválida")
    body = await request.json()
    from app.voice.elevenlabs_trip import _last10, resolve_passenger
    _, phone, _ = resolve_passenger(body, request.headers)
    phone = _last10(phone)
    address = str(body.get("address") or "").strip()
    if not phone or len(address) < 3:
        return {"result": "Necesito el número del pasajero y la dirección de la parada."}
    with get_cursor() as cur:
        cur.execute(
            """SELECT id FROM livi_trips
               WHERE RIGHT(regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g'), 10) = %s
                 AND status IN ('searching','pending','assigned','accepted','arriving','in_progress')
                 AND created_at > NOW() - INTERVAL '12 hours'
               ORDER BY created_at DESC LIMIT 1""",
            (phone,),
        )
        trip = cur.fetchone()
    if not trip:
        return {"result": "No encuentro un viaje activo para este número, así que no agregué la parada."}
    try:
        result = apply_trip_stop(trip["id"], address)
    except HTTPException as exc:
        return {"result": f"No pude agregar la parada: {exc.detail}"}
    if result["action"] == "charge_now":
        amount = f"${int(float(result['difference'])):,}".replace(",", ".")
        return {"result": f"Parada agregada. La diferencia es {amount} y la tenés que pagar."}
    if result["action"] == "carry_owed":
        return {"result": "Parada agregada. La diferencia se suma a tu próximo viaje."}
    if result["action"] == "credit_wallet":
        return {"result": "Parada agregada. La diferencia a tu favor queda en tu billetera."}
    return {"result": "Parada agregada sin diferencia de precio."}


driver_router = APIRouter(prefix="/mobility/driver/trips", tags=["trip-stops-driver"])


@driver_router.get("/{trip_id}/stops")
def driver_trip_stops(trip_id: int, user: dict = Depends(require_driver)):
    """Paradas del viaje para el chofer asignado, en orden."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT id FROM livi_trips WHERE id = %s AND assigned_driver_user_id = %s",
            (trip_id, user["id"]),
        )
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Viaje no encontrado")
        cur.execute(
            "SELECT position, address FROM livre_trip_stops WHERE trip_id = %s ORDER BY position",
            (trip_id,),
        )
        return cur.fetchall()


def create_stop_charge_payment(charge_id: int, amount: float, passenger_label: str) -> dict:
    """Crea un link de pago en Mercado Pago para una diferencia de parada pendiente."""
    if demo.enabled():
        from app.mobility.trip_stops import mark_stop_charge_paid
        mark_stop_charge_paid(charge_id, "demo")
        app_url = os.getenv("PASSENGER_APP_URL", "").rstrip("/")
        return {"charge_id": charge_id, "amount": float(amount), "payment_url": app_url, "reference": f"{STOP_CHARGE_REFERENCE_PREFIX}{charge_id}"}
    token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="Mercado Pago todavía no está configurado")
    public_api = os.getenv("PUBLIC_API_URL", "https://livre-cloud-production.up.railway.app").rstrip("/")
    passenger_app = os.getenv("PASSENGER_APP_URL", "https://livre-pasajeros-production.up.railway.app").rstrip("/")
    reference = f"{STOP_CHARGE_REFERENCE_PREFIX}{charge_id}"
    preference = {
        "items": [{"title": "Parada adicional Livre", "quantity": 1, "currency_id": "ARS", "unit_price": float(amount)}],
        "external_reference": reference,
        "notification_url": f"{public_api}/payments/mercadopago/webhook",
        "back_urls": {"success": passenger_app, "pending": passenger_app, "failure": passenger_app},
        "auto_return": "approved",
        "metadata": {"stop_charge_id": charge_id, "passenger": passenger_label},
    }
    try:
        response = httpx.post(
            f"{MERCADOPAGO_API}/checkout/preferences",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=preference,
            timeout=20.0,
        )
        response.raise_for_status()
        provider = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Mercado Pago no pudo crear el pago") from exc
    init_point = provider.get("init_point")
    if not init_point:
        raise HTTPException(status_code=502, detail="Mercado Pago no devolvió un link de pago")
    return {"charge_id": charge_id, "amount": float(amount), "payment_url": init_point, "reference": reference}


@router.post("/{tracking_token}/stops/charges/{charge_id}/pay")
def pay_trip_stop_charge(tracking_token: str, charge_id: int):
    """Link de pago para la diferencia de una parada (≥ $50), desde el seguimiento del pasajero."""
    with get_cursor() as cur:
        cur.execute(
            """SELECT l.id, l.amount, l.user_id, l.trip_id
               FROM livre_trip_balance_ledger l
               JOIN livi_trips t ON t.id = l.trip_id
               WHERE l.id = %s AND l.kind = 'stop_charge' AND l.status = 'pending_payment'
                 AND t.tracking_token = %s
                 AND t.created_at > NOW() - (%s * INTERVAL '1 hour')""",
            (charge_id, tracking_token, PUBLIC_TRACKING_TOKEN_TTL_HOURS),
        )
        charge = cur.fetchone()
    if not charge:
        raise HTTPException(status_code=404, detail="Cobro no encontrado o ya pagado")
    return create_stop_charge_payment(charge["id"], float(charge["amount"]), str(charge["user_id"] or ""))
