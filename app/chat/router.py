import re
import os
import unicodedata
import httpx
from decimal import Decimal
from difflib import SequenceMatcher

from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form, Request
from pydantic import BaseModel, Field
from typing import Literal
from fastapi.responses import StreamingResponse, Response
from app.core.jwt import require_auth
from app.voice.factory import get_voice_provider
from app.llm.factory import get_llm_provider
from app.context.provider import get_livre_sources
from app.compiler.base_compiler import compile_base_context
from app.compiler.style_compiler import compile_style_context
from app.memory.service import read_user_memory, save_message_to_memory
from app.memory.repository import search_memory_by_embedding
from app.memory.structured_ingestion import search_structured_knowledge
from app.core.database import get_cursor, get_cursor_dep
from app.core.encryption import decrypt
from app.chat.models import ChatRequest, Message, SynthesizeRequest
from app.chat.actions import make_proposal, read_proposal, require_text, require_money
from app.mobility.router import request_trip, quote_trip
from app.mobility.schemas import TripRequest, TripQuoteRequest
from app.integrations.google_maps import geocode_suggestions, route_distance_km
from app.integrations.historical_quote import historical_options
import app.chat.repository as repo

router = APIRouter(prefix="/chat", tags=["chat"])


@router.get("/voice-token")
async def dashboard_voice_token(user: dict = Depends(require_auth)):
    """Return a short-lived ElevenLabs ConvAI URL for the dashboard operator."""
    api_key = os.getenv("ELEVENLABS_API_KEY")
    agent_id = os.getenv("ELEVENLABS_DASHBOARD_AGENT_ID") or os.getenv("ELEVENLABS_DRIVER_AGENT_ID", os.getenv("ELEVENLABS_AGENT_ID"))
    if not api_key or not agent_id:
        raise HTTPException(status_code=503, detail="Servicio de voz no configurado")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                "https://api.elevenlabs.io/v1/convai/conversation/get-signed-url",
                headers={"xi-api-key": api_key},
                params={"agent_id": agent_id},
            )
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail="No se pudo conectar con el servicio de voz") from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="ElevenLabs rechazó la sesión de voz")
    payload = response.json()
    if not payload.get("signed_url"):
        raise HTTPException(status_code=502, detail="ElevenLabs no devolvió una sesión válida")
    from app.voice.conversation_token import conversation_token
    import asyncio as _asyncio
    token = await _asyncio.to_thread(conversation_token, agent_id)
    return {"signed_url": payload["signed_url"], "conversation_token": token}


class LiviActionPreview(BaseModel):
    action_type: Literal["create_trip"]
    payload: dict = Field(default_factory=dict)
    chat_id: str | None = None


class LiviActionConfirm(BaseModel):
    proposal: str = Field(min_length=20)
    chat_id: str | None = None


def _get_all_memory(user_id: str, chat_id: str | None = None, max_chars: int = 12000) -> str:
    """Trae toda la memoria del usuario desencriptada."""
    try:
        with get_cursor() as cur:
            cur.execute("""
                SELECT md.name, mr.data
                FROM memory_rows mr
                JOIN memory_documents md ON md.id = mr.document_id
                WHERE md.user_id = %s AND md.key NOT LIKE 'chat_log%'
                  AND (md.chat_id IS NULL OR md.chat_id = %s)
                ORDER BY mr.created_at ASC
            """, [user_id, chat_id])
            rows = cur.fetchall()
        if not rows:
            return ""
        lines = []
        for r in rows:
            msg = r["data"].get("message", "")
            if not msg:
                continue
            try:
                msg = decrypt(msg)
            except Exception:
                pass
            lines.append(f"[{r['name']}]\n{msg.strip()}")
        result = "\n\n".join(lines)
        if len(result) > max_chars:
            result = result[:max_chars].rsplit("\n\n", 1)[0]
        return result
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"_get_all_memory error: {e}")
        return ""


