"""Registra en el agente de WhatsApp la herramienta send_driver_message.

Con LIVI_REGISTER_DRIVER_MESSAGE_TOOL=1 crea (si no existe) una herramienta webhook
que apunta a /elevenlabs/passenger-message y la agrega a los tool_ids del agente.
Es idempotente: si ya existe una herramienta con ese nombre, no crea otra.
"""
import os
import httpx

TOOL_NAME = "send_driver_message"
TOOL_DESCRIPTION = (
    "Envía al chofer del viaje en curso el mensaje que dictó el pasajero. "
    "Usala solo después de que el pasajero confirme el texto."
)
TOOL_PATH = "/elevenlabs/passenger-message"


def _tool_payload(base_url: str, secret: str) -> dict:
    headers = {
        "Content-Type": "application/json",
        # Variables de ElevenLabs: identifican al pasajero que escribe por WhatsApp.
        "x-livre-caller": "{{system__caller_id}}",
        "x-livre-conversation": "{{system__conversation_id}}",
    }
    if secret:
        headers["x-livre-tool-secret"] = secret
    return {
        "tool_config": {
            "type": "webhook",
            "name": TOOL_NAME,
            "description": TOOL_DESCRIPTION,
            "api_schema": {
                "url": f"{base_url}{TOOL_PATH}",
                "method": "POST",
                "request_headers": headers,
                "request_body_schema": {
                    "type": "object",
                    "properties": {
                        "message": {
                            "type": "string",
                            "description": "Texto exacto del mensaje que el pasajero quiere enviarle al chofer.",
                        },
                        # Identidad del pasajero: llega en el cuerpo como variable dinámica de ElevenLabs.
                        "system__caller_id": {
                            "type": "string",
                            "description": "Identidad de WhatsApp del pasajero.",
                            "dynamic_variable": "system__caller_id",
                        },
                        "conversation_id": {
                            "type": "string",
                            "description": "ID de la conversación actual.",
                            "dynamic_variable": "system__conversation_id",
                        },
                    },
                    "required": ["message"],
                },
            },
        }
    }


def register_driver_message_tool() -> None:
    if os.getenv("LIVI_REGISTER_DRIVER_MESSAGE_TOOL") != "1":
        return
    key = os.getenv("ELEVENLABS_API_KEY")
    agent = os.getenv("ELEVENLABS_AGENT_ID")
    base_url = os.getenv("BACKEND_PUBLIC_URL", "https://livre-cloud-production.up.railway.app").rstrip("/")
    secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    if not key or not agent:
        print(">>> [DRIVER MSG TOOL] faltan ELEVENLABS_API_KEY o ELEVENLABS_AGENT_ID", flush=True)
        return
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    agent_url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    try:
        current = httpx.get(agent_url, headers=headers, timeout=15)
        if current.status_code >= 400:
            print(f">>> [DRIVER MSG TOOL] GET agente {current.status_code}", flush=True)
            return
        prompt = current.json()["conversation_config"]["agent"]["prompt"]
        tool_ids = list(prompt.get("tool_ids") or [])
        for tid in tool_ids:
            t = httpx.get(f"https://api.elevenlabs.io/v1/convai/tools/{tid}", headers=headers, timeout=15)
            if t.status_code < 400 and t.json().get("tool_config", {}).get("name") == TOOL_NAME:
                # Ya existe: actualizamos su configuración (headers con identidad del pasajero).
                upd = httpx.patch(
                    f"https://api.elevenlabs.io/v1/convai/tools/{tid}",
                    headers=headers,
                    json=_tool_payload(base_url, secret),
                    timeout=15,
                )
                print(f">>> [DRIVER MSG TOOL] ya registrada, PATCH tool {upd.status_code}", flush=True)
                return
        created = httpx.post(
            "https://api.elevenlabs.io/v1/convai/tools",
            headers=headers,
            json=_tool_payload(base_url, secret),
            timeout=15,
        )
        if created.status_code >= 400:
            print(f">>> [DRIVER MSG TOOL] POST tool {created.status_code} {created.text[:200]}", flush=True)
            return
        new_id = created.json().get("id")
        patched = httpx.patch(
            agent_url,
            headers=headers,
            json={"conversation_config": {"agent": {"prompt": {"tool_ids": tool_ids + [new_id]}}}},
            timeout=15,
        )
        detail = "" if patched.status_code < 400 else " " + patched.text[:300]
        print(f">>> [DRIVER MSG TOOL] PATCH agente {patched.status_code}{detail}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DRIVER MSG TOOL] error: {type(exc).__name__}", flush=True)
