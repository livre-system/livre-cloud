"""Código de verificación por WhatsApp para acciones de dinero del pasajero.

Se pide el teléfono recién cuando hace falta. El código vence en 5 minutos,
sirve una sola vez y tiene tres intentos. La verificación se exige sólo si
OTP_ENFORCE=1, para poder activarla cuando Meta apruebe la plantilla.
"""

import hashlib
import hmac
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.core.database import get_cursor
from app.core.jwt import require_auth
from app.core.rate_limit import SlidingWindowLimiter

log = logging.getLogger(__name__)
router = APIRouter(prefix="/passenger/verify", tags=["passenger-verify"])

PURPOSES = {"wallet_load", "wallet_pay", "card_add"}
CODE_TTL = timedelta(minutes=5)
GRANT_TTL = timedelta(minutes=5)
MAX_ATTEMPTS = 3
OTP_ENFORCE = os.getenv("OTP_ENFORCE", "0") == "1"
TEMPLATE_NAME = os.getenv("OTP_WHATSAPP_TEMPLATE_NAME", "codigo_verificacion_livre")
TEMPLATE_LANG = os.getenv("OTP_WHATSAPP_TEMPLATE_LANGUAGE", "es_AR")
PHONE_NUMBER_ID = os.getenv("META_WHATSAPP_PHONE_NUMBER_ID", "1364913613361192")
GRAPH_VERSION = os.getenv("META_GRAPH_API_VERSION", "v21.0")
request_limiter = SlidingWindowLimiter(limit=3, window_seconds=600)


def _secret() -> bytes:
    return os.getenv("CREDENTIALS_SECRET", "").encode()


def _hash_code(code: str) -> str:
    return hmac.new(_secret(), code.encode(), hashlib.sha256).hexdigest()


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    # Argentina móvil: 54 9 + área + número. Aceptamos formatos locales comunes.
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("549"):
        pass
    elif digits.startswith("54"):
        digits = "549" + digits[2:]
    elif digits.startswith("0"):
        digits = "549" + digits[1:]
    elif len(digits) >= 10:
        digits = "549" + digits
    if not re.fullmatch(r"549\d{9,11}", digits):
        raise HTTPException(status_code=422, detail="Ingresá un número de celular válido")
    return digits


def mask_phone(phone: str) -> str:
    return f"•••• {phone[-4:]}"


def send_code_whatsapp(phone: str, code: str) -> None:
    token = os.getenv("META_WHATSAPP_ACCESS_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="El envío de códigos todavía no está configurado")
    payload = {
        "messaging_product": "whatsapp",
        "to": phone,
        "type": "template",
        "template": {
            "name": TEMPLATE_NAME,
            "language": {"code": TEMPLATE_LANG},
            "components": [
                {"type": "body", "parameters": [{"type": "text", "text": code}]},
                {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": code}]},
            ],
        },
    }
    try:
        response = httpx.post(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/messages",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=20.0,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("[OTP] no se pudo enviar el código template=%s", TEMPLATE_NAME)
        raise HTTPException(status_code=502, detail="No pudimos enviar el código por WhatsApp. Probá de nuevo.") from exc


class RequestIn(BaseModel):
    purpose: str
    phone: str | None = None


class ConfirmIn(BaseModel):
    purpose: str
    code: str


@router.post("/request")
def request_code(payload: RequestIn, user: dict = Depends(require_auth)):
    if payload.purpose not in PURPOSES:
        raise HTTPException(status_code=422, detail="Acción no válida")
    user_id = str(user["id"])
    request_limiter.check(f"otp:{user_id}")
    with get_cursor() as cur:
        cur.execute("SELECT phone FROM livre_passenger_phones WHERE user_id = %s", (user_id,))
        stored = cur.fetchone()
    if payload.phone:
        phone = normalize_phone(payload.phone)
    elif stored:
        phone = stored["phone"]
    else:
        raise HTTPException(status_code=422, detail="Ingresá tu número de celular para recibir el código")
    code = f"{secrets.randbelow(1000000):06d}"
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO livre_passenger_otps (user_id, purpose, phone, code_hash, expires_at)
               VALUES (%s, %s, %s, %s, %s)""",
            (user_id, payload.purpose, phone, _hash_code(code), datetime.now(timezone.utc) + CODE_TTL),
        )
    send_code_whatsapp(phone, code)
    return {"sent": True, "phone_masked": mask_phone(phone), "expires_in_seconds": int(CODE_TTL.total_seconds())}


@router.post("/confirm")
def confirm_code(payload: ConfirmIn, user: dict = Depends(require_auth)):
    if payload.purpose not in PURPOSES:
        raise HTTPException(status_code=422, detail="Acción no válida")
    user_id = str(user["id"])
    code = re.sub(r"\D", "", payload.code or "")
    now = datetime.now(timezone.utc)
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM livre_passenger_otps
               WHERE user_id = %s AND purpose = %s AND used_at IS NULL
               ORDER BY created_at DESC LIMIT 1 FOR UPDATE""",
            (user_id, payload.purpose),
        )
        otp = cur.fetchone()
        if not otp or otp["expires_at"] < now or otp["attempts"] >= MAX_ATTEMPTS:
            raise HTTPException(status_code=409, detail="El código venció. Pedí uno nuevo.")
        cur.execute("UPDATE livre_passenger_otps SET attempts = attempts + 1 WHERE id = %s", (otp["id"],))
        if not hmac.compare_digest(otp["code_hash"], _hash_code(code)):
            raise HTTPException(status_code=422, detail="El código no es correcto")
        cur.execute("UPDATE livre_passenger_otps SET used_at = NOW() WHERE id = %s", (otp["id"],))
        cur.execute(
            """INSERT INTO livre_passenger_phones (user_id, phone) VALUES (%s, %s)
               ON CONFLICT (user_id) DO UPDATE SET phone = EXCLUDED.phone, verified_at = NOW()""",
            (user_id, otp["phone"]),
        )
        cur.execute(
            "INSERT INTO livre_passenger_grants (user_id, purpose, expires_at) VALUES (%s, %s, %s)",
            (user_id, payload.purpose, now + GRANT_TTL),
        )
    return {"verified": True, "purpose": payload.purpose}


def require_grant(cur, user_id: str, purpose: str) -> None:
    """Consume una verificación reciente para la acción. Sólo si OTP_ENFORCE=1."""
    if not OTP_ENFORCE:
        return
    cur.execute(
        """UPDATE livre_passenger_grants SET used_at = NOW()
           WHERE id = (SELECT id FROM livre_passenger_grants
                       WHERE user_id = %s AND purpose = %s AND used_at IS NULL AND expires_at > NOW()
                       ORDER BY created_at DESC LIMIT 1 FOR UPDATE)
           RETURNING id""",
        (user_id, purpose),
    )
    if not cur.fetchone():
        raise HTTPException(status_code=403, detail="VERIFICATION_REQUIRED")
