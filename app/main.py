from fastapi.responses import JSONResponse
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path
import hmac
import os
import uuid
from starlette.middleware.sessions import SessionMiddleware
from contextlib import asynccontextmanager
import asyncio
import logging
from app.core.config import AUTO_MIGRATE, SESSION_SECRET, validate_runtime_config
from app.core.outbox import run_once
from app.core.staff import require_staff
from app.core.database import get_cursor, init_db, run_migrations
from app.chat.repository import ensure_tables
from app.auth.router import router as auth_router
from app.context.router import router as context_router
from app.memory.router import router as memory_router
from app.compiler.router import router as compiler_router
from app.chat.router import router as chat_router
from app.voice.realtime import router as voice_router
from app.voice.elevenlabs import router as voice_eleven_router, patch_agent_voice
from app.voice.gemini_live import router as voice_gemini_router
from app.voice.telnyx import router as voice_telnyx_router   # ← nuevo
from app.voice.elevenlabs_memory import router as elevenlabs_memory_router
from app.voice.elevenlabs_postcall import router as elevenlabs_postcall_router
from app.voice.elevenlabs_debug import router as elevenlabs_debug_router
from app.voice.elevenlabs_trip import router as elevenlabs_trip_router
from app.crm.edit_router import router as crm_edit_router
from app.crm.router import router as crm_router
from app.mobility.router import router as mobility_router
from app.mobility.street_trips import router as street_trips_router
from app.payments.router import router as payments_router, whatsapp_router as whatsapp_payments_router
from app.integrations.meta_webhook import router as meta_webhook_router
from app.integrations.custom_channel import router as custom_channel_router
from app.maintenance.db_console import router as db_console_router
from app.maintenance.promo_audio import router as promo_audio_router
from app.maintenance.semaforo import router as semaforo_router, record_server_error
from app.voice.passenger_voice import router as passenger_voice_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        from app.voice.dashboard_agent_prompt import patch_dashboard_prompt
        patch_dashboard_prompt()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [ELEVEN PROMPT] error: {exc}", flush=True)
    try:
        from app.maintenance.close_stale_trips import close_stale_trips
        close_stale_trips()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [CLEANUP] error: {exc}", flush=True)
    validate_runtime_config()
    init_db()
    if AUTO_MIGRATE:
        run_migrations()
    ensure_tables()
    await patch_agent_voice()
    try:
        from app.maintenance.street_test_trips import exclude_street_test_trips
        exclude_street_test_trips()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [PRUEBAS CALLE] error: {type(exc).__name__}", flush=True)
    try:
        from app.maintenance.demo_accounts import ensure_demo_accounts
        ensure_demo_accounts()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DEMO] error: {type(exc).__name__}", flush=True)
    try:
        from app.voice.driver_message_tool import register_driver_message_tool
        register_driver_message_tool()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DRIVER MSG TOOL] import/err: {type(exc).__name__}", flush=True)
    try:
        from app.voice.passenger_name_tool import register_passenger_name_tool
        register_passenger_name_tool()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [NAME TOOL] import/err: {type(exc).__name__}", flush=True)
    try:
        from app.voice.driver_agent_prompt import patch_driver_agent
        patch_driver_agent()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DRIVER PROMPT] import/err: {type(exc).__name__}", flush=True)
    try:
        from app.voice.driver_client_tools import register_driver_client_tools
        register_driver_client_tools()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DRIVER TOOLS] import/err: {type(exc).__name__}", flush=True)
    try:
        from app.voice.voice_profile import apply_demo_voice
        apply_demo_voice()
        from app.voice.whatsapp_tool_vars import fix_whatsapp_tool_vars
        fix_whatsapp_tool_vars()
        from app.voice.whatsapp_health import check_whatsapp_agent
        check_whatsapp_agent()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DRIVER PROMPT] import/err: {type(exc).__name__}", flush=True)
    try:
        from app.maintenance.contact_names import recover_contact_names
        from app.voice.elevenlabs_trip import ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID
        print(f">>> [NOMBRES] contactos recuperados: {recover_contact_names(ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID)}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [NOMBRES] error: {type(exc).__name__}", flush=True)
    try:
        from app.voice.whatsapp_prompt import apply_whatsapp_prompt
        apply_whatsapp_prompt()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA PROMPT] import/err: {type(exc).__name__}", flush=True)
    try:
        from app.voice.agent_models import apply_voice_models
        apply_voice_models()
        from app.voice.agent_rules_patch import patch_passenger_agent
        patch_passenger_agent()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [AGENT RULES] import/err: {type(exc).__name__}", flush=True)
    try:
        from app.llm.health import start_check
        start_check()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [IA SALUD] error: {type(exc).__name__}", flush=True)
    try:
        from app.mobility.street_check import start_check as start_street_check
        start_street_check()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [MAPA SALUD] error: {type(exc).__name__}", flush=True)
    try:
        from app.maintenance.data_health import start_check as start_data_check
        start_data_check()
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DATOS SALUD] error: {type(exc).__name__}", flush=True)
    outbox_task = None
    if os.getenv("OUTBOX_WORKER_ENABLED", "true").lower() == "true":
        outbox_task = asyncio.create_task(_outbox_loop())
    commission_task = asyncio.create_task(commission_notice_loop())
    demo_task = asyncio.create_task(demo_loop()) if demo_enabled() else None
    try:
        yield
    finally:
        if outbox_task is not None:
            outbox_task.cancel()
            await asyncio.gather(outbox_task, return_exceptions=True)
        if demo_task is not None:
            demo_task.cancel()
            await asyncio.gather(demo_task, return_exceptions=True)
        commission_task.cancel()
        await asyncio.gather(commission_task, return_exceptions=True)


