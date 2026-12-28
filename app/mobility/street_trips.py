"""Viaje de la calle: el conductor levanta a alguien sin pedido previo y cobra lo que recorrió.

El viaje nace en curso (Livre Express) y sin destino. Los kilómetros salen del recorrido GPS que
ya se guarda para todos los viajes, y el precio usa el tarifario vigente: km × precio + costo fijo.
"""
import logging
import math
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.database import get_cursor_dep
from app.core.jwt import require_driver
from app.core.operational_events import record_trip_event
from app.integrations.historical_quote import FARE_SOURCE_COMMERCIAL, PREMIUM_SERVICE_TYPE_ID, commercial_fare, historical_options

log = logging.getLogger("uvicorn.error")
router = APIRouter(prefix="/mobility/driver/street-trips", tags=["mobility"])

SOURCE = "street"
PENDING_DESTINATION = "Se define al finalizar"
PASSENGER_NAME = "Pasajero de la calle"

MIN_STEP_M = 30        # con el auto parado el GPS "baila": menos que esto no es avance
SLOW_STEP_M = 60       # si además tardó en moverse está detenido o casi: se exige más
SLOW_AFTER_S = 15
MAX_SPEED_MPS = 45     # 162 km/h: un salto más rápido es un error del GPS
U_TURN_MPS = 18       # 65 km/h
GAP_SECONDS = 20       # hueco sin puntos: ese tramo se mide por calle, no en línea recta
GAP_METERS = 120
MAX_GAP_ROUTES = 25    # tramos que se consultan al mapa, los más largos primero
MATCH_URL = "https://router.project-osrm.org/match/v1/driving"
MATCH_POINTS = 90      # el servicio acepta hasta 100 puntos por pedido


def meters(a: dict, b: dict) -> float:
    lat1, lat2 = math.radians(a["latitude"]), math.radians(b["latitude"])
    dlat, dlng = lat2 - lat1, math.radians(b["longitude"] - a["longitude"])
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 6371000 * 2 * math.asin(min(1, math.sqrt(h)))


def _seconds(a: dict, b: dict) -> float:
    return (b["recorded_at"] - a["recorded_at"]).total_seconds()


def _turns_back(a: dict, b: dict, c: dict) -> bool:
    """El tramo b→c vuelve para atrás respecto de a→b."""
    ux, uy = b["longitude"] - a["longitude"], b["latitude"] - a["latitude"]
    vx, vy = c["longitude"] - b["longitude"], c["latitude"] - b["latitude"]
    k = math.cos(math.radians(b["latitude"])) ** 2
    dot = ux * vx * k + uy * vy
    return dot < -0.8 * math.sqrt((ux * ux * k + uy * uy) * (vx * vx * k + vy * vy))


def clean_path(points: list[dict]) -> list[dict]:
    """Puntos que representan avance real: sin temblor con el auto parado, saltos ni retrocesos falsos."""
    kept: list[dict] = []
    rejected = 0
    for point in sorted(points, key=lambda p: p["recorded_at"]):
        if not kept:
            kept.append(point)
            continue
        distance = meters(kept[-1], point)
        elapsed = _seconds(kept[-1], point)
        if distance < (SLOW_STEP_M if elapsed > SLOW_AFTER_S else MIN_STEP_M):
            continue
        # Varios "saltos" seguidos al mismo lugar no son un error: el equivocado era el anterior.
        if distance > MAX_SPEED_MPS * max(elapsed, 1) + 20 and rejected < 3:
            rejected += 1
            continue
        rejected = 0
        kept.append(point)
        # El teléfono manda la posición por dos caminos y a veces una llega atrasada: parece ir y volver.
        while len(kept) >= 3:
            a, b, c = kept[-3:]
            # Ida y vuelta: sólo es error si fue a una velocidad imposible para pegar la vuelta en U.
            jump = max(meters(a, b) / max(_seconds(a, b), 1), meters(b, c) / max(_seconds(b, c), 1)) > U_TURN_MPS
            spike = jump and _seconds(a, c) <= 40 and meters(a, b) + meters(b, c) > 2 * meters(a, c)
            late = (len(kept) >= 4 and _seconds(a, c) <= 25
                    and _turns_back(kept[-4], a, b) and _turns_back(a, b, c))
            if not (spike or late):
                break
            del kept[-2]
            if meters(kept[-2], kept[-1]) < MIN_STEP_M:
                del kept[-1]
    return kept


