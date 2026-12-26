"""Guion único de Livi en WhatsApp.

whatsapp_prompt.txt es TODO el prompt del agente. Al iniciar, el servidor lo deja igual en
ElevenLabs. No se agregan bloques encima: las reglas sumadas de a parches se contradecían
entre sí y cada arreglo rompía otra cosa. Para cambiar algo, se edita ese archivo.
"""
import os
from pathlib import Path

import httpx

PROMPT = (Path(__file__).with_name("whatsapp_prompt.txt")).read_text(encoding="utf-8").strip()
# Baja para que ante el mismo mensaje responda siempre igual.
TEMPERATURE = 0.1
# Elegido con pedidos simulados: gpt-4.1-mini registraba sin confirmar.
SETTINGS = {"prompt": PROMPT, "temperature": TEMPERATURE, "llm": "gpt-6-luna", "reasoning_effort": "low"}


def apply_whatsapp_prompt(httpx_client=httpx) -> None:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    agent = os.getenv("ELEVENLABS_AGENT_ID", "").strip()
    if not key or not agent:
        print(">>> [WA GUION] omitido: falta configuración", flush=True)
        return
    url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    try:
        current = httpx_client.get(url, headers=headers, timeout=15)
        if current.status_code >= 400:
            print(f">>> [WA GUION] GET {current.status_code}", flush=True)
            return
        prompt = current.json()["conversation_config"]["agent"].get("prompt") or {}
        if all(prompt.get(k) == v for k, v in SETTINGS.items()):
            print(">>> [WA GUION] ya estaba aplicado", flush=True)
            return
        body = {"conversation_config": {"agent": {"prompt": SETTINGS}}}
        resp = httpx_client.patch(url, headers=headers, json=body, timeout=20)
        print(f">>> [WA GUION] PATCH {resp.status_code}{'' if resp.status_code < 400 else ' ' + resp.text[:300]}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA GUION] error: {type(exc).__name__}", flush=True)
