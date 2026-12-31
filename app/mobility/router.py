"""API base para las apps Livre de pasajeros y conductores.

Este módulo es la frontera propia de Livre Cloud. No expone MAGIIS directamente.
"""

import logging
import os
import re
import secrets
import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import quote

import httpx
import json
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, Response

from app import demo
from app.core.names import display_name, first_name, passenger_label
from app.core.database import get_cursor, get_cursor_dep
from app.core.staff import require_staff
from app.core.jwt import optional_auth, require_auth, require_driver
from app.demo import enabled as demo_enabled, presence as demo_presence
from app.crm.router import _require_crm_operator
from app.core.rate_limit import client_key, gps_limiter, trip_action_limiter
from app.core.operational_events import record_trip_event
from app.integrations.google_maps import GeocodingError, geocode_address, route_distance_km, route_geometry
from app.integrations.historical_quote import FARE_SOURCE_COMMERCIAL, commercial_fare, historical_options
from app.memory.structured_ingestion import schedule_audio_transcription, schedule_conversation_message
from app.mobility.address import short_address
from app.mobility.coordinates import resolve_trip_coordinates
from app.maintenance.demo_accounts import DEMO_PHONE_DIGITS, is_demo_driver
from app.mobility.schemas import (
    CancelTripRequest,
    DriverTrip,
    DriverHistoryResponse,
    DriverShiftClosure,
    DriverShiftClosureCreate,
    DriverOperationalStatusResponse,
    DriverOperationalStatusUpdate,
    HandieMessageCreate,
    HandieIncidentRequest,
    HandieOpenRequest,
    HandieReassignRequest,
    HandieVoiceEventCreate,
    LocationUpdate,
    TraceBatch,
    PassengerTrackingTrip,
    PublicTrip,
    StatusUpdate,
    TripMessageCreate,
    TripRequest,
    TripQuoteRequest,
    TripRequestResponse,
)
from app.mobility.status import can_transition, is_terminal
from app.mobility import street_trips
from app.voice import openai_live
from app.voice.elevenlabs_trip import _save_trip, send_driver_message_to_passenger, send_tracking_message, store_route_distance


def should_send_tracking_message(previous_status: str | None, new_status: str) -> bool:
    """El link de seguimiento sale una sola vez, cuando el conductor toma el viaje (assigned).

    `arriving` se acepta como destino solo por compatibilidad con apps de conductor
    anteriores que tomaban el viaje directamente en ese estado. assigned -> arriving
    ("llegué") es otro evento y no reenvía el link.
    """
    return previous_status in {"searching", "scheduled"} and new_status in {"assigned", "arriving"}


PUBLIC_TRACKING_TOKEN_TTL_HOURS = max(1, int(os.getenv("PASSENGER_TRACKING_TOKEN_TTL_HOURS", "24")))


router = APIRouter(prefix="/mobility", tags=["mobility"])
log = logging.getLogger("uvicorn.error")
ELEVENLABS_CONVAI_SIGNED_URL = "https://api.elevenlabs.io/v1/convai/conversation/get-signed-url"
ELEVENLABS_DRIVER_AGENT_ID = os.getenv(
    "ELEVENLABS_DRIVER_AGENT_ID",
    os.getenv("ELEVENLABS_AGENT_ID", "agent_3701m0dfvnmmemptqcm2jym9wdvv"),
)


def _require_current_driver_device(cur, user: dict, device_id: str | None) -> None:
    """Require a valid JWT device bound to its own active driver session."""
    if not device_id or not user.get("id"):
        raise HTTPException(status_code=401, detail="Sesión de dispositivo inválida")
    cur.execute(
        """SELECT s.user_id, s.device_id
           FROM livre_driver_device_sessions s
           JOIN livre_driver_accounts a ON a.user_id = s.user_id
           WHERE s.user_id = %s
             AND s.device_id = %s
             AND s.active = TRUE
             AND a.active = TRUE""",
        (user["id"], device_id),
    )
    if not cur.fetchone():
        log.warning(
            "driver_location_rejected event=session_invalid driver_user_id=%s device_id=%s",
            user.get("id"),
            device_id,
        )
        raise HTTPException(status_code=401, detail="Sesión de dispositivo revocada")


def _trip_or_404(cur, trip_id: int):
    cur.execute(
        """
        SELECT id, origen, destino, status, tracking_driver_name, tracking_plate,
               tracking_vehicle_model, tracking_vehicle_color, tracking_latitude,
                              tracking_longitude, tracking_location_updated_at, fare, original_fare,
                              discount_percentage, discount_amount, final_fare, fare_source
        FROM livi_trips
        WHERE id = %s
        """,
        (trip_id,),
    )
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Viaje no encontrado")
    return trip


def _public_driver_first_name(value: str | None) -> str | None:
    return display_name(value) or None


def _passenger_first_name(value: str | None) -> str | None:
    """El conductor ve solo el primer nombre; "Pasajero web" es un texto que la app reconoce."""
    if str(value or "").strip().casefold() == "pasajero web":
        return value
    return display_name(value) or None


def _with_driver_first_name(rows) -> list[dict]:
    return [{**row, "driver_name": display_name(row.get("driver_name")) or None} for row in rows]


def _public_trip(trip) -> PublicTrip:
    return PublicTrip(
        id=trip["id"],
        origin=trip["origen"],
        destination=trip["destino"],
        status=trip["status"],
        driver_name=_public_driver_first_name(trip["tracking_driver_name"]),
        plate=trip.get("tracking_plate"),
        vehicle_model=trip.get("tracking_vehicle_model"),
        vehicle_color=trip.get("tracking_vehicle_color"),
        latitude=trip["tracking_latitude"],
        longitude=trip["tracking_longitude"],
        location_updated_at=trip["tracking_location_updated_at"],
        fare=float(trip["fare"]) if trip.get("fare") is not None else None,
        original_fare=float(trip["original_fare"]) if trip.get("original_fare") is not None else None,
        discount_percentage=float(trip["discount_percentage"]) if trip.get("discount_percentage") is not None else None,
        discount_amount=float(trip["discount_amount"]) if trip.get("discount_amount") is not None else None,
        final_fare=float(trip["final_fare"]) if trip.get("final_fare") is not None else None,
        fare_source=trip.get("fare_source"),
        scheduled_at=trip.get("scheduled_at"),
    )


def _backfill_public_vehicle_snapshot(cur, trip):
    """Completa datos públicos faltantes desde la cuenta/vehículo asignado."""
    if not trip.get("assigned_driver_user_id"):
        return trip
    if all(trip.get(key) for key in ("tracking_plate", "tracking_vehicle_model", "tracking_vehicle_color")):
        return trip
    cur.execute(
        """SELECT dv.vehicle_label AS plate,
                  NULL::text AS vehicle_model, NULL::text AS vehicle_color,
                  cv.plate AS crm_plate, cv.model AS crm_model, cv.color AS crm_color
           FROM livre_driver_accounts a
           LEFT JOIN livre_driver_vehicles dv ON dv.driver_user_id = a.user_id
           LEFT JOIN livre_crm_vehicles cv ON UPPER(cv.plate) = UPPER(dv.vehicle_label)
          WHERE a.user_id = %s AND a.active = TRUE
          ORDER BY dv.is_primary DESC NULLS LAST
          LIMIT 1""",
        (trip["assigned_driver_user_id"],),
    )
    vehicle = cur.fetchone()
    if not vehicle:
        return trip
    values = {
        "tracking_plate": trip.get("tracking_plate") or vehicle.get("plate") or vehicle.get("crm_plate"),
        "tracking_vehicle_model": trip.get("tracking_vehicle_model") or vehicle.get("vehicle_model") or vehicle.get("crm_model"),
        "tracking_vehicle_color": trip.get("tracking_vehicle_color") or vehicle.get("vehicle_color") or vehicle.get("crm_color"),
    }
    if any(values.values()):
        cur.execute(
            """UPDATE livi_trips
                  SET tracking_plate = COALESCE(tracking_plate, %s),
                      tracking_vehicle_model = COALESCE(tracking_vehicle_model, %s),
                      tracking_vehicle_color = COALESCE(tracking_vehicle_color, %s)
                WHERE id = %s""",
            (values["tracking_plate"], values["tracking_vehicle_model"], values["tracking_vehicle_color"], trip["id"]),
        )
        trip.update(values)
    return trip


@router.get("/geocode")
def geocode_for_dashboard(address: str):
    """Geocodifica una dirección usando Google y valida su altura."""
    try:
        point = geocode_address(address.strip())
    except GeocodingError as exc:
        raise HTTPException(status_code=422, detail="No pudimos ubicar esa dirección exacta") from exc
    return {
        "latitude": point["latitude"],
        "longitude": point["longitude"],
        "formatted_address": point.get("formatted_address", address.strip()),
    }


@router.get("/geocode/suggestions")
def geocode_suggestions_for_dashboard(address: str):
    from app.integrations.google_maps import geocode_suggestions
    try:
        return {"suggestions": geocode_suggestions(address)}
    except Exception as exc:
        log.warning("geocode_suggestions_error %s", type(exc).__name__)
        return {"suggestions": []}


@router.post("/quote")
def quote_trip(payload: TripQuoteRequest, request: Request):
    """Calcula el importe con la tarifa vigente sin crear un viaje."""
    trip_action_limiter.check(client_key(request, "trip-quote"))
    if _clean_extra_destinations(payload.extra_destinations):
        return compute_multi_stop_quote(payload)
    return compute_trip_quote(payload)


def _clean_extra_destinations(values: list[str] | None) -> list[str]:
    cleaned = [(value or "").strip() for value in (values or [])]
    cleaned = [value for value in cleaned if value]
    for value in cleaned:
        if len(value) < 3 or len(value) > 240:
            raise HTTPException(status_code=422, detail="Cada dirección tiene que tener entre 3 y 240 caracteres")
    return cleaned


def compute_multi_stop_quote(payload: "TripQuoteRequest") -> dict:
    """Suma la tarifa de cada tramo (origen → destino → extra 1 → …) con el mismo motor de cotización."""
    extras = _clean_extra_destinations(payload.extra_destinations)
    addresses = [payload.origin.strip(), payload.destination.strip(), *extras]
    if len({a.casefold() for a in addresses}) < len(addresses):
        raise HTTPException(status_code=422, detail="Hay direcciones repetidas en el recorrido")
    legs = [
        compute_trip_quote(TripQuoteRequest(origin=start, destination=end))
        for start, end in zip(addresses, addresses[1:])
    ]
    option_totals: dict[str, dict] = {}
    for leg in legs:
        for option in leg["options"]:
            key = str(option["service_type_id"])
            if key not in option_totals:
                option_totals[key] = {**option, "fare": 0.0}
            option_totals[key]["fare"] = round(option_totals[key]["fare"] + float(option["fare"]), 2)
    options = list(option_totals.values())
    default_id = str(legs[0]["service_type_id"])
    chosen = next((o for o in options if str(o["service_type_id"]) == default_id), options[0])
    return {
        "fare": float(chosen["fare"]),
        "currency": "ARS",
        "service_type_id": int(chosen["service_type_id"]),
        "options": options,
        "distance_km": round(sum(float(leg["distance_km"] or 0) for leg in legs), 2),
        "origin": legs[0]["origin"],
        "destination": legs[-1]["destination"],
        "locations": {"origin": legs[0]["locations"]["origin"], "destination": legs[-1]["locations"]["destination"]},
        "route": None,
        "stops": [leg["destination"] for leg in legs[:-1]],
    }


def compute_trip_quote(payload: TripQuoteRequest):
    """Cotización sin límite por IP; la usan la API y las herramientas internas de Livi."""
    origin_text = payload.origin.strip()
    destination_text = payload.destination.strip()
    distance_km = None
    try:
        # Si el pasajero usó su ubicación (GPS), se usan esas coordenadas aunque el otro punto venga escrito.
        if payload.origin_latitude is not None and payload.origin_longitude is not None:
            origin = {"latitude": payload.origin_latitude, "longitude": payload.origin_longitude, "formatted_address": origin_text}
        else:
            origin = geocode_address(origin_text)
        if payload.destination_latitude is not None and payload.destination_longitude is not None:
            destination = {"latitude": payload.destination_latitude, "longitude": payload.destination_longitude, "formatted_address": destination_text}
        else:
            destination = geocode_address(destination_text)
        # Toda dirección necesita localidad: Bahía Blanca, Cerri, Ingeniero White o Grünbein.
        locality_re = re.compile(r"bah[ií]a blanca|cerri|ingeniero white|gr[uü]nbein", re.IGNORECASE)
        for label, text, geo in (("origen", origin_text, origin), ("destino", destination_text, destination)):
            if not (locality_re.search(text or "") or locality_re.search(str(geo.get("formatted_address", "")))):
                raise HTTPException(
                    status_code=422,
                    detail=f"Falta la localidad del {label}. Pedí la calle y número, con Bahía Blanca, Cerri, Ingeniero White o Grünbein.",
                )
        distance_km = route_distance_km(origin, destination)
        options = historical_options(Decimal(str(distance_km)))
        option = next((item for item in options if str(item.get("transportTypeId")) == "2"), options[0])
        geometry = route_geometry(origin, destination)
    except GeocodingError as exc:
        raise HTTPException(status_code=422, detail="No pudimos ubicar esas direcciones") from exc
    except RuntimeError:
        if distance_km is None:
            raise HTTPException(status_code=422, detail="No pudimos ubicar esas direcciones")
        # No bloqueamos el pedido si el perfil/configuración del CRM está temporalmente inaccesible.
        fallback_profiles = [
            {"rate_id": 6243, "transportTypeId": "1", "pricePointToPoint": float(1610 * float(distance_km) + 2153.1), "routeDistance": float(distance_km)},
            {"rate_id": 6243, "transportTypeId": "2", "pricePointToPoint": float(1046.5 * float(distance_km) + 1399.3), "routeDistance": float(distance_km)},
        ]
        options = fallback_profiles
        option = options[0]
        geometry = None
    return {
        "fare": float(option["pricePointToPoint"]),
        "currency": "ARS",
        "service_type_id": int(option["transportTypeId"]),
        "options": [
            {
                "service_type_id": int(item["transportTypeId"]),
                "name": "Livre Express" if str(item["transportTypeId"]) == "1" else "Livre Ahorro",
                "payment_method": "cash" if str(item["transportTypeId"]) == "1" else "mercado_pago",
                "payment_label": "Efectivo al conductor" if str(item["transportTypeId"]) == "1" else "Mercado Pago al solicitar",
                "fare": float(item["pricePointToPoint"]),
                "currency": "ARS",
            }
            for item in options
            if str(item.get("transportTypeId")) in {"1", "2"}
        ],
        "distance_km": option["routeDistance"],
        "origin": origin.get("formatted_address") or origin_text,
        "destination": destination.get("formatted_address") or destination_text,
        "locations": {
            "origin": {"latitude": origin["latitude"], "longitude": origin["longitude"]},
            "destination": {"latitude": destination["latitude"], "longitude": destination["longitude"]},
        },
        "route": geometry,
    }


