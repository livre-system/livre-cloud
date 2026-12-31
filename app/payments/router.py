"""Pagos anticipados de Livre Ahorro.

Mercado Pago es un proveedor detrás de Livre Cloud. WhatsApp y el pasajero
nunca hablan directamente con el proveedor ni reciben credenciales.
"""

import hmac
import json
import logging
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from app import demo
from app.core.database import get_cursor
from app.core.jwt import require_auth
from app.core.rate_limit import payment_action_limiter
from app.demo import enabled as demo_enabled
from app.demo.payments import demo_trip_payment
from app.integrations.historical_quote import apply_commercial_discount
from app.voice.elevenlabs_trip import (
    _get_whatsapp_quote,
    _save_trip,
    _save_whatsapp_quote,
    _run_local_quote,
    _tracking_url,
    resolve_passenger,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/payments", tags=["payments"])
whatsapp_router = APIRouter(prefix="/elevenlabs", tags=["elevenlabs-payments"])

MERCADOPAGO_API = "https://api.mercadopago.com"
PASSENGER_PAYMENT_URL = os.getenv(
    "PASSENGER_PAYMENT_URL",
    "https://livre-pasajeros-production.up.railway.app/payment.html",
).strip()
PUBLIC_API_URL = os.getenv("PUBLIC_API_URL", "https://livre-cloud-production.up.railway.app").rstrip("/")
PASSENGER_APP_URL = os.getenv("PASSENGER_APP_URL", "https://livre-pasajeros-production.up.railway.app").rstrip("/")
PAY_LINK_TTL_MINUTES = 30
PAYER_EMAIL = os.getenv("LIVRE_PAYER_EMAIL", "pagos@livre.com.ar")


def _access_token() -> str:
    token = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="Mercado Pago todavía no está configurado")
    return token


def _provider_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {_access_token()}", "Content-Type": "application/json"}


def _quote_option(quote: dict, service_type_id: str) -> dict:
    return next(
        (item for item in (quote.get("options") or []) if str(item.get("transportTypeId")) == service_type_id),
        None,
    )


def _reference() -> str:
    return f"livre_payment:{uuid.uuid4()}"


def _payment_row(payment_id: int | None = None, reference: str | None = None) -> dict | None:
    with get_cursor() as cur:
        if payment_id is not None:
            cur.execute("SELECT * FROM livi_payments WHERE id = %s", (payment_id,))
        else:
            cur.execute("SELECT * FROM livi_payments WHERE external_reference = %s", (reference,))
        return cur.fetchone()


def _complete_payment(row: dict) -> dict:
    if row["status"] != "approved":
        raise HTTPException(status_code=409, detail="El pago todavía no está aprobado")
    if row.get("trip_id"):
        # Viaje creado antes de pagar: recién ahora se libera a los choferes.
        with get_cursor() as cur:
            cur.execute(
                """UPDATE livi_trips
                   SET status = CASE WHEN scheduled_at IS NOT NULL AND scheduled_at > NOW() THEN 'scheduled' ELSE 'searching' END,
                       updated_at = NOW()
                   WHERE id = %s AND status = 'pending'""",
                (row["trip_id"],),
            )
            cur.execute("UPDATE livi_payments SET completed_at = COALESCE(completed_at, NOW()) WHERE id = %s", (row["id"],))
        return {"trip_id": row["trip_id"], "tracking_url": _tracking_url(row.get("tracking_token")), "status": "approved"}

    source = row.get("source") or "whatsapp"
    quote = _get_whatsapp_quote(row["quote_id"], row["conversation_id"], row["whatsapp_user"], source=source)
    if not quote:
        raise HTTPException(status_code=409, detail="La cotización venció o ya fue utilizada")
    selected = _quote_option(quote, str(row["service_type_id"]))
    if not selected:
        raise HTTPException(status_code=409, detail="El servicio ya no coincide con la cotización")
    amount = Decimal(str(selected.get("pricePointToPoint", selected.get("price"))))
    expected = Decimal(str(row["amount"])) + Decimal(str(row.get("wallet_amount") or 0))
    if amount != expected:
        raise HTTPException(status_code=409, detail="El importe pagado no coincide con la cotización")

    financials = apply_commercial_discount(selected)
    trip_id, tracking_token = _save_trip(
        conversation_id=row["conversation_id"],
        origen=quote["origen"],
        destino=quote["destino"],
        whatsapp_user=row["whatsapp_user"],
        whatsapp_phone=quote.get("whatsapp_phone") or "",
        passenger_name=quote.get("passenger_name") or "",
        user_id=row.get("user_id"),
        service_type_id=str(row["service_type_id"]),
        service_type_name="Livre Ahorro",
        quote_id=row["quote_id"],
        fare=Decimal(str(financials["originalFare"])),
        original_fare=Decimal(str(financials["originalFare"])),
        discount_percentage=Decimal(str(financials["discountPercentage"])),
        discount_amount=Decimal(str(financials["discountAmount"])),
        final_fare=Decimal(str(financials["finalFare"])),
        fare_source="official",
        source=source,
        status="searching",
    )
    with get_cursor() as cur:
        cur.execute(
            "UPDATE livi_whatsapp_quotes SET consumed_at = NOW() WHERE quote_id = %s AND consumed_at IS NULL",
            (row["quote_id"],),
        )
        cur.execute(
            "UPDATE livi_payments SET trip_id = %s, tracking_token = %s, completed_at = NOW() WHERE id = %s AND trip_id IS NULL RETURNING id",
            (trip_id, tracking_token, row["id"]),
        )
    return {"trip_id": trip_id, "tracking_url": _tracking_url(tracking_token), "status": "approved"}


