import re
import os
import httpx

from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form, Request
from pydantic import BaseModel, Field
from typing import Literal
from fastapi.responses import StreamingResponse, Response
from app import demo
from app.core.jwt import require_auth
from app.voice import openai_live
from app.voice.factory import get_voice_provider
from app.llm.factory import get_llm_provider
from app.context.provider import get_livre_sources
from app.compiler.base_compiler import compile_base_context
from app.compiler.style_compiler import compile_style_context
from app.memory.service import save_message_to_memory
from app.memory.repository import search_memory_by_embedding
from app.memory.structured_ingestion import search_structured_knowledge
from app.core.database import get_cursor, get_cursor_dep
from app.core.encryption import decrypt
from app.chat.models import ChatRequest, Message, SynthesizeRequest
from app.chat.actions import make_proposal, read_proposal, require_text, require_money
from app.mobility.router import request_trip, quote_trip
from app.mobility.schemas import TripRequest, TripQuoteRequest
import app.chat.repository as repo
from app.chat.operational import (
    _direct_operational_reply,
    _first_company_trip_reply,
    _get_operational_context,
    _is_first_company_trip_query,
    _is_last_company_trip_query,
    _is_pending_trips_query,
    _is_yesterday_query,
    _last_company_trip_reply,
    _pending_trips_reply,
    _yesterday_summary_reply,
)

router = APIRouter(prefix="/chat", tags=["chat"])


@router.get("/voice-token")
async def dashboard_voice_token(user: dict = Depends(require_auth)):
    """Return a short-lived ElevenLabs ConvAI URL for the dashboard operator."""
    if demo.enabled():
        import asyncio as _asyncio
        from app.demo.voice import voice_session
        return await _asyncio.to_thread(voice_session, "DASHBOARD")
    api_key = os.getenv("ELEVENLABS_API_KEY")
    agent_id = os.getenv("ELEVENLABS_DASHBOARD_AGENT_ID") or os.getenv("ELEVENLABS_DRIVER_AGENT_ID", os.getenv("ELEVENLABS_AGENT_ID"))
    if not api_key or not agent_id:
        raise HTTPException(status_code=503, detail="Servicio de voz no configurado")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                "https://api.elevenlabs.io/v1/convai/conversation/get-signed-url",
                headers={"xi-api-key": api_key},
                params={"agent_id": agent_id},
            )
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail="No se pudo conectar con el servicio de voz") from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="ElevenLabs rechazó la sesión de voz")
    payload = response.json()
    if not payload.get("signed_url"):
        raise HTTPException(status_code=502, detail="ElevenLabs no devolvió una sesión válida")
    from app.voice.conversation_token import conversation_token
    import asyncio as _asyncio
    token = await _asyncio.to_thread(conversation_token, agent_id)
    return {"signed_url": payload["signed_url"], "conversation_token": token}


@router.post("/voice-live")
def dashboard_voice_live(payload: openai_live.LiveOffer, user: dict = Depends(require_auth)):
    """Voz con OpenAI para el panel. Si está apagada o falla, el panel usa /voice-token."""
    openai_live.ensure_enabled()
    session, greeting = openai_live.dashboard_session(str(user["id"]), payload.speed)
    return openai_live.open_session("panel", session, greeting, payload.sdp)


class LiviActionPreview(BaseModel):
    action_type: Literal["create_trip"]
    payload: dict = Field(default_factory=dict)
    chat_id: str | None = None


class LiviActionConfirm(BaseModel):
    proposal: str = Field(min_length=20)
    chat_id: str | None = None


def _get_all_memory(user_id: str, chat_id: str | None = None, max_chars: int = 12000) -> str:
    """Trae toda la memoria del usuario desencriptada."""
    try:
        with get_cursor() as cur:
            cur.execute("""
                SELECT md.name, mr.data
                FROM memory_rows mr
                JOIN memory_documents md ON md.id = mr.document_id
                WHERE md.user_id = %s AND md.key NOT LIKE 'chat_log%'
                  AND (md.chat_id IS NULL OR md.chat_id = %s)
                ORDER BY mr.created_at ASC
            """, [user_id, chat_id])
            rows = cur.fetchall()
        if not rows:
            return ""
        lines = []
        for r in rows:
            msg = r["data"].get("message", "")
            if not msg:
                continue
            try:
                msg = decrypt(msg)
            except Exception:
                pass
            lines.append(f"[{r['name']}]\n{msg.strip()}")
        result = "\n\n".join(lines)
        if len(result) > max_chars:
            result = result[:max_chars].rsplit("\n\n", 1)[0]
        return result
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"_get_all_memory error: {e}")
        return ""


def _search_memory(user_id: str, query: str, chat_id: str | None = None) -> str:
    """Combina corpus empresarial estructurado y memoria privada del chat."""
    lines = []
    max_chars = 12000
    try:
        for row in search_structured_knowledge(query, limit=8):
            lines.append(
                f"[Datos estructurados — {row['source_table']} — similitud {row['similarity']:.2f}]\n"
                f"{row['content'][:2500]}"
            )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("No se pudo buscar corpus estructurado: %s", exc)

    rows = search_memory_by_embedding(user_id, query, chat_id=chat_id, limit=12)
    for r in rows:
        msg = r["data"].get("message", "")
        if not msg:
            continue
        try:
            msg = decrypt(msg)
        except Exception:
            pass
        lines.append(f"[{r['name']}]\n{msg.strip()[:1200]}")
    result = "\n\n".join(lines)
    if len(result) > max_chars:
        result = result[:max_chars].rsplit("\n\n", 1)[0]
    return result


def _deterministic_reply(query: str) -> str | None:
    text = str(query or '').strip().casefold()
    if "viaje" in text and any(token in text for token in ("crear", "podes", "podés", "puede", "podría")):
        return "Sí, puedo ayudarte a prepararlo. ¿Cuál es el origen y cuál es el destino?"
    return None


