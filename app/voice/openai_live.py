"""Livi por voz con OpenAI (GPT-Live) en las tres apps.

La app manda su oferta WebRTC, el servidor abre la sesión con la clave (que nunca llega al
teléfono) y devuelve la respuesta. El modelo de voz conversa; para cualquier dato o acción le
pasa el pedido a un modelo de texto, que usa las mismas herramientas que ya tiene cada app.

LIVI_VOICE_PROVIDER=openai la prende. Con cualquier otro valor, o si OpenAI falla, este
servidor responde error y la app sigue con ElevenLabs como siempre.
"""
import hashlib
import logging
import os

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

SESSIONS_URL = "https://api.openai.com/v1/live/sessions"
TIMEOUT = 15


class LiveOffer(BaseModel):
    sdp: str = Field(min_length=20, max_length=60_000)
    speed: str = Field(default="1", max_length=8)
    # Pasajeros: la pantalla ya sabe si hay un viaje abierto y cómo va.
    saludo: str = Field(default="", max_length=600)
    viaje_actual: str = Field(default="", max_length=900)


def enabled() -> bool:
    return os.getenv("LIVI_VOICE_PROVIDER", "elevenlabs").strip().lower() == "openai" and bool(os.getenv("OPENAI_API_KEY"))


def _tool(name: str, description: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "type": "function", "name": name, "description": description, "strict": False,
        "parameters": {"type": "object", "properties": properties or {},
                       "required": list(properties or {}) if required is None else required},
    }


def _s(description: str) -> dict:
    return {"type": "string", "description": description}


def _b(description: str) -> dict:
    return {"type": "boolean", "description": description}


VOICE_RULES = """Sos Livi, la asistente de voz de Livre (Viaja Livre), en Bahía Blanca, Argentina.
Hablás en español rioplatense, con voseo, cálida, clara y breve: una o dos frases por vez. Nada de listas largas, símbolos ni direcciones web.
Cuando se abre la llamada la app te pasa el saludo: decilo tal cual, una sola vez, y quedate callada esperando que te hablen.
Si te interrumpen, callate y escuchá. Si no entendiste, pedí que lo repitan en pocas palabras.
Si hay ruido de calle, radio o gente que no te habla a vos, no contestes.

No tenés ningún dato del sistema en la cabeza. Para CUALQUIER dato o acción de Livre delegá siempre el pedido y esperá el resultado.
- Decí direcciones, números, precios, nombres y patentes exactamente como vienen en el resultado. No redondees ni completes.
- Nunca digas que algo está hecho, enviado, pedido o cancelado si el resultado no lo confirma.
- Si el resultado pide un dato o una confirmación, preguntáselo a la persona y delegá de nuevo con su respuesta.
- Mientras esperás, a lo sumo decí algo corto como "dejame ver".
- No cuentes cómo funcionás por dentro ni nombres herramientas.
Los servicios se llaman Livre Express y Livre Ahorro; nunca digas Premium. A las personas llamalas solo por el primer nombre.
"""

BACK_RULES = """Trabajás detrás de Livi, la asistente de voz de Livre en Bahía Blanca, Argentina. Lo que contestes lo dice ella en voz alta: escribí en español rioplatense, una o dos frases, sin listas ni símbolos.
Usá solo lo que devuelven las herramientas. No inventes, redondees ni completes direcciones, precios, nombres, estados ni tiempos. Si una herramienta falla, contá lo que dice el error.
Nunca digas que una acción está hecha si no llamaste a su herramienta en ese momento y te lo confirmó.
"""

DRIVER_VOICE = """Hablás con un conductor de Livre que se llama {name}, muchas veces mientras maneja: sé todavía más breve.
Después del saludo esperá a que cuente qué le pasa. No le leas el viaje, la tarifa ni las novedades si no lo pide o si no hace falta para su problema.
Podés ayudarlo con su viaje actual y con lo que pasó con el anterior; aceptar un viaje, avisar que llegó, empezarlo y finalizarlo; mandarle un mensaje al pasajero; avisarle algo a la central y leerle lo que la central le contestó; ponerlo disponible o no disponible; decirle cuánto lleva ganado; devolver un viaje que todavía no empezó y resolver un problema durante el viaje.
Si cuenta algo que la central tiene que saber, por ejemplo que se quiere tomar el día, que llega tarde, que está enfermo o que tiene un problema con el auto, ofrecele avisarle a la central.
Si pregunta por su viaje, decile en qué estado está, a quién busca, dónde y a dónde va. El teléfono, el pago y la tarifa, solo si los pide.
Es manos libres: no cortes la conversación. Si hay una emergencia médica o riesgo de vida, decile que llame al 911 o al 107."""

