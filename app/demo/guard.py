"""Candado de la demo: no puede escribirle a nadie real ni cobrar.

1. Descarta las claves de WhatsApp, telefonía, voz y pagos aunque alguien las cargue por error.
2. Bloquea toda conexión saliente que no sea a los mapas, a la IA de texto o al permiso de voz de la demo.
"""
import os
from urllib.parse import urlsplit

from app.demo import enabled

BLOCKED_PREFIXES = ("META_", "TELNYX_", "TWILIO_", "MERCADOPAGO_", "MAGIIS_", "ELEVENLABS_", "FISH_AUDIO_", "OUTBOX_WEBHOOK",
                    "DRIVER_COMMISSION_", "PASSENGER_VOICE_", "DEMO_ACCOUNTS_", "ADMIN_DB_TOKEN")
ALLOWED_HOSTS = {
    "nominatim.openstreetmap.org", "router.project-osrm.org",
    "maps.googleapis.com", "routes.googleapis.com", "places.googleapis.com",
    "api.openai.com", "api.groq.com", "generativelanguage.googleapis.com",
    "www.googleapis.com", "testserver", "localhost", "127.0.0.1",
}


class DemoBlocked(RuntimeError):
    """La demo no se conecta con servicios reales."""


def _check(host: str | None, path: str = "") -> None:
    if host == "api.elevenlabs.io" and path == "/v1/convai/conversation/token":
        return
    # Avisos de WhatsApp: los manda la suite real, y sólo a los teléfonos de prueba anotados allá.
    main = urlsplit(os.getenv("LIVRE_DEMO_MAIN_URL", "")).hostname
    # Direcciones: la suite real tiene el mapa de Google; la demo no guarda esa clave.
    if main and host == main and path in {"/internal/demo/whatsapp", "/mobility/geocode", "/mobility/geocode/suggestions"}:
        return
    if str(host or "").lower() not in ALLOWED_HOSTS:
        raise DemoBlocked(f"Demo: conexión bloqueada a {host}")


def install() -> None:
    if not enabled():
        return
    for name in list(os.environ):
        if name.startswith(BLOCKED_PREFIXES):
            os.environ.pop(name)
    os.environ["OUTBOX_WORKER_ENABLED"] = "false"
    # Secreto propio de la demo para las herramientas de sus agentes de voz.
    if os.getenv("LIVRE_DEMO_TOOL_SECRET"):
        os.environ["ELEVENLABS_CANCEL_TOOL_SECRET"] = os.environ["LIVRE_DEMO_TOOL_SECRET"]

    import http.client

    import httpx

    def guarded(cls, name):
        original = getattr(cls, name)
        if getattr(original, "_demo", False):
            return

        if name == "handle_async_request":
            async def wrapper(self, request, *args, **kwargs):
                _check(request.url.host, request.url.path)
                return await original(self, request, *args, **kwargs)
        else:
            def wrapper(self, request, *args, **kwargs):
                _check(request.url.host, request.url.path)
                return original(self, request, *args, **kwargs)
        wrapper._demo = True
        setattr(cls, name, wrapper)

    guarded(httpx.HTTPTransport, "handle_request")
    guarded(httpx.AsyncHTTPTransport, "handle_async_request")

    # requests, urllib y SDKs que no usan httpx.
    connect = http.client.HTTPConnection.connect
    if not getattr(connect, "_demo", False):
        def guarded_connect(self):
            _check(getattr(self, "_tunnel_host", None) or self.host)
            return connect(self)
        guarded_connect._demo = True
        http.client.HTTPConnection.connect = guarded_connect

    try:
        import websockets.asyncio.client as ws_client
        original_ws = ws_client.connect.__init__
        if not getattr(original_ws, "_demo", False):
            def ws_init(self, uri, *args, **kwargs):
                _check(urlsplit(str(uri)).hostname)
                return original_ws(self, uri, *args, **kwargs)
            ws_init._demo = True
            ws_client.connect.__init__ = ws_init
    except ImportError:
        pass
    print(">>> [DEMO] candado activo: sin WhatsApp, teléfono, claves de voz ni pagos reales", flush=True)
