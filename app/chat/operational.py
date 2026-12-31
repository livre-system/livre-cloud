"""Respuestas de Livi con datos verificados de la operación: viajes, choferes, personas y cotizaciones."""
import logging
import re
import unicodedata
from decimal import Decimal
from difflib import SequenceMatcher

from fastapi import HTTPException, Request
from app.core.names import display_name, passenger_label
from app.chat.admin_lookup import EFFECTIVE_STATUS
from app.core.database import get_cursor
from app.mobility.router import quote_trip
from app.mobility.schemas import TripQuoteRequest
from app.integrations.google_maps import geocode_suggestions, route_distance_km
from app.integrations.historical_quote import historical_options
import app.chat.repository as repo


def _name_tokens(value: str) -> list[str]:
    normalized = unicodedata.normalize("NFKD", str(value or "")).casefold()
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    return re.findall(r"[a-z0-9]+", normalized)


def _fuzzy_name_match(query: str, candidate: str) -> bool:
    """Acepta orden distinto y typos pequeños sin hacer coincidencias amplias."""
    wanted = _name_tokens(query)
    available = _name_tokens(candidate)
    if not wanted or not available:
        return False
    matched = 0
    for token in wanted:
        if len(token) < 3:
            continue
        if any(token in other or other in token for other in available):
            matched += 1
            continue
        if max(SequenceMatcher(None, token, other).ratio() for other in available) >= 0.78:
            matched += 1
    significant = sum(len(token) >= 3 for token in wanted)
    return significant > 0 and matched == significant


def _safe_phone(value: str | None) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) <= 4:
        return digits or "sin número"
    return f"{digits[:2]}{'*' * max(0, len(digits) - 4)}{digits[-2:]}"


def _safe_person_label(value: str | None) -> str:
    text = str(value or "").strip()
    if not text or text.casefold() in {"pasajero web", "web-test", "web"}:
        return "—"
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 7 and len(digits) >= max(7, len(text.replace(" ", "")) - 2):
        return _safe_phone(text)
    return text


