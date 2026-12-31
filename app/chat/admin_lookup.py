"""Consultas de solo lectura para Livi IA (texto y voz comparten esta capa).

Cada función devuelve texto listo para entrar al contexto del LLM. Nunca escribe.
Si algo falla, devuelve cadena vacía y deja registro en logs: el chat no se corta.
"""

import re
import time
import unicodedata
from zoneinfo import ZoneInfo

import httpx

from app.core.database import get_cursor
from app.core.names import display_name

_STOPWORDS = {
    "que", "qué", "quien", "quién", "cual", "cuál", "como", "cómo", "donde", "dónde",
    "auto", "maneja", "conduce", "chofer", "choferes", "conductor", "conductores",
    "vehiculo", "vehículo", "vehiculos", "vehículos", "patente", "patentes", "dueño", "dueno",
    "propietario", "propietarios", "comision", "comisión", "comisiones", "tarifa", "tarifas",
    "precio", "cuanto", "cuánto", "cuantos", "cuántos", "del", "los", "las", "una", "uno",
    "para", "por", "con", "sin", "sobre", "dame", "decime", "mostrame", "quiero", "saber",
    "el", "la", "de", "y", "o", "en", "es", "son", "hay", "tiene", "tengo", "sabes", "sabés",
    "me", "te", "se", "lo", "al", "un", "a", "su", "sus", "mi", "tu",
}

# Mismo criterio que el panel: disponible es quien lo marcó, tiene la app conectada y no está en un viaje.
_ONLINE = "COALESCE(a.location_updated_at >= NOW() - INTERVAL '2 minutes', FALSE)"
_ON_TRIP = """EXISTS (SELECT 1 FROM livi_trips busy WHERE busy.assigned_driver_user_id = a.user_id
    AND busy.status IN ('assigned', 'arriving', 'in_progress') AND busy.created_at >= NOW() - INTERVAL '12 hours')"""
AVAILABLE_NOW = f"(a.operational_status = 'available' AND {_ONLINE} AND NOT {_ON_TRIP})"
EFFECTIVE_STATUS = f"""(CASE WHEN {_ON_TRIP} THEN 'en viaje' WHEN a.operational_status = 'out_of_service' THEN 'fuera de servicio'
    WHEN NOT {_ONLINE} THEN 'sin conexión' WHEN a.operational_status = 'available' THEN 'disponible' ELSE 'no disponible' END)"""


_LOCAL_TZ = ZoneInfo("America/Argentina/Buenos_Aires")


def _hora(moment, missing: str = "") -> str:
    """Fecha y hora de Argentina; la base guarda en UTC."""
    return moment.astimezone(_LOCAL_TZ).strftime("%d/%m %H:%M") if moment else missing


def _ai(expr: str) -> str:
    """Compara sin acentos ni mayúsculas: Pérez y perez son lo mismo."""
    return f"translate(lower({expr}), 'áéíóúüñ', 'aeiouun')"


_PLATE_RE = re.compile(r"\b([A-Za-z]{2,3})\s?-?\s?(\d{3})\s?-?\s?([A-Za-z]{0,2})\b")


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def _words(text: str) -> list[str]:
    out = []
    for raw in re.findall(r"[A-Za-zÁÉÍÓÚÑáéíóúñ0-9]+", text or ""):
        token = _norm(raw)
        if len(token) >= 3 and token not in _STOPWORDS:
            out.append(token)
    return list(dict.fromkeys(out))


def _plates(text: str) -> list[str]:
    found = []
    for m in _PLATE_RE.finditer(text or ""):
        plate = "".join(m.groups()).upper()
        found.append(plate)
    return list(dict.fromkeys(found))


def _fmt_vehicle(row: dict) -> str:
    parts = [str(row.get("plate") or "sin patente")]
    desc = " ".join(str(x) for x in [row.get("brand"), row.get("model")] if x)
    if desc:
        parts.append(desc)
    if row.get("year"):
        parts.append(str(row["year"]))
    if row.get("color"):
        parts.append(str(row["color"]))
    if row.get("vehicle_type"):
        parts.append(f"tipo {row['vehicle_type']}")
    return ", ".join(parts)


def find_drivers(query: str) -> str:
    words = _words(query)
    if not words:
        return ""
    try:
        where = " AND ".join([f"{_ai('u.name')} LIKE %s"] * len(words))
        params = [f"%{w}%" for w in words]  # _words ya viene sin acentos
        with get_cursor() as cur:
            cur.execute(
                f"""
                SELECT a.user_id, u.name, a.active, {EFFECTIVE_STATUS} AS operational_status,
                       dp.vehicle_owner_id
                  FROM livre_driver_accounts a
                  JOIN livre_users u ON u.id = a.user_id
                  LEFT JOIN livre_crm_driver_profiles dp ON dp.driver_user_id = a.user_id
                 WHERE {where}
                 ORDER BY u.name NULLS LAST
                 LIMIT 5
                """,
                params,
            )
            drivers = cur.fetchall()
            lines = []
            for d in drivers:
                cur.execute(
                    """
                    SELECT dv.vehicle_label, dv.is_primary,
                           cv.plate, cv.brand, cv.model, cv.year, cv.color, cv.vehicle_type
                      FROM livre_driver_vehicles dv
                      LEFT JOIN livre_crm_vehicles cv ON UPPER(cv.plate) = UPPER(dv.vehicle_label)
                     WHERE dv.driver_user_id = %s
                     ORDER BY dv.is_primary DESC NULLS LAST, dv.vehicle_label
                    """,
                    (d["user_id"],),
                )
                vehicles = cur.fetchall()
                owner_name = None
                if d.get("vehicle_owner_id"):
                    cur.execute(
                        "SELECT first_name, last_name FROM livre_crm_vehicle_owners WHERE id = %s",
                        (d["vehicle_owner_id"],),
                    )
                    o = cur.fetchone()
                    if o:
                        owner_name = f"{o['first_name']} {o['last_name']}".strip()
                veh_txt = "; ".join(
                    (_fmt_vehicle(v) if v.get("brand") or v.get("model") else f"patente {v['vehicle_label']} (sin ficha)")
                    for v in vehicles
                ) or "sin vehículo vinculado"
                state = "activo" if d.get("active") else "inactivo"
                line = f"- Chofer: {d['name']} ({state}). Vehículos: {veh_txt}."
                if owner_name:
                    line += f" Propietario: {owner_name}."
                lines.append(line)
        if not lines:
            return ""
        return "Choferes que coinciden con la consulta:\n" + "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP drivers error: {exc}", flush=True)
        return ""


