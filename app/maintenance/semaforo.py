"""Semáforo técnico de la suite: ¿anda todo? Solo totales, sin datos personales."""
import os
import time
from collections import deque
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter

from app.core.database import get_cursor

router = APIRouter(tags=["health"])

_ERRORS: deque[float] = deque(maxlen=500)
_CACHE: dict = {"at": 0.0, "body": None}
_TTL = 60
APPS = {
    "Central": "https://livre-chatbot-production.up.railway.app/",
    "Choferes": "https://livre-conductor-production.up.railway.app/",
    "Pasajeros": "https://livre-pasajeros-production.up.railway.app/",
}


def record_server_error() -> None:
    _ERRORS.append(time.time())


def _check(key: str, name: str, status: str, detail: str) -> dict:
    return {"key": key, "name": name, "status": status, "detail": detail}


def _db_checks() -> list[dict]:
    out = []
    try:
        with get_cursor() as cur:
            cur.execute("SELECT 1 AS ok")
            cur.fetchone()
            out.append(_check("server", "Servidor", "ok", "Base de datos OK"))
            cur.execute(
                """SELECT
                     COUNT(*) FILTER (WHERE status = 'failed')::int AS failed,
                     COUNT(*) FILTER (WHERE status IN ('pending', 'processing') AND created_at < NOW() - INTERVAL '10 minutes')::int AS stuck
                   FROM livre_trip_event_outbox
                   WHERE created_at >= NOW() - INTERVAL '6 hours'"""
            )
            r = cur.fetchone()
            failed, stuck = r["failed"], r["stuck"]
            if failed >= 3 or stuck:
                out.append(_check("whatsapp", "WhatsApp", "fail", f"{failed + stuck} avisos sin enviar"))
            elif failed:
                out.append(_check("whatsapp", "WhatsApp", "warn", f"{failed} aviso reintentando"))
            else:
                out.append(_check("whatsapp", "WhatsApp", "ok", "Avisos al día"))
            cur.execute(
                """SELECT
                     COUNT(*) FILTER (WHERE status IN ('pending', 'searching') AND created_at < NOW() - INTERVAL '10 minutes')::int AS waiting,
                     COUNT(*) FILTER (WHERE status = 'lost' AND updated_at >= NOW() - INTERVAL '3 hours')::int AS lost
                   FROM livi_trips
                   WHERE COALESCE(activity_type, '') <> 'test' AND created_at >= NOW() - INTERVAL '1 day'"""
            )
            r = cur.fetchone()
            if r["waiting"]:
                out.append(_check("trips", "Viajes", "fail", f"{r['waiting']} esperando chofer +10 min"))
            elif r["lost"]:
                out.append(_check("trips", "Viajes", "warn", f"{r['lost']} sin chofer (3 h)"))
            else:
                out.append(_check("trips", "Viajes", "ok", "Nada trabado"))
    except Exception:
        out.insert(0, _check("server", "Servidor", "fail", "Base de datos caída"))
    return out


def _errors_check() -> dict:
    cutoff = time.time() - 3600
    n = sum(1 for t in _ERRORS if t >= cutoff)
    if n >= 10:
        return _check("code", "Código", "fail", f"{n} errores en 1 h")
    if n:
        return _check("code", "Código", "warn", f"{n} error{'es' if n > 1 else ''} en 1 h")
    return _check("code", "Código", "ok", "Sin errores")


def _livi_check(client: httpx.Client) -> dict:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    agent = os.getenv("ELEVENLABS_AGENT_ID", "agent_3701m0dfvnmmemptqcm2jym9wdvv")
    if not key:
        return _check("livi", "Livi (voz)", "fail", "Sin clave de ElevenLabs")
    try:
        r = client.get(f"https://api.elevenlabs.io/v1/convai/agents/{agent}", headers={"xi-api-key": key})
        if r.status_code == 200:
            return _check("livi", "Livi (voz)", "ok", "ElevenLabs responde")
        if r.status_code in (401, 403):
            return _check("livi", "Livi (voz)", "fail", "ElevenLabs rechaza la clave")
        return _check("livi", "Livi (voz)", "warn", f"ElevenLabs respondió {r.status_code}")
    except Exception:
        return _check("livi", "Livi (voz)", "fail", "ElevenLabs no responde")


def _apps_check(client: httpx.Client) -> dict:
    down = []
    for name, url in APPS.items():
        try:
            if client.get(url).status_code >= 500:
                down.append(name)
        except Exception:
            down.append(name)
    if not down:
        return _check("apps", "Apps", "ok", "Las 3 abren")
    return _check("apps", "Apps", "fail" if len(down) > 1 else "warn", "No abre: " + ", ".join(down))


@router.get("/health/semaforo")
def semaforo():
    now = time.time()
    if _CACHE["body"] and now - _CACHE["at"] < _TTL:
        return _CACHE["body"]
    checks = _db_checks()
    checks.append(_errors_check())
    with httpx.Client(timeout=5, follow_redirects=True) as client:
        checks.append(_livi_check(client))
        checks.append(_apps_check(client))
    order = {"ok": 0, "warn": 1, "fail": 2}
    worst = max((c["status"] for c in checks), key=order.get, default="ok")
    body = {"status": worst, "checks": checks, "at": datetime.now(timezone.utc).isoformat()}
    _CACHE.update(at=now, body=body)
    return body
