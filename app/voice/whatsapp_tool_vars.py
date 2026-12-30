"""Las herramientas del agente de WhatsApp toman el número directo de WhatsApp.

ElevenLabs ahora corta la conversación de entrada si una herramienta pide una variable
que todavía no tiene valor ("Missing required dynamic variables in tools") y lo hace
antes de llamar al webhook de inicio. Por eso las herramientas que usaban
livre_whatsapp_user / livre_whatsapp_phone pasan a usar system__caller_id (el número
de WhatsApp de quien escribe, que ElevenLabs siempre da). El servidor ya acepta ese valor.
"""
import os

import httpx

API = "https://api.elevenlabs.io/v1/convai"
OLD_VARS = {"livre_whatsapp_user", "livre_whatsapp_phone"}
NEW_VAR = "system__caller_id"
CONVERSATION_VAR = "system__conversation_id"


def _swap(node) -> int:
    changed = 0
    if isinstance(node, dict):
        for k, v in list(node.items()):
            if k == "dynamic_variable" and v in OLD_VARS:
                node[k] = NEW_VAR
                changed += 1
            elif isinstance(v, str) and any("{{" + o + "}}" in v for o in OLD_VARS):
                for o in OLD_VARS:
                    v = v.replace("{{" + o + "}}", "{{" + NEW_VAR + "}}")
                node[k] = v
                changed += 1
            else:
                changed += _swap(v)
    elif isinstance(node, list):
        for item in node:
            changed += _swap(item)
    return changed


def _ensure_conversation_id(cfg: dict) -> int:
    """Toda herramienta que llama a nuestro servidor manda el ID de la conversación.

    Con ese dato el servidor sabe quién escribe aunque system__caller_id traiga el ID de
    la empresa (pasa cuando el pasajero responde a un mensaje que mandó Livre).
    """
    schema = cfg.get("api_schema") or {}
    if cfg.get("type") != "webhook" or "/elevenlabs/" not in str(schema.get("url") or ""):
        return 0
    body = schema.get("request_body_schema")
    if not isinstance(body, dict) or not isinstance(body.get("properties"), dict):
        return 0
    current = body["properties"].get("conversation_id") or {}
    if current.get("dynamic_variable") == CONVERSATION_VAR:
        return 0
    body["properties"]["conversation_id"] = {"type": "string", "dynamic_variable": CONVERSATION_VAR}
    return 1


def _ensure_key(cfg: dict) -> int:
    """Toda herramienta que llama a nuestro servidor manda la clave; si falta, se repone."""
    schema = cfg.get("api_schema") or {}
    secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    if not secret or cfg.get("type") != "webhook" or "/elevenlabs/" not in str(schema.get("url") or ""):
        return 0
    headers = schema.get("request_headers") or {}
    if "x-livre-tool-secret" in headers:
        return 0
    schema["request_headers"] = {**headers, "x-livre-tool-secret": secret}
    return 1


WHO_PROPERTIES = {
    "viaja_otra_persona": {"type": "boolean", "description": "true si el viaje es para otra persona; false si es para quien escribe."},
    "nombre_pasajero": {"type": "string", "description": "Nombre de la persona que espera el auto, si no es quien escribe."},
}


def _ensure_who(cfg: dict) -> int:
    """Cotizar y registrar informan siempre si el viaje es para quien escribe o para otra persona."""
    if cfg.get("name") not in {"cotizar_viaje", "registrar_viaje"}:
        return 0
    body = (cfg.get("api_schema") or {}).get("request_body_schema")
    if not isinstance(body, dict) or not isinstance(body.get("properties"), dict):
        return 0
    changed = 0
    for name, spec in WHO_PROPERTIES.items():
        if name not in body["properties"]:
            body["properties"][name] = dict(spec)
            changed += 1
    required = list(body.get("required") or [])
    if "viaja_otra_persona" not in required:
        body["required"] = required + ["viaja_otra_persona"]
        changed += 1
    return changed


def fix_whatsapp_tool_vars(httpx_client=httpx) -> None:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    agent = os.getenv("ELEVENLABS_AGENT_ID", "").strip()
    if not key or not agent or os.getenv("LIVI_FIX_WA_TOOL_VARS", "1") != "1":
        return
    h = {"xi-api-key": key, "Content-Type": "application/json"}
    try:
        a = httpx_client.get(f"{API}/agents/{agent}", headers=h, timeout=15)
        if a.status_code >= 400:
            print(f">>> [WA VARS] agente GET {a.status_code}", flush=True)
            return
        prompt = ((a.json().get("conversation_config") or {}).get("agent") or {}).get("prompt") or {}
        for tid in prompt.get("tool_ids") or []:
            t = httpx_client.get(f"{API}/tools/{tid}", headers=h, timeout=15)
            if t.status_code >= 400:
                continue
            cfg = t.json().get("tool_config") or {}
            n = _swap(cfg) + _ensure_conversation_id(cfg) + _ensure_who(cfg) + _ensure_key(cfg)
            props = ((cfg.get("api_schema") or {}).get("request_body_schema") or {}).get("properties") or {}
            print(f">>> [WA VARS] {cfg.get('name')}: conversacion={(props.get('conversation_id') or {}).get('dynamic_variable') or 'no'}", flush=True)
            if not n:
                continue
            r = httpx_client.patch(f"{API}/tools/{tid}", headers=h, json={"tool_config": cfg}, timeout=15)
            print(f">>> [WA VARS] {cfg.get('name')}: {n} cambios PATCH {r.status_code} {'' if r.status_code < 400 else r.text[:200]}", flush=True)
        print(">>> [WA VARS] revisión terminada", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA VARS] error {type(exc).__name__}", flush=True)
