"""
app/voice/elevenlabs_trip.py

Endpoint POST /elevenlabs/trip
Recibe desde ElevenLabs el origen y destino confirmados durante una llamada
y registra el pedido de viaje en livi_trips.

Payload esperado (Webhook Tool de ElevenLabs):
{
  "tool_call_id": "...",
  "tool_name": "registrar_viaje",
  "parameters": {
    "origen": "España 24",
    "destino": "Uruguay 100",
    "conversation_id": "conv_..."   ← opcional, también viene en raíz
  },
  "conversation_id": "conv_..."
}

Idempotente: un conversation_id = un viaje. Si ElevenLabs reintenta, devuelve OK.
El registro y el seguimiento son propios de Livre; MAGIIS no participa.
"""

from app import demo
from app.core.names import SURNAMES, display_name, first_name, split_name
from app.mobility.address import short_address
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, BackgroundTasks, Request, HTTPException, Header
from app.core.database import get_cursor
from app.core.operational_events import record_trip_event
from app.mobility.coordinates import resolve_trip_coordinates
from app.integrations.google_maps import geocode_address, route_distance_km
from app.integrations.historical_quote import (
    FARE_SOURCE_COMMERCIAL,
    apply_commercial_discount,
    commercial_fare,
    historical_options,
)

log = logging.getLogger("uvicorn.error")


def _diag_identity(value: object) -> str:
    """Fingerprint only; never log raw WhatsApp identity."""
    raw = str(value or "").strip()
    return hashlib.sha256(raw.encode()).hexdigest()[:12] if raw else "missing"


def _diag_payload(body: dict, parameters: dict, data: dict) -> dict:
    keys = set(body) | set(parameters) | set(data)
    return {
        "body_keys": sorted(body),
        "parameters_keys": sorted(parameters),
        "data_keys": sorted(data),
        "has_system_caller_id": any("system__caller_id" in obj for obj in (body, parameters, data)),
        "has_whatsapp_user": any("whatsapp_user" in obj for obj in (body, parameters, data)),
        "has_whatsapp_phone": any("whatsapp_phone" in obj for obj in (body, parameters, data)),
        "has_conversation_id": "conversation_id" in keys,
    }


ELEVENLABS_WEBHOOK_SECRET = os.getenv("ELEVENLABS_WEBHOOK_SECRET", "")


def _verify_elevenlabs_signature(raw_body: bytes, signature_header: str) -> bool:
    try:
        parts = dict(part.split("=", 1) for part in signature_header.split(","))
        timestamp = parts.get("t", "")
        provided = parts.get("v0", "")
        signed_payload = f"{timestamp}.{raw_body.decode('utf-8')}"
        expected = hmac.new(
            ELEVENLABS_WEBHOOK_SECRET.encode(), signed_payload.encode(), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, provided)
    except Exception:
        return False

router = APIRouter(prefix="/elevenlabs", tags=["elevenlabs"])

TRACKING_BASE_URL = os.getenv("PASSENGER_TRACKING_BASE_URL", os.getenv("PASSENGER_APP_URL", "https://livre-pasajeros-production.up.railway.app")).rstrip("/")
ELEVENLABS_API_URL = "https://api.elevenlabs.io/v1/convai/whatsapp/outbound-message"


def _wa_post(url, **kwargs):
    """Envía un WhatsApp y anota si salió bien o mal (para el semáforo)."""
    if demo.enabled():
        from app.demo.bridge import relay_whatsapp
        payload = kwargs["json"]
        return relay_whatsapp(payload["template_name"], payload["whatsapp_user_id"], payload["template_params"])
    try:
        response = httpx.post(url, **kwargs)
    except Exception:
        _wa_record(False)
        raise
    _wa_record(not response.is_error)
    return response


def _wa_record(ok: bool) -> None:
    try:
        from app.maintenance.semaforo import record_whatsapp_send
        record_whatsapp_send(ok)
    except Exception:  # noqa: BLE001
        pass
ELEVENLABS_AGENT_ID = os.getenv("ELEVENLABS_AGENT_ID", "agent_3701m0dfvnmmemptqcm2jym9wdvv")
ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID = os.getenv(
    "ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID", "1364913613361192"
)
ELEVENLABS_WHATSAPP_ARRIVING_TEMPLATE_NAME = os.getenv(
    "ELEVENLABS_WHATSAPP_ARRIVING_TEMPLATE_NAME",
    os.getenv("ELEVENLABS_WHATSAPP_TEMPLATE_NAME", ""),
).strip()
ELEVENLABS_WHATSAPP_REJECTION_TEMPLATE_NAME = os.getenv(
    "ELEVENLABS_WHATSAPP_REJECTION_TEMPLATE_NAME", ""
).strip()
ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE = os.getenv(
    "ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE", "es_AR"
)
REJECTION_MESSAGE = "El conductor no pudo tomar tu viaje. Estamos buscando otra opción."


def arriving_message(trip: dict) -> str:
    """Texto único para el template aprobado; incluye el seguimiento privado."""
    tracking_url = _tracking_url(trip.get("tracking_token"))
    if not tracking_url:
        raise RuntimeError(f"El viaje {trip.get('id')} no tiene tracking_token")
    return (
        "Tu viaje Livre fue tomado. El conductor ya está en camino. "
        f"Seguilo acá: {tracking_url}"
    )


def send_arrival_template(trip: dict) -> str:
    """Envía la plantilla de llegada por el mismo canal ElevenLabs del tracking."""
    api_key = os.getenv("ELEVENLABS_API_KEY")
    recipient = _resolve_recipient(trip)
    template_name = os.getenv("ELEVENLABS_WHATSAPP_ADMIN_NOTICE_TEMPLATE_NAME", "livre_admin_notice").strip()
    if demo.enabled():
        api_key, template_name = "demo", "arrival"
    if not api_key:
        raise RuntimeError("ELEVENLABS_API_KEY no configurada")
    if not recipient:
        raise RuntimeError(f"El viaje {trip.get('id')} no tiene whatsapp_user reutilizable")
    payload = {
        "whatsapp_phone_number_id": ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID,
        "whatsapp_user_id": recipient,
        "template_name": template_name,
        "template_language_code": ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
        "template_params": [{"type": "body", "parameters": []}],
        "agent_id": ELEVENLABS_AGENT_ID,
    }
    response = _wa_post(
        ELEVENLABS_API_URL,
        headers={"xi-api-key": api_key, "Content-Type": "application/json"},
        json=payload,
        timeout=20.0,
    )
    if response.is_error:
        log.error("[ELEVEN ARRIVAL] trip=%s status=%s body=%s", trip.get("id"), response.status_code, response.text[:500])
        response.raise_for_status()
    result = response.json()
    conversation_id = result.get("conversation_id") or ""
    # El aviso de llegada se envía como mensaje separado, pero la conversación
    # outbound usada para ese aviso se cierra después del envío. La conversación
    # entrante del pasajero no se toca.
    _delete_outbound_conversation(conversation_id)
    return conversation_id



def send_rejection_message(trip: dict) -> str:
    """Avisa al pasajero que el conductor rechazó el viaje."""
    api_key = os.getenv("ELEVENLABS_API_KEY")
    whatsapp_user = str(trip.get("whatsapp_user") or "").strip()
    if not api_key:
        raise RuntimeError("ELEVENLABS_API_KEY no configurada")
    if not whatsapp_user:
        raise RuntimeError(f"El viaje {trip.get('id')} no tiene whatsapp_user")
    if not ELEVENLABS_WHATSAPP_REJECTION_TEMPLATE_NAME:
        raise RuntimeError(
            "Bloqueado: falta ELEVENLABS_WHATSAPP_REJECTION_TEMPLATE_NAME"
        )
    payload = {
        "whatsapp_phone_number_id": ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID,
        "whatsapp_user_id": whatsapp_user,
        "template_name": ELEVENLABS_WHATSAPP_REJECTION_TEMPLATE_NAME,
        "template_language_code": ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
        "template_params": [{"type": "body", "parameters": [{"text": REJECTION_MESSAGE}]}],
        "agent_id": ELEVENLABS_AGENT_ID,
    }
    response = _wa_post(
        ELEVENLABS_API_URL,
        headers={"xi-api-key": api_key, "Content-Type": "application/json"},
        json=payload,
        timeout=20.0,
    )
    if response.is_error:
        log.error("[ELEVEN OUTBOUND] rechazo trip=%s status=%s body=%s", trip.get("id"), response.status_code, response.text[:500])
        response.raise_for_status()
    result = response.json()
    conversation_id = result.get("conversation_id") or ""
    log.info("[ELEVEN OUTBOUND] rechazo enviado trip=%s conversation_id=%s", trip.get("id"), conversation_id)
    return conversation_id


def _tracking_url(token: str | None) -> str | None:
    return f"{TRACKING_BASE_URL}/?token={token}" if token else None


def _first_name(name: str | None) -> str:
    """Pasajeros y choferes se identifican solo por el primer nombre."""
    return display_name(name)


def resolve_service_type_id(explicit_id: str | None, label: str, selected_fare, options: list[dict] | None) -> str | None:
    """Resuelve la opción sin inventar Ahorro cuando LIVI omite el id."""
    normalized = str(explicit_id or "").strip()
    if normalized in {"1", "2"}:
        return normalized
    text = str(label or "").casefold()
    if "express" in text or "premium" in text:
        return "1"
    if "ahorro" in text:
        return "2"
    if selected_fare is not None:
        try:
            amount = Decimal(str(selected_fare).replace("$", "").replace(",", "").strip())
            matches = [item for item in (options or []) if Decimal(str(item.get("pricePointToPoint", item.get("price")))) == amount]
            if len(matches) == 1:
                candidate = str(matches[0].get("transportTypeId") or "")
                if candidate in {"1", "2"}:
                    return candidate
        except (TypeError, ValueError, ArithmeticError):
            pass
    return None


def requires_advance_payment(service_type_id: str, source: str) -> bool:
    """Livre Ahorro requiere pago previo sólo en canales de pasajero."""
    return str(service_type_id) == "2" and str(source or "").strip().lower() not in {"panel", "crm"}


_E164_RE = re.compile(r"^\+\d{7,15}$")


def _normalize_e164(raw: str) -> str:
    """Limpia prefijo 'whatsapp:' y agrega '+' si falta. Devuelve '' si no es un teléfono."""
    cleaned = str(raw or "").strip().removeprefix("whatsapp:").strip()
    if not cleaned:
        return ""
    if not cleaned.startswith("+"):
        cleaned = f"+{cleaned}"
    return cleaned if _E164_RE.match(cleaned) else ""


def _is_business_id(value: object) -> bool:
    """El ID del número de la empresa: ElevenLabs lo manda como caller_id cuando el chat
    sigue a un mensaje enviado por Livre. Nunca identifica a un pasajero."""
    business = re.sub(r"\D", "", os.getenv("ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID", ""))
    return bool(business) and re.sub(r"\D", "", str(value or "")) == business


def _whatsapp_phone(body: dict, parameters: dict | None = None, data: dict | None = None) -> str:
    """Extrae el teléfono real del pasajero desde el campo dedicado whatsapp_phone.

    Solo lee el campo explícito `whatsapp_phone` enviado por el agente de
    ElevenLabs. No usa system__caller_id ni whatsapp_user como fallback
    porque en producción esos campos contienen UUIDs internos (user:<UUID>),
    no teléfonos reales.

    El agente debe enviar whatsapp_phone con el número E.164 del pasajero
    (+549...) en parameters, en raíz o en data.
    """
    parameters = parameters or body.get("parameters", {}) or {}
    data = data or body.get("data", {}) or {}
    candidates = [
        parameters.get("whatsapp_phone"),
        parameters.get("livre_whatsapp_phone"),
        body.get("whatsapp_phone"),
        body.get("livre_whatsapp_phone"),
        data.get("whatsapp_phone"),
        data.get("livre_whatsapp_phone"),
        parameters.get("phone"),
        body.get("phone"),
        data.get("phone"),
        parameters.get("caller_id"),
        body.get("caller_id"),
        data.get("caller_id"),
    ]
    for raw in candidates:
        if not raw or _is_business_id(raw):
            continue
        normalized = _normalize_e164(str(raw))
        if normalized:
            return normalized
    return ""


