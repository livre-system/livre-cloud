"""Puente entre la suite real y la demo para usar el MISMO número de WhatsApp y de teléfono.

En la suite real (este código corre allá):
- Con LIVRE_DEMO_ALL=1 todo lo que entra por WhatsApp y teléfono lo atiende la demo (salvo quien tenga
  un viaje real en curso). Sin esa variable:
- Quien dice la palabra "demo" al empezar el chat o la llamada queda anotado TESTER_HOURS horas y lo
  atiende la demo. LIVRE_DEMO_TESTERS agrega teléfonos fijos, separados por coma.
- Cuando escribe o llama uno de esos teléfonos, sus herramientas las atiende el servidor de la demo.
- Para cualquier otra persona nada cambia. Un teléfono de prueba nunca cae en la suite real:
  si la demo no responde, se le avisa.
- La demo pide desde acá sus avisos de WhatsApp, y sólo salen hacia los teléfonos de prueba.

En la demo: los pedidos que llegan por el puente traen la identidad ya resuelta.
Las dos partes comparten LIVRE_DEMO_RELAY_SECRET.
"""
import asyncio
import hmac
import json
import logging
import os
import re
import time
from collections import OrderedDict

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from app import demo
from app.core.database import get_cursor

log = logging.getLogger("uvicorn.error")
router = APIRouter(prefix="/internal/demo", tags=["demo-bridge"])