async def _outbox_loop():
    while True:
        try:
            result = await asyncio.to_thread(run_once)
            if result["claimed"]:
                logging.getLogger("uvicorn.error").info("[OUTBOX TRACE] worker_result=%s", result)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger("uvicorn.error").exception("[OUTBOX TRACE] worker_loop_error")
        await asyncio.sleep(5)

from app.commissions.router import router as driver_commission_router
from app.passenger.router import router as passenger_account_router
from app.passenger.wallet import router as passenger_wallet_router
from app.passenger.otp import router as passenger_otp_router
from app.commissions.driver_notices import commission_notice_loop
from app.demo import enabled as demo_enabled
from app.demo.simulator import loop as demo_loop
from app.demo import bridge as demo_bridge

_ENABLE_API_DOCS = os.getenv("ENABLE_API_DOCS", "0").strip() == "1"
app = FastAPI(
    title="Livre Cloud",
    lifespan=lifespan,
    docs_url="/docs" if _ENABLE_API_DOCS else None,
    redoc_url="/redoc" if _ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if _ENABLE_API_DOCS else None,
)


_AGENT_TOOL_PATHS = {
    "/elevenlabs/trip", "/elevenlabs/quote", "/elevenlabs/status", "/elevenlabs/payment-link",
    "/elevenlabs/initiation", "/elevenlabs/conversation-init",
}


def _agent_key_ok(request: Request) -> bool:
    secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    return bool(secret) and hmac.compare_digest(request.headers.get("x-livre-tool-secret", "").encode(), secret.encode())


@app.middleware("http")
async def request_trace_middleware(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
    request.state.request_id = request_id
    try:
        await demo_bridge.receive(request)
        if request.method == "POST" and request.url.path in _AGENT_TOOL_PATHS:
            key_ok = _agent_key_ok(request)
            logging.getLogger("uvicorn.error").warning("[TOOL AUTH] path=%s clave_ok=%s", request.url.path, key_ok)
            if not key_ok and os.getenv("LIVRE_TOOL_AUTH", "0").strip() == "1":
                return JSONResponse({"detail": "No autorizado"}, status_code=401)
        response = await demo_bridge.divert(request) or await call_next(request)
    except Exception:
        record_server_error()
        raise
    if response.status_code >= 500:
        record_server_error()
    response.headers["X-Request-ID"] = request_id
    return response

app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    https_only=True,
    same_site="none",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://livre-chatbot.vercel.app",
        "https://livre-ia-front.vercel.app",
        "https://livre-chatbot-production.up.railway.app",
        "https://livre-pasajeros.vercel.app",
        "https://livre-conductor-production.up.railway.app",
        "https://livre-pasajeros-production.up.railway.app",
        "https://livre-system.github.io",
        # Otras instalaciones de la suite (por ejemplo la demo) declaran acá sus direcciones.
        *[o.strip() for o in os.getenv("EXTRA_CORS_ORIGINS", "").split(",") if o.strip()],
    ],
    allow_origin_regex=r"https://livre-conductor(?:-[a-z0-9-]+)?\.vercel\.app",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Accept", "Authorization", "Content-Type", "Origin", "X-Requested-With", "X-Device-ID"],
    expose_headers=["Content-Length", "Content-Type"],
)

_STAFF = [Depends(require_staff)]
app.include_router(auth_router)
app.include_router(demo_bridge.router)
if demo_enabled():
    from app.demo import payments as demo_payments, presence as demo_presence
    app.include_router(demo_presence.router)
    app.include_router(demo_payments.router)
app.include_router(context_router, dependencies=_STAFF)
app.include_router(memory_router, dependencies=_STAFF)
app.include_router(compiler_router, dependencies=_STAFF)
app.include_router(chat_router, dependencies=_STAFF)
# Pruebas viejas de voz por Twilio: no piden clave y gastan crédito, así que quedan apagadas.
if os.getenv("LIVRE_TWILIO_VOICE", "0").strip() == "1":
    app.include_router(voice_router)
    app.include_router(voice_eleven_router)
    app.include_router(voice_gemini_router)
app.include_router(voice_telnyx_router)   # ← nuevo
app.include_router(elevenlabs_memory_router)
app.include_router(elevenlabs_postcall_router)
app.include_router(elevenlabs_debug_router)
app.include_router(elevenlabs_trip_router)
app.include_router(crm_edit_router)  # antes que crm_router, que atrapa /crm/{resource}
app.include_router(crm_router)
app.include_router(driver_commission_router)
app.include_router(passenger_account_router)
app.include_router(passenger_wallet_router)
from app.mobility.trip_stops_router import router as trip_stops_router, voice_router as trip_stops_voice_router, driver_router as trip_stops_driver_router
app.include_router(trip_stops_router)
app.include_router(trip_stops_driver_router)
app.include_router(trip_stops_voice_router)
app.include_router(passenger_otp_router)
app.include_router(db_console_router)
app.include_router(promo_audio_router)
app.include_router(semaforo_router)
app.include_router(passenger_voice_router)
app.include_router(mobility_router)
app.include_router(street_trips_router)
app.include_router(payments_router)
app.include_router(whatsapp_payments_router)
app.include_router(meta_webhook_router)
app.include_router(custom_channel_router)


# Servir imágenes subidas al volumen
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "/data/uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def readiness():
    """Indica si la app puede atender tráfico dependiente de PostgreSQL."""
    from fastapi import HTTPException

    try:
        with get_cursor() as cur:
            cur.execute("SELECT 1 AS ok, to_regclass('public.schema_migrations') AS migrations")
            row = cur.fetchone()
            if not row or row["ok"] != 1 or row["migrations"] is None:
                raise RuntimeError("schema_migrations no está disponible")
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Base de datos o migraciones no disponibles") from exc
    return {"status": "ready", "database": "ok", "migrations": "ok"}
