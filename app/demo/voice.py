"""Voz de Livi en la demo: agentes propios (copias), sin ninguna clave de ElevenLabs en el servidor.

Los agentes de la demo son públicos, igual que los reales, así que alcanza con su identificador.
Al no haber clave, este servidor no puede leer ni cambiar los agentes de la suite real.
"""
import logging
import os
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException

log = logging.getLogger(__name__)
TOKEN_URL = "https://api.elevenlabs.io/v1/convai/conversation/token"


def voice_session(kind: str) -> dict:
    """kind: PASSENGER, DASHBOARD o DRIVER."""
    agent = os.getenv(f"LIVRE_DEMO_VOICE_{kind}", "").strip()
    if not agent:
        raise HTTPException(status_code=503, detail="Livi no está disponible en este momento")
    query = urlencode({"agent_id": agent})
    token = None
    try:
        response = httpx.get(f"{TOKEN_URL}?{query}", timeout=10)
        token = response.json().get("token") if response.status_code < 400 else None
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("[VOZ DEMO] sin token: %s", type(exc).__name__)
    return {"signed_url": f"wss://api.elevenlabs.io/v1/convai/conversation?{query}", "conversation_token": token}