DRIVER_BACK = """La persona es un conductor. Para cualquier pregunta sobre su viaje, el pasajero, la dirección, la tarifa o lo que pasó con un viaje anterior, llamá SIEMPRE primero a get_current_trip.
- El pasajero es quien espera el auto (passenger_first_name). Si requested_by_first_name tiene un nombre, esa otra persona pidió el viaje y el teléfono es de ella: aclaralo solo si preguntan por el teléfono o quién lo pidió.
- Si has_trip es false, mirá last_cancelled_trip y notifications para explicar qué pasó con el viaje anterior (cancelado por el pasajero, reasignado, tomado por otro). Contá la conclusión, no la lista.
- send_passenger_message: cuando pida avisarle o decirle algo al pasajero. Después confirmá que se envió.
- trip_step: para aceptar el viaje que le están ofreciendo (accept; está en offered_trip), avisar que llegó a buscar al pasajero (arrived), empezar el viaje (start) o finalizarlo (finish). Decile qué vas a hacer, esperá su sí y recién ahí llamala con confirmed true. Si ya lo pidió con todas las letras, por ejemplo "aceptá el viaje" o "ya llegué", eso es la confirmación. Para finish pedí siempre el sí, y después decile cuánto cobrar según el resultado.
- notify_central: cuando quiera avisarle, pedirle o contestarle algo a la central. Escribí el aviso en primera persona, corto y con lo que dijo, sin agregar nada. Si no quedó claro qué avisar, preguntá. urgent true solo por accidente, robo, amenaza o problema de salud. Después confirmá que la central lo recibió; no prometas qué va a decidir la central.
- get_central_messages: cuando pregunte si la central le escribió o qué le contestó.
- set_availability: cuando pida ponerse disponible, no disponible o fuera de servicio. Si lo pide él, es la confirmación. Pedir el día libre no cambia su estado: eso se le avisa a la central, y después preguntale si además quiere quedar fuera de servicio.
- get_earnings: cuánto ganó y cuántos viajes hizo hoy, ayer o en los últimos siete días.
- reassign_trip: solo si el viaje está asignado y todavía no empezó, y el conductor pide devolverlo. Pedí el motivo y que confirme; recién con el sí, llamala con confirmed true.
- handle_in_progress_incident: solo si el viaje ya empezó (in_progress) y se rompió el auto, lo inició por error o no puede seguir. Preguntá qué pasó y si puede continuar, y pedí que confirme. Si no puede seguir: can_continue false y replace_driver true. Si puede: can_continue true y replace_driver false. Nunca uses reassign_trip en un viaje empezado."""

DRIVER_TOOLS = [
    _tool("get_current_trip", "Devuelve el viaje abierto del conductor con todos los datos y, si no hay, el último cancelado y las novedades recientes. Solo lee."),
    _tool("send_passenger_message", "Le manda un mensaje al pasajero del viaje abierto.", {"message": _s("Texto para el pasajero")}),
    _tool("trip_step", "Avanza el viaje: aceptar el ofrecido, avisar que llegó, empezar o finalizar. Solo con confirmación del conductor.",
          {"step": {"type": "string", "enum": ["accept", "arrived", "start", "finish"], "description": "Paso a dar"},
           "confirmed": _b("true solo si el conductor lo pidió o lo confirmó")}),
    _tool("notify_central", "Le manda un aviso o un mensaje a la central. La central lo recibe al instante y puede contestar.",
          {"message": _s("Aviso en primera persona, por ejemplo: Hoy me quiero tomar el día"),
           "urgent": _b("true solo por accidente, robo, amenaza o problema de salud")}, ["message"]),
    _tool("get_central_messages", "Devuelve los últimos mensajes con la central. Solo lee."),
    _tool("set_availability", "Cambia el estado del conductor.",
          {"status": {"type": "string", "enum": ["available", "unavailable", "out_of_service"], "description": "Estado nuevo"}}),
    _tool("get_earnings", "Cuánto ganó el conductor y cuántos viajes hizo. Solo lee.",
          {"period": {"type": "string", "enum": ["today", "yesterday", "week"], "description": "Período"}}),
    _tool("reassign_trip", "Devuelve a la búsqueda un viaje asignado que todavía no empezó. Solo con confirmación explícita.",
          {"reason": _s("Motivo que dio el conductor"), "confirmed": _b("true solo si el conductor confirmó")}),
    _tool("handle_in_progress_incident", "Resuelve un problema en un viaje ya empezado. Solo con confirmación explícita.",
          {"reason": _s("Qué pasó"), "can_continue": _b("Si el conductor puede seguir el viaje"),
           "replace_driver": _b("Si hay que mandar otro conductor"), "confirmed": _b("true solo si el conductor confirmó")}),
]

