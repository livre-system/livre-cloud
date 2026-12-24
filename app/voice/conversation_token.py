"""Token para conectar Livi por WebRTC (audio de llamada real, sin cortes ni desafinado en Android).

Si ElevenLabs no lo da, se devuelve None y la app usa la conexión de siempre (websocket).
"""
import logging
import os

import httpx

log = logging.getLogger(__name__)


def conversation_token(agent_id: str | None) -> str | None:
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key or not agent_id:
        return None
    try:
        response = httpx.get(
            "https://api.elevenlabs.io/v1/convai/conversation/token",
            params={"agent_id": agent_id},
            headers={"xi-api-key": key},
            timeout=10,
        )
        if response.status_code >= 400:
            log.warning("[VOZ WEBRTC] token rechazado status=%s", response.status_code)
            return None
        return response.json().get("token") or None
    except Exception as exc:  # noqa: BLE001
        log.warning("[VOZ WEBRTC] sin token: %s", type(exc).__name__)
        return None