def _search_memory(user_id: str, query: str, chat_id: str | None = None) -> str:
    """Combina corpus empresarial estructurado y memoria privada del chat."""
    lines = []
    max_chars = 12000
    try:
        for row in search_structured_knowledge(query, limit=8):
            lines.append(
                f"[Datos estructurados — {row['source_table']} — similitud {row['similarity']:.2f}]\n"
                f"{row['content'][:2500]}"
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("No se pudo buscar corpus estructurado: %s", exc)

    rows = search_memory_by_embedding(user_id, query, chat_id=chat_id, limit=12)
    for r in rows:
        msg = r["data"].get("message", "")
        if not msg:
            continue
        try:
            msg = decrypt(msg)
        except Exception:
            pass
        lines.append(f"[{r['name']}]\n{msg.strip()[:1200]}")
    result = "\n\n".join(lines)
    if len(result) > max_chars:
        result = result[:max_chars].rsplit("\n\n", 1)[0]
    return result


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


def _last_company_trip_reply() -> str:
    """Respuesta fija desde la base: el viaje con fecha de creación más reciente."""
    from zoneinfo import ZoneInfo
    try:
        with get_cursor() as last_cur:
            last_cur.execute("""
                SELECT id, status, passenger_name, origen, destino, final_fare, created_at, updated_at,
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
        f"Estado: {trip['status'] or 'sin estado'}. {trip['origen'] or '?'} → {trip['destino'] or '?'}. "
        f"Pasajero: {trip['passenger_name'] or '—'}. Chofer: {trip['driver_name'] or 'sin asignar'}. "
        f"Tarifa: {trip['final_fare'] or '—'}."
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
        except Exception:
            first_trip = None
        if not first_trip:
            return "La base no tiene viajes con fecha registrada; no puedo afirmar cuál fue el primero."
        return (
            f"El primer viaje registrado de la empresa fue el viaje {first_trip['id']}: "
            f"{first_trip['origen']} → {first_trip['destino']}; "
            f"pasajero={_safe_person_label(first_trip['passenger_name'])}; "
            f"chofer={first_trip['driver_name'] or 'sin asignar'}; "
            f"estado={first_trip['status']}; fecha={first_trip['created_at']}."
        )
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

                cur.execute("""
                    SELECT id, status, whatsapp_user, origen, destino, created_at
                    FROM livi_trips
                    WHERE created_at AT TIME ZONE 'America/Argentina/Buenos_Aires' >= (CURRENT_TIMESTAMP AT TIME ZONE 'America/Argentina/Buenos_Aires')::date
                      AND created_at AT TIME ZONE 'America/Argentina/Buenos_Aires' < ((CURRENT_TIMESTAMP AT TIME ZONE 'America/Argentina/Buenos_Aires')::date + INTERVAL '1 day')
                    ORDER BY created_at DESC, id DESC LIMIT 50
                """)
                rows = cur.fetchall()
                return '\n'.join([f"Encontré {len(rows)} viaje(s) de hoy:"] + [f"- Viaje {row['id']}: {row['status']}; origen del pedido={'WhatsApp' if row['whatsapp_user'] else 'Dashboard/web'}; {row['origen']} → {row['destino']}; fecha={row['created_at']}" for row in rows]) if rows else 'No hay viajes registrados hoy.'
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


def _deterministic_reply(query: str) -> str | None:
    text = str(query or '').strip().casefold()
    if "viaje" in text and any(token in text for token in ("crear", "podes", "podés", "puede", "podría")):
        return "Sí, puedo ayudarte a prepararlo. ¿Cuál es el origen y cuál es el destino?"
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
                LIMIT 100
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
                       COUNT(*) FILTER (WHERE status IN ('available','unavailable','out_of_service')) AS operational_accounts
                FROM livre_driver_accounts
            """)
            driver_totals = cur.fetchone() or {}
            cur.execute("SELECT COUNT(*) AS total FROM livre_trip_messages")
            message_total = cur.fetchone() or {}
            cur.execute("SELECT COUNT(*) AS total FROM livre_crm_commissions")
            commission_total = cur.fetchone() or {}
            cur.execute("""
                SELECT u.name, u.username, a.operational_status, a.active
                FROM livre_driver_accounts a
                JOIN livre_users u ON u.id = a.user_id
                ORDER BY u.name NULLS LAST
                LIMIT 250
            """)
            drivers = cur.fetchall()
            cur.execute("""
                SELECT trip_id, event_type, actor_role, new_status, created_at, metadata
                FROM livre_trip_audit_events
                ORDER BY created_at DESC, id DESC
                LIMIT 40
            """)
            audit_events = cur.fetchall()
            cur.execute("""
                SELECT trip_id, channel, sender_role, body, created_at
                FROM livre_trip_messages
                ORDER BY created_at DESC, id DESC
                LIMIT 40
            """)
            trip_messages = cur.fetchall()
            cur.execute("""
                SELECT id, status, passenger_name, assigned_driver_user_id, tracking_message_status, updated_at
                FROM livi_trips
                WHERE status IN ('assigned', 'arriving', 'in_progress')
                  AND updated_at < NOW() - INTERVAL '15 minutes'
                ORDER BY updated_at ASC LIMIT 40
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
                cur.execute("""
                    SELECT t.id, t.status, t.passenger_name, t.whatsapp_user, t.origen, t.destino,
                           t.assigned_driver_user_id, COALESCE(du.name, t.tracking_driver_name) AS driver_name,
                           t.fare, t.tracking_message_status, t.tracking_message_sent_at, t.created_at, t.updated_at
                    FROM livi_trips t
                    LEFT JOIN livre_users du ON du.id = t.assigned_driver_user_id
                    WHERE CAST(t.id AS TEXT) ILIKE %s OR COALESCE(t.passenger_name, '') ILIKE %s
                       OR COALESCE(t.whatsapp_user, '') ILIKE %s OR t.origen ILIKE %s OR t.destino ILIKE %s
                       OR COALESCE(du.name, '') ILIKE %s
                    ORDER BY t.updated_at DESC NULLS LAST LIMIT 25
                """, [term] * 6)
                matched_trips = cur.fetchall()
                cur.execute("""
                    SELECT u.name, u.username, a.operational_status, a.active
                    FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id
                    WHERE u.name ILIKE %s OR u.username ILIKE %s
                    ORDER BY u.name LIMIT 25
                """, [term, term])
                matched_drivers = cur.fetchall()
                cur.execute("""
                    SELECT id, first_name, last_name, phone, whatsapp_user
                    FROM livre_crm_passengers
                    WHERE first_name ILIKE %s OR last_name ILIKE %s OR phone ILIKE %s OR whatsapp_user ILIKE %s
                    ORDER BY id DESC LIMIT 25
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
        lines.append("Directorio de choferes:")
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
        return "\n".join(lines)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("No se pudo cargar contexto operacional: %s", exc)
        return ""


_RULES_FIRST = os.getenv("LIVI_RULES_FIRST") == "1"
_PENDING_TRIPS: dict[str, dict] = {}
_CONFIRM_RE = re.compile(r"^\s*(s[ií]\b|confirm\w*|dale\b|hacelo|crealo|créalo)", re.I)
_CANCEL_RE = re.compile(r"^\s*(no\b|cancel\w*|olvidalo|olvídalo)", re.I)

TRIP_TOOL_SPECS = [
    {
        "name": "cambiar_disponibilidad_chofer",
        "description": "Cambia el estado operativo de un chofer: disponible, no disponible o fuera de servicio. Se aplica de inmediato cuando el operador lo pide.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "chofer": {"type": "STRING", "description": "Nombre y/o apellido del chofer"},
                "estado": {"type": "STRING", "description": "disponible, no disponible o fuera de servicio"},
            },
            "required": ["chofer", "estado"],
        },
    },
    {
        "name": "cotizar_viaje",
        "description": "Cotiza un viaje entre dos direcciones de Bahía Blanca con la tarifa vigente. No crea ningún viaje.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origen": {"type": "STRING", "description": "Dirección de origen"},
                "destino": {"type": "STRING", "description": "Dirección de destino"},
            },
            "required": ["origen", "destino"],
        },
    },
    {
        "name": "cancelar_viaje",
        "description": "Prepara la cancelación de un viaje abierto (buscando chofer, asignado o en curso). No lo cancela hasta que el operador responda 'confirmar'.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"viaje_id": {"type": "INTEGER", "description": "Número de viaje"}},
            "required": ["viaje_id"],
        },
    },
    {
        "name": "proponer_viaje",
        "description": "Prepara la creación de un viaje para que el operador lo confirme. No lo crea hasta que el operador responda que sí.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origen": {"type": "STRING", "description": "Dirección de origen"},
                "destino": {"type": "STRING", "description": "Dirección de destino"},
                "pasajero": {"type": "STRING", "description": "Nombre del pasajero"},
                "tipo": {"type": "STRING", "description": "'express' (efectivo al conductor) o 'ahorro' (Mercado Pago). Obligatorio: preguntarlo al operador antes."},
            },
            "required": ["origen", "destino", "pasajero", "tipo"],
        },
    },
]


def _dummy_request():
    from starlette.requests import Request as StarletteRequest
    return StarletteRequest({"type": "http", "method": "POST", "path": "/chat", "headers": [],
                             "client": ("127.0.0.1", 0), "query_string": b""})


