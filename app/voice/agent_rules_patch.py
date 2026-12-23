"""Reglas extra para los agentes de Livi de pasajeros (voz en la app) y de WhatsApp.

Se aplican al iniciar el servidor, una sola vez e idempotente: un bloque marcado se agrega
al principio del prompt y se reemplaza si cambia. No se borra nada del prompt existente.
"""
import os
import re

import httpx

PASSENGER_MARKER, PASSENGER_END = "[LIVRE-PASAJERO-VIAJE]", "[/LIVRE-PASAJERO-VIAJE]"
PASSENGER_RULES = f"""{PASSENGER_MARKER}
Estado del viaje del pasajero al empezar la conversación: {{{{viaje_actual}}}}
- Si ese estado dice que tiene un viaje abierto, NO le pidas origen ni destino ni le ofrezcas pedir otro viaje: contale en una frase cómo va (estado, conductor, auto) y preguntale en qué lo ayudás.
- Durante la conversación te llegan avisos con novedades del viaje: contáselas al pasajero en una frase.
- Si dice que el conductor ya aceptó, llegó o terminó, llamá a trip_status para confirmarlo antes de responder.
- Solo si no tiene ningún viaje abierto, ayudalo a pedir uno.
- Los servicios se llaman Livre Express y Livre Ahorro; nunca digas Premium.
{PASSENGER_END}"""
PASSENGER_FIRST_MESSAGE = "{{saludo}}"

WHATSAPP_MARKER, WHATSAPP_END = "[LIVRE-WHATSAPP-DATOS]", "[/LIVRE-WHATSAPP-DATOS]"
WHATSAPP_RULES = f"""{WHATSAPP_MARKER}
- Nunca vuelvas a preguntar un dato que el pasajero ya dio en esta conversación.
- El servicio "Livre Premium" ahora se llama "Livre Express". Decí siempre Livre Express y Livre Ahorro; nunca digas Premium. Si el pasajero dice "premium", es Livre Express.
- Si el pasajero dice que el viaje es para otra persona y ya dice el nombre (por ejemplo "es para Miguel" o "para mi mamá Ana"), usá ese nombre como pasajero y seguí; no preguntes "¿cómo se llama?".
- Si dice que es para otra persona sin decir el nombre, preguntá solo el nombre, una vez.
- Quien escribe se llama {{livre_passenger_name}}: es el nombre guardado en el sistema y es el único que usás para llamarlo. Nunca lo llames con el nombre de un pasajero de otro viaje ni con un nombre dicho antes para otra persona. Solo si él mismo te corrige su nombre ("no soy José, soy Ana"), usá el nuevo y llamá a guardar_nombre_pasajero con name = ese nombre y whatsapp_phone = {{system__caller_id}}.
- Si el viaje es para otra persona, ese nombre es solo del pasajero de ese viaje: no llames así a quien escribe.
- Para saber para quién es el viaje, NO preguntes si el viaje es para él o para otra persona. Preguntá "¿Quién espera el auto?". Si responde "yo" o similar, el pasajero es quien escribe; si dice un nombre, usá ese nombre como pasajero.
{WHATSAPP_END}"""


def _with_block(text: str, marker: str, end: str, block: str) -> str:
    text = text or ""
    if marker in text:
        start = text.index(marker)
        stop = text.index(end, start) + len(end) if end in text[start:] else start + len(marker)
        text = (text[:start] + text[stop:]).strip()
    return block + "\n\n" + text


def _patch(label: str, agent: str, marker: str, end: str, block: str, first_message: str | None = None) -> None:
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key or not agent:
        print(f">>> [{label}] omitido: falta configuración", flush=True)
        return
    url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    try:
        current = httpx.get(url, headers=headers, timeout=15)
        if current.status_code >= 400:
            print(f">>> [{label}] GET {current.status_code}", flush=True)
            return
        agent_cfg = current.json()["conversation_config"]["agent"]
        prompt = agent_cfg.get("prompt") or {}
        new_text = _with_block(prompt.get("prompt") or "", marker, end, block)
        if new_text == prompt.get("prompt") and (first_message is None or agent_cfg.get("first_message") == first_message):
            print(f">>> [{label}] ya estaba aplicado", flush=True)
            return
        agent_body: dict = {"prompt": {"prompt": new_text}}
        if first_message is not None:
            agent_body["first_message"] = first_message
        resp = httpx.patch(url, headers=headers, json={"conversation_config": {"agent": agent_body}}, timeout=20)
        detail = "" if resp.status_code < 400 else " " + resp.text[:300]
        print(f">>> [{label}] PATCH {resp.status_code}{detail}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [{label}] error: {type(exc).__name__}", flush=True)


