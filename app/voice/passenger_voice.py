"""Livi para pasajeros (voz en la app web).

- GET  /passenger/voice/session  -> URL firmada para abrir la conversación (con o sin cuenta; sin cuenta, limitado por IP).
- POST /passenger/voice/agent    -> crea el agente de voz de pasajeros en ElevenLabs (admin).

Las herramientas (cotizar, pedir, estado, cancelar) se ejecutan en el navegador del pasajero,
usando los mismos endpoints y reglas que la pantalla, así no hay un segundo camino para pedir viajes.
"""
import hmac
import logging
import os
import time

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request

from app import demo
from app.voice.agent_models import VOICE_LLM
from app.core.names import first_name
from app.core.jwt import optional_auth
from app.voice import openai_live

log = logging.getLogger(__name__)
router = APIRouter(prefix="/passenger/voice", tags=["passenger-voice"])

ELEVEN_BASE = "https://api.elevenlabs.io/v1/convai"

PROMPT = """Sos Livi, la asistente de voz de Livre (Viaja Livre) en Bahía Blanca. Hablás en español rioplatense, claro y breve.
Ayudás al pasajero a pedir un viaje solo con la voz.

Reglas obligatorias:
1. Para pedir un viaje necesitás origen y destino (dirección con número y ciudad).
2. Primero llamá a get_quote con origen y destino. Leé en voz alta las opciones y los precios que devuelve.
3. Antes de pedir, confirmá en voz alta las dos direcciones y el servicio elegido, y esperá un "sí" explícito del pasajero.
4. Solo después de ese "sí", llamá a confirm_trip con los mismos datos y el service_type_id de la cotización.
5. Si el servicio es Livre Ahorro, avisale que el pago se hace con el botón que aparece en la pantalla.
6. Para saber cómo va el viaje, llamá a trip_status. Para cancelar, confirmá primero y después llamá a cancel_trip.
7. Nunca inventes precios, conductores ni tiempos: usá solo lo que devuelven las herramientas.
8. Si una herramienta falla, decíselo al pasajero con el mensaje que te devuelve, sin inventar.
9. Para el saldo usá get_wallet_balance; para el historial, get_trip_history (resumilo, no leas todo).
10. Para escribirle al conductor usá send_driver_message con el texto que dicte el pasajero; confirmá antes de enviar.
11. Para cambiar el modo oscuro o claro usá set_theme; para el texto grande usá set_large_text. Podés hacerlo directo cuando el pasajero lo pide.
12. Para lugares guardados usá list_places, add_place y remove_place. Para cupones, list_coupons y redeem_coupon.
13. Para los avisos usá set_notifications.
14. Para cerrar sesión (log_out) confirmá antes con el pasajero.
15. Para cargar saldo o pagar con tarjeta no alcanza con la voz: decile al pasajero que lo haga en la pantalla de Billetera."""