BB_LAT = (-38.95, -38.55)
BB_LON = (-62.45, -62.05)


def _in_bahia_blanca(address: str) -> tuple[bool, str]:
    from app.integrations.nominatim import geocode_address as _geo
    try:
        geo = _geo(address)
        lat, lon = float(geo["latitude"]), float(geo["longitude"])
    except Exception:  # noqa: BLE001
        return False, address
    inside = BB_LAT[0] <= lat <= BB_LAT[1] and BB_LON[0] <= lon <= BB_LON[1]
    return inside, geo.get("formatted_address") or address


def _normalize_address(text: str) -> str:
    """Sin localidad explícita (sin coma), se asume Bahía Blanca."""
    clean = (text or "").strip()
    if "," not in clean:
        clean = f"{clean}, Bahía Blanca"
    return clean


def _safe_quote(origin: str, destination: str) -> dict:
    from fastapi import HTTPException as _HTTPException
    from app.mobility.router import compute_trip_quote
    try:
        return compute_trip_quote(TripQuoteRequest(origin=origin, destination=destination))
    except _HTTPException as exc:
        from app.integrations.google_maps import geocode_suggestions
        from app.integrations.nominatim import geocode_address as _geo
        bad = []
        for label in (origin, destination):
            try:
                _geo(label)
            except Exception:  # noqa: BLE001
                bad.append(label)
        names = " y ".join(f"'{b}'" for b in bad) or f"'{origin}' / '{destination}'"
        raise RuntimeError(f"No pude ubicar {names} en Bahía Blanca. Pedí al operador que confirme la dirección con altura, por ejemplo 'Vieites 100, Bahía Blanca'.") from exc


def _trip_tool(name: str, args: dict, user_id: str, chat_id: str | None) -> str:
    import time
    origin = _normalize_address(str(args.get("origen", "")))
    destination = _normalize_address(str(args.get("destino", "")))
    if name in ("cotizar_viaje", "proponer_viaje"):
        for raw, label in ((args.get("origen", ""), origin), (args.get("destino", ""), destination)):
            if "," in str(raw):
                continue  # el operador indicó la localidad: se respeta (playa, otra ciudad, etc.)
            inside, _ = _in_bahia_blanca(label)
            if not inside:
                return (f"'{label}' no quedó ubicada en Bahía Blanca. Pedile al operador que confirme la dirección "
                        "y la localidad (por ejemplo 'Vieites 100, Bahía Blanca') antes de cotizar.")
    if name == "cotizar_viaje":
        quote = _safe_quote(origin, destination)
        opts = {o["service_type_id"]: o for o in quote.get("options", [])}
        parts = [f"Cotización de {origin} a {destination} ({quote.get('distance_km')} km):"]
        if 1 in opts:
            parts.append(f"- Livre Express (efectivo al conductor): ARS {opts[1]['fare']}")
        if 2 in opts:
            parts.append(f"- Livre Ahorro: ARS {opts[2]['fare']}")
        parts.append("No se creó ningún viaje.")
        return "\n".join(parts)
    if name == "cancelar_viaje":
        import time as _t
        trip_id = int(args.get("viaje_id"))
        with get_cursor() as cur:
            cur.execute("SELECT id, status, origen, destino FROM livi_trips WHERE id = %s", (trip_id,))
            row = cur.fetchone()
        if not row:
            return f"No existe el viaje {trip_id}."
        if row["status"] in ("completed", "cancelled", "lost"):
            return f"El viaje {trip_id} ya está en estado {row['status']}; no hace falta cancelarlo."
        if chat_id:
            _PENDING_TRIPS[chat_id] = {"kind": "cancel", "trip_id": trip_id, "user_id": str(user_id), "expires": _t.time() + 600}
        return (f"Propuesta lista, todavía no cancelada: viaje {trip_id} ({row.get('origen') or '?'} → "
                f"{row.get('destino') or '?'}, estado {row['status']}). Pedile al operador que responda 'confirmar' para cancelarlo.")
    if name == "proponer_viaje":
        passenger = str(args.get("pasajero", "")).strip() or "Pasajero"
        quote = _safe_quote(origin, destination)
        opts = {o["service_type_id"]: o for o in quote.get("options", [])}
        tipo = str(args.get("tipo", "") or "").strip().lower()
        wanted = {"express": 1, "premium": 1, "ahorro": 2, "livre ahorro": 2, "libre ahorro": 2, "livre express": 1, "libre express": 1, "libre premium": 1, "livre premium": 1}.get(tipo)
        if wanted is None or wanted not in opts:
            prem = f"Livre Express (efectivo) ARS {opts[1]['fare']}" if 1 in opts else "Express no disponible"
            ahor = f"Livre Ahorro ARS {opts[2]['fare']}" if 2 in opts else "Ahorro no disponible"
            if chat_id:
                import time as _t2
                _PENDING_TRIPS[chat_id] = {"kind": "choose", "passenger": passenger, "origin": origin,
                                           "destination": destination,
                                           "options": {k: v for k, v in opts.items()},
                                           "user_id": str(user_id), "expires": _t2.time() + 600}
            return (f"Antes de crear el viaje, elegí el servicio: {prem} o {ahor}. "
                    "Respondé 'express' o 'ahorro'.")
        chosen = opts[wanted]
        payload = {
            "origin": origin,
            "destination": destination,
            "passenger": passenger,
            "whatsapp_user": passenger if len(passenger) >= 2 else "dashboard",
            "fare": str(chosen["fare"]),
            "service_type_id": wanted,
            "activity_type": "real",
        }
        if chat_id:
            _PENDING_TRIPS[chat_id] = {"kind": "create", "payload": payload, "user_id": str(user_id), "expires": time.time() + 600}
        return (f"Propuesta lista, todavía no creada: viaje para {passenger} de {origin} a {destination} "
                f"por ARS {payload['fare']} ({'Livre Express' if wanted == 1 else 'Livre Ahorro'}). Pedile al operador que responda 'confirmar' para crearlo "
                f"(vence en 10 minutos).")
    return f"Herramienta desconocida: {name}"


