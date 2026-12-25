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

NEW_QUESTION = "¿El viaje es para vos o para otra persona?"
WHATSAPP_MARKER, WHATSAPP_END = "[LIVRE-WHATSAPP-DATOS]", "[/LIVRE-WHATSAPP-DATOS]"
WHATSAPP_RULES = f"""{WHATSAPP_MARKER}
- Nunca vuelvas a preguntar un dato que el pasajero ya dio en esta conversación.
- El servicio "Livre Premium" ahora se llama "Livre Express". Decí siempre Livre Express y Livre Ahorro; nunca digas Premium. Si el pasajero dice "premium", es Livre Express.
- Quien escribe se llama {{{{livre_passenger_name}}}}. Si ese nombre está vacío, usá el que devuelve consultar_viaje_activo ("Quien escribe se llama ..."). Es el único nombre con el que lo llamás. Nunca lo llames con el nombre del pasajero de otro viaje. Solo si él mismo corrige su nombre ("no soy José, soy Ana"), usá el nuevo y llamá a guardar_nombre_pasajero con name = ese nombre.
- Cuando pida un viaje, antes de pedir direcciones saludalo y preguntá para quién es: "Hola [nombre de quien escribe], ¿cómo estás? {NEW_QUESTION}" (si no sabés su nombre: "Hola, ¿cómo estás? {NEW_QUESTION}"). Hacelo una sola vez. Si ya lo saludaste, hacé solo la pregunta. Si ya dijo para quién es, no preguntes.
- Si es para él: el pasajero es quien escribe. Al cotizar y al registrar pasá passenger_name = su nombre y viaja_otra_persona = false.
- Si es para otra persona y ya dijo el nombre ("para roberto", "para mi mamá Ana"), seguí directo con la dirección de salida. Solo si no dijo ninguno, preguntá "¿A nombre de quién va el viaje?", una vez. Al cotizar y al registrar pasá passenger_name = el nombre de esa persona, nombre_pasajero = ese mismo nombre y viaja_otra_persona = true. Es el nombre que ve el conductor.
- El teléfono es siempre el de quien escribe: no pidas otro. Y no llames a quien escribe con el nombre de la otra persona.
{WHATSAPP_END}"""


WHO_SECTION = f"""PREGUNTA SOBRE QUIÉN VIAJA:
Hacé una sola vez la pregunta: "{NEW_QUESTION}"
- Si es para quien escribe: seguí con el origen. viaja_otra_persona = false.
- Si la respuesta trae un nombre, con mayúscula o minúscula ("para roberto", "Roberto", "es para mi mamá Ana"): ya tenés el nombre de quien viaja. Tu mensaje completo es solo: "¿Desde dónde sale Roberto? Escribí la dirección completa en un mensaje 📍" (con el nombre que dijo).
- Si la respuesta no trae ningún nombre ("para otra persona", "para mi mamá"): tu mensaje completo es solo: "¿A nombre de quién va el viaje?"
- No pidas teléfono: es siempre el de quien escribe.
- Para otra persona, en cotizar_viaje y registrar_viaje enviá passenger_name y nombre_pasajero con el nombre de quien viaja, y viaja_otra_persona = true.
"""
NAME_SECTION = """IDENTIFICACIÓN DEL PASAJERO
Con origen y destino confirmados, passenger_name ya está resuelto en estos casos y llamás a cotizar_viaje en ese mismo turno, sin preguntar nada:
- El viaje es para otra persona y su nombre ya apareció en la conversación: passenger_name = ese nombre ("roberto" alcanza, no hace falta más).
- El viaje es para quien escribe y livre_passenger_name tiene valor: passenger_name = ese nombre.
Solo si el viaje es para quien escribe, livre_passenger_name está vacío y nunca dijo su nombre, preguntá:
“¿Me indicás tu nombre para registrar el viaje?”
En ese único caso esperá la respuesta antes de cotizar.
"""
# Renglones viejos del prompt que contradicen la regla: (texto viejo, texto nuevo).
_OLD_LINES = (
    ("- Si la persona reserva para otra persona, pedí solamente el nombre de esa persona, de la misma forma.",
     "- Si reserva para otra persona y ya dijo su nombre, no lo pidas de nuevo; si no lo dijo, pedí solamente el nombre."),
    ("- Si livre_passenger_name contiene un nombre, usalo como passenger_name y no vuelvas a pedir nombre ni apellido.",
     "- Si el viaje es para quien escribe y livre_passenger_name contiene un nombre, usalo como passenger_name. Si es para otra persona, passenger_name es el nombre de esa persona."),
    ("- Pedí únicamente el NOMBRE del pasajero (", "- Si hace falta pedirlo, pedí únicamente el NOMBRE del pasajero ("),
    ("usar passenger_name existente", "usar el nombre de quien viaja"),
)


def _fix_who_rules(text: str) -> str:
    """Deja una sola regla sobre quién viaja: las viejas volvían a preguntar un nombre ya dicho."""
    text = re.sub(r"PREGUNTA SOBRE QUIÉN VIAJA:\n.*?(?=^DIRECCIONES$)", lambda _: WHO_SECTION, text, count=1, flags=re.S | re.M)
    text = re.sub(r"IDENTIFICACIÓN DEL PASAJERO\n.*?(?=^REGLA OBLIGATORIA PARA EL NOMBRE)", lambda _: NAME_SECTION, text, count=1, flags=re.S | re.M)
    for old, new in _OLD_LINES:
        text = text.replace(old, new)
    return text


def _with_block(text: str, marker: str, end: str, block: str) -> str:
    text = text or ""
    if marker in text:
        start = text.index(marker)
        stop = text.index(end, start) + len(end) if end in text[start:] else start + len(marker)
        text = (text[:start] + text[stop:]).strip()
    return block + "\n\n" + text


def _patch(label: str, agent: str, marker: str, end: str, block: str, first_message: str | None = None, fix=None) -> None:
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
        if fix:
            new_text = fix(new_text)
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
    _patch("WHATSAPP PROMPT", whatsapp, WHATSAPP_MARKER, WHATSAPP_END, WHATSAPP_RULES, fix=_fix_who_rules)
    replace_whatsapp_question()


_OLD_QUESTION = re.compile(r"¿\s*Qui[ée]n espera el auto\s*\?", re.I)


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
                print(f">>> [PARA QUIEN] herramienta {cfg.get('name')} PATCH {r.status_code}", flush=True)
        if not body:
            print(">>> [PARA QUIEN] la pregunta vieja no está en el prompt del agente", flush=True)
            return
        resp = httpx.patch(url, headers=headers, json=body, timeout=20)
        detail = "" if resp.status_code < 400 else " " + resp.text[:300]
        print(f">>> [PARA QUIEN] {','.join(where)} PATCH {resp.status_code}{detail}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [PARA QUIEN] error: {type(exc).__name__}", flush=True)