_RULES_FIRST = os.getenv("LIVI_RULES_FIRST") == "1" or demo.livi_without_ai()
_PENDING_TRIPS: dict[str, dict] = {}
_CONFIRM_RE = re.compile(r"^\s*(s[ií]\b|confirm\w*|dale\b|hacelo|crealo|créalo)", re.I)
_CANCEL_RE = re.compile(r"^\s*(no\b|cancel\w*|olvidalo|olvídalo)", re.I)

TRIP_TOOL_SPECS = [
    {
        "name": "cambiar_disponibilidad_chofer",
        "description": "Cambia el estado operativo de un chofer: disponible, no disponible o fuera de servicio. Se aplica de inmediato cuando el operador lo pide.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "chofer": {"type": "STRING", "description": "Nombre y/o apellido del chofer"},
                "estado": {"type": "STRING", "description": "disponible, no disponible o fuera de servicio"},
            },
            "required": ["chofer", "estado"],
        },
    },
    {
        "name": "cotizar_viaje",
        "description": "Cotiza un viaje entre dos direcciones de Bahía Blanca con la tarifa vigente. No crea ningún viaje.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origen": {"type": "STRING", "description": "Dirección de origen"},
                "destino": {"type": "STRING", "description": "Dirección de destino"},
            },
            "required": ["origen", "destino"],
        },
    },
    {
        "name": "cancelar_viaje",
        "description": "Prepara la cancelación de un viaje abierto (buscando chofer, asignado o en curso). No lo cancela hasta que el operador responda 'confirmar'.",
        "parameters": {
            "type": "OBJECT",
            "properties": {"viaje_id": {"type": "INTEGER", "description": "Número de viaje"}},
            "required": ["viaje_id"],
        },
    },
    {
        "name": "proponer_viaje",
        "description": "Prepara la creación de un viaje para que el operador lo confirme. No lo crea hasta que el operador responda que sí.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "origen": {"type": "STRING", "description": "Dirección de origen"},
                "destino": {"type": "STRING", "description": "Dirección de destino"},
                "pasajero": {"type": "STRING", "description": "Nombre del pasajero"},
                "tipo": {"type": "STRING", "description": "'express' (efectivo al conductor) o 'ahorro' (Mercado Pago). Obligatorio: preguntarlo al operador antes."},
            },
            "required": ["origen", "destino", "pasajero", "tipo"],
        },
    },
]


def _dummy_request():
    from starlette.requests import Request as StarletteRequest
    return StarletteRequest({"type": "http", "method": "POST", "path": "/chat", "headers": [],
                             "client": ("127.0.0.1", 0), "query_string": b""})


BB_LAT = (-38.95, -38.55)
BB_LON = (-62.45, -62.05)


def _in_bahia_blanca(address: str) -> tuple[bool, str]:
    from app.integrations.nominatim import geocode_address as _geo
    try:
        geo = _geo(address)
        lat, lon = float(geo["latitude"]), float(geo["longitude"])
    except Exception:  # noqa: BLE001
        return False, address
    inside = BB_LAT[0] <= lat <= BB_LAT[1] and BB_LON[0] <= lon <= BB_LON[1]
    return inside, geo.get("formatted_address") or address


def _normalize_address(text: str) -> str:
    """Sin localidad explícita (sin coma), se asume Bahía Blanca."""
    clean = (text or "").strip()
    if "," not in clean:
        clean = f"{clean}, Bahía Blanca"
    return clean


def _safe_quote(origin: str, destination: str) -> dict:
    from fastapi import HTTPException as _HTTPException
    from app.mobility.router import compute_trip_quote
    try:
        return compute_trip_quote(TripQuoteRequest(origin=origin, destination=destination))
    except _HTTPException as exc:
        from app.integrations.nominatim import geocode_address as _geo
        bad = []
        for label in (origin, destination):
            try:
                _geo(label)
            except Exception:  # noqa: BLE001
                bad.append(label)
        names = " y ".join(f"'{b}'" for b in bad) or f"'{origin}' / '{destination}'"
        raise RuntimeError(f"No pude ubicar {names} en Bahía Blanca. Pedí al operador que confirme la dirección con altura, por ejemplo 'Vieites 100, Bahía Blanca'.") from exc