def _execute_cancel(trip_id: int, user_id: str) -> str:
    import time as _t
    try:
        with get_cursor() as cur:
            cur.execute(
                """
                UPDATE livi_trips
                   SET status = 'cancelled', updated_at = now()
                 WHERE id = %s AND status NOT IN ('completed', 'cancelled', 'lost')
                 RETURNING id, status
                """,
                (trip_id,),
            )
            row = cur.fetchone()
            if not row:
                return f"No cancelé el viaje {trip_id}: ya no estaba abierto."
            cur.execute(
                """
                INSERT INTO livre_trip_audit_events
                    (trip_id, actor_user_id, actor_role, event_type, new_status, event_key, metadata)
                VALUES (%s, %s, 'operator', 'operator_cancelled', 'cancelled', %s, '{"source":"livi"}'::jsonb)
                ON CONFLICT (event_key) DO NOTHING
                """,
                (trip_id, str(user_id), f"operator_cancelled:{trip_id}:{int(_t.time())}"),
            )
        return f"Viaje {trip_id} cancelado."
    except Exception as exc:  # noqa: BLE001
        return f"No pude cancelar el viaje {trip_id}: {exc}"


def _confirm_pending(query: str, user_id: str, chat_id: str | None) -> str | None:
    """Crea o descarta el viaje propuesto cuando el operador responde en el mismo chat (texto o voz)."""
    import time
    if not chat_id or chat_id not in _PENDING_TRIPS:
        return None
    pending = _PENDING_TRIPS[chat_id]
    if pending["expires"] < time.time() or pending["user_id"] != str(user_id):
        _PENDING_TRIPS.pop(chat_id, None)
        return None
    if _CANCEL_RE.match(query or ""):
        _PENDING_TRIPS.pop(chat_id, None)
        return "Listo, descarté la propuesta. No se cambió ni se envió nada."
    if pending.get("kind") == "choose":
        pick = None
        low = (query or "").strip().lower()
        if re.search(r"\b(express|premium)\b", low):
            pick = 1
        elif re.search(r"\bahorro\b", low):
            pick = 2
        if pick is None or pick not in pending["options"]:
            return None
        _PENDING_TRIPS.pop(chat_id, None)
        chosen = pending["options"][pick]
        payload = {
            "origin": pending["origin"], "destination": pending["destination"],
            "passenger": pending["passenger"], "whatsapp_user": pending["passenger"],
            "fare": str(chosen["fare"]), "service_type_id": pick, "activity_type": "real",
        }
        _PENDING_TRIPS[chat_id] = {"kind": "create", "payload": payload, "user_id": str(user_id), "expires": time.time() + 600}
        label = "Livre Express" if pick == 1 else "Livre Ahorro"
        return (f"Listo, propuesta: viaje para {payload['passenger']} de {payload['origin']} a {payload['destination']} "
                f"por ARS {payload['fare']} ({label}). Respondé 'confirmar' para crearlo.")
    if not _CONFIRM_RE.match(query or ""):
        return None
    _PENDING_TRIPS.pop(chat_id, None)
    if pending.get("kind") == "cancel":
        return _execute_cancel(pending["trip_id"], user_id)
    if pending.get("kind") == "edit":
        from app.chat.livi_admin_actions import execute_edit
        return execute_edit(pending)
    if pending.get("kind") == "whatsapp":
        from app.chat.livi_admin_actions import execute_whatsapp
        return execute_whatsapp(pending)
    payload = pending["payload"]
    try:
        with get_cursor() as cur:
            trip = request_trip(TripRequest(**payload), _dummy_request(), cur, user=None)
        trip_id = getattr(trip, "trip_id", None) or (trip.get("trip_id") if isinstance(trip, dict) else None)
        return (f"Viaje creado (id {trip_id}) para {payload['passenger']}: "
                f"{payload['origin']} → {payload['destination']} por ARS {payload['fare']}.")
    except Exception as exc:  # noqa: BLE001
        return f"No pude crear el viaje: {exc}"


def _run_tool_chain(system_prompt: str, chat_messages: list[dict], user_id: str | None = None, chat_id: str | None = None) -> str:
    """Orden: OpenAI (pago, principal) -> Groq (gratis) -> Gemini (gratis, último recurso)."""
    import time
    from app.chat.admin_lookup import TOOL_SPECS, execute_tool
    from app.llm import call_log

    from app.chat.livi_admin_actions import EDIT_TOOL_SPECS, propose_edit, propose_whatsapp
    specs = TOOL_SPECS + TRIP_TOOL_SPECS + EDIT_TOOL_SPECS

    def execute(name: str, args: dict) -> str:
        if name in ("proponer_edicion", "proponer_whatsapp"):
            reply, pending = (propose_edit if name == "proponer_edicion" else propose_whatsapp)(args)
            if pending and chat_id:
                _PENDING_TRIPS[chat_id] = {**pending, "user_id": str(user_id or ""), "expires": time.time() + 600}
            return reply
        if name in ("cotizar_viaje", "proponer_viaje", "cancelar_viaje"):
            return _trip_tool(name, args, user_id or "", chat_id)
        if name == "cambiar_disponibilidad_chofer":
            from app.chat.admin_lookup import set_driver_availability
            return set_driver_availability(str(args.get("chofer", "")), str(args.get("estado", "")))
        return execute_tool(name, args)
    from app.llm.tools_loop import run_openai_compatible
    from app.llm.gemini import generate_with_tools, _load_api_keys

    chain = []
    if os.getenv("OPENAI_API_KEY"):
        chain.append(("openai", os.getenv("OPENAI_MODEL", "gpt-4.1-mini"), lambda m: run_openai_compatible(
            "https://api.openai.com/v1/chat/completions", os.getenv("OPENAI_API_KEY"), m,
            system_prompt, chat_messages, specs, execute)))
    if os.getenv("GROQ_API_KEY"):
        chain.append(("groq", os.getenv("GROQ_TOOL_MODEL", "llama-3.3-70b-versatile"), lambda m: run_openai_compatible(
            "https://api.groq.com/openai/v1/chat/completions", os.getenv("GROQ_API_KEY"), m,
            system_prompt, chat_messages, specs, execute)))
    gemini_keys = _load_api_keys()
    if gemini_keys:
        gmodel = os.getenv("LLM_MODEL", "gemini-3.1-flash-lite")
        chain.append(("gemini", gmodel, lambda m: (generate_with_tools(
            system_prompt, chat_messages, specs, execute, model=m, keys=gemini_keys), [])))

    print(f">>> [LLM] cadena={[name for name, _, _ in chain] or 'VACIA'}", flush=True)
    last_error = None
    for name, model, run in chain:
        started = time.time()
        try:
            reply, used = run(model)
            call_log.record(name, model, used, int((time.time() - started) * 1000), True)
            return reply
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            call_log.record(name, model, [], int((time.time() - started) * 1000), False, str(exc))
    raise RuntimeError(f"Ningún proveedor respondió: {last_error}")