ELEVENLABS_WHATSAPP_TRACKING_TEMPLATE_NAME = os.getenv(
    "ELEVENLABS_WHATSAPP_TRACKING_TEMPLATE_NAME", "tracking_link"
).strip()


def _resolve_recipient(trip: dict) -> str:
    """Resuelve el teléfono del pasajero para el envío de tracking."""
    user = trip.get("whatsapp_user")
    phone = trip.get("whatsapp_phone")
    log.info("[DEBUG TELEFONO] trip=%s | whatsapp_user=%r | whatsapp_phone=%r", trip.get("id"), user, phone)
    
    # 1. Campo dedicado
    phone_norm = _normalize_e164(str(phone or ""))
    if phone_norm:
        return phone_norm

    # 2. Fallback: whatsapp_user
    raw_user = str(user or "").strip()
    user_norm = _normalize_e164(raw_user)
    if user_norm:
        return user_norm

    log.error("[ELEVEN TRACKING] fallo=resolucion_datos_contacto trip=%s user=%r phone=%r", trip.get("id"), user, phone)
    return ""

def _delete_outbound_conversation(conversation_id: str) -> None:
    if not conversation_id or not conversation_id.startswith("conv_") or demo.enabled():
        return
    api_key = os.getenv("ELEVENLABS_API_KEY", "")
    if not api_key:
        raise RuntimeError("ELEVENLABS_API_KEY no configurada para cerrar outbound")
    response = httpx.delete(
        f"https://api.elevenlabs.io/v1/convai/conversations/{conversation_id}",
        headers={"xi-api-key": api_key},
        timeout=10.0,
    )
    if response.status_code not in {204, 404}:
        log.warning("[ELEVEN OUTBOUND] no se pudo purgar conversation_id=%s status=%s", conversation_id, response.status_code)
    log.info("[ELEVEN OUTBOUND] conversación purgada conversation_id=%s status=%s", conversation_id, response.status_code)


def _tracking_param_text(trip: dict, tracking_url: str) -> str:
    """Arma el texto del parámetro: nombre del chofer, auto, color y patente, y después el link."""
    first_name = _first_name(trip.get("tracking_driver_name"))
    model = str(trip.get("tracking_vehicle_model") or "").strip()
    color = str(trip.get("tracking_vehicle_color") or "").strip()
    plate = str(trip.get("tracking_plate") or "").strip()
    car = " ".join(part for part in (model, color) if part)
    details = []
    if first_name:
        details.append(f"Tu chofer es {first_name}")
    if car:
        details.append(f"auto {car}")
    if plate:
        details.append(f"patente {plate}")
    if not details:
        return tracking_url
    return ", ".join(details) + f". Seguimiento: {tracking_url}"


def send_tracking_message(trip: dict) -> str:
    """Envía la plantilla aprobada tracking_link al pasajero por WhatsApp.

    Resuelve el destinatario desde whatsapp_phone y, como fallback,
    desde whatsapp_user si contiene un número E.164 válido.
    Rechaza IDs internos (user:<UUID>) sin intentar enviarlos.
    """
    api_key = os.getenv("ELEVENLABS_API_KEY")
    trip_id = trip.get("id")
    tracking_token = trip.get("tracking_token")
    if demo.enabled():
        api_key = "demo"

    if not api_key:
        log.error("[ELEVEN TRACKING] trip=%s fallo=config_api_key falta ELEVENLABS_API_KEY", trip_id)
        raise RuntimeError("ELEVENLABS_API_KEY no configurada")
    if not tracking_token:
        log.error("[ELEVEN TRACKING] trip=%s fallo=token tracking_token ausente", trip_id)
        raise RuntimeError(f"El viaje {trip_id} no tiene tracking_token")

    recipient = _resolve_recipient(trip)
    if not recipient:
        log.error("[ELEVEN TRACKING] trip=%s fallo=datos_contacto_inconsistentes", trip_id)
        raise RuntimeError("WhatsApp User ID reutilizable no encontrado")

    template_name = os.getenv("ELEVENLABS_WHATSAPP_TRACKING_TEMPLATE_NAME", "tracking_link").strip()
    if not template_name:
        log.warning("[ELEVEN TRACKING] Template vacío en ENV, usando fallback 'tracking_link'")
        template_name = "tracking_link"
    if demo.enabled():
        template_name = "tracking"

    tracking_url = _tracking_url(tracking_token)
    recipient_fingerprint = hashlib.sha256(recipient.encode()).hexdigest()[:12]
    log.info(
        "[TRACKING TRACE] stage=ready trip=%s recipient_fp=%s recipient_is_business_id=%s "
        "template=%s language=%s url_host=%s",
        trip_id,
        recipient_fingerprint,
        recipient == ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID,
        template_name,
        ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
        TRACKING_BASE_URL.split('/', 3)[2] if '://' in TRACKING_BASE_URL else TRACKING_BASE_URL,
    )
    log.info(
        "[TRACKING TRACE] stage=dispatch trip=%s provider=elevenlabs endpoint=%s",
        trip_id, ELEVENLABS_API_URL,
    )


    # La plantilla tracking_link tiene {{1}} en el cuerpo del mensaje.
    # El parámetro lleva los datos del chofer y, al final, la URL de tracking.
    tracking_param = _tracking_param_text(trip, tracking_url)
    payload = {
        "whatsapp_phone_number_id": ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID,
        "whatsapp_user_id": recipient,
        "template_name": template_name,
        "template_language_code": ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
        "template_params": [
            {
                "type": "body",
                "parameters": [{"type": "text", "text": tracking_param}],
            }
        ],
        "agent_id": ELEVENLABS_AGENT_ID,
    }

    try:
        response = _wa_post(
            ELEVENLABS_API_URL,
            headers={"xi-api-key": api_key, "Content-Type": "application/json"},
            json=payload,
            timeout=20.0,
        )
    except httpx.TimeoutException as exc:
        log.error("[ELEVEN TRACKING] trip=%s fallo=timeout ElevenLabs no respondió en 20s", trip_id)
        raise RuntimeError(f"Timeout enviando tracking trip={trip_id}") from exc

    if response.is_error:
        log.error(
            "[TRACKING TRACE] stage=provider_rejected trip=%s provider=elevenlabs http_status=%s",
            trip_id, response.status_code,
        )
        safe_body = response.text[:800].replace(tracking_url or "", "<tracking_url>")
        log.error(
            "[ELEVEN TRACKING] trip=%s fallo=elevenlabs_api status=%s body=%s "
            "destinatario=%s template=%s lang=%s phone_number_id=%s",
            trip_id, response.status_code, safe_body,
            recipient, template_name, ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
            ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID,
        )
        response.raise_for_status()

    result = response.json()
    conversation_id = result.get("conversation_id") or ""
    log.info(
        "[TRACKING TRACE] stage=provider_accepted trip=%s provider=elevenlabs http_status=%s "
        "conversation_id_present=%s response_keys=%s",
        trip_id, response.status_code, bool(conversation_id), sorted(result.keys()),
    )
    log.info(
        "[ELEVEN TRACKING] ok trip=%s conversation_id=%s destinatario=%s",
        trip_id, conversation_id, recipient,
    )
    return conversation_id


def _whatsapp_user(body: dict, parameters: dict | None = None, data: dict | None = None) -> str:
    """Obtiene el WhatsApp User ID/BSUID de ElevenLabs, nunca un user:<UUID>."""
    parameters = parameters or body.get("parameters", {}) or {}
    data = data or body.get("data", {}) or {}
    candidates = (
        parameters.get("system__caller_id"),
        parameters.get("whatsapp_user"),
        parameters.get("user_id"),
        body.get("system__caller_id"),
        body.get("whatsapp_user"),
        body.get("user_id"),
        data.get("system__caller_id"),
        data.get("whatsapp_user"),
        data.get("user_id"),
        (data.get("metadata") or {}).get("system__caller_id"),
        body.get("livre_whatsapp_user"),
        parameters.get("livre_whatsapp_user"),
        parameters.get("livre_whatsapp_phone"),
        body.get("livre_whatsapp_user"),
        body.get("livre_whatsapp_phone"),
        data.get("livre_whatsapp_user"),
        data.get("livre_whatsapp_phone"),
        body.get("passenger_id"),
        parameters.get("passenger_id"),
        data.get("passenger_id"),
        (data.get("metadata") or {}).get("caller_id"),
        (data.get("metadata") or {}).get("whatsapp_phone"),
    )
    phone_number_id = os.getenv("ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID", "").strip()
    for candidate in candidates:
        if not candidate:
            continue
        value = str(candidate).strip()
        if value.startswith("user:"):
            value = value[5:].strip()
            if _normalize_e164(value):
                return _normalize_e164(value)
            continue
        if phone_number_id and value == phone_number_id:
            continue
        return value
    log.warning("[ELEVEN TRIP] no se encontró WhatsApp User ID del pasajero")
    return ""


def _get_existing_trip(conversation_id: str) -> dict | None:
    """Devuelve el viaje si ya existe para este conversation_id."""
    try:
        with get_cursor() as cur:
            cur.execute(
                "SELECT * FROM livi_trips WHERE conversation_id = %s LIMIT 1;",
                [conversation_id],
            )
            return cur.fetchone()
    except Exception as e:
        log.error(f"[ELEVEN TRIP] ERROR verificando idempotencia: {e}")
        return None