def _trip_tool(name: str, args: dict, user_id: str, chat_id: str | None) -> str:
    import time
    origin = _normalize_address(str(args.get("origen", "")))
    destination = _normalize_address(str(args.get("destino", "")))
    if name in ("cotizar_viaje", "proponer_viaje"):
        for raw, label in ((args.get("origen", ""), origin), (args.get("destino", ""), destination)):
            if "," in str(raw):
                continue  # el operador indicó la localidad: se respeta (playa, otra ciudad, etc.)
            inside, _ = _in_bahia_blanca(label)
            if not inside:
                return (f"'{label}' no quedó ubicada en Bahía Blanca. Pedile al operador que confirme la dirección "
                        "y la localidad (por ejemplo 'Vieites 100, Bahía Blanca') antes de cotizar.")
    if name == "cotizar_viaje":
        quote = _safe_quote(origin, destination)
        opts = {o["service_type_id"]: o for o in quote.get("options", [])}
        parts = [f"Cotización de {origin} a {destination} ({quote.get('distance_km')} km):"]
        if 1 in opts:
            parts.append(f"- Livre Express (efectivo al conductor): ARS {opts[1]['fare']}")
        if 2 in opts:
            parts.append(f"- Livre Ahorro: ARS {opts[2]['fare']}")
        parts.append("No se creó ningún viaje.")
        return "\n".join(parts)
    if name == "cancelar_viaje":
        import time as _t
        trip_id = int(args.get("viaje_id"))
        with get_cursor() as cur:
            cur.execute("SELECT id, status, origen, destino FROM livi_trips WHERE id = %s", (trip_id,))
            row = cur.fetchone()
        if not row:
            return f"No existe el viaje {trip_id}."
        if row["status"] in ("completed", "cancelled", "lost"):
            return f"El viaje {trip_id} ya está en estado {row['status']}; no hace falta cancelarlo."
        if chat_id:
            _PENDING_TRIPS[chat_id] = {"kind": "cancel", "trip_id": trip_id, "user_id": str(user_id), "expires": _t.time() + 600}
        return (f"Propuesta lista, todavía no cancelada: viaje {trip_id} ({row.get('origen') or '?'} → "
                f"{row.get('destino') or '?'}, estado {row['status']}). Pedile al operador que responda 'confirmar' para cancelarlo.")
    if name == "proponer_viaje":
        passenger = str(args.get("pasajero", "")).strip() or "Pasajero"
        quote = _safe_quote(origin, destination)
        opts = {o["service_type_id"]: o for o in quote.get("options", [])}
        tipo = str(args.get("tipo", "") or "").strip().lower()
        wanted = {"express": 1, "premium": 1, "ahorro": 2, "livre ahorro": 2, "libre ahorro": 2, "livre express": 1, "libre express": 1, "libre premium": 1, "livre premium": 1}.get(tipo)
        if wanted is None or wanted not in opts:
            prem = f"Livre Express (efectivo) ARS {opts[1]['fare']}" if 1 in opts else "Express no disponible"
            ahor = f"Livre Ahorro ARS {opts[2]['fare']}" if 2 in opts else "Ahorro no disponible"
            if chat_id:
                import time as _t2
                _PENDING_TRIPS[chat_id] = {"kind": "choose", "passenger": passenger, "origin": origin,
                                           "destination": destination,
                                           "options": {k: v for k, v in opts.items()},
                                           "user_id": str(user_id), "expires": _t2.time() + 600}
            return (f"Antes de crear el viaje, elegí el servicio: {prem} o {ahor}. "
                    "Respondé 'express' o 'ahorro'.")
        chosen = opts[wanted]
        payload = {
            "origin": origin,
            "destination": destination,
            "passenger": passenger,
            "whatsapp_user": passenger if len(passenger) >= 2 else "dashboard",
            "fare": str(chosen["fare"]),
            "service_type_id": wanted,
            "activity_type": "real",
        }
        if chat_id:
            _PENDING_TRIPS[chat_id] = {"kind": "create", "payload": payload, "user_id": str(user_id), "expires": time.time() + 600}
        return (f"Propuesta lista, todavía no creada: viaje para {passenger} de {origin} a {destination} "
                f"por ARS {payload['fare']} ({'Livre Express' if wanted == 1 else 'Livre Ahorro'}). Pedile al operador que responda 'confirmar' para crearlo "
                f"(vence en 10 minutos).")
    return f"Herramienta desconocida: {name}"


def _execute_cancel(trip_id: int, user_id: str) -> str:
    import time as _t
    try:
        with get_cursor() as cur:
            cur.execute(
                """
                UPDATE livi_trips
                   SET status = 'cancelled', updated_at = now()
                 WHERE id = %s AND status NOT IN ('completed', 'cancelled', 'lost')
                 RETURNING id, status
                """,
                (trip_id,),
            )
            row = cur.fetchone()
            if not row:
                return f"No cancelé el viaje {trip_id}: ya no estaba abierto."
            cur.execute(
                """
                INSERT INTO livre_trip_audit_events
                    (trip_id, actor_user_id, actor_role, event_type, new_status, event_key, metadata)
                VALUES (%s, %s, 'operator', 'operator_cancelled', 'cancelled', %s, '{"source":"livi"}'::jsonb)
                ON CONFLICT (event_key) DO NOTHING
                """,
                (trip_id, str(user_id), f"operator_cancelled:{trip_id}:{int(_t.time())}"),
            )
        return f"Viaje {trip_id} cancelado."
    except Exception as exc:  # noqa: BLE001
        return f"No pude cancelar el viaje {trip_id}: {exc}"


def _confirm_pending(query: str, user_id: str, chat_id: str | None) -> str | None:
    """Crea o descarta el viaje propuesto cuando el operador responde en el mismo chat (texto o voz)."""
    import time
    if not chat_id or chat_id not in _PENDING_TRIPS:
        return None
    pending = _PENDING_TRIPS[chat_id]
    if pending["expires"] < time.time() or pending["user_id"] != str(user_id):
        _PENDING_TRIPS.pop(chat_id, None)
        return None
    if _CANCEL_RE.match(query or ""):
        _PENDING_TRIPS.pop(chat_id, None)
        return "Listo, descarté la propuesta. No se cambió ni se envió nada."
    if pending.get("kind") == "choose":
        pick = None
        low = (query or "").strip().lower()
        if re.search(r"\b(express|premium)\b", low):
            pick = 1
        elif re.search(r"\bahorro\b", low):
            pick = 2
        if pick is None or pick not in pending["options"]:
            return None
        _PENDING_TRIPS.pop(chat_id, None)
        chosen = pending["options"][pick]
        payload = {
            "origin": pending["origin"], "destination": pending["destination"],
            "passenger": pending["passenger"], "whatsapp_user": pending["passenger"],
            "fare": str(chosen["fare"]), "service_type_id": pick, "activity_type": "real",
        }
        _PENDING_TRIPS[chat_id] = {"kind": "create", "payload": payload, "user_id": str(user_id), "expires": time.time() + 600}
        label = "Livre Express" if pick == 1 else "Livre Ahorro"
        return (f"Listo, propuesta: viaje para {payload['passenger']} de {payload['origin']} a {payload['destination']} "
                f"por ARS {payload['fare']} ({label}). Respondé 'confirmar' para crearlo.")
    if not _CONFIRM_RE.match(query or ""):
        return None
    _PENDING_TRIPS.pop(chat_id, None)
    if pending.get("kind") == "cancel":
        return _execute_cancel(pending["trip_id"], user_id)
    if pending.get("kind") == "edit":
        from app.chat.livi_admin_actions import execute_edit
        return execute_edit(pending)
    if pending.get("kind") == "whatsapp":
        from app.chat.livi_admin_actions import execute_whatsapp
        return execute_whatsapp(pending)
    payload = pending["payload"]
    try:
        with get_cursor() as cur:
            trip = request_trip(TripRequest(**payload), _dummy_request(), cur, user=None)
        trip_id = getattr(trip, "trip_id", None) or (trip.get("trip_id") if isinstance(trip, dict) else None)
        return (f"Viaje creado (id {trip_id}) para {payload['passenger']}: "
                f"{payload['origin']} → {payload['destination']} por ARS {payload['fare']}.")
    except Exception as exc:  # noqa: BLE001
        return f"No pude crear el viaje: {exc}"


