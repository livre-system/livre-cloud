"""Deja a Livi con su voz y motor de siempre en los agentes de voz de la suite.

Aplica a los agentes de voz de la suite (conductor, pasajeros y centro de control) el
modelo eleven_flash_v2_5 y la voz de la demo. Deja en el log la configuración de antes
para poder volver atrás. El agente de WhatsApp es solo texto y no se toca.
"""
import os

import httpx

# La voz de siempre de Livi (la que eligió el dueño).
DEMO_VOICE = os.getenv("LIVI_VOICE_ID", "4wDRKlxcHNOFO5kBvE81").strip()
BACKUP_VOICE = "4wDRKlxcHNOFO5kBvE81"
DEMO_TTS = {"model_id": "eleven_v4_turbo", "speed": 1.0}


def _agents() -> dict[str, str]:
    driver = os.getenv("ELEVENLABS_DRIVER_AGENT_ID", os.getenv("ELEVENLABS_AGENT_ID", "agent_3701m0dfvnmmemptqcm2jym9wdvv")).strip()
    found = {
        "conductor": driver,
        "pasajeros": os.getenv("PASSENGER_VOICE_AGENT_ID", "").strip(),
        "centro": os.getenv("ELEVENLABS_DASHBOARD_AGENT_ID", "").strip(),
    }
    whatsapp = os.getenv("ELEVENLABS_AGENT_ID", "").strip()
    return {k: v for k, v in found.items() if v and v != whatsapp}


def apply_demo_voice(httpx_client=httpx) -> None:
    if os.getenv("LIVI_DEMO_VOICE", "1") != "1":
        return
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key:
        return
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    done = set()
    for label, agent in _agents().items():
        if agent in done:
            continue
        done.add(agent)
        url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
        try:
            current = httpx_client.get(url, headers=headers, timeout=15)
            if current.status_code >= 400:
                print(f">>> [VOZ DEMO] {label} GET {current.status_code}", flush=True)
                continue
            tts = (current.json().get("conversation_config") or {}).get("tts") or {}
            before = {k: tts.get(k) for k in ("model_id", "voice_id", "optimize_streaming_latency", "speed", "stability", "similarity_boost")}
            if tts.get("model_id") == DEMO_TTS["model_id"] and tts.get("voice_id") in {DEMO_VOICE, BACKUP_VOICE} and tts.get("speed") == DEMO_TTS["speed"]:
                print(f">>> [VOZ DEMO] {label} ya estaba aplicada", flush=True)
                continue
            print(f">>> [VOZ DEMO] {label} antes={before}", flush=True)
            for voice in (DEMO_VOICE, BACKUP_VOICE, None):
                body_tts = dict(DEMO_TTS)
                if voice:
                    body_tts["voice_id"] = voice
                resp = httpx_client.patch(url, headers=headers, json={"conversation_config": {"tts": body_tts}}, timeout=20)
                print(f">>> [VOZ DEMO] {label} voz={voice or 'la de siempre'} PATCH {resp.status_code} {'' if resp.status_code < 400 else resp.text[:200]}", flush=True)
                if resp.status_code < 400:
                    break
        except Exception as exc:  # noqa: BLE001
            print(f">>> [VOZ DEMO] {label} error: {type(exc).__name__}", flush=True)
