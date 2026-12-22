"""Cuentas de demostración (central, chofer y pasajero) para presentaciones.

Solo se crean si existe la variable DEMO_ACCOUNTS_PASSWORD. Los viajes de la
demo se reconocen por el teléfono DEMO_PHONE: esos viajes solo se le ofrecen
al chofer Demo, y el chofer Demo no recibe viajes reales.
Para apagar la demo: quitar la variable y desactivar la cuenta del chofer Demo.
"""
import os
import re

DEMO_PHONE = "+5492910000000"
DEMO_PHONE_DIGITS = re.sub(r"\D", "", DEMO_PHONE)
DEMO_DOMAIN = "@demo.livre.app"
CENTRAL = "central" + DEMO_DOMAIN
DRIVER = "chofer" + DEMO_DOMAIN
PASSENGER = "pasajero" + DEMO_DOMAIN
IDS = {CENTRAL: "demo-central", DRIVER: "demo-chofer", PASSENGER: "demo-pasajero"}


def is_demo_username(username: str | None) -> bool:
    return str(username or "").strip().lower().endswith(DEMO_DOMAIN)


def is_demo_driver(user_id: str | None) -> bool:
    return str(user_id or "") == IDS[DRIVER]


def _upsert_user(cur, username: str, name: str, password_hash: str) -> str:
    user_id = IDS[username]
    cur.execute(
        """INSERT INTO livre_users (id, username, email, name, password_hash)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, password_hash = EXCLUDED.password_hash""",
        (user_id, username, username, name, password_hash),
    )
    return user_id


def ensure_demo_accounts() -> None:
    password = os.getenv("DEMO_ACCOUNTS_PASSWORD", "").strip()
    if len(password) < 8:
        return
    import bcrypt
    from app.core.database import get_cursor

    password_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    steps = []
    try:
        with get_cursor() as cur:
            central = _upsert_user(cur, CENTRAL, "Central", password_hash)
            cur.execute("INSERT INTO livre_user_roles (user_id, role) VALUES (%s, 'crm') ON CONFLICT DO NOTHING", (central,))
        steps.append("central")
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DEMO] central error: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
    try:
        with get_cursor() as cur:
            driver = _upsert_user(cur, DRIVER, "Demo", password_hash)
            cur.execute(
                """INSERT INTO livre_driver_accounts (user_id, active) VALUES (%s, TRUE)
                   ON CONFLICT (user_id) DO UPDATE SET active = TRUE""",
                (driver,),
            )
            cur.execute(
                """INSERT INTO livre_crm_driver_profiles (driver_user_id, dni, city, province, country, phone_number, raw_payload)
                   VALUES (%s, 99999999, 'Bahía Blanca', 'Buenos Aires', 'Argentina', '+5492910000001', '{"demo": true}'::jsonb)
                   ON CONFLICT (driver_user_id) DO NOTHING""",
                (driver,),
            )
        steps.append("chofer")
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DEMO] chofer error: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
    try:
        with get_cursor() as cur:
            cur.execute(
                """INSERT INTO livre_driver_vehicles (driver_user_id, vehicle_magiis_id, vehicle_label, is_primary)
                   VALUES (%s, -999001, 'DEMO 001', TRUE)
                   ON CONFLICT (driver_user_id, vehicle_magiis_id) DO NOTHING""",
                (IDS[DRIVER],),
            )
        steps.append("vehículo")
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DEMO] vehículo error: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
    try:
        with get_cursor() as cur:
            passenger = _upsert_user(cur, PASSENGER, "Demo", password_hash)
            cur.execute(
                """INSERT INTO livre_passenger_phones (user_id, phone) VALUES (%s, %s)
                   ON CONFLICT (user_id) DO UPDATE SET phone = EXCLUDED.phone""",
                (passenger, DEMO_PHONE),
            )
        steps.append("pasajero")
    except Exception as exc:  # noqa: BLE001
        print(f">>> [DEMO] pasajero error: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
    print(f">>> [DEMO] cuentas listas: {', '.join(steps) or 'ninguna'}", flush=True)