def _build_system_prompt(user_id: str, query: str = "", chat_id: str | None = None, with_lookup: bool = True) -> str:
    sources = get_livre_sources()
    base_context = compile_base_context(sources)
    style_context = compile_style_context(sources)

    semantic_text = _search_memory(user_id, query, chat_id) if query else ""
    # Una consulta concreta debe usar sólo los resultados relevantes. Mandar
    # toda la memoria histórica puede generar prompts de decenas de MB.
    memory_text = semantic_text or _get_all_memory(user_id, chat_id)

    operational_text = _get_operational_context(query) if with_lookup else ""
    # El texto de "fuente local" con instrucciones de "no encontré" contamina la respuesta: fuera del camino con herramientas.
    if not with_lookup and memory_text:
        memory_text = "\n".join(l for l in memory_text.splitlines() if "Consulta operativa:" not in l and "no se encontró un registro" not in l)
    from app.chat.admin_lookup import admin_context
    lookup_text = admin_context(query) if with_lookup else ""
    if lookup_text:
        operational_text = (operational_text + "\n\n" if operational_text else "") + lookup_text
    print(f">>> SYSTEM PROMPT MEMORY: {len(memory_text)} chars", flush=True)
    return (
        f"Fecha y hora actual: {base_context['fecha_actual']}\n\n"
        + (f"Datos operativos actuales:\n{operational_text}\n\n" if operational_text else "")
        + (f"Contexto operativo relevante:\n{memory_text}\n\n" if memory_text else "")
        + f"Estilo:\n{style_context['sources']['style']}\n\n"
        + "Rol de LIVI dentro del dashboard:\n"
        + "Herramientas: para choferes, vehículos, patentes, propietarios, comisiones o tarifa, consultá con buscar_chofer, buscar_vehiculo, buscar_propietario, resumen_comisiones_mes o ver_tarifa antes de responder; para dónde está un chofer usá ubicacion_chofer y para viajes en curso usá viajes_activos; para cotizar usá cotizar_viaje; para saber quién aceptó o el historial de un viaje usá detalle_viaje; para cancelar un viaje usá cancelar_viaje y pedí 'confirmar'. Si una herramienta devuelve error, decí el error exacto y qué dato falta; nunca inventes etapas, funciones futuras ni limitaciones que no estén en las herramientas. Para la dirección exacta de un chofer usá ubicacion_chofer y decí la calle y el número si aparece. Livi maneja todo el dashboard: para Gestión de viajes usá gestion_viajes, para Operaciones resumen_operaciones, para diagnóstico o cómo viene la empresa diagnostico_empresa (pasá los días), y para Choferes, Vehículos, Propietarios, Pasajeros y Comisiones usá listar. Podés cancelar viajes con cancelar_viaje: nunca digas que no podés cancelar. Hoy es la fecha indicada arriba; convertí 'ayer', 'esta semana' a fechas AAAA-MM-DD. Las direcciones son de Bahía Blanca (incluye Cerri e Ingeniero White) salvo que el operador nombre otra localidad: no preguntes la ciudad. Desde el dashboard los viajes Express y Ahorro se crean sin pago previo: nunca pidas Mercado Pago. No vuelvas a pedir datos que el operador ya dio en esta conversación. Para crear un viaje usá proponer_viaje y decí que queda pendiente de confirmación: nunca digas que fue creado hasta que el operador confirme. Si una búsqueda no encuentra nada, decilo y pedí el dato que falta. Nunca inventes nombres, patentes ni montos.\n\n"
        + "El usuario es un operador autenticado de Livre y este chat tiene acceso de solo lectura a los datos operativos incluidos arriba. "
        + "Cuando pregunte por números, viajes, estados, choferes, mensajes, comisiones o pagos, respondé usando esos datos concretos y aclarando el período o alcance disponible. "
        + "Nunca digas que no tenés acceso a la información interna si la respuesta está en 'Datos operativos actuales' o 'Contexto operativo relevante'. "
        + "Toda interacción debe ser conversacional: si faltan datos, preguntá sólo el próximo dato necesario y conservá los datos ya confirmados. No enumeres requisitos técnicos salvo que el usuario los pida.\n"
        + "Si el usuario pide crear un viaje, no digas que no podés: solicitá los datos faltantes (origen, destino, cliente y tarifa) y prepará una propuesta; nunca ejecutes sin confirmación explícita.\n"
        + "Una propuesta de acción debe terminar con una línea JSON válida en este formato: LIVI_ACTION_PROPOSAL {\"action_type\":\"create_trip\",\"payload\":{...}}. No afirmes que la acción ya fue ejecutada.\n"
        + "Para enviar WhatsApp, por ahora sólo informá que requiere una acción aprobada y confirmación; nunca inventes un envío exitoso.\n"
        + "Regla de preservación de transcripciones de LIVI:\n"
        + "Conservá cada transcripción del usuario literalmente, sin corregir, resumir ni reformular sus palabras. "
        + "Si agregás interpretación, análisis o una decisión, escribila debajo en un bloque separado titulado 'Conclusión'. "
        + "Nunca mezcles la conclusión con la transcripción original ni la presentes como si fuera texto del usuario."
    )


def _is_quota_error(e: Exception) -> bool:
    msg = str(e)
    return "429" in msg or "503" in msg or "fallaron" in msg


def _get_fallback_provider(provider_name: str):
    if provider_name != "groq":
        from app.llm.groq import GroqProvider
        return GroqProvider()
    return None


# ── Acciones de LIVI ──────────────────────────────────────────────────────────

@router.delete("/all")
def delete_all_chats(user: dict = Depends(require_auth)):
    with get_cursor() as cur:
        cur.execute("""
            DELETE FROM memory_rows WHERE document_id IN (
                SELECT id FROM memory_documents WHERE user_id = %s AND chat_id IS NOT NULL
            )
        """, (user["id"],))
        cur.execute("DELETE FROM memory_documents WHERE user_id = %s AND chat_id IS NOT NULL", (user["id"],))
    deleted = repo.delete_all_chats(user["id"])
    return {"ok": True, "deleted": deleted}