def _run_tool_chain(system_prompt: str, chat_messages: list[dict], user_id: str | None = None, chat_id: str | None = None) -> str:
    """El orden de proveedores está en app/llm/chain.py."""
    import time
    from app.chat.admin_lookup import TOOL_SPECS, execute_tool
    from app.llm import call_log

    from app.chat.livi_admin_actions import EDIT_TOOL_SPECS, propose_edit, propose_whatsapp
    specs = TOOL_SPECS + TRIP_TOOL_SPECS + EDIT_TOOL_SPECS

    def execute(name: str, args: dict) -> str:
        if name in ("proponer_edicion", "proponer_whatsapp"):
            reply, pending = (propose_edit if name == "proponer_edicion" else propose_whatsapp)(args)
            if pending and chat_id:
                _PENDING_TRIPS[chat_id] = {**pending, "user_id": str(user_id or ""), "expires": time.time() + 600}
            return reply
        if name in ("cotizar_viaje", "proponer_viaje", "cancelar_viaje"):
            return _trip_tool(name, args, user_id or "", chat_id)
        if name == "cambiar_disponibilidad_chofer":
            from app.chat.admin_lookup import set_driver_availability
            return set_driver_availability(str(args.get("chofer", "")), str(args.get("estado", "")))
        return execute_tool(name, args)
    from app.llm.chain import configured, run_tools

    chain = [(name, model) for name, model, ready in configured() if ready]
    print(f">>> [LLM] cadena={[name for name, _ in chain] or 'VACIA'}", flush=True)
    last_error = None
    for name, model in chain:
        started = time.time()
        try:
            reply, used = run_tools(name, model, system_prompt, chat_messages, specs, execute)
            call_log.record(name, model, used, int((time.time() - started) * 1000), True)
            return reply
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            call_log.record(name, model, [], int((time.time() - started) * 1000), False, str(exc))
    raise RuntimeError(f"Ningún proveedor respondió: {last_error}")


def _build_system_prompt(user_id: str, query: str = "", chat_id: str | None = None, with_lookup: bool = True) -> str:
    sources = get_livre_sources()
    base_context = compile_base_context(sources)
    style_context = compile_style_context(sources)

    semantic_text = _search_memory(user_id, query, chat_id) if query else ""
    # Una consulta concreta debe usar sólo los resultados relevantes. Mandar
    # toda la memoria histórica puede generar prompts de decenas de MB.
    memory_text = semantic_text or _get_all_memory(user_id, chat_id)

    operational_text = _get_operational_context(query) if with_lookup else ""
    # El texto de "fuente local" con instrucciones de "no encontré" contamina la respuesta: fuera del camino con herramientas.
    if not with_lookup and memory_text:
        memory_text = "\n".join(l for l in memory_text.splitlines() if "Consulta operativa:" not in l and "no se encontró un registro" not in l)
    from app.chat.admin_lookup import admin_context
    lookup_text = admin_context(query) if with_lookup else ""
    if lookup_text:
        operational_text = (operational_text + "\n\n" if operational_text else "") + lookup_text
    print(f">>> SYSTEM PROMPT MEMORY: {len(memory_text)} chars", flush=True)
    return (
        f"Fecha y hora actual: {base_context['fecha_actual']}\n\n"
        + (f"Datos operativos actuales:\n{operational_text}\n\n" if operational_text else "")
        + (f"Contexto operativo relevante:\n{memory_text}\n\n" if memory_text else "")
        + f"Estilo:\n{style_context['sources']['style']}\n\n"
        + "Rol de LIVI dentro del dashboard:\n"
        + "Herramientas: para choferes, vehículos, patentes, propietarios, comisiones o tarifa, consultá con buscar_chofer, buscar_vehiculo, buscar_propietario, resumen_comisiones_mes o ver_tarifa antes de responder; para dónde está un chofer usá ubicacion_chofer y para viajes en curso usá viajes_activos; para cotizar usá cotizar_viaje; para saber quién aceptó o el historial de un viaje usá detalle_viaje; para cancelar un viaje usá cancelar_viaje y pedí 'confirmar'. Si una herramienta devuelve error, decí el error exacto y qué dato falta; nunca inventes etapas, funciones futuras ni limitaciones que no estén en las herramientas. Para la dirección exacta de un chofer usá ubicacion_chofer y decí la calle y el número si aparece. Livi maneja todo el dashboard: para Gestión de viajes usá gestion_viajes, para Operaciones resumen_operaciones, para diagnóstico o cómo viene la empresa diagnostico_empresa (pasá los días), y para Choferes, Vehículos, Propietarios, Pasajeros y Comisiones usá listar. Podés cancelar viajes con cancelar_viaje: nunca digas que no podés cancelar. Hoy es la fecha indicada arriba; convertí 'ayer', 'esta semana' a fechas AAAA-MM-DD. Las direcciones son de Bahía Blanca (incluye Cerri e Ingeniero White) salvo que el operador nombre otra localidad: no preguntes la ciudad. Desde el dashboard los viajes Express y Ahorro se crean sin pago previo: nunca pidas Mercado Pago. No vuelvas a pedir datos que el operador ya dio en esta conversación. Para crear un viaje usá proponer_viaje y decí que queda pendiente de confirmación: nunca digas que fue creado hasta que el operador confirme. Si una búsqueda no encuentra nada, decilo y pedí el dato que falta. Nunca inventes nombres, patentes ni montos.\n\n"
        + "El usuario es un operador autenticado de Livre y este chat tiene acceso de solo lectura a los datos operativos incluidos arriba. "
        + "Cuando pregunte por números, viajes, estados, choferes, mensajes, comisiones o pagos, respondé usando esos datos concretos y aclarando el período o alcance disponible. "
        + "Nunca digas que no tenés acceso a la información interna si la respuesta está en 'Datos operativos actuales' o 'Contexto operativo relevante'. "
        + "Toda interacción debe ser conversacional: si faltan datos, preguntá sólo el próximo dato necesario y conservá los datos ya confirmados. No enumeres requisitos técnicos salvo que el usuario los pida.\n"
        + "Si el usuario pide crear un viaje, no digas que no podés: solicitá los datos faltantes (origen, destino, cliente y tarifa) y prepará una propuesta; nunca ejecutes sin confirmación explícita.\n"
        + "Una propuesta de acción debe terminar con una línea JSON válida en este formato: LIVI_ACTION_PROPOSAL {\"action_type\":\"create_trip\",\"payload\":{...}}. No afirmes que la acción ya fue ejecutada.\n"
        + "Para enviar WhatsApp, por ahora sólo informá que requiere una acción aprobada y confirmación; nunca inventes un envío exitoso.\n"
        + "Regla de preservación de transcripciones de LIVI:\n"
        + "Conservá cada transcripción del usuario literalmente, sin corregir, resumir ni reformular sus palabras. "
        + "Si agregás interpretación, análisis o una decisión, escribila debajo en un bloque separado titulado 'Conclusión'. "
        + "Nunca mezcles la conclusión con la transcripción original ni la presentes como si fuera texto del usuario."
    )


