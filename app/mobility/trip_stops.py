"""Paradas adicionales del viaje: cálculo de la diferencia de precio y registro en la cuenta.

Reglas (acordadas con el operador):
- El precio se calcula por kilómetro del tarifario, sobre la ruta completa (origen, paradas, destino).
- Se cobra o acredita solo la diferencia contra el viaje original.
- Diferencia a cobrar de $50 o más: se cobra en el momento.
- Diferencia a cobrar menor a $50: queda en la cuenta del pasajero y se descuenta del próximo viaje.
- Diferencia a favor del pasajero, de cualquier monto: se acredita a la billetera.
- Nada queda sin registrar.
"""

from decimal import Decimal, ROUND_HALF_UP

CHARGE_NOW_MIN = Decimal("50")
CENT = Decimal("0.01")


def _q(value: Decimal) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def fare_for_km(km: Decimal | float | str, price_per_km: Decimal | float | str,
                fixed_cost: Decimal | float | str, *, ahorro: bool = False,
                ahorro_discount_pct: Decimal | float | str = 0) -> Decimal:
    """Tarifa Premium = km × precio por km + costo fijo. Ahorro = Premium con descuento."""
    premium = Decimal(str(km)) * Decimal(str(price_per_km)) + Decimal(str(fixed_cost))
    if ahorro:
        premium = premium * (Decimal("1") - Decimal(str(ahorro_discount_pct)) / Decimal("100"))
    return _q(premium)


def stop_difference(original_km, new_km, price_per_km, fixed_cost, *, ahorro=False,
                    ahorro_discount_pct=0) -> Decimal:
    """Diferencia a pagar (positiva) o a acreditar (negativa) al cambiar la ruta."""
    before = fare_for_km(original_km, price_per_km, fixed_cost, ahorro=ahorro,
                         ahorro_discount_pct=ahorro_discount_pct)
    after = fare_for_km(new_km, price_per_km, fixed_cost, ahorro=ahorro,
                        ahorro_discount_pct=ahorro_discount_pct)
    return _q(after - before)


def settlement_for(difference: Decimal) -> str:
    """Qué hacer con una diferencia: 'none', 'charge_now', 'carry_owed' o 'credit_wallet'."""
    d = Decimal(difference)
    if d == 0:
        return "none"
    if d < 0:
        return "credit_wallet"
    if d >= CHARGE_NOW_MIN:
        return "charge_now"
    return "carry_owed"


def record_difference(user_id: str, trip_id: int, difference: Decimal) -> dict:
    """Registra la diferencia en la cuenta del pasajero y devuelve qué corresponde hacer."""
    from app.core.database import get_cursor

    action = settlement_for(difference)
    if action == "none":
        return {"action": action, "amount": "0.00"}
    amount = _q(difference)
    with get_cursor() as cur:
        if action == "credit_wallet":
            credit = -amount
            cur.execute(
                """INSERT INTO livre_wallet_accounts (user_id, balance) VALUES (%s, %s)
                   ON CONFLICT (user_id) DO UPDATE
                   SET balance = livre_wallet_accounts.balance + EXCLUDED.balance, updated_at = NOW()""",
                (user_id, credit),
            )
            cur.execute(
                """INSERT INTO livre_trip_balance_ledger (user_id, trip_id, amount, kind, status, reason)
                   VALUES (%s, %s, %s, 'stop_credit', 'settled', 'Diferencia por ruta más corta')""",
                (user_id, trip_id, credit),
            )
        elif action == "carry_owed":
            cur.execute(
                """INSERT INTO livre_trip_balance_ledger (user_id, trip_id, amount, kind, status, reason)
                   VALUES (%s, %s, %s, 'stop_debt', 'open', 'Diferencia por parada, se descuenta del próximo viaje')""",
                (user_id, trip_id, amount),
            )
        else:  # charge_now: el cobro lo hace el flujo de pago; acá queda registrado
            cur.execute(
                """INSERT INTO livre_trip_balance_ledger (user_id, trip_id, amount, kind, status, reason)
                   VALUES (%s, %s, %s, 'stop_charge', 'pending_payment', 'Diferencia por parada a cobrar ahora')
                   RETURNING id""",
                (user_id, trip_id, amount),
            )
            charge_id = cur.fetchone()["id"]
            return {"action": action, "amount": str(amount), "charge_id": charge_id}
    return {"action": action, "amount": str(amount)}


def mark_stop_charge_paid(charge_id: int, provider_payment_id: str) -> bool:
    """Marca un cobro de parada como pagado. Devuelve True solo la primera vez."""
    from app.core.database import get_cursor

    with get_cursor() as cur:
        cur.execute(
            """UPDATE livre_trip_balance_ledger
               SET status = 'settled', settled_at = NOW(), reason = %s
               WHERE id = %s AND kind = 'stop_charge' AND status = 'pending_payment'
               RETURNING id""",
            (f"Diferencia por parada cobrada (MP {provider_payment_id})", charge_id),
        )
        return cur.fetchone() is not None


def revert_settled_stop_debt(user_id: str, next_trip_id: int) -> None:
    """Deshace el descuento de deudas si la creación del viaje falla."""
    from app.core.database import get_cursor

    with get_cursor() as cur:
        cur.execute(
            """UPDATE livre_trip_balance_ledger
               SET status = 'open', settled_trip_id = NULL, settled_at = NULL
               WHERE user_id = %s AND kind = 'stop_debt' AND status = 'settled' AND settled_trip_id = %s""",
            (user_id, next_trip_id),
        )


def open_stop_debt(user_id: str) -> Decimal:
    """Suma de deudas por paradas pendientes de descontar (ledger 'stop_debt' abiertas)."""
    from app.core.database import get_cursor

    with get_cursor() as cur:
        cur.execute(
            """SELECT COALESCE(SUM(amount), 0) AS total FROM livre_trip_balance_ledger
               WHERE user_id = %s AND kind = 'stop_debt' AND status = 'open'""",
            (user_id,),
        )
        row = cur.fetchone()
    return _q(Decimal(str(row["total"] if row else 0)))


def settle_open_stop_debt(user_id: str, next_trip_id: int) -> Decimal:
    """Marca como descontadas las deudas abiertas en el próximo viaje. Devuelve el monto descontado.

    Debe llamarse dentro del mismo cobro del viaje para no descontar dos veces.
    """
    from app.core.database import get_cursor

    with get_cursor() as cur:
        cur.execute(
            """UPDATE livre_trip_balance_ledger
               SET status = 'settled', settled_trip_id = %s, settled_at = NOW()
               WHERE user_id = %s AND kind = 'stop_debt' AND status = 'open'
               RETURNING amount""",
            (next_trip_id, user_id),
        )
        rows = cur.fetchall()
    return _q(sum((Decimal(str(r["amount"])) for r in rows), Decimal("0")))


def attach_stop_debt_to_trip(user_id: str, trip_id: int) -> None:
    """Asocia al viaje real las deudas descontadas (se marcaron con trip 0 antes de crearlo)."""
    from app.core.database import get_cursor

    with get_cursor() as cur:
        cur.execute(
            """UPDATE livre_trip_balance_ledger SET settled_trip_id = %s
               WHERE user_id = %s AND kind = 'stop_debt' AND status = 'settled' AND settled_trip_id = 0""",
            (trip_id, user_id),
        )