def _is_gap(a: dict, b: dict) -> bool:
    return _seconds(a, b) > GAP_SECONDS and meters(a, b) > GAP_METERS


def _path_meters(path: list[dict], street_km: Callable[[dict, dict], float] | None = None) -> float:
    legs = [meters(a, b) for a, b in zip(path, path[1:])]
    if street_km:
        gaps = sorted((i for i in range(len(legs)) if _is_gap(path[i], path[i + 1])), key=lambda i: -legs[i])
        for i in gaps[:MAX_GAP_ROUTES]:
            try:
                by_street = street_km(path[i], path[i + 1]) * 1000
                if legs[i] <= by_street <= legs[i] * (3 if legs[i] > 1000 else 2):
                    legs[i] = by_street
            except Exception as exc:  # noqa: BLE001 — sin mapa queda la línea recta
                log.warning("street_trip_gap_route error=%s", type(exc).__name__)
    return sum(legs)


def match_streets(path: list[dict]) -> float | None:
    """Metros por las calles que recorrió el auto, siguiendo todos sus puntos. None si el mapa no las reconoce."""
    import httpx

    start = int(path[0]["recorded_at"].timestamp())
    seconds: list[int] = []
    for point in path:  # el servicio exige horas crecientes
        at = int(point["recorded_at"].timestamp()) - start
        seconds.append(max(at, seconds[-1] + 1) if seconds else 0)
    try:
        response = httpx.get(
            f"{MATCH_URL}/" + ";".join(f"{p['longitude']:.6f},{p['latitude']:.6f}" for p in path),
            params={"overview": "false", "gaps": "ignore", "radiuses": ";".join(["20"] * len(path)),
                    "timestamps": ";".join(str(1_600_000_000 + s) for s in seconds)},
            headers={"User-Agent": "LivreCloud/1.0"}, timeout=5,
        )
        data = response.json() if response.status_code in (200, 400) else {}
        matchings = data.get("matchings") or []
        found = data.get("tracepoints") or []
        log.info("street_trip_match http=%s code=%s puntos=%s partes=%s sin_calle=%s metros=%.0f %s", response.status_code,
                 data.get("code"), len(path), len(matchings), sum(t is None for t in found),
                 sum(m["distance"] for m in matchings), str(data.get("message") or "")[:120])
        if data.get("code") != "Ok" or not found or found[0] is None or found[-1] is None:
            return None
        total = sum(float(m["distance"]) for m in matchings)
        # Si el mapa lo partió en varias partes, se suma lo que hay entre una y la siguiente.
        located = [(i, t["matchings_index"]) for i, t in enumerate(found) if t is not None]
        for (i, part), (j, following) in zip(located, located[1:]):
            if part != following:
                total += meters(path[i], path[j])
        return total
    except Exception as exc:  # noqa: BLE001 — sin mapa se usa el recorrido GPS
        log.warning("street_trip_match error=%s", type(exc).__name__)
        return None