@router.post("/requests", response_model=TripRequestResponse, status_code=201)
def request_trip(payload: TripRequest, request: Request, cur=Depends(get_cursor_dep), user: dict | None = Depends(optional_auth)):
    """Creates a passenger request using the same persistence contract as WhatsApp."""
    trip_action_limiter.check(client_key(request, "trip-request"))
    if user and "driver" in (user.get("roles") or []):
        raise HTTPException(status_code=403, detail="Una cuenta de conductor no puede pedir viajes")
    origin = payload.origin.strip()
    extras = _clean_extra_destinations(payload.extra_destinations)
    # Con varias direcciones: las intermedias se guardan como paradas (en orden) y el último es el destino final.
    stop_addresses = [payload.destination.strip(), *extras[:-1]] if extras else []
    destination = extras[-1] if extras else payload.destination.strip()
    if origin.casefold() == destination.casefold():
        raise HTTPException(status_code=422, detail="El origen y el destino deben ser distintos")
    if len({a.casefold() for a in [origin, *stop_addresses, destination]}) < len(stop_addresses) + 2:
        raise HTTPException(status_code=422, detail="Hay direcciones repetidas en el recorrido")
    try:
        coordinate_values = (
            payload.origin_latitude,
            payload.origin_longitude,
            payload.destination_latitude,
            payload.destination_longitude,
        )
        if all(value is not None for value in coordinate_values) and not extras:
            coordinates = {
                "origen_latitude": payload.origin_latitude,
                "origen_longitude": payload.origin_longitude,
                "destino_latitude": payload.destination_latitude,
                "destino_longitude": payload.destination_longitude,
            }
        elif payload.origin_latitude is not None and payload.origin_longitude is not None:
            # Origen tomado del GPS del pasajero: sólo se ubica el destino escrito.
            destination_geo = geocode_address(destination)
            coordinates = {
                "origen_latitude": payload.origin_latitude,
                "origen_longitude": payload.origin_longitude,
                "destino_latitude": destination_geo["latitude"],
                "destino_longitude": destination_geo["longitude"],
            }
        else:
            coordinates = resolve_trip_coordinates(origin, destination)
        tracking_token = secrets.token_urlsafe(32)
        financials = commercial_fare(payload.fare, service_type_id=str(payload.service_type_id))
    except Exception as exc:
        log.exception("[TRIP REQUEST] Error preparando viaje")
        raise HTTPException(status_code=500, detail=f"No se pudo preparar el viaje: {type(exc).__name__}: {str(exc)[:240]}") from exc
    passenger_identity = (payload.whatsapp_user or "").strip()
    conversation_id = f"web-{tracking_token}"
    # La app de conductores crea pedidos operativos desde la web; no tiene
    # identidad WhatsApp, por lo que usamos su identificador explícito.
    if passenger_identity in {"web", "web-test"}:
        passenger_identity = (payload.passenger or "Pasajero web").strip()
    if not passenger_identity:
        log.error("[TRIP REQUEST] Intento de creación sin identificador de pasajero")
        raise HTTPException(status_code=400, detail="Identificador de pasajero es obligatorio")
    # La app de pasajeros con sesión identifica al pasajero por su teléfono:
    # no puede tener dos viajes abiertos (igual que por WhatsApp).
    # Pasajero con cuenta: se controla por su cuenta (sirve para Google, Apple o email).
    passenger_account_id = (user or {}).get("id") if (payload.source or "") == "passenger" else None
    if passenger_account_id:
        from app.voice.elevenlabs_trip import OPEN_TRIP_STATUSES
        cur.execute(
            "SELECT origen, destino, status FROM livi_trips WHERE user_id = %s AND status IN %s ORDER BY created_at DESC LIMIT 1",
            (passenger_account_id, OPEN_TRIP_STATUSES),
        )
        open_trip = cur.fetchone()
        if open_trip:
            raise HTTPException(
                status_code=409,
                detail=f"Ya tenés un viaje abierto ({open_trip['origen']} → {open_trip['destino']}). Terminálo o cancelalo antes de pedir otro.",
            )
    if (payload.source or "") == "passenger" and passenger_identity not in {"web", "web-test"}:
        from app.voice.elevenlabs_trip import _get_open_trip_for_passenger
        open_trip = _get_open_trip_for_passenger(passenger_identity, "")
        if open_trip:
            raise HTTPException(
                status_code=409,
                detail=f"Ya tenés un viaje abierto ({open_trip['origen']} → {open_trip['destino']}). Terminálo o cancelalo antes de pedir otro.",
            )

    contact_phone = "".join(ch for ch in str(payload.passenger_phone or "") if ch.isdigit() or ch == "+")
    if len("".join(ch for ch in contact_phone if ch.isdigit())) < 8:
        contact_phone = ""
    if not contact_phone and passenger_account_id:
        try:
            with get_cursor() as phone_cur:
                phone_cur.execute("SELECT phone FROM livre_passenger_phones WHERE user_id = %s LIMIT 1", (passenger_account_id,))
                row = phone_cur.fetchone()
            contact_phone = str((row or {}).get("phone") or "")
        except Exception:
            log.warning("[TRIP REQUEST] No se pudo leer el teléfono de la cuenta", exc_info=True)
    if not contact_phone and sum(ch.isdigit() for ch in passenger_identity) >= 8 and not any(ch.isalpha() for ch in passenger_identity):
        contact_phone = passenger_identity

    # Deudas chicas por paradas anteriores (< $50) se suman a este viaje.
    debt_settled = Decimal("0")
    if passenger_account_id:
        from app.mobility.trip_stops import settle_open_stop_debt
        debt_settled = settle_open_stop_debt(str(passenger_account_id), 0)
    try:
        trip_id, tracking_token = _save_trip(
            conversation_id=conversation_id,
            origen=origin,
            destino=destination,
            whatsapp_user=passenger_identity,
            whatsapp_phone=contact_phone,
            user_id=None,
            service_type_id=str(payload.service_type_id or "2"),
            fare=float(Decimal(str(payload.fare)) + debt_settled),
            original_fare=payload.fare,
            service_type_name=None,
            activity_type=payload.activity_type,
            source="web",
            # Livre Ahorro desde la app se paga antes: queda "pending" (los choferes no lo ven)
            # hasta que Mercado Pago apruebe el pago.
            status="pending" if (payload.source or "") == "passenger" and str(payload.service_type_id or "2") == "2"
            else "scheduled" if payload.scheduled_at and payload.scheduled_at > datetime.now(payload.scheduled_at.tzinfo) else "searching",
            scheduled_at=payload.scheduled_at,
            coordinates={
                "origen_latitude": coordinates["origen_latitude"],
                "origen_longitude": coordinates["origen_longitude"],
                "destino_latitude": coordinates["destino_latitude"],
                "destino_longitude": coordinates["destino_longitude"],
            },
            passenger_name=payload.passenger,
        )
    except Exception as exc:
        if passenger_account_id and debt_settled > 0:
            from app.mobility.trip_stops import revert_settled_stop_debt
            revert_settled_stop_debt(str(passenger_account_id), 0)
        log.exception("[TRIP REQUEST] Error creando viaje desde dashboard")
        raise HTTPException(status_code=500, detail=f"No se pudo registrar el viaje: {type(exc).__name__}: {str(exc)[:240]}") from exc
    if passenger_account_id and debt_settled > 0:
        from app.mobility.trip_stops import attach_stop_debt_to_trip
        attach_stop_debt_to_trip(str(passenger_account_id), trip_id)
    if stop_addresses:
        with get_cursor() as stops_cur:
            for position, address in enumerate(stop_addresses, start=1):
                stops_cur.execute(
                    "INSERT INTO livre_trip_stops (trip_id, position, address) VALUES (%s, %s, %s)",
                    (trip_id, position, address),
                )
    store_route_distance(trip_id, origin, destination, passenger_account_id)
    passenger_url = os.getenv("PASSENGER_APP_URL", "https://livre-pasajeros-production.up.railway.app")
    tracking_url = f"{passenger_url.rstrip('/')}?token={quote(tracking_token)}"
    is_scheduled = bool(payload.scheduled_at and payload.scheduled_at > datetime.now(payload.scheduled_at.tzinfo))
    return TripRequestResponse(
        trip_id=trip_id,
        tracking_token=tracking_token,
        tracking_url=tracking_url,
        status="scheduled" if is_scheduled else "searching",
        message="Viaje programado. Le buscamos conductor cuando se acerque la hora." if is_scheduled
        else "Pedido recibido y enviado a los conductores Livre disponibles.",
        fare=float(financials["final_fare"]),
    )


@router.get("/trips/{trip_id}", response_model=PublicTrip)
def get_trip(trip_id: int, cur=Depends(get_cursor_dep), user: dict = Depends(require_staff)):
    """Consulta operativa autenticada para el front de Livre."""
    return _public_trip(_trip_or_404(cur, trip_id))