def _remove_block(label: str, agent: str, marker: str, end: str, first_message: str) -> None:
    """Saca el bloque de pasajeros de un agente que no es de pasajeros y le devuelve su saludo."""
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key or not agent:
        return
    url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    try:
        current = httpx.get(url, headers=headers, timeout=15)
        if current.status_code >= 400:
            return
        agent_cfg = current.json()["conversation_config"]["agent"]
        text = (agent_cfg.get("prompt") or {}).get("prompt") or ""
        if marker not in text and agent_cfg.get("first_message") != PASSENGER_FIRST_MESSAGE:
            return
        if marker in text:
            start = text.index(marker)
            stop = text.index(end, start) + len(end) if end in text[start:] else start + len(marker)
            text = (text[:start] + text[stop:]).strip()
        body = {"conversation_config": {"agent": {"first_message": first_message, "prompt": {"prompt": text}}}}
        resp = httpx.patch(url, headers=headers, json=body, timeout=20)
        print(f">>> [{label}] limpieza PATCH {resp.status_code}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [{label}] limpieza error: {type(exc).__name__}", flush=True)


def patch_passenger_and_whatsapp_agents() -> None:
    from app.voice.driver_agent_prompt import FIRST_MESSAGE as DRIVER_FIRST_MESSAGE

    passenger = os.getenv("PASSENGER_VOICE_AGENT_ID", "").strip()
    whatsapp = os.getenv("ELEVENLABS_AGENT_ID", "").strip()
    driver = os.getenv("ELEVENLABS_DRIVER_AGENT_ID", os.getenv("ELEVENLABS_AGENT_ID", "agent_3701m0dfvnmmemptqcm2jym9wdvv")).strip()
    if passenger and passenger == driver:
        # El agente lo comparte la app del chofer: el saludo con {{saludo}} lo dejaba mudo.
        _remove_block("PASSENGER PROMPT", passenger, PASSENGER_MARKER, PASSENGER_END, DRIVER_FIRST_MESSAGE)
    elif passenger and passenger != whatsapp:
        _patch("PASSENGER PROMPT", passenger, PASSENGER_MARKER, PASSENGER_END, PASSENGER_RULES, PASSENGER_FIRST_MESSAGE)
    _patch("WHATSAPP PROMPT", whatsapp, WHATSAPP_MARKER, WHATSAPP_END, WHATSAPP_RULES)
    replace_whatsapp_question()


_OLD_QUESTION = re.compile(r"¿[^¿?\n]{0,40}para vos o para otra persona\s*\?", re.I)
NEW_QUESTION = "¿Quién espera el auto?"


def _replace_in(obj, counter: list):
    """Reemplaza la pregunta vieja en todos los textos del agente (prompt, pasos, mensajes)."""
    if isinstance(obj, str):
        new = _OLD_QUESTION.sub(NEW_QUESTION, obj)
        if new != obj:
            counter.append(1)
        return new
    if isinstance(obj, list):
        return [_replace_in(x, counter) for x in obj]
    if isinstance(obj, dict):
        return {k: _replace_in(v, counter) for k, v in obj.items()}
    return obj


def _diff(old, new):
    """Solo las partes que cambiaron (la API no acepta reenviar tools y tool_ids juntos)."""
    if isinstance(old, dict) and isinstance(new, dict):
        return {k: _diff(old.get(k), v) for k, v in new.items() if old.get(k) != v}
    return new


def replace_whatsapp_question() -> None:
    key = os.getenv("ELEVENLABS_API_KEY")
    agent = os.getenv("ELEVENLABS_AGENT_ID", "").strip()
    if not key or not agent:
        return
    url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    try:
        data = httpx.get(url, headers=headers, timeout=15).json()
        body = {}
        where = []
        for section in ("conversation_config", "workflow", "platform_settings"):
            if section not in data or data[section] is None:
                continue
            hits: list = []
            new = _replace_in(data[section], hits)
            if hits:
                body[section] = _diff(data[section], new)
                where.append(f"{section}:{len(hits)}")
        # Las herramientas son recursos aparte: también pueden tener la pregunta.
        tool_ids = (((data.get("conversation_config") or {}).get("agent") or {}).get("prompt") or {}).get("tool_ids") or []
        for tid in tool_ids:
            turl = f"https://api.elevenlabs.io/v1/convai/tools/{tid}"
            tool = httpx.get(turl, headers=headers, timeout=15)
            if tool.status_code >= 400:
                continue
            cfg = tool.json().get("tool_config") or {}
            hits = []
            new_cfg = _replace_in(cfg, hits)
            if hits:
                r = httpx.patch(turl, headers=headers, json={"tool_config": new_cfg}, timeout=15)
                print(f">>> [QUIEN ESPERA] herramienta {cfg.get('name')} PATCH {r.status_code}", flush=True)
        if not body:
            print(">>> [QUIEN ESPERA] la pregunta vieja no está en el prompt del agente", flush=True)
            return
        resp = httpx.patch(url, headers=headers, json=body, timeout=20)
        detail = "" if resp.status_code < 400 else " " + resp.text[:300]
        print(f">>> [QUIEN ESPERA] {','.join(where)} PATCH {resp.status_code}{detail}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [QUIEN ESPERA] error: {type(exc).__name__}", flush=True)