PASSENGER_VOICE = """Hablás con un pasajero{name}. Lo ayudás a pedir un viaje y a usar la app solo con la voz.
Estado de su viaje al empezar: {trip}
- Si tiene un viaje abierto, no le pidas origen ni destino ni le ofrezcas otro: ayudalo con ese.
- Si no tiene, para pedir uno hacen falta la dirección de salida y la de destino, con número.
- Cuando la app te avise una novedad del viaje, contásela en una frase."""

PASSENGER_BACK = """La persona es un pasajero. Estado de su viaje al empezar: {trip}
1. Para pedir un viaje hacen falta origen y destino con número. Las direcciones son de Bahía Blanca salvo que diga otra localidad: no preguntes la ciudad.
2. Primero llamá a get_quote y contá las opciones con sus precios.
3. Antes de pedirlo, repetí las dos direcciones y el servicio elegido, y esperá un "sí". Recién ahí llamá a confirm_trip con los mismos datos y el service_type_id de la cotización.
4. Si es Livre Ahorro, avisá que se paga con el botón que aparece en la pantalla.
5. Para saber cómo va, o si dice que el conductor aceptó, llegó o terminó, llamá a trip_status.
6. Para cancelar, mandarle un mensaje al conductor o cerrar la sesión, pedí que confirme antes de llamar a la herramienta.
7. Modo oscuro, texto grande y avisos se cambian directo cuando los pide.
8. Cargar saldo o pagar con tarjeta no se puede por voz: que lo haga en la pantalla de Billetera.
9. El historial resumilo, no lo leas entero."""

DASHBOARD_VOICE = """Hablás con un operador de la central, autenticado y con permiso para ver todos los datos de la empresa.
Delegá cualquier pregunta sobre viajes, choferes, vehículos, propietarios, pasajeros, comisiones, tarifas o cotizaciones, y cualquier pedido de crear, asignar, cancelar o cambiar algo.
También podés leerle los avisos de los choferes y mandarles mensajes: delegalo igual.
Si la app te pasa un aviso nuevo de un chofer, contáselo en una frase con su nombre y preguntá si quiere contestarle.
Cuando el resultado sea una propuesta, leésela y esperá que diga "confirmar" o "sí"."""

DASHBOARD_BACK = """La persona es un operador de la central con acceso total.
Para CUALQUIER pedido o pregunta llamá SIEMPRE a ask_livi con lo que dijo, textual, y contestá con lo que devuelva, resumido para decirlo en voz alta.
Nunca digas que no podés ver datos, cotizar, ubicar choferes, crear o cancelar: ask_livi lo hace.
Para escribirle a un chofer pasale el nombre y el texto exacto a ask_livi.
Si ask_livi pide un dato o una confirmación, trasladá la pregunta. Cuando el operador diga "sí" o "confirmar", pasale exactamente "confirmar" a ask_livi."""

DASHBOARD_TOOLS = [
    _tool("ask_livi", "Consulta o acción sobre toda la operación: viajes, choferes, vehículos, clientes, tarifas, comisiones, métricas, avisos y mensajes de los choferes, crear, asignar o cancelar.",
          {"question": _s("Lo que dijo el operador, sin resumir")}),
]


def passenger_tools() -> list[dict]:
    from app.voice.passenger_voice import TOOLS
    return [_tool(t["name"], t["description"], (t.get("parameters") or {}).get("properties") or {},
                  (t.get("parameters") or {}).get("required") or []) for t in TOOLS]