@router.post("/trips/{trip_id}/status", response_model=PublicTrip)
def update_trip_status(
    trip_id: int,
    payload: StatusUpdate,
    request: Request,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Actualiza el estado desde el circuito autenticado de conductor/operación."""
    trip_action_limiter.check(client_key(request, "trip-status"))
    trip = _driver_trip_or_404(cur, trip_id, user)
    if not can_transition(trip["status"], payload.status):
        raise HTTPException(
            status_code=409,
            detail=f"Transición de viaje inválida: {trip['status']} -> {payload.status}",
        )
    if payload.status == "completed" and trip.get("source") == street_trips.SOURCE:
        street_trips.close_street_trip(cur, trip_id, user["id"])
    cur.execute(
        """
        UPDATE livi_trips
        SET status = %s, updated_at = NOW()
        WHERE id = %s AND assigned_driver_user_id = %s
        RETURNING id, origen, destino, status, tracking_driver_name, tracking_plate,
                  tracking_vehicle_model, tracking_vehicle_color, tracking_latitude,
                                 tracking_longitude, tracking_location_updated_at, fare, original_fare,
                                 discount_percentage, discount_amount, final_fare, fare_source
        """,
        (payload.status, trip_id, user["id"]),
    )
    updated = cur.fetchone()
    record_trip_event(
        cur, trip_id=trip_id, actor_user_id=user["id"], actor_role="driver",
        event_type="status_changed", previous_status=trip["status"],
        new_status=payload.status,
    )
    return _public_trip(updated)


@router.post("/trips/{trip_id}/location", response_model=PublicTrip)
def update_trip_location(
    trip_id: int,
    payload: LocationUpdate,
    request: Request,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Guarda la última ubicación del conductor sin llamar al proveedor externo."""
    gps_limiter.check(client_key(request, f"gps:{user.get('id', 'unknown')}"))
    _driver_trip_or_404(cur, trip_id, user)
    cur.execute(
        """
        UPDATE livi_trips
        SET tracking_latitude = %s,
            tracking_longitude = %s,
            tracking_location_updated_at = NOW(),
            tracking_location_visible_at = NOW() + INTERVAL '15 seconds',
            updated_at = NOW()
        WHERE id = %s
          AND assigned_driver_user_id = %s
          AND status IN ('assigned', 'arriving', 'in_progress')
        RETURNING id, origen, destino, status, tracking_driver_name, tracking_plate,
                  tracking_vehicle_model, tracking_vehicle_color, tracking_latitude,
                                 tracking_longitude, tracking_location_updated_at, fare, original_fare,
                                 discount_percentage, discount_amount, final_fare, fare_source
        """,
        (payload.latitude, payload.longitude, trip_id, user["id"]),
    )
    updated = cur.fetchone()
    if not updated:
        raise HTTPException(status_code=409, detail="El viaje no está activo para este conductor")
    return _public_trip(updated)


@router.get("/tracking/{tracking_token}", response_model=PassengerTrackingTrip)
def public_tracking(tracking_token: str, cur=Depends(get_cursor_dep)):
    """Vista pública mínima para el pasajero; solo acepta el token privado del viaje."""
    cur.execute(
        """
        SELECT id, origen, destino, status, created_at, assigned_driver_user_id,
               conflict_reason,
               tracking_driver_name, tracking_plate, tracking_vehicle_model,
               tracking_vehicle_color, tracking_latitude,
               tracking_longitude, tracking_location_updated_at, scheduled_at, fare, original_fare,
               discount_percentage, discount_amount, final_fare, fare_source,
               EXISTS (
                   SELECT 1 FROM livre_trip_audit_events e
                   WHERE e.trip_id = livi_trips.id
                     AND e.event_type = 'trip_reassigned_by_driver'
               ) AND livi_trips.status IN ('searching', 'scheduled') AS driver_reassignment_pending
        FROM livi_trips
        WHERE tracking_token = %s
          AND created_at > NOW() - (%s * INTERVAL '1 hour')
        """,
        (tracking_token, PUBLIC_TRACKING_TOKEN_TTL_HOURS),
    )
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Seguimiento no encontrado")
    trip = _backfill_public_vehicle_snapshot(cur, trip)
    public_trip = _public_trip(trip)
    data = public_trip.model_dump()
    data["driver_name"] = _public_driver_first_name(public_trip.driver_name)
    return PassengerTrackingTrip(
        **data,
        driver_reassignment_pending=bool(trip.get("driver_reassignment_pending", False)),
        cancellation_reason=trip.get("conflict_reason"),
    )


@router.post("/admin/force-cancel/{trip_id}")
def force_cancel_trip(
    trip_id: int,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(_require_crm_operator),
):
    cur.execute(
        """SELECT id, status FROM livi_trips WHERE id = %s FOR UPDATE""",
        (trip_id,),
    )
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Viaje no encontrado")
    if trip["status"] in {"completed", "cancelled"}:
        return {"status": trip["status"], "trip_id": trip_id}
    cur.execute("UPDATE livi_trips SET status = 'cancelled', conflict_reason = 'manual_admin_cleanup', updated_at = NOW() WHERE id = %s", (trip_id,))
    record_trip_event(
        cur, trip_id=trip_id, actor_user_id=user.get("id"), actor_role="crm",
        event_type="admin_cancelled", previous_status=trip["status"],
        new_status="cancelled", metadata={"reason": "manual_admin_cleanup"},
    )
    return {"status": "cancelled", "trip_id": trip_id}

@router.post("/tracking/{tracking_token}/cancel")
def passenger_cancel_tracking(
    tracking_token: str,
    payload: CancelTripRequest,
    cur=Depends(get_cursor_dep),
):
    """Cancela un pedido sólo mientras todavía no fue tomado por un conductor."""
    cancel_reason = str(payload.reason or "").strip()[:500] or "Motivo no informado"
    cur.execute(
        """SELECT assigned_driver_user_id FROM livi_trips
           WHERE tracking_token = %s AND created_at > NOW() - (%s * INTERVAL '1 hour')
           LIMIT 1""",
        (tracking_token, PUBLIC_TRACKING_TOKEN_TTL_HOURS),
    )
    previous_assignment = cur.fetchone()
    cur.execute(
        """UPDATE livi_trips
              SET status = 'cancelled', conflict_reason = COALESCE(conflict_reason, %s), updated_at = NOW()
            WHERE tracking_token = %s
              AND created_at > NOW() - (%s * INTERVAL '1 hour')
              AND status IN ('pending', 'searching', 'scheduled', 'assigned', 'arriving', 'waiting', 'in_progress')
            RETURNING id, status, assigned_driver_user_id""",
        (f"cancelled_by_passenger: {cancel_reason}", tracking_token, PUBLIC_TRACKING_TOKEN_TTL_HOURS),
    )
    cancelled = cur.fetchone()
    if cancelled:
        if previous_assignment and previous_assignment.get("assigned_driver_user_id"):
            cur.execute("""INSERT INTO livre_trip_audit_events
                (trip_id, actor_user_id, actor_role, event_type, new_status, event_key, metadata)
                VALUES (%s, %s, 'passenger', 'passenger_cancelled', 'cancelled', %s, %s::jsonb)
                ON CONFLICT (event_key) DO NOTHING""", (
                    cancelled["id"], previous_assignment["assigned_driver_user_id"],
                    f"passenger_cancelled:{cancelled['id']}",
                    json.dumps({"assigned_driver_user_id": previous_assignment["assigned_driver_user_id"], "reason": cancel_reason}),
                ))
        return {"trip_id": cancelled["id"], "status": cancelled["status"]}
    cur.execute("SELECT status FROM livi_trips WHERE tracking_token = %s", (tracking_token,))
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Seguimiento no encontrado")
    if trip["status"] in {"assigned", "arriving", "in_progress"}:
        raise HTTPException(status_code=409, detail="El conductor ya tomó el viaje; ya no se puede cancelar")
    raise HTTPException(status_code=409, detail="El viaje ya no permite cancelaciones")


@router.get("/tracking/{tracking_token}/route")
def public_tracking_route(
    tracking_token: str,
    phase: str = Query("pickup", pattern="^(pickup|trip)$"),
    cur=Depends(get_cursor_dep),
):
    """Trazado vial público del viaje; autoriza exclusivamente el token privado."""
    cur.execute(
        """SELECT t.id, t.origen, t.destino, t.status,
                  t.origen_latitude, t.origen_longitude,
                  t.destino_latitude, t.destino_longitude,
                  COALESCE(t.tracking_latitude, a.current_latitude) AS current_latitude,
                  COALESCE(t.tracking_longitude, a.current_longitude) AS current_longitude
           FROM livi_trips t
           LEFT JOIN livre_driver_accounts a ON a.user_id = t.assigned_driver_user_id
           WHERE t.tracking_token = %s
             AND t.created_at > NOW() - (%s * INTERVAL '1 hour')""",
        (tracking_token, PUBLIC_TRACKING_TOKEN_TTL_HOURS),
    )
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Seguimiento no encontrado")
    if trip["status"] not in {"assigned", "arriving", "in_progress"}:
        raise HTTPException(status_code=409, detail="El viaje todavía no tiene una ruta activa")

    if phase == "pickup":
        origin = {"latitude": trip["current_latitude"], "longitude": trip["current_longitude"]}
        destination = {"latitude": trip["origen_latitude"], "longitude": trip["origen_longitude"]}
        address_fallbacks = (None, trip["origen"])
    else:
        origin = {"latitude": trip["origen_latitude"], "longitude": trip["origen_longitude"]}
        destination = {"latitude": trip["destino_latitude"], "longitude": trip["destino_longitude"]}
        address_fallbacks = (trip["origen"], trip["destino"])

    points = [origin, destination]
    for index, point in enumerate(points):
        if any(value is None for value in point.values()):
            address = address_fallbacks[index]
            if not address:
                raise HTTPException(status_code=409, detail="La ruta todavía no tiene coordenadas suficientes")
            try:
                points[index] = geocode_address(address)
            except GeocodingError as exc:
                raise HTTPException(status_code=409, detail="No se pudo ubicar una dirección del viaje") from exc
    try:
        route = route_geometry(*points)
    except GeocodingError as exc:
        raise HTTPException(status_code=502, detail="No se pudo calcular la ruta vial") from exc
    return {"trip_id": trip["id"], "phase": phase, **route}


@router.get("/tracking/{tracking_token}/messages")
def public_trip_messages(tracking_token: str, cur=Depends(get_cursor_dep)):
    """Mensajería del pasajero, aislada del canal interno de base."""
    cur.execute(
        """SELECT id FROM livi_trips
           WHERE tracking_token = %s
             AND created_at > NOW() - (%s * INTERVAL '1 hour')""",
        (tracking_token, PUBLIC_TRACKING_TOKEN_TTL_HOURS),
    )
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Seguimiento no encontrado")
    cur.execute(
        """SELECT id, trip_id, channel, sender_role, sender_id, body, created_at
           FROM livre_trip_messages
           WHERE trip_id = %s AND channel = 'passenger_chat'
           ORDER BY created_at ASC LIMIT 100""",
        (trip["id"],),
    )
    return cur.fetchall()


@router.post("/tracking/{tracking_token}/messages", status_code=201)
def public_send_trip_message(
    tracking_token: str,
    payload: TripMessageCreate,
    cur=Depends(get_cursor_dep),
):
    cur.execute(
        """SELECT id FROM livi_trips
           WHERE tracking_token = %s
             AND created_at > NOW() - (%s * INTERVAL '1 hour')""",
        (tracking_token, PUBLIC_TRACKING_TOKEN_TTL_HOURS),
    )
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Seguimiento no encontrado")
    cur.execute(
        """INSERT INTO livre_trip_messages
           (trip_id, channel, sender_role, sender_id, body, client_message_id)
           VALUES (%s, 'passenger_chat', 'passenger', NULL, %s, %s)
           ON CONFLICT DO NOTHING
           RETURNING id, trip_id, channel, sender_role, sender_id, body, created_at""",
        (trip["id"], payload.body.strip(), payload.client_message_id),
    )
    message = cur.fetchone()
    inserted = message is not None
    if message is None and payload.client_message_id:
        cur.execute(
            """SELECT id, trip_id, channel, sender_role, sender_id, body, created_at
               FROM livre_trip_messages
               WHERE trip_id = %s AND channel = 'passenger_chat' AND client_message_id = %s""",
            (trip["id"], payload.client_message_id),
        )
        message = cur.fetchone()
    if message is None:
        raise HTTPException(status_code=409, detail="No se pudo registrar el mensaje")
    if inserted:
        schedule_conversation_message(message["id"], message["trip_id"], message["channel"], message["sender_role"], message["body"], message["created_at"])
    return message


@router.get("/crm/passenger-messages")
def crm_passenger_messages(cur=Depends(get_cursor_dep), user: dict = Depends(_require_crm_operator)):
    """Bandeja de solo lectura del chat del pasajero para el CRM."""
    cur.execute(
        """SELECT m.id, m.trip_id, m.channel, m.sender_role, m.sender_id, m.body, m.created_at,
                  t.origen, t.destino, t.status AS trip_status, t.whatsapp_user AS passenger_key,
                  t.passenger_name, t.source, t.tracking_driver_name AS driver_name
           FROM livre_trip_messages m
           JOIN livi_trips t ON t.id = m.trip_id
           WHERE m.channel = 'passenger_chat'
           ORDER BY m.created_at DESC LIMIT 200"""
    )
    return [{**row, "passengerFirstName": passenger_label(row)} for row in _with_driver_first_name(cur.fetchall())]


def _driver_trip_or_404(cur, trip_id: int, user: dict, include_terminal: bool = False):
    """Returns a trip assigned to the authenticated driver."""
    terminal_statuses = ", 'completed', 'cancelled', 'conflict'" if include_terminal else ""
    cur.execute(
        f"""
        SELECT t.id, t.origen, t.destino, t.status, t.created_at, t.scheduled_at,
               t.tracking_driver_name, t.tracking_plate,
               t.tracking_vehicle_model, t.tracking_vehicle_color,
               t.origen_latitude, t.origen_longitude, t.destino_latitude, t.destino_longitude,
               t.route_distance_km,
               t.tracking_latitude, t.tracking_longitude,
               t.tracking_location_updated_at,
               COALESCE(t.service_type_id, NULL)::integer AS service_type_id,
               COALESCE(t.service_type_name, CASE t.service_type_id
                   WHEN '1' THEN 'Express'
                   WHEN '2' THEN 'Ahorro'
                   ELSE NULL
               END) AS service_type_name,
               t.fare AS fare,
               t.original_fare, t.discount_percentage, t.discount_amount,
               t.final_fare, t.fare_source, t.whatsapp_user, t.source,
               -- El nombre del viaje manda: es quien espera el auto. El contacto dueño del
               -- teléfono (contact_name) puede ser otra persona que pidió el viaje.
               COALESCE(
                   CASE WHEN LOWER(TRIM(COALESCE(t.passenger_name, ''))) NOT IN ('', 'pasajero', 'pasajero web', 'pasajero de prueba')
                        THEN TRIM(t.passenger_name) END,
                   NULLIF(TRIM(CONCAT_WS(' ', NULLIF(passenger.first_name, ''), NULLIF(passenger.last_name, '-'))), ''),
                   t.whatsapp_user
               ) AS passenger_name,
               NULLIF(TRIM(CONCAT_WS(' ', passenger.first_name, NULLIF(passenger.last_name, '-'))), '') AS contact_name,
               COALESCE(
                   CASE WHEN length(regexp_replace(COALESCE(t.whatsapp_phone, ''), '[^0-9]', '', 'g')) >= 8 THEN t.whatsapp_phone END,
                   NULLIF(TRIM(passenger.phone), ''), t.whatsapp_phone
               ) AS whatsapp_phone
        FROM livi_trips t
        LEFT JOIN LATERAL (
            SELECT p.first_name, p.last_name, p.phone
            FROM livre_crm_passengers p
            WHERE regexp_replace(COALESCE(p.whatsapp_user, p.phone, ''), '[^0-9]', '', 'g') <> ''
              AND regexp_replace(COALESCE(p.whatsapp_user, p.phone, ''), '[^0-9]', '', 'g') =
                  regexp_replace(COALESCE(t.whatsapp_user, t.whatsapp_phone, ''), '[^0-9]', '', 'g')
            ORDER BY p.updated_at DESC NULLS LAST, p.id DESC
            LIMIT 1
        ) passenger ON TRUE
        JOIN livre_driver_accounts a ON a.user_id = t.assigned_driver_user_id
        WHERE t.id = %s AND a.user_id = %s AND a.active = TRUE
          AND t.status IN ('assigned', 'arriving', 'in_progress'{terminal_statuses})
        """,
        (trip_id, user["id"]),
    )
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Viaje no asignado a este conductor")
    return trip


def _driver_fare(trip) -> float | None:
    """Lo que ve el chofer: el mismo precio que paga el pasajero, sin descontar comisión."""
    gross = trip.get("original_fare") if trip.get("original_fare") is not None else trip.get("fare")
    if gross is None:
        gross = trip.get("final_fare")
    return float(gross) if gross is not None else None


def _requested_by(trip) -> str | None:
    """Primer nombre de quien pidió el viaje, solo si es otra persona que quien espera."""
    contact = first_name(trip.get("contact_name"))
    passenger = display_name(trip.get("passenger_name"))
    if not contact or not passenger or contact.casefold() == passenger.casefold():
        return None
    return contact


def _driver_trip(trip) -> DriverTrip:
    return DriverTrip(
        id=trip["id"],
        origin=trip["origen"],
        destination=trip["destino"],
        status=trip["status"],
        created_at=trip["created_at"],
        driver_name=_public_driver_first_name(trip["tracking_driver_name"]),
        plate=trip["tracking_plate"],
        vehicle_model=trip["tracking_vehicle_model"],
        vehicle_color=trip["tracking_vehicle_color"],
        latitude=trip["tracking_latitude"],
        longitude=trip["tracking_longitude"],
        location_updated_at=trip["tracking_location_updated_at"],
        origin_latitude=trip.get("origen_latitude"),
        route_distance_km=trip.get("route_distance_km"),
        origin_longitude=trip.get("origen_longitude"),
        destination_latitude=trip.get("destino_latitude"),
        destination_longitude=trip.get("destino_longitude"),
        service_type_id=trip["service_type_id"],
        service_type_name=trip["service_type_name"],
        fare=(
            float(trip["original_fare"])
            if trip["original_fare"] is not None
            else (float(trip["fare"]) if trip["fare"] is not None else None)
        ),
        driver_fare=_driver_fare(trip),
        original_fare=float(trip["original_fare"]) if trip["original_fare"] is not None else None,
        discount_percentage=(
            float(trip["discount_percentage"])
            if trip["discount_percentage"] is not None
            else None
        ),
        discount_amount=(
            float(trip["discount_amount"])
            if trip["discount_amount"] is not None
            else None
        ),
        final_fare=float(trip["final_fare"]) if trip["final_fare"] is not None else None,
        fare_source=trip["fare_source"],
        scheduled_at=trip.get("scheduled_at"),
        passenger_name=_passenger_first_name(trip.get("passenger_name")),
        passenger_phone=trip.get("whatsapp_phone"),
        requested_by_name=_requested_by(trip),
        is_street=trip.get("source") == street_trips.SOURCE,
        meter=trip.get("meter"),
    )


_LOCAL_TZ = ZoneInfo("America/Argentina/Buenos_Aires")


def _history_bounds(date_from: date, date_to: date) -> tuple[datetime, datetime]:
    if date_to < date_from:
        raise HTTPException(status_code=422, detail="date_to no puede ser anterior a date_from")
    if (date_to - date_from).days > 366:
        raise HTTPException(status_code=422, detail="El período máximo es de 366 días")
    return (
        # El día es el de Argentina: sin la zona, lo de después de las 21 caía en el día siguiente.
        datetime.combine(date_from, datetime.min.time(), tzinfo=_LOCAL_TZ),
        datetime.combine(date_to + timedelta(days=1), datetime.min.time(), tzinfo=_LOCAL_TZ),
    )


# Cuántos viajes de la calle entran en cada cierre: mismo período que cuenta _history_response.
CLOSURE_STREET_TRIPS_SQL = """(SELECT count(*) FROM livi_trips t WHERE t.assigned_driver_user_id::text = livre_driver_shift_closures.driver_user_id::text
                      AND t.source = 'street' AND t.status = 'completed'
                      AND COALESCE(t.updated_at, t.created_at) >= livre_driver_shift_closures.closure_date::timestamp AT TIME ZONE 'America/Argentina/Buenos_Aires'
                      AND COALESCE(t.updated_at, t.created_at) < (livre_driver_shift_closures.closure_date + 1)::timestamp AT TIME ZONE 'America/Argentina/Buenos_Aires')::int AS street_trips"""


def _history_response(cur, user_id: str, date_from: date, date_to: date) -> dict:
    start, end = _history_bounds(date_from, date_to)
    cur.execute(
        """
        SELECT t.id, t.origen, t.destino, t.status,
               COALESCE(t.updated_at, t.created_at) AS completed_at,
               t.fare AS fare,
               t.service_type_id,
               t.original_fare, t.discount_percentage, t.discount_amount,
               t.final_fare,
               CASE WHEN t.final_fare IS NOT NULL THEN 'commercial' ELSE t.fare_source END AS fare_source,
               NULLIF(t.passenger_name, '') AS passenger_name,
               t.origen_latitude, t.origen_longitude, t.destino_latitude, t.destino_longitude,
               t.route_distance_km, t.source
        FROM livi_trips t
        WHERE t.assigned_driver_user_id = %s
          AND t.status = 'completed'
          AND COALESCE(t.updated_at, t.created_at) >= %s
          AND COALESCE(t.updated_at, t.created_at) < %s
        ORDER BY COALESCE(t.updated_at, t.created_at) DESC, t.id DESC
        """,
        (user_id, start, end),
    )
    items = cur.fetchall()
    gross_values = [
        row["original_fare"] if row["original_fare"] is not None else row["fare"]
        for row in items
    ]
    street = [value for row, value in zip(items, gross_values) if row.get("source") == street_trips.SOURCE]
    total_revenue = sum((value for value in gross_values if value is not None), Decimal("0"))
    driver_values = [_driver_fare(row) for row in items]
    driver_values_decimal = [Decimal(str(value)) for value in driver_values if value is not None]
    driver_revenue = (
        sum(driver_values_decimal, Decimal("0"))
        if items and len(driver_values_decimal) == len(items)
        else None
    )
    commission = total_revenue - driver_revenue if driver_revenue is not None else None
    return {
        "total": len(items),
        "total_revenue": total_revenue,
        "driver_revenue": driver_revenue,
        "commission": commission,
        "street_trips": len(street),
        "street_revenue": sum((value for value in street if value is not None), Decimal("0")),
        "items": [
            {
                "id": row["id"], "origin": short_address(row["origen"]), "destination": short_address(row["destino"]),
                "status": row["status"], "completed_at": row["completed_at"],
                "fare": row["fare"], "driver_fare": _driver_fare(row),
                "service_type_id": row["service_type_id"],
                "original_fare": row["original_fare"],
                "discount_percentage": row["discount_percentage"],
                "discount_amount": row["discount_amount"],
                "final_fare": row["final_fare"], "fare_source": row["fare_source"],
                "passenger_name": _passenger_first_name(row.get("passenger_name")),
                "origen_latitude": row.get("origen_latitude"), "origen_longitude": row.get("origen_longitude"),
                "destino_latitude": row.get("destino_latitude"), "destino_longitude": row.get("destino_longitude"),
                "route_distance_km": row.get("route_distance_km"),
                "is_street": row.get("source") == street_trips.SOURCE,
            }
            for row in items
        ],
    }


@router.get("/driver/history", response_model=DriverHistoryResponse)
def driver_history(
    date_from: date = Query(...),
    date_to: date = Query(...),
    cur=Depends(get_cursor_dep), user: dict = Depends(require_driver),
):
    return _history_response(cur, user["id"], date_from, date_to)


@router.get("/driver/shift-closures", response_model=list[DriverShiftClosure])
def driver_shift_closures(cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    cur.execute(
        f"""SELECT id, closure_date, trip_count, total_revenue, driver_revenue,
                  commission, created_at, {CLOSURE_STREET_TRIPS_SQL}
           FROM livre_driver_shift_closures
           WHERE driver_user_id = %s
           ORDER BY closure_date DESC, id DESC
           LIMIT 100""",
        (user["id"],),
    )
    return cur.fetchall()


@router.post("/driver/shift-closures", response_model=DriverShiftClosure, status_code=201)
def create_driver_shift_closure(
    payload: DriverShiftClosureCreate,
    cur=Depends(get_cursor_dep), user: dict = Depends(require_driver),
):
    history = _history_response(cur, user["id"], payload.closure_date, payload.closure_date)
    cur.execute(
        """INSERT INTO livre_driver_shift_closures
               (driver_user_id, closure_date, trip_count, total_revenue, driver_revenue, commission)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (driver_user_id, closure_date) DO NOTHING
           RETURNING id, closure_date, trip_count, total_revenue, driver_revenue, commission, created_at""",
        (user["id"], payload.closure_date, history["total"], history["total_revenue"],
         history["driver_revenue"], history["commission"]),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=409, detail="Este turno ya está cerrado")
    return {**row, "street_trips": history["street_trips"]}


def _pdf_text(value: object) -> bytes:
    """Encode a short line using PDF's built-in WinAnsi font safely."""
    text = str(value).encode("cp1252", errors="replace")
    return b"(" + text.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") + b")"


def _daily_closure_pdf(row: dict) -> bytes:
    lines = [
        "LIVRE - RESUMEN DIARIO",
        f"Fecha: {row['closure_date']}",
        f"Viajes: {row['trip_count']}",
        f"De ellos, viajes de la calle: {row.get('street_trips') or 0}",
        f"Total facturado: {row['total_revenue']}",
        f"Importe del conductor: {row['driver_revenue']}",
        f"Comisiones: {row['commission']}",
    ]
    commands = [b"BT", b"/F1 16 Tf", b"50 740 Td"]
    for index, line in enumerate(lines):
        if index:
            commands.append(b"0 -28 Td")
        commands.extend([_pdf_text(line), b"Tj"])
    commands.append(b"ET")
    content = b" ".join(commands) + b"\n"
    objects = [
        b"<</Type /Catalog /Pages 2 0 R>>",
        b"<</Type /Pages /Count 1 /Kids [3 0 R]>>",
        b"<</Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R>>",
        b"<</Length " + str(len(content)).encode() + b">>\nstream\n" + content + b"endstream",
        b"<</Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding>>",
    ]
    pdf = bytearray(b"%PDF-1.4\n%Livre\n")
    offsets = [0]
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    pdf.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(
        f"trailer\n<</Size {len(objects) + 1} /Root 1 0 R>>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(pdf)


@router.get("/driver/shift-closures/{closure_id}/pdf")
def driver_shift_closure_pdf(
    closure_id: str, cur=Depends(get_cursor_dep), user: dict = Depends(require_driver),
):
    cur.execute(
        f"""SELECT id, closure_date, trip_count, total_revenue, driver_revenue, commission,
                  {CLOSURE_STREET_TRIPS_SQL}
           FROM livre_driver_shift_closures
           WHERE id = %s AND driver_user_id = %s""",
        (closure_id, user["id"]),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Cierre no encontrado")
    pdf = _daily_closure_pdf(row)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="livre-cierre-{closure_id}.pdf"'},
    )


@router.get("/driver/operational-status", response_model=DriverOperationalStatusResponse)
def get_driver_operational_status(
    cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)
):
    if demo_enabled():
        demo_presence.seen(cur, user["id"])
    cur.execute(
        """SELECT operational_status
           FROM livre_driver_accounts
           WHERE user_id = %s AND active = TRUE""",
        (user["id"],),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=403, detail="Cuenta de conductor no habilitada")
    return {"status": row["operational_status"]}


@router.put("/driver/operational-status", response_model=DriverOperationalStatusResponse)
def update_driver_operational_status(
    payload: DriverOperationalStatusUpdate,
    cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)
):
    cur.execute(
        """UPDATE livre_driver_accounts
           SET operational_status = %s, updated_at = NOW()
           WHERE user_id = %s AND active = TRUE
           RETURNING operational_status""",
        (payload.status, user["id"]),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=403, detail="Cuenta de conductor no habilitada")
    return {"status": row["operational_status"]}


