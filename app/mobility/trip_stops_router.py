"""Paradas adicionales desde la app de pasajeros (por el link de seguimiento del viaje)."""

import logging
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.database import get_cursor_dep, get_cursor
from app.crm.router import _tariff_payload
from app.integrations.google_maps import GeocodingError, geocode_address, route_distance_km
from app.mobility.trip_stops import record_difference, stop_difference
from app.mobility.router import PUBLIC_TRACKING_TOKEN_TTL_HOURS

log = logging.getLogger(__name__)
router = APIRouter(prefix="/mobility/tracking", tags=["trip-stops"])

ALLOWED_STATUSES = ("searching", "pending", "assigned", "accepted", "arriving", "in_progress")


class StopCreate(BaseModel):
    address: str = Field(min_length=3, max_length=200)


def _route_km(points: list[dict]) -> float:
    total = 0.0
    for a, b in zip(points, points[1:]):
        total += float(route_distance_km(a, b))
    return total


@router.post("/{tracking_token}/stops", status_code=201)
def add_trip_stop(tracking_token: str, payload: StopCreate, cur=Depends(get_cursor_dep)):
    cur.execute(
        """SELECT id, status, whatsapp_user, service_type_id,
                  origen_latitude, origen_longitude, destino_latitude, destino_longitude
           FROM livi_trips
           WHERE tracking_token = %s
             AND created_at > NOW() - (%s * INTERVAL '1 hour')""",
        (tracking_token, PUBLIC_TRACKING_TOKEN_TTL_HOURS),
    )
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Seguimiento no encontrado")
    if trip["status"] not in ALLOWED_STATUSES:
        raise HTTPException(status_code=409, detail="El viaje ya no admite paradas")
    cur.execute(
        "SELECT address, latitude, longitude FROM livre_trip_stops WHERE trip_id = %s ORDER BY position",
        (trip["id"],),
    )
    stops = cur.fetchall()
    origin = {"latitude": trip["origen_latitude"], "longitude": trip["origen_longitude"]}
    destination = {"latitude": trip["destino_latitude"], "longitude": trip["destino_longitude"]}
    if None in origin.values() or None in destination.values():
        raise HTTPException(status_code=422, detail="El viaje no tiene coordenadas de origen o destino")
    try:
        point = geocode_address(payload.address.strip())
    except GeocodingError as exc:
        raise HTTPException(status_code=422, detail="No pudimos ubicar esa dirección exacta") from exc
    new_stop = {"latitude": point["latitude"], "longitude": point["longitude"]}

    # La parada nueva va justo antes del destino final.
    current_points = [origin] + [{"latitude": s["latitude"], "longitude": s["longitude"]} for s in stops] + [destination]
    new_points = current_points[:-1] + [new_stop, destination]
    try:
        current_km = _route_km(current_points)
        new_km = _route_km(new_points)
    except GeocodingError as exc:
        raise HTTPException(status_code=503, detail="No pudimos calcular la ruta") from exc

    with get_cursor() as db:
        tariff = _tariff_payload(db)
    price = tariff.get("premium_price_per_km")
    fixed = tariff.get("premium_fixed_cost")
    if price is None or fixed is None:
        raise HTTPException(status_code=503, detail="La tarifa todavía no está configurada")
    is_ahorro = str(trip["service_type_id"] or "") == "2"
    difference = stop_difference(
        current_km, new_km, price, fixed,
        ahorro=is_ahorro, ahorro_discount_pct=tariff.get("ahorro_discount_percentage") or 0,
    )

    position = len(stops) + 1
    cur.execute(
        """INSERT INTO livre_trip_stops (trip_id, position, address, latitude, longitude)
           VALUES (%s, %s, %s, %s, %s)""",
        (trip["id"], position, point.get("formatted_address") or payload.address.strip(),
         new_stop["latitude"], new_stop["longitude"]),
    )
    ledger = record_difference(str(trip["whatsapp_user"] or tracking_token), trip["id"], difference)
    log.info("[TRIP STOP] trip=%s position=%s km=%.2f->%.2f action=%s", trip["id"], position, current_km, new_km, ledger["action"])
    return {
        "position": position,
        "km_before": round(current_km, 2),
        "km_after": round(new_km, 2),
        "difference": str(difference),
        "action": ledger["action"],
    }
