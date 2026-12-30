"""Pago simulado: en la demo no existe Mercado Pago ni se mueve dinero."""
import os
import uuid

from fastapi import HTTPException

from app.core.database import get_cursor


def demo_trip_payment(token: str) -> dict:
    with get_cursor() as cur:
        cur.execute("""UPDATE livi_trips SET status = 'searching', payment_status = 'paid', payment_method = 'mercadopago',
                              payment_provider = 'demo', paid_at = NOW(), updated_at = NOW()
                        WHERE tracking_token = %s AND status = 'pending' RETURNING id, COALESCE(original_fare, fare) AS amount""", (token,))
        trip = cur.fetchone()
    if not trip:
        raise HTTPException(status_code=409, detail="Este viaje ya no espera un pago")
    app_url = os.getenv("PASSENGER_APP_URL", "").rstrip("/")
    return {"payment_url": f"{app_url}/?token={token}", "reference": f"demo-{trip['id']}", "amount": float(trip["amount"])}


def demo_wallet_deposit(user_id: str, amount) -> dict:
    reference = f"livre_wallet:demo-{uuid.uuid4()}"
    with get_cursor() as cur:
        cur.execute("""INSERT INTO livre_wallet_deposits (user_id, amount, status, external_reference, credited_at)
                       VALUES (%s, %s, 'credited', %s, NOW()) RETURNING id""", (user_id, amount, reference))
        deposit_id = cur.fetchone()["id"]
        cur.execute("""INSERT INTO livre_wallet_accounts (user_id, balance) VALUES (%s, %s)
                       ON CONFLICT (user_id) DO UPDATE
                       SET balance = livre_wallet_accounts.balance + EXCLUDED.balance, updated_at = NOW()""", (user_id, amount))
    return {"deposit_id": deposit_id, "amount": float(amount), "payment_url": None, "preference_id": "demo", "reference": reference}


def demo_approve(payment_id: int, reference: str) -> dict:
    """Aprueba en el momento un pago que en la suite real iría a Mercado Pago, y libera el viaje."""
    from app.payments.router import _complete_payment, _payment_row
    with get_cursor() as cur:
        cur.execute("UPDATE livi_payments SET status = 'approved' WHERE id = %s", (payment_id,))
    done = _complete_payment(_payment_row(payment_id=payment_id))
    return {"reference": reference, "payment_url": done["tracking_url"], "pay_url": done["tracking_url"], "preference_id": "demo", "trip_id": done["trip_id"]}