def path_km(points: list[dict], street_km: Callable[[dict, dict], float] | None = None,
            match: Callable[[list[dict]], float | None] | None = None) -> float:
    """Kilómetros recorridos. Con `match` se miden sobre las calles del mapa; lo que no se reconozca, por el GPS."""
    path = clean_path(points)
    if not match or len(path) < 3:
        return round(_path_meters(path, street_km) / 1000, 2)
    chunks = [path[i:i + MATCH_POINTS] for i in range(0, len(path) - 1, MATCH_POINTS - 1)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        matched = list(pool.map(match, chunks))
    total, on_streets = 0.0, 0
    for chunk, by_street in zip(chunks, matched):
        gps = _path_meters(chunk)
        has_gap = any(_is_gap(a, b) for a, b in zip(chunk, chunk[1:]))
        # Muy distinto del GPS es una calle mal reconocida: ni se regala ni se cobra de más.
        if by_street is not None and gps * 0.93 <= by_street <= gps * (1.6 if has_gap else 1.15):
            total += by_street
            on_streets += 1
        else:
            total += _path_meters(chunk, street_km)
    log.info("street_trip_km gps_m=%.0f final_m=%.0f tramos=%s por_calle=%s", _path_meters(path), total, len(chunks), on_streets)
    return round(total / 1000, 2)


_TARIFF_CACHE: dict = {}


def street_tariff() -> dict[str, float]:
    """Precio por km y costo fijo de Livre Express, los mismos que usa la cotización."""
    if _TARIFF_CACHE.get("until", 0) > time.monotonic():
        return _TARIFF_CACHE["tariff"]
    options = historical_options(Decimal("1"))
    express = next(o for o in options if str(o["transportTypeId"]) == PREMIUM_SERVICE_TYPE_ID)
    per_km = Decimal(str(express["pricePerKm"]))
    thousand = next(o for o in historical_options(Decimal("1000")) if str(o["transportTypeId"]) == PREMIUM_SERVICE_TYPE_ID)
    tariff = {"price_per_km": float(per_km), "fixed_cost": float(Decimal(str(thousand["price"])) - per_km * 1000)}
    _TARIFF_CACHE.update(tariff=tariff, until=time.monotonic() + 60)
    return tariff


def fare_for(km: float, tariff: dict[str, float]) -> int:
    return int(Decimal(str(km)) * Decimal(str(tariff["price_per_km"])) + Decimal(str(tariff["fixed_cost"])) + Decimal("0.5"))


def _points(cur, trip_id: int, until: datetime | None = None) -> list[dict]:
    cur.execute(
        """SELECT latitude, longitude, recorded_at FROM livre_trip_location_history
            WHERE trip_id = %s AND recorded_at <= COALESCE(%s, NOW() + INTERVAL '1 minute')
            ORDER BY recorded_at, id""",
        (trip_id, until),
    )
    return [dict(row) for row in cur.fetchall()]


def meter(cur, trip_id: int) -> dict:
    """Contador en vivo para la app del conductor."""
    points = _points(cur, trip_id)
    tariff = street_tariff()
    km = path_km(points)
    last = clean_path(points)[-1] if points else None
    return {
        "km": km, "fare": fare_for(km, tariff), **tariff,
        "latitude": last["latitude"] if last else None, "longitude": last["longitude"] if last else None,
        "age_ms": max(0, int((datetime.now(timezone.utc) - points[-1]["recorded_at"]).total_seconds() * 1000)) if points else 0,
    }


def street_label(latitude: float, longitude: float) -> str | None:
    import httpx

    from app.integrations.google_maps import _short_label
    try:
        address = httpx.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": latitude, "lon": longitude, "format": "jsonv2", "zoom": 18, "addressdetails": 1, "accept-language": "es"},
            headers={"User-Agent": "LivreCloud/1.0"}, timeout=4,
        ).json().get("address") or {}
        return _short_label(address.get("road") or address.get("pedestrian"), address.get("house_number"),
                            address.get("city") or address.get("town") or address.get("village"))
    except Exception as exc:  # noqa: BLE001 — la calle es un dato de lectura: nunca frena el viaje
        log.warning("street_trip_address error=%s", type(exc).__name__)
        return None


def _add_point(cur, trip_id: int, driver_id: str, latitude: float, longitude: float, at: datetime) -> None:
    cur.execute(
        """INSERT INTO livre_trip_location_history (trip_id, driver_user_id, latitude, longitude, recorded_at)
           VALUES (%s, %s, %s, %s, %s)""",
        (trip_id, driver_id, latitude, longitude, at),
    )