def _save_conversation_identity(conversation_id: str, whatsapp_user: str, whatsapp_phone: str) -> None:
    if not conversation_id or not (whatsapp_user or whatsapp_phone):
        return
    identity = whatsapp_user or whatsapp_phone
    phone = whatsapp_phone or whatsapp_user
    identity_quote_id = f"identity:{conversation_id}"
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO livi_whatsapp_quotes
               (quote_id, conversation_id, whatsapp_user, whatsapp_phone, source, origen, destino, options, expires_at)
               VALUES (%s, %s, %s, %s, 'whatsapp', '__identity__', '__identity__', '{}'::jsonb, NOW() + INTERVAL '1 day')
               ON CONFLICT (quote_id) DO UPDATE SET
                 whatsapp_user = EXCLUDED.whatsapp_user,
                 whatsapp_phone = EXCLUDED.whatsapp_phone,
                 created_at = NOW(),
                 expires_at = NOW() + INTERVAL '1 day'""",
            (identity_quote_id, conversation_id, identity, phone),
        )


_EL_IDENTITY_KEYS = (
    "whatsapp_user_id", "whatsapp_user", "user_id", "external_number", "from_number",
    "caller_id", "system__caller_id", "wa_id", "called_number", "system__called_number",
    "phone_number", "from",
)


def _walk_identity_values(node, path="", out=None):
    out = [] if out is None else out
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("transcript", "analysis"):
                continue
            sub = f"{path}.{key}" if path else str(key)
            if isinstance(value, (dict, list)):
                _walk_identity_values(value, sub, out)
            elif key in _EL_IDENTITY_KEYS and value not in (None, ""):
                out.append((sub, str(value).strip()))
    elif isinstance(node, list):
        for item in node[:20]:
            _walk_identity_values(item, path, out)
    return out


def _identity_from_elevenlabs(conversation_id: str) -> tuple[str, str]:
    """Busca el WhatsApp del pasajero en el detalle de la conversación de ElevenLabs.

    ElevenLabs ya no llama al webhook de inicio y `system__caller_id` trae el ID del
    número de la empresa, así que el número del pasajero se toma del detalle.
    """
    api_key = os.getenv("ELEVENLABS_API_KEY", "")
    if not api_key or not str(conversation_id or "").startswith("conv_"):
        return "", ""
    try:
        r = httpx.get(
            f"https://api.elevenlabs.io/v1/convai/conversations/{conversation_id}",
            headers={"xi-api-key": api_key}, timeout=8.0,
        )
        if r.status_code >= 400:
            log.warning("[ELEVEN IDENTITY] detalle status=%s", r.status_code)
            return "", ""
        found = _walk_identity_values(r.json())
    except Exception as exc:  # noqa: BLE001
        log.warning("[ELEVEN IDENTITY] detalle error=%s", type(exc).__name__)
        return "", ""
    business_id = os.getenv("ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID", "").strip()
    log.info("[ELEVEN IDENTITY] claves=%s", sorted({k for k, _ in found}))
    user = phone = ""
    used = ""
    for key, value in found:
        value = value.removeprefix("user:").strip()
        if not value or value == business_id or "called" in key:
            continue
        digits = re.sub(r"\D", "", value)
        normalized = _normalize_e164(value) or (_normalize_e164("+" + digits) if digits and len(digits) <= 15 and digits == value.lstrip("+") else "")
        if normalized and not phone:
            phone, used = normalized, key
        if not user and ("whatsapp" in key or "external" in key or "from" in key or "caller" in key or "wa_id" in key):
            user = value
    if phone and not user:
        user = phone.removeprefix("+")
    log.info("[ELEVEN IDENTITY] conversation_id=%s usado=%s user_fp=%s phone_fp=%s",
             conversation_id, used or "missing", _diag_identity(user), _diag_identity(phone))
    return user, phone


def _get_saved_identity(conversation_id: str) -> tuple[str, str]:
    user, phone = _get_saved_identity_db(conversation_id)
    if (user or phone) and not _is_business_id(user) and not _is_business_id(phone):
        return user, phone
    user, phone = _identity_from_elevenlabs(conversation_id)
    if user or phone:
        try:
            _save_conversation_identity(conversation_id, user, phone or user)
        except Exception as exc:  # noqa: BLE001
            log.warning("[ELEVEN IDENTITY] no se pudo guardar error=%s", type(exc).__name__)
    return user, phone


def _get_saved_identity_db(conversation_id: str) -> tuple[str, str]:
    if not conversation_id:
        return "", ""
    try:
        with get_cursor() as cur:
            cur.execute(
                """SELECT whatsapp_user, whatsapp_phone, created_at FROM (
                       SELECT whatsapp_user, whatsapp_phone, created_at FROM livi_whatsapp_quotes
                       WHERE conversation_id = %s
                       UNION ALL
                       SELECT whatsapp_user, whatsapp_phone, created_at FROM livi_trips
                       WHERE conversation_id = %s
                   ) identities
                   WHERE COALESCE(whatsapp_user, '') <> '' OR COALESCE(whatsapp_phone, '') <> ''
                   ORDER BY created_at DESC LIMIT 1""",
                [conversation_id, conversation_id],
            )
            row = cur.fetchone() or {}
        return str(row.get("whatsapp_user") or ""), str(row.get("whatsapp_phone") or "")
    except Exception as exc:
        log.warning("[ELEVEN TRIP] identidad persistida no disponible error=%s", type(exc).__name__)
        return "", ""


def _conversation_id_from(body: dict, headers=None) -> str:
    """ID de la conversación de ElevenLabs, venga en el cuerpo o en el encabezado."""
    parameters = body.get("parameters") or {}
    data = body.get("data") or {}
    candidates = [
        node.get(key) for key in ("conversation_id", "system__conversation_id")
        for node in (body, parameters, data)
    ]
    candidates.append((headers or {}).get("x-livre-conversation"))
    for value in candidates:
        value = str(value or "").strip()
        if value and "{{" not in value:
            return value
    return ""


def resolve_passenger(body: dict, headers=None) -> tuple[str, str, str]:
    """ÚNICO lugar donde se reconoce al pasajero que escribe por WhatsApp.

    Todas las herramientas de Livi (cotizar, pedir, consultar, cancelar, nombre, mensaje,
    parada) tienen que usar esta función y ninguna debe leer el número por su cuenta.
    Primero manda la conversación (dato de ElevenLabs, no depende del modelo) y recién
    después el número que venga en el pedido. Nunca devuelve el ID de la empresa.
    Devuelve (whatsapp_user, whatsapp_phone, conversation_id); vacíos si no se sabe quién es.
    """
    conversation_id = _conversation_id_from(body, headers)
    user, phone = _get_saved_identity(conversation_id)
    if _is_business_id(user):
        user = ""
    if _is_business_id(phone):
        phone = ""
    if not (user or phone):
        user, phone = _whatsapp_user(body), _whatsapp_phone(body)
        if user and not phone:
            phone = _normalize_e164(user)
    user = user or phone.removeprefix("+")
    phone = phone or user
    log.info("[ELEVEN PASAJERO] conversation_id=%s phone_fp=%s", conversation_id or "missing",
             _diag_identity(re.sub(r"\D", "", phone)))
    return user, phone, conversation_id


_SELF_NAMES = {"", "yo", "mi", "mí", "para mi", "para mí", "pasajero", "cliente", "usuario"}


def _field(body: dict, name: str):
    for node in (body.get("parameters") or {}, body, body.get("data") or {}):
        if node.get(name) not in (None, ""):
            return node.get(name)
    return None


def _for_other_person(body: dict) -> bool | None:
    """True/False si Livi informó para quién es el viaje; None si no lo informó."""
    value = _field(body, "viaja_otra_persona")
    if value is None:
        return None
    return str(value).strip().lower() in {"true", "1", "si", "sí", "yes"}


def _waiting_name(body: dict, quoted: str = "") -> str:
    """Nombre de quien espera el auto: el último que informó Livi y, si no, el de la cotización."""
    candidates = [_field(body, "passenger_name"), quoted]
    if _for_other_person(body) is not False:
        candidates.insert(0, _field(body, "nombre_pasajero"))
    for value in candidates:
        value = " ".join(str(value or "").split())[:160]
        if value.lower() not in _SELF_NAMES:
            return value
    return ""


def _save_whatsapp_quote(

    *, conversation_id: str, whatsapp_user: str, whatsapp_phone: str = "",
    origen: str, destino: str, options: list[dict], passenger_name: str = "", source: str = "whatsapp",
) -> str:
    quote_id = str(uuid.uuid4())
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO livi_whatsapp_quotes
                (quote_id, conversation_id, whatsapp_user, whatsapp_phone, passenger_name, source, origen, destino, options, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, NOW() + INTERVAL '2 hours')
            """,
            (quote_id, conversation_id, whatsapp_user, whatsapp_phone or "", passenger_name or "", source, origen, destino, json.dumps(options)),
        )
    return quote_id


def _upsert_crm_passenger(name: str, phone: str, whatsapp_user: str, overwrite: bool = False) -> None:
    """Guarda el nombre del contacto de WhatsApp.

    Sin overwrite solo completa un contacto sin nombre: un viaje pedido para otra
    persona ("es para José") no debe cambiar cómo se llama quien escribe.
    """
    effective_phone = phone.strip() or whatsapp_user.strip()
    if not effective_phone:
        raise ValueError("No se recibió la identidad real de WhatsApp")
    given, surname = split_name(name)
    given, surname = given[:80], (surname or "-")[:120]
    with get_cursor() as cur:
        cur.execute(
            """UPDATE livre_crm_passengers
               SET first_name=%s,
                   -- El apellido que ya estaba no se pierde, aunque estuviera cargado como nombre.
                   last_name=CASE WHEN %s <> '-' THEN %s
                                  WHEN LOWER(TRIM(first_name)) = ANY(%s) THEN first_name
                                  ELSE COALESCE(NULLIF(last_name, ''), '-') END,
                   whatsapp_user=%s,
                   raw_payload=%s::jsonb, updated_at=NOW()
               WHERE (RIGHT(regexp_replace(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = RIGHT(regexp_replace(%s, '[^0-9]', '', 'g'), 10)
                   OR RIGHT(regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g'), 10) = RIGHT(regexp_replace(%s, '[^0-9]', '', 'g'), 10))
                 AND (%s OR COALESCE(TRIM(first_name), '') = '')""",
            (given, surname, surname, sorted(SURNAMES), whatsapp_user, json.dumps({"source": "whatsapp"}), effective_phone, whatsapp_user, overwrite),
        )
        if cur.rowcount == 0:
            cur.execute(
                """SELECT 1 FROM livre_crm_passengers
                   WHERE RIGHT(regexp_replace(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = RIGHT(regexp_replace(%s, '[^0-9]', '', 'g'), 10)
                      OR RIGHT(regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g'), 10) = RIGHT(regexp_replace(%s, '[^0-9]', '', 'g'), 10)
                   LIMIT 1""",
                (effective_phone, whatsapp_user),
            )
            if cur.fetchone():
                return
            cur.execute(
                """INSERT INTO livre_crm_passengers
                   (first_name, last_name, phone, whatsapp_user, raw_payload, updated_at)
                   VALUES (%s, %s, %s, %s, %s::jsonb, NOW())""",
                (given, surname, effective_phone, whatsapp_user, json.dumps({"source": "whatsapp"})),
            )


def _get_whatsapp_quote(quote_id: str | None, conversation_id: str, whatsapp_user: str, source: str = "whatsapp") -> dict | None:
    """Recupera la cotización vigente; la conversación es la clave primaria del flujo.

    ElevenLabs puede devolver el mismo teléfono con otra representación o no incluirlo
    en la llamada final. El conversation_id evita descartar una cotización válida.
    """
    with get_cursor() as cur:
        if quote_id:
            cur.execute(
                """
                SELECT quote_id, origen, destino, options, passenger_name, whatsapp_phone
                FROM livi_whatsapp_quotes
                WHERE quote_id = %s
                  AND source = %s AND consumed_at IS NULL AND created_at > NOW() - INTERVAL '2 hours'
                FOR UPDATE
                """,
                (quote_id, source),
            )
            row = cur.fetchone()
            if row:
                return row
        cur.execute(
            """
            SELECT quote_id, origen, destino, options, passenger_name, whatsapp_phone
            FROM livi_whatsapp_quotes
            WHERE conversation_id = %s
              AND source = %s AND consumed_at IS NULL AND created_at > NOW() - INTERVAL '2 hours'
              AND origen <> '__identity__' AND destino <> '__identity__'
            ORDER BY created_at DESC
            LIMIT 1
            FOR UPDATE
            """,
            (conversation_id, source),
        )
        row = cur.fetchone()
        if row:
            return row
        if not whatsapp_user:
            return None
        cur.execute(
            """
            SELECT quote_id, origen, destino, options, passenger_name, whatsapp_phone
            FROM livi_whatsapp_quotes
            WHERE whatsapp_user = %s
              AND source = %s AND consumed_at IS NULL AND created_at > NOW() - INTERVAL '2 hours'
              AND origen <> '__identity__' AND destino <> '__identity__'
            ORDER BY created_at DESC
            LIMIT 1
            FOR UPDATE
            """,
            (whatsapp_user, source),
        )
        return cur.fetchone()


def _trip_coordinates(given: dict | None, origen: str, destino: str) -> dict:
    """Coordenadas del viaje. Los pedidos por WhatsApp llegan sólo con direcciones: ahí se buscan en el mapa."""
    given = given or {}
    found = {}
    for key, other in (("origen_latitude", "origin_latitude"), ("origen_longitude", "origin_longitude"),
                       ("destino_latitude", "destination_latitude"), ("destino_longitude", "destination_longitude")):
        value = given.get(key) if given.get(key) is not None else given.get(other)
        try:
            found[key] = float(value)
        except (TypeError, ValueError):
            break
    else:
        return found
    try:
        return resolve_trip_coordinates(origen, destino)
    except Exception as exc:  # noqa: BLE001 - sin mapa el viaje se registra igual
        log.warning("[TRIP COORDS] no se pudieron ubicar las direcciones: %s", str(exc)[:200])
        return {}


