"""Herramienta del agente de WhatsApp: consulta en el momento si el pasajero tiene un viaje activo.

Se registra junto con send_driver_message (LIVI_REGISTER_DRIVER_MESSAGE_TOOL=1).
El agente pasa el número de WhatsApp del pasajero (variable del sistema del prompt)
y el backend responde con el estado real de la base, no con lo que quedó en la conversación.
"""
import os
import httpx

CHECK_TOOL_NAME = "consultar_viaje_activo"
CHECK_TOOL_DESCRIPTION = (
    "Consulta en el sistema si el pasajero tiene un viaje activo. Usala SIEMPRE antes de decir "
    "que hay o no hay un viaje, y antes de pedir un viaje nuevo."
)
CHECK_TOOL_PATH = "/elevenlabs/passenger-trip-check"


def _check_payload(base_url: str, secret: str) -> dict:
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["x-livre-tool-secret"] = secret
    return {
        "tool_config": {
            "type": "webhook",
            "name": CHECK_TOOL_NAME,
            "description": CHECK_TOOL_DESCRIPTION,
            "api_schema": {
                "url": f"{base_url}{CHECK_TOOL_PATH}",
                "method": "POST",
                "request_headers": headers,
                "request_body_schema": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string", "dynamic_variable": "system__conversation_id"},
                        "whatsapp_phone": {
                            "type": "string",
                            "description": "Número de WhatsApp del pasajero, solo dígitos (variable system__caller_id).",
                        }
                    },
                    "required": ["conversation_id"],
                },
            },
        }
    }


def register_trip_check_tool(httpx_client=httpx) -> None:
    """Crea o actualiza la herramienta de consulta y la agrega a los tool_ids del agente."""
    key = os.getenv("ELEVENLABS_API_KEY")
    agent = os.getenv("ELEVENLABS_AGENT_ID")
    base_url = os.getenv("BACKEND_PUBLIC_URL", "https://livre-cloud-production.up.railway.app").rstrip("/")
    secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    if not key or not agent:
        return
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    agent_url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    try:
        current = httpx_client.get(agent_url, headers=headers, timeout=15)
        if current.status_code >= 400:
            print(f">>> [TRIP CHECK TOOL] GET agente {current.status_code}", flush=True)
            return
        prompt = current.json()["conversation_config"]["agent"]["prompt"]
        tool_ids = list(prompt.get("tool_ids") or [])
        for tid in tool_ids:
            t = httpx_client.get(f"https://api.elevenlabs.io/v1/convai/tools/{tid}", headers=headers, timeout=15)
            if t.status_code < 400 and t.json().get("tool_config", {}).get("name") == CHECK_TOOL_NAME:
                upd = httpx_client.patch(
                    f"https://api.elevenlabs.io/v1/convai/tools/{tid}",
                    headers=headers, json=_check_payload(base_url, secret), timeout=15,
                )
                print(f">>> [TRIP CHECK TOOL] ya registrada, PATCH tool {upd.status_code}", flush=True)
                return
        created = httpx_client.post(
            "https://api.elevenlabs.io/v1/convai/tools",
            headers=headers, json=_check_payload(base_url, secret), timeout=15,
        )
        if created.status_code >= 400:
            print(f">>> [TRIP CHECK TOOL] POST tool {created.status_code} {created.text[:200]}", flush=True)
            return
        new_id = created.json().get("id")
        patched = httpx_client.patch(
            agent_url, headers=headers,
            json={"conversation_config": {"agent": {"prompt": {"tool_ids": tool_ids + [new_id]}}}},
            timeout=15,
        )
        detail = "" if patched.status_code < 400 else " " + patched.text[:300]
        print(f">>> [TRIP CHECK TOOL] PATCH agente {patched.status_code}{detail}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [TRIP CHECK TOOL] error: {type(exc).__name__}", flush=True)