def _extract_quote_addresses(query: str) -> tuple[str, str] | None:
    text = re.sub(r"\s+", " ", str(query or "")).strip(" ¿?!.\t\n")
    if not re.search(r"\b(cu[aá]nto|cuanto|cotiz|tarifa|precio)\b", text, re.IGNORECASE):
        return None
    match = re.search(
        r"(?:viaje\s+)?(?:desde|de)\s+(.+?)\s+(?:hasta|a)\s+(.+)$",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    origin = match.group(1).strip(" ¿?!.;,\t\n")
    destination = match.group(2).strip(" ¿?!.;,\t\n")
    if len(origin) < 3 or len(destination) < 3:
        return None
    return origin, destination


def _format_money(value) -> str:
    amount = float(value)
    if amount.is_integer():
        return f"${int(amount)}"
    return f"${amount:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _quote_option_fields(option: dict, index: int) -> tuple[str, float | None, str]:
    service_id = str(option.get("service_type_id") or option.get("transportTypeId") or index)
    name = option.get("name") or option.get("serviceName") or option.get("productName") or ("Livre Express" if service_id == "1" else "Livre Ahorro" if service_id == "2" else f"Opción {index}")
    fare = option.get("fare", option.get("pricePointToPoint", option.get("price")))
    payment = option.get("payment_label") or ("Efectivo al conductor" if service_id == "1" else "Mercado Pago al solicitar" if service_id == "2" else "forma de pago a confirmar")
    return str(name), (float(fare) if fare is not None else None), str(payment)


def _address_variants(address: str) -> list[str]:
    raw = re.sub(r"\s+", " ", str(address or "")).strip()
    if not raw:
        return []
    variants = [raw]
    normalized = unicodedata.normalize("NFKD", raw).casefold()
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    if re.search(r"\blainz\b", normalized):
        fixed = re.sub(r"(?i)\bla[íi]nz\b", "lainez", raw)
        if fixed not in variants:
            variants.append(fixed)
    return variants


def _approximate_quote(origin_text: str, destination_text: str) -> dict | None:
    origin_candidates = []
    for variant in _address_variants(origin_text):
        origin_candidates = geocode_suggestions(variant)
        if origin_candidates:
            break
    destination_candidates = []
    for variant in _address_variants(destination_text):
        destination_candidates = geocode_suggestions(variant)
        if destination_candidates:
            break
    if not origin_candidates or not destination_candidates:
        return None
    origin = origin_candidates[0]
    destination = destination_candidates[0]
    distance_km = route_distance_km(origin, destination)
    options = [item for item in historical_options(Decimal(str(distance_km))) if str(item.get("transportTypeId")) in {"1", "2"}]
    return {
        "origin": origin.get("formatted_address") or origin_text,
        "destination": destination.get("formatted_address") or destination_text,
        "distance_km": distance_km,
        "options": options,
        "approximate": bool(origin.get("approximate") or destination.get("approximate")),
    }


def _quote_reply_from_query(query: str, request: Request | None = None) -> str | None:
    addresses = _extract_quote_addresses(query)
    if not addresses:
        return None
    origin_text, destination_text = addresses
    approximate = False
    try:
        quote = quote_trip(TripQuoteRequest(origin=origin_text, destination=destination_text), request)  # pyright: ignore[reportArgumentType]
    except HTTPException as exc:
        if exc.status_code not in {400, 409, 422, 502}:
            raise
        quote = _approximate_quote(origin_text, destination_text)
        approximate = True
    except Exception:
        quote = _approximate_quote(origin_text, destination_text)
        approximate = True
    if not quote:
        return "No pude cotizar ese viaje porque no pude ubicar una de las direcciones. Revisá calle y altura."
    options = quote.get("options") or []
    if not options:
        return "No pude cotizar ese viaje porque no hay una tarifa disponible para esa ruta."
    lines = [
        "Cotización calculada con la tarifa vigente de Livre:",
        f"{quote.get('origin') or origin_text} → {quote.get('destination') or destination_text}",
    ]
    if quote.get("distance_km") is not None:
        lines.append(f"Distancia estimada: {float(quote['distance_km']):.2f} km")
    for index, option in enumerate(options, 1):
        name, fare, payment = _quote_option_fields(option, index)
        if fare is not None:
            lines.append(f"- {name}: {_format_money(fare)} ({payment})")
    if approximate or quote.get("approximate"):
        lines.append("Nota: es una estimación porque el mapa no confirmó una altura exacta; antes de crear el viaje hay que validar la dirección.")
    return "\n".join(lines)


def _person_search_words(query: str) -> list[str]:
    stopwords = {
        "que", "qué", "quien", "quién", "cual", "cuál", "fue", "es", "era",
        "viaje", "viajes", "hizo", "hacer", "historial", "ultimo", "último", "ultimos", "últimos",
        "chofer", "choferes", "conductor", "conductores", "cliente", "clientes", "registrado", "registrada",
        "datos", "tenes", "tienes", "tiene", "de", "del", "la", "las", "el", "los", "su", "sus",
        "estado", "ubicacion", "ubicación", "actual", "por", "favor", "decime", "dime", "me",
        "auto", "autos", "maneja", "manejo", "conduce", "usa", "vehiculo", "vehículo", "vehiculos", "vehículos",
        "patente", "dominio", "modelo", "marca", "tiene", "tienen", "maneja", "trabaja", "anda",
    }
    return [token for token in _name_tokens(query) if token not in {_name_tokens(word)[0] if _name_tokens(word) else word for word in stopwords} and not token.isdigit() and len(token) > 1]


def _is_person_operational_query(low: str) -> bool:
    return any(token in low for token in ("quien", "quién", "chofer", "conductor", "cliente", "viaje", "viajes", "historial", "último", "ultimo"))


def _person_operational_reply(text: str, low: str, cur, chat_id: str | None = None) -> str | None:
    words = _person_search_words(text)
    excluded_name_only_queries = ("modelo", "vehículo", "vehiculo", "empresa", "tarifa", "precio", "cotiza")
    if not _is_person_operational_query(low) and (len(words) < 2 or any(token in low for token in excluded_name_only_queries)):
        return None
    if not words:
        return None
    if any(word in {"hoy", "ultimos", "ultimas", "últimos", "últimas"} for word in words):
        return None
    wanted = " ".join(words)
    wants_trips = any(token in low for token in ("viaje", "viajes", "historial", "hizo", "último", "ultimo"))
    wants_last = "último" in low or "ultimo" in low

    passenger_where = " AND ".join(["(first_name ILIKE %s OR last_name ILIKE %s OR phone ILIKE %s OR COALESCE(whatsapp_user, '') ILIKE %s)"] * len(words))
    passenger_params = [value for word in words for value in (f"%{word}%", f"%{word}%", f"%{word}%", f"%{word}%")]
    cur.execute(f"""
        SELECT id, first_name, last_name, phone, whatsapp_user
        FROM livre_crm_passengers
        WHERE {passenger_where}
        ORDER BY id DESC LIMIT 20
    """, passenger_params)
    passengers = cur.fetchall()
    if not passengers and len(words) >= 2:
        cur.execute("""
            SELECT id, first_name, last_name, phone, whatsapp_user
            FROM livre_crm_passengers
            WHERE first_name ILIKE %s OR last_name ILIKE %s
            ORDER BY id DESC LIMIT 200
        """, (f"%{words[0]}%", f"%{words[0]}%"))
        passengers = [row for row in cur.fetchall() if _fuzzy_name_match(wanted, f"{row['first_name']} {row['last_name']}")]

    driver_where = " AND ".join(["(u.name ILIKE %s OR u.username ILIKE %s)"] * len(words))
    driver_params = [value for word in words for value in (f"%{word}%", f"%{word}%")]
    cur.execute(f"""
        SELECT a.user_id, u.name, u.username, a.operational_status,
               a.location_updated_at,
               (a.location_updated_at >= NOW() - INTERVAL '2 minutes') AS location_fresh
        FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id
        WHERE {driver_where}
        ORDER BY u.name LIMIT 50
    """, driver_params)
    drivers = cur.fetchall()
    if not drivers and len(words) >= 2:
        cur.execute("""
            SELECT a.user_id, u.name, u.username, a.operational_status,
                   a.location_updated_at,
                   (a.location_updated_at >= NOW() - INTERVAL '2 minutes') AS location_fresh
            FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id
            WHERE a.active = TRUE AND (u.name ILIKE %s OR u.username ILIKE %s)
            ORDER BY u.name LIMIT 200
        """, (f"%{words[0]}%", f"%{words[0]}%"))
        drivers = [row for row in cur.fetchall() if _fuzzy_name_match(wanted, row["name"] or row["username"])]

    driver_ids = [row["user_id"] for row in drivers if row.get("user_id")]
    identity_digits = [re.sub(r"\D", "", str(row.get("whatsapp_user") or row.get("phone") or "")) for row in passengers]
    identity_digits = [digits for digits in identity_digits if digits]
    trip_params = []
    token_clauses = []
    for word in words:
        token_clauses.append("(COALESCE(t.passenger_name, '') ILIKE %s OR COALESCE(t.whatsapp_user, '') ILIKE %s OR COALESCE(t.whatsapp_phone, '') ILIKE %s OR COALESCE(t.tracking_driver_name, '') ILIKE %s OR COALESCE(du.name, '') ILIKE %s)")
        trip_params.extend([f"%{word}%"] * 5)
    extra_clauses = []
    if driver_ids:
        extra_clauses.append("t.assigned_driver_user_id = ANY(%s)")
        trip_params.append(driver_ids)
    if identity_digits:
        extra_clauses.append("regexp_replace(COALESCE(t.whatsapp_user, t.whatsapp_phone, ''), '[^0-9]', '', 'g') = ANY(%s)")
        trip_params.append(identity_digits)
    where = " AND ".join(token_clauses)
    if extra_clauses:
        where = f"({where}) OR " + " OR ".join(extra_clauses)
    limit = 1 if wants_last else 5
    cur.execute(f"""
        SELECT t.id, t.status, t.passenger_name, t.whatsapp_user, t.origen, t.destino,
               COALESCE(du.name, t.tracking_driver_name) AS driver_name,
               t.fare, t.tracking_message_status, t.tracking_message_sent_at, t.created_at, t.updated_at
        FROM livi_trips t
        LEFT JOIN livre_users du ON du.id = t.assigned_driver_user_id
        WHERE {where}
        ORDER BY t.created_at DESC NULLS LAST, t.id DESC
        LIMIT %s
    """, [*trip_params, limit])
    trips = cur.fetchall()

    if not passengers and not drivers and not trips:
        return f"No encontré registros para {' '.join(words)} después de revisar clientes, choferes y viajes."

    lines = []
    if passengers:
        lines.append(f"Cliente registrado ({len(passengers)}):")
        lines.extend(f"- {p['first_name']} {p['last_name']}; teléfono={_safe_phone(p.get('phone'))}" for p in passengers)
    if drivers:
        lines.append(f"Chofer registrado ({len(drivers)}):")
        lines.extend(f"- {d['name'] or d['username']}; estado={d['operational_status']}; GPS={'actual' if d.get('location_fresh') else 'última ubicación conocida'}; última ubicación={d['location_updated_at'] or '—'}" for d in drivers)
    if trips and (wants_trips or not lines):
        lines.append(("Último viaje relacionado:" if wants_last else f"Viajes relacionados ({len(trips)}):"))
        for trip in trips:
            channel = "WhatsApp" if trip.get("whatsapp_user") else "Dashboard/web"
            lines.append(
                f"- Viaje {trip['id']}: {trip['status']}; canal={channel}; "
                f"pasajero={_safe_person_label(trip.get('passenger_name'))}; chofer={trip['driver_name'] or 'sin asignar'}; "
                f"{trip['origen']} → {trip['destino']}; tarifa={trip['fare'] or '—'}; "
                f"tracking={trip['tracking_message_status'] or '—'}; fecha={trip['created_at']}"
            )
    if chat_id:
        context = {"entity_type": "person", "entity_name": " ".join(words), "passenger_ids": [p["id"] for p in passengers if p.get("id")], "driver_ids": [d["user_id"] for d in drivers if d.get("user_id")], "trip_ids": [t["id"] for t in trips if t.get("id")], "last_query_type": "last_trip" if wants_last else "identity"}
        try:
            repo.save_operational_context(chat_id, context)
        except Exception:
            pass
    return "\n".join(lines)


def _livi_health_reply(query: str) -> str | None:
    low = str(query or '').casefold()
    if not any(term in low for term in ("inconsistencias", "inconsistencia", "salud de livi", "salud de la livi", "qué no cierra", "que no cierra", "alertas operativas", "alertas de livi", "panel de alertas")):
        return None
    findings: list[str] = []
    with get_cursor() as cur:
        cur.execute("""
            SELECT id FROM livi_trips t
            WHERE t.status IN ('cancelled', 'canceled')
              AND EXISTS (SELECT 1 FROM livre_trip_messages m WHERE m.trip_id=t.id AND m.created_at > t.updated_at)
            ORDER BY t.updated_at DESC LIMIT 20
        """)
        findings.extend(f"- Viaje {r['id']}: cancelado pero tiene mensajes posteriores." for r in cur.fetchall())
        cur.execute("""
            SELECT t.id FROM livi_trips t
            WHERE t.status IN ('completed', 'cancelled', 'canceled')
              AND NOT EXISTS (SELECT 1 FROM livre_trip_audit_events e WHERE e.trip_id=t.id)
            ORDER BY t.updated_at DESC LIMIT 20
        """)
        findings.extend(f"- Viaje {r['id']}: estado terminal sin eventos auditables." for r in cur.fetchall())
        cur.execute("""
            SELECT id FROM livi_trips
            WHERE COALESCE(whatsapp_user, whatsapp_user_id, '') <> ''
              AND (conversation_id IS NULL OR conversation_id = '')
            ORDER BY updated_at DESC LIMIT 20
        """)
        findings.extend(f"- Viaje {r['id']}: tiene identidad WhatsApp pero no conversation_id." for r in cur.fetchall())
        cur.execute("""
            SELECT q.quote_id FROM livi_whatsapp_quotes q
            LEFT JOIN livi_trips t ON t.quote_id=q.quote_id
            WHERE q.expires_at < NOW() AND t.id IS NOT NULL AND t.status IN ('confirmed','assigned','completed')
            ORDER BY q.expires_at DESC LIMIT 20
        """)
        findings.extend(f"- Cotización {r['quote_id']}: vencida pero asociada a un viaje activo o terminado." for r in cur.fetchall())
    if not findings:
        return "Salud de Livi: no detecté inconsistencias en las reglas auditadas."
    return f"Salud de Livi: detecté {len(findings)} alerta(s):\n" + "\n".join(findings)


def _is_first_company_trip_query(query: str) -> bool:
    normalized = re.sub(r"[^a-z0-9áéíóúüñ]+", " ", str(query or "").casefold()).strip()
    return bool(
        re.search(r"\bprimer\b", normalized)
        and re.search(r"\bviaje\b", normalized)
        and re.search(r"\b(empresa|realizo|realizó|realizar|siempre)\b", normalized)
    )


def _is_last_company_trip_query(query: str) -> bool:
    normalized = re.sub(r"[^a-z0-9áéíóúüñ]+", " ", str(query or "").casefold()).strip()
    return bool(
        re.search(r"\b(ultimo|último|ultimos|últimos|reciente|recientemente)\b", normalized)
        and re.search(r"\bviaje\b", normalized)
        and not re.search(r"\b(ultimos|últimos)\b", normalized)
    )


def _is_pending_trips_query(query: str) -> bool:
    normalized = re.sub(r"[^a-z0-9áéíóúüñ]+", " ", str(query or "").casefold()).strip()
    return bool(re.search(r"\b(pendiente|pendientes|para asignar|sin asignar|sin chofer)\b", normalized)
                and re.search(r"\bviaje\b|\bviajes\b", normalized))


def _pending_trips_reply() -> str:
    """Respuesta fija desde la base: viajes sin chofer (para asignar), sin depender del modelo."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/Argentina/Buenos_Aires")
    try:
        with get_cursor() as pend_cur:
            pend_cur.execute("""
                SELECT id, origen, destino, created_at, final_fare
                FROM livi_trips
                WHERE status IN ('searching', 'pending')
                ORDER BY created_at DESC NULLS LAST, id DESC
                LIMIT 20
            """)
            rows = pend_cur.fetchall()
    except Exception as exc:
        logging.getLogger(__name__).exception("Pending trips lookup failed: %s", exc)
        return "No pude consultar los viajes para asignar en este momento."
    if not rows:
        return "En la base no hay viajes para asignar (estado pendiente o buscando) en este momento."
    lines = [f"Hay {len(rows)} viaje(s) para asignar (mostrando los más recientes):"]
    for r in rows:
        when = r["created_at"].astimezone(tz).strftime("%d/%m %H:%M") if r.get("created_at") else "sin fecha"
        lines.append(f"- #{r['id']} {when}: {r.get('origen') or '?'} → {r.get('destino') or '?'}")
    return "\n".join(lines)


_STATUS_ES = {"pending": "esperando el pago", "searching": "buscando chofer", "scheduled": "programado", "assigned": "chofer asignado",
              "arriving": "chofer afuera", "in_progress": "en viaje", "completed": "finalizado", "cancelled": "cancelado",
              "lost": "perdido", "conflict": "en conflicto"}


def _pesos(value) -> str:
    return f"${round(value):,}".replace(",", ".") if value is not None else "—"


def _last_company_trip_reply() -> str:
    """Respuesta fija desde la base: el viaje con fecha de creación más reciente."""
    from zoneinfo import ZoneInfo
    try:
        with get_cursor() as last_cur:
            last_cur.execute("""
                SELECT id, status, passenger_name, origen, destino, source,
                       COALESCE(original_fare, fare) AS total, created_at, updated_at,
                       COALESCE(tracking_driver_name, '') AS driver_name
                FROM livi_trips
                WHERE created_at IS NOT NULL
                ORDER BY created_at DESC, id DESC
                LIMIT 1
            """)
            trip = last_cur.fetchone()
    except Exception as exc:
        logging.getLogger(__name__).exception("Last company trip lookup failed: %s", exc)
        return "No pude consultar el último viaje en este momento."
    if not trip:
        return "La base no tiene viajes con fecha registrada."
    when = trip["created_at"].astimezone(ZoneInfo("America/Argentina/Buenos_Aires")).strftime("%d/%m/%Y %H:%M")
    return (
        f"El último viaje creado fue el #{trip['id']} el {when} (hora Argentina). "
        f"Estado: {_STATUS_ES.get(trip['status'], trip['status'] or 'sin estado')}. {trip['origen'] or '?'} → {trip['destino'] or '?'}. "
        f"Pasajero: {passenger_label(trip) or '—'}. Chofer: {display_name(trip['driver_name']) or 'sin asignar'}. "
        f"Tarifa: {_pesos(trip['total'])}."
    )


def _first_company_trip_reply() -> str:
    try:
        with get_cursor() as first_cur:
            first_cur.execute("""
                SELECT id, status, passenger_name, origen, destino, fare, created_at,
                       COALESCE(tracking_driver_name, '') AS driver_name
                FROM livi_trips
                WHERE created_at IS NOT NULL
                ORDER BY created_at ASC, id ASC
                LIMIT 1
            """)
            first_trip = first_cur.fetchone()
    except Exception as exc:
        logging.getLogger(__name__).exception("First company trip lookup failed: %s", exc)
        return "No pude consultar el historial de viajes en este momento."
    if not first_trip:
        return "La base no tiene viajes con fecha registrada; no puedo afirmar cuál fue el primero."
    return (
        f"El primer viaje registrado de la empresa fue el viaje {first_trip['id']}: "
        f"{first_trip['origen']} → {first_trip['destino']}; "
        f"pasajero={_safe_person_label(first_trip['passenger_name'])}; "
        f"chofer={first_trip['driver_name'] or 'sin asignar'}; "
        f"estado={first_trip['status']}; fecha={first_trip['created_at']}."
    )


def _driver_count_reply(query: str) -> str | None:
    low = str(query or '').casefold()
    if not re.search(r"\b(cuant|cuánt|numero|número|total)\b", low) or not re.search(r"\b(conductor|conductores|chofer|choferes)\b", low):
        return None
    with get_cursor() as cur:
        cur.execute("SELECT COUNT(*)::int AS total FROM livre_driver_accounts WHERE active = TRUE")
        total = cur.fetchone()["total"]
    return f"Hay {total} conductor(es) activo(s) registrados en Livre."


def _whatsapp_trip_count_reply(query: str) -> str | None:
    low = str(query or '').casefold()
    if 'whatsapp' not in low or 'viaj' not in low or not re.search(r"\b(cuant|cuánt|numero|número|total|entraron|ingresaron)\b", low):
        return None
    try:
        with get_cursor() as cur:
            cur.execute("""SELECT COUNT(*)::int AS total
                         FROM livi_trips
                         WHERE COALESCE(NULLIF(whatsapp_user, ''), NULLIF(whatsapp_user_id, '')) IS NOT NULL""")
            total = cur.fetchone()["total"]
        return f"Entraron {total} viaje(s) por WhatsApp, según los registros de Livre Cloud."
    except Exception:
        return "No pude consultar el total de viajes ingresados por WhatsApp en este momento."


def _is_yesterday_query(query: str) -> bool:
    normalized = re.sub(r"[^a-záéíóúüñ0-9]+", " ", str(query or '').casefold()).strip()
    return 'ayer' in normalized and any(word in normalized.split() for word in ('como', 'cómo', 'estuvo', 'resumen', 'dia', 'día', 'operacion', 'operación'))


def _yesterday_summary_reply(query: str) -> str:
    try:
        with get_cursor() as cur:
            cur.execute("""SELECT COUNT(*)::int AS total FROM livi_trips
                         WHERE created_at >= (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date - INTERVAL '1 day' AND created_at < (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date""")
            trips = cur.fetchone()["total"]
            cur.execute("""SELECT status, COUNT(*)::int AS total FROM livi_trips
                         WHERE created_at >= (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date - INTERVAL '1 day' AND created_at < (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date
                         GROUP BY status ORDER BY status""")
            statuses = cur.fetchall()
            cur.execute("""SELECT COUNT(*)::int AS total FROM livre_trip_audit_events
                         WHERE created_at >= (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date - INTERVAL '1 day' AND created_at < (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date""")
            events = cur.fetchone()["total"]
            cur.execute("""SELECT COUNT(*)::int AS total FROM livre_trip_messages
                         WHERE created_at >= (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date - INTERVAL '1 day' AND created_at < (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date""")
            messages = cur.fetchone()["total"]
        detail = ', '.join(f"{r['status'] or 'sin estado'}={r['total']}" for r in statuses) or 'sin estados registrados'
        return f"Resumen de ayer: {trips} viaje(s), {messages} mensaje(s) y {events} evento(s) operativo(s). Estados: {detail}."
    except Exception:
        return "No pude consultar el resumen operativo de ayer en este momento."


def _direct_operational_reply(query: str, request: Request | None = None, chat_id: str | None = None) -> str | None:
    """Respuestas deterministas; conserva entidad operativa para referencias futuras."""
    text = str(query or '').strip()
    low = text.casefold()
    # Preguntas sobre vehículos o patentes van al modelo con herramientas de solo lectura,
    # no a las reglas fijas (que listan pasajeros y choferes sin el vehículo).
    if re.search(r"\b(auto|autos|coche|coches|vehiculo|vehículo|vehiculos|vehículos|patente|maneja|conduce)\b", low):
        return None
    yesterday = _yesterday_summary_reply(query) if _is_yesterday_query(query) else None
    if yesterday:
        return yesterday
    driver_count = _driver_count_reply(query)
    if driver_count:
        return driver_count
    whatsapp_count = _whatsapp_trip_count_reply(query)
    if whatsapp_count:
        return whatsapp_count
    # Preguntas de seguimiento sobre el resumen deben volver al modelo con el contexto del chat.
    if any(token in low for token in ("qué opinas", "que opinas", "qué propones", "que propones", "para aumentar", "cómo mejorar", "como mejorar")):
        try:
            context = repo.get_operational_context(chat_id) if chat_id else None
            if context:
                return None
        except Exception:
            pass

    if _is_first_company_trip_query(query):
        return _first_company_trip_reply()

    if chat_id and any(token in low for token in ("su último", "su ultimo", "ese viaje", "el anterior", "esa persona", "por qué", "por que", "qué pasó", "que paso", "desde qué", "desde que", "qué le avisaron", "que le avisaron")):
        try:
            context = repo.get_operational_context(chat_id)
            if context and context.get("entity_name"):
                text = f"{context['entity_name']} {text}"
                low = text.casefold()
            elif context and context.get("trip_ids"):
                text = f"viaje {context['trip_ids'][0]} {text}"
                low = text.casefold()
        except Exception:
            pass
    if 'ayer' in low and re.search(r"\b(cómo|como|estuvo|resumen|día|dia|operación|operacion)\b", low) and not re.search(r"\b(conductor|conductores|chofer|choferes|vehículo|vehiculo|pasajero|cliente|viaje|viajes|tarifa|precio|whatsapp)\b", low):
        return _yesterday_summary_reply(query)
    health_reply = _livi_health_reply(query)
    if health_reply:
        return health_reply
    quote_reply = _quote_reply_from_query(text, request)
    if quote_reply:
        return quote_reply
    try:
        with get_cursor() as cur:
            passenger_reply = None
            if 'clima' in low or 'tiempo' in low and 'empresa' not in low:
                return 'No tengo una herramienta meteorológica conectada. No voy a inventar el clima.'
            person_reply = _person_operational_reply(text, low, cur, chat_id=chat_id)
            if person_reply and not any(term in low for term in ("crear viaje", "crear un viaje", "podés crear", "podes crear", "puedes crear", "nuevo viaje")):
                return person_reply
            if re.search(r"\b(viaje|trip)\s*#?\s*\d+\b", low) and any(token in low for token in ("qué pasó", "que paso", "historial", "timeline", "línea temporal", "linea temporal", "detalle")):
                match = re.search(r"\b(?:viaje|trip)\s*#?\s*(\d+)\b", low)
                trip_id = int(match.group(1)) if match else None
                cur.execute("""
                    SELECT id, status, passenger_name, whatsapp_user, whatsapp_user_id, conversation_id,
                           origen, destino, created_at, updated_at, cancellation_reason,
                           fare, tracking_message_status, tracking_message_sent_at
                    FROM livi_trips WHERE id = %s
                """, (trip_id,))
                trip = cur.fetchone()
                if not trip:
                    return f"No encontré el viaje {trip_id}."
                cur.execute("""
                    SELECT actor_role, event_type, previous_status, new_status, created_at, metadata
                    FROM livre_trip_audit_events WHERE trip_id = %s
                    ORDER BY created_at ASC, id ASC LIMIT 200
                """, (trip_id,))
                events = cur.fetchall()
                cur.execute("""
                    SELECT channel, sender_role, body, created_at
                    FROM livre_trip_messages WHERE trip_id = %s
                    ORDER BY created_at ASC, id ASC LIMIT 200
                """, (trip_id,))
                messages = cur.fetchall()
                cur.execute("""
                    SELECT quote_id, conversation_id, whatsapp_user, origen, destino,
                           options, expires_at, consumed_at, created_at
                    FROM livi_whatsapp_quotes
                    WHERE conversation_id = %s
                    ORDER BY created_at ASC
                """, (trip['conversation_id'],))
                quotes = cur.fetchall()
                phone = _safe_phone(trip.get('whatsapp_user') or trip.get('whatsapp_user_id'))
                lines = [
                    f"Viaje {trip_id}: estado={trip['status']}; canal={'WhatsApp' if phone != '—' else 'Dashboard/web'}; número={phone}; conversación={trip['conversation_id'] or '—'}",
                    f"Ruta: {trip['origen']} → {trip['destino']}; tarifa={trip['fare'] or '—'}; creado={trip['created_at']}; actualizado={trip['updated_at']}",
                    f"Tracking: {trip['tracking_message_status'] or 'no registrado'}; enviado={trip['tracking_message_sent_at'] or 'no'}; motivo de cancelación={trip['cancellation_reason'] or 'no registrado'}",
                    f"Cotizaciones WhatsApp ({len(quotes)}):",
                ]
                lines.extend(f"- {quote['created_at']}: quote_id={quote['quote_id']}; {quote['origen']} → {quote['destino']}; expira={quote['expires_at']}; consumida={quote['consumed_at'] or 'no'}" for quote in quotes)
                lines.append(f"Eventos registrados ({len(events)}):")
                lines.append(f"Mensajes registrados ({len(messages)}):")
                lines.extend(f"- {message['created_at']}: canal={message['channel']}; emisor={message['sender_role']}; {str(message['body'] or '')[:500]}" for message in messages)
                context = {"entity_type": "trip", "entity_name": f"Viaje {trip_id}", "passenger_ids": [], "driver_ids": [], "trip_ids": [trip_id], "last_query_type": "trip_timeline"}
                if chat_id:
                    try:
                        repo.save_operational_context(chat_id, context)
                    except Exception:
                        pass
                return "\n".join(lines)
            if any(term in low for term in ("crear un viaje", "crear viaje", "podés crear", "podes crear", "puedes crear", "nuevo viaje")):
                context = repo.get_operational_context(chat_id) if chat_id else {}
                has_origin = any(key in low for key in ("desde", "origen")) or context.get("origin")
                has_destination = any(key in low for key in ("hasta", "destino", "llega")) or context.get("destination")
                if chat_id:
                    repo.save_operational_context(chat_id, {"intent": "create_trip", "conversation_step": "collecting_trip_data", "last_query_type": "create_trip", "origin": context.get("origin"), "destination": context.get("destination"), "passenger": context.get("passenger"), "whatsapp_user": context.get("whatsapp_user"), "fare": context.get("fare"), "trip_ids": context.get("trip_ids", []), "passenger_ids": context.get("passenger_ids", []), "driver_ids": context.get("driver_ids", [])})
                if not has_origin or not has_destination:
                    return "Sí, puedo ayudarte a prepararlo. ¿Cuál es el origen y cuál es el destino?"
                return "Perfecto, ya tengo origen y destino. ¿Para quién es el viaje?"
            if any(term in low for term in ("cancelación", "cancelacion", "cancelaciones", "cancelled", "canceled")):
                whatsapp_only = any(term in low for term in ("whatsapp", "número", "numero", "números", "numeros"))
                cur.execute("""
                    SELECT t.id, t.status, t.whatsapp_user, t.whatsapp_user_id, t.conversation_id,
                           t.origen, t.destino, t.created_at, t.updated_at, t.cancellation_reason,
                           p.first_name, p.last_name, p.phone
                    FROM livi_trips t
                    LEFT JOIN livre_crm_passengers p ON regexp_replace(COALESCE(p.whatsapp_user, p.phone, ''), '[^0-9]', '', 'g') = regexp_replace(COALESCE(t.whatsapp_user_id, t.whatsapp_user), '[^0-9]', '', 'g')
                    WHERE t.status IN ('cancelled', 'canceled')
                      AND (%s = FALSE OR COALESCE(t.whatsapp_user, t.whatsapp_user_id, '') <> '')
                    ORDER BY COALESCE(t.updated_at, t.created_at) DESC NULLS LAST, t.id DESC
                    LIMIT 10
                """, (whatsapp_only,))
                rows = cur.fetchall()
                if not rows:
                    return "No encontré cancelaciones de WhatsApp registradas." if whatsapp_only else "No hay cancelaciones registradas."
                lines = [f"Últimas cancelaciones{' de WhatsApp' if whatsapp_only else ''} ({len(rows)}):"]
                for row in rows:
                    phone = _safe_phone(row['whatsapp_user'] or row['whatsapp_user_id'] or row['phone'])
                    passenger = f"{row['first_name'] or ''} {row['last_name'] or ''}".strip() or 'no identificado'
                    lines.append(f"- Viaje {row['id']}: pasajero={passenger}; número={phone}; origen={row['origen'] or '—'}; destino={row['destino'] or '—'}; conversación={row['conversation_id'] or '—'}; fecha={row['updated_at'] or row['created_at']}; motivo={row['cancellation_reason'] or 'no registrado'}")
                return "\n".join(lines)
            if "ayer" in low and any(term in low for term in ("cómo estuvo", "como estuvo", "resumen", "día", "dia", "arrancando", "arranco", "empezando", "empezar")):
                cur.execute("""SELECT status, COUNT(*) AS total FROM livi_trips WHERE created_at >= (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date - INTERVAL '1 day' AND created_at < (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date GROUP BY status ORDER BY total DESC""")
                totals = cur.fetchall()
                cur.execute("""SELECT COUNT(*) AS total FROM livre_trip_messages WHERE created_at >= (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date - INTERVAL '1 day' AND created_at < (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date""")
                messages_row = cur.fetchone() or {"total": 0}
                messages = messages_row['total']
                cur.execute("""SELECT COUNT(*) AS total FROM livre_trip_audit_events WHERE created_at >= (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date - INTERVAL '1 day' AND created_at < (NOW() AT TIME ZONE 'America/Argentina/Buenos_Aires')::date""")
                events_row = cur.fetchone() or {"total": 0}
                events = events_row['total']
                total_trips = sum(int(row['total']) for row in totals)
                return "\n".join([f"Resumen de ayer: registré {total_trips} viaje(s), {messages} mensaje(s) y {events} evento(s) operativo(s).", "Estados: " + (", ".join(f"{row['status']}={row['total']}" for row in totals) if totals else "sin viajes registrados")])

            if 'últimos' in low or 'ultimos' in low or 'último' in low or 'ultimo' in low:
                amount = 10 if '10' in low else 5 if '5' in low else 1
                cur.execute("""
                    SELECT id, status, whatsapp_user, origen, destino, created_at
                    FROM livi_trips ORDER BY created_at DESC NULLS LAST, id DESC LIMIT %s
                """, (amount,))
                rows = cur.fetchall()
                if not rows:
                    return 'No hay viajes registrados para esa consulta.'
                lines = [f"Encontré {len(rows)} viaje(s) registrados:"]
                for row in rows:
                    origin = 'WhatsApp' if row['whatsapp_user'] else 'Dashboard/web'
                    lines.append(f"- Viaje {row['id']}: {row['status']}; origen del pedido={origin}; {row['origen']} → {row['destino']}; fecha={row['created_at']}")
                return '\n'.join(lines)
            if 'cliente' in low or 'ezequiel' in low or 'fabio' in low or 'perez' in low:
                search_term = re.sub(r"\b(clientes?|agendados?|datos|tenes|tienes|de|la|los|las|quien|quién|es|el|y)\b", " ", text, flags=re.IGNORECASE).strip()
                search_words = [word for word in search_term.split() if len(word) > 1]
                if len(search_words) >= 2:
                    passenger_where = " AND ".join(["(first_name ILIKE %s OR last_name ILIKE %s)"] * len(search_words))
                    passenger_params = [value for word in search_words for value in (f"%{word}%", f"%{word}%")]
                else:
                    passenger_where = "first_name ILIKE %s OR last_name ILIKE %s OR phone ILIKE %s"
                    term = f"%{search_term or '%'}%"
                    passenger_params = [term, term, term]
                cur.execute(f"""
                    SELECT first_name, last_name, phone
                    FROM livre_crm_passengers
                    WHERE {passenger_where}
                    ORDER BY id DESC LIMIT 20
                """, passenger_params)
                passengers = cur.fetchall()
                if not passengers and len(search_words) >= 2:
                    # Fallback acotado para errores de escritura (p. ej. Perz → Perez).
                    cur.execute("""
                        SELECT first_name, last_name, phone
                        FROM livre_crm_passengers
                        WHERE first_name ILIKE %s OR last_name ILIKE %s
                        ORDER BY id DESC LIMIT 200
                    """, (f"%{search_words[0]}%", f"%{search_words[0]}%"))
                    passengers = [
                        row for row in cur.fetchall()
                        if _fuzzy_name_match(" ".join(search_words), f"{row['first_name']} {row['last_name']}")
                    ]
                if passengers:
                    passenger_reply = '\n'.join([f"Cliente registrado ({len(passengers)}):"] + [f"- {p['first_name']} {p['last_name']}; teléfono={_safe_phone(p['phone'])}" for p in passengers])
            if 'chofer' in low or 'conductor' in low or 'fabio' in low or 'perez' in low:
                search_term = re.sub(r"\b(choferes?|conductores?|datos|tenes|tienes|de|la|los|las|ubicación|ubicacion|actual|quien|quién|es|el|y)\b", " ", text, flags=re.IGNORECASE).strip()
                search_words = [word for word in search_term.split() if len(word) > 1]
                if len(search_words) >= 2:
                    driver_where = " AND ".join(["u.name ILIKE %s"] * len(search_words))
                    driver_params = [f"%{word}%" for word in search_words]
                else:
                    driver_where = "u.name ILIKE %s OR u.username ILIKE %s"
                    driver_params = [f"%{search_term or '%'}%"] * 2
                cur.execute(f"""
                    SELECT u.name, u.username, a.operational_status, a.current_latitude, a.current_longitude, a.location_updated_at,
                           (a.location_updated_at >= NOW() - INTERVAL '2 minutes') AS location_fresh
                    FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id
                    WHERE {driver_where}
                    ORDER BY u.name LIMIT 50
                """, driver_params)
                drivers = cur.fetchall()
                if not drivers and len(search_words) >= 2:
                    # Busca candidatos por el token más distintivo y valida el nombre completo localmente.
                    cur.execute("""
                        SELECT u.name, u.username, a.operational_status, a.current_latitude,
                               a.current_longitude, a.location_updated_at,
                               (a.location_updated_at >= NOW() - INTERVAL '2 minutes') AS location_fresh
                        FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id
                        WHERE a.active = TRUE AND (u.name ILIKE %s OR u.username ILIKE %s)
                        ORDER BY u.name LIMIT 200
                    """, (f"%{search_words[0]}%", f"%{search_words[0]}%"))
                    drivers = [
                        row for row in cur.fetchall()
                        if _fuzzy_name_match(" ".join(search_words), row["name"] or row["username"])
                    ]
                if not drivers and search_words:
                    cur.execute("""
                        SELECT DISTINCT tracking_driver_name AS name
                        FROM livi_trips
                        WHERE tracking_driver_name IS NOT NULL
                          AND tracking_driver_name ILIKE ALL(%s)
                        ORDER BY tracking_driver_name LIMIT 50
                    """, ([f"%{word}%" for word in search_words],))
                    drivers = [{"name": row["name"], "username": None, "operational_status": "registrado en viajes", "location_updated_at": None, "location_fresh": False} for row in cur.fetchall()]
                if drivers:
                    driver_reply = '\n'.join([f"Chofer registrado ({len(drivers)}):"] + [f"- {d['name'] or d['username']}; estado={d['operational_status']}; GPS={'actual' if d.get('location_fresh') else 'última ubicación conocida'}; última ubicación={d['location_updated_at'] or '—'}" for d in drivers])
                    return '\n\n'.join(part for part in (passenger_reply, driver_reply) if part)
            if passenger_reply:
                return passenger_reply
            if 'vehículo' in low or 'vehiculos' in low or 'vehículos' in low:
                model_term = re.search(r"modelo\s+([\w-]+)", text, re.IGNORECASE)
                term = f"%{model_term.group(1) if model_term else ''}%"
                cur.execute("""
                    SELECT plate, brand, model, year, color, vehicle_type
                    FROM livre_crm_vehicles
                    WHERE (%s = '%%' OR brand ILIKE %s OR model ILIKE %s)
                    ORDER BY id DESC LIMIT 100
                """, (term, term, term))
                vehicles = cur.fetchall()
                if vehicles:
                    return '\n'.join([f"Encontré {len(vehicles)} vehículo(s):"] + [f"- {v['plate']}; {v['brand'] or '—'} {v['model'] or '—'}; año={v['year'] or '—'}; color={v['color'] or '—'}" for v in vehicles])
            if 'datos de la empresa' in low or 'empresa' in low and ('número' in low or 'numeros' in low or 'datos' in low):
                cur.execute("SELECT COUNT(*) AS total FROM livi_trips")
                trips = cur.fetchone()['total']
                cur.execute("SELECT COUNT(*) AS total FROM livre_driver_accounts WHERE active = TRUE")
                drivers = cur.fetchone()['total']
                cur.execute("SELECT COUNT(*) AS total FROM livre_crm_passengers")
                passengers = cur.fetchone()['total']
                cur.execute("SELECT COUNT(*) AS total FROM livre_crm_vehicles")
                vehicles = cur.fetchone()['total']
                return f"Datos reales disponibles: {trips} viajes registrados, {drivers} cuentas de chofer activas, {passengers} clientes CRM y {vehicles} vehículos CRM. No tengo balances financieros si no están registrados en una fuente contable conectada."
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("LIVI direct operational query failed: %s", exc)
        return None
    return None


def _get_operational_context(query: str = "") -> str:
    """Contexto amplio, seguro y de solo lectura para consultas del dashboard."""
    drivers = []
    audit_events = []
    trip_messages = []
    matched_trips = []
    matched_drivers = []
    matched_passengers = []
    detail_events = []
    detail_messages = []
    anomalies = []
    search_text = ""
    try:
        with get_cursor() as cur:
            cur.execute("""
                SELECT status, count(*) AS total
                FROM livi_trips
                GROUP BY status
                ORDER BY status
            """)
            totals = ", ".join(f"{r['status'] or 'sin_estado'}={r['total']}" for r in cur.fetchall())
            cur.execute("""
                SELECT t.id, t.origen, t.destino, t.status, t.tracking_driver_name,
                       du.name AS assigned_driver_name,
                       t.assigned_driver_user_id,
                       t.tracking_plate, t.service_type_name, t.service_type_id,
                       t.payment_status, t.payment_method, t.payment_provider, t.paid_at,
                       t.fare, t.original_fare, t.final_fare,
                       t.tracking_message_sent_at, t.tracking_message_status, t.tracking_message_error,
                       t.created_at, t.updated_at
                FROM livi_trips t
                LEFT JOIN livre_users du ON du.id = t.assigned_driver_user_id
                ORDER BY t.updated_at DESC NULLS LAST
                LIMIT 15
            """)
            recent = cur.fetchall()
            lines = [f"Estados de viajes: {totals or 'sin datos'}"]
            for row in recent:
                lines.append(
                    f"Viaje {row['id']}: estado={row['status'] or 'sin estado'}; "
                    f"origen={row['origen'] or '—'}; destino={row['destino'] or '—'}; "
                    f"servicio={row['service_type_name'] or row['service_type_id'] or '—'}; "
                    f"pago={row['payment_status'] or '—'} / medio={row['payment_method'] or '—'} / proveedor={row['payment_provider'] or '—'}; "
                    f"pagado={row['paid_at'] or '—'}; "
                    f"chofer={row['assigned_driver_name'] or row['tracking_driver_name'] or 'sin asignar'}; "
                    f"tracking={row['tracking_message_status'] or 'no registrado'}; tracking_enviado={row['tracking_message_sent_at'] or 'no'}; "
                    f"patente={row['tracking_plate'] or '—'}; "
                    f"actualizado={row['updated_at'] or row['created_at']}"
                )
            cur.execute("""
                SELECT COUNT(*) AS total,
                       COUNT(*) FILTER (WHERE operational_status IN ('available','unavailable','out_of_service')) AS operational_accounts
                FROM livre_driver_accounts
            """)
            driver_totals = cur.fetchone() or {}
            cur.execute("SELECT COUNT(*) AS total FROM livre_trip_messages")
            message_total = cur.fetchone() or {}
            cur.execute("SELECT COUNT(*) AS total FROM livre_crm_commissions")
            commission_total = cur.fetchone() or {}
            cur.execute(f"""
                SELECT u.name, u.username, {EFFECTIVE_STATUS} AS operational_status, a.active
                FROM livre_driver_accounts a
                JOIN livre_users u ON u.id = a.user_id
                WHERE a.active AND a.location_updated_at >= NOW() - INTERVAL '1 day'
                ORDER BY u.name NULLS LAST
                LIMIT 60
            """)
            drivers = cur.fetchall()
            cur.execute("""
                SELECT trip_id, event_type, actor_role, new_status, created_at, metadata
                FROM livre_trip_audit_events
                ORDER BY created_at DESC, id DESC
                LIMIT 15
            """)
            audit_events = cur.fetchall()
            cur.execute("""
                SELECT trip_id, channel, sender_role, body, created_at
                FROM livre_trip_messages
                ORDER BY created_at DESC, id DESC
                LIMIT 15
            """)
            trip_messages = cur.fetchall()
            cur.execute("""
                SELECT id, status, passenger_name, assigned_driver_user_id, tracking_message_status, updated_at
                FROM livi_trips
                WHERE status IN ('assigned', 'arriving', 'in_progress')
                  AND updated_at < NOW() - INTERVAL '15 minutes'
                ORDER BY updated_at ASC LIMIT 15
            """)
            anomalies = cur.fetchall()
            matched_trips = []
            matched_drivers = []
            matched_passengers = []
            search_text = str(query or '').strip()[:120]
            wants_first = bool(re.search(r"\b(primer|primero|inicial|desde siempre|más antiguo)\b", search_text, re.IGNORECASE))
            wants_last = bool(re.search(r"\b(último|ultimo|más reciente|reciente)\b", search_text, re.IGNORECASE))
            if wants_first or wants_last:
                ordering = "created_at ASC NULLS LAST, id ASC" if wants_first else "created_at DESC NULLS LAST, id DESC"
                cur.execute(f"""
                    SELECT t.id, t.status, t.passenger_name, t.whatsapp_user, t.origen, t.destino,
                           t.assigned_driver_user_id, COALESCE(du.name, t.tracking_driver_name) AS driver_name,
                           t.fare, t.created_at, t.updated_at
                    FROM livi_trips t
                    LEFT JOIN livre_users du ON du.id = t.assigned_driver_user_id
                    ORDER BY {ordering} LIMIT 1
                """)
                anchor = cur.fetchone()
                if anchor:
                    matched_trips = [anchor]
                    lines.append("Consulta temporal: " + ("primer viaje registrado" if wants_first else "último viaje registrado"))
                    lines.append(f"Viaje encontrado: id={anchor['id']}; fecha={anchor['created_at']}; estado={anchor['status'] or 'sin estado'}; pasajero={anchor['passenger_name'] or '—'}; origen={anchor['origen'] or '—'}; destino={anchor['destino'] or '—'}; chofer={anchor['driver_name'] or 'sin asignar'}; tarifa={anchor['fare'] or '—'}")
            if search_text and not (wants_first or wants_last):
                term = f"%{search_text}%"
                cur.execute("""
                    SELECT t.id, t.status, t.passenger_name, t.whatsapp_user, t.origen, t.destino,
                           t.assigned_driver_user_id, COALESCE(du.name, t.tracking_driver_name) AS driver_name,
                           t.fare, t.tracking_message_status, t.tracking_message_sent_at, t.created_at, t.updated_at
                    FROM livi_trips t
                    LEFT JOIN livre_users du ON du.id = t.assigned_driver_user_id
                    WHERE CAST(t.id AS TEXT) ILIKE %s OR COALESCE(t.passenger_name, '') ILIKE %s
                       OR COALESCE(t.whatsapp_user, '') ILIKE %s OR t.origen ILIKE %s OR t.destino ILIKE %s
                       OR COALESCE(du.name, '') ILIKE %s
                    ORDER BY t.updated_at DESC NULLS LAST LIMIT 10
                """, [term] * 6)
                matched_trips = cur.fetchall()
                cur.execute(f"""
                    SELECT u.name, u.username, {EFFECTIVE_STATUS} AS operational_status, a.active
                    FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id
                    WHERE u.name ILIKE %s OR u.username ILIKE %s
                    ORDER BY u.name LIMIT 10
                """, [term, term])
                matched_drivers = cur.fetchall()
                cur.execute("""
                    SELECT id, first_name, last_name, phone, whatsapp_user
                    FROM livre_crm_passengers
                    WHERE first_name ILIKE %s OR last_name ILIKE %s OR phone ILIKE %s OR whatsapp_user ILIKE %s
                    ORDER BY id DESC LIMIT 10
                """, [term] * 4)
                matched_passengers = cur.fetchall()
                trip_ids = {int(row['id']) for row in matched_trips if row.get('id') is not None}
                explicit_trip = re.search(r"(?:viaje|trip)?\s*#?\s*(\d{1,8})\b", search_text, re.IGNORECASE)
                if explicit_trip:
                    trip_ids.add(int(explicit_trip.group(1)))
                if trip_ids:
                    ids = list(trip_ids)
                    cur.execute("""
                        SELECT trip_id, actor_role, event_type, previous_status, new_status, created_at, metadata
                        FROM livre_trip_audit_events WHERE trip_id = ANY(%s)
                        ORDER BY created_at ASC, id ASC LIMIT 200
                    """, (ids,))
                    detail_events = cur.fetchall()
                    cur.execute("""
                        SELECT trip_id, channel, sender_role, body, created_at
                        FROM livre_trip_messages WHERE trip_id = ANY(%s)
                        ORDER BY created_at ASC, id ASC LIMIT 200
                    """, (ids,))
                    detail_messages = cur.fetchall()
        lines.insert(1, f"Choferes registrados: {driver_totals.get('total', 0)}; mensajes: {message_total.get('total', 0)}; registros de comisiones: {commission_total.get('total', 0)}")
        lines.append("Choferes conectados en el último día:")
        lines.extend(f"- {driver['name'] or driver['username'] or 'Sin nombre'}; estado={driver['operational_status'] or 'sin estado'}; activo={driver['active']}" for driver in drivers)
        lines.append("Historial reciente de eventos:")
        lines.extend(f"- viaje={event['trip_id']}; evento={event['event_type']}; actor={event['actor_role'] or '—'}; estado={event['new_status'] or '—'}; fecha={event['created_at']}; detalle={event['metadata'] or {}}" for event in audit_events)
        lines.append("Mensajes recientes de viajes:")
        lines.extend(f"- viaje={message['trip_id']}; canal={message['channel']}; emisor={message['sender_role']}; fecha={message['created_at']}; texto={str(message['body'] or '')[:500]}" for message in trip_messages)
        lines.append("Posibles alertas operativas:")
        lines.extend(f"- viaje={item['id']}; estado={item['status']}; pasajero={item['passenger_name'] or '—'}; asignado={item['assigned_driver_user_id'] or 'no'}; tracking={item['tracking_message_status'] or '—'}; última actualización={item['updated_at']}" for item in anomalies)
        if not anomalies:
            lines.append("- sin viajes operativos estancados detectados en la ventana de 15 minutos")
        if search_text:
            lines.append(f"Resultados específicos para la consulta: {search_text}")
            lines.extend(f"- viaje={trip['id']}; estado={trip['status']}; pasajero={trip['passenger_name'] or '—'}; whatsapp={trip['whatsapp_user'] or '—'}; origen={trip['origen']}; destino={trip['destino']}; chofer={trip['driver_name'] or 'sin asignar'}; tarifa={trip['fare'] or '—'}; tracking={trip['tracking_message_status'] or '—'}; tracking_enviado={trip['tracking_message_sent_at'] or 'no'}" for trip in matched_trips)
            lines.extend(f"- chofer={driver['name'] or driver['username']}; estado={driver['operational_status'] or '—'}; activo={driver['active']}" for driver in matched_drivers)
            lines.extend(f"- cliente={passenger['first_name']} {passenger['last_name']}; whatsapp={passenger['whatsapp_user'] or passenger['phone'] or '—'}" for passenger in matched_passengers)
            lines.append("Línea temporal de los viajes encontrados:")
            lines.extend(f"- viaje={event['trip_id']}; {event['created_at']}; {event['event_type']}; {event['previous_status'] or '—'}→{event['new_status'] or '—'}; actor={event['actor_role'] or '—'}; detalle={event['metadata'] or {}}" for event in detail_events)
            lines.extend(f"- viaje={message['trip_id']}; {message['created_at']}; {message['channel']}; {message['sender_role']}: {str(message['body'] or '')[:500]}" for message in detail_messages)
        return "\n".join(lines)[:15000]
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("No se pudo cargar contexto operacional: %s", exc)
        return ""