@router.get("/driver/trips", response_model=list[DriverTrip])
def driver_trips(cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    """Lists open trips available to this conductor and trips already assigned to them."""
    if demo_enabled():
        demo_presence.seen(cur, user["id"])
    # Un viaje que agotó la ventana de búsqueda pasa a Perdidas sólo cuando
    # tampoco existe ningún conductor disponible en toda la flota.
    scheduled_lead_minutes = max(30, int(os.getenv("SCHEDULED_TRIP_LEAD_MINUTES", "40")))
    timeout_minutes = max(1, int(os.getenv("TRIP_SEARCH_TIMEOUT_MINUTES", "10")))
    cur.execute(
        """
        UPDATE livi_trips
           SET status = 'searching', updated_at = NOW()
         WHERE status = 'scheduled'
           AND scheduled_at IS NOT NULL
           AND scheduled_at <= NOW() + (%s || ' minutes')::interval
        """,
        (str(scheduled_lead_minutes),),
    )
    cur.execute(
        """
        UPDATE livi_trips
           SET status = 'lost', updated_at = NOW()
         WHERE status IN ('pending', 'searching')
           AND assigned_driver_user_id IS NULL
           AND created_at < NOW() - (%s || ' minutes')::interval
           AND NOT EXISTS (
               SELECT 1 FROM livre_driver_accounts
                WHERE active = TRUE
           )
        """,
        (str(timeout_minutes),),
    )
    cur.execute(
        """
        SELECT t.id, t.origen, t.destino, t.status, t.created_at, t.scheduled_at,
               t.tracking_driver_name, t.tracking_plate,
               t.tracking_vehicle_model, t.tracking_vehicle_color,
               t.tracking_latitude, t.tracking_longitude,
               t.tracking_location_updated_at,
               COALESCE(t.service_type_id, NULL)::integer AS service_type_id,
               COALESCE(t.service_type_name, CASE t.service_type_id
                   WHEN '1' THEN 'Express'
                   WHEN '2' THEN 'Ahorro'
                   ELSE NULL
               END) AS service_type_name,
               t.fare AS fare,
               t.original_fare, t.discount_percentage, t.discount_amount,
               t.final_fare, t.fare_source, t.whatsapp_user, t.route_distance_km, t.source,
               -- El nombre del viaje manda: es quien espera el auto. El contacto dueño del
               -- teléfono (contact_name) puede ser otra persona que pidió el viaje.
               COALESCE(
                   CASE WHEN LOWER(TRIM(COALESCE(t.passenger_name, ''))) NOT IN ('', 'pasajero', 'pasajero web', 'pasajero de prueba')
                        THEN TRIM(t.passenger_name) END,
                   NULLIF(TRIM(CONCAT_WS(' ', NULLIF(passenger.first_name, ''), NULLIF(passenger.last_name, '-'))), ''),
                   t.whatsapp_user
               ) AS passenger_name,
               NULLIF(TRIM(CONCAT_WS(' ', passenger.first_name, NULLIF(passenger.last_name, '-'))), '') AS contact_name,
               COALESCE(
                   CASE WHEN length(regexp_replace(COALESCE(t.whatsapp_phone, ''), '[^0-9]', '', 'g')) >= 8 THEN t.whatsapp_phone END,
                   NULLIF(TRIM(passenger.phone), ''), t.whatsapp_phone
               ) AS whatsapp_phone
        FROM livi_trips t
        LEFT JOIN LATERAL (
            SELECT p.first_name, p.last_name, p.phone
            FROM livre_crm_passengers p
            WHERE regexp_replace(COALESCE(p.whatsapp_user, p.phone, ''), '[^0-9]', '', 'g') <> ''
              AND regexp_replace(COALESCE(p.whatsapp_user, p.phone, ''), '[^0-9]', '', 'g') =
                  regexp_replace(COALESCE(t.whatsapp_user, t.whatsapp_phone, ''), '[^0-9]', '', 'g')
            ORDER BY p.updated_at DESC NULLS LAST, p.id DESC
            LIMIT 1
        ) passenger ON TRUE
        WHERE (
            (
                EXISTS (
                    SELECT 1 FROM livre_driver_accounts active_driver
                    WHERE active_driver.user_id = %s
                      AND active_driver.active = TRUE
                      AND active_driver.operational_status <> 'out_of_service'
                )
                AND t.status IN ('scheduled', 'searching')
                AND t.assigned_driver_user_id IS NULL
                AND (
                    (t.status = 'scheduled' AND t.scheduled_at IS NOT NULL AND t.scheduled_at <= NOW() + (%s || ' minutes')::interval)
                    OR t.status = 'searching'
                )
                -- Viajes de la demo (teléfono de demo): solo para el chofer Demo, y viceversa.
                AND ((regexp_replace(COALESCE(t.whatsapp_phone, ''), '[^0-9]', '', 'g') = %s) = %s)
                AND NOT EXISTS (
                    SELECT 1 FROM livre_trip_driver_exclusions excluded
                    WHERE excluded.trip_id = t.id
                      AND excluded.driver_user_id = %s
                )
                -- Un conductor con un viaje en curso no recibe ofertas nuevas.
                AND NOT EXISTS (
                    SELECT 1 FROM livi_trips busy
                    WHERE busy.assigned_driver_user_id = %s
                      AND (
                          busy.status IN ('arriving', 'in_progress')
                          OR (busy.status = 'assigned' AND busy.scheduled_at IS NULL)
                      )
                )
            )
            OR (
                t.assigned_driver_user_id = %s
                AND t.status IN ('assigned', 'arriving', 'in_progress')
            )
            OR (
                t.assigned_driver_user_id = %s
                AND t.status = 'cancelled'
                AND t.updated_at >= NOW() - INTERVAL '2 minutes'
            )
        )
        ORDER BY t.created_at DESC
        """,
        (user["id"], str(scheduled_lead_minutes), DEMO_PHONE_DIGITS, is_demo_driver(user["id"]), user["id"], user["id"], user["id"], user["id"]),
    )
    rows = [dict(row) for row in cur.fetchall()]
    # Viajes viejos sin coordenadas: se geocodifican una vez y se guardan.
    for row in rows:
        if row.get("source") == street_trips.SOURCE:
            if row["status"] == "in_progress":
                row["meter"] = street_trips.meter(cur, row["id"])
            continue
        if row.get("origen_latitude") is not None and row.get("destino_latitude") is not None:
            continue
        try:
            if row.get("origen_latitude") is None:
                o = geocode_address(row["origen"])
                row["origen_latitude"], row["origen_longitude"] = o["latitude"], o["longitude"]
            if row.get("destino_latitude") is None:
                d = geocode_address(row["destino"])
                row["destino_latitude"], row["destino_longitude"] = d["latitude"], d["longitude"]
            cur.execute(
                """UPDATE livi_trips SET origen_latitude = %s, origen_longitude = %s,
                       destino_latitude = %s, destino_longitude = %s WHERE id = %s""",
                (row["origen_latitude"], row["origen_longitude"], row["destino_latitude"], row["destino_longitude"], row["id"]),
            )
        except Exception:
            continue
    # Distancia por calle: si el viaje no la tiene (viajes anteriores), se calcula y se guarda.
    for row in rows[:10]:
        if row.get("route_distance_km") is not None or row.get("source") == street_trips.SOURCE:
            continue
        if row.get("origen_latitude") is None or row.get("destino_latitude") is None:
            continue
        try:
            km = route_distance_km(
                {"latitude": row["origen_latitude"], "longitude": row["origen_longitude"]},
                {"latitude": row["destino_latitude"], "longitude": row["destino_longitude"]},
            )
            row["route_distance_km"] = km
            cur.execute("UPDATE livi_trips SET route_distance_km = %s WHERE id = %s", (km, row["id"]))
        except Exception:
            log.warning("[DRIVER TRIPS] no se pudo calcular la distancia por calle trip_id=%s", row.get("id"))
    return [_driver_trip(row) for row in rows]


@router.get("/driver/trips/{trip_id}/route")
def driver_trip_route(
    trip_id: int,
    phase: str = Query("pickup", pattern="^(pickup|trip)$"),
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Calcula la ruta vial del conductor sin exponer el proveedor al cliente."""
    trip = _driver_trip_or_404(cur, trip_id, user)
    cur.execute(
        """
        SELECT t.origen_latitude, t.origen_longitude,
               t.destino_latitude, t.destino_longitude,
               a.current_latitude, a.current_longitude
        FROM livi_trips t
        JOIN livre_driver_accounts a ON a.user_id = t.assigned_driver_user_id
        WHERE t.id = %s AND a.user_id = %s AND a.active = TRUE
          AND t.status IN ('assigned', 'arriving', 'in_progress')
        """,
        (trip_id, user["id"]),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Viaje no asignado a este conductor")

    if phase == "pickup":
        origin = {"latitude": row["current_latitude"], "longitude": row["current_longitude"]}
        destination = {"latitude": row["origen_latitude"], "longitude": row["origen_longitude"]}
    else:
        origin = {"latitude": row["origen_latitude"], "longitude": row["origen_longitude"]}
        destination = {"latitude": row["destino_latitude"], "longitude": row["destino_longitude"]}

    # El CRM puede resolver la ruta desde las direcciones aunque el viaje
    # todavía no tenga las coordenadas persistidas. Repetimos ese contrato
    # aquí; nunca inventamos una posición ni hacemos geocoding en el cliente.
    address_fallbacks = {
        "pickup": (None, trip["origen"]),
        "trip": (trip["origen"], trip["destino"]),
    }[phase]
    points = [origin, destination]
    for index, point in enumerate(points):
        if any(value is None for value in point.values()):
            address = address_fallbacks[index]
            if not address:
                raise HTTPException(status_code=409, detail="El viaje todavía no tiene coordenadas suficientes para trazar la ruta")
            try:
                points[index] = geocode_address(address)
            except GeocodingError as exc:
                raise HTTPException(status_code=409, detail="No se pudo ubicar una dirección del viaje para trazar la ruta") from exc
    origin, destination = points
    # Viaje con paradas (pasajero las agregó desde la app o WhatsApp): el trazo
    # pasa por cada parada en orden, antes del destino final.
    waypoints = []
    if phase == "trip":
        cur.execute(
            """SELECT address, latitude, longitude FROM livre_trip_stops
               WHERE trip_id = %s ORDER BY position""",
            (trip_id,),
        )
        for stop in cur.fetchall():
            point = {"latitude": stop["latitude"], "longitude": stop["longitude"]}
            if any(value is None for value in point.values()):
                try:
                    point = geocode_address(stop["address"])
                except GeocodingError as exc:
                    raise HTTPException(status_code=409, detail="No se pudo ubicar una parada del viaje para trazar la ruta") from exc
            waypoints.append(point)
    chain = [origin, *waypoints, destination]
    coordinates: list = []
    distance_km = 0.0
    duration_min = 0.0
    for start, end in zip(chain, chain[1:]):
        try:
            leg = route_geometry(start, end)
        except GeocodingError as exc:
            raise HTTPException(status_code=502, detail="No se pudo calcular la ruta vial") from exc
        leg_coordinates = leg["coordinates"]
        coordinates.extend(leg_coordinates if not coordinates else leg_coordinates[1:])
        distance_km += float(leg["distance_km"])
        duration_min += float(leg["duration_min"])
    route = {"coordinates": coordinates, "distance_km": distance_km, "duration_min": duration_min}
    return {"trip_id": trip_id, "phase": phase, **route}


@router.get("/driver/trips/{trip_id}/trace")
def driver_trip_trace(
    trip_id: int,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Devuelve únicamente el historial GPS del viaje del conductor."""
    _driver_trip_or_404(cur, trip_id, user)
    cur.execute(
        """SELECT latitude, longitude, recorded_at
           FROM livre_trip_location_history
           WHERE trip_id = %s AND driver_user_id = %s
             AND latitude IS NOT NULL AND longitude IS NOT NULL
           ORDER BY recorded_at ASC""",
        (trip_id, user["id"]),
    )
    return {
        "trip_id": trip_id,
        "points": [
            {
                "latitude": float(row["latitude"]),
                "longitude": float(row["longitude"]),
                "recorded_at": row["recorded_at"].isoformat() if row["recorded_at"] else None,
            }
            for row in cur.fetchall()
        ],
    }


@router.post("/driver/trips/{trip_id}/trace")
def driver_upload_trip_trace(
    trip_id: int,
    payload: TraceBatch,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Suma al recorrido los puntos que el teléfono guardó mientras no había internet.

    No mueve la posición en vivo. Se puede reenviar el mismo lote: no duplica puntos.
    Acepta viajes ya terminados, pero sólo puntos anteriores al final.
    """
    _require_current_driver_device(cur, user, payload.device_id)
    cur.execute(
        """SELECT status, created_at FROM livi_trips
            WHERE id = %s AND assigned_driver_user_id = %s FOR UPDATE""",
        (trip_id, user["id"]),
    )
    trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Viaje no encontrado")
    if trip["status"] not in {"assigned", "arriving", "in_progress", "completed"}:
        return {"trip_id": trip_id, "stored": 0}
    cur.execute(
        """
        INSERT INTO livre_trip_location_history
            (trip_id, driver_user_id, latitude, longitude, recorded_at)
        SELECT %(trip)s, %(driver)s, p.lat, p.lng, NOW() - p.age * INTERVAL '1 millisecond'
          FROM UNNEST(%(lats)s::float8[], %(lngs)s::float8[], %(ages)s::float8[]) AS p(lat, lng, age)
         WHERE NOW() - p.age * INTERVAL '1 millisecond' >= %(created)s
           AND NOW() - p.age * INTERVAL '1 millisecond' <= COALESCE(
                 (SELECT MAX(e.created_at) FROM livre_trip_audit_events e
                   WHERE e.trip_id = %(trip)s AND e.new_status = 'completed'), NOW())
           AND NOT EXISTS (
                 SELECT 1 FROM livre_trip_location_history h
                  WHERE h.trip_id = %(trip)s AND h.latitude = p.lat AND h.longitude = p.lng
                    AND h.recorded_at BETWEEN NOW() - p.age * INTERVAL '1 millisecond' - INTERVAL '2 minutes'
                                          AND NOW() - p.age * INTERVAL '1 millisecond' + INTERVAL '2 minutes')
        """,
        {
            "trip": trip_id, "driver": user["id"], "created": trip["created_at"],
            "lats": [p.latitude for p in payload.points],
            "lngs": [p.longitude for p in payload.points],
            "ages": [p.age_ms for p in payload.points],
        },
    )
    stored = cur.rowcount
    log.info("driver_trace_batch trip_id=%s received=%s stored=%s", trip_id, len(payload.points), stored)
    return {"trip_id": trip_id, "stored": stored}


@router.get("/driver/trips/{trip_id}/messages")
def driver_trip_messages(
    trip_id: int,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    _driver_trip_or_404(cur, trip_id, user)
    cur.execute(
        """SELECT id, trip_id, channel, sender_role, sender_id, body, created_at
           FROM livre_trip_messages
           WHERE trip_id = %s AND channel = 'passenger_chat'
           ORDER BY created_at ASC LIMIT 100""",
        (trip_id,),
    )
    return cur.fetchall()


@router.post("/driver/trips/{trip_id}/messages", status_code=201)
def driver_send_trip_message(
    trip_id: int,
    payload: TripMessageCreate,
    background: BackgroundTasks,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    _driver_trip_or_404(cur, trip_id, user)
    cur.execute(
        """INSERT INTO livre_trip_messages
           (trip_id, channel, sender_role, sender_id, body, client_message_id)
           VALUES (%s, 'passenger_chat', 'driver', %s, %s, %s)
           ON CONFLICT DO NOTHING
           RETURNING id, trip_id, channel, sender_role, sender_id, body, created_at""",
        (trip_id, user["id"], payload.body.strip(), payload.client_message_id),
    )
    message = cur.fetchone()
    inserted = message is not None
    if message is None and payload.client_message_id:
        cur.execute(
            """SELECT id, trip_id, channel, sender_role, sender_id, body, created_at
               FROM livre_trip_messages
               WHERE trip_id = %s AND channel = 'passenger_chat' AND client_message_id = %s""",
            (trip_id, payload.client_message_id),
        )
        message = cur.fetchone()
    if message is None:
        raise HTTPException(status_code=409, detail="No se pudo registrar el mensaje")
    if inserted:
        schedule_conversation_message(message["id"], message["trip_id"], message["channel"], message["sender_role"], message["body"], message["created_at"])
        # Si el pasajero escribió por WhatsApp, el mensaje del chofer también le llega ahí.
        background.add_task(_forward_driver_message_safely, trip_id, message["body"])
    return message


@router.post("/driver/voice/passenger-message")
async def voice_driver_message_to_passenger(request: Request, background: BackgroundTasks):
    """Herramienta de Livi (voz del chofer): manda un mensaje al pasajero del viaje abierto.

    Llega al chat de la app del pasajero y, si pidió por WhatsApp, también a WhatsApp.
    """
    import hmac
    secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    if not (secret and hmac.compare_digest(request.headers.get("x-livre-tool-secret", ""), secret)):
        raise HTTPException(status_code=401, detail="Secreto de herramienta inválido")
    try:
        body = json.loads((await request.body()).decode("utf-8") or "{}")
    except ValueError:
        body = {}
    params = body.get("parameters") or {}
    text = " ".join(str(body.get("message") or params.get("message") or "").split())[:1000]
    session_id = str(request.headers.get("x-livre-handie") or body.get("handie_session_id") or "").strip()
    if not text:
        return {"success": False, "result": "Falta el texto del mensaje. Preguntale al conductor qué quiere decirle."}
    with get_cursor() as cur:
        cur.execute("SELECT driver_user_id, trip_id FROM livre_handie_sessions WHERE id::text = %s", (session_id,))
        session = cur.fetchone()
        if not session:
            return {"success": False, "result": "No pude identificar al conductor. Pedile que cierre y vuelva a abrir Livi."}
        driver_id = session["driver_user_id"]
        cur.execute(
            """SELECT id FROM livi_trips
               WHERE assigned_driver_user_id = %s AND status IN ('assigned','arriving','waiting','in_progress')
               ORDER BY (id = %s) DESC, updated_at DESC LIMIT 1""",
            (driver_id, session["trip_id"] or 0),
        )
        trip = cur.fetchone()
        if not trip:
            return {"success": False, "result": "El conductor no tiene un viaje abierto, así que no hay pasajero a quien escribirle."}
        cur.execute(
            """INSERT INTO livre_trip_messages
               (trip_id, channel, sender_role, sender_id, body, client_message_id)
               VALUES (%s, 'passenger_chat', 'driver', %s, %s, %s)
               RETURNING id, trip_id, channel, sender_role, body, created_at""",
            (trip["id"], driver_id, text, f"voz-{uuid.uuid4()}"),
        )
        message = cur.fetchone()
    schedule_conversation_message(message["id"], message["trip_id"], message["channel"], message["sender_role"], message["body"], message["created_at"])
    background.add_task(_forward_driver_message_safely, trip["id"], text)
    log.info("[VOZ CHOFER→PASAJERO] trip=%s enviado", trip["id"])
    return {"success": True, "result": f"Listo, le mandé al pasajero: \"{text}\". Confirmale al conductor que se envió."}


def _forward_driver_message_safely(trip_id: int, body: str) -> None:
    try:
        send_driver_message_to_passenger(trip_id, body)
    except Exception:  # noqa: BLE001
        log.exception("[DRIVER→PASAJERO] fallo trip=%s", trip_id)


@router.post("/driver/handie", status_code=201)
def open_handie(
    payload: HandieOpenRequest,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    if payload.trip_id is not None:
        _driver_trip_or_404(cur, payload.trip_id, user)
    # Una sola sesión abierta por conductor. Esto evita que una conexión
    # anterior quede viva cuando Android/WebView vuelve a iniciar Livi.
    cur.execute(
        """UPDATE livre_handie_sessions
           SET status = 'closed', closed_at = NOW()
           WHERE driver_user_id = %s AND status = 'open'""",
        (user["id"],),
    )
    cur.execute(
        """INSERT INTO livre_handie_sessions (driver_user_id, trip_id)
           VALUES (%s, %s)
           RETURNING id, trip_id, status, created_at""",
        (user["id"], payload.trip_id),
    )
    return cur.fetchone()


def _driver_first_name(cur, user: dict) -> str:
    """Primer nombre del conductor para el saludo de Livi."""
    name = str(user.get("name") or "").strip()
    if not name:
        try:
            cur.execute("SELECT name FROM livre_users WHERE id = %s", (user["id"],))
            row = cur.fetchone() or {}
            name = str(row.get("name") or "").strip()
        except Exception:  # noqa: BLE001
            name = ""
    return first_name(name) or "conductor"


async def _driver_signed_session() -> dict:
    api_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="Asistente de voz no configurado")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                ELEVENLABS_CONVAI_SIGNED_URL,
                headers={"xi-api-key": api_key},
                params={"agent_id": ELEVENLABS_DRIVER_AGENT_ID},
            )
    except httpx.RequestError as exc:
        log.warning("driver_voice_signed_url_unreachable error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="No se pudo conectar con el asistente de voz") from exc
    if response.status_code >= 400:
        upstream_detail = response.text[:500]
        log.warning("driver_voice_signed_url_rejected status=%s detail=%s", response.status_code, upstream_detail)
        raise HTTPException(status_code=502, detail=f"ElevenLabs rechazó la sesión ({response.status_code}): {upstream_detail}")
    signed_url = response.json().get("signed_url")
    if not signed_url:
        raise HTTPException(status_code=502, detail="El asistente de voz no devolvió una URL de sesión")
    from app.voice.conversation_token import conversation_token
    return {"signed_url": signed_url, "conversation_token": conversation_token(ELEVENLABS_DRIVER_AGENT_ID)}


@router.get("/driver/handie/{session_id}/voice-token")
async def handie_voice_token(
    session_id: str,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Crea URL de voz y devuelve contexto actualizado, incluida última ubicación."""
    cur.execute(
        """SELECT s.id, s.trip_id, t.origen, t.destino, t.status,
                  t.fare, t.original_fare, t.final_fare, t.service_type_id,
                  t.tracking_latitude, t.tracking_longitude, t.tracking_location_updated_at
           FROM livre_handie_sessions s
           LEFT JOIN livi_trips t ON t.id = s.trip_id
           WHERE s.id = %s AND s.driver_user_id = %s AND s.status = 'open'""",
        (session_id, user["id"]),
    )
    session = cur.fetchone()
    if not session:
        raise HTTPException(status_code=404, detail="Handie cerrado o inexistente")
    current_location = {
        "tracking_latitude": session.get("tracking_latitude"),
        "tracking_longitude": session.get("tracking_longitude"),
        "tracking_location_updated_at": session.get("tracking_location_updated_at"),
    }
    if session["trip_id"] is None:
        cur.execute(
            """SELECT id, origen, destino, status FROM livi_trips
               WHERE assigned_driver_user_id = %s
                 AND status IN ('assigned', 'arriving', 'in_progress')
               ORDER BY updated_at DESC NULLS LAST, created_at DESC LIMIT 1""",
            (user["id"],),
        )
        current_trip = cur.fetchone()
        if current_trip:
            cur.execute("UPDATE livre_handie_sessions SET trip_id = %s WHERE id = %s", (current_trip["id"], session_id))
            session = {**session, "trip_id": current_trip["id"], "origen": current_trip["origen"], "destino": current_trip["destino"], "status": current_trip["status"]}
        cur.execute("SELECT tracking_latitude, tracking_longitude, tracking_location_updated_at FROM livi_trips WHERE id=%s", (session["trip_id"],))
        current_location = cur.fetchone() or {}

    last_cancelled = None
    cur.execute(
        """SELECT id, origen, destino, status, updated_at
           FROM livi_trips
           WHERE assigned_driver_user_id = %s
             AND status = 'cancelled'
           ORDER BY updated_at DESC NULLS LAST, created_at DESC
           LIMIT 1""",
        (user["id"],),
    )
    last_cancelled = cur.fetchone()

    if demo.enabled():
        from app.demo.voice import voice_session
        voice = voice_session("DRIVER")
    else:
        voice = await _driver_signed_session()
    return {
        **voice,
        "session_id": session_id,
        "trip_id": session["trip_id"],
        "trip_status": session["status"],
        "dynamic_variables": {
            "driver_first_name": _driver_first_name(cur, user),
            "driver_user_id": str(user["id"]),
            "handie_session_id": session_id,
            "trip_id": str(session["trip_id"] or ""),
            "trip_origin": session["origen"] or "",
            "trip_destination": session["destino"] or "",
            "trip_status": session["status"] or "sin_viaje",
            "trip_fare": str(_driver_fare(session) or session.get("final_fare") or session.get("fare") or session.get("original_fare") or ""),
            "trip_fare_source": "driver_fare",
            "current_latitude": current_location.get("tracking_latitude"),
            "current_longitude": current_location.get("tracking_longitude"),
            "current_location_updated_at": current_location.get("tracking_location_updated_at"),
            "has_assigned_trip": bool(session["trip_id"]),
            "driver_can_ask_about_trip": True,
            "last_cancelled_trip": {
                "id": last_cancelled["id"], "origin": last_cancelled["origen"], "destination": last_cancelled["destino"],
                "status": "cancelled", "explanation": "El último viaje asignado a este conductor fue cancelado y ya no está disponible.",
            } if last_cancelled else None,
            "driver_can_reassign_by_voice_only": True,
            "in_progress_incident_flow": "Para auto roto u otro impedimento, preguntar motivo; usar la última ubicación GPS; confirmar envío de reemplazo; luego llamar a handle_in_progress_incident.",
        },
    }


@router.post("/driver/handie/{session_id}/voice-live")
def handie_voice_live(session_id: str, payload: openai_live.LiveOffer, cur=Depends(get_cursor_dep),
                      user: dict = Depends(require_driver)):
    """Voz con OpenAI para el chofer. Si está apagada o falla, la app usa voice-token."""
    openai_live.ensure_enabled()
    cur.execute("SELECT id, trip_id FROM livre_handie_sessions WHERE id=%s AND driver_user_id=%s AND status='open'", (session_id, user["id"]))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Handie cerrado o inexistente")
    if row["trip_id"] is None:
        cur.execute(
            """UPDATE livre_handie_sessions SET trip_id = t.id
               FROM (SELECT id FROM livi_trips WHERE assigned_driver_user_id = %s
                       AND status IN ('assigned', 'arriving', 'in_progress')
                      ORDER BY updated_at DESC NULLS LAST, created_at DESC LIMIT 1) t
               WHERE livre_handie_sessions.id = %s""",
            (user["id"], session_id),
        )
    session, greeting = openai_live.driver_session(_driver_first_name(cur, user), str(user["id"]), payload.speed)
    return openai_live.open_session("conductor", session, greeting, payload.sdp)


@router.get("/driver/handie/{session_id}/notifications")
def handie_notifications(session_id: str, cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    cur.execute("SELECT id FROM livre_handie_sessions WHERE id=%s AND driver_user_id=%s AND status='open'", (session_id, user["id"]))
    if not cur.fetchone():
        raise HTTPException(status_code=404, detail="Handie cerrado o inexistente")
    cur.execute("SELECT t.id, t.origen, t.destino, t.status, t.conflict_reason, t.updated_at, e.event_type, e.actor_role, e.created_at, e.metadata FROM livi_trips t LEFT JOIN livre_trip_audit_events e ON e.trip_id=t.id WHERE t.assigned_driver_user_id=%s OR (e.actor_user_id=%s AND e.event_type='passenger_cancelled') ORDER BY COALESCE(e.created_at,t.updated_at) DESC LIMIT 50", (user["id"], user["id"]))
    return {"notifications": [dict(row) for row in cur.fetchall()]}


@router.post("/driver/handie/{session_id}/voice-events", status_code=201)
def save_handie_voice_event(
    session_id: str,
    payload: HandieVoiceEventCreate,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    cur.execute(
        """SELECT id, trip_id FROM livre_handie_sessions
           WHERE id = %s AND driver_user_id = %s""",
        (session_id, user["id"]),
    )
    session = cur.fetchone()
    if not session:
        raise HTTPException(status_code=404, detail="Handie inexistente")
    # Las sesiones sin viaje sirven para hablar con Livi, pero no pertenecen
    # al historial de viajes: no intentar insertarlas en livre_trip_messages.
    if session["trip_id"] is None:
        return {"saved": False, "duplicate": False, "message_id": None, "reason": "session_without_trip"}
    client_id = payload.event_id or str(uuid.uuid4())
    cur.execute(
        """INSERT INTO livre_trip_messages
           (trip_id, channel, sender_role, sender_id, body, client_message_id)
           VALUES (%s, 'base', %s, %s, %s, %s)
           ON CONFLICT DO NOTHING
           RETURNING id, created_at""",
        (session["trip_id"], payload.role, user["id"] if payload.role == "driver" else None,
         payload.body.strip(), client_id),
    )
    message = cur.fetchone()
    if message:
        schedule_conversation_message(
            message["id"], session["trip_id"], "base", payload.role,
            payload.body.strip(), message["created_at"],
        )
    return {"saved": True, "duplicate": message is None, "message_id": message["id"] if message else None}


def _handie_trip(cur, session_id: str, driver_id) -> dict | None:
    """Viaje activo del chofer para esta sesión de Livi.

    Se busca el viaje de ahora y no el que había al abrir Livi: el chofer puede dejarla
    abierta (manos libres) y aceptar otro viaje después.
    """
    cur.execute(
        """SELECT t.id AS trip_id, t.status, t.scheduled_at, t.source
           FROM livre_handie_sessions s
           JOIN livi_trips t ON t.assigned_driver_user_id = s.driver_user_id
           WHERE s.id = %s AND s.driver_user_id = %s AND s.status = 'open'
             AND t.status IN ('assigned', 'arriving', 'in_progress')
           ORDER BY (t.status IN ('arriving', 'in_progress')) DESC, (t.id = s.trip_id) DESC NULLS LAST,
                    (t.scheduled_at IS NULL) DESC, t.updated_at DESC NULLS LAST
           LIMIT 1""",
        (session_id, driver_id),
    )
    return cur.fetchone()


def _reject_street_handover(session: dict | None) -> None:
    """Un viaje de la calle no tiene destino cargado: otro conductor no sabría adónde ir ni cuánto cobrar."""
    if session and session.get("source") == street_trips.SOURCE:
        raise HTTPException(
            status_code=409,
            detail="El viaje de la calle no se puede pasar a otro conductor. Finalizalo acá y cobrá lo recorrido.",
        )


@router.post("/driver/handie/{session_id}/incident")
def handie_incident(session_id: str, payload: HandieIncidentRequest, cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    if not payload.confirmed:
        raise HTTPException(status_code=422, detail="El incidente requiere confirmación explícita")
    session = _handie_trip(cur, session_id, user["id"])
    _reject_street_handover(session)
    if not session or session["trip_id"] is None:
        raise HTTPException(status_code=409, detail="No hay viaje asociado a esta sesión")
    if session["status"] != "in_progress":
        raise HTTPException(status_code=409, detail="El protocolo de incidente sólo aplica a viajes en curso")
    if payload.can_continue and not payload.replace_driver:
        return {"status": "continued", "trip_id": session["trip_id"], "message": "El conductor continúa el viaje; incidente registrado."}
    cur.execute("UPDATE livi_trips SET status='searching', assigned_driver_user_id=NULL, conflict_reason=%s, updated_at=NOW() WHERE id=%s RETURNING id,status", (f"incidente: {payload.reason}; ubicación: {payload.current_location}", session["trip_id"]))
    released = cur.fetchone()
    return {"status": "replacement_requested", "trip_id": released["id"], "message": "Viaje liberado y enviado a búsqueda de reemplazo."}



@router.post("/driver/handie/{session_id}/reassign")
def handie_reassign_trip(
    session_id: str,
    payload: HandieReassignRequest,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Releases only the current driver's still-pending assignment."""
    if not payload.confirmed:
        raise HTTPException(status_code=422, detail="La reasignación requiere confirmación explícita")
    session = _handie_trip(cur, session_id, user["id"])
    _reject_street_handover(session)
    if not session or session["trip_id"] is None:
        raise HTTPException(status_code=409, detail="El handie no tiene un viaje activo")
    if session["status"] not in {"assigned", "arriving", "in_progress"}:
        raise HTTPException(status_code=409, detail="El viaje no está disponible para reasignación")
    previous_status = session["status"]
    new_status = "scheduled" if session["scheduled_at"] is not None and session["scheduled_at"] > datetime.now(session["scheduled_at"].tzinfo) else "searching"
    cur.execute(
        """INSERT INTO livre_trip_driver_exclusions (trip_id, driver_user_id, reason)
           VALUES (%s, %s, %s)
           ON CONFLICT (trip_id, driver_user_id) DO UPDATE
             SET reason = EXCLUDED.reason, created_at = NOW()""",
        (session["trip_id"], user["id"], payload.reason.strip()),
    )
    cur.execute(
        """UPDATE livi_trips
           SET status = %s, assigned_driver_user_id = NULL,
               tracking_driver_name = NULL, tracking_plate = NULL,
               tracking_vehicle_model = NULL, tracking_vehicle_color = NULL,
               tracking_latitude = NULL, tracking_longitude = NULL,
               tracking_location_updated_at = NULL, updated_at = NOW()
               WHERE id = %s AND assigned_driver_user_id = %s
                 AND status IN ('assigned', 'arriving', 'in_progress')
           RETURNING id, status""",
        (new_status, session["trip_id"], user["id"]),
    )
    released = cur.fetchone()
    if not released:
        raise HTTPException(status_code=409, detail="El viaje ya cambió de estado")
    record_trip_event(
        cur, trip_id=session["trip_id"], actor_user_id=user["id"], actor_role="driver",
        event_type="trip_reassigned_by_driver", previous_status=previous_status,
        new_status=new_status, metadata={"reason": payload.reason.strip(), "source": "driver_voice"},
    )
    return {"reassigned": True, "trip_id": released["id"], "status": released["status"], "reason": payload.reason.strip()}


@router.post("/driver/handie/{session_id}/messages", status_code=201)
def send_handie_message(
    session_id: str,
    payload: HandieMessageCreate,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    cur.execute(
        """SELECT id, trip_id FROM livre_handie_sessions
           WHERE id = %s AND driver_user_id = %s AND status = 'open'""",
        (session_id, user["id"]),
    )
    session = cur.fetchone()
    if not session:
        raise HTTPException(status_code=404, detail="Handie cerrado o inexistente")
    if not payload.body.strip() and not payload.audio_data:
        raise HTTPException(status_code=422, detail="El mensaje no puede estar vacío")
    if payload.audio_data and not re.fullmatch(r"data:audio/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]+", payload.audio_data, re.IGNORECASE):
        raise HTTPException(status_code=422, detail="Audio inválido")
    cur.execute(
        """INSERT INTO livre_trip_messages
           (trip_id, channel, sender_role, sender_id, body, media_data, media_type, handie_session_id, client_message_id)
           VALUES (%s, 'base', 'driver', %s, %s, %s, %s, %s, %s)
           ON CONFLICT DO NOTHING
           RETURNING id, trip_id, channel, sender_role, body, created_at""",
        (session["trip_id"], user["id"], payload.body.strip() or "Audio del handie", payload.audio_data, payload.audio_type, session_id, payload.client_message_id),
    )
    message = cur.fetchone()
    inserted = message is not None
    if message is None and payload.client_message_id:
        cur.execute(
            """SELECT id, trip_id, channel, sender_role, body, created_at
               FROM livre_trip_messages
               WHERE handie_session_id = %s AND client_message_id = %s""",
            (session_id, payload.client_message_id),
        )
        message = cur.fetchone()
    if message is None:
        raise HTTPException(status_code=409, detail="No se pudo registrar el mensaje")
    if inserted:
        if payload.audio_data:
            schedule_audio_transcription(message["id"], message["trip_id"], message["channel"], message["sender_role"], message["body"], payload.audio_data, message["created_at"])
        else:
            schedule_conversation_message(message["id"], message["trip_id"], message["channel"], message["sender_role"], message["body"], message["created_at"])
    return {"sent": True, "duplicate": not inserted, "session_id": session_id, "message_id": message["id"]}


@router.post("/driver/handie/{session_id}/close")
def close_handie(
    session_id: str,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    cur.execute(
        """UPDATE livre_handie_sessions SET status = 'closed', closed_at = now()
           WHERE id = %s AND driver_user_id = %s AND status = 'open'
           RETURNING id, status, closed_at""",
        (session_id, user["id"]),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Handie cerrado o inexistente")
    return row


@router.get("/driver/handie/{session_id}/messages")
def driver_handie_messages(
    session_id: str,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    cur.execute(
        """SELECT s.id FROM livre_handie_sessions s
           WHERE s.id = %s AND s.driver_user_id = %s""",
        (session_id, user["id"]),
    )
    if not cur.fetchone():
        raise HTTPException(status_code=404, detail="Handie inexistente")
    cur.execute(
        """SELECT m.id, m.trip_id, m.sender_role, m.sender_id, m.body, m.media_data, m.media_type, m.created_at
           FROM livre_trip_messages m
           JOIN livre_handie_sessions s ON s.id = m.handie_session_id OR (s.trip_id IS NOT NULL AND s.trip_id = m.trip_id)
           WHERE s.id = %s AND m.channel = 'base'
           ORDER BY m.created_at ASC LIMIT 100""",
        (session_id,),
    )
    return cur.fetchall()


@router.get("/base/messages")
def base_messages(cur=Depends(get_cursor_dep), user: dict = Depends(_require_crm_operator)):
    """Bandeja del CRM para el canal base; no mezcla el chat del pasajero."""
    cur.execute(
        """SELECT m.id, m.trip_id, m.sender_role, m.sender_id, m.body, m.media_data, m.media_type, m.created_at,
                  t.origen, t.destino, s.id AS session_id, s.status AS session_status,
                  s.driver_user_id, COALESCE(NULLIF(u.name, ''), NULLIF(dp.phone_number, ''), s.driver_user_id) AS driver_name
           FROM livre_trip_messages m
           LEFT JOIN livi_trips t ON t.id = m.trip_id
           LEFT JOIN livre_handie_sessions s ON s.id = m.handie_session_id
           LEFT JOIN livre_users u ON u.id = s.driver_user_id
           LEFT JOIN livre_crm_driver_profiles dp ON dp.driver_user_id = s.driver_user_id
           WHERE m.channel = 'base'
           ORDER BY m.created_at DESC LIMIT 100"""
    )
    return _with_driver_first_name(cur.fetchall())


@router.post("/base/messages", status_code=201)
def base_send_message(
    payload: TripMessageCreate,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(_require_crm_operator),
):
    """Envio desde CRM al handie abierto del conductor."""
    if payload.session_id:
        cur.execute(
            """SELECT id, trip_id FROM livre_handie_sessions
               WHERE id::text = %s AND status = 'open' LIMIT 1""",
            (payload.session_id,),
        )
    else:
        cur.execute(
            """SELECT id, trip_id FROM livre_handie_sessions
               WHERE status = 'open' ORDER BY created_at DESC LIMIT 1"""
        )
    session = cur.fetchone()
    if not session:
        raise HTTPException(status_code=409, detail="No hay un handie abierto")
    if not payload.body.strip():
        raise HTTPException(status_code=422, detail="El mensaje no puede estar vacío")
    cur.execute(
        """INSERT INTO livre_trip_messages
           (trip_id, channel, sender_role, sender_id, body, handie_session_id, client_message_id)
           VALUES (%s, 'base', 'base', %s, %s, %s, %s)
           ON CONFLICT DO NOTHING
           RETURNING id, trip_id, channel, sender_role, sender_id, body, created_at""",
        (session["trip_id"], user["id"], payload.body.strip(), session["id"], payload.client_message_id),
    )
    return cur.fetchone()


@router.post("/driver/trips/{trip_id}/reject", response_model=DriverTrip)
def driver_reject_trip(
    trip_id: int,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Libera un viaje rechazado para que pueda tomarlo otro conductor."""
    trip = _driver_trip_or_404(cur, trip_id, user)
    if trip["status"] != "assigned":
        raise HTTPException(status_code=409, detail="Sólo se puede rechazar un viaje pendiente")
    cur.execute(
        """UPDATE livi_trips
           SET status = CASE
                    WHEN scheduled_at IS NOT NULL AND scheduled_at > NOW() THEN 'scheduled'
                    ELSE 'searching'
               END,
               assigned_driver_user_id = NULL,
               tracking_driver_name = NULL,
               updated_at = NOW()
           WHERE id = %s AND assigned_driver_user_id = %s AND status = 'assigned'
           RETURNING id, status""",
        (trip_id, user["id"]),
    )
    rejected = cur.fetchone()
    if not rejected:
        raise HTTPException(status_code=409, detail="El viaje ya cambió de estado")
    record_trip_event(
        cur, trip_id=trip_id, actor_user_id=user["id"], actor_role="driver",
        event_type="trip_rejected", previous_status="assigned", new_status=rejected["status"],
    )
    cur.execute("SELECT * FROM livi_trips WHERE id = %s", (trip_id,))
    rejected_trip = cur.fetchone()
    return _driver_trip(rejected_trip)


@router.post("/driver/trips/{trip_id}/status", response_model=DriverTrip)
def driver_update_status(
    trip_id: int,
    payload: StatusUpdate,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Claims an assigned trip for the first conductor who takes it."""
    previous_status = None
    try:
        trip = _driver_trip_or_404(cur, trip_id, user)
    except HTTPException:
        if payload.status not in {"assigned", "arriving"}:
            raise
        cur.execute("SELECT operational_status FROM livre_driver_accounts WHERE user_id = %s", (user["id"],))
        driver_state = cur.fetchone()
        if driver_state and driver_state["operational_status"] == "out_of_service":
            raise HTTPException(status_code=409, detail="Estás fuera de servicio: no podés tomar viajes")
        cur.execute(
            """SELECT 1 FROM livi_trips
                WHERE assigned_driver_user_id = %s AND id <> %s
                  AND (status IN ('arriving', 'in_progress') OR (status = 'assigned' AND scheduled_at IS NULL))
                LIMIT 1""",
            (user["id"], trip_id),
        )
        if cur.fetchone():
            raise HTTPException(status_code=409, detail="Ya tenés un viaje en curso: terminalo antes de tomar otro")
        cur.execute("SELECT status, whatsapp_phone FROM livi_trips WHERE id = %s FOR UPDATE", (trip_id,))
        claim = cur.fetchone()
        if not claim or claim["status"] not in {"scheduled", "searching", "assigned"}:
            raise HTTPException(status_code=409, detail="El viaje ya fue tomado por otro conductor")
        trip_is_demo = "".join(ch for ch in str(claim.get("whatsapp_phone") or "") if ch.isdigit()) == DEMO_PHONE_DIGITS
        if trip_is_demo != is_demo_driver(user["id"]):
            raise HTTPException(status_code=409, detail="El viaje ya fue tomado por otro conductor")
        previous_status = claim["status"]
        claimed_status = "assigned" if previous_status == "scheduled" else payload.status
        cur.execute(
            """
            UPDATE livi_trips t
            SET assigned_driver_user_id = %s,
                tracking_driver_name = u.name,
                tracking_plate = COALESCE(dv.vehicle_label, NULL),
                tracking_vehicle_model = cv.model,
                tracking_vehicle_color = cv.color,
                tracking_latitude = a.current_latitude,
                tracking_longitude = a.current_longitude,
                tracking_location_updated_at = a.location_updated_at,
                status = %s,
                updated_at = NOW()
            FROM livre_users u
            JOIN livre_driver_accounts a ON a.user_id = u.id
            LEFT JOIN livre_driver_vehicles dv ON dv.driver_user_id = a.user_id AND dv.is_primary = TRUE
            LEFT JOIN livre_crm_vehicles cv ON UPPER(cv.plate) = UPPER(dv.vehicle_label)
            WHERE t.id = %s
              AND t.status IN ('searching', 'scheduled', 'assigned')
                              AND t.assigned_driver_user_id IS NULL
                AND a.user_id = %s
              AND a.active = TRUE
            RETURNING t.id
            """,
            (user["id"], claimed_status, trip_id, user["id"]),
        )
        if not cur.fetchone():
            raise HTTPException(status_code=409, detail="El viaje ya fue tomado por otro conductor")
        trip = _driver_trip_or_404(cur, trip_id, user)
    if previous_status is None:
        previous_status = trip["status"]
        # Doble toque en «Aceptar»: el viaje ya es de este conductor, no es un error.
        if payload.status == "assigned" and previous_status in {"assigned", "arriving", "in_progress"}:
            return _driver_trip(trip)
    allowed_transitions = {
        "assigned": {"arriving", "cancelled", "conflict"},
        "arriving": {"in_progress", "cancelled", "conflict"},
        "in_progress": {"completed", "cancelled", "conflict"},
    }
    if previous_status == "arriving" and payload.status == "arriving":
        raise HTTPException(status_code=409, detail="El viaje ya está marcado como llegando")
    if previous_status in {"scheduled", "searching"} and payload.status in {"assigned", "arriving"}:
        pass
    elif payload.status not in allowed_transitions.get(previous_status, set()):
        raise HTTPException(status_code=409, detail="El viaje ya no permite esa transición")
    if payload.status == "conflict" and not payload.reason:
        raise HTTPException(status_code=422, detail="Indicá el motivo del conflicto")
    if payload.status == "completed" and trip.get("source") == street_trips.SOURCE:
        # También si se finaliza por otro camino: nunca queda un viaje de la calle sin precio.
        street_trips.close_street_trip(cur, trip_id, user["id"])
    elif previous_status != "assigned" or payload.status != "arriving":
        cur.execute(
            """
            UPDATE livi_trips
               SET status = %s, conflict_reason = %s, updated_at = NOW()
            WHERE id = %s AND assigned_driver_user_id = %s
            """,
            (payload.status, payload.reason, trip_id, user["id"]),
        )
    elif trip["status"] == "assigned":
        log.info("[ROUTER DIAGNOSTIC] Procesando transición a arriving para trip=%s", trip_id)
        cur.execute(
            """
            UPDATE livi_trips SET status = 'arriving', conflict_reason = NULL, updated_at = NOW()
            WHERE id = %s AND assigned_driver_user_id = %s
            """,
            (trip_id, user["id"]),
        )
    try:
        record_trip_event(
            cur, trip_id=trip_id, actor_user_id=user["id"], actor_role="driver",
            event_type="status_changed", previous_status=previous_status,
            new_status=payload.status,
        )
        log.info("[ROUTER DIAGNOSTIC] Evento registrado en outbox para trip=%s", trip_id)
    except Exception as ev_err:
        log.error("[ROUTER DIAGNOSTIC] Error registrando evento outbox para trip=%s: %s", trip_id, str(ev_err))
    # Aviso crítico de llegada: envío directo, sin worker separado.
    if payload.status == "arriving":
        try:
            from app.voice.elevenlabs_admin import send_arrival_whatsapp
            send_arrival_whatsapp(trip_id, cur=cur)
            record_trip_event(cur, trip_id=trip_id, actor_user_id=user["id"], actor_role="driver", event_type="arrival_whatsapp_sent", new_status=payload.status, metadata={"channel": "whatsapp"})
            log.info("[MOBILITY ARRIVAL] aviso WhatsApp aceptado trip=%s", trip_id)
        except Exception as arrival_error:
            log.error("[MOBILITY ARRIVAL] fallo WhatsApp trip=%s error=%s", trip_id, str(arrival_error)[:300])

    # Cargar el viaje para decidir si hay que enviar el tracking.
    # Se carga en la transición searching/scheduled→assigned/arriving (envío principal)
    # y también en assigned→arriving para reintentar si el envío anterior falló.
    _needs_trip_load = (
        (previous_status in {"scheduled", "searching"} and payload.status in {"assigned", "arriving"})
        or (previous_status == "assigned" and payload.status == "arriving")
    )
    if _needs_trip_load:
        cur.execute("SELECT * FROM livi_trips WHERE id = %s", (trip_id,))
        accepted_trip = cur.fetchone()
        if accepted_trip and not accepted_trip.get("whatsapp_user"):
            # Si el SELECT falla, recuperamos del objeto trip original cargado al inicio
            accepted_trip["whatsapp_user"] = trip.get("whatsapp_user")
            
        if not accepted_trip or not accepted_trip.get("whatsapp_user"):
            log.warning("[MOBILITY TRACKING] Advertencia: viaje %s sin whatsapp_user, tracking/aviso omitido", trip_id)
    else:
        accepted_trip = None

    # Envío principal: primera transición que convierte el viaje en asignado.
    _should_send_now = (
        should_send_tracking_message(previous_status, payload.status)
        and accepted_trip
        and not accepted_trip.get("tracking_message_sent_at")
    )
    # Reintento: conductor marcó "llegué" (assigned→arriving) y el envío previo falló.
    _should_retry = (
        not _should_send_now
        and previous_status == "assigned"
        and payload.status == "arriving"
        and accepted_trip
        and not accepted_trip.get("tracking_message_sent_at")
        and accepted_trip.get("tracking_message_error")
    )

    if _should_send_now or _should_retry:
        reason = "envío_principal" if _should_send_now else "reintento_arriving"
        log.info(
            "[MOBILITY TRACKING] trip=%s transición=%s→%s motivo=%s whatsapp_user=%s",
            trip_id, previous_status, payload.status, reason,
            accepted_trip.get("whatsapp_user") or "sin_usuario",
        )
        try:
            conversation_id = send_tracking_message(accepted_trip)
            cur.execute(
                """UPDATE livi_trips
                   SET tracking_message_sent_at = NOW(),
                       tracking_message_status = 'accepted',
                       tracking_message_conversation_id = %s,
                       tracking_message_error = NULL,
                       updated_at = NOW()
                   WHERE id = %s""",
                (conversation_id or None, trip_id),
            )
            log.info(
                "[TRACKING TRACE] stage=livre_persisted trip=%s status=accepted "
                "conversation_id_present=%s",
                trip_id, bool(conversation_id),
            )
            log.info("[MOBILITY TRACKING] ok trip=%s motivo=%s conversation_id=%s", trip_id, reason, conversation_id)
        except Exception as exc:
            log.error(
                "[MOBILITY TRACKING] fallo trip=%s motivo=%s error=%s",
                trip_id, reason, str(exc)[:300],
            )
            cur.execute(
                """UPDATE livi_trips
                   SET tracking_message_error = %s, updated_at = NOW()
                   WHERE id = %s""",
                (str(exc)[:500], trip_id),
            )
    return _driver_trip(_driver_trip_or_404(cur, trip_id, user, include_terminal=True))


@router.get("/driver/active-locations")
def driver_active_locations(
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Returns fresh locations of active drivers for the dispatch map."""
    cur.execute(
        """
        SELECT a.user_id AS driver_user_id,
               COALESCE(u.name, u.username) AS driver_name,
               a.current_latitude AS latitude,
               a.current_longitude AS longitude,
               a.location_updated_at,
               a.operational_status,
               trip.status AS trip_status,
               COALESCE(car.model, trip.tracking_vehicle_model) AS vehicle_model,
               COALESCE(car.plate, trip.tracking_plate) AS vehicle_plate,
               COALESCE(car.color, trip.tracking_vehicle_color) AS vehicle_color
        FROM livre_driver_accounts a
        JOIN livre_users u ON u.id = a.user_id
        LEFT JOIN LATERAL (
            SELECT t.status, t.tracking_vehicle_model, t.tracking_plate, t.tracking_vehicle_color
              FROM livi_trips t
             WHERE t.assigned_driver_user_id = a.user_id
               AND t.status IN ('assigned', 'arriving', 'in_progress')
               AND t.created_at >= NOW() - INTERVAL '12 hours'
             ORDER BY t.updated_at DESC NULLS LAST, t.id DESC LIMIT 1
        ) trip ON TRUE
        LEFT JOIN LATERAL (
            SELECT vehicle.model, vehicle.color, COALESCE(vehicle.plate, dv.vehicle_label) AS plate
              FROM livre_driver_vehicles dv
              LEFT JOIN livre_crm_vehicles vehicle ON vehicle.source_magiis_id = dv.vehicle_magiis_id
             WHERE dv.driver_user_id = a.user_id
             ORDER BY dv.is_primary DESC, dv.updated_at DESC NULLS LAST LIMIT 1
        ) car ON TRUE
        WHERE a.active = TRUE
          AND (a.user_id = %s OR a.operational_status = 'available' OR trip.status IS NOT NULL)
          AND a.current_latitude IS NOT NULL
          AND a.current_longitude IS NOT NULL
          AND a.location_updated_at >= NOW() - INTERVAL '2 minutes'
        ORDER BY a.location_updated_at DESC
        """,
        (user["id"],),
    )
    return [
        {
            "driver_user_id": row["driver_user_id"],
            "driverName": display_name(row["driver_name"]) or "Conductor activo",
            "latitude": float(row["latitude"]),
            "longitude": float(row["longitude"]),
            "location_updated_at": row["location_updated_at"].isoformat() if row["location_updated_at"] else None,
            "operational_status": row["operational_status"],
            # Mismo criterio que el panel: quien tiene un viaje figura «En viaje», no «Disponible».
            "operationalLabel": "En viaje" if row["trip_status"] else {
                "available": "Disponible", "unavailable": "No disponible", "out_of_service": "Fuera de servicio",
            }.get(row["operational_status"], "No disponible"),
            "tripStatus": row["trip_status"],
            "sessionActive": True,
            "lastSee": row["location_updated_at"].isoformat() if row["location_updated_at"] else None,
            "vehicle": {"model": row["vehicle_model"], "plate": row["vehicle_plate"], "color": row["vehicle_color"]},
        }
        for row in cur.fetchall()
    ]


@router.post("/driver/location")
def driver_update_live_location(
    payload: LocationUpdate,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Stores the driver's latest GPS position even without an active trip."""
    _require_current_driver_device(cur, user, payload.device_id)
    # Cada ubicación recibida cuenta como actividad de la app: el tablero sólo
    # muestra choferes con sesión vista hoy.
    cur.execute(
        """
        UPDATE livre_driver_device_sessions
           SET last_seen_at = NOW()
         WHERE user_id = %s AND device_id = %s AND active = TRUE
        """,
        (user["id"], payload.device_id),
    )
    cur.execute(
        """
        UPDATE livre_driver_accounts
        SET current_latitude = %s,
            current_longitude = %s,
            location_updated_at = NOW(),
            updated_at = NOW()
        WHERE user_id = %s AND active = TRUE
        RETURNING user_id, location_updated_at
        """,
        (payload.latitude, payload.longitude, user["id"]),
    )
    row = cur.fetchone()
    if not row:
        log.warning(
            "driver_location_rejected event=inactive_driver driver_user_id=%s device_id=%s",
            user.get("id"),
            payload.device_id,
        )
        raise HTTPException(status_code=403, detail="La cuenta de conductor no está activa")
    log.info(
        "driver_location_received event=heartbeat driver_user_id=%s device_id=%s recorded_at=%s",
        user.get("id"),
        payload.device_id,
        row["location_updated_at"],
    )
    # Una muestra por ventana de 30 minutos permite medir suspensiones reales
    # sin guardar coordenadas ni inundar los logs con cada pulso.
    cur.execute(
        """
        INSERT INTO livre_driver_heartbeat_diagnostics
            (driver_user_id, device_id, bucket_start, last_received_at)
        VALUES (
            %s, %s,
            to_timestamp(floor(extract(epoch from NOW()) / 1800) * 1800),
            NOW()
        )
        ON CONFLICT (driver_user_id, device_id, bucket_start)
        DO UPDATE SET last_received_at = EXCLUDED.last_received_at
        """,
        (user["id"], payload.device_id),
    )
    cur.execute(
        """
        UPDATE livi_trips
           SET tracking_latitude = %s,
               tracking_longitude = %s,
               tracking_location_updated_at = NOW(),
               tracking_location_visible_at = NOW() + INTERVAL '15 seconds',
               updated_at = NOW()
         WHERE assigned_driver_user_id = %s
           AND status IN ('assigned', 'arriving', 'in_progress')
        RETURNING id
        """,
        (payload.latitude, payload.longitude, user["id"]),
    )
    active_trip_rows = cur.fetchall()
    if active_trip_rows:
        cur.execute(
            """
            INSERT INTO livre_trip_location_history
                (trip_id, driver_user_id, latitude, longitude)
            SELECT id, assigned_driver_user_id, %s, %s
            FROM livi_trips
            WHERE assigned_driver_user_id = %s
              AND status IN ('assigned', 'arriving', 'in_progress')
            """,
            (payload.latitude, payload.longitude, user["id"]),
        )
    return {"status": "updated", "location_updated_at": row["location_updated_at"], "active_trip_count": len(active_trip_rows)}


@router.delete("/driver/location")
def driver_clear_live_location(
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_auth),
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
):
    """Clears only the authenticated driver's current device location on logout."""
    _require_current_driver_device(cur, user, x_device_id)
    cur.execute(
        """UPDATE livre_driver_accounts
           SET current_latitude = NULL,
               current_longitude = NULL,
               location_updated_at = NULL,
               updated_at = NOW()
           WHERE user_id = %s AND active = TRUE
           RETURNING user_id""",
        (user["id"],),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=403, detail="La cuenta de conductor no está activa")
    cur.execute(
        """UPDATE livre_driver_device_sessions
           SET active = FALSE, revoked_at = NOW(), last_seen_at = NOW()
           WHERE user_id = %s AND device_id = %s AND active = TRUE""",
        (user["id"], x_device_id),
    )
    return {"status": "cleared"}


@router.post("/driver/trips/{trip_id}/location", response_model=DriverTrip)
def driver_update_location(
    trip_id: int,
    payload: LocationUpdate,
    cur=Depends(get_cursor_dep),
    user: dict = Depends(require_driver),
):
    """Stores GPS only for a trip assigned to the authenticated driver."""
    _require_current_driver_device(cur, user, payload.device_id)
    _driver_trip_or_404(cur, trip_id, user)
    cur.execute(
        """
        UPDATE livi_trips
        SET tracking_latitude = %s,
            tracking_longitude = %s,
            tracking_location_updated_at = NOW(),
            tracking_location_visible_at = NOW() + INTERVAL '15 seconds',
            updated_at = NOW()
        WHERE id = %s
        """,
        (payload.latitude, payload.longitude, trip_id),
    )
    # No se persisten consultas ni viajes rechazados. El historial empieza
    # cuando el viaje ya fue aceptado por el conductor.
    cur.execute(
        """
        INSERT INTO livre_trip_location_history
            (trip_id, driver_user_id, latitude, longitude)
        SELECT id, assigned_driver_user_id, %s, %s
        FROM livi_trips
        WHERE id = %s
          AND assigned_driver_user_id = %s
          AND status IN ('assigned', 'arriving', 'in_progress')
        """,
        (payload.latitude, payload.longitude, trip_id, user["id"]),
    )
    return _driver_trip(_driver_trip_or_404(cur, trip_id, user))


@router.get("/driver/tutorial")
def driver_tutorial_status(cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    """Indica si el conductor ya vio el tutorial de primer ingreso (guardado en su cuenta)."""
    cur.execute(
        "SELECT tutorial_seen_at FROM livre_driver_accounts WHERE user_id = %s AND active = TRUE",
        (user["id"],),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Conductor no encontrado")
    return {"seen": row["tutorial_seen_at"] is not None}


@router.post("/driver/tutorial/seen")
def driver_tutorial_mark_seen(cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    """Marca el tutorial como visto. Idempotente: conserva la primera fecha."""
    cur.execute(
        """UPDATE livre_driver_accounts
              SET tutorial_seen_at = COALESCE(tutorial_seen_at, NOW())
            WHERE user_id = %s AND active = TRUE""",
        (user["id"],),
    )
    return {"seen": True}