def _save_trip(
    conversation_id: str,
    origen: str,
    destino: str,
    whatsapp_user: str = "",
    whatsapp_phone: str = "",
    user_id: str | None = None,
    tool_call_id: str = "",
    service_type_id: str = "2",
    fare: Decimal | int | None = None,
    service_type_name: str | None = None,
    quote_id: str | None = None,
    original_fare: Decimal | None = None,
    discount_percentage: Decimal | None = None,
    discount_amount: Decimal | None = None,
    final_fare: Decimal | None = None,
    fare_source: str | None = None,
    activity_type: str = "real",
    source: str = "whatsapp",
    status: str = "searching",
    scheduled_at: datetime | None = None,
    payment_status: str | None = None,
    payment_method: str | None = None,
    payment_provider: str | None = None,
    paid_at: datetime | None = None,
    payment_reference: str | None = None,
    coordinates: dict | None = None,
    passenger_name: str = "",
) -> tuple[int, str]:
    """Inserta el viaje con la distribución comercial canónica de Livre."""
    from app.maintenance.demo_accounts import DEMO_PHONE_DIGITS
    if "".join(ch for ch in str(whatsapp_phone or "") if ch.isdigit()) == DEMO_PHONE_DIGITS:
        # Viaje de la demo: nunca manda avisos externos ni cuenta en las estadísticas.
        activity_type = "test"
    if original_fare is not None or fare is not None:
        official_fare = original_fare if original_fare is not None else Decimal(str(fare))
        financials = commercial_fare(official_fare, service_type_id=service_type_id)
        fare = financials["original_fare"]
        original_fare = financials["original_fare"]
        discount_percentage = financials["discount_percentage"]
        discount_amount = financials["discount_amount"]
        final_fare = financials["final_fare"]
        fare_source = FARE_SOURCE_COMMERCIAL
    coordinates = _trip_coordinates(coordinates, origen, destino)
    tracking_token = secrets.token_urlsafe(32)
    with get_cursor() as cur:
        # Cada chat identifica a un solo viaje: el anterior, ya cerrado, deja libre el lugar.
        cur.execute(
            "UPDATE livi_trips SET conversation_id = conversation_id || '#' || id WHERE conversation_id = %s AND status NOT IN %s",
            (conversation_id, OPEN_TRIP_STATUSES),
        )
        cur.execute(
            """
            INSERT INTO livi_trips
                (conversation_id, origen, destino, origen_latitude, origen_longitude, destino_latitude, destino_longitude, whatsapp_user, whatsapp_phone, passenger_name, tool_call_id,
                 tracking_token, assigned_driver_user_id, tracking_driver_name,
                 service_type_id, service_type_name, fare, quote_id,
                 original_fare, discount_percentage, discount_amount, final_fare, fare_source,
                 activity_type, source, status, scheduled_at, payment_status, payment_method,
                 payment_provider, paid_at, payment_reference, created_at, updated_at,
                 origen_corta, destino_corta)
                 VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL,
                         %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                         %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id;
            """,
            (
                conversation_id,
                origen,
                destino,
                coordinates.get("origen_latitude", coordinates.get("origin_latitude")), coordinates.get("origen_longitude", coordinates.get("origin_longitude")), coordinates.get("destino_latitude", coordinates.get("destination_latitude")), coordinates.get("destino_longitude", coordinates.get("destination_longitude")),
                whatsapp_user or "",
                whatsapp_phone or "",
                passenger_name or "",
                tool_call_id or "",
                tracking_token,
                service_type_id,
                service_type_name,
                fare,
                quote_id,
                original_fare,
                discount_percentage,
                discount_amount,
                final_fare,
                fare_source,
                activity_type,
                source,
                status,
                scheduled_at,
                payment_status,
                payment_method,
                payment_provider,
                paid_at,
                payment_reference,
                datetime.now(timezone.utc),
                datetime.now(timezone.utc),
                short_address(origen),
                short_address(destino),
            ),
        )
        return cur.fetchone()["id"], tracking_token


def _last10(value: object) -> str:
    """Últimos 10 dígitos: el mismo celular puede estar guardado con o sin 549."""
    return re.sub(r"\D", "", str(value or ""))[-10:]


def _get_latest_active_trip(whatsapp_user: str) -> dict | None:
    """Busca el último viaje activo registrado por Livre."""
    if not whatsapp_user:
        return None
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT * FROM livi_trips
            WHERE RIGHT(regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g'), 10) = %s
              AND status IN ('pending', 'searching', 'scheduled', 'assigned', 'accepted',
                             'arriving', 'in_progress', 'conflict')
              AND COALESCE(updated_at, created_at) > now() - make_interval(hours => %s)
            ORDER BY created_at DESC
            LIMIT 1;
            """,
            [_last10(whatsapp_user), OPEN_TRIP_MAX_AGE_HOURS],
        )
        return cur.fetchone()


# Estados que el pasajero puede cancelar por WhatsApp: si hay uno de estos, no se abre otro viaje.
# Un viaje abierto que no se actualizó en este plazo no bloquea un viaje nuevo (quedó colgado).
OPEN_TRIP_MAX_AGE_HOURS = 12
OPEN_TRIP_STATUSES = ('pending', 'searching', 'scheduled', 'assigned', 'accepted', 'arriving', 'waiting', 'in_progress', 'conflict')


def _get_open_trip_for_passenger(whatsapp_user: str, whatsapp_phone: str) -> dict | None:
    """Busca un viaje abierto del pasajero comparando solo dígitos.

    La identidad llega con y sin '+' según el canal (conversation_init la guarda sin '+'),
    por eso no se compara por igualdad exacta.
    """
    digits = _last10(whatsapp_user or whatsapp_phone)
    if not digits:
        return None
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT * FROM livi_trips
            WHERE (RIGHT(regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g'), 10) = %s
                   OR RIGHT(regexp_replace(COALESCE(whatsapp_phone, ''), '[^0-9]', '', 'g'), 10) = %s)
              AND status IN %s
              AND COALESCE(updated_at, created_at) > now() - make_interval(hours => %s)
            ORDER BY created_at DESC
            LIMIT 1;
            """,
            (digits, digits, OPEN_TRIP_STATUSES, OPEN_TRIP_MAX_AGE_HOURS),
        )
        return cur.fetchone()


def _trip_status_message(trip: dict) -> str:
    messages = {
        "pending": "El viaje fue recibido y está por entrar en asignación.",
        "searching": "Estamos buscando un vehículo disponible para tu viaje.",
        "scheduled": "Tu viaje quedó programado.",
        "assigned": "Tu viaje fue tomado por un conductor.",
        "arriving": "Tu conductor ya llegó y te está esperando afuera.",
        "in_progress": "Tu viaje está en curso.",
        "conflict": "Tuvimos un inconveniente con tu viaje y lo estamos resolviendo.",
        "lost": "No encontramos un vehículo disponible para realizar tu viaje.",
        "cancelled": "Tu viaje fue cancelado.",
        "completed": "Tu viaje finalizó. Gracias por viajar con Livre.",
    }
    return messages.get(str(trip.get("status")), "Estamos actualizando tu viaje.")


def _extra_destinations_from(body: dict, parameters: dict, data: dict) -> list[str]:
    raw = parameters.get("extra_destinations") or body.get("extra_destinations") or data.get("extra_destinations") or []
    if isinstance(raw, str):
        raw = [raw]
    cleaned = [str(value or "").strip() for value in raw if str(value or "").strip()]
    return cleaned[:3]


def _run_multi_stop_quote(origen: str, destino: str, extras: list[str]) -> dict:
    """Suma la tarifa de cada tramo (origen → destino → extra 1 → …)."""
    addresses = [origen, destino, *extras]
    legs = [_run_local_quote(start, end) for start, end in zip(addresses, addresses[1:])]
    for leg in legs:
        if leg.get("error"):
            return leg
    totals: dict[str, dict] = {}
    for leg in legs:
        for option in leg["options"]:
            key = str(option.get("transportTypeId"))
            if key not in totals:
                totals[key] = {**option}
                totals[key]["price"] = Decimal("0")
                if "pricePointToPoint" in option:
                    totals[key]["pricePointToPoint"] = Decimal("0")
            totals[key]["price"] = Decimal(str(totals[key]["price"])) + Decimal(str(option["price"]))
            if "pricePointToPoint" in totals[key]:
                totals[key]["pricePointToPoint"] = Decimal(str(totals[key]["pricePointToPoint"])) + Decimal(str(option.get("pricePointToPoint", option["price"])))
    options = list(totals.values())
    return {
        "price": next(item["price"] for item in options if str(item["transportTypeId"]) == "2"),
        "options": options,
        "locations": {"origin": legs[0]["locations"]["origin"], "destination": legs[-1]["locations"]["destination"]},
        "distance_km": sum(Decimal(str(leg["distance_km"])) for leg in legs),
        "source": "livre_quote_profiles_multi_stop",
    }


def _run_local_quote(origen: str, destino: str, coordinates: dict | None = None, extras: list[str] | None = None) -> dict:
    """Cotiza con perfiles propios de Livre; no consulta proveedores externos."""
    if extras:
        return _run_multi_stop_quote(origen, destino, extras)
    try:
        if coordinates and all(key in coordinates for key in ("origin_latitude", "origin_longitude", "destination_latitude", "destination_longitude")):
            origin = {"latitude": float(coordinates["origin_latitude"]), "longitude": float(coordinates["origin_longitude"]), "formatted_address": origen}
            destination = {"latitude": float(coordinates["destination_latitude"]), "longitude": float(coordinates["destination_longitude"]), "formatted_address": destino}
        else:
            origin = geocode_address(origen)
            destination = geocode_address(destino)
        distance_km = route_distance_km(origin, destination)
        # WhatsApp/LIVI comunica el total bruto al pasajero. La distribución
        # 85/15 se calcula únicamente al confirmar y persistir el viaje.
        options = [
            item
            for item in historical_options(Decimal(str(distance_km)))
            if str(item.get("transportTypeId")) in {"1", "2"}
        ]
        return {
            "price": next(item["price"] for item in options if item["transportTypeId"] == "2"),
            "options": options,
            "locations": {"origin": origin, "destination": destination},
            "distance_km": distance_km,
            "source": "livre_quote_profiles",
        }
    except Exception as exc:
        log.error("[LOCAL QUOTE] error: %s", exc, exc_info=True)
        return {"error": str(exc)}


def _saved_passenger_name(phone: str, whatsapp_user: str) -> str:
    """Nombre del pasajero tal como está en la base (Clientes del dashboard).

    Se compara por los últimos 10 dígitos: la base puede tener "2914..." y WhatsApp
    manda "549291...". Solo si no está en Clientes se usa el último viaje.
    """
    digits = [re.sub(r"\D", "", v or "") for v in (phone, whatsapp_user)]
    keys = sorted({d[-10:] for d in digits if len(d) >= 8})
    if not keys:
        return ""
    try:
        with get_cursor() as cur:
            cur.execute(
                """SELECT TRIM(CONCAT_WS(' ', first_name, NULLIF(last_name, '-'))) AS first_name
                   FROM livre_crm_passengers
                   WHERE (RIGHT(regexp_replace(COALESCE(phone, ''), '[^0-9]', '', 'g'), 10) = ANY(%s)
                       OR RIGHT(regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g'), 10) = ANY(%s))
                     AND COALESCE(TRIM(first_name), '') <> ''
                   ORDER BY updated_at DESC NULLS LAST LIMIT 1""",
                (keys, keys),
            )
            row = cur.fetchone()
            if row:
                return first_name(row.get("first_name"))
            cur.execute(
                """SELECT passenger_name FROM livi_trips
                   WHERE (RIGHT(regexp_replace(COALESCE(whatsapp_phone, ''), '[^0-9]', '', 'g'), 10) = ANY(%s)
                       OR RIGHT(regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g'), 10) = ANY(%s))
                     AND COALESCE(passenger_name, '') <> ''
                     -- En WhatsApp el nombre del viaje puede ser de otra persona.
                     AND COALESCE(source, '') <> 'whatsapp'
                   ORDER BY created_at DESC NULLS LAST LIMIT 1""",
                (keys, keys),
            )
            row = cur.fetchone()
            return first_name(row.get("passenger_name")) if row else ""
    except Exception:
        log.exception("[PASSENGER NAME] no se pudo recuperar nombre del pasajero")
        return ""


def store_route_distance(trip_id, origin: str, destination: str, user_id: str | None = None) -> None:
    """Guarda la distancia real por calle del viaje y, si corresponde, la cuenta del pasajero."""
    from app.integrations.google_maps import route_distance_km as _route_km
    try:
        # Acepta direcciones en texto o coordenadas ya verificadas.
        origin_point = origin if isinstance(origin, dict) else geocode_address(str(origin))
        destination_point = destination if isinstance(destination, dict) else geocode_address(str(destination))
        distance = _route_km(origin_point, destination_point)
    except Exception:
        log.exception("[TRIP DISTANCE] no se pudo calcular la distancia trip_id=%s", trip_id)
        distance = None
    try:
        with get_cursor() as cur:
            cur.execute(
                "UPDATE livi_trips SET route_distance_km = %s, user_id = COALESCE(%s, user_id) WHERE id = %s",
                (distance, user_id, trip_id),
            )
    except Exception:
        log.exception("[TRIP DISTANCE] no se pudo guardar la distancia trip_id=%s", trip_id)


