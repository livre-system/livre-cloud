"""Saludo corto de Livi en la app de conductor.

Al iniciar, deja el primer mensaje del agente de conductor en
«Hola {{driver_first_name}}, ¿qué problema estás teniendo?» y agrega al
principio del prompt (una sola vez, idempotente) las reglas de inicio:
saludar, preguntar y esperar, sin leer datos del viaje de entrada.
"""
import os
import httpx

FIRST_MESSAGE = "Hola {{driver_first_name}}, ¿qué problema estás teniendo?"
MARKER = "[LIVRE-DRIVER-START]"
END_MARKER = "[/LIVRE-DRIVER-START]"
# Misma voz que Livi de pasajeros (anda fluida). El modelo "flash" con la latencia
# al máximo y velocidad 1,15 hacía que Livi se trabara al empezar a hablar.
TTS = {"model_id": "eleven_v4_turbo", "optimize_streaming_latency": 3, "speed": 1.0}
RULES = f"""{MARKER}
Hablás con un conductor de Livre que se llama {{{{driver_first_name}}}}. Llamalo solo por ese nombre.
- Tu primer mensaje es solo el saludo y la pregunta. Después ESPERÁ a que el conductor diga qué le pasa.
- No leas el estado del viaje, la tarifa, la ubicación ni las notificaciones si el conductor no lo pide o si no hace falta para su problema.
- Respondé corto: una o dos frases por vez, en español rioplatense. Nada de listas largas ni de repetir lo que ya dijiste.
- Si pregunta por el pasajero, para quién es el viaje, la dirección, la tarifa o cualquier dato del viaje, llamá SIEMPRE a get_current_trip y respondé con lo que devuelve, no con lo que recordás.
- El pasajero es quien espera el auto (passenger_first_name). Si requested_by_first_name tiene un nombre, esa otra persona pidió el viaje y el teléfono es de ella: aclaralo solo si pregunta por el teléfono o quién lo pidió.
- Podés mandarle mensajes al pasajero, pasar el viaje a otro conductor (reassign_trip, pidiendo motivo y confirmación) y resolver un problema durante el viaje (handle_in_progress_incident).
- Si no entendiste, pedí que lo repita en pocas palabras.
{END_MARKER}"""


def _log_voice_config(name: str, data: dict) -> None:
    """Deja en el log la configuración de voz (sin datos sensibles) para comparar agentes."""
    conv = data.get("conversation_config") or {}
    tts = conv.get("tts") or {}
    keep = {k: tts.get(k) for k in ("model_id", "optimize_streaming_latency", "stability", "speed", "similarity_boost", "agent_output_audio_format", "text_normalisation_type")}
    asr = conv.get("asr") or {}
    turn = conv.get("turn") or {}
    extra = {"asr_format": asr.get("user_input_audio_format"), "turn_timeout": turn.get("turn_timeout"), "turn_eagerness": turn.get("turn_eagerness")}
    print(f">>> [VOICE CONFIG] {name} {keep} {extra}", flush=True)


def patch_driver_agent() -> None:
    key = os.getenv("ELEVENLABS_API_KEY")
    # Mismo agente que usa /driver/handie/.../voice-token.
    agent = os.getenv("ELEVENLABS_DRIVER_AGENT_ID", os.getenv("ELEVENLABS_AGENT_ID", "agent_3701m0dfvnmmemptqcm2jym9wdvv"))
    others = {os.getenv("ELEVENLABS_AGENT_ID"), os.getenv("ELEVENLABS_DASHBOARD_AGENT_ID")}
    if not key or not agent or agent in others:
        # Nunca tocar el agente de WhatsApp ni el del dashboard.
        print(">>> [DRIVER PROMPT] omitido: el agente de conductor no es propio", flush=True)
        return
    url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    try:
        current = httpx.get(url, headers=headers, timeout=15)
        if current.status_code >= 400:
            print(f">>> [DRIVER PROMPT] GET {current.status_code}", flush=True)
            return
        _log_voice_config("conductor", current.json())
        agent_cfg = current.json()["conversation_config"]["agent"]
        text = (agent_cfg.get("prompt") or {}).get("prompt") or ""
        if MARKER in text:
            start = text.index(MARKER)
            end = text.index(END_MARKER, start) + len(END_MARKER) if END_MARKER in text[start:] else start + len(MARKER)
            text = (text[:start] + text[end:]).strip()
        new_text = RULES + "\n\n" + text
        tts_now = current.json()["conversation_config"].get("tts") or {}
        tts_ok = all(tts_now.get(k) == v for k, v in TTS.items())
        if new_text == (agent_cfg.get("prompt") or {}).get("prompt") and agent_cfg.get("first_message") == FIRST_MESSAGE and tts_ok:
            print(">>> [DRIVER PROMPT] ya estaba aplicado", flush=True)
            return
        body = {"conversation_config": {"agent": {"first_message": FIRST_MESSAGE, "prompt": {"prompt": new_text}}, "tts": TTS}}
        resp = httpx.patch(url, headers=headers, json=body, timeout=20)
        detail = "" if resp.status_code < 400 else " " + resp.text[:300]
        print(f">>> [DRIVER PROMPT] PATCH {resp.status_code}{detail}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DRIVER PROMPT] error: {type(exc).__name__}", flush=True)
