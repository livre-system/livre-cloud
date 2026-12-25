"""Herramientas de la app del chofer para el agente de voz del conductor.

La app ya define estas funciones (clientTools); el agente solo puede usarlas si
también están registradas en ElevenLabs. Crea las que falten, sin duplicar, y deja
la conversación en modo manos libres (no se corta sola por silencio).
"""
import os
import httpx

TOOLS = {
    "get_current_trip": {
        "description": (
            "Devuelve el viaje abierto del conductor con todos los datos: primer nombre de quien "
            "espera el auto, quién lo pidió si es otra persona, teléfono, estado, origen, paradas, destino, servicio, pago, tarifa y notas. Usala "
            "siempre antes de decir que no tenés información del pasajero o del viaje."
        ),
        "properties": {},
        "required": [],
    },
}

MESSAGE_TOOL = "send_passenger_message"
MESSAGE_DESCRIPTION = (
    "Le manda un mensaje al pasajero del viaje abierto: le llega en la app y, si pidió por "
    "WhatsApp, también por WhatsApp. Usala siempre que el conductor pida avisarle, decirle o "
    "escribirle algo al pasajero, y después confirmale que se envió."
)


def _message_payload(base_url: str, secret: str) -> dict:
    headers = {"Content-Type": "application/json", "x-livre-handie": "{{handie_session_id}}"}
    if secret:
        headers["x-livre-tool-secret"] = secret
    return {
        "tool_config": {
            "type": "webhook",
            "name": MESSAGE_TOOL,
            "description": MESSAGE_DESCRIPTION,
            "api_schema": {
                "url": f"{base_url}/mobility/driver/voice/passenger-message",
                "method": "POST",
                "request_headers": headers,
                "request_body_schema": {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string", "description": "Texto del mensaje para el pasajero, como lo diría el conductor."},
                    },
                    "required": ["message"],
                },
            },
        }
    }


def _payload(name: str, spec: dict) -> dict:
    return {
        "tool_config": {
            "type": "client",
            "name": name,
            "description": spec["description"],
            "expects_response": True,
            "response_timeout_secs": 20,
            "parameters": {"type": "object", "properties": spec["properties"], "required": spec["required"]},
        }
    }


def register_driver_client_tools(httpx_client=httpx) -> None:
    key = os.getenv("ELEVENLABS_API_KEY")
    agent = os.getenv("ELEVENLABS_DRIVER_AGENT_ID", os.getenv("ELEVENLABS_AGENT_ID", "agent_3701m0dfvnmmemptqcm2jym9wdvv"))
    others = {os.getenv("ELEVENLABS_AGENT_ID"), os.getenv("ELEVENLABS_DASHBOARD_AGENT_ID")}
    if not key or not agent or agent in others:
        print(">>> [DRIVER TOOLS] omitido", flush=True)
        return
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    agent_url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    try:
        current = httpx_client.get(agent_url, headers=headers, timeout=15)
        if current.status_code >= 400:
            print(f">>> [DRIVER TOOLS] GET agente {current.status_code}", flush=True)
            return
        conv = current.json().get("conversation_config") or {}
        prompt = (conv.get("agent") or {}).get("prompt") or {}
        tool_ids = list(prompt.get("tool_ids") or [])
        found = {}
        types = {}
        for tid in tool_ids:
            t = httpx_client.get(f"https://api.elevenlabs.io/v1/convai/tools/{tid}", headers=headers, timeout=15)
            if t.status_code < 400:
                cfg = t.json().get("tool_config") or {}
                found[cfg.get("name")] = tid
                types[cfg.get("name")] = cfg.get("type")
        print(f">>> [DRIVER TOOLS] el agente tiene: {sorted(n for n in found if n)}", flush=True)
        added = []
        base_url = os.getenv("BACKEND_PUBLIC_URL", "https://livre-cloud-production.up.railway.app").rstrip("/")
        secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
        if MESSAGE_TOOL in found and types.get(MESSAGE_TOOL) == "webhook":
            r = httpx_client.patch(f"https://api.elevenlabs.io/v1/convai/tools/{found[MESSAGE_TOOL]}", headers=headers, json=_message_payload(base_url, secret), timeout=15)
            print(f">>> [DRIVER TOOLS] {MESSAGE_TOOL} (servidor) PATCH {r.status_code}", flush=True)
        else:
            if MESSAGE_TOOL in found:
                # La versión vieja dependía de la app: se reemplaza por la del servidor.
                tool_ids = [t for t in tool_ids if t != found[MESSAGE_TOOL]]
            created = httpx_client.post("https://api.elevenlabs.io/v1/convai/tools", headers=headers, json=_message_payload(base_url, secret), timeout=15)
            if created.status_code < 400:
                added.append(created.json().get("id"))
            print(f">>> [DRIVER TOOLS] {MESSAGE_TOOL} (servidor) POST {created.status_code} {'' if created.status_code < 400 else created.text[:200]}", flush=True)
        for name, spec in TOOLS.items():
            if name in found:
                r = httpx_client.patch(f"https://api.elevenlabs.io/v1/convai/tools/{found[name]}", headers=headers, json=_payload(name, spec), timeout=15)
                print(f">>> [DRIVER TOOLS] {name} PATCH {r.status_code}", flush=True)
                continue
            created = httpx_client.post("https://api.elevenlabs.io/v1/convai/tools", headers=headers, json=_payload(name, spec), timeout=15)
            if created.status_code >= 400:
                print(f">>> [DRIVER TOOLS] {name} POST {created.status_code} {created.text[:200]}", flush=True)
                continue
            added.append(created.json().get("id"))
        if added or MESSAGE_TOOL in found and types.get(MESSAGE_TOOL) != "webhook":
            r = httpx_client.patch(
                agent_url, headers=headers,
                json={"conversation_config": {"agent": {"prompt": {"tool_ids": tool_ids + added}}}}, timeout=15,
            )
            print(f">>> [DRIVER TOOLS] agregadas {len(added)} PATCH agente {r.status_code} {'' if r.status_code < 400 else r.text[:200]}", flush=True)
        # Manos libres: que no corte la conversación por silencio.
        turn = conv.get("turn") or {}
        if turn.get("silence_end_call_timeout") != -1:
            r = httpx_client.patch(agent_url, headers=headers, json={"conversation_config": {"turn": {"silence_end_call_timeout": -1}}}, timeout=15)
            print(f">>> [DRIVER TOOLS] manos libres PATCH {r.status_code} {'' if r.status_code < 400 else r.text[:200]}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DRIVER TOOLS] error: {type(exc).__name__}", flush=True)
