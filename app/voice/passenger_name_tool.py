"""Herramienta del agente de WhatsApp: guarda el nombre real de quien escribe.

El nombre de un viaje pedido para otra persona no es el nombre del contacto. Cuando el
pasajero dice cómo se llama, el agente llama a esta herramienta y ese nombre pasa a ser
el que Livi usa para saludarlo.
"""
import os
import httpx

NAME_TOOL_NAME = "guardar_nombre_pasajero"
NAME_TOOL_DESCRIPTION = (
    "Guarda cómo se llama la persona que escribe por WhatsApp. Usala cuando el pasajero diga "
    "su propio nombre o corrija cómo lo llamás (por ejemplo 'me llamo Ana', 'no soy José, soy Ana'). "
    "No la uses con el nombre de otra persona para quien pide el viaje."
)
NAME_TOOL_PATH = "/elevenlabs/passenger-name"


def _payload(base_url: str, secret: str) -> dict:
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["x-livre-tool-secret"] = secret
    return {
        "tool_config": {
            "type": "webhook",
            "name": NAME_TOOL_NAME,
            "description": NAME_TOOL_DESCRIPTION,
            "api_schema": {
                "url": f"{base_url}{NAME_TOOL_PATH}",
                "method": "POST",
                "request_headers": headers,
                "request_body_schema": {
                    "type": "object",
                    "properties": {
                        "conversation_id": {"type": "string", "dynamic_variable": "system__conversation_id"},
                        "name": {"type": "string", "description": "Nombre de la persona que escribe, tal como lo dijo."},
                        "whatsapp_phone": {
                            "type": "string",
                            "description": "Número de WhatsApp del pasajero, solo dígitos (variable system__caller_id).",
                        },
                    },
                    "required": ["name", "conversation_id"],
                },
            },
        }
    }


def register_passenger_name_tool(httpx_client=httpx) -> None:
    if os.getenv("LIVI_REGISTER_DRIVER_MESSAGE_TOOL") != "1":
        return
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
            print(f">>> [NAME TOOL] GET agente {current.status_code}", flush=True)
            return
        tool_ids = list(current.json()["conversation_config"]["agent"]["prompt"].get("tool_ids") or [])
        for tid in tool_ids:
            t = httpx_client.get(f"https://api.elevenlabs.io/v1/convai/tools/{tid}", headers=headers, timeout=15)
            if t.status_code < 400 and t.json().get("tool_config", {}).get("name") == NAME_TOOL_NAME:
                upd = httpx_client.patch(
                    f"https://api.elevenlabs.io/v1/convai/tools/{tid}",
                    headers=headers, json=_payload(base_url, secret), timeout=15,
                )
                print(f">>> [NAME TOOL] ya registrada, PATCH tool {upd.status_code}", flush=True)
                return
        created = httpx_client.post(
            "https://api.elevenlabs.io/v1/convai/tools", headers=headers, json=_payload(base_url, secret), timeout=15,
        )
        if created.status_code >= 400:
            print(f">>> [NAME TOOL] POST tool {created.status_code} {created.text[:200]}", flush=True)
            return
        patched = httpx_client.patch(
            agent_url, headers=headers,
            json={"conversation_config": {"agent": {"prompt": {"tool_ids": tool_ids + [created.json().get("id")]}}}},
            timeout=15,
        )
        print(f">>> [NAME TOOL] PATCH agente {patched.status_code}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [NAME TOOL] error: {type(exc).__name__}", flush=True)
