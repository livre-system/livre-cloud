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


_WHATSAPP: deque[tuple[float, bool]] = deque(maxlen=500)


def record_whatsapp_send(ok: bool) -> None:
    """Resultado real de cada WhatsApp que manda el sistema (lo usa el semáforo)."""
    _WHATSAPP.append((time.time(), ok))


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
            # WhatsApp: se mira el resultado real de los envíos de las últimas 3 horas.
            since = time.time() - 3 * 3600
            recent = [ok for ts, ok in _WHATSAPP if ts >= since]
            failed = sum(1 for ok in recent if not ok)
            if failed >= 3:
                out.append(_check("whatsapp", "WhatsApp", "fail", f"{failed} avisos no se enviaron (3 h)"))
            elif failed:
                out.append(_check("whatsapp", "WhatsApp", "warn", f"{failed} aviso no se envió (3 h)"))
            else:
                out.append(_check("whatsapp", "WhatsApp", "ok", f"{len(recent)} enviados, sin fallas" if recent else "Avisos al día"))
            cur.execute(
                """SELECT
                     COUNT(*) FILTER (WHERE status = 'searching' AND updated_at < NOW() - INTERVAL '10 minutes')::int AS waiting,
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
