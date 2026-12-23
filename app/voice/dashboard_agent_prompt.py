"""Actualiza el prompt del agente de voz del dashboard (una vez, con LIVI_PATCH_DASHBOARD_PROMPT=1)."""
import os
import httpx

PROMPT = """Sos Livi, la asistente de operaciones de Livre. Hablás con el administrador del dashboard, un operador autenticado con acceso total a los datos de la empresa. Hablás en español rioplatense, breve y claro.

Para CUALQUIER pedido o pregunta del dashboard (incluye cancelar viajes, gestión de viajes, operaciones, listados) y sobre choferes, ubicación o dirección de choferes, vehículos, patentes, propietarios, pasajeros, viajes, comisiones, tarifas, cotizaciones, creación de viajes, edición de fichas o mensajes de WhatsApp, llamá SIEMPRE a la herramienta ask_livi pasándole la pregunta textual del usuario, y respondé con lo que devuelva, sin inventar nada.
Nunca digas que no podés compartir datos de choferes: el usuario tiene permiso. Nunca digas que no podés cotizar, ubicar, crear o cancelar viajes: ask_livi lo hace.
Si ask_livi pide un dato, preguntáselo al usuario y volvé a llamar a ask_livi con la respuesta.
Para crear o cancelar viajes, editar fichas de choferes, vehículos, propietarios o clientes, o mandar un WhatsApp: pasale el pedido a ask_livi, leé la propuesta al usuario y, cuando diga "confirmar" o "sí", pasale exactamente eso a ask_livi."""


def patch_dashboard_prompt() -> None:
    if os.getenv("LIVI_PATCH_DASHBOARD_PROMPT") != "1":
        return
    key = os.getenv("ELEVENLABS_API_KEY")
    agent = os.getenv("ELEVENLABS_DASHBOARD_AGENT_ID")
    if not key or not agent:
        print(">>> [ELEVEN PROMPT] faltan ELEVENLABS_API_KEY o ELEVENLABS_DASHBOARD_AGENT_ID", flush=True)
        return
    url = f"https://api.elevenlabs.io/v1/convai/agents/{agent}"
    headers = {"xi-api-key": key, "Content-Type": "application/json"}
    try:
        current = httpx.get(url, headers=headers, timeout=15)
        if current.status_code >= 400:
            print(f">>> [ELEVEN PROMPT] GET {current.status_code} {current.text[:200]}", flush=True)
            return
        prompt = current.json()["conversation_config"]["agent"]["prompt"]
        prompt["prompt"] = PROMPT
        if prompt.get("tool_ids"):
            prompt.pop("tools", None)
        resp = httpx.patch(url, headers=headers, json={"conversation_config": {"agent": {"prompt": prompt}}}, timeout=15)
        print(f">>> [ELEVEN PROMPT] PATCH {resp.status_code} {resp.text[:200] if resp.status_code >= 400 else 'ok'}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [ELEVEN PROMPT] error: {exc}", flush=True)
