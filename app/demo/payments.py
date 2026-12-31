"""Pago simulado: en la demo no existe Mercado Pago ni se mueve dinero."""
import os
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException

from app.core.database import get_cursor, get_cursor_dep


router = APIRouter(prefix="/demo/pago", tags=["demo"])


def _page(key: str) -> str:
    return f"{os.getenv('PASSENGER_APP_URL', '').rstrip('/')}/pago-demo.html?p={quote(key, safe='')}"


def _trip(cur, key: str):
    cur.execute("""SELECT id, status, tracking_token, origen, destino, COALESCE(original_fare, fare) AS amount
                     FROM livi_trips WHERE tracking_token = %s""", (key,))
    return cur.fetchone()


def demo_trip_payment(token: str) -> dict:
    """Pantalla de pago de prueba: el viaje sigue esperando hasta que toquen «Ya pagué»."""
    with get_cursor() as cur:
        trip = _trip(cur, token)
    if not trip or trip["status"] != "pending":
        raise HTTPException(status_code=409, detail="Este viaje ya no espera un pago")
    return {"payment_url": _page(token), "reference": f"demo-{trip['id']}", "amount": float(trip["amount"])}


def demo_link(reference: str) -> dict:
    """Igual, para los pagos que se piden por WhatsApp o desde el panel: el viaje se crea al tocar «Ya pagué»."""
    return {"reference": reference, "payment_url": _page(reference), "pay_url": _page(reference), "preference_id": "demo"}


@router.get("/{key}")
def info(key: str, cur=Depends(get_cursor_dep)):
    trip = _trip(cur, key)
    if trip:
        return {"amount": float(trip["amount"]), "origin": trip["origen"], "destination": trip["destino"],
                "pending": trip["status"] == "pending", "url": f"/?token={quote(key)}"}
    from app.payments.router import _payment_row, _tracking_url
    row = _payment_row(reference=key)
    if not row:
        raise HTTPException(status_code=404, detail="No encontramos este pago")
    cur.execute("SELECT origen, destino FROM livi_whatsapp_quotes WHERE quote_id = %s", (row["quote_id"],))
    trip = cur.fetchone() or {"origen": "", "destino": ""}
    return {"amount": float(row["amount"]), "origin": trip["origen"], "destination": trip["destino"],
            "pending": row["status"] == "created", "url": _tracking_url(row["tracking_token"]) if row.get("tracking_token") else "/"}


@router.post("/{key}")
def paid(key: str):
    """«Ya pagué»: recién ahora el viaje les llega a los choferes."""
    with get_cursor() as cur:
        if _trip(cur, key):
            cur.execute("""UPDATE livi_trips SET status = 'searching', payment_status = 'paid', payment_method = 'mercadopago',
                                  payment_provider = 'demo', paid_at = NOW(), updated_at = NOW()
                            WHERE tracking_token = %s AND status = 'pending'""", (key,))
            return {"url": f"/?token={quote(key)}"}
        cur.execute("SELECT id, trip_id FROM livi_payments WHERE external_reference = %s", (key,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No encontramos este pago")
    return {"url": demo_approve(row["id"], key)["payment_url"]}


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