# Sólo las herramientas del agente que atiende WhatsApp y llamadas.
PATHS = {"/elevenlabs/" + name for name in (
    "initiation", "conversation-init", "quote", "trip", "status", "cancel", "payment-link",
    "passenger-trip-check", "passenger-name", "passenger-message", "passenger-add-stop",
)}
OFFLINE = "La demostración no está disponible en este momento. Probá de nuevo en unos minutos."
TESTER_HOURS = 3
DEMO_WORD = re.compile(r"\bdemo(straci[oó]n)?\b", re.IGNORECASE)
_verdicts: OrderedDict[tuple, str] = OrderedDict()  # (conversación, anotados) -> teléfono de prueba, o "" si no es
_registered: tuple[float, frozenset] = (0.0, frozenset())


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _same(given: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


def _registered_testers() -> frozenset:
    """Anotados en la página de la demo. Se relee cada 20 s; si la base falla, vale lo último leído."""
    global _registered
    if time.monotonic() - _registered[0] < 20 and _registered[0]:
        return _registered[1]
    try:
        with get_cursor() as cur:
            cur.execute("SELECT phone FROM livre_demo_testers WHERE expires_at > NOW()")
            phones = frozenset(row["phone"] for row in cur.fetchall())
    except Exception as exc:  # noqa: BLE001
        log.warning("[PUENTE DEMO] no se pudo leer la lista: %s", type(exc).__name__)
        phones = _registered[1]
    _registered = (time.monotonic(), phones)
    return phones


def testers() -> frozenset:
    numbers = (_digits(item) for item in os.getenv("LIVRE_DEMO_TESTERS", "").split(","))
    return frozenset(number[-10:] for number in numbers if len(number) >= 10) | _registered_testers()


def _secret() -> str:
    return os.getenv("LIVRE_DEMO_RELAY_SECRET", "").strip()


def _demo_url() -> str:
    return os.getenv("LIVRE_DEMO_URL", "").strip().rstrip("/")


def _configured() -> bool:
    return bool(not demo.enabled() and _secret() and _demo_url())


def active() -> bool:
    return _configured() and bool(testers())


def is_tester(*values) -> bool:
    known = testers()
    return any(len(_digits(value)) >= 10 and _digits(value)[-10:] in known for value in values)


def _said_demo(conversation_id: str) -> bool | None:
    """True si la persona dijo "demo" en esta conversación; None si todavía no se pudo saber."""
    api_key = os.getenv("ELEVENLABS_API_KEY", "")
    if not api_key or not conversation_id.startswith("conv_"):
        return None
    try:
        response = httpx.get(f"https://api.elevenlabs.io/v1/convai/conversations/{conversation_id}",
                             headers={"xi-api-key": api_key}, timeout=5)
        response.raise_for_status()
        said = [str(turn.get("message") or "") for turn in response.json().get("transcript") or [] if turn.get("role") == "user"]
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        log.warning("[PUENTE DEMO] no se pudo leer la conversación: %s", type(exc).__name__)
        return None
    return any(DEMO_WORD.search(message) for message in said) if any(said) else None


def _add_tester(phone: str) -> bool:
    """Anota el teléfono, salvo que tenga un viaje real en curso."""
    global _registered
    from app.voice.elevenlabs_trip import _get_open_trip_for_passenger
    phone = _digits(phone)[-10:]
    if len(phone) != 10 or _get_open_trip_for_passenger(phone, phone):
        return False
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO livre_demo_testers (phone, expires_at) VALUES (%s, NOW() + make_interval(hours => %s))
               ON CONFLICT (phone) DO UPDATE SET expires_at = EXCLUDED.expires_at""", (phone, TESTER_HOURS))
    _registered = (0.0, _registered[1])
    log.info("[PUENTE DEMO] teléfono anotado por %s horas", TESTER_HOURS)
    return True


def _tester_phone(body: dict, headers, path: str) -> str:
    """Teléfono de prueba que originó el pedido, o vacío. Usa la misma identificación que la suite real."""
    from app.voice.elevenlabs_trip import _conversation_id_from, _is_business_id, resolve_passenger

    conversation_id = _conversation_id_from(body, headers)
    key = (conversation_id, testers())
    if conversation_id and key in _verdicts:
        return _verdicts[key]
    if path.endswith(("/initiation", "/conversation-init")):
        nodes = (body, body.get("parameters") or {}, body.get("data") or {})
        values = [node.get(key) for node in nodes for key in ("caller_id", "system__caller_id", "whatsapp_user")]
        if any(_is_business_id(value) for value in values):
            values += [node.get("called_number") for node in nodes]
        candidates = [value for value in values if value and not _is_business_id(value)]
    else:
        caller = str((headers or {}).get("x-livre-caller") or "")
        if caller and "{{" not in caller and not body.get("system__caller_id"):
            body = {**body, "system__caller_id": caller}
        user, phone, _ = resolve_passenger(body, headers)
        candidates = [phone, user]
    found = next((_digits(value) for value in candidates if is_tester(value)), "")
    known = True
    everyone = os.getenv("LIVRE_DEMO_ALL", "").strip() == "1"
    if not found and (everyone or not path.endswith(("/initiation", "/conversation-init"))):
        # Sólo chats y llamadas (conv_): los pedidos hechos desde el panel o las apps no se tocan.
        phone = next((_digits(value) for value in candidates if len(_digits(value)) >= 10), "")
        said = None
        if phone:
            said = (True if conversation_id.startswith("conv_") else None) if everyone else _said_demo(conversation_id)
        known = said is not None
        if said and _add_tester(phone):
            found, key = phone, (conversation_id, testers())
    if conversation_id and candidates and known:
        _verdicts[key] = found
        while len(_verdicts) > 2000:
            _verdicts.popitem(last=False)
    return found


async def divert(request: Request) -> Response | None:
    """Respuesta de la demo si quien escribe es un teléfono de prueba; None para todos los demás."""
    if request.method != "POST" or request.url.path not in PATHS or not _configured():
        return None
    try:
        body = json.loads((await request.body()).decode("utf-8") or "{}")
        phone = await asyncio.to_thread(_tester_phone, body, request.headers, request.url.path)
    except Exception as exc:  # noqa: BLE001  ante la duda, atiende la suite real como siempre
        log.warning("[PUENTE DEMO] no se pudo revisar: %s", type(exc).__name__)
        return None
    if not phone:
        return None
    from app.voice.elevenlabs_trip import _conversation_id_from
    headers = {
        "Content-Type": "application/json", "x-livre-demo-relay": _secret(), "x-livre-demo-phone": phone,
        "x-livre-demo-conversation": _conversation_id_from(body, request.headers),
    }
    # La herramienta sólo se da por auténtica en la demo si también lo era acá.
    own = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    if _same(request.headers.get("x-livre-tool-secret", ""), own):
        headers["x-livre-demo-tool"] = "1"
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.post(_demo_url() + request.url.path, json=body, headers=headers)
        if response.status_code >= 500:
            raise httpx.HTTPError(f"status {response.status_code}")
        log.info("[PUENTE DEMO] %s status=%s", request.url.path, response.status_code)
        return Response(response.content, response.status_code, media_type="application/json")
    except httpx.HTTPError as exc:
        log.warning("[PUENTE DEMO] demo sin respuesta: %s", type(exc).__name__)
        if request.url.path.endswith(("/initiation", "/conversation-init")):
            return JSONResponse({"type": "conversation_initiation_client_data", "dynamic_variables": {
                "passenger_id": phone, "livre_whatsapp_user": phone, "livre_whatsapp_phone": f"+{phone}", "livre_passenger_name": "",
                "livre_conversation_id": "", "livre_open_trip_id": "", "livre_open_trip_status": ""}})
        return JSONResponse({"success": False, "result": OFFLINE})


async def receive(request: Request) -> None:
    """En la demo: acepta la identidad que manda la suite real y la guarda para esa conversación."""
    secret = _secret()
    if not demo.enabled() or not _same(request.headers.get("x-livre-demo-relay", ""), secret):
        return
    from app.voice.elevenlabs_trip import _save_conversation_identity
    phone = _digits(request.headers.get("x-livre-demo-phone"))
    conversation_id = request.headers.get("x-livre-demo-conversation", "")
    if phone and conversation_id:
        await asyncio.to_thread(_save_conversation_identity, conversation_id, phone, f"+{phone}")
    raw = [(key, value) for key, value in request.scope["headers"] if key not in {b"x-livre-tool-secret", b"x-livre-caller", b"x-livre-conversation"}]
    raw.append((b"x-livre-caller", f"+{phone}".encode()))
    if conversation_id:
        raw.append((b"x-livre-conversation", conversation_id.encode()))
    if request.headers.get("x-livre-demo-tool") == "1":
        raw.append((b"x-livre-tool-secret", os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "").encode()))
    request.scope["headers"] = raw


# ── Avisos de WhatsApp de la demo ────────────────────────────────────────────

TEMPLATES = {
    "tracking": ("ELEVENLABS_WHATSAPP_TRACKING_TEMPLATE_NAME", "tracking_link"),
    "arrival": ("ELEVENLABS_WHATSAPP_ADMIN_NOTICE_TEMPLATE_NAME", "livre_admin_notice"),
    "rejection": ("ELEVENLABS_WHATSAPP_REJECTION_TEMPLATE_NAME", ""),
    "driver_message": ("ELEVENLABS_WHATSAPP_DRIVER_MESSAGE_TEMPLATE_NAME", ""),
}


def relay_whatsapp(kind: str, recipient: str, params: list) -> httpx.Response:
    """En la demo: le pide a la suite real que mande el aviso desde el número compartido."""
    base = os.getenv("LIVRE_DEMO_MAIN_URL", "").strip().rstrip("/")
    if not base or not _secret():
        raise RuntimeError("Demo: avisos de WhatsApp sin configurar")
    return httpx.post(f"{base}/internal/demo/whatsapp", headers={"x-livre-demo-relay": _secret()},
                      json={"kind": kind, "recipient": recipient, "template_params": params}, timeout=30)


@router.post("/whatsapp")
def send_demo_whatsapp(payload: dict, x_livre_demo_relay: str = Header(default="")):
    if not active() or not _same(x_livre_demo_relay, _secret()):
        raise HTTPException(status_code=404, detail="Not Found")
    recipient = str(payload.get("recipient") or "")
    if not is_tester(recipient):
        raise HTTPException(status_code=403, detail="El teléfono no está anotado para la demo")
    env, default = TEMPLATES.get(str(payload.get("kind")), ("", ""))
    template = os.getenv(env, default).strip() if env else ""
    if not template:
        raise HTTPException(status_code=422, detail="Aviso sin plantilla")
    from app.voice import elevenlabs_trip as et
    response = et._wa_post(
        et.ELEVENLABS_API_URL,
        headers={"xi-api-key": os.getenv("ELEVENLABS_API_KEY", ""), "Content-Type": "application/json"},
        json={
            "whatsapp_phone_number_id": et.ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID, "whatsapp_user_id": recipient,
            "template_name": template, "template_language_code": et.ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
            "template_params": payload.get("template_params") or [], "agent_id": et.ELEVENLABS_AGENT_ID,
        },
        timeout=20.0,
    )
    if response.is_error:
        raise HTTPException(status_code=502, detail="WhatsApp no aceptó el aviso")
    conversation_id = (response.json() or {}).get("conversation_id") or ""
    if payload.get("kind") in {"arrival", "driver_message"}:
        et._delete_outbound_conversation(conversation_id)
    return {"conversation_id": conversation_id}
