"""Modelo que razona en cada agente de voz de Livi. Se aplica al iniciar el servidor.

El de WhatsApp está en whatsapp_prompt.py. ElevenLabs cobra el modelo por minuto: no usa la clave de OpenAI.
Antes de cambiarlo, simular conversaciones completas: modelos parecidos se saltean pasos.
"""
import os

import httpx

VOICE_LLM = "gpt-6-luna"
REASONING = "low"


def apply_voice_models(httpx_client=httpx) -> None:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    whatsapp = os.getenv("ELEVENLABS_AGENT_ID", "").strip()
    for label, env in (("PASAJEROS", "PASSENGER_VOICE_AGENT_ID"), ("CONDUCTOR", "ELEVENLABS_DRIVER_AGENT_ID"), ("PANEL", "ELEVENLABS_DASHBOARD_AGENT_ID")):
        agent = os.getenv(env, "").strip()
        if not key or not agent or agent == whatsapp:
            print(f">>> [MODELO {label}] omitido: sin agente propio", flush=True)
            continue
        url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
        headers = {"xi-api-key": key, "Content-Type": "application/json"}
        try:
            current = httpx_client.get(url, headers=headers, timeout=15)
            if current.status_code >= 400:
                print(f">>> [MODELO {label}] GET {current.status_code}", flush=True)
                continue
            prompt = current.json()["conversation_config"]["agent"].get("prompt") or {}
            before = prompt.get("llm")
            if before == VOICE_LLM and prompt.get("reasoning_effort") == REASONING:
                print(f">>> [MODELO {label}] ya estaba aplicado", flush=True)
                continue
            body = {"conversation_config": {"agent": {"prompt": {"llm": VOICE_LLM, "reasoning_effort": REASONING}}}}
            resp = httpx_client.patch(url, headers=headers, json=body, timeout=20)
            print(f">>> [MODELO {label}] {before} -> {VOICE_LLM} PATCH {resp.status_code}{'' if resp.status_code < 400 else ' ' + resp.text[:300]}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f">>> [MODELO {label}] error: {type(exc).__name__}", flush=True)