def _require_bot_auth(request: Request) -> None:
    """Exige la clave del agente de voz/WhatsApp (activable con BOT_PAYMENT_AUTH=1)."""
    if os.getenv("BOT_PAYMENT_AUTH", "0").strip() != "1":
        return
    tool_secret = os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")
    provided = request.headers.get("x-livre-tool-secret", "")
    if not tool_secret or not hmac.compare_digest(provided, tool_secret):
        raise HTTPException(status_code=401, detail="No autorizado")


@router.post("/mercadopago/create")
def create_mercadopago_link(payload: dict, request: Request = None):
    """Crea un link de pago para una cotización Ahorro aún no consumida."""
    if request is not None:
        _require_bot_auth(request)
    if str(payload.get("service_type_id")) != "2":
        raise HTTPException(status_code=422, detail="Sólo Livre Ahorro requiere pago anticipado")
    quote_id = str(payload.get("quote_id") or "").strip()
    conversation_id = str(payload.get("conversation_id") or "").strip()
    whatsapp_user = str(payload.get("whatsapp_user") or "").strip()
    if not quote_id or not conversation_id or not whatsapp_user:
        raise HTTPException(status_code=422, detail="Faltan datos de la cotización o del pasajero")
    source = str(payload.get("source") or "whatsapp")
    user_id = str(payload.get("user_id") or "").strip() or None
    if source not in {"whatsapp", "passenger"}:
        raise HTTPException(status_code=422, detail="Origen de pago inválido")
    if not demo.enabled():
        _access_token()
    quote = _get_whatsapp_quote(quote_id, conversation_id, whatsapp_user, source=source)
    if not quote:
        raise HTTPException(status_code=404, detail="Cotización no encontrada, vencida o ya utilizada")
    selected = _quote_option(quote, "2")
    if not selected:
        raise HTTPException(status_code=409, detail="La cotización no contiene Livre Ahorro")
    amount = Decimal(str(selected.get("pricePointToPoint", selected.get("price"))))
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO livi_payments
               (provider, source, user_id, quote_id, conversation_id, whatsapp_user, service_type_id, amount, status, external_reference)
               VALUES ('mercadopago', %s, %s, %s, %s, %s, 2, %s, 'created', '') RETURNING id""",
            (source, user_id, quote_id, conversation_id, whatsapp_user, amount),
        )
        payment_id = cur.fetchone()["id"]
        reference = _reference()
        pay_token = secrets.token_urlsafe(24)
        cur.execute(
            "UPDATE livi_payments SET external_reference = %s, pay_token = %s, pay_token_expires_at = NOW() + INTERVAL '30 minutes' WHERE id = %s",
            (reference, pay_token, payment_id),
        )
    if demo.enabled():
        from app.demo.payments import demo_approve
        return {**demo_approve(payment_id, reference), "payment_id": payment_id, "amount": float(amount), "currency": "ARS", "service_type_id": 2}

    preference = {
        "items": [{"title": "Livre Ahorro", "quantity": 1, "currency_id": "ARS", "unit_price": float(amount)}],
        "external_reference": reference,
        "notification_url": f"{PUBLIC_API_URL}/payments/mercadopago/webhook",
        "back_urls": {"success": f"{PASSENGER_PAYMENT_URL}?reference={reference}", "pending": f"{PASSENGER_PAYMENT_URL}?reference={reference}", "failure": f"{PASSENGER_PAYMENT_URL}?reference={reference}"},
        "auto_return": "approved",
        "metadata": {"payment_id": payment_id, "quote_id": quote_id, "conversation_id": conversation_id, "whatsapp_user": whatsapp_user, "service_type_id": 2},
    }
    try:
        response = httpx.post(f"{MERCADOPAGO_API}/checkout/preferences", headers=_provider_headers(), json=preference, timeout=20.0)
        response.raise_for_status()
        provider = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        with get_cursor() as cur:
            cur.execute("UPDATE livi_payments SET status = 'failed', provider_response = %s::jsonb WHERE id = %s", (json.dumps({"error": str(exc)}), payment_id))
        raise HTTPException(status_code=502, detail="Mercado Pago no pudo crear el link") from exc
    init_point = provider.get("init_point") or provider.get("sandbox_init_point")
    if not init_point:
        raise HTTPException(status_code=502, detail="Mercado Pago no devolvió un link de pago")
    with get_cursor() as cur:
        cur.execute("UPDATE livi_payments SET provider_preference_id = %s, init_point = %s, provider_response = %s::jsonb WHERE id = %s", (provider.get("id"), init_point, json.dumps(provider), payment_id))
    return {"payment_id": payment_id, "reference": reference, "payment_url": init_point, "pay_url": f"{PASSENGER_APP_URL}/pagar.html?t={pay_token}", "amount": float(amount), "currency": "ARS", "service_type_id": 2}


@router.post("/passenger/create")
def passenger_payment_link(payload: dict, user: dict = Depends(require_auth)):
    """Crea el pago Ahorro desde la app pasajero sin crear aún el viaje."""
    origin = str(payload.get("origin") or "").strip()
    destination = str(payload.get("destination") or "").strip()
    if not origin or not destination:
        raise HTTPException(status_code=422, detail="Faltan origen o destino")
    quote = _run_local_quote(origin, destination)
    if quote.get("error"):
        raise HTTPException(status_code=422, detail="No pudimos calcular el viaje")
    options = [item for item in quote.get("options", []) if str(item.get("transportTypeId")) in {"1", "2"}]
    conversation_id = f"web_{uuid.uuid4()}"
    passenger_key = f"user:{user['id']}"
    quote_id = _save_whatsapp_quote(
        conversation_id=conversation_id,
        whatsapp_user=passenger_key,
        origen=origin,
        destino=destination,
        options=options,
        source="passenger",
    )
    return create_mercadopago_link({
        "service_type_id": "2",
        "quote_id": quote_id,
        "conversation_id": conversation_id,
        "whatsapp_user": passenger_key,
        "source": "passenger",
        "user_id": user["id"],
    })


@router.post("/trip-link")
def trip_mp_link(payload: dict, request: Request):
    """Link de Mercado Pago para un viaje Ahorro ya pedido que espera el pago."""
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "anon").split(",")[0].strip()
    payment_action_limiter.check(f"pay-trip:{ip}")
    token = str(payload.get("tracking_token") or "").strip()
    if not token:
        raise HTTPException(status_code=422, detail="Falta el viaje")
    if demo_enabled():
        return demo_trip_payment(token)
    _access_token()
    with get_cursor() as cur:
        cur.execute(
            """SELECT id, status, conversation_id, whatsapp_user, original_fare, fare
               FROM livi_trips WHERE tracking_token = %s""",
            (token,),
        )
        trip = cur.fetchone()
        if not trip:
            raise HTTPException(status_code=404, detail="No encontramos el viaje")
        if trip["status"] != "pending":
            raise HTTPException(status_code=409, detail="Este viaje ya no espera un pago")
        amount = Decimal(str(trip["original_fare"] if trip["original_fare"] is not None else trip["fare"]))
        cur.execute(
            """SELECT external_reference, init_point FROM livi_payments
               WHERE trip_id = %s AND status = 'created' AND init_point IS NOT NULL
               ORDER BY id DESC LIMIT 1""",
            (trip["id"],),
        )
        existing = cur.fetchone()
        if existing:
            return {"payment_url": existing["init_point"], "reference": existing["external_reference"], "amount": float(amount)}
        cur.execute("UPDATE livi_payments SET status = 'cancelled' WHERE trip_id = %s AND status = 'created'", (trip["id"],))
        reference = _reference()
        cur.execute(
            """INSERT INTO livi_payments
               (provider, source, quote_id, conversation_id, whatsapp_user, service_type_id, amount, status,
                external_reference, trip_id, tracking_token)
               VALUES ('mercadopago', 'passenger', %s, %s, %s, 2, %s, 'created', %s, %s, %s) RETURNING id""",
            (f"trip:{trip['id']}:{reference[-8:]}", trip["conversation_id"] or f"trip:{trip['id']}",
             trip["whatsapp_user"] or "web", amount, reference, trip["id"], token),
        )
        payment_id = cur.fetchone()["id"]
    preference = {
        "items": [{"title": "Viaje Livre Ahorro", "quantity": 1, "currency_id": "ARS", "unit_price": float(amount)}],
        "external_reference": reference,
        "notification_url": f"{PUBLIC_API_URL}/payments/mercadopago/webhook",
        "back_urls": {k: f"{PASSENGER_PAYMENT_URL}?reference={reference}" for k in ("success", "pending", "failure")},
        "auto_return": "approved",
        "metadata": {"payment_id": payment_id, "trip_id": trip["id"], "service_type_id": 2},
    }
    try:
        response = httpx.post(f"{MERCADOPAGO_API}/checkout/preferences", headers=_provider_headers(), json=preference, timeout=20.0)
        response.raise_for_status()
        provider = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        with get_cursor() as cur:
            cur.execute("UPDATE livi_payments SET status = 'failed' WHERE id = %s", (payment_id,))
        raise HTTPException(status_code=502, detail="Mercado Pago no pudo crear el link") from exc
    init_point = provider.get("init_point")
    if not init_point:
        raise HTTPException(status_code=502, detail="Mercado Pago no devolvió un link de pago")
    with get_cursor() as cur:
        cur.execute(
            "UPDATE livi_payments SET provider_preference_id = %s, init_point = %s, provider_response = %s::jsonb WHERE id = %s",
            (provider.get("id"), init_point, json.dumps(provider), payment_id),
        )
    return {"payment_url": init_point, "reference": reference, "amount": float(amount)}


@router.post("/passenger/mp-link")
def passenger_mp_link(payload: dict, request: Request):
    """App de pasajeros sin cuenta: devuelve directo el link de Mercado Pago para Livre Ahorro."""
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "anon").split(",")[0].strip()
    payment_action_limiter.check(f"pay-web:{ip}")
    origin = str(payload.get("origin") or "").strip()
    destination = str(payload.get("destination") or "").strip()
    if not origin or not destination:
        raise HTTPException(status_code=422, detail="Faltan origen o destino")
    quote = _run_local_quote(origin, destination)
    if quote.get("error"):
        raise HTTPException(status_code=422, detail="No pudimos calcular el viaje")
    options = [item for item in quote.get("options", []) if str(item.get("transportTypeId")) in {"1", "2"}]
    phone = "".join(ch for ch in str(payload.get("phone") or "") if ch.isdigit())
    name = " ".join(str(payload.get("name") or "").split())[:160]
    conversation_id = f"web_{uuid.uuid4()}"
    passenger_key = phone or f"web:{uuid.uuid4().hex[:12]}"
    quote_id = _save_whatsapp_quote(
        conversation_id=conversation_id, whatsapp_user=passenger_key, whatsapp_phone=phone,
        origen=origin, destino=destination, options=options, passenger_name=name, source="passenger",
    )
    result = create_mercadopago_link({
        "service_type_id": "2", "quote_id": quote_id, "conversation_id": conversation_id,
        "whatsapp_user": passenger_key, "source": "passenger",
    })
    return {"payment_url": result["payment_url"], "reference": result["reference"], "amount": result["amount"]}


@whatsapp_router.post("/payment-link")
def whatsapp_payment_link(payload: dict, request: Request):
    """Tool de WhatsApp: devuelve el link para pagar Livre Ahorro."""
    _require_bot_auth(request)
    whatsapp_user, _, conversation_id = resolve_passenger(payload, request.headers)
    payload = {**payload, "whatsapp_user": whatsapp_user, "conversation_id": conversation_id}
    result = create_mercadopago_link(payload, request)
    return {
        # Link directo de Mercado Pago: no pasa por la cuenta ni la billetera de Livre.
        "result": f"Link de pago de Livre Ahorro (Mercado Pago): {result['payment_url']}. Una vez aprobado, se confirma el viaje y se entrega el seguimiento.",
        **result,
    }


def _refund_wallet_part(row: dict) -> None:
    """Devuelve al saldo lo que se descontó para un pago que no se completó."""
    if Decimal(str(row.get("wallet_amount") or 0)) <= 0 or row.get("wallet_refunded_at") is not None:
        return
    with get_cursor() as cur:
        cur.execute(
            "UPDATE livi_payments SET wallet_refunded_at = NOW() WHERE id = %s AND wallet_refunded_at IS NULL RETURNING id, wallet_amount",
            (row["id"],),
        )
        marked = cur.fetchone()
        if not marked:
            return
        cur.execute(
            """INSERT INTO livre_wallet_accounts (user_id, balance) VALUES (%s, %s)
               ON CONFLICT (user_id) DO UPDATE SET balance = livre_wallet_accounts.balance + EXCLUDED.balance, updated_at = NOW()""",
            (row["user_id"], marked["wallet_amount"]),
        )


def _release_stale_wallet_payments(cur, user_id: str) -> None:
    """Pagos con Mercado Pago que vencieron sin pagarse: devuelve el saldo usado."""
    cur.execute(
        """SELECT id, user_id, wallet_amount FROM livi_payments
           WHERE user_id = %s AND wallet_amount > 0 AND wallet_refunded_at IS NULL
             AND status = 'created' AND created_at < NOW() - INTERVAL '30 minutes'
           FOR UPDATE""",
        (user_id,),
    )
    for stale in cur.fetchall():
        cur.execute("UPDATE livi_payments SET status = 'expired' WHERE id = %s", (stale["id"],))
        _refund_wallet_part(stale)


@router.post("/passenger/wallet-pay")
def passenger_wallet_pay(payload: dict, user: dict = Depends(require_auth)):
    payment_action_limiter.check(f"pay:{user['id']}")
    """Livre Ahorro pagado con saldo; lo que falte se cobra con Mercado Pago."""
    origin = str(payload.get("origin") or "").strip()
    destination = str(payload.get("destination") or "").strip()
    if not origin or not destination:
        raise HTTPException(status_code=422, detail="Faltan origen o destino")
    quote = _run_local_quote(origin, destination)
    if quote.get("error"):
        raise HTTPException(status_code=422, detail="No pudimos calcular el viaje")
    options = [item for item in quote.get("options", []) if str(item.get("transportTypeId")) in {"1", "2"}]
    conversation_id = f"web_{uuid.uuid4()}"
    passenger_key = f"user:{user['id']}"
    user_id = str(user["id"])
    quote_id = _save_whatsapp_quote(
        conversation_id=conversation_id, whatsapp_user=passenger_key,
        origen=origin, destino=destination, options=options, source="passenger",
    )
    stored = _get_whatsapp_quote(quote_id, conversation_id, passenger_key, source="passenger")
    selected = _quote_option(stored or {}, "2")
    if not selected:
        raise HTTPException(status_code=409, detail="La cotización no contiene Livre Ahorro")
    price = Decimal(str(selected.get("pricePointToPoint", selected.get("price"))))
    mode = str(payload.get("mode") or "auto")

    with get_cursor() as cur:
        _release_stale_wallet_payments(cur, user_id)
        cur.execute("SELECT balance FROM livre_wallet_accounts WHERE user_id = %s FOR UPDATE", (user_id,))
        account = cur.fetchone()
        balance = Decimal(str(account["balance"])) if account else Decimal("0")
        if mode == "auto" and balance < price:
            # No alcanza el saldo: no se descuenta nada. La app le ofrece pagar o cargar saldo.
            return {"needs_payment": True, "price": float(price), "wallet_balance": float(balance), "missing": float(price - balance), "quote_id": quote_id}
        # mode "mp": se paga el viaje entero con Mercado Pago, sin tocar el saldo.
        applied = Decimal("0") if mode == "mp" else min(balance, price)
        if applied > 0:
            from app.passenger.otp import require_grant as _grant
            _grant(cur, user_id, "wallet_pay")
        remainder = price - applied
        if applied > 0:
            cur.execute(
                "UPDATE livre_wallet_accounts SET balance = balance - %s, updated_at = NOW() WHERE user_id = %s",
                (applied, user_id),
            )
        reference = _reference()
        provider_name = "wallet" if remainder == 0 else "mercadopago"
        status = "approved" if remainder == 0 else "created"
        cur.execute(
            """INSERT INTO livi_payments
               (provider, source, user_id, quote_id, conversation_id, whatsapp_user, service_type_id,
                amount, status, external_reference, wallet_amount)
               VALUES (%s, 'passenger', %s, %s, %s, %s, 2, %s, %s, %s, %s) RETURNING id""",
            (provider_name, user_id, quote_id, conversation_id, passenger_key, remainder, status, reference, applied),
        )
        payment_id = cur.fetchone()["id"]

    if remainder == 0:
        result = _complete_payment(_payment_row(payment_id=payment_id))
        return {**result, "paid_with_wallet": float(applied), "charged_mercadopago": 0.0}

    if demo.enabled():
        from app.demo.payments import demo_approve
        return {**demo_approve(payment_id, reference), "wallet_applied": float(applied), "amount_to_pay": float(remainder), "wallet_balance_before": float(balance),
                "paid_with_wallet": float(applied), "charged_mercadopago": float(remainder), "price": float(price)}
    # Lo que falta se cobra con Mercado Pago. El link vence en 30 minutos.
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    preference = {
        "items": [{"title": "Livre Ahorro (diferencia)", "quantity": 1, "currency_id": "ARS", "unit_price": float(remainder)}],
        "external_reference": reference,
        "notification_url": f"{PUBLIC_API_URL}/payments/mercadopago/webhook",
        "back_urls": {"success": f"{PASSENGER_PAYMENT_URL}?reference={reference}", "pending": f"{PASSENGER_PAYMENT_URL}?reference={reference}", "failure": f"{PASSENGER_PAYMENT_URL}?reference={reference}"},
        "auto_return": "approved",
        "expires": True,
        "expiration_date_to": expires_at,
        "metadata": {"payment_id": payment_id, "quote_id": quote_id, "wallet_amount": float(applied)},
    }
    try:
        response = httpx.post(f"{MERCADOPAGO_API}/checkout/preferences", headers=_provider_headers(), json=preference, timeout=20.0)
        response.raise_for_status()
        provider = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        # Sin link no hay pago: devolvemos el saldo descontado.
        _refund_wallet_part({"id": payment_id, "user_id": user_id, "wallet_amount": applied, "wallet_refunded_at": None})
        with get_cursor() as cur:
            cur.execute("UPDATE livi_payments SET status = 'failed' WHERE id = %s", (payment_id,))
        raise HTTPException(status_code=502, detail="Mercado Pago no pudo crear el pago. Tu saldo no fue descontado.") from exc
    init_point = provider.get("init_point")
    if not init_point:
        _refund_wallet_part({"id": payment_id, "user_id": user_id, "wallet_amount": applied, "wallet_refunded_at": None})
        raise HTTPException(status_code=502, detail="Mercado Pago no devolvió un link de pago")
    with get_cursor() as cur:
        cur.execute(
            "UPDATE livi_payments SET provider_preference_id = %s, init_point = %s, provider_response = %s::jsonb WHERE id = %s",
            (provider.get("id"), init_point, json.dumps(provider), payment_id),
        )
    return {"payment_url": init_point, "preference_id": provider.get("id"), "reference": reference, "wallet_applied": float(applied), "amount_to_pay": float(remainder), "wallet_balance_before": float(balance), "paid_with_wallet": float(applied), "charged_mercadopago": float(remainder), "price": float(price)}


@router.post("/mercadopago/webhook")
def mercadopago_webhook(request: Request, payload: dict):
    """Lee el estado real en Mercado Pago y actualiza el pago local."""
    data = payload.get("data") or {}
    provider_payment_id = str(data.get("id") or payload.get("id") or "").strip()
    if not provider_payment_id:
        return {"received": True, "ignored": "missing_payment_id"}
    try:
        response = httpx.get(f"{MERCADOPAGO_API}/v1/payments/{provider_payment_id}", headers=_provider_headers(), timeout=20.0)
        response.raise_for_status()
        provider = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Mercado Pago webhook read-back failed payment=%s error=%s", provider_payment_id, exc)
        raise HTTPException(status_code=502, detail="No se pudo verificar el pago en Mercado Pago") from exc
    reference = provider.get("external_reference")
    status = str(provider.get("status") or "unknown")
    if str(reference or "").startswith("livre_wallet:"):
        from app.passenger.wallet import credit_deposit
        return credit_deposit(str(reference), status, provider_payment_id)
    if str(reference or "").startswith("livre_stop_charge:"):
        from app.mobility.trip_stops import mark_stop_charge_paid
        charge_id = int(str(reference).split(":", 1)[1])
        if status == "approved":
            mark_stop_charge_paid(charge_id, provider_payment_id)
        return {"received": True, "stop_charge_id": charge_id, "status": status}
    payment_method = str(provider.get("payment_method_id") or "").strip() or None
    payment_type = str(provider.get("payment_type_id") or "").strip() or None
    paid_at = provider.get("date_approved") or provider.get("date_last_updated")
    with get_cursor() as cur:
        cur.execute("""UPDATE livi_payments
            SET status = %s, payment_method = %s, payment_type = %s, paid_at = %s,
                provider_payment_id = %s, provider_response = %s::jsonb, updated_at = NOW()
            WHERE external_reference = %s RETURNING id, user_id, wallet_amount, wallet_refunded_at""", (status, payment_method, payment_type, paid_at, provider_payment_id, json.dumps(provider), reference))
        row = cur.fetchone()
    if row and status in {"rejected", "cancelled"}:
        _refund_wallet_part(row)
    result = {"received": True, "payment_id": row["id"] if row else None, "status": status}
    if row and status == "approved":
        try:
            result.update(_complete_payment(_payment_row(payment_id=row["id"])))
        except HTTPException as exc:
            # El retorno del checkout puede reintentar la confirmación si la
            # cotización quedó bloqueada o hubo una carrera con otro webhook.
            log.warning("Payment approved but trip completion pending id=%s status=%s", row["id"], exc.status_code)
    return result


@router.get("/status")
def payment_status(reference: str):
    row = _payment_row(reference=reference)
    if not row:
        raise HTTPException(status_code=404, detail="Pago no encontrado")
    result = {"reference": reference, "status": row["status"], "amount": float(row["amount"]), "currency": "ARS", "tracking_url": _tracking_url(row.get("tracking_token"))}
    return result


@router.post("/complete")
def complete_payment(payload: dict):
    reference = str(payload.get("reference") or "").strip()
    row = _payment_row(reference=reference)
    if not row:
        raise HTTPException(status_code=404, detail="Pago no encontrado")
    return _complete_payment(row)


# --- Tarjetas guardadas del pasajero (app) ---
# La tarjeta se captura en el formulario de Mercado Pago (token de un solo uso).
# Acá sólo guardamos el cliente y el id de la tarjeta; nunca número ni CVV.

def _card_public(row: dict) -> dict:
    return {
        "id": row["id"],
        "mp_card_id": row.get("mp_card_id") or "",
        "brand": row.get("brand") or "",
        "last_four": row.get("last_four") or "",
        "expiration_month": row.get("expiration_month"),
        "expiration_year": row.get("expiration_year"),
        "is_default": bool(row.get("is_default")),
    }


def _mp_customer_for_user(user: dict) -> str:
    user_id = str(user["id"])
    with get_cursor() as cur:
        cur.execute("SELECT mp_customer_id FROM livre_passenger_payment_profiles WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    if row:
        return row["mp_customer_id"]
    email = str(user.get("email") or "").strip()
    if "@" not in email:
        raise HTTPException(status_code=422, detail="Tu cuenta necesita un correo para guardar tarjetas")
    try:
        response = httpx.post(
            f"{MERCADOPAGO_API}/v1/customers",
            headers=_provider_headers(),
            json={"email": email, "description": f"livre_user:{user_id}"},
            timeout=20.0,
        )
        response.raise_for_status()
        customer_id = str(response.json()["id"])
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.warning("[SAVED CARDS] no se pudo crear cliente mp user=%s err=%s", user_id, exc)
        raise HTTPException(status_code=502, detail="Mercado Pago no pudo preparar tu cuenta de pago") from exc
    with get_cursor() as cur:
        cur.execute(
            """INSERT INTO livre_passenger_payment_profiles (user_id, mp_customer_id)
               VALUES (%s, %s) ON CONFLICT (user_id) DO NOTHING""",
            (user_id, customer_id),
        )
        cur.execute("SELECT mp_customer_id FROM livre_passenger_payment_profiles WHERE user_id = %s", (user_id,))
        return cur.fetchone()["mp_customer_id"]


@router.get("/passenger/cards")
def list_passenger_cards(user: dict = Depends(require_auth)):
    with get_cursor() as cur:
        cur.execute(
            """SELECT * FROM livre_passenger_saved_cards
               WHERE user_id = %s AND deleted_at IS NULL
               ORDER BY is_default DESC, created_at DESC""",
            (str(user["id"]),),
        )
        rows = cur.fetchall()
    return {"cards": [_card_public(row) for row in rows]}


@router.post("/passenger/cards")
def add_passenger_card(payload: dict, user: dict = Depends(require_auth)):
    payment_action_limiter.check(f"pay:{user['id']}")
    """Vincula una tarjeta usando el token que devuelve el formulario de Mercado Pago."""
    token = str(payload.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=422, detail="Falta el token de la tarjeta")
    _access_token()
    from app.passenger.otp import require_grant as _grant
    with get_cursor() as cur:
        _grant(cur, str(user["id"]), "card_add")
    customer_id = _mp_customer_for_user(user)
    try:
        response = httpx.post(
            f"{MERCADOPAGO_API}/v1/customers/{customer_id}/cards",
            headers=_provider_headers(),
            json={"token": token},
            timeout=20.0,
        )
        response.raise_for_status()
        card = response.json()
    except httpx.HTTPStatusError as exc:
        log.warning("[SAVED CARDS] mp rechazó la tarjeta user=%s status=%s", user["id"], exc.response.status_code)
        raise HTTPException(status_code=422, detail="Mercado Pago no pudo guardar la tarjeta. Probá con otra.") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Mercado Pago no respondió. Probá de nuevo.") from exc

    user_id = str(user["id"])
    mp_card_id = str(card.get("id") or "")
    if not mp_card_id:
        raise HTTPException(status_code=502, detail="Mercado Pago no devolvió la tarjeta")
    with get_cursor() as cur:
        cur.execute("SELECT COUNT(*) AS total FROM livre_passenger_saved_cards WHERE user_id = %s AND deleted_at IS NULL", (user_id,))
        is_first = cur.fetchone()["total"] == 0
        cur.execute(
            """INSERT INTO livre_passenger_saved_cards
               (user_id, mp_card_id, brand, last_four, expiration_month, expiration_year, cardholder_name, is_default)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (user_id, mp_card_id) DO UPDATE SET deleted_at = NULL
               RETURNING *""",
            (
                user_id,
                mp_card_id,
                (card.get("payment_method") or {}).get("id") or card.get("issuer", {}).get("name") or "",
                str(card.get("last_four_digits") or ""),
                card.get("expiration_month"),
                card.get("expiration_year"),
                ((card.get("cardholder") or {}).get("name") or "")[:120],
                is_first,
            ),
        )
        row = cur.fetchone()
    return _card_public(row)


@router.delete("/passenger/cards/{card_id}")
def remove_passenger_card(card_id: int, user: dict = Depends(require_auth)):
    with get_cursor() as cur:
        cur.execute(
            """UPDATE livre_passenger_saved_cards SET deleted_at = NOW(), is_default = FALSE
               WHERE id = %s AND user_id = %s AND deleted_at IS NULL RETURNING mp_card_id""",
            (card_id, str(user["id"])),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Tarjeta no encontrada")
    customer = None
    with get_cursor() as cur:
        cur.execute("SELECT mp_customer_id FROM livre_passenger_payment_profiles WHERE user_id = %s", (str(user["id"]),))
        customer = cur.fetchone()
    if customer:
        try:
            httpx.delete(
                f"{MERCADOPAGO_API}/v1/customers/{customer['mp_customer_id']}/cards/{row['mp_card_id']}",
                headers=_provider_headers(),
                timeout=20.0,
            )
        except httpx.HTTPError as exc:
            log.warning("[SAVED CARDS] no se pudo borrar en mp card=%s err=%s", card_id, exc)
    return {"deleted": True}


@router.post("/passenger/wallet/charge-card")
def charge_wallet_with_card(payload: dict, user: dict = Depends(require_auth)):
    """Carga saldo con una tarjeta guardada. El token lo genera el formulario de Mercado Pago en la app."""
    from app.passenger.wallet import WALLET_REFERENCE_PREFIX, validate_deposit_amount, credit_deposit
    amount = validate_deposit_amount(payload.get("amount"))
    token = str(payload.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=422, detail="Falta confirmar la tarjeta")
    payment_action_limiter.check(f"pay:{user['id']}")
    user_id = str(user["id"])
    access = _access_token()
    with get_cursor() as cur:
        cur.execute("SELECT mp_customer_id FROM livre_passenger_payment_profiles WHERE user_id = %s", (user_id,))
        profile = cur.fetchone()
        if not profile:
            raise HTTPException(status_code=409, detail="Primero agregá una tarjeta")
        reference = f"{WALLET_REFERENCE_PREFIX}{uuid.uuid4()}"
        cur.execute(
            "INSERT INTO livre_wallet_deposits (user_id, amount, status, external_reference) VALUES (%s, %s, 'created', %s) RETURNING id",
            (user_id, amount, reference),
        )
        deposit_id = cur.fetchone()["id"]
    body = {
        "transaction_amount": float(amount),
        "token": token,
        "description": "Saldo Livre",
        "installments": 1,
        "payer": {"type": "customer", "id": profile["mp_customer_id"]},
        "external_reference": reference,
        "statement_descriptor": "LIVRE",
        "notification_url": f"{PUBLIC_API_URL}/payments/mercadopago/webhook",
        "metadata": {"wallet_deposit_id": deposit_id, "user_id": user_id},
    }
    try:
        response = httpx.post(
            f"{MERCADOPAGO_API}/v1/payments",
            headers={"Authorization": f"Bearer {access}", "Content-Type": "application/json", "X-Idempotency-Key": reference},
            json=body,
            timeout=30.0,
        )
        provider = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Mercado Pago no respondió. Probá de nuevo.") from exc
    status = str(provider.get("status") or "rejected")
    payment_id = str(provider.get("id") or "")
    if status == "approved":
        credit_deposit(reference, "approved", payment_id)
    else:
        with get_cursor() as cur:
            cur.execute(
                "UPDATE livre_wallet_deposits SET status = %s, provider_payment_id = %s, updated_at = NOW() WHERE id = %s",
                (status, payment_id, deposit_id),
            )
    with get_cursor() as cur:
        cur.execute("SELECT balance FROM livre_wallet_accounts WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    detail = provider.get("status_detail") or ""
    return {"status": status, "status_detail": detail, "balance": float(row["balance"]) if row else 0.0}


# --- Página de pago de Livre (link que sale desde WhatsApp o la app) ---
# El token es aleatorio, vence en 30 minutos y sólo sirve para ese viaje y ese monto.

def _pay_link_row(token: str) -> dict:
    if not token or len(token) < 20:
        raise HTTPException(status_code=404, detail="Link no válido")
    with get_cursor() as cur:
        cur.execute(
            "SELECT * FROM livi_payments WHERE pay_token = %s AND pay_token_expires_at IS NOT NULL",
            (token,),
        )
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Link no válido")
    return row


@router.get("/pay-link/{token}")
def pay_link_info(token: str):
    row = _pay_link_row(token)
    quote = _get_whatsapp_quote(row["quote_id"], row["conversation_id"], row["whatsapp_user"], source=row.get("source") or "whatsapp") or {}
    expired = row["pay_token_expires_at"] < datetime.now(timezone.utc)
    return {
        "amount": float(row["amount"]),
        "currency": "ARS",
        "service": "Livre Ahorro",
        "origin": quote.get("origen") or "",
        "destination": quote.get("destino") or "",
        "status": row["status"],
        "expired": bool(expired and row["status"] == "created"),
        "tracking_url": _tracking_url(row.get("tracking_token")) if row.get("trip_id") else None,
    }


@router.post("/pay-link/{token}/card")
def pay_link_card(token: str, payload: dict):
    """Cobra el viaje con la tarjeta que cargó el cliente en la página de Livre."""
    mp_token = str(payload.get("token") or "").strip()
    if not mp_token:
        raise HTTPException(status_code=422, detail="Falta confirmar la tarjeta")
    row = _pay_link_row(token)
    if row["status"] == "approved":
        return {"status": "approved", **_complete_payment(_payment_row(payment_id=row["id"]))}
    if row["status"] != "created" or row["pay_token_expires_at"] < datetime.now(timezone.utc):
        raise HTTPException(status_code=409, detail="Este link ya no está disponible. Pedí un viaje nuevo.")
    access = _access_token()
    body = {
        "transaction_amount": float(row["amount"]),
        "token": mp_token,
        "description": "Livre Ahorro",
        "installments": 1,
        "payer": {"email": PAYER_EMAIL},
        "external_reference": row["external_reference"],
        "statement_descriptor": "LIVRE",
        "notification_url": f"{PUBLIC_API_URL}/payments/mercadopago/webhook",
        "metadata": {"payment_id": row["id"], "quote_id": row["quote_id"]},
    }
    try:
        response = httpx.post(
            f"{MERCADOPAGO_API}/v1/payments",
            headers={"Authorization": f"Bearer {access}", "Content-Type": "application/json", "X-Idempotency-Key": row["external_reference"]},
            json=body,
            timeout=30.0,
        )
        provider = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Mercado Pago no respondió. Probá de nuevo.") from exc
    status = str(provider.get("status") or "rejected")
    with get_cursor() as cur:
        cur.execute(
            """UPDATE livi_payments SET status = %s, provider_payment_id = %s, provider_response = %s::jsonb,
               paid_at = CASE WHEN %s = 'approved' THEN NOW() ELSE paid_at END, updated_at = NOW()
               WHERE id = %s""",
            (status, str(provider.get("id") or ""), json.dumps(provider), status, row["id"]),
        )
    if status == "approved":
        result = _complete_payment(_payment_row(payment_id=row["id"]))
        return {"status": "approved", **result}
    return {"status": status, "status_detail": provider.get("status_detail") or ""}