TOOLS = [
    {
        "type": "client",
        "name": "get_quote",
        "description": "Cotiza un viaje con origen y destino. Devuelve las opciones de servicio y el precio.",
        "expects_response": True,
        "parameters": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "Dirección de salida con número y ciudad"},
                "destination": {"type": "string", "description": "Dirección de destino con número y ciudad"},
            },
            "required": ["origin", "destination"],
        },
    },
    {
        "type": "client",
        "name": "confirm_trip",
        "description": "Pide el viaje cotizado. Usar solo después de que el pasajero confirmó en voz alta.",
        "expects_response": True,
        "parameters": {
            "type": "object",
            "properties": {
                "origin": {"type": "string", "description": "Dirección de salida confirmada por el pasajero"},
                "destination": {"type": "string", "description": "Dirección de destino confirmada por el pasajero"},
                "service_type_id": {"type": "string", "description": "service_type_id de la opción elegida"},
            },
            "required": ["origin", "destination", "service_type_id"],
        },
    },
    {
        "type": "client",
        "name": "trip_status",
        "description": "Devuelve el estado actual del viaje del pasajero.",
        "expects_response": True,
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "client",
        "name": "cancel_trip",
        "description": "Cancela el viaje actual. Usar solo después de que el pasajero confirmó.",
        "expects_response": True,
        "parameters": {
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "Motivo informado por el pasajero"}},
            "required": ["reason"],
        },
    },
    {
        "type": "client",
        "name": "get_wallet_balance",
        "description": "Devuelve el saldo de la billetera del pasajero.",
        "expects_response": True,
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "client",
        "name": "get_trip_history",
        "description": "Devuelve los últimos viajes del pasajero con origen, destino, estado y precio.",
        "expects_response": True,
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "client",
        "name": "send_driver_message",
        "description": "Envía un mensaje de texto al conductor del viaje actual.",
        "expects_response": True,
        "parameters": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Texto del mensaje tal como lo dictó el pasajero"}},
            "required": ["text"],
        },
    },
    {
        "type": "client",
        "name": "set_theme",
        "description": "Cambia la app entre modo oscuro y modo claro.",
        "expects_response": True,
        "parameters": {
            "type": "object",
            "properties": {"mode": {"type": "string", "description": "dark para oscuro, light para claro"}},
            "required": ["mode"],
        },
    },
    {
        "type": "client",
        "name": "set_large_text",
        "description": "Activa o desactiva el texto grande.",
        "expects_response": True,
        "parameters": {
            "type": "object",
            "properties": {"enabled": {"type": "boolean", "description": "true para texto grande, false para normal"}},
            "required": ["enabled"],
        },
    },
    {"type": "client", "name": "list_places", "description": "Lista los lugares guardados (casa, trabajo, etc.).", "expects_response": True, "parameters": {"type": "object", "properties": {}}},
    {"type": "client", "name": "add_place", "description": "Guarda un lugar con nombre y dirección.", "expects_response": True, "parameters": {"type": "object", "properties": {"label": {"type": "string", "description": "Nombre del lugar, por ejemplo Casa"}, "address": {"type": "string", "description": "Dirección con número y ciudad"}}, "required": ["label", "address"]}},
    {"type": "client", "name": "remove_place", "description": "Quita un lugar guardado por su nombre.", "expects_response": True, "parameters": {"type": "object", "properties": {"label": {"type": "string", "description": "Nombre del lugar a quitar"}}, "required": ["label"]}},
    {"type": "client", "name": "list_coupons", "description": "Lista las promociones disponibles y los cupones canjeados.", "expects_response": True, "parameters": {"type": "object", "properties": {}}},
    {"type": "client", "name": "redeem_coupon", "description": "Canjea un código de cupón.", "expects_response": True, "parameters": {"type": "object", "properties": {"code": {"type": "string", "description": "Código del cupón"}}, "required": ["code"]}},
    {"type": "client", "name": "set_notifications", "description": "Activa o desactiva los avisos.", "expects_response": True, "parameters": {"type": "object", "properties": {"enabled": {"type": "boolean", "description": "true para activar, false para desactivar"}}, "required": ["enabled"]}},
    {"type": "client", "name": "log_out", "description": "Cierra la sesión del pasajero. Usar solo después de que confirmó.", "expects_response": True, "parameters": {"type": "object", "properties": {}}},
]


def _api_key() -> str:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not key:
        raise HTTPException(status_code=503, detail="Livi no está disponible en este momento")
    return key


# Sin cuenta: cada conexión gasta ElevenLabs, así que se limita por IP.
_ANON_WINDOW_SECONDS = 3600
# La app abre a Livi sola al entrar, y varios celulares pueden salir por la misma conexión.
_ANON_MAX_SESSIONS = 40
_anon_sessions: dict[str, list[float]] = {}


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


def _check_anon_limit(ip: str) -> None:
    now = time.time()
    recent = [t for t in _anon_sessions.get(ip, []) if now - t < _ANON_WINDOW_SECONDS]
    if len(recent) >= _ANON_MAX_SESSIONS:
        _anon_sessions[ip] = recent
        raise HTTPException(status_code=429, detail="Hablaste mucho con Livi. Probá de nuevo en un rato.")
    recent.append(now)
    _anon_sessions[ip] = recent
    if len(_anon_sessions) > 5000:
        for key in [k for k, v in _anon_sessions.items() if not v or now - v[-1] >= _ANON_WINDOW_SECONDS]:
            _anon_sessions.pop(key, None)


def _signed_session() -> dict:
    agent_id = os.getenv("PASSENGER_VOICE_AGENT_ID", "").strip()
    if not agent_id:
        raise HTTPException(status_code=503, detail="Livi no está disponible en este momento")
    try:
        response = httpx.get(
            f"{ELEVEN_BASE}/conversation/get_signed_url",
            params={"agent_id": agent_id},
            headers={"xi-api-key": _api_key()},
            timeout=15,
        )
    except httpx.HTTPError as exc:
        log.error("[PASSENGER VOICE] no se pudo pedir la URL firmada: %s", exc)
        raise HTTPException(status_code=502, detail="No pudimos conectar con Livi, probá de nuevo")
    if response.status_code != 200:
        log.error("[PASSENGER VOICE] ElevenLabs respondió %s", response.status_code)
        raise HTTPException(status_code=502, detail="No pudimos conectar con Livi, probá de nuevo")
    from app.voice.conversation_token import conversation_token
    return {"signed_url": response.json().get("signed_url"), "conversation_token": conversation_token(agent_id)}