def _format_quote_message(options: list[dict]) -> str:
    """Presenta las dos alternativas con su forma de pago explícita."""
    lines = ["Estas son las opciones para tu viaje:"]
    for index, option in enumerate(options, 1):
        service_id = str(option.get("transportTypeId") or index)
        service_name = "Livre Express" if service_id == "1" else "Livre Ahorro" if service_id == "2" else option.get("serviceName", "servicio")
        price = option.get("pricePointToPoint", option.get("price", ""))
        payment = "Efectivo" if service_id == "1" else "Tarjeta/Mercado Pago"
        lines.append(f"{index}. {service_name}: ${price} ({payment})")
    lines.append("Elegí 1 o 2. 🚕")
    return "\n".join(lines)


@router.post("/initiation")
@router.post("/conversation-init")
async def conversation_init(request: Request, background: BackgroundTasks):
    """Returns safe initiation data for inbound WhatsApp conversations."""
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="JSON inválido") from exc
    parameters = body.get("parameters", {}) or {}
    data = body.get("data", {}) or {}
    metadata = data.get("metadata", {}) or {}
    caller_id = str(body.get("caller_id") or body.get("system__caller_id") or body.get("whatsapp_user") or parameters.get("caller_id") or parameters.get("system__caller_id") or parameters.get("whatsapp_user") or data.get("caller_id") or data.get("system__caller_id") or data.get("whatsapp_user") or metadata.get("caller_id") or metadata.get("system__caller_id") or metadata.get("whatsapp_user") or "").strip()
    called_number = str(body.get("called_number") or parameters.get("called_number") or data.get("called_number") or "").strip()
    conversation_id = str(body.get("conversation_id") or parameters.get("conversation_id") or data.get("conversation_id") or metadata.get("conversation_id") or body.get("system__conversation_id") or parameters.get("system__conversation_id") or data.get("system__conversation_id") or "").strip()
    if _is_business_id(caller_id):
        # El chat sigue a un mensaje enviado por Livre: el pasajero es el otro extremo.
        caller_id = "" if _is_business_id(called_number) else called_number
    if not caller_id and conversation_id:
        saved_user, saved_phone = _get_saved_identity(conversation_id)
        caller_id = saved_user or saved_phone
    # Native WhatsApp sends the real E.164 number in system__caller_id.
    # Accept it only after strict normalization; never treat UUIDs as phones.
    caller_phone = _normalize_e164(caller_id)
    if not caller_phone:
        caller_phone = _whatsapp_phone(body, body, body)
    if not caller_phone:
        caller_phone = _whatsapp_phone(
            {"livre_whatsapp_phone": body.get("livre_whatsapp_phone") or body.get("whatsapp_phone")},
            parameters,
            data,
        )

    whatsapp_user = caller_phone.removeprefix("+") if caller_phone else caller_id.removeprefix("+")

    log.info(
        "[ELEVEN INIT] identity_fields root=%s parameters=%s data=%s caller_phone_fp=%s",
        sorted(str(k) for k in body.keys() if "phone" in str(k).lower() or "user" in str(k).lower() or "caller" in str(k).lower()),
        sorted(str(k) for k in (body.get("parameters", {}) or {}).keys() if "phone" in str(k).lower() or "user" in str(k).lower() or "caller" in str(k).lower()),
        sorted(str(k) for k in (body.get("data", {}) or {}).keys() if "phone" in str(k).lower() or "user" in str(k).lower() or "caller" in str(k).lower()),
        _diag_identity(caller_phone),
    )
    saved_name = _saved_passenger_name(caller_phone, whatsapp_user) if caller_phone else ""
    log.info(
        "[ELEVEN INIT RESULT] identity_fp=%s saved_name=%r conversation_id=%s",
        _diag_identity(whatsapp_user), saved_name, conversation_id or "missing",
    )
    # Se guarda después de responder: la respuesta de inicio no debe esperar a la base.
    background.add_task(_save_conversation_identity, conversation_id, whatsapp_user, caller_phone or whatsapp_user)
    log.info(
        "[ELEVEN TRACE] stage=conversation_init caller_fp=%s called_number=%s conversation_id=%s",
        _diag_identity(whatsapp_user), called_number or "missing", conversation_id or "missing",
    )
    # Si el pasajero ya tiene un viaje abierto, la conversación nueva retoma ese viaje
    # en lugar de volver a pedir origen y destino.
    open_trip = None
    try:
        open_trip = _get_open_trip_for_passenger(whatsapp_user, caller_phone)
        if not open_trip and conversation_id:
            # Respaldo: identidad guardada para esta conversación.
            saved_user, saved_phone = _get_saved_identity(conversation_id)
            for candidate in (saved_user, saved_phone):
                if candidate and not open_trip:
                    open_trip = _get_open_trip_for_passenger(candidate, "")
    except Exception:
        log.exception("[ELEVEN INIT] no se pudo revisar el viaje abierto")
    log.warning(
        "[ELEVEN INIT OPEN] identity_fp=%s open_trip=%s status=%s",
        _diag_identity(whatsapp_user), (open_trip or {}).get("id", "none"), (open_trip or {}).get("status", "none"),
    )
    # El arranque NO afirma nada sobre viajes: el estado real lo consulta el agente
    # con consultar_viaje_activo. Así no repite un viaje viejo de la conversación anterior.
    greeting = f"Hola, {saved_name}. " if saved_name else "¡Hola! Soy LIVI, tu asistente de Viaja Livre. "
    first_message = f"{greeting}¿En qué te puedo ayudar?"
    return {
        "type": "conversation_initiation_client_data",
        "dynamic_variables": {
            "passenger_id": whatsapp_user,
            "livre_whatsapp_user": whatsapp_user,
            "livre_whatsapp_phone": caller_phone,
            "livre_passenger_name": saved_name,
            "livre_conversation_id": conversation_id,
            # Vacías a propósito: el prompt las menciona, pero ya no se usan para afirmar viajes.
            "livre_open_trip_id": "",
            "livre_open_trip_status": "",
        },
        "conversation_config_override": {
            "agent": {
                "first_message": first_message,
            }
        },
    }


@router.post("/quote")
async def elevenlabs_quote(request: Request):
    """Cotiza un viaje sin crear el viaje real en MAGIIS."""
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="JSON inválido") from exc

    header_identity = {
        "whatsapp_user": request.headers.get("x-whatsapp-user-id") or request.headers.get("x-elevenlabs-whatsapp-user-id"),
        "whatsapp_phone": request.headers.get("x-whatsapp-phone") or request.headers.get("x-elevenlabs-whatsapp-phone"),
        "caller_id": request.headers.get("x-caller-id") or request.headers.get("x-elevenlabs-caller-id"),
    }
    body = {**body, **{key: value for key, value in header_identity.items() if value}}

    parameters = body.get("parameters", {}) or {}
    data = body.get("data", {}) or {}
    origen = (
        parameters.get("origen") or body.get("origen") or data.get("origen") or ""
    ).strip()
    destino = (
        parameters.get("destino") or body.get("destino") or data.get("destino") or ""
    ).strip()
    whatsapp_user, whatsapp_phone, conversation_id = resolve_passenger(body, request.headers)
    conversation_id = conversation_id or str(body.get("tool_call_id") or uuid.uuid4()).strip()
    if not whatsapp_user and conversation_id:
        existing = _get_existing_trip(conversation_id) or {}
        whatsapp_user = str(existing.get("whatsapp_user") or "").strip()
        whatsapp_phone = whatsapp_phone or str(existing.get("whatsapp_phone") or "").strip() or whatsapp_user
    log.info(
        "[ELEVEN QUOTE] origen=%r destino=%r whatsapp_user_fp=%s whatsapp_phone_fp=%s",
        origen, destino, _diag_identity(whatsapp_user), _diag_identity(whatsapp_phone),
    )
    if not origen:
        return {"result": "Error: el origen no puede estar vacío."}
    if not destino:
        return {"result": "Error: el destino no puede estar vacío."}

    extras = _extra_destinations_from(body, parameters, data)
    quote = _run_local_quote(origen, destino, body, extras)
    if quote.get("error"):
        error_message = str(quote["error"])
        if "ambig" in error_message.lower():
            return {"result": "No pude cotizar el viaje porque la dirección es ambigua. Indicá calle y número, o agregá una referencia más precisa."}
        return {"result": "No pude cotizar el viaje. Revisá las direcciones e intentá nuevamente."}
    options = [option for option in sorted(
        quote.get("options", []),
        key=lambda option: {"1": 1, "2": 2}.get(str(option.get("transportTypeId")), 99),
    )[:2]]
    passenger_name = _waiting_name(body)
    if not passenger_name and _for_other_person(body) is not True:
        passenger_name = _saved_passenger_name(whatsapp_phone, whatsapp_user)
    if not passenger_name:
        return {"result": "¿A nombre de quién registramos el viaje?"}
    option_text = _format_quote_message(options)
    quote_id = _save_whatsapp_quote(
        conversation_id=conversation_id,
        whatsapp_user=whatsapp_user,
        whatsapp_phone=whatsapp_phone,
        origen=origen,
        destino=destino,
        options=options,
        passenger_name=passenger_name,
    )
    try:
        # Persistir el nombre al cotizar garantiza reconocimiento aunque la
        # conversación termine antes de registrar el viaje. Solo si el viaje es para quien
        # escribe: el nombre de otra persona no es el del contacto.
        if _for_other_person(body) is False:
            _upsert_crm_passenger(passenger_name, whatsapp_phone, whatsapp_user)
    except Exception as exc:
        log.error("[ELEVEN QUOTE] CRM passenger persistence failed: %s", exc, exc_info=True)
    return {
        "result": option_text,
        "options": options,
        "quote_id": quote_id,
        "conversation_id": conversation_id,
        "source": "whatsapp",
        "locations": quote.get("locations", {}),
    }


@router.post("/status")
async def elevenlabs_trip_status(request: Request):
    """Devuelve al agente el estado y la asignación del último viaje activo."""
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="JSON inválido") from exc

    parameters = body.get("parameters", {}) or {}
    data = body.get("data", {}) or {}
    whatsapp_user, _, _ = resolve_passenger(body, request.headers)
    if not whatsapp_user:
        return {"result": "No pude identificar al pasajero de WhatsApp."}

    trip = _get_latest_active_trip(whatsapp_user)
    if not trip:
        return {"result": "No encontré un viaje activo para este pasajero."}

    driver = _first_name(trip.get("tracking_driver_name")) or None
    vehicle_parts = [
        trip.get("tracking_vehicle_model"),
        trip.get("tracking_vehicle_color"),
    ]
    vehicle = " ".join(part for part in vehicle_parts if part).strip()
    plate = trip.get("tracking_plate")

    tracking_url = _tracking_url(trip.get("tracking_token"))
    latitude = trip.get("tracking_latitude")
    longitude = trip.get("tracking_longitude")
    location_url = (
        f"https://www.google.com/maps?q={latitude},{longitude}"
        if latitude is not None and longitude is not None
        else None
    )

    if not driver and not vehicle and not plate:
        result = "El viaje está registrado y todavía estamos buscando un conductor."
        if tracking_url:
            result += f" Seguimiento: {tracking_url}"
        elif location_url:
            result += f" Última ubicación conocida del vehículo: {location_url}"
        return {
            "result": result,
            "status": trip.get("status"),
            "status_message": _trip_status_message(trip),
            "tracking_url": tracking_url,
            "location": None,
            "location_url": None,
        }

    assignment = []
    if driver:
        assignment.append(f"conductor {driver}")
    if vehicle:
        assignment.append(f"vehículo {vehicle}")
    if plate:
        assignment.append(f"patente {plate}")
    result = "Ya hay una asignación: " + ", ".join(assignment) + "."
    if tracking_url:
        result += f" Seguimiento: {tracking_url}"
    elif location_url:
        result += f" Ubicación del vehículo: {location_url}"
    return {
        "result": result,
        "status": trip.get("status"),
        "status_message": _trip_status_message(trip),
        "driver": driver or None,
        "vehicle": vehicle or None,
        "plate": plate or None,
        "tracking_url": tracking_url,
        "location": None,
        "location_url": None,
    }


