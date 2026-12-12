"""Agrega al prompt del agente de WhatsApp las reglas de viaje abierto y nombre del pasajero.

Con LIVI_PATCH_WHATSAPP_PROMPT=1 agrega (una sola vez, idempotente) un bloque al prompt
del agente ELEVENLABS_AGENT_ID. Usa las variables dinámicas que devuelve /elevenlabs/initiation.
"""
import os
import httpx

MARKER = "[LIVRE-OPEN-TRIP-RULES]"
RULES = f"""
{MARKER}
Variables de esta conversación: nombre del pasajero = {{{{livre_passenger_name}}}}; viaje abierto = {{{{livre_open_trip_id}}}} (estado: {{{{livre_open_trip_status}}}}).
- Si el pasajero tiene nombre, saludalo por su nombre. Nunca digas que no sabés cómo se llama si la variable tiene valor.
- IGNORÁ la variable livre_open_trip_id y livre_open_trip_status: pueden estar desactualizadas. Nunca digas que hay o no hay viaje según esas variables ni según lo que dijiste antes.
- Si la herramienta consultar_viaje_activo dice que hay un viaje activo, el pasajero ya tiene un viaje abierto: NO le pidas origen ni destino, NO le ofrezcas un viaje nuevo y NO cotices. Decile el estado del viaje y preguntale si quiere avisarle algo al chofer.
- Cuando el pasajero pida avisar, escribir o decirle algo al chofer (por ejemplo "podés avisarle al chofer que estoy en la esquina"), llamá SIEMPRE a la herramienta send_driver_message con message = el texto exacto del mensaje y whatsapp_phone = {{{{system__caller_id}}}}, y después confirmale que se envió. No respondas sin llamarla.
- Si el pasajero escribe algo que no es un viaje ni un mensaje para el chofer, preguntá en qué lo podés ayudar, sin volver a empezar el pedido de viaje.
- NUNCA des coordenadas, latitud, longitud, enlaces de Google Maps ni la ubicación exacta del vehículo o del chofer. Si pide la ubicación o las coordenadas, pasale SOLO el link de seguimiento web del viaje, obtenido de la herramienta de estado del viaje.
- El número de WhatsApp de este pasajero es {{{{system__caller_id}}}}. Antes de decir si tiene o no un viaje, y antes de pedir un viaje nuevo, llamá SIEMPRE a la herramienta consultar_viaje_activo pasando whatsapp_phone con ese número, y basate solo en su respuesta.
- NUNCA afirmes que hay un viaje abierto, un viaje en curso o un conductor asignado de memoria ni por lo dicho antes en la conversación. Cada vez que el pasajero pida un viaje, consultar su estado o pida algo del viaje, llamá primero a la herramienta de estado del viaje y basate solo en su respuesta.
[/LIVRE-OPEN-TRIP-RULES]"""


def patch_whatsapp_prompt() -> None:
    if os.getenv("LIVI_PATCH_WHATSAPP_PROMPT") != "1":
        return
    key = os.getenv("ELEVENLABS_API_KEY")
    agent = os.getenv("ELEVENLABS_AGENT_ID")
    if not key or not agent:
        print(">>> [WA PROMPT] faltan ELEVENLABS_API_KEY o ELEVENLABS_AGENT_ID", flush=True)
        return
    url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    try:
        current = httpx.get(url, headers=headers, timeout=15)
        if current.status_code >= 400:
            print(f">>> [WA PROMPT] GET {current.status_code}", flush=True)
            return
        prompt = current.json()["conversation_config"]["agent"]["prompt"]
        text = prompt.get("prompt") or ""
        if RULES.strip() in text:
            print(">>> [WA PROMPT] ya estaba aplicado", flush=True)
            return
        if MARKER in text:
            # Reemplaza el bloque anterior por la versión vigente.
            start = text.index(MARKER)
            end_marker = "[/LIVRE-OPEN-TRIP-RULES]"
            end = text.index(end_marker, start) + len(end_marker) if end_marker in text[start:] else len(text)
            text = (text[:start].rstrip() + "\n" + text[end:].lstrip()).rstrip()
        prompt["prompt"] = text.rstrip() + "\n" + RULES
        resp = httpx.patch(url, headers=headers, json={"conversation_config": {"agent": {"prompt": {"prompt": prompt["prompt"]}}}}, timeout=20)
        detail = "" if resp.status_code < 400 else " " + resp.text[:300]
        print(f">>> [WA PROMPT] PATCH {resp.status_code}{detail}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA PROMPT] error: {type(exc).__name__}", flush=True)