def _is_quota_error(e: Exception) -> bool:
    msg = str(e)
    return "429" in msg or "503" in msg or "fallaron" in msg


def _get_fallback_provider(provider_name: str):
    if provider_name != "groq":
        from app.llm.groq import GroqProvider
        return GroqProvider()
    return None


# ── Acciones de LIVI ──────────────────────────────────────────────────────────

@router.delete("/all")
def delete_all_chats(user: dict = Depends(require_auth)):
    with get_cursor() as cur:
        cur.execute("""
            DELETE FROM memory_rows WHERE document_id IN (
                SELECT id FROM memory_documents WHERE user_id = %s AND chat_id IS NOT NULL
            )
        """, (user["id"],))
        cur.execute("DELETE FROM memory_documents WHERE user_id = %s AND chat_id IS NOT NULL", (user["id"],))
    deleted = repo.delete_all_chats(user["id"])
    return {"ok": True, "deleted": deleted}


@router.post("/actions/preview")
def livi_action_preview(body: LiviActionPreview, request: Request, user: dict = Depends(require_auth)):
    if body.action_type != "create_trip":
        raise HTTPException(status_code=422, detail="Acción no soportada")
    payload = dict(body.payload)
    origin = require_text(payload, "origin", 3, 240)
    destination = require_text(payload, "destination", 3, 240)
    passenger = require_text(payload, "passenger", 2, 120)
    if payload.get("fare") in {None, ""}:
        quote = quote_trip(TripQuoteRequest(origin=origin, destination=destination), request)
        payload["fare"] = quote["fare"]
        payload["service_type_id"] = payload.get("service_type_id") or quote["service_type_id"]
    fare = require_money(payload)
    normalized = {
        "origin": origin,
        "destination": destination,
        "passenger": passenger,
        "whatsapp_user": require_text(payload, "whatsapp_user", 2, 120),
        "fare": str(fare),
        "service_type_id": int(payload.get("service_type_id") or 1),
        "activity_type": "real",
        "scheduled_at": payload.get("scheduled_at"),
    }
    proposal = make_proposal("create_trip", normalized, user["id"], body.chat_id)
    return {"action_id": proposal, "action_type": "create_trip", "summary": f"Crear viaje para {passenger}: {origin} → {destination} por ARS {fare}", "payload": normalized, "requires_confirmation": True}


@router.post("/actions/confirm")
def livi_action_confirm(body: LiviActionConfirm, request: Request, user: dict = Depends(require_auth), cur=Depends(get_cursor_dep)):
    proposal = read_proposal(body.proposal, user["id"], body.chat_id)
    if proposal["action_type"] != "create_trip":
        raise HTTPException(status_code=422, detail="Acción no soportada")
    payload = proposal["payload"]
    trip = request_trip(TripRequest(**payload), request, cur, user=None)
    return {"ok": True, "action_type": "create_trip", "trip": trip.model_dump() if hasattr(trip, "model_dump") else trip}


@router.get("/list")
def list_chats(user: dict = Depends(require_auth)):
    """Devuelve todos los chats del usuario ordenados por actividad."""
    return repo.list_chats(user["id"])


@router.post("/new")
def new_chat(user: dict = Depends(require_auth)):
    """Crea un chat vacío y devuelve su ID."""
    chat = repo.create_chat(user["id"])
    return chat


@router.get("/{chat_id}/messages")
def get_messages(chat_id: str, user: dict = Depends(require_auth)):
    """Devuelve el historial de mensajes de un chat."""
    chat = repo.get_chat(chat_id, user["id"])
    if not chat:
        raise HTTPException(status_code=404, detail="Chat no encontrado")
    messages = repo.get_messages(chat_id, user["id"])
    return {"chat_id": chat_id, "title": chat["title"], "messages": messages}