def close_street_trip(cur, trip_id: int, driver_id: str, *, latitude: float | None = None, longitude: float | None = None,
                      finished_at: datetime | None = None, charged_fare: float | None = None) -> None:
    """Calcula km y precio y deja el viaje finalizado. No hace nada si ya no está en curso."""
    from app.integrations.google_maps import route_distance_km
    from app.mobility.address import short_address

    cur.execute(
        """SELECT origen, origen_latitude, origen_longitude, created_at FROM livi_trips
            WHERE id = %s AND assigned_driver_user_id = %s AND source = %s AND status = 'in_progress' FOR UPDATE""",
        (trip_id, driver_id, SOURCE),
    )
    trip = cur.fetchone()
    if not trip:
        return
    now = datetime.now(timezone.utc)
    end = max(min(finished_at or now, now), trip["created_at"])
    if latitude is not None and longitude is not None:
        _add_point(cur, trip_id, driver_id, latitude, longitude, end)
    # Terminó sin internet: lo que el auto anduvo después ya no es de este viaje.
    cur.execute("DELETE FROM livre_trip_location_history WHERE trip_id = %s AND recorded_at > %s", (trip_id, end))
    points = _points(cur, trip_id, end)
    km = path_km(points, route_distance_km, match_streets)
    fare = fare_for(km, street_tariff())
    if charged_fare is not None and charged_fare != fare:
        # Sin internet el precio lo dijo el teléfono y ya se cobró: vale ese, si es razonable.
        accepted = abs(charged_fare - fare) <= max(1000, fare * 0.25)
        log.warning("street_trip_offline_fare trip_id=%s phone=%s server=%s accepted=%s", trip_id, charged_fare, fare, accepted)
        if accepted:
            fare = charged_fare
    last = points[-1] if points else {"latitude": trip["origen_latitude"], "longitude": trip["origen_longitude"]}
    destination = street_label(last["latitude"], last["longitude"]) or "Fin del recorrido"
    origin = trip["origen"]
    if origin == "Punto de partida":
        origin = street_label(trip["origen_latitude"], trip["origen_longitude"]) or origin
    # Se cobra en mano lo que dice la pantalla: sin el descuento comercial de los pedidos.
    money = commercial_fare(Decimal(str(fare)), Decimal("0"), PREMIUM_SERVICE_TYPE_ID)
    cur.execute(
        """UPDATE livi_trips
              SET status = 'completed', origen = %s, origen_corta = %s, destino = %s, destino_corta = %s,
                  destino_latitude = %s, destino_longitude = %s, route_distance_km = %s,
                  fare = %s, original_fare = %s, discount_percentage = %s, discount_amount = %s,
                  final_fare = %s, fare_source = %s, updated_at = NOW()
            WHERE id = %s""",
        (origin, short_address(origin), destination, short_address(destination), last["latitude"], last["longitude"], km,
         money["original_fare"], money["original_fare"], money["discount_percentage"], money["discount_amount"],
         money["final_fare"], FARE_SOURCE_COMMERCIAL, trip_id),
    )
    log.info("street_trip_closed trip_id=%s km=%s fare=%s points=%s", trip_id, km, fare, len(points))


class StreetTripStart(BaseModel):
    device_id: str = Field(min_length=8, max_length=100)
    # Identifica el toque: si se corta internet y la app reintenta, no crea otro viaje.
    request_id: str = Field(min_length=8, max_length=100)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class StreetTripFinish(BaseModel):
    device_id: str = Field(min_length=8, max_length=100)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    # Hace cuánto terminó: distinto de cero si finalizó sin internet.
    age_ms: int = Field(default=0, ge=0, le=24 * 60 * 60 * 1000)
    charged_fare: float | None = Field(default=None, gt=0)


