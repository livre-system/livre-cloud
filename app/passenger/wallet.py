"""Saldo a favor del pasajero.

El saldo sólo se carga (con Mercado Pago) y no se retira en efectivo.
Se acredita cuando Mercado Pago confirma el pago, desde el webhook.
"""

import logging
import os
import uuid
from decimal import Decimal, InvalidOperation

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import demo
from app.core.database import get_cursor
from app.core.jwt import require_auth
from app.passenger.otp import require_grant
from app.core.rate_limit import payment_action_limiter

log = logging.getLogger(__name__)
router = APIRouter(prefix="/passenger/wallet", tags=["passenger-wallet"])

MERCADOPAGO_API = "https://api.mercadopago.com"
PUBLIC_API_URL = os.getenv("PUBLIC_API_URL", "https://livre-cloud-production.up.railway.app").rstrip("/")
PASSENGER_APP_URL = os.getenv("PASSENGER_APP_URL", "https://livre-pasajeros-production.up.railway.app").rstrip("/")
MIN_DEPOSIT = Decimal("1000")
MAX_DEPOSIT = Decimal("500000")
WALLET_REFERENCE_PREFIX = "livre_wallet:"


def validate_deposit_amount(raw) -> Decimal:
    try:
        amount = Decimal(str(raw)).quantize(Decimal("1"))
    except (InvalidOperation, ValueError) as exc:
        raise HTTPException(status_code=422, detail="El importe no es válido") from exc
    if amount < MIN_DEPOSIT or amount > MAX_DEPOSIT:
        raise HTTPException(status_code=422, detail="Podés cargar entre $1.000 y $500.000")
    return amount


def _access_token() -> str:
    token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="Mercado Pago todavía no está configurado")
    return token


def credit_deposit(reference: str, status: str, provider_payment_id: str) -> dict:
    """Acredita el saldo una sola vez, cuando el pago está aprobado."""
    with get_cursor() as cur:
        cur.execute("SELECT * FROM livre_wallet_deposits WHERE external_reference = %s FOR UPDATE", (reference,))
        deposit = cur.fetchone()
        if not deposit:
            return {"received": True, "ignored": "unknown_wallet_deposit"}
        if deposit["status"] == "credited":
            return {"received": True, "deposit_id": deposit["id"], "status": "credited"}
        if status != "approved":
            cur.execute(
                "UPDATE livre_wallet_deposits SET status = %s, provider_payment_id = %s, updated_at = NOW() WHERE id = %s",
                (status, provider_payment_id, deposit["id"]),
            )
            return {"received": True, "deposit_id": deposit["id"], "status": status}
        cur.execute(
            """UPDATE livre_wallet_deposits
               SET status = 'credited', provider_payment_id = %s, credited_at = NOW(), updated_at = NOW()
               WHERE id = %s AND status <> 'credited'
               RETURNING id""",
            (provider_payment_id, deposit["id"]),
        )
        if not cur.fetchone():
            return {"received": True, "deposit_id": deposit["id"], "status": "credited"}
        cur.execute(
            """INSERT INTO livre_wallet_accounts (user_id, balance) VALUES (%s, %s)
               ON CONFLICT (user_id) DO UPDATE
               SET balance = livre_wallet_accounts.balance + EXCLUDED.balance, updated_at = NOW()""",
            (deposit["user_id"], deposit["amount"]),
        )
    log.info("[WALLET] saldo acreditado deposit=%s", deposit["id"])
    return {"received": True, "deposit_id": deposit["id"], "status": "credited"}


class DepositIn(BaseModel):
    amount: float


@router.get("")
def get_wallet(user: dict = Depends(require_auth)):
    user_id = str(user["id"])
    with get_cursor() as cur:
        cur.execute("SELECT balance FROM livre_wallet_accounts WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
        cur.execute(
            """SELECT id, amount, status, created_at FROM livre_wallet_deposits
               WHERE user_id = %s ORDER BY created_at DESC LIMIT 10""",
            (user_id,),
        )
        deposits = cur.fetchall()
    return {"balance": float(row["balance"]) if row else 0.0, "deposits": deposits}


@router.post("/deposits", status_code=201)
def create_deposit(payload: DepositIn, user: dict = Depends(require_auth)):
    payment_action_limiter.check(f"pay:{user['id']}")
    amount = validate_deposit_amount(payload.amount)
    if demo.enabled():
        from app.demo.payments import demo_wallet_deposit
        return demo_wallet_deposit(str(user["id"]), amount)
    token = _access_token()
    user_id = str(user["id"])
    with get_cursor() as cur:
        require_grant(cur, user_id, "wallet_load")
    reference = f"{WALLET_REFERENCE_PREFIX}{uuid.uuid4()}"
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO livre_wallet_deposits (user_id, amount, status, external_reference)
               VALUES (%s, %s, 'created', %s) RETURNING id""",
            (user_id, amount, reference),
        )
        deposit_id = cur.fetchone()["id"]
    preference = {
        "items": [{"title": "Saldo Livre", "quantity": 1, "currency_id": "ARS", "unit_price": float(amount)}],
        "external_reference": reference,
        "notification_url": f"{PUBLIC_API_URL}/payments/mercadopago/webhook",
        "back_urls": {
            "success": f"{PASSENGER_APP_URL}/?wallet={reference}",
            "pending": f"{PASSENGER_APP_URL}/?wallet={reference}",
            "failure": f"{PASSENGER_APP_URL}/?wallet={reference}",
        },
        "auto_return": "approved",
        "metadata": {"wallet_deposit_id": deposit_id, "user_id": user_id},
    }
    try:
        response = httpx.post(
            f"{MERCADOPAGO_API}/checkout/preferences",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=preference,
            timeout=20.0,
        )
        response.raise_for_status()
        provider = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        with get_cursor() as cur:
            cur.execute("UPDATE livre_wallet_deposits SET status = 'failed', updated_at = NOW() WHERE id = %s", (deposit_id,))
        raise HTTPException(status_code=502, detail="Mercado Pago no pudo crear el pago") from exc
    init_point = provider.get("init_point")
    if not init_point:
        raise HTTPException(status_code=502, detail="Mercado Pago no devolvió un link de pago")
    with get_cursor() as cur:
        cur.execute(
            "UPDATE livre_wallet_deposits SET provider_preference_id = %s, payment_url = %s, updated_at = NOW() WHERE id = %s",
            (provider.get("id"), init_point, deposit_id),
        )
    return {"deposit_id": deposit_id, "amount": float(amount), "payment_url": init_point, "preference_id": provider.get("id"), "reference": reference}