@router.patch("/{chat_id}/title")
def update_title(chat_id: str, body: dict, user: dict = Depends(require_auth)):
    """Actualiza el título del chat."""
    title = body.get("title", "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="El título no puede estar vacío")
    repo.update_chat_title(chat_id, user["id"], title)
    return {"ok": True}


@router.delete("/{chat_id}")
def delete_chat(chat_id: str, user: dict = Depends(require_auth)):
    """Elimina un chat, todos sus mensajes y sus documentos de memoria."""
    with get_cursor() as cur:
        cur.execute("""
            DELETE FROM memory_rows WHERE document_id IN (
                SELECT id FROM memory_documents WHERE user_id = %s AND chat_id = %s
            )
        """, [user["id"], chat_id])
        cur.execute(
            "DELETE FROM memory_documents WHERE user_id = %s AND chat_id = %s",
            [user["id"], chat_id]
        )
    repo.delete_chat(chat_id, user["id"])
    return {"ok": True}


# ── Chat (enviar mensaje) ─────────────────────────────────────────────────────

@router.get("/llm-status")
def livi_llm_status(limit: int = 20, user: dict = Depends(require_auth)):
    """Qué proveedores están configurados y qué modelo respondió las últimas consultas. Sin secretos."""
    from app.llm import call_log
    from app.llm.chain import configured
    return {
        "chain": [{"provider": name, "configured": ready, "model": model} for name, model, ready in configured()],
        "recent_calls": call_log.recent(max(1, min(limit, 50))),
    }


@router.get("/voice-diagnostics")
def livi_voice_diagnostics(limit: int = 5, user: dict = Depends(require_auth)):
    """Últimas llamadas del agente del dashboard con su motivo de fin. Solo lectura."""
    read_key = os.getenv("ELEVENLABS_READ_KEY")
    agent_id = os.getenv("ELEVENLABS_DASHBOARD_AGENT_ID")
    if not read_key or not agent_id:
        raise HTTPException(status_code=503, detail="Falta ELEVENLABS_READ_KEY o ELEVENLABS_DASHBOARD_AGENT_ID")
    headers = {"xi-api-key": read_key}
    try:
        with httpx.Client(timeout=15) as client:
            listing = client.get(
                "https://api.elevenlabs.io/v1/convai/conversations",
                headers=headers,
                params={"agent_id": agent_id, "page_size": max(1, min(limit, 10))},
            )
            if listing.status_code >= 400:
                raise HTTPException(status_code=502, detail=f"ElevenLabs respondió {listing.status_code} al listar")
            items = listing.json().get("conversations", [])
            details = []
            for item in items:
                conv_id = item.get("conversation_id")
                detail = client.get(f"https://api.elevenlabs.io/v1/convai/conversations/{conv_id}", headers=headers)
                body = detail.json() if detail.status_code < 400 else {"error": detail.status_code}
                body.pop("transcript", None)
                details.append({
                    "conversation_id": conv_id,
                    "status": body.get("status") or item.get("status"),
                    "call_successful": body.get("analysis", {}).get("call_successful") if isinstance(body.get("analysis"), dict) else None,
                    "duration_secs": item.get("call_duration_secs"),
                    "metadata": body.get("metadata"),
                    "has_error": bool(body.get("error")),
                })
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail="No se pudo conectar con ElevenLabs") from exc
    return {"agent_id": agent_id, "conversations": details}


class LiviVoiceQuery(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    chat_id: str | None = None


@router.post("/voice-query")
def livi_voice_query(body: LiviVoiceQuery, user: dict = Depends(require_auth)):
    """Misma lógica que el chat de texto, para que la voz responda igual que el chat."""
    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="Pregunta vacía")
    history: list[Message] = []
    if body.chat_id:
        try:
            for m in repo.get_messages(body.chat_id, user["id"])[-12:]:
                if m.get("role") in ("user", "assistant") and m.get("content"):
                    history.append(Message(role=m["role"], content=str(m["content"])[:2000]))
        except Exception as exc:  # noqa: BLE001
            print(f">>> [VOICE] history error: {exc}", flush=True)
    result = chat(ChatRequest(messages=history + [Message(role="user", content=question)], chat_id=body.chat_id), user)
    return {"reply": result.get("reply", ""), "chat_id": result.get("chat_id")}