@router.post("/actions/preview")
def livi_action_preview(body: LiviActionPreview, request: Request, user: dict = Depends(require_auth)):
    if body.action_type != "create_trip":
        raise HTTPException(status_code=422, detail="Acción no soportada")
    payload = dict(body.payload)
    origin = require_text(payload, "origin", 3, 240)
    destination = require_text(payload, "destination", 3, 240)
    passenger = require_text(payload, "passenger", 2, 120)
    if payload.get("fare") in {None, ""}:
        quote = quote_trip(TripQuoteRequest(origin=origin, destination=destination), request)
        payload["fare"] = quote["fare"]
        payload["service_type_id"] = payload.get("service_type_id") or quote["service_type_id"]
    fare = require_money(payload)
    normalized = {
        "origin": origin,
        "destination": destination,
        "passenger": passenger,
        "whatsapp_user": require_text(payload, "whatsapp_user", 2, 120),
        "fare": str(fare),
        "service_type_id": int(payload.get("service_type_id") or 1),
        "activity_type": "real",
        "scheduled_at": payload.get("scheduled_at"),
    }
    proposal = make_proposal("create_trip", normalized, user["id"], body.chat_id)
    return {"action_id": proposal, "action_type": "create_trip", "summary": f"Crear viaje para {passenger}: {origin} → {destination} por ARS {fare}", "payload": normalized, "requires_confirmation": True}


@router.post("/actions/confirm")
def livi_action_confirm(body: LiviActionConfirm, request: Request, user: dict = Depends(require_auth), cur=Depends(get_cursor_dep)):
    proposal = read_proposal(body.proposal, user["id"], body.chat_id)
    if proposal["action_type"] != "create_trip":
        raise HTTPException(status_code=422, detail="Acción no soportada")
    payload = proposal["payload"]
    trip = request_trip(TripRequest(**payload), request, cur, user=None)
    return {"ok": True, "action_type": "create_trip", "trip": trip.model_dump() if hasattr(trip, "model_dump") else trip}



@router.get("/list")
def list_chats(user: dict = Depends(require_auth)):
    """Devuelve todos los chats del usuario ordenados por actividad."""
    return repo.list_chats(user["id"])


@router.post("/new")
def new_chat(user: dict = Depends(require_auth)):
    """Crea un chat vacío y devuelve su ID."""
    chat = repo.create_chat(user["id"])
    return chat




@router.get("/{chat_id}/messages")
def get_messages(chat_id: str, user: dict = Depends(require_auth)):
    """Devuelve el historial de mensajes de un chat."""
    chat = repo.get_chat(chat_id, user["id"])
    if not chat:
        raise HTTPException(status_code=404, detail="Chat no encontrado")
    messages = repo.get_messages(chat_id, user["id"])
    return {"chat_id": chat_id, "title": chat["title"], "messages": messages}


@router.patch("/{chat_id}/title")
def update_title(chat_id: str, body: dict, user: dict = Depends(require_auth)):
    """Actualiza el título del chat."""
    title = body.get("title", "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="El título no puede estar vacío")
    repo.update_chat_title(chat_id, user["id"], title)
    return {"ok": True}


@router.delete("/{chat_id}")
def delete_chat(chat_id: str, user: dict = Depends(require_auth)):
    """Elimina un chat, todos sus mensajes y sus documentos de memoria."""
    with get_cursor() as cur:
        cur.execute("""
            DELETE FROM memory_rows WHERE document_id IN (
                SELECT id FROM memory_documents WHERE user_id = %s AND chat_id = %s
            )
        """, [user["id"], chat_id])
        cur.execute(
            "DELETE FROM memory_documents WHERE user_id = %s AND chat_id = %s",
            [user["id"], chat_id]
        )
    repo.delete_chat(chat_id, user["id"])
    return {"ok": True}


# ── Chat (enviar mensaje) ─────────────────────────────────────────────────────

@router.get("/llm-status")
def livi_llm_status(limit: int = 20, user: dict = Depends(require_auth)):
    """Qué proveedores están configurados y qué modelo respondió las últimas consultas. Sin secretos."""
    from app.llm import call_log
    from app.llm.gemini import _load_api_keys
    return {
        "chain": [
            {"provider": "openai", "configured": bool(os.getenv("OPENAI_API_KEY")), "model": os.getenv("OPENAI_MODEL", "gpt-4.1-mini")},
            {"provider": "groq", "configured": bool(os.getenv("GROQ_API_KEY")), "model": os.getenv("GROQ_TOOL_MODEL", "llama-3.3-70b-versatile")},
            {"provider": "gemini", "configured": bool(_load_api_keys()), "model": os.getenv("LLM_MODEL", "gemini-3.1-flash-lite")},
        ],
        "recent_calls": call_log.recent(max(1, min(limit, 50))),
    }


@router.get("/voice-diagnostics")
def livi_voice_diagnostics(limit: int = 5, user: dict = Depends(require_auth)):
    """Últimas llamadas del agente del dashboard con su motivo de fin. Solo lectura."""
    read_key = os.getenv("ELEVENLABS_READ_KEY")
    agent_id = os.getenv("ELEVENLABS_DASHBOARD_AGENT_ID")
    if not read_key or not agent_id:
        raise HTTPException(status_code=503, detail="Falta ELEVENLABS_READ_KEY o ELEVENLABS_DASHBOARD_AGENT_ID")
    headers = {"xi-api-key": read_key}
    try:
        with httpx.Client(timeout=15) as client:
            listing = client.get(
                "https://api.elevenlabs.io/v1/convai/conversations",
                headers=headers,
                params={"agent_id": agent_id, "page_size": max(1, min(limit, 10))},
            )
            if listing.status_code >= 400:
                raise HTTPException(status_code=502, detail=f"ElevenLabs respondió {listing.status_code} al listar")
            items = listing.json().get("conversations", [])
            details = []
            for item in items:
                conv_id = item.get("conversation_id")
                detail = client.get(f"https://api.elevenlabs.io/v1/convai/conversations/{conv_id}", headers=headers)
                body = detail.json() if detail.status_code < 400 else {"error": detail.status_code}
                body.pop("transcript", None)
                details.append({
                    "conversation_id": conv_id,
                    "status": body.get("status") or item.get("status"),
                    "call_successful": body.get("analysis", {}).get("call_successful") if isinstance(body.get("analysis"), dict) else None,
                    "duration_secs": item.get("call_duration_secs"),
                    "metadata": body.get("metadata"),
                    "has_error": bool(body.get("error")),
                })
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail="No se pudo conectar con ElevenLabs") from exc
    return {"agent_id": agent_id, "conversations": details}


class LiviVoiceQuery(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    chat_id: str | None = None


@router.post("/voice-query")
def livi_voice_query(body: LiviVoiceQuery, user: dict = Depends(require_auth)):
    """Misma lógica que el chat de texto, para que la voz responda igual que el chat."""
    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="Pregunta vacía")
    history: list[Message] = []
    if body.chat_id:
        try:
            for m in repo.get_messages(body.chat_id, user["id"])[-12:]:
                if m.get("role") in ("user", "assistant") and m.get("content"):
                    history.append(Message(role=m["role"], content=str(m["content"])[:2000]))
        except Exception as exc:  # noqa: BLE001
            print(f">>> [VOICE] history error: {exc}", flush=True)
    result = chat(ChatRequest(messages=history + [Message(role="user", content=question)], chat_id=body.chat_id), user)
    return {"reply": result.get("reply", ""), "chat_id": result.get("chat_id")}