@router.get("/tracking/{tracking_token}")
def passenger_tracking(tracking_token: str):
    """Devuelve sólo los datos públicos mínimos del viaje para el mapa."""
    # El link de voz no puede seguir válido indefinidamente. Mantener el mismo TTL
    # que el endpoint público de movilidad evita contratos inconsistentes.
    public_tracking_ttl_hours = max(1, int(os.getenv("PASSENGER_TRACKING_TOKEN_TTL_HOURS", "24")))
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, origen, destino, status,
                   tracking_driver_name, tracking_plate,
                   tracking_vehicle_color, tracking_vehicle_model,
                   tracking_latitude, tracking_longitude,
                   tracking_location_updated_at, tracking_location_visible_at
            FROM livi_trips
            WHERE tracking_token = %s
              AND created_at > NOW() - (%s * INTERVAL '1 hour')
            LIMIT 1;
            """,
            [tracking_token, public_tracking_ttl_hours],
        )
        trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=404, detail="Seguimiento no encontrado")

    driver = _first_name(trip.get("tracking_driver_name")) or None
    vehicle_parts = [
        trip.get("tracking_vehicle_model"),
        trip.get("tracking_vehicle_color"),
    ]
    vehicle = " ".join(part for part in vehicle_parts if part).strip() or None
    plate = trip.get("tracking_plate")
    location = None
    if trip.get("tracking_latitude") is not None and trip.get("tracking_longitude") is not None:
        location = {
            "latitude": trip["tracking_latitude"],
            "longitude": trip["tracking_longitude"],
        }
    location_updated_at = trip.get("tracking_location_updated_at")
    visible_at = trip.get("tracking_location_visible_at")
    if visible_at and visible_at.tzinfo is None:
        visible_at = visible_at.replace(tzinfo=timezone.utc)
    # Se devuelve la última ubicación conocida junto con su fecha. El pasajero
    # debe poder verla aunque el siguiente pulso del conductor se demore.
    return {
        "trip_id": trip["id"],
        "origin": trip["origen"],
        "destination": trip["destino"],
        "status": trip.get("status"),
        "driver": driver,
        "vehicle": vehicle,
        "plate": plate,
        "location": location,
        "location_updated_at": location_updated_at,
        "source": "crm",
    }


@router.post("/trip")
async def elevenlabs_trip(request: Request):
    """
    Recibe el Webhook Tool 'registrar_viaje' de ElevenLabs.
    Registra el pedido de viaje en livi_trips.
    Responde { "result": "..." } que ElevenLabs usa como confirmación al agente.
    """
    # ── 1. Parsear body ──────────────────────────────────────────────────────
    try:
        body = await request.json()
    except Exception as e:
        log.error(f"[ELEVEN TRIP] ERROR parseando JSON: {e}")
        raise HTTPException(status_code=400, detail="JSON inválido")

    # ── 2. Logs de observabilidad ────────────────────────────────────────────
    import json as _json
    log.info("[ELEVEN TRIP] START")
    header_identity = {
        "whatsapp_user": request.headers.get("x-whatsapp-user-id") or request.headers.get("x-elevenlabs-whatsapp-user-id"),
        "whatsapp_phone": request.headers.get("x-whatsapp-phone") or request.headers.get("x-elevenlabs-whatsapp-phone"),
        "caller_id": request.headers.get("x-caller-id") or request.headers.get("x-elevenlabs-caller-id"),
    }
    body = {**body, **{key: value for key, value in header_identity.items() if value}}

    log.info(f"[ELEVEN TRIP] payload={_json.dumps(body, ensure_ascii=False)[:1000]}")

    # ── 3. Extraer campos — múltiples ubicaciones posibles ───────────────────
    tool_call_id = body.get("tool_call_id", "")
    tool_name    = body.get("tool_name", "")
    parameters   = body.get("parameters", {}) or {}
    data         = body.get("data", {}) or {}

    # conversation_id puede venir en raíz, parameters o data.
    conversation_id = (
        body.get("conversation_id")
        or parameters.get("conversation_id")
        or data.get("conversation_id")
        or body.get("system__conversation_id")
        or parameters.get("system__conversation_id")
        or data.get("system__conversation_id")
        or ""
    ).strip()

    # origen y destino: buscar en múltiples ubicaciones posibles
    # 1. parameters.origen / parameters.destino  (Webhook Tool estándar)
    # 2. body.origen / body.destino              (JSON simple de prueba)
    # 3. body.data.origen / body.data.destino    (payload anidado en data)
    # data ya fue extraído arriba; puede contener campos del webhook.
    origen = (
        parameters.get("origen")
        or body.get("origen")
        or data.get("origen")
        or ""
    ).strip()

    destino = (
        parameters.get("destino")
        or body.get("destino")
        or data.get("destino")
        or ""
    ).strip()

    date_programmed = (
        parameters.get("date_programmed")
        or body.get("date_programmed")
        or data.get("date_programmed")
        or ""
    ).strip() or None

    service_type_id = str(
        parameters.get("service_type_id")
        or body.get("service_type_id")
        or data.get("service_type_id")
        or ""
    ).strip() or None
    service_type_label = str(
        parameters.get("service_type_name")
        or parameters.get("service")
        or parameters.get("product")
        or body.get("service_type_name")
        or body.get("service")
        or body.get("product")
        or data.get("service_type_name")
        or data.get("service")
        or data.get("product")
        or ""
    ).strip()

    selected_fare = (
        parameters.get("fare")
        or parameters.get("price")
        or body.get("fare")
        or body.get("price")
        or data.get("fare")
        or data.get("price")
    )
    quote_id = str(
        parameters.get("quote_id")
        or body.get("quote_id")
        or data.get("quote_id")
        or ""
    ).strip() or None
    payment_id = str(
        parameters.get("payment_id")
        or body.get("payment_id")
        or data.get("payment_id")
        or ""
    ).strip() or None

    # Log de diagnóstico profundo: ¿Qué recibimos al intentar registrar el viaje?
    log.info("[DIAGNOSTICO REGISTRO] Payload recibido: %s", data)
    
    whatsapp_user, whatsapp_phone, _ = resolve_passenger(body, request.headers)
    if not whatsapp_user and conversation_id:
        saved_trip = _get_existing_trip(conversation_id) or {}
        whatsapp_user = str(saved_trip.get("whatsapp_user") or "").strip()
        whatsapp_phone = whatsapp_phone or str(saved_trip.get("whatsapp_phone") or "").strip() or whatsapp_user
    log.info("[ELEVEN TRACE] stage=webhook_received conversation_id=%s payload=%s", conversation_id or "missing", _diag_payload(body, parameters, data))
    log.info("[ELEVEN TRACE] stage=identity_resolved conversation_id=%s whatsapp_user_fp=%s whatsapp_phone_fp=%s has_quote=%s service_type_id=%s", conversation_id or "missing", _diag_identity(whatsapp_user), _diag_identity(whatsapp_phone), bool(quote_id), service_type_id or "missing")

    # Si faltan datos críticos, forzamos un error 429 o mensaje de reintento para ElevenLabs.
    # ElevenLabs detectará el error y reintentará el webhook en unos segundos.
    if not whatsapp_user or not whatsapp_phone:
        log.warning("[ELEVEN TRACE] stage=validation_failed conversation_id=%s missing_user=%s missing_phone=%s has_quote=%s service_type_id=%s", conversation_id or "missing", not bool(whatsapp_user), not bool(whatsapp_phone), bool(quote_id), service_type_id or "missing")
        return {"result": "No pude identificar el número de WhatsApp para registrar el viaje. Volvé a enviar la confirmación desde el mismo chat."}
    activity_type = str(
        parameters.get("activity_type")
        or body.get("activity_type")
        or data.get("activity_type")
        or "real"
    ).strip()
    source = str(
        parameters.get("source")
        or body.get("source")
        or data.get("source")
        or "whatsapp"
    ).strip()
    if activity_type not in {"real", "test"}:
        return {"result": "Error: activity_type debe ser real o test."}
    if not source:
        return {"result": "Error: source no puede estar vacío."}

    scheduled_at = None
    status = "searching"
    if date_programmed:
        try:
            scheduled_at = datetime.fromisoformat(date_programmed)
            if scheduled_at.tzinfo is None:
                scheduled_at = scheduled_at.replace(
                    tzinfo=ZoneInfo("America/Argentina/Buenos_Aires")
                )
            scheduled_at = scheduled_at.astimezone(timezone.utc)
        except (TypeError, ValueError):
            return {"result": "Error: fecha programada inválida."}
        if scheduled_at <= datetime.now(timezone.utc):
            return {"result": "Error: la fecha programada debe ser futura."}
        status = "scheduled"

    log.info(f"[ELEVEN TRIP] conversation_id={conversation_id!r}")
    log.info(f"[ELEVEN TRIP] origen={origen!r}")
    log.info(f"[ELEVEN TRIP] destino={destino!r}")
    log.info(f"[ELEVEN TRIP] tool_name={tool_name!r} tool_call_id={tool_call_id!r} whatsapp_user={whatsapp_user!r} whatsapp_phone={whatsapp_phone!r}")
    if not whatsapp_phone:
        log.warning("[ELEVEN TRIP] whatsapp_phone ausente — el tracking de WhatsApp no podrá enviarse para este viaje")

    # ── 3. Validaciones ──────────────────────────────────────────────────────
    if not origen:
        log.warning("[ELEVEN TRIP] origen vacío")
        return {"result": "Error: el origen no puede estar vacío."}

    if not destino:
        log.warning("[ELEVEN TRIP] destino vacío")
        return {"result": "Error: el destino no puede estar vacío."}
    # Varias direcciones: las intermedias son paradas en orden y el último es el destino final.
    trip_extras = _extra_destinations_from(body, parameters, data)
    stop_addresses = [destino, *trip_extras[:-1]] if trip_extras else []
    if trip_extras:
        destino = trip_extras[-1]

    if not conversation_id:
        log.warning("[ELEVEN TRIP] sin conversation_id — generando uno de fallback")
        conversation_id = f"fallback_{tool_call_id or 'unknown'}"

    quote_snapshot = _get_whatsapp_quote(quote_id, conversation_id, whatsapp_user) if (quote_id or conversation_id) else None
    if not quote_snapshot:
        return {"result": "La cotización de WhatsApp no existe, venció o ya fue usada. Volvé a confirmar las opciones disponibles."}
    # El snapshot recuperado es la fuente de verdad; puede aportar el quote_id
    # aunque ElevenLabs lo haya omitido o cambiado en la llamada de registro.
    quote_id = str(quote_snapshot.get("quote_id") or quote_id or "").strip() or None
    # Manda lo último que dijo el pasajero al confirmar, no lo que se cotizó antes.
    passenger_name = _waiting_name(body, str((quote_snapshot or {}).get("passenger_name") or ""))
    if not passenger_name and _for_other_person(body) is not True:
        passenger_name = _saved_passenger_name(whatsapp_phone, whatsapp_user)
    if not passenger_name:
        return {"result": "Necesito el nombre del pasajero para registrar el viaje. ¿A nombre de quién lo registramos?"}
    service_type_id = resolve_service_type_id(
        service_type_id,
        service_type_label,
        selected_fare,
        (quote_snapshot or {}).get("options") if quote_snapshot else None,
    )
    if service_type_id is None:
        return {"result": "No recibí si elegiste Livre Express o Livre Ahorro. Respondé 1 o 2 para confirmar."}

    payment_record = None
    payment_number = None
    if requires_advance_payment(service_type_id, source):
        if not payment_id:
            return {"result": "Elegiste Livre Ahorro. Primero hay que generar y pagar el link de Mercado Pago; después confirmamos el viaje."}
        try:
            payment_number = int(payment_id)
        except ValueError:
            return {"result": "El identificador del pago no es válido. Generemos un nuevo link de pago."}
        with get_cursor() as cur:
            cur.execute(
                """SELECT id, payment_method, payment_provider, paid_at, external_reference
                   FROM livi_payments
                   WHERE id = %s AND quote_id = %s AND conversation_id = %s
                     AND whatsapp_user = %s AND service_type_id = '2' AND status = 'approved'""",
                (payment_number, quote_id, conversation_id, whatsapp_user),
            )
            payment_record = cur.fetchone()
            if not payment_record:
                return {"result": "El pago de Livre Ahorro todavía no figura aprobado. Esperá la confirmación o pedí revisar el link."}

    # ── 4. Idempotencia ──────────────────────────────────────────────────
    # Un viaje ya terminado o cancelado no bloquea un pedido nuevo en el mismo chat
    # (salvo que sea la repetición de la misma cotización).
    existing = _get_existing_trip(conversation_id)
    if existing and (existing.get("status") in OPEN_TRIP_STATUSES or (quote_id and existing.get("quote_id") == quote_id)):
        log.info(
            f"[ELEVEN TRIP] duplicado ignorado — "
            f"conversation_id={conversation_id!r} "
            f"trip_id={existing['id']}"
        )
        return {
            "result": (
                f"Viaje ya registrado. "
                f"Origen: {existing['origen']} → Destino: {existing['destino']}."
            ),
            "tracking_url": _tracking_url(existing.get("tracking_token")),
        }

    # ── 4b. Un pasajero no puede tener dos viajes abiertos ───────────────────
    # Cubre el caso de una conversación nueva del mismo número mientras el viaje anterior sigue activo.
    open_trip = _get_open_trip_for_passenger(whatsapp_user, whatsapp_phone)
    if open_trip:
        log.info(
            "[ELEVEN TRIP] viaje abierto existente — no se crea otro conversation_id=%r trip_id=%s status=%s",
            conversation_id, open_trip["id"], open_trip["status"],
        )
        return {
            "result": (
                f"Ya tenés un viaje abierto. Origen: {open_trip['origen']} → Destino: {open_trip['destino']}. "
                f"{_trip_status_message(open_trip)} No registré un viaje nuevo."
            ),
            "tracking_url": _tracking_url(open_trip.get("tracking_token")),
            "trip_id": open_trip["id"],
        }

    # ── 5. Guardar el viaje ──────────────────────────────────────────────────
    try:
        if quote_id and not quote_snapshot:
            raise RuntimeError("La cotización de WhatsApp no existe, venció o ya fue usada")
        if quote_snapshot:
            quote_options = quote_snapshot["options"]
            selected = next(
                (item for item in quote_options
                 if str(item.get("transportTypeId")) == service_type_id),
                None,
            )
            quote = {"options": quote_options}
        else:
            quote = _run_local_quote(origen, destino, None, _extra_destinations_from(body, parameters, data))
            if quote.get("error"):
                raise RuntimeError(f"No se pudo reconstruir la cotización confirmada: {quote['error']}")
            selected = next(
                (item for item in quote["options"]
                 if str(item.get("transportTypeId")) == service_type_id),
                None,
            )
        if selected is None:
            raise RuntimeError(f"Tipo de servicio no cotizado: {service_type_id}")

        # El snapshot de cotización contiene el total bruto. Aplicar el split
        # aquí mantiene el 85% para el conductor sin descontarlo en WhatsApp.
        financials = apply_commercial_discount(selected)
        final_fare = Decimal(str(financials["finalFare"]))
        original_fare = Decimal(str(financials["originalFare"]))
        discount_percentage = Decimal(str(financials["discountPercentage"]))
        discount_amount = Decimal(str(financials["discountAmount"]))
        fare_value = original_fare
        if selected_fare is not None and Decimal(str(selected_fare).replace("$", "").replace(",", "").strip()) != original_fare:
            raise RuntimeError(
                f"La tarifa confirmada no coincide con la cotización: {selected_fare} != {original_fare}"
            )
        service_type_name = {"1": "Express", "2": "Ahorro"}.get(
            service_type_id, selected.get("serviceName")
        )
        payment_status = "paid" if payment_record else ("pay_on_trip" if service_type_id == "1" else None)
        payment_method = payment_record.get("payment_method") if payment_record else ("cash" if service_type_id == "1" else None)
        payment_provider = payment_record.get("payment_provider") if payment_record else None
        paid_at = payment_record.get("paid_at") if payment_record else None
        payment_reference = payment_record.get("external_reference") if payment_record else None
        log.info("[ELEVEN TRACE] stage=persist_start conversation_id=%s whatsapp_user_fp=%s quote_id=%s", conversation_id, _diag_identity(whatsapp_user), quote_id or "missing")
        trip_id, tracking_token = _save_trip(
            conversation_id=conversation_id,
            origen=origen,
            destino=destino,
            whatsapp_user=whatsapp_user,
            whatsapp_phone=whatsapp_phone,
            tool_call_id=tool_call_id,
            service_type_id=service_type_id,
            fare=fare_value,
            service_type_name=service_type_name,
            quote_id=quote_id,
            original_fare=original_fare,
            discount_percentage=discount_percentage,
            discount_amount=discount_amount,
            final_fare=final_fare,
            fare_source="official",
            activity_type=activity_type,
            source=source,
            status=status,
            scheduled_at=scheduled_at,
            payment_status=payment_status,
            payment_method=payment_method,
            payment_provider=payment_provider,
            paid_at=paid_at,
            payment_reference=payment_reference,
            coordinates=body,
            passenger_name=passenger_name,
        )
    except Exception as e:
        log.error(
            "[ELEVEN TRIP] ERROR guardando viaje conversation_id=%s quote_id=%s service_type_id=%s passenger_name=%r: %s",
            conversation_id, quote_id or "missing", service_type_id, passenger_name, e, exc_info=True,
        )
        raise HTTPException(status_code=500, detail="No se pudo guardar el viaje")

    if stop_addresses:
        try:
            from app.core.database import get_cursor as _get_cursor
            with _get_cursor() as stops_cur:
                for position, address in enumerate(stop_addresses, start=1):
                    stops_cur.execute(
                        "INSERT INTO livre_trip_stops (trip_id, position, address) VALUES (%s, %s, %s)",
                        (trip_id, position, address),
                    )
        except Exception as exc:
            log.error("[ELEVEN TRIP] no se pudieron guardar las paradas trip_id=%s: %s", trip_id, exc, exc_info=True)

    # El viaje ya existe: las operaciones secundarias no deben convertir una
    # reserva válida en un error ni hacer que ElevenLabs reinicie el flujo.
    store_route_distance(trip_id, origen, destino)
    try:
        if _for_other_person(body) is False:
            _upsert_crm_passenger(passenger_name, whatsapp_phone, whatsapp_user)
    except Exception as e:
        log.error("[ELEVEN TRIP] CRM passenger sync failed trip_id=%s: %s", trip_id, e, exc_info=True)

    if quote_id:
        try:
            with get_cursor() as cur:
                cur.execute(
                    "UPDATE livi_whatsapp_quotes SET consumed_at = NOW() WHERE quote_id = %s",
                    (quote_id,),
                )
        except Exception as e:
            log.error("[ELEVEN TRIP] quote consume failed trip_id=%s quote_id=%s: %s", trip_id, quote_id, e, exc_info=True)

    if payment_id:
        try:
            with get_cursor() as cur:
                cur.execute(
                    "UPDATE livi_payments SET trip_id = %s, tracking_token = %s, completed_at = NOW(), updated_at = NOW() WHERE id = %s AND trip_id IS NULL",
                    (trip_id, tracking_token, int(payment_id)),
                )
        except Exception as e:
            log.error("[ELEVEN TRIP] payment link update failed trip_id=%s payment_id=%s: %s", trip_id, payment_id, e, exc_info=True)

    log.info("[ELEVEN TRACE] stage=persisted conversation_id=%s trip_id=%s whatsapp_user_fp=%s", conversation_id, trip_id, _diag_identity(whatsapp_user))
    log.info("[ELEVEN TRIP] DB INSERT trip_id=%s conversation_id=%r origen=%r destino=%r", trip_id, conversation_id, origen, destino)

    _response = f"Viaje registrado en Livre y buscando conductor. Origen: {origen} → Destino: {destino}."
    log.info(f"[ELEVEN TRIP] RESPONSE={_response!r}")
    if not conversation_id:
        conversation_id = str(body.get("system__conversation_id") or parameters.get("system__conversation_id") or data.get("system__conversation_id") or "").strip()
    log.info("[ELEVEN TRACE] stage=persisted conversation_id=%s trip_id=%s whatsapp_user_fp=%s", conversation_id, trip_id, _diag_identity(whatsapp_user))

    # ── 6. Respuesta para ElevenLabs ──────────────────────────────────────────
    # ElevenLabs Webhook Tool requiere { "result": "..." }
    tracking_url = _tracking_url(tracking_token)
    return {
        "result": _response,
        "tracking_url": tracking_url,
        "trip_id": trip_id,
    }


CANCELLED_WITH_NOTICE_IN_TRANSIT = (
    "El viaje fue cancelado correctamente en Livre. AVISO EN CAMINO: un chofer lo había tomado "
    "recién y el mensaje con el link puede llegarle tarde al pasajero."
)


@router.post("/cancel")
async def elevenlabs_cancel(request: Request):
    """Cancela el último viaje activo registrado por Livre.

    Sólo acepta llamadas firmadas por el webhook/tool configurado.
    """
    try:
        raw_body = await request.body()
        signature = request.headers.get("elevenlabs-signature", "")
        tool_secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
        tool_ok = bool(tool_secret) and hmac.compare_digest(
            request.headers.get("x-livre-tool-secret", ""), tool_secret
        )
        sig_ok = (not ELEVENLABS_WEBHOOK_SECRET) or _verify_elevenlabs_signature(raw_body, signature)
        if not (tool_ok or sig_ok):
            raise HTTPException(status_code=401, detail="Firma de ElevenLabs inválida")
        body = json.loads(raw_body.decode("utf-8"))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="JSON inválido") from exc

    parameters = body.get("parameters", {}) or {}
    data = body.get("data", {}) or {}
    whatsapp_user, whatsapp_phone, conversation_id = resolve_passenger(body, request.headers)
    # El motivo es opcional: cancelar en un solo paso. Sin motivo se registra un texto genérico.
    raw_reason = str(body.get("reason") or parameters.get("reason") or data.get("reason") or "").strip()
    reason = (raw_reason or "Cancelado por el pasajero por WhatsApp")[:500]
    if not whatsapp_user and conversation_id:
        with get_cursor() as cur:
            cur.execute("SELECT whatsapp_user FROM livi_trips WHERE conversation_id = %s ORDER BY created_at DESC LIMIT 1", [conversation_id])
            row = cur.fetchone() or {}
            whatsapp_user = str(row.get("whatsapp_user") or "").strip()
    log.info("[ELEVEN CANCEL] received conversation_id=%s whatsapp_user_fp=%s", conversation_id or "missing", _diag_identity(whatsapp_user))
    if not whatsapp_user:
        return {"result": "No pude identificar el número de WhatsApp del pasajero."}

    with get_cursor() as cur:
        if conversation_id:
            cur.execute(
                """SELECT * FROM livi_trips
                   WHERE conversation_id = %s
                     AND status IN %s
                   ORDER BY created_at DESC LIMIT 1""",
                (conversation_id, OPEN_TRIP_STATUSES),
            )
            trip = cur.fetchone()
        else:
            trip = None
        if not trip:
            cur.execute(
                """SELECT * FROM livi_trips
                   WHERE (RIGHT(regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g'), 10) = %s
                          OR RIGHT(regexp_replace(COALESCE(whatsapp_phone, ''), '[^0-9]', '', 'g'), 10) = %s)
                     AND status IN %s
                   ORDER BY created_at DESC LIMIT 1""",
                (_last10(whatsapp_phone or whatsapp_user), _last10(whatsapp_phone or whatsapp_user), OPEN_TRIP_STATUSES),
            )
            trip = cur.fetchone()
        if not trip:
            return {"result": "No encontré un viaje activo para cancelar."}
        previous_status = trip["status"]
        cur.execute(
            """UPDATE livi_trips
               SET status='cancelled', conflict_reason=%s, updated_at=NOW()
             WHERE id=%s
               AND status IN %s
             RETURNING id, status, assigned_driver_user_id,
                       COALESCE(tracking_message_sent_at > NOW() - INTERVAL '10 minutes', FALSE) AS notice_in_transit""",
            (f"cancelled_by_passenger: {reason}", trip["id"], OPEN_TRIP_STATUSES),
        )
        cancelled = cur.fetchone()
        if not cancelled:
            return {"result": "No encontré un viaje activo para cancelar."}
        record_trip_event(
            cur,
            trip_id=cancelled["id"],
            actor_user_id=None,
            actor_role="passenger",
            event_type="passenger_cancelled",
            previous_status=previous_status,
            new_status="cancelled",
            metadata={"reason": reason, "assigned_driver_user_id": cancelled.get("assigned_driver_user_id")},
        )
    log.info("[ELEVEN CANCEL] cancelled local trip_id=%s", trip["id"])
    if conversation_id:
        _delete_outbound_conversation(conversation_id)
    # El aviso "tu viaje fue tomado" ya salió y WhatsApp puede entregarlo minutos después.
    # No se puede frenar: Livi se lo anticipa al pasajero.
    if cancelled.get("notice_in_transit"):
        return {"result": CANCELLED_WITH_NOTICE_IN_TRANSIT}
    return {"result": "El viaje fue cancelado correctamente en Livre."}


# Viajes en los que el pasajero puede escribirle al conductor por WhatsApp:
# con conductor asignado y en curso, o terminado hace poco (para cerrar dudas).
PASSENGER_CHAT_STATUSES = ('assigned', 'arriving', 'in_progress')
PASSENGER_CHAT_AFTER_COMPLETION_MINUTES = 60


def _get_chat_eligible_trip_by_conversation(conversation_id: str) -> dict | None:
    """Viaje con conductor asignado creado desde esta misma conversación de WhatsApp."""
    if not conversation_id:
        return None
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, origen, destino, status, tracking_token, assigned_driver_user_id
            FROM livi_trips
            WHERE conversation_id = %s
              AND assigned_driver_user_id IS NOT NULL
              AND status IN %s
            ORDER BY created_at DESC
            LIMIT 1;
            """,
            (conversation_id, OPEN_TRIP_STATUSES),
        )
        return cur.fetchone()