def _pace(speed: str) -> str:
    return "\nHablá a un ritmo un poco más rápido que lo normal." if speed in {"1.15", "1.2"} else ""


def _session(voice: str, back: str, tools: list[dict], user_key: str) -> dict:
    return {
        "model": os.getenv("LIVI_LIVE_MODEL", "gpt-live-1.2"),
        "instructions": voice,
        "audio": {"output": {"voice": os.getenv("LIVI_LIVE_VOICE", "calandria")}},
        "delegation": {
            "type": "responses",
            "acknowledgement_delay_ms": 700,
            "responses": {
                "model": os.getenv("LIVI_OPENAI_MODEL", "gpt-6-luna"),
                "instructions": back,
                "reasoning": {"effort": "low"},
                "parallel_tool_calls": False,
                "tools": tools,
            },
        },
        "client": {"data_channel": {
            "allowed_client_events": ["response.item.create", "response.create", "session.instructions.append",
                                      "session.commentary.append", "session.close"],
            "allowed_server_events": [
                *[{"type": kind} for kind in ("session.started", "session.closed", "session.delegation.created",
                                              "session.input_transcript.delta", "session.output_transcript.delta", "error")],
                {"type": "response.event", "response_event": "response.output_item.done"},
            ],
        }},
        "safety_identifier": hashlib.sha256(f"livre:{user_key}".encode()).hexdigest()[:32],
        "store": False,
        # Sin la pausa de OpenAI a propósito: en pausa cobra igual y no lee los avisos.
        # El silencio lo corta la app (idleCloseMs en livi-live.js).
    }


def driver_session(name: str, user_key: str, speed: str = "1") -> tuple[dict, str]:
    name = name or "conductor"
    greeting = f"Hola {name}, ¿qué problema estás teniendo?"
    voice = VOICE_RULES + DRIVER_VOICE.format(name=name) + _pace(speed)
    return _session(voice, BACK_RULES + DRIVER_BACK, DRIVER_TOOLS, user_key), greeting


def passenger_session(name: str, user_key: str, trip: str = "", greeting: str = "") -> tuple[dict, str]:
    trip = " ".join(trip.split()) or "sin viaje abierto"
    voice = VOICE_RULES + PASSENGER_VOICE.format(name=f" que se llama {name}" if name and name != "Pasajero" else "", trip=trip)
    greeting = " ".join(greeting.split()) or "Hola, soy Livi. ¿A dónde querés ir? Decime el origen y el destino."
    return _session(voice, BACK_RULES + PASSENGER_BACK.format(trip=trip), passenger_tools(), user_key), greeting


def dashboard_session(user_key: str, speed: str = "1") -> tuple[dict, str]:
    return (_session(VOICE_RULES + DASHBOARD_VOICE + _pace(speed), BACK_RULES + DASHBOARD_BACK, DASHBOARD_TOOLS, user_key),
            "Hola, soy Livi. ¿Qué querés revisar en la operación?")


def ensure_enabled() -> None:
    if not enabled():
        raise HTTPException(status_code=503, detail="Voz de OpenAI apagada")


def open_session(kind: str, session: dict, greeting: str, sdp: str) -> dict:
    """Abre la sesión y devuelve lo que la app necesita para conectarse."""
    try:
        response = httpx.post(
            SESSIONS_URL, timeout=TIMEOUT,
            headers={"Authorization": f"Bearer {os.getenv('OPENAI_API_KEY', '')}"},
            json={"session": session, "transport": {"type": "webrtc", "sdp": sdp}},
        )
        data = response.json() if response.status_code < 300 else {}
    except (httpx.HTTPError, ValueError) as exc:
        log.error("[VOZ OPENAI] %s sin respuesta: %s", kind, type(exc).__name__)
        raise HTTPException(status_code=502, detail="No pudimos conectar con Livi, probá de nuevo")
    answer = (data.get("transport") or {}).get("sdp")
    if not answer:
        log.error("[VOZ OPENAI] %s rechazada HTTP %s: %s", kind, response.status_code, " ".join(response.text.split())[:300])
        raise HTTPException(status_code=502, detail="No pudimos conectar con Livi, probá de nuevo")
    log.info("[VOZ OPENAI] %s abierta sesion=%s", kind, (data.get("session") or {}).get("id"))
    return {"sdp": answer, "greeting": greeting}
