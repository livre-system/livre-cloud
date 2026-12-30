"""Pago simulado: en la demo no existe Mercado Pago ni se mueve dinero."""
import os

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