def _get_chat_eligible_trip(whatsapp_user: str, whatsapp_phone: str) -> dict | None:
    digits = _last10(whatsapp_user or whatsapp_phone)
    if not digits:
        return None
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, origen, destino, status, tracking_token, assigned_driver_user_id
            FROM livi_trips
            WHERE (RIGHT(regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g'), 10) = %s
                   OR RIGHT(regexp_replace(COALESCE(whatsapp_phone, ''), '[^0-9]', '', 'g'), 10) = %s)
              AND assigned_driver_user_id IS NOT NULL
              AND (
                    status IN %s
                    OR (status = 'completed' AND updated_at > NOW() - (%s * INTERVAL '1 minute'))
              )
            ORDER BY created_at DESC
            LIMIT 1;
            """,
            (digits, digits, PASSENGER_CHAT_STATUSES, PASSENGER_CHAT_AFTER_COMPLETION_MINUTES),
        )
        return cur.fetchone()


@router.post("/passenger-trip-check")
async def elevenlabs_passenger_trip_check(request: Request):
    """Tool de WhatsApp: consulta en la base si el pasajero (por su número) tiene un viaje activo."""
    raw_body = await request.body()
    tool_secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    tool_ok = bool(tool_secret) and hmac.compare_digest(
        request.headers.get("x-livre-tool-secret", ""), tool_secret
    )
    if not tool_ok:
        raise HTTPException(status_code=401, detail="Secreto de herramienta inválido")
    body = json.loads(raw_body.decode("utf-8") or "{}")
    parameters = body.get("parameters", {}) or {}
    _, phone, _ = resolve_passenger(body, request.headers)
    phone = re.sub(r"\D", "", phone)
    if not phone:
        return {"result": "No encontré ningún viaje activo. Seguí con el pedido, sin pedir el teléfono."}
    trip = _get_open_trip_for_passenger("", phone)
    log.info("[ELEVEN TRIP CHECK] phone_fp=%s open=%s", _diag_identity(phone), bool(trip))
    contact = _saved_passenger_name(phone, phone)
    who = f" Quien escribe se llama {contact}." if contact else ""
    if not trip:
        return {
            "result": f"No tiene ningún viaje activo. Puede pedir un viaje nuevo.{who}",
            "has_open_trip": False, "contact_name": contact,
        }
    waiting = _first_name(trip.get("passenger_name"))
    return {
        "result": (
            f"Tiene un viaje activo: {trip.get('origen')} → {trip.get('destino')}. "
            f"{_trip_status_message(trip)}{who}"
            + (f" El pasajero de ese viaje es {waiting}." if waiting else "")
        ),
        "has_open_trip": True,
        "contact_name": contact,
        "trip_id": trip.get("id"),
        "status": trip.get("status"),
    }


@router.post("/passenger-name")
async def elevenlabs_passenger_name(request: Request):
    """Tool de WhatsApp: el pasajero dice cómo se llama y ese nombre pasa a ser el suyo."""
    raw_body = await request.body()
    tool_secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    if not (tool_secret and hmac.compare_digest(request.headers.get("x-livre-tool-secret", ""), tool_secret)):
        raise HTTPException(status_code=401, detail="Secreto de herramienta inválido")
    body = json.loads(raw_body.decode("utf-8") or "{}")
    parameters = body.get("parameters", {}) or {}
    _, phone, _ = resolve_passenger(body, request.headers)
    phone = re.sub(r"\D", "", phone)
    name = " ".join(str(body.get("name") or parameters.get("name") or "").split())[:160]
    if not phone or not name:
        return {"result": "No pude guardar el nombre. Pedile que lo repita."}
    try:
        _upsert_crm_passenger(name, phone, phone, overwrite=True)
    except Exception as exc:  # noqa: BLE001
        log.error("[ELEVEN NAME] no se pudo guardar: %s", exc)
        return {"result": "No pude guardar el nombre ahora, pero usalo en esta conversación."}
    log.info("[ELEVEN NAME] phone_fp=%s actualizado", _diag_identity(phone))
    return {"result": f"Listo, se llama {_first_name(name)}. Llamalo así de ahora en más."}


@router.post("/passenger-message")
async def elevenlabs_passenger_message(request: Request):
    """Tool de WhatsApp: guarda el mensaje del pasajero en el chat del viaje para el conductor."""
    try:
        raw_body = await request.body()
        signature = request.headers.get("elevenlabs-signature", "")
        tool_secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
        tool_ok = bool(tool_secret) and hmac.compare_digest(
            request.headers.get("x-livre-tool-secret", ""), tool_secret
        )
        sig_ok = bool(ELEVENLABS_WEBHOOK_SECRET) and _verify_elevenlabs_signature(raw_body, signature)
        if not (tool_ok or sig_ok):
            raise HTTPException(status_code=401, detail="Firma de ElevenLabs inválida")
        body = json.loads(raw_body.decode("utf-8"))
        parameters_d = body.get("parameters", {}) or {}
        data_d = body.get("data", {}) or {}
        log.info(
            "[ELEVEN TRACE] stage=passenger_message headers=%s header_caller_fp=%s header_conv_fp=%s payload=%s",
            sorted(k for k in request.headers.keys() if k.startswith("x-livre")),
            _diag_identity(request.headers.get("x-livre-caller", "")),
            _diag_identity(request.headers.get("x-livre-conversation", "")),
            _diag_payload(body, parameters_d, data_d),
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="JSON inválido") from exc

    # Identidad del pasajero enviada por el tool como headers (variables de ElevenLabs).
    # Si la variable no se resolvió, llega con llaves: la ignoramos.
    header_caller = request.headers.get("x-livre-caller", "").strip()
    header_conversation = request.headers.get("x-livre-conversation", "").strip()
    if header_caller and "{{" not in header_caller and not body.get("system__caller_id"):
        body["system__caller_id"] = header_caller
    if header_conversation and "{{" not in header_conversation and not body.get("conversation_id"):
        body["conversation_id"] = header_conversation

    parameters = body.get("parameters", {}) or {}
    data = body.get("data", {}) or {}
    message = str(
        parameters.get("message") or parameters.get("mensaje") or parameters.get("body")
        or body.get("message") or body.get("mensaje") or ""
    ).strip()[:1000]
    if not message:
        return {"result": "¿Qué querés decirle al conductor? Escribilo en un mensaje."}

    whatsapp_user, whatsapp_phone, conversation_id = resolve_passenger(body, request.headers)

    trip = _get_chat_eligible_trip(whatsapp_user, whatsapp_phone)
    if not trip and conversation_id:
        # Respaldo: el viaje quedó ligado a esta conversación de WhatsApp al crearse.
        trip = _get_chat_eligible_trip_by_conversation(conversation_id)
    log.info("[ELEVEN PASSENGER MSG DIAG] conv_fp=%s identity_found=%s trip_found=%s",
             _diag_identity(conversation_id), bool(whatsapp_user or whatsapp_phone), bool(trip))
    if not trip:
        # No afirmar "no hay chofer": puede ser que el viaje exista y solo no se pudo identificar.
        return {"result": "No pude encontrar un viaje con chofer asignado para tu número, así que no le envié el mensaje. Si ya tenés chofer, escribime de nuevo y lo vuelvo a revisar."}

    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO livre_trip_messages
               (trip_id, channel, sender_role, sender_id, body)
               VALUES (%s, 'passenger_chat', 'passenger', NULL, %s)
               RETURNING id, trip_id, channel, sender_role, body, created_at""",
            (trip["id"], message),
        )
        saved = cur.fetchone()
    try:
        from app.memory.structured_ingestion import schedule_conversation_message
        schedule_conversation_message(saved["id"], saved["trip_id"], saved["channel"], saved["sender_role"], saved["body"], saved["created_at"])
    except Exception as exc:
        log.warning("[ELEVEN PASSENGER MSG] indexación no disponible: %s", type(exc).__name__)
    log.info("[ELEVEN PASSENGER MSG] stored trip_id=%s message_id=%s", trip["id"], saved["id"])
    return {"result": "Listo, le mandé tu mensaje al conductor.", "trip_id": trip["id"], "message_id": saved["id"]}