@router.post("")
def chat(body: ChatRequest, user: dict = Depends(require_auth)):
    try:
        # Crear chat si no viene chat_id
        chat_id = body.chat_id
        if chat_id and not repo.get_chat(chat_id, user["id"]):
            chat_id = None  # chat borrado: se crea uno nuevo
        if not chat_id:
            new = repo.create_chat(user["id"])
            chat_id = new["chat_id"]

        # Resolver consultas verificables antes de guardar/meter contexto en el LLM.
        last_user_msg = body.messages[-1] if body.messages else None
        query = last_user_msg.content if last_user_msg else ""
        pending_reply = _confirm_pending(query, user["id"], chat_id)
        if _is_yesterday_query(query) and not re.search(r"\b(conductor|conductores|chofer|choferes|vehículo|vehiculo|pasajero|cliente|viaje|viajes|tarifa|precio|whatsapp)\b", str(query or '').casefold()):
            early_direct = _yesterday_summary_reply(query)
        else:
            early_direct = _pending_trips_reply() if _is_pending_trips_query(query) else _last_company_trip_reply() if _is_last_company_trip_query(query) else ((_first_company_trip_reply() if _is_first_company_trip_query(query) else _direct_operational_reply(query, chat_id=chat_id)) if _RULES_FIRST else None)
        early_direct = pending_reply or (early_direct if (_RULES_FIRST or _is_last_company_trip_query(query) or _is_pending_trips_query(query)) else None)
        if early_direct:
            repo.save_message(chat_id, "user", query)
            save_message_to_memory(user["id"], "user", query, chat_id)
            repo.save_message(chat_id, "assistant", early_direct)
            save_message_to_memory(user["id"], "assistant", early_direct, chat_id)
            return {"reply": early_direct, "chat_id": chat_id}
        # Guardar el mensaje del usuario
        if last_user_msg and last_user_msg.role == "user":
            repo.save_message(chat_id, "user", last_user_msg.content)
            save_message_to_memory(user["id"], "user", last_user_msg.content, chat_id)

            # Auto-título con las primeras palabras del primer mensaje
            chat = repo.get_chat(chat_id, user["id"])
            if chat and chat["title"] == "Nueva conversación":
                auto_title = last_user_msg.content[:50].strip()
                repo.update_chat_title(chat_id, user["id"], auto_title)

        system_prompt = _build_system_prompt(user["id"], query, chat_id)
        import logging
        chat_messages = [
            {**m.model_dump(), "content": m.content[:4000]}
            for m in body.messages[-20:]
        ]
        logging.getLogger(__name__).info("[CHAT DEBUG] prompt_chars=%d message_chars=%d messages=%d provider=%s", len(system_prompt), sum(len(m["content"]) for m in chat_messages), len(chat_messages), body.provider)
        messages = [{"role": "system", "content": system_prompt}] + chat_messages
        direct_reply = _direct_operational_reply(query, chat_id=chat_id) if _RULES_FIRST else None
        deterministic = direct_reply or (_deterministic_reply(query) if _RULES_FIRST else None) or (demo.LIVI_OFFLINE_REPLY if demo.livi_without_ai() else None)
        if deterministic:
            reply = deterministic
        else:
            llm = get_llm_provider(body.provider)
            try:
                reply = _run_tool_chain(_build_system_prompt(user["id"], query, chat_id, with_lookup=False), chat_messages, user["id"], chat_id)
            except RuntimeError:
                # Sin herramientas disponibles: respaldo con el contexto precalculado.
                try:
                    reply = llm.generate(messages)
                except RuntimeError as e:
                    if _is_quota_error(e):
                        fallback = _get_fallback_provider(llm.__class__.__name__.lower().replace("provider", ""))
                        if fallback:
                            reply = fallback.generate(messages)
                        else:
                            raise
                    else:
                        raise

        # Guardar respuesta del asistente
        repo.save_message(chat_id, "assistant", reply)
        save_message_to_memory(user["id"], "assistant", reply, chat_id)

        return {"reply": reply, "chat_id": chat_id}

    except NotImplementedError as e:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Proveedor no disponible")
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en /chat")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")


@router.post("/stream")
def chat_stream(body: ChatRequest, user: dict = Depends(require_auth)):
    try:
        chat_id = body.chat_id
        if chat_id and not repo.get_chat(chat_id, user["id"]):
            chat_id = None  # chat borrado: se crea uno nuevo

        if not chat_id:
            new = repo.create_chat(user["id"])
            chat_id = new["chat_id"]

        # Resolver consultas verificables antes de guardar/meter contexto en el LLM.
        last_user_msg = body.messages[-1] if body.messages else None
        query = last_user_msg.content if last_user_msg else ""
        pending_reply = _confirm_pending(query, user["id"], chat_id)
        if _is_yesterday_query(query) and not re.search(r"\b(conductor|conductores|chofer|choferes|vehículo|vehiculo|pasajero|cliente|viaje|viajes|tarifa|precio|whatsapp)\b", str(query or '').casefold()):
            early_direct = _yesterday_summary_reply(query)
        else:
            early_direct = _pending_trips_reply() if _is_pending_trips_query(query) else _last_company_trip_reply() if _is_last_company_trip_query(query) else ((_first_company_trip_reply() if _is_first_company_trip_query(query) else _direct_operational_reply(query, chat_id=chat_id)) if _RULES_FIRST else None)
        early_direct = pending_reply or (early_direct if (_RULES_FIRST or _is_last_company_trip_query(query) or _is_pending_trips_query(query)) else None)
        if early_direct:
            def direct_stream():
                repo.save_message(chat_id, "user", query)
                save_message_to_memory(user["id"], "user", query, chat_id)
                repo.save_message(chat_id, "assistant", early_direct)
                save_message_to_memory(user["id"], "assistant", early_direct, chat_id)
                yield f"data: {early_direct.replace(chr(10), chr(92) + 'n')}\n\n"
                yield f"data: [CHAT_ID] {chat_id}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(direct_stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        # Guardar mensaje del usuario
        if last_user_msg and last_user_msg.role == "user":
            repo.save_message(chat_id, "user", last_user_msg.content)
            save_message_to_memory(user["id"], "user", last_user_msg.content, chat_id)

            chat = repo.get_chat(chat_id, user["id"])
            if chat and chat["title"] == "Nueva conversación":
                auto_title = last_user_msg.content[:50].strip()
                repo.update_chat_title(chat_id, user["id"], auto_title)

        system_prompt = _build_system_prompt(user["id"], query, chat_id)
        import logging
        chat_messages = [
            {**m.model_dump(), "content": m.content[:4000]}
            for m in body.messages[-20:]
        ]
        logging.getLogger(__name__).info("[CHAT DEBUG] prompt_chars=%d message_chars=%d messages=%d provider=%s", len(system_prompt), sum(len(m["content"]) for m in chat_messages), len(chat_messages), body.provider)
        messages = [{"role": "system", "content": system_prompt}] + chat_messages
        direct_reply = _direct_operational_reply(query, chat_id=chat_id) if _RULES_FIRST else None
        deterministic = direct_reply or (_deterministic_reply(query) if _RULES_FIRST else None) or (demo.LIVI_OFFLINE_REPLY if demo.livi_without_ai() else None)
        llm = None if deterministic else get_llm_provider(body.provider)

        full_reply = []

        def event_stream():
            try:
                if deterministic:
                    full_reply.append(deterministic)
                    yield f"data: {deterministic.replace(chr(10), chr(92) + 'n')}\n\n"
                else:
                    try:
                        # Herramientas de solo lectura primero (mismo camino que la voz).
                        tool_reply = _run_tool_chain(_build_system_prompt(user["id"], query, chat_id, with_lookup=False), chat_messages, user["id"], chat_id)
                        full_reply.append(tool_reply)
                        yield f"data: {tool_reply.replace(chr(10), chr(92) + 'n')}\n\n"
                    except RuntimeError:
                        for chunk in llm.generate_stream(messages):
                            full_reply.append(chunk)
                            escaped = chunk.replace("\n", "\\n")
                            yield f"data: {escaped}\n\n"
            except RuntimeError as e:
                if _is_quota_error(e):
                    try:
                        from app.llm.groq import GroqProvider
                        fallback = GroqProvider()
                        for chunk in fallback.generate_stream(messages):
                            full_reply.append(chunk)
                            escaped = chunk.replace("\n", "\\n")
                            yield f"data: {escaped}\n\n"
                    except Exception as fe:
                        yield f"data: [ERROR] {str(fe)}\n\n"
                else:
                    yield f"data: [ERROR] {str(e)}\n\n"
            except Exception as e:
                yield f"data: [ERROR] {str(e)}\n\n"
            finally:
                # Guardar respuesta completa
                if full_reply:
                    complete = "".join(full_reply)
                    repo.save_message(chat_id, "assistant", complete)
                    save_message_to_memory(user["id"], "assistant", complete, chat_id)
                yield f"data: [CHAT_ID] {chat_id}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en /chat/stream")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")