@router.post("")
def chat(body: ChatRequest, user: dict = Depends(require_auth)):
    try:
        # Crear chat si no viene chat_id
        chat_id = body.chat_id
        if chat_id and not repo.get_chat(chat_id, user["id"]):
            chat_id = None  # chat borrado: se crea uno nuevo
        if not chat_id:
            new = repo.create_chat(user["id"])
            chat_id = new["chat_id"]

        # Resolver consultas verificables antes de guardar/meter contexto en el LLM.
        last_user_msg = body.messages[-1] if body.messages else None
        query = last_user_msg.content if last_user_msg else ""
        pending_reply = _confirm_pending(query, user["id"], chat_id)
        if _is_yesterday_query(query) and not re.search(r"\b(conductor|conductores|chofer|choferes|vehículo|vehiculo|pasajero|cliente|viaje|viajes|tarifa|precio|whatsapp)\b", str(query or '').casefold()):
            early_direct = _yesterday_summary_reply(query)
        else:
            early_direct = _pending_trips_reply() if _is_pending_trips_query(query) else _last_company_trip_reply() if _is_last_company_trip_query(query) else ((_first_company_trip_reply() if _is_first_company_trip_query(query) else _direct_operational_reply(query, chat_id=chat_id)) if _RULES_FIRST else None)
        early_direct = pending_reply or (early_direct if (_RULES_FIRST or _is_last_company_trip_query(query) or _is_pending_trips_query(query)) else None)
        if early_direct:
            repo.save_message(chat_id, "user", query)
            save_message_to_memory(user["id"], "user", query, chat_id)
            repo.save_message(chat_id, "assistant", early_direct)
            save_message_to_memory(user["id"], "assistant", early_direct, chat_id)
            return {"reply": early_direct, "chat_id": chat_id}
        # Guardar el mensaje del usuario
        if last_user_msg and last_user_msg.role == "user":
            repo.save_message(chat_id, "user", last_user_msg.content)
            save_message_to_memory(user["id"], "user", last_user_msg.content, chat_id)

            # Auto-título con las primeras palabras del primer mensaje
            chat = repo.get_chat(chat_id, user["id"])
            if chat and chat["title"] == "Nueva conversación":
                auto_title = last_user_msg.content[:50].strip()
                repo.update_chat_title(chat_id, user["id"], auto_title)

        system_prompt = _build_system_prompt(user["id"], query, chat_id)
        import logging
        chat_messages = [
            {**m.model_dump(), "content": m.content[:4000]}
            for m in body.messages[-20:]
        ]
        logging.getLogger(__name__).info("[CHAT DEBUG] prompt_chars=%d message_chars=%d messages=%d provider=%s", len(system_prompt), sum(len(m["content"]) for m in chat_messages), len(chat_messages), body.provider)
        messages = [{"role": "system", "content": system_prompt}] + chat_messages
        direct_reply = _direct_operational_reply(query, chat_id=chat_id) if _RULES_FIRST else None
        deterministic = direct_reply or (_deterministic_reply(query) if _RULES_FIRST else None)
        if deterministic:
            reply = deterministic
        else:
            llm = get_llm_provider(body.provider)
            try:
                reply = _run_tool_chain(_build_system_prompt(user["id"], query, chat_id, with_lookup=False), chat_messages, user["id"], chat_id)
            except RuntimeError:
                # Sin herramientas disponibles: respaldo con el contexto precalculado.
                try:
                    reply = llm.generate(messages)
                except RuntimeError as e:
                    if _is_quota_error(e):
                        fallback = _get_fallback_provider(llm.__class__.__name__.lower().replace("provider", ""))
                        if fallback:
                            reply = fallback.generate(messages)
                        else:
                            raise
                    else:
                        raise

        # Guardar respuesta del asistente
        repo.save_message(chat_id, "assistant", reply)
        save_message_to_memory(user["id"], "assistant", reply, chat_id)

        return {"reply": reply, "chat_id": chat_id}

    except NotImplementedError as e:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Proveedor no disponible")
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en /chat")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")