@router.post("/start", status_code=201)
def start_street_trip(payload: StreetTripStart, cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    from app.maintenance.demo_accounts import is_demo_driver
    from app.mobility.address import short_address
    from app.mobility.router import _driver_trip, _driver_trip_or_404, _require_current_driver_device

    _require_current_driver_device(cur, user, payload.device_id)
    # Bloquea al conductor: dos toques seguidos no pueden abrir dos viajes.
    cur.execute("SELECT operational_status FROM livre_driver_accounts WHERE user_id = %s AND active = TRUE FOR UPDATE", (user["id"],))
    account = cur.fetchone()
    if not account:
        raise HTTPException(status_code=403, detail="La cuenta de conductor no está activa")
    conversation_id = f"street-{user['id']}-{payload.request_id}"
    cur.execute("SELECT id FROM livi_trips WHERE conversation_id = %s", (conversation_id,))
    existing = cur.fetchone()
    if existing:
        return _driver_trip(_driver_trip_or_404(cur, existing["id"], user, include_terminal=True))
    if account["operational_status"] == "out_of_service":
        raise HTTPException(status_code=409, detail="Estás fuera de servicio: ponete Disponible para iniciar un viaje")
    cur.execute(
        """SELECT 1 FROM livi_trips
            WHERE assigned_driver_user_id = %s
              AND (status IN ('arriving', 'in_progress') OR (status = 'assigned' AND scheduled_at IS NULL)) LIMIT 1""",
        (user["id"],),
    )
    if cur.fetchone():
        raise HTTPException(status_code=409, detail="Ya tenés un viaje en curso: terminalo antes de iniciar otro")
    origin = street_label(payload.latitude, payload.longitude) or "Punto de partida"
    cur.execute(
        """INSERT INTO livi_trips
               (conversation_id, origen, destino, origen_corta, destino_corta, origen_latitude, origen_longitude,
                whatsapp_user, whatsapp_phone, passenger_name, tracking_token, service_type_id, activity_type, source,
                status, payment_method, assigned_driver_user_id, tracking_driver_name, tracking_plate,
                tracking_vehicle_model, tracking_vehicle_color, tracking_latitude, tracking_longitude,
                tracking_location_updated_at, created_at, updated_at)
           SELECT %s, %s, %s, %s, %s, %s, %s, '', '', %s, %s, %s, %s, %s, 'in_progress', 'cash',
                  u.id, u.name, dv.vehicle_label, cv.model, cv.color, %s, %s, NOW(), NOW(), NOW()
             FROM livre_users u
             LEFT JOIN livre_driver_vehicles dv ON dv.driver_user_id = u.id AND dv.is_primary = TRUE
             LEFT JOIN livre_crm_vehicles cv ON UPPER(cv.plate) = UPPER(dv.vehicle_label)
            WHERE u.id = %s
            LIMIT 1
        RETURNING id, created_at""",
        (conversation_id, origin, PENDING_DESTINATION, short_address(origin), PENDING_DESTINATION,
         payload.latitude, payload.longitude, PASSENGER_NAME, secrets.token_urlsafe(32), PREMIUM_SERVICE_TYPE_ID,
         "test" if is_demo_driver(user["id"]) else "real", SOURCE, payload.latitude, payload.longitude, user["id"]),
    )
    trip = cur.fetchone()
    _add_point(cur, trip["id"], user["id"], payload.latitude, payload.longitude, trip["created_at"])
    record_trip_event(cur, trip_id=trip["id"], actor_user_id=user["id"], actor_role="driver",
                      event_type="street_trip_started", new_status="in_progress")
    return _driver_trip({**_driver_trip_or_404(cur, trip["id"], user), "meter": meter(cur, trip["id"])})


@router.post("/{trip_id}/finish")
def finish_street_trip(trip_id: int, payload: StreetTripFinish, cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    """Finaliza y devuelve cuánto cobrar. Si ya estaba finalizado, devuelve el mismo resultado."""
    from app.mobility.router import _driver_trip, _driver_trip_or_404, _require_current_driver_device

    _require_current_driver_device(cur, user, payload.device_id)
    trip = _driver_trip_or_404(cur, trip_id, user, include_terminal=True)
    if trip.get("source") != SOURCE:
        raise HTTPException(status_code=409, detail="Ese viaje no es de la calle")
    if trip["status"] == "in_progress":
        close_street_trip(
            cur, trip_id, user["id"], latitude=payload.latitude, longitude=payload.longitude,
            finished_at=datetime.now(timezone.utc) - timedelta(milliseconds=payload.age_ms),
            charged_fare=payload.charged_fare if payload.age_ms else None,
        )
        record_trip_event(cur, trip_id=trip_id, actor_user_id=user["id"], actor_role="driver",
                          event_type="status_changed", previous_status="in_progress", new_status="completed")
        trip = _driver_trip_or_404(cur, trip_id, user, include_terminal=True)
    return _driver_trip(trip)