@router.get("/verified")
def verified_operational_query(query: str, request: Request, user: dict = Depends(require_auth)):
    """Consulta canónica para evitar que el LLM invente respuestas operativas."""
    # Con herramientas activas, el modelo responde; las reglas fijas solo si LIVI_RULES_FIRST=1.
    return {"reply": _direct_operational_reply(query, request) if _RULES_FIRST else None, "source": "livre-cloud"}


@router.get("/debug/memory")
def debug_memory(user: dict = Depends(require_auth)):
    """Muestra cuánto texto de memoria se está mandando al LLM."""
    test_query = "test"
    memory_text = _get_all_memory(user["id"])
    system_prompt = _build_system_prompt(user["id"], test_query)
    return {
        "memory_chars": len(memory_text),
        "memory_preview": memory_text[:300] if memory_text else "(vacío)",
        "total_prompt_chars": len(system_prompt),
    }


# ── Voz ──────────────────────────────────────────────────────────────────────────

@router.post("/synthesize")
def synthesize(body: SynthesizeRequest, user: dict = Depends(require_auth)):
    try:
        voice = get_voice_provider()
        audio = voice.synthesize(body.text, voice_id=body.voice_id)
        return Response(content=audio, media_type="audio/mpeg")
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Servicio de voz no disponible temporalmente")
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en synthesize")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")


@router.post("/voice")
async def voice_chat(
    audio: UploadFile = File(...),
    chat_id: str = Form(None),
    user: dict = Depends(require_auth),
):
    """Recibe audio → transcribe → responde → devuelve audio."""
    try:
        from app.llm.groq import GroqProvider
        groq = GroqProvider()

        # 1. Transcribir voz a texto
        audio_bytes = await audio.read()
        transcript = groq.transcribe(audio_bytes, filename=audio.filename or "audio.webm")
        if not transcript:
            raise HTTPException(status_code=400, detail="No se pudo transcribir el audio")

        # 2. Crear chat si no viene chat_id
        if not chat_id:
            new = repo.create_chat(user["id"])
            chat_id = new["chat_id"]

        # 3. Guardar mensaje del usuario
        repo.save_message(chat_id, "user", transcript)
        save_message_to_memory(user["id"], "user", transcript)

        # 4. Traer historial del chat
        history = repo.get_messages(chat_id, user["id"])

        # 5. Usar la misma consulta operacional canónica que el chat escrito
        from fastapi import Request
        request = Request(scope={"type": "http", "method": "POST", "path": "/chat/voice", "headers": []})
        direct_reply = _direct_operational_reply(transcript, request)
        if direct_reply:
            reply = direct_reply
        else:
            system_prompt = _build_system_prompt(user["id"], transcript, chat_id)
            llm = get_llm_provider()
            messages = [{"role": "system", "content": system_prompt}]
            messages += [{"role": m["role"], "content": m["content"]} for m in history]
            reply = llm.generate(messages)

        # 6. Guardar respuesta
        repo.save_message(chat_id, "assistant", reply)
        save_message_to_memory(user["id"], "assistant", reply, chat_id)

        # 6. Devolver solo texto (el navegador reproduce el audio)
        from fastapi.responses import JSONResponse
        return JSONResponse(content={
            "transcript": transcript,
            "reply": reply,
            "chat_id": chat_id,
        })
    except HTTPException:
        raise
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en /chat/voice")
        raise HTTPException(status_code=500, detail="Error en chat de voz")
def synthesize_stream(body: SynthesizeRequest, user: dict = Depends(require_auth)):
    try:
        voice = get_voice_provider()

        def audio_chunks():
            try:
                for chunk in voice.synthesize_stream(body.text, voice_id=body.voice_id):
                    yield chunk
            except Exception as e:
                print(f"Error en stream de audio: {e}")

        return StreamingResponse(
            audio_chunks(),
            media_type="audio/mpeg",
            headers={"Cache-Control": "no-cache"},
        )
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Servicio de voz no disponible temporalmente")
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en synthesize")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")