@router.post("/stream")
def chat_stream(body: ChatRequest, user: dict = Depends(require_auth)):
    try:
        chat_id = body.chat_id
        if chat_id and not repo.get_chat(chat_id, user["id"]):
            chat_id = None  # chat borrado: se crea uno nuevo

        if not chat_id:
            new = repo.create_chat(user["id"])
            chat_id = new["chat_id"]

        # Resolver consultas verificables antes de guardar/meter contexto en el LLM.
        last_user_msg = body.messages[-1] if body.messages else None
        query = last_user_msg.content if last_user_msg else ""
        pending_reply = _confirm_pending(query, user["id"], chat_id)
        if _is_yesterday_query(query) and not re.search(r"\b(conductor|conductores|chofer|choferes|vehículo|vehiculo|pasajero|cliente|viaje|viajes|tarifa|precio|whatsapp)\b", str(query or '').casefold()):
            early_direct = _yesterday_summary_reply(query)
        else:
            early_direct = _pending_trips_reply() if _is_pending_trips_query(query) else _last_company_trip_reply() if _is_last_company_trip_query(query) else ((_first_company_trip_reply() if _is_first_company_trip_query(query) else _direct_operational_reply(query, chat_id=chat_id)) if _RULES_FIRST else None)
        early_direct = pending_reply or (early_direct if (_RULES_FIRST or _is_last_company_trip_query(query) or _is_pending_trips_query(query)) else None)
        if early_direct:
            def direct_stream():
                repo.save_message(chat_id, "user", query)
                save_message_to_memory(user["id"], "user", query, chat_id)
                repo.save_message(chat_id, "assistant", early_direct)
                save_message_to_memory(user["id"], "assistant", early_direct, chat_id)
                yield f"data: {early_direct.replace(chr(10), chr(92) + 'n')}\n\n"
                yield f"data: [CHAT_ID] {chat_id}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(direct_stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        # Guardar mensaje del usuario
        if last_user_msg and last_user_msg.role == "user":
            repo.save_message(chat_id, "user", last_user_msg.content)
            save_message_to_memory(user["id"], "user", last_user_msg.content, chat_id)

            chat = repo.get_chat(chat_id, user["id"])
            if chat and chat["title"] == "Nueva conversación":
                auto_title = last_user_msg.content[:50].strip()
                repo.update_chat_title(chat_id, user["id"], auto_title)

        system_prompt = _build_system_prompt(user["id"], query, chat_id)
        import logging
        chat_messages = [
            {**m.model_dump(), "content": m.content[:4000]}
            for m in body.messages[-20:]
        ]
        logging.getLogger(__name__).info("[CHAT DEBUG] prompt_chars=%d message_chars=%d messages=%d provider=%s", len(system_prompt), sum(len(m["content"]) for m in chat_messages), len(chat_messages), body.provider)
        messages = [{"role": "system", "content": system_prompt}] + chat_messages
        direct_reply = _direct_operational_reply(query, chat_id=chat_id) if _RULES_FIRST else None
        deterministic = direct_reply or (_deterministic_reply(query) if _RULES_FIRST else None)
        llm = None if deterministic else get_llm_provider(body.provider)

        full_reply = []

        def event_stream():
            try:
                if deterministic:
                    full_reply.append(deterministic)
                    yield f"data: {deterministic.replace(chr(10), chr(92) + 'n')}\n\n"
                else:
                    try:
                        # Herramientas de solo lectura primero (mismo camino que la voz).
                        tool_reply = _run_tool_chain(_build_system_prompt(user["id"], query, chat_id, with_lookup=False), chat_messages, user["id"], chat_id)
                        full_reply.append(tool_reply)
                        yield f"data: {tool_reply.replace(chr(10), chr(92) + 'n')}\n\n"
                    except RuntimeError:
                        for chunk in llm.generate_stream(messages):
                            full_reply.append(chunk)
                            escaped = chunk.replace("\n", "\\n")
                            yield f"data: {escaped}\n\n"
            except RuntimeError as e:
                if _is_quota_error(e):
                    try:
                        from app.llm.groq import GroqProvider
                        fallback = GroqProvider()
                        for chunk in fallback.generate_stream(messages):
                            full_reply.append(chunk)
                            escaped = chunk.replace("\n", "\\n")
                            yield f"data: {escaped}\n\n"
                    except Exception as fe:
                        yield f"data: [ERROR] {str(fe)}\n\n"
                else:
                    yield f"data: [ERROR] {str(e)}\n\n"
            except Exception as e:
                yield f"data: [ERROR] {str(e)}\n\n"
            finally:
                # Guardar respuesta completa
                if full_reply:
                    complete = "".join(full_reply)
                    repo.save_message(chat_id, "assistant", complete)
                    save_message_to_memory(user["id"], "assistant", complete, chat_id)
                yield f"data: [CHAT_ID] {chat_id}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en /chat/stream")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")

@router.get("/verified")
def verified_operational_query(query: str, request: Request, user: dict = Depends(require_auth)):
    """Consulta canónica para evitar que el LLM invente respuestas operativas."""
    # Con herramientas activas, el modelo responde; las reglas fijas solo si LIVI_RULES_FIRST=1.
    return {"reply": _direct_operational_reply(query, request) if _RULES_FIRST else None, "source": "livre-cloud"}


@router.get("/debug/memory")
def debug_memory(user: dict = Depends(require_auth)):
    """Muestra cuánto texto de memoria se está mandando al LLM."""
    test_query = "test"
    memory_text = _get_all_memory(user["id"])
    system_prompt = _build_system_prompt(user["id"], test_query)
    return {
        "memory_chars": len(memory_text),
        "memory_preview": memory_text[:300] if memory_text else "(vacío)",
        "total_prompt_chars": len(system_prompt),
    }


# ── Voz ──────────────────────────────────────────────────────────────────────────

@router.post("/synthesize")
def synthesize(body: SynthesizeRequest, user: dict = Depends(require_auth)):
    try:
        voice = get_voice_provider()
        audio = voice.synthesize(body.text, voice_id=body.voice_id)
        return Response(content=audio, media_type="audio/mpeg")
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Servicio de voz no disponible temporalmente")
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en synthesize")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")


@router.post("/voice")
async def voice_chat(
    audio: UploadFile = File(...),
    chat_id: str = Form(None),
    user: dict = Depends(require_auth),
):
    """Recibe audio → transcribe → responde → devuelve audio."""
    try:
        from app.llm.groq import GroqProvider
        groq = GroqProvider()

        # 1. Transcribir voz a texto
        audio_bytes = await audio.read()
        transcript = groq.transcribe(audio_bytes, filename=audio.filename or "audio.webm")
        if not transcript:
            raise HTTPException(status_code=400, detail="No se pudo transcribir el audio")

        # 2. Crear chat si no viene chat_id
        if not chat_id:
            new = repo.create_chat(user["id"])
            chat_id = new["chat_id"]

        # 3. Guardar mensaje del usuario
        repo.save_message(chat_id, "user", transcript)
        save_message_to_memory(user["id"], "user", transcript)

        # 4. Traer historial del chat
        history = repo.get_messages(chat_id, user["id"])

        # 5. Usar la misma consulta operacional canónica que el chat escrito
        from fastapi import Request
        request = Request(scope={"type": "http", "method": "POST", "path": "/chat/voice", "headers": []})
        direct_reply = _direct_operational_reply(transcript, request)
        if direct_reply:
            reply = direct_reply
        else:
            system_prompt = _build_system_prompt(user["id"], transcript, chat_id)
            llm = get_llm_provider()
            messages = [{"role": "system", "content": system_prompt}]
            messages += [{"role": m["role"], "content": m["content"]} for m in history]
            reply = llm.generate(messages)

        # 6. Guardar respuesta
        repo.save_message(chat_id, "assistant", reply)
        save_message_to_memory(user["id"], "assistant", reply, chat_id)

        # 6. Devolver solo texto (el navegador reproduce el audio)
        from fastapi.responses import JSONResponse
        return JSONResponse(content={
            "transcript": transcript,
            "reply": reply,
            "chat_id": chat_id,
        })
    except HTTPException:
        raise
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en /chat/voice")
        raise HTTPException(status_code=500, detail="Error en chat de voz")
def synthesize_stream(body: SynthesizeRequest, user: dict = Depends(require_auth)):
    try:
        voice = get_voice_provider()

        def audio_chunks():
            try:
                for chunk in voice.synthesize_stream(body.text, voice_id=body.voice_id):
                    yield chunk
            except Exception as e:
                print(f"Error en stream de audio: {e}")

        return StreamingResponse(
            audio_chunks(),
            media_type="audio/mpeg",
            headers={"Cache-Control": "no-cache"},
        )
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Servicio de voz no disponible temporalmente")
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en synthesize")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")