def find_vehicles(query: str) -> str:
    plates = _plates(query)
    words = _words(query)
    try:
        with get_cursor() as cur:
            rows = []
            if plates:
                cur.execute(
                    """
                    SELECT v.plate, v.brand, v.model, v.year, v.color, v.vehicle_type,
                           o.first_name, o.last_name
                      FROM livre_crm_vehicles v
                      LEFT JOIN livre_crm_vehicle_owners o ON o.id = v.owner_id
                     WHERE UPPER(v.plate) = ANY(%s)
                     LIMIT 10
                    """,
                    (plates,),
                )
                rows = cur.fetchall()
            if not rows and words:
                where = " AND ".join([f"({_ai('v.brand')} LIKE %s OR {_ai('v.model')} LIKE %s OR v.plate ILIKE %s)"] * len(words))
                params = [x for w in words for x in (f"%{w}%", f"%{w}%", f"%{w}%")]
                cur.execute(
                    f"""
                    SELECT v.plate, v.brand, v.model, v.year, v.color, v.vehicle_type,
                           o.first_name, o.last_name
                      FROM livre_crm_vehicles v
                      LEFT JOIN livre_crm_vehicle_owners o ON o.id = v.owner_id
                     WHERE {where}
                     ORDER BY v.plate
                     LIMIT 10
                    """,
                    params,
                )
                rows = cur.fetchall()
        if not rows:
            return ""
        lines = []
        for r in rows:
            owner = f" Propietario: {r['first_name']} {r['last_name']}." if r.get("first_name") else ""
            lines.append(f"- {_fmt_vehicle(r)}.{owner}")
        return "Vehículos que coinciden con la consulta:\n" + "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP vehicles error: {exc}", flush=True)
        return ""


def find_owners(query: str) -> str:
    words = _words(query)
    if not words:
        return ""
    try:
        where = " AND ".join([f"({_ai('o.first_name')} LIKE %s OR {_ai('o.last_name')} LIKE %s)"] * len(words))
        params = [x for w in words for x in (f"%{w}%", f"%{w}%")]
        with get_cursor() as cur:
            cur.execute(
                f"""
                SELECT o.id, o.first_name, o.last_name, o.phone,
                       COUNT(v.id) AS vehicle_count
                  FROM livre_crm_vehicle_owners o
                  LEFT JOIN livre_crm_vehicles v ON v.owner_id = o.id
                 WHERE {where}
                 GROUP BY o.id, o.first_name, o.last_name, o.phone
                 ORDER BY o.last_name, o.first_name
                 LIMIT 5
                """,
                params,
            )
            rows = cur.fetchall()
        if not rows:
            return ""
        lines = [
            f"- {r['first_name']} {r['last_name']}, {r['vehicle_count']} vehículo(s)"
            + (f", tel. {r['phone']}" if r.get("phone") else "")
            for r in rows
        ]
        return "Propietarios que coinciden con la consulta:\n" + "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP owners error: {exc}", flush=True)
        return ""