DRIVER_MESSAGE_TEMPLATE_ENV = "ELEVENLABS_WHATSAPP_DRIVER_MESSAGE_TEMPLATE_NAME"


def send_driver_message_to_passenger(trip_id: int, message: str) -> bool:
    """Reenvía al WhatsApp del pasajero un mensaje escrito por el chofer.

    WhatsApp exige plantilla aprobada para mensajes iniciados por el negocio. La plantilla
    se configura con ELEVENLABS_WHATSAPP_DRIVER_MESSAGE_TEMPLATE_NAME y tiene un parámetro
    de texto (el mensaje del chofer). Si no está configurada, el mensaje queda guardado y
    la función no envía nada.
    """
    template_name = os.getenv(DRIVER_MESSAGE_TEMPLATE_ENV, "").strip()
    api_key = os.getenv("ELEVENLABS_API_KEY")
    if demo.enabled():
        api_key, template_name = "demo", "driver_message"
    if not template_name or not api_key:
        log.warning("[DRIVER→PASAJERO] no enviado trip=%s: falta plantilla o API key", trip_id)
        return False
    with get_cursor() as cur:
        cur.execute("SELECT id, whatsapp_user, whatsapp_phone FROM livi_trips WHERE id = %s", (trip_id,))
        trip = cur.fetchone()
    if not trip:
        return False
    recipient = _resolve_recipient(trip)
    if not recipient:
        log.warning("[DRIVER→PASAJERO] no enviado trip=%s: sin destinatario WhatsApp", trip_id)
        return False
    # Los parámetros de plantilla no admiten saltos de línea y tienen largo máximo.
    text = " ".join(str(message or "").split())[:900]
    if not text:
        return False
    payload = {
        "whatsapp_phone_number_id": ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID,
        "whatsapp_user_id": recipient,
        "template_name": template_name,
        "template_language_code": ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
        "template_params": [{"type": "body", "parameters": [{"text": text}]}],
        "agent_id": ELEVENLABS_AGENT_ID,
    }
    response = _wa_post(
        ELEVENLABS_API_URL,
        headers={"xi-api-key": api_key, "Content-Type": "application/json"},
        json=payload,
        timeout=20.0,
    )
    if response.is_error:
        log.error("[DRIVER→PASAJERO] rechazo trip=%s status=%s body=%s", trip_id, response.status_code, response.text[:300])
        return False
    _delete_outbound_conversation((response.json() or {}).get("conversation_id") or "")
    log.info("[DRIVER→PASAJERO] enviado trip=%s", trip_id)
    return True