@router.get("/session")
def passenger_voice_session(request: Request, name: str | None = None, user: dict | None = Depends(optional_auth)):
    if not user:
        _check_anon_limit(_client_ip(request))
    if demo.enabled():
        from app.demo.voice import voice_session
        session = voice_session("PASSENGER")
    else:
        session = _signed_session()
    return {
        **session,
        "dynamic_variables": {
            "passenger_name": (first_name((user or {}).get("name")) or first_name((name or "")[:40]) or "Pasajero"),
            # La app los reemplaza con el viaje real; estos valores evitan que falten.
            "saludo": "Hola, soy Livi. ¿A dónde querés ir? Decime el origen y el destino.",
            "viaje_actual": "sin viaje abierto",
        },
    }


@router.post("/live")
def passenger_voice_live(payload: openai_live.LiveOffer, request: Request, name: str | None = None,
                         user: dict | None = Depends(optional_auth)):
    """Voz con OpenAI. Si está apagada o falla, la app usa /session."""
    openai_live.ensure_enabled()
    ip = _client_ip(request)
    if not user:
        _check_anon_limit(ip)
    first = first_name((user or {}).get("name")) or first_name((name or "")[:40]) or "Pasajero"
    session, greeting = openai_live.passenger_session(first, str((user or {}).get("id") or ip), payload.viaje_actual, payload.saludo)
    return openai_live.open_session("pasajeros", session, greeting, payload.sdp)


@router.post("/agent")
def create_passenger_voice_agent(x_admin_token: str | None = Header(default=None)):
    expected = os.getenv("ADMIN_DB_TOKEN", "")
    if not expected or not hmac.compare_digest(x_admin_token or "", expected):
        raise HTTPException(status_code=403, detail="Token inválido")
    voice_id = os.getenv("ELEVENLABS_VOICE_ID", "").strip()
    body = {
        "name": "Livi Pasajeros (Livre)",
        "conversation_config": {
            "agent": {
                "first_message": "Hola, soy Livi. ¿A dónde querés ir? Decime el origen y el destino.",
                "language": "es",
                "prompt": {
                    "prompt": PROMPT,
                    "llm": VOICE_LLM,
                    "temperature": 0.3,
                    "tools": TOOLS,
                },
            },
            "tts": {"voice_id": voice_id} if voice_id else {},
        },
    }
    try:
        response = httpx.post(
            f"{ELEVEN_BASE}/agents/create",
            json=body,
            headers={"xi-api-key": _api_key(), "Content-Type": "application/json"},
            timeout=30,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"ElevenLabs no respondió: {exc}")
    if response.status_code >= 300:
        raise HTTPException(status_code=502, detail=f"ElevenLabs rechazó el agente: {response.text[:300]}")
    return {"agent_id": response.json().get("agent_id")}


@router.post("/agent/update")
def update_passenger_voice_agent(x_admin_token: str | None = Header(default=None)):
    """Aplica el prompt y las herramientas actuales al agente de pasajeros ya creado."""
    expected = os.getenv("ADMIN_DB_TOKEN", "")
    if not expected or not hmac.compare_digest(x_admin_token or "", expected):
        raise HTTPException(status_code=403, detail="Token inválido")
    agent_id = os.getenv("PASSENGER_VOICE_AGENT_ID", "").strip()
    if not agent_id:
        raise HTTPException(status_code=409, detail="Todavía no hay agente configurado")
    body = {"conversation_config": {"agent": {"prompt": {"prompt": PROMPT, "tools": TOOLS}}}}
    try:
        response = httpx.patch(
            f"{ELEVEN_BASE}/agents/{agent_id}",
            json=body,
            headers={"xi-api-key": _api_key(), "Content-Type": "application/json"},
            timeout=30,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"ElevenLabs no respondió: {exc}")
    if response.status_code >= 300:
        raise HTTPException(status_code=502, detail=f"ElevenLabs rechazó la actualización: {response.text[:300]}")
    return {"agent_id": agent_id, "updated": True, "tools": [t["name"] for t in TOOLS]}