def commissions_summary() -> str:
    try:
        with get_cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS trips,
                       COALESCE(SUM(total), 0) AS total,
                       COALESCE(SUM(commission), 0) AS commission,
                       COUNT(*) FILTER (WHERE settled_at IS NULL) AS pending
                  FROM livre_crm_commissions
                 WHERE created_at >= date_trunc('month', now())
                """
            )
            r = cur.fetchone()
        if not r or not r["trips"]:
            return "Comisiones de este mes: sin registros."
        return (
            f"Comisiones de este mes: {r['trips']} viaje(s), total {r['total']}, "
            f"comisión {r['commission']}, pendientes de liquidar {r['pending']}."
        )
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP commissions error: {exc}", flush=True)
        return ""


def tariff_summary() -> str:
    try:
        with get_cursor() as cur:
            cur.execute(
                """
                SELECT rate_id, premium_price_per_km, premium_fixed_cost, ahorro_discount_percentage
                  FROM livre_tariff_configuration WHERE id = 1
                """
            )
            r = cur.fetchone()
        if not r:
            return ""
        return (
            f"Tarifa configurada: rate_id {r['rate_id']}, premium por km {r['premium_price_per_km']}, "
            f"costo fijo premium {r['premium_fixed_cost']}, descuento ahorro {r['ahorro_discount_percentage']}%."
        )
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP tariff error: {exc}", flush=True)
        return ""


_COMMISSION_RE = re.compile(r"comisi", re.I)
_TARIFF_RE = re.compile(r"tarifa|precio|premium|descuento", re.I)


def admin_context(query: str) -> str:
    """Bloque de datos verificados para el contexto del LLM. Vacío si no hay nada útil."""
    if not query:
        return ""
    blocks = []
    if _plates(query):
        blocks.append(find_vehicles(query))
    drivers = find_drivers(query)
    if drivers:
        blocks.append(drivers)
    if not _plates(query) and not drivers:
        blocks.append(find_owners(query))
        blocks.append(find_vehicles(query))
    if _COMMISSION_RE.search(query):
        blocks.append(commissions_summary())
    if _TARIFF_RE.search(query):
        blocks.append(tariff_summary())
    text = "\n\n".join(b for b in blocks if b)
    return text


# ── Herramientas de solo lectura que el modelo puede llamar (Gemini functionDeclarations) ──

TOOL_SPECS = [
    {
        "name": "buscar_chofer",
        "description": "Busca choferes por nombre (parcial, sin importar tildes). Devuelve su estado, vehículos asignados y propietario.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"nombre": {"type": "STRING", "description": "Nombre y/o apellido del chofer"}},
            "required": ["nombre"],
        },
    },
    {
        "name": "buscar_vehiculo",
        "description": "Busca vehículos por patente, marca o modelo. Devuelve ficha técnica y propietario.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"texto": {"type": "STRING", "description": "Patente (ej. AB123CD), marca o modelo"}},
            "required": ["texto"],
        },
    },
    {
        "name": "buscar_propietario",
        "description": "Busca propietarios de vehículos por nombre o apellido.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"nombre": {"type": "STRING", "description": "Nombre o apellido del propietario"}},
            "required": ["nombre"],
        },
    },
    {
        "name": "resumen_comisiones_mes",
        "description": "Totales de comisiones del mes en curso: viajes, total facturado, comisión y pendientes de liquidar.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "ver_tarifa",
        "description": "Tarifa configurada: rate, precio premium por km, costo fijo y descuento ahorro.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
]


def execute_tool(name: str, args: dict) -> str:
    if name == "buscar_chofer":
        return find_drivers(str(args.get("nombre", ""))) or "No hay choferes que coincidan con ese nombre."
    if name == "buscar_vehiculo":
        return find_vehicles(str(args.get("texto", ""))) or "No hay vehículos que coincidan con ese dato."
    if name == "buscar_propietario":
        return find_owners(str(args.get("nombre", ""))) or "No hay propietarios que coincidan con ese nombre."
    if name == "resumen_comisiones_mes":
        return commissions_summary()
    if name == "ver_tarifa":
        return tariff_summary() or "No hay tarifa configurada."
    return f"Herramienta desconocida: {name}"


# ── Ubicación en vivo y viajes activos (solo lectura) ──

_STREET_CACHE: dict[tuple, tuple[float, str]] = {}


def _nearest_street(lat: float, lon: float) -> str | None:
    """Calle más cercana a una coordenada (OpenStreetMap). Cacheado 10 min para no pegarle seguido."""
    key = (round(float(lat), 4), round(float(lon), 4))
    cached = _STREET_CACHE.get(key)
    if cached and cached[0] > time.time():
        return cached[1]
    try:
        response = httpx.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": lat, "lon": lon, "format": "jsonv2", "zoom": 18, "addressdetails": 1, "accept-language": "es"},
            headers={"User-Agent": "LivreCloud/1.0 (operaciones)"},
            timeout=8,
        )
        data = response.json()
        address = data.get("address", {}) or {}
        road = address.get("road") or address.get("pedestrian") or address.get("footway")
        if road and address.get("house_number"):
            road = f"{road} {address['house_number']}"
        area = address.get("neighbourhood") or address.get("suburb") or address.get("city_district")
        label = (f"{road}" + (f", {area}" if area else "")) if road else (data.get("display_name") or None)
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP reverse geocode error: {exc}", flush=True)
        label = None
    if label:
        _STREET_CACHE[key] = (time.time() + 600, label)
    return label


def _nearby_roads(lat: float, lon: float) -> list[str]:
    """Calles que aparecen en el punto y alrededor (~30 m), sin repetir."""
    roads: list[str] = []
    for dlat, dlon in ((0, 0), (0.0003, 0), (0, 0.0003)):
        label = _nearest_street(lat + dlat, lon + dlon)
        if label and label not in roads:
            roads.append(label)
    return roads


def driver_location(query: str) -> str:
    words = _words(query)
    if not words:
        return ""
    try:
        where = " AND ".join([f"{_ai('u.name')} LIKE %s"] * len(words))
        with get_cursor() as cur:
            cur.execute(
                f"""
                SELECT u.name, a.active, {EFFECTIVE_STATUS} AS operational_status,
                       a.current_latitude, a.current_longitude, a.location_updated_at
                  FROM livre_driver_accounts a
                  JOIN livre_users u ON u.id = a.user_id
                 WHERE {where}
                 ORDER BY u.name NULLS LAST
                 LIMIT 5
                """,
                [f"%{w}%" for w in words],
            )
            rows = cur.fetchall()
        if not rows:
            return ""
        lines = []
        for r in rows:
            if r["current_latitude"] is None:
                pos = "sin ubicación reportada"
            else:
                when = _hora(r.get("location_updated_at"), "hora desconocida")
                pos = f"lat {r['current_latitude']}, lon {r['current_longitude']} (última actualización {when})"
            state = "activo" if r.get("active") else "inactivo"
            if r["current_latitude"] is not None:
                roads = _nearby_roads(float(r["current_latitude"]), float(r["current_longitude"]))
                if roads:
                    if len(roads) >= 2:
                        pos += (f"; calles próximas: {', '.join(roads[:3])} "
                                f"(probablemente sobre {roads[0]} entre {roads[1]} y otra cercana; no tengo la altura exacta)")
                    else:
                        pos += f"; calle más cercana: {roads[0]} (sin cruce identificado)"
            lines.append(f"- {r['name']} ({state}, estado {r.get('operational_status') or 'sin dato'}): {pos}.")
        return "Ubicación de choferes que coinciden:\n" + "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP location error: {exc}", flush=True)
        return ""


def active_trips(query: str = "") -> str:
    words = _words(query)
    try:
        with get_cursor() as cur:
            if words:
                where = " AND ".join([f"({_ai('t.tracking_driver_name')} LIKE %s)"] * len(words))
                cur.execute(
                    f"""
                    SELECT t.id, t.status, t.origen, t.destino, t.tracking_driver_name, t.tracking_plate, t.source, t.route_distance_km
                      FROM livi_trips t
                     WHERE t.status NOT IN ('completed', 'cancelled') AND {where}
                     ORDER BY t.updated_at DESC NULLS LAST LIMIT 10
                    """,
                    [f"%{w}%" for w in words],
                )
            else:
                cur.execute(
                    """
                    SELECT t.id, t.status, t.origen, t.destino, t.tracking_driver_name, t.tracking_plate, t.source, t.route_distance_km
                      FROM livi_trips t
                     WHERE t.status NOT IN ('completed', 'cancelled')
                     ORDER BY t.updated_at DESC NULLS LAST LIMIT 10
                    """
                )
            rows = cur.fetchall()
        if not rows:
            return "No hay viajes activos que coincidan."
        lines = [
            f"- Viaje {r['id']}: {r['status']}; {r.get('origen') or '?'} → {r.get('destino') or '?'}; "
            f"chofer {r.get('tracking_driver_name') or 'sin asignar'}, patente {r.get('tracking_plate') or 'sin dato'}{_street_note(r)}."
            for r in rows
        ]
        return "Viajes activos:\n" + "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP active trips error: {exc}", flush=True)
        return ""


TOOL_SPECS += [
    {
        "name": "ubicacion_chofer",
        "description": "Dónde está un chofer ahora (última posición GPS reportada por su APK), con estado y hora de la última actualización.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"nombre": {"type": "STRING", "description": "Nombre o apellido del chofer"}},
            "required": ["nombre"],
        },
    },
    {
        "name": "viajes_activos",
        "description": "Viajes en curso o pendientes (no completados ni cancelados), opcionalmente filtrados por chofer.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"chofer": {"type": "STRING", "description": "Nombre del chofer (opcional)"}},
        },
    },
]

_execute_base = execute_tool


def execute_tool(name: str, args: dict) -> str:  # noqa: F811  (extiende el ejecutor base)
    if name == "ubicacion_chofer":
        return driver_location(str(args.get("nombre", ""))) or "No hay choferes que coincidan con ese nombre."
    if name == "viajes_activos":
        return active_trips(str(args.get("chofer", "") or ""))
    return _execute_base(name, args)


def trip_detail(trip_id: int) -> str:
    try:
        with get_cursor() as cur:
            cur.execute(
                """
                SELECT t.id, t.status, t.origen, t.destino, t.updated_at, t.created_at,
                       t.assigned_driver_user_id, t.tracking_driver_name, t.tracking_plate,
                       t.source, t.route_distance_km, t.original_fare,
                       u.name AS assigned_driver_name
                  FROM livi_trips t
                  LEFT JOIN livre_users u ON u.id = t.assigned_driver_user_id
                 WHERE t.id = %s
                """,
                (int(trip_id),),
            )
            t = cur.fetchone()
            if not t:
                return f"No existe el viaje {trip_id}."
            cur.execute(
                """
                SELECT e.event_type, e.actor_role, e.previous_status, e.new_status, e.created_at,
                       COALESCE(u.name, e.actor_user_id) AS actor
                  FROM livre_trip_audit_events e
                  LEFT JOIN livre_users u ON u.id = e.actor_user_id
                 WHERE e.trip_id = %s
                 ORDER BY e.created_at DESC
                 LIMIT 8
                """,
                (int(trip_id),),
            )
            events = cur.fetchall()
        driver = t.get("assigned_driver_name") or t.get("tracking_driver_name") or "nadie todavía"
        lines = [
            f"Viaje {t['id']}: estado {_STATE_LABEL.get(t['status'], t['status'])}; {t.get('origen') or '?'} → {t.get('destino') or '?'}.",
            f"Chofer asignado: {driver}" + (f", patente {t['tracking_plate']}" if t.get("tracking_plate") else "") + ".",
            f"Última actualización: {_hora(t.get('updated_at'), 'sin dato')}.",
        ]
        if t.get("source") == "street":
            lines.insert(1, "Viaje de la calle: el chofer levantó al pasajero sin pedido previo"
                         + (f"; {t['route_distance_km']} km, ARS {t['original_fare']}." if t.get("original_fare") is not None else "."))
        if events:
            lines.append("Historial reciente:")
            for e in events:
                change = f" ({e['previous_status']} → {e['new_status']})" if e.get("new_status") else ""
                lines.append(f"- {_hora(e.get('created_at'))}: {e['event_type']}{change}, por {e['actor_role']} {e['actor'] or ''}".rstrip())
        else:
            lines.append("Sin eventos de auditoría registrados para este viaje.")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP trip detail error: {exc}", flush=True)
        return "No pude leer el detalle del viaje."


TOOL_SPECS.append({
    "name": "detalle_viaje",
    "description": "Detalle de un viaje por número: estado, chofer que lo aceptó o tiene asignado, y su historial de eventos (quién hizo qué y cuándo).",
    "parameters": {
        "type": "OBJECT",
        "properties": {"viaje_id": {"type": "INTEGER", "description": "Número de viaje"}},
        "required": ["viaje_id"],
    },
})

_execute_with_detail = execute_tool


def execute_tool(name: str, args: dict) -> str:  # noqa: F811
    if name == "detalle_viaje":
        return trip_detail(int(args.get("viaje_id")))
    return _execute_with_detail(name, args)


# ── Gestión de viajes, operaciones y listados (solo lectura) ──

_STATE_MAP = {
    "asignar": ("searching", "pending"), "para asignar": ("searching", "pending"), "buscando": ("searching", "pending"),
    "pendiente": ("searching", "pending"), "pendientes": ("searching", "pending"), "sin asignar": ("searching", "pending"), "sin chofer": ("searching", "pending"),
    "en curso": ("assigned", "arriving", "in_progress"), "curso": ("assigned", "arriving", "in_progress"),
    "programados": ("scheduled",), "programado": ("scheduled",),
    "conflicto": ("conflict",), "en conflicto": ("conflict",),
    "perdidos": ("lost",), "perdido": ("lost",),
    "cancelados": ("cancelled",), "cancelado": ("cancelled",),
    "finalizados": ("completed",), "finalizado": ("completed",), "completados": ("completed",),
}
_STATE_LABEL = {"searching": "para asignar", "pending": "para asignar", "assigned": "asignado", "arriving": "yendo a buscar",
                "in_progress": "en curso", "scheduled": "programado", "conflict": "en conflicto", "lost": "perdido",
                "cancelled": "cancelado", "completed": "finalizado"}


def _street_note(trip: dict) -> str:
    """Aclara que el viaje lo levantó el chofer en la calle, sin pedido previo."""
    if trip.get("source") != "street":
        return ""
    km = f", {trip['route_distance_km']} km recorridos" if trip.get("route_distance_km") is not None else ""
    return f"; VIAJE DE LA CALLE{km}"


def list_trips(estado: str = "", desde: str = "", hasta: str = "", limite: int = 15) -> str:
    estado = _norm(estado or "").strip()
    statuses = _STATE_MAP.get(estado)
    if estado and not statuses:
        return ("No reconozco el estado '" + estado + "'. Estados válidos: para asignar (pendientes), en curso, "
                "programados, en conflicto, perdidos, cancelados, finalizados.")
    where, params = ["1=1"], []
    if statuses:
        where.append("t.status = ANY(%s)")
        params.append(list(statuses))
    if desde:
        where.append("t.created_at >= %s::date::timestamp AT TIME ZONE 'America/Argentina/Buenos_Aires'")
        params.append(desde)
    if hasta:
        where.append("t.created_at < (%s::date + interval '1 day') AT TIME ZONE 'America/Argentina/Buenos_Aires'")
        params.append(hasta)
    if not desde and not hasta:
        where.append("t.created_at >= now() - interval '15 days'")
    try:
        with get_cursor() as cur:
            cur.execute(f"SELECT t.status, COUNT(*) AS n, COALESCE(SUM(COALESCE(t.original_fare, t.fare)), 0) AS total FROM livi_trips t WHERE {' AND '.join(where)} GROUP BY t.status", params)
            counts = cur.fetchall()
            cur.execute(
                f"""SELECT t.id, t.status, t.origen, t.destino, t.created_at, t.scheduled_at,
                           COALESCE(t.original_fare, t.fare) AS total,
                           t.service_type_name, t.source, t.route_distance_km, COALESCE(u.name, t.tracking_driver_name) AS driver
                      FROM livi_trips t LEFT JOIN livre_users u ON u.id = t.assigned_driver_user_id
                     WHERE {' AND '.join(where)} ORDER BY t.created_at DESC LIMIT %s""",
                params + [max(1, min(int(limite or 15), 40))],
            )
            rows = cur.fetchall()
        period = f"del {desde or 'inicio'} al {hasta or 'hoy'}" if (desde or hasta) else "últimos 15 días"
        total = sum(c["n"] for c in counts)
        summary = ", ".join(f"{_STATE_LABEL.get(c['status'], c['status'])}: {c['n']}" for c in counts) or "ninguno"
        billed = sum(c["total"] for c in counts if c["status"] in ("completed", "done"))
        lines = [f"Viajes ({period}{', estado ' + estado if statuses else ''}): {total}. Por estado: {summary}. Facturado en finalizados: ARS {billed}."]
        for r in rows:
            when = _hora(r.get("created_at"))
            lines.append(f"- #{r['id']} {when} {_STATE_LABEL.get(r['status'], r['status'])}: {r.get('origen') or '?'} → {r.get('destino') or '?'}"
                         f"; {r.get('service_type_name') or ''} ARS {r.get('total') or '-'}; chofer {display_name(r.get('driver')) or 'sin asignar'}{_street_note(r)}")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP list trips error: {exc}", flush=True)
        return "No pude leer los viajes."


def operations_summary() -> str:
    try:
        with get_cursor() as cur:
            cur.execute("""SELECT
                COUNT(*) FILTER (WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'America/Argentina/Buenos_Aires') AT TIME ZONE 'America/Argentina/Buenos_Aires') AS thoy,
                COUNT(*) FILTER (WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'America/Argentina/Buenos_Aires') AT TIME ZONE 'America/Argentina/Buenos_Aires' AND status = 'completed') AS choy,
                COALESCE(SUM(COALESCE(original_fare, fare)) FILTER (WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'America/Argentina/Buenos_Aires') AT TIME ZONE 'America/Argentina/Buenos_Aires' AND status = 'completed'), 0) AS fhoy,
                COUNT(*) FILTER (WHERE created_at >= now() - interval '24 hours') AS t24,
                COUNT(*) FILTER (WHERE created_at >= now() - interval '24 hours' AND status = 'completed') AS c24,
                COUNT(*) FILTER (WHERE created_at >= now() - interval '24 hours' AND status = 'cancelled') AS x24,
                COUNT(*) FILTER (WHERE created_at >= now() - interval '15 days') AS t15,
                COUNT(*) FILTER (WHERE created_at >= now() - interval '15 days' AND status = 'completed') AS c15,
                COALESCE(SUM(COALESCE(original_fare, fare)) FILTER (WHERE created_at >= now() - interval '15 days' AND status = 'completed'), 0) AS f15,
                COUNT(*) FILTER (WHERE status IN ('searching','pending')) AS open_unassigned,
                COUNT(*) FILTER (WHERE status IN ('assigned','arriving','in_progress')) AS running,
                COUNT(*) FILTER (WHERE status = 'scheduled') AS scheduled,
                COUNT(*) FILTER (WHERE status = 'conflict') AS conflict
              FROM livi_trips""")
            t = cur.fetchone()
            cur.execute(f"""SELECT
                COUNT(*) FILTER (WHERE active) AS active,
                COUNT(*) FILTER (WHERE a.active AND {AVAILABLE_NOW}) AS available,
                COUNT(*) FILTER (WHERE active AND location_updated_at >= now() - interval '2 minutes') AS on_map
              FROM livre_driver_accounts a""")
            d = cur.fetchone()
            wa, crm = _source_clause()
            cur.execute(f"""SELECT COUNT(*) FILTER (WHERE {wa}) AS wa24, COUNT(*) FILTER (WHERE {crm}) AS crm24,
                                     COUNT(*) FILTER (WHERE t.source = 'street') AS st24
                              FROM livi_trips t WHERE t.created_at >= now() - interval '24 hours'""")
            ch = cur.fetchone()
        return (f"Canales últimas 24 h: WhatsApp {ch['wa24']}, CRM/web {ch['crm24']}, viajes de la calle {ch['st24']}. "
                f"Últimas 24 h: {t['t24']} viajes ({t['c24']} finalizados, {t['x24']} cancelados). "
                f"Hoy desde las 00:00: {t['thoy']} viajes, {t['choy']} finalizados, facturado ARS {t['fhoy']}. "
                f"Últimos 15 días: {t['t15']} viajes, {t['c15']} finalizados, facturado ARS {t['f15']}. "
                f"Ahora: {t['open_unassigned']} para asignar, {t['running']} en curso, {t['scheduled']} programados, {t['conflict']} en conflicto. "
                f"Choferes: {d['active']} activos, {d['available']} disponibles, {d['on_map']} visibles en el mapa.")
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP ops error: {exc}", flush=True)
        return "No pude leer el resumen operativo."


def list_entities(tipo: str, texto: str = "") -> str:
    tipo = _norm(tipo or "")
    words = _words(texto)
    try:
        with get_cursor() as cur:
            if tipo.startswith("chofer"):
                cur.execute(f"SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE a.active AND {AVAILABLE_NOW}) AS free FROM livre_driver_accounts a")
                totals = cur.fetchone()
                cur.execute(f"""SELECT u.name, a.active, {EFFECTIVE_STATUS} AS operational_status FROM livre_driver_accounts a
                               JOIN livre_users u ON u.id = a.user_id ORDER BY ({AVAILABLE_NOW}) DESC, u.name LIMIT 60""")
                rows = cur.fetchall()
                return f"Choferes (total {totals['n']}, disponibles ahora {totals['free']}, mostrando {len(rows)}): " + "; ".join(f"{r['name']} ({'activo' if r['active'] else 'inactivo'}, {r['operational_status'] or 'sin estado'})" for r in rows)
            if tipo.startswith("vehic"):
                cur.execute("""SELECT v.plate, v.brand, v.model, v.year, o.first_name, o.last_name FROM livre_crm_vehicles v
                               LEFT JOIN livre_crm_vehicle_owners o ON o.id = v.owner_id ORDER BY v.plate LIMIT 60""")
                rows = cur.fetchall()
                cur.execute("SELECT COUNT(*) AS n FROM livre_crm_vehicles")
                return f"Vehículos (total {cur.fetchone()['n']}, mostrando {len(rows)}): " + "; ".join(f"{r['plate']} {r['brand']} {r['model']} {r['year']}" + (f" de {r['first_name']} {r['last_name']}" if r.get('first_name') else "") for r in rows)
            if tipo.startswith("propiet") or tipo.startswith("duen"):
                cur.execute("""SELECT o.first_name, o.last_name, o.phone, COUNT(v.id) AS n FROM livre_crm_vehicle_owners o
                               LEFT JOIN livre_crm_vehicles v ON v.owner_id = o.id GROUP BY o.id ORDER BY o.last_name LIMIT 60""")
                rows = cur.fetchall()
                cur.execute("SELECT COUNT(*) AS n FROM livre_crm_vehicle_owners")
                return f"Propietarios (total {cur.fetchone()['n']}, mostrando {len(rows)}): " + "; ".join(f"{r['first_name']} {r['last_name']} ({r['n']} vehículos)" for r in rows)
            if tipo.startswith("pasaj") or tipo.startswith("client"):
                if words:
                    where = " AND ".join([f"({_ai('first_name')} LIKE %s OR {_ai('last_name')} LIKE %s OR phone LIKE %s)"] * len(words))
                    cur.execute(f"SELECT id, first_name, last_name, phone, email FROM livre_crm_passengers WHERE {where} ORDER BY id DESC LIMIT 20",
                                [x for w in words for x in (f"%{w}%", f"%{w}%", f"%{w}%")])
                else:
                    cur.execute("SELECT id, first_name, last_name, phone, email FROM livre_crm_passengers ORDER BY id DESC LIMIT 20")
                rows = cur.fetchall()
                cur.execute("SELECT COUNT(*) AS n FROM livre_crm_passengers")
                total = cur.fetchone()["n"]
                return f"Pasajeros/clientes (total {total}, mostrando {len(rows)}): " + "; ".join(f"{r['first_name']} {r['last_name']} tel {r['phone']}" for r in rows)
            if tipo.startswith("comis"):
                cur.execute("""SELECT id, trip_id, vehicle, owner, total, commission, commission_percent, settled_at, created_at
                               FROM livre_crm_commissions ORDER BY created_at DESC LIMIT 25""")
                rows = cur.fetchall()
                return "Comisiones recientes: " + ("; ".join(
                    f"viaje {r['trip_id']} {r['vehicle'] or ''} ({r['owner'] or 'sin propietario'}): total {r['total']}, comisión {r['commission']} ({r['commission_percent']}%), {'liquidada' if r['settled_at'] else 'pendiente'}"
                    for r in rows) or "sin registros")
        return "Tipo no reconocido. Usá: choferes, vehiculos, propietarios, pasajeros o comisiones."
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP list entities error: {exc}", flush=True)
        return "No pude leer ese listado."


TOOL_SPECS += [
    {"name": "gestion_viajes",
     "description": "Sección Gestión de viajes: cuenta y lista viajes por estado (para asignar, en curso, programados, en conflicto, perdidos, cancelados, finalizados) y rango de fechas. Sin fechas usa los últimos 15 días.",
     "parameters": {"type": "OBJECT", "properties": {
         "estado": {"type": "STRING", "description": "para asignar, en curso, programados, en conflicto, perdidos, cancelados, finalizados (vacío = todos)"},
         "desde": {"type": "STRING", "description": "Fecha AAAA-MM-DD (opcional)"},
         "hasta": {"type": "STRING", "description": "Fecha AAAA-MM-DD (opcional)"},
         "limite": {"type": "INTEGER", "description": "Cantidad máxima a listar (opcional)"}}}},
    {"name": "resumen_operaciones",
     "description": "Sección Operaciones: viajes de las últimas 24 h y 15 días, facturación, viajes abiertos por estado y choferes activos, disponibles y visibles en el mapa.",
     "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "listar",
     "description": "Listados de las secciones Choferes, Vehículos, Propietarios, Pasajeros/Clientes y Comisiones de agencia.",
     "parameters": {"type": "OBJECT", "properties": {
         "tipo": {"type": "STRING", "description": "choferes, vehiculos, propietarios, pasajeros o comisiones"},
         "texto": {"type": "STRING", "description": "Filtro opcional (nombre, teléfono)"}}, "required": ["tipo"]}},
]

_execute_with_lists = execute_tool


def execute_tool(name: str, args: dict) -> str:  # noqa: F811
    if name == "gestion_viajes":
        return list_trips(str(args.get("estado", "") or ""), str(args.get("desde", "") or ""), str(args.get("hasta", "") or ""), args.get("limite") or 15)
    if name == "resumen_operaciones":
        return operations_summary()
    if name == "listar":
        return list_entities(str(args.get("tipo", "")), str(args.get("texto", "") or ""))
    return _execute_with_lists(name, args)


def _source_clause() -> tuple[str, str]:
    """Mismo criterio que el dashboard: 'whatsapp' vs 'web' (CRM); sin dato, según el número de WhatsApp."""
    wa = "(t.source = 'whatsapp' OR (t.source IS NULL AND t.whatsapp_user IS NOT NULL))"
    crm = "(t.source = 'web' OR (t.source IS NULL AND t.whatsapp_user IS NULL))"
    return wa, crm


def diagnostico_empresa(dias: int = 15) -> str:
    dias = max(1, min(int(dias or 15), 90))
    wa, crm = _source_clause()
    try:
        with get_cursor() as cur:
            cur.execute(
                f"""SELECT
                      COUNT(*) AS total,
                      COUNT(*) FILTER (WHERE {wa}) AS whatsapp,
                      COUNT(*) FILTER (WHERE {crm}) AS crm,
                      COUNT(*) FILTER (WHERE t.source = 'street') AS street,
                      COUNT(*) FILTER (WHERE t.status = 'completed') AS done,
                      COUNT(*) FILTER (WHERE t.status = 'cancelled') AS cancelled,
                      COUNT(*) FILTER (WHERE t.status = 'lost') AS lost,
                      COUNT(*) FILTER (WHERE t.status IN ('searching','pending')) AS unassigned,
                      COALESCE(SUM(COALESCE(t.original_fare, t.fare)) FILTER (WHERE t.status = 'completed'), 0) AS revenue,
                      COUNT(*) FILTER (WHERE t.status = 'completed' AND {wa}) AS done_wa,
                      COUNT(*) FILTER (WHERE t.status = 'completed' AND {crm}) AS done_crm
                    FROM livi_trips t
                   WHERE t.created_at >= now() - (%s || ' days')::interval
                     AND COALESCE(t.activity_type, 'real') <> 'test'""",
                (str(dias),),
            )
            r = cur.fetchone()
            cur.execute(
                f"SELECT COUNT(*) AS n FROM livre_driver_accounts a WHERE a.active AND {AVAILABLE_NOW}"
            )
            available = cur.fetchone()["n"]
            cur.execute(
                """SELECT u.name, COUNT(*) AS n FROM livi_trips t JOIN livre_users u ON u.id = t.assigned_driver_user_id
                    WHERE t.status = 'completed' AND t.created_at >= now() - (%s || ' days')::interval
                    GROUP BY u.name ORDER BY n DESC LIMIT 3""",
                (str(dias),),
            )
            top = cur.fetchall()
        total = r["total"] or 0
        if not total:
            return f"Últimos {dias} días: no hay viajes registrados."
        pct = lambda a, b: f"{round(100 * a / b)}%" if b else "sin datos"  # noqa: E731
        lines = [
            f"Últimos {dias} días: {total} viajes reales. Finalizados {r['done']} ({pct(r['done'], total)}), "
            f"cancelados {r['cancelled']} ({pct(r['cancelled'], total)}), perdidos {r['lost']}, sin asignar {r['unassigned']}.",
            f"Por canal: WhatsApp {r['whatsapp']} pedidos ({r['done_wa']} finalizados); CRM/web {r['crm']} pedidos ({r['done_crm']} finalizados); de la calle {r['street']}.",
            f"Facturado en viajes finalizados: ARS {r['revenue']}. Choferes disponibles ahora: {available}.",
        ]
        if top:
            lines.append("Choferes con más viajes finalizados: " + ", ".join(f"{t['name']} ({t['n']})" for t in top) + ".")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP diagnostic error: {exc}", flush=True)
        return "No pude armar el diagnóstico de la empresa."


TOOL_SPECS.append({
    "name": "diagnostico_empresa",
    "description": "Diagnóstico de la empresa en un período: viajes totales, finalizados y cancelados (con porcentajes), pedidos por WhatsApp vs CRM/web, facturación y choferes con más viajes.",
    "parameters": {"type": "OBJECT", "properties": {"dias": {"type": "INTEGER", "description": "Días hacia atrás (por defecto 15)"}}},
})

_execute_with_diag = execute_tool


def execute_tool(name: str, args: dict) -> str:  # noqa: F811
    if name == "diagnostico_empresa":
        return diagnostico_empresa(int(args.get("dias") or 15))
    return _execute_with_diag(name, args)


# ── Cambio de disponibilidad de chofer (escritura, pedida por el operador) ──

_AVAILABILITY_ALIASES = {
    "disponible": "available",
    "available": "available",
    "no disponible": "unavailable",
    "unavailable": "unavailable",
    "fuera de servicio": "out_of_service",
    "out_of_service": "out_of_service",
}
_AVAILABILITY_LABELS = {
    "available": "disponible",
    "unavailable": "no disponible",
    "out_of_service": "fuera de servicio",
}


def set_driver_availability(nombre: str, estado: str) -> str:
    words = _words(nombre)
    status = _AVAILABILITY_ALIASES.get(_norm(estado or ""))
    if not words:
        return "Decime el nombre del chofer."
    if not status:
        return "Estado no válido. Usá disponible, no disponible o fuera de servicio."
    try:
        where = " AND ".join([f"{_ai('u.name')} LIKE %s"] * len(words))
        params = [f"%{w}%" for w in words]
        with get_cursor() as cur:
            cur.execute(
                f"""SELECT a.user_id, u.name FROM livre_driver_accounts a
                      JOIN livre_users u ON u.id = a.user_id
                     WHERE a.active = TRUE AND {where}
                     ORDER BY u.name LIMIT 6""",
                params,
            )
            rows = cur.fetchall()
            if not rows:
                return f"No encontré ningún chofer activo que coincida con '{nombre}'."
            if len(rows) > 1:
                names = ", ".join(r["name"] for r in rows)
                return f"Hay más de un chofer con ese nombre ({names}). Decime el nombre completo."
            cur.execute(
                """UPDATE livre_driver_accounts
                      SET operational_status = %s, updated_at = NOW()
                    WHERE user_id = %s AND active = TRUE""",
                (status, rows[0]["user_id"]),
            )
        return f"Listo: {rows[0]['name']} quedó como {_AVAILABILITY_LABELS[status]}."
    except Exception as exc:  # noqa: BLE001
        print(f">>> ADMIN LOOKUP availability error: {exc}", flush=True)
        return "No pude cambiar la disponibilidad del chofer."
