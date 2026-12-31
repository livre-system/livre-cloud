"""Datos inventados de la demo. Ningún nombre, teléfono, DNI o patente es de una persona real."""
import json
import os
from decimal import Decimal

import bcrypt

from app.demo import places

FIRST = ["Lucas", "Marina", "Tomás", "Julieta", "Bruno", "Carla", "Nicolás", "Paula", "Diego", "Sofía", "Martín", "Agustina",
         "Joaquín", "Valeria", "Ramiro", "Camila", "Esteban", "Florencia", "Hernán", "Micaela", "Iván", "Rocío", "Damián", "Noelia"]
# Apellidos inventados a propósito: no coinciden con choferes ni clientes de ninguna empresa.
LAST = ["Demoral", "Ficticio", "Pruebana", "Ejemplar", "Muestrini", "Inventado", "Simulasco", "Ensayero"]
CARS = [("Toyota", "Etios"), ("Chevrolet", "Prisma"), ("Fiat", "Cronos"), ("Renault", "Logan"), ("Volkswagen", "Voyage"), ("Peugeot", "208")]
COLORS = ["Blanco", "Gris", "Negro", "Azul", "Rojo"]
DOMAIN = "@demo.livre.app"
SIMULATED = 9      # choferes que maneja el simulador
TESTERS = 3        # choferes para entrar con la app
# Para volver a dejar la demo sin viajes, poner acá la fecha y hora de ese momento.
RESET_AT = "2026-12-31T15:13:00+00:00"
# Viajes de las pruebas de funcionamiento: se borran sin tocar los que hizo la gente.
TEST_TRIPS = (*range(875, 885), 886, 887, 888, 892, 893, 896, 897, 902, 906, 907, 908)
PER_KM, FIXED, AHORRO = Decimal("1610"), Decimal("2153.10"), Decimal("0.75")


def sim_id(n: int) -> str:
    return f"demo-sim-{n:02d}"


def fare(km: float, service: str) -> Decimal:
    price = Decimal(str(km)) * PER_KM + FIXED
    return (price if service == "1" else price * AHORRO).quantize(Decimal("1"))


def _password_hash() -> str:
    password = os.getenv("LIVRE_DEMO_PASSWORD", "").strip()
    if len(password) < 10:
        raise RuntimeError("Falta LIVRE_DEMO_PASSWORD (10 caracteres o más)")
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def _user(cur, user_id, username, name, password_hash):
    cur.execute(
        """INSERT INTO livre_users (id, username, email, name, password_hash) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (id) DO UPDATE SET password_hash = EXCLUDED.password_hash""",
        (user_id, username, username, name, password_hash))


def accounts(cur) -> None:
    """Cuentas para entrar. La contraseña sale de LIVRE_DEMO_PASSWORD y se actualiza en cada arranque."""
    password_hash = _password_hash()
    for user_id, username, name, role in (
        ("demo-central", "central", "Central Demo", "crm"),
        ("demo-supervisor", "supervisor", "Supervisor Demo", "crm_admin"),
    ):
        _user(cur, user_id, username + DOMAIN, name, password_hash)
        cur.execute("INSERT INTO livre_user_roles (user_id, role) VALUES (%s, %s) ON CONFLICT DO NOTHING", (user_id, role))
    for n in range(1, 4):
        _user(cur, f"demo-pasajero-{n}", f"pasajero{n}{DOMAIN}", f"Pasajero {n} Demo", password_hash)
        cur.execute("""INSERT INTO livre_passenger_phones (user_id, phone) VALUES (%s, %s)
                       ON CONFLICT (user_id) DO NOTHING""", (f"demo-pasajero-{n}", f"+54929100009{n:02d}"))
    for n in range(1, TESTERS + 1):
        _user(cur, f"demo-chofer-{n}", f"chofer{n}{DOMAIN}", f"Chofer {n} Demo", password_hash)


def _people(cur) -> list[dict]:
    owners = []
    for n in range(6):
        cur.execute("""INSERT INTO livre_crm_vehicle_owners (first_name, last_name, identification, email, phone, city, province, street, street_number)
                       VALUES (%s, %s, %s, %s, %s, 'Bahía Blanca', 'Buenos Aires', 'Calle Demo', %s) RETURNING id""",
                    (FIRST[-1 - n], LAST[n % len(LAST)], f"990000{n:02d}", f"propietario{n + 1}{DOMAIN}", f"+54929100008{n:02d}", str(100 + n)))
        owners.append(cur.fetchone()["id"])
    drivers = []
    ids = [f"demo-chofer-{n}" for n in range(1, TESTERS + 1)] + [sim_id(n) for n in range(1, SIMULATED + 1)]
    unusable = bcrypt.hashpw(os.urandom(24).hex().encode(), bcrypt.gensalt()).decode()
    for n, driver_id in enumerate(ids):
        simulated = driver_id.startswith("demo-sim")
        name = f"{FIRST[n]} {LAST[(n * 3) % len(LAST)]}"
        if simulated:
            _user(cur, driver_id, driver_id + DOMAIN, name, unusable)
        else:
            cur.execute("UPDATE livre_users SET name = %s WHERE id = %s", (name, driver_id))
        cur.execute("""INSERT INTO livre_driver_accounts (user_id, active, operational_status) VALUES (%s, TRUE, %s)""",
                    (driver_id, "available" if simulated else "out_of_service"))
        brand, model = CARS[n % len(CARS)]
        color, plate, owner = COLORS[n % len(COLORS)], f"ZZ{100 + n}DM", owners[n % len(owners)]
        cur.execute("""INSERT INTO livre_crm_vehicles (plate, brand, model, year, color, vehicle_type, owner_id, source_magiis_id)
                       VALUES (%s, %s, %s, %s, %s, 'remis', %s, %s) RETURNING id""", (plate, brand, model, 2017 + n % 8, color, owner, -(n + 1)))
        vehicle = cur.fetchone()["id"]
        cur.execute("""INSERT INTO livre_driver_vehicles (driver_user_id, vehicle_magiis_id, vehicle_label, is_primary)
                       VALUES (%s, %s, %s, TRUE)""", (driver_id, -(n + 1), plate))
        cur.execute("""INSERT INTO livre_vehicle_driver_assignments (vehicle_id, driver_user_id, owner_id, is_primary, active)
                       VALUES (%s, %s, %s, TRUE, TRUE)""", (vehicle, driver_id, owner))
        cur.execute("""INSERT INTO livre_crm_driver_profiles (driver_user_id, dni, city, province, country, phone_number, vehicle_owner_id, raw_payload)
                       VALUES (%s, %s, 'Bahía Blanca', 'Buenos Aires', 'Argentina', %s, %s, '{"demo": true}'::jsonb)""",
                    (driver_id, 99100000 + n, f"+54929100007{n:02d}", owner))
        if simulated:
            cur.execute("""INSERT INTO livre_driver_device_sessions (user_id, device_id, active, created_at, last_seen_at)
                           VALUES (%s, 'demo-simulador', TRUE, NOW(), NOW()) ON CONFLICT DO NOTHING""", (driver_id,))
        drivers.append({"id": driver_id, "name": name, "plate": plate, "model": model, "color": color, "vehicle_id": vehicle, "owner_id": owner})
    return drivers


def _clients(cur) -> list[dict]:
    clients = []
    for n in range(40):
        first, last, phone = FIRST[(n * 5) % len(FIRST)], LAST[n % len(LAST)], f"+5492910001{n:03d}"
        cur.execute("""INSERT INTO livre_crm_passengers (first_name, last_name, email, phone, country, whatsapp_user)
                       VALUES (%s, %s, %s, %s, 'Argentina', %s) RETURNING id""",
                    (first, last, f"cliente{n + 1}{DOMAIN}", phone, phone.lstrip("+")))
        clients.append({"id": cur.fetchone()["id"], "name": f"{first} {last}", "phone": phone})
    return clients


def reset(cur) -> None:
    """Vacía una sola vez los viajes y charlas anteriores a RESET_AT; quedan cuentas, choferes, vehículos, propietarios y clientes."""
    cur.execute("SELECT value FROM livre_demo_state WHERE key = 'vaciado'")
    row = cur.fetchone()
    if row and row["value"] == RESET_AT:
        return
    # Primero lo que no se borra solo junto con el viaje.
    cur.execute("DELETE FROM livre_crm_commissions WHERE trip_id IN (SELECT id FROM livi_trips WHERE created_at < %s)", (RESET_AT,))
    for table in ("livi_payments", "livi_whatsapp_quotes", "chat_messages", "chats"):
        cur.execute(f"DELETE FROM {table} WHERE created_at < %s", (RESET_AT,))
    cur.execute("DELETE FROM chat_operational_context WHERE updated_at < %s", (RESET_AT,))
    for table in ("livre_driver_shift_closures", "livre_handie_sessions"):
        cur.execute(f"DELETE FROM {table} WHERE created_at < %s", (RESET_AT,))
    # Clientes que quedaron de pruebas; los de muestra tienen correo de la demo.
    cur.execute("DELETE FROM livre_crm_passengers WHERE COALESCE(email, '') NOT LIKE %s", ("%" + DOMAIN,))
    cur.execute("DELETE FROM livi_trips WHERE created_at < %s RETURNING id", (RESET_AT,))
    trips = len(cur.fetchall())
    cur.execute("""INSERT INTO livre_demo_state (key, value) VALUES ('vaciado', %s::jsonb)
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (json.dumps(RESET_AT),))
    print(f">>> [DEMO] viajes viejos borrados: {trips}", flush=True)


def remove_tests(cur) -> None:
    cur.execute("DELETE FROM livre_crm_commissions WHERE trip_id = ANY(%s)", (list(TEST_TRIPS),))
    cur.execute("DELETE FROM livi_payments WHERE trip_id = ANY(%s)", (list(TEST_TRIPS),))
    cur.execute("DELETE FROM livi_trips WHERE id = ANY(%s)", (list(TEST_TRIPS),))
    cur.execute("DELETE FROM livre_central_messages WHERE body LIKE '[prueba]%'")
    cur.execute("DELETE FROM livre_crm_passengers WHERE first_name = 'Prueba' AND COALESCE(email, '') NOT LIKE %s", ("%" + DOMAIN,))


def run(cur) -> list[dict]:
    """Prepara la base una sola vez. Se niega a tocar una base que ya tenga viajes que no sean de la demo."""
    cur.execute("CREATE TABLE IF NOT EXISTS livre_demo_state (key TEXT PRIMARY KEY, value JSONB NOT NULL)")
    cur.execute("SELECT 1 FROM livre_demo_state WHERE key = 'seeded'")
    seeded = cur.fetchone()
    if not seeded:
        for table in ("livi_trips", "livre_driver_accounts", "livre_crm_passengers", "livre_crm_vehicle_owners"):
            cur.execute(f"SELECT 1 FROM {table} LIMIT 1")
            if cur.fetchone():
                raise RuntimeError(f"La base ya tiene datos en {table}: no se cargan datos de demostración")
    accounts(cur)
    routes = places.load(cur)
    if seeded:
        reset(cur)
        remove_tests(cur)
        return routes
    for transport, per_km, fixed in (("1", PER_KM, FIXED), ("2", PER_KM * AHORRO, FIXED * AHORRO)):
        cur.execute("""INSERT INTO livre_quote_profiles (rate_id, transport_type_id, price_per_km, fixed_cost, source)
                       SELECT 6243, %s, %s, %s, 'demo' WHERE NOT EXISTS (SELECT 1 FROM livre_quote_profiles WHERE transport_type_id::text = %s)""",
                    (transport, per_km, fixed, transport))
    cur.execute("UPDATE livre_tariff_configuration SET premium_price_per_km = %s, premium_fixed_cost = %s, ahorro_discount_percentage = 25 WHERE id = 1",
                (PER_KM, FIXED))
    drivers = _people(cur)
    clients = _clients(cur)
    cur.execute("INSERT INTO livre_demo_state (key, value) VALUES ('seeded', %s::jsonb)", (json.dumps({"clients": len(clients)}),))
    print(f">>> [DEMO] datos inventados listos: {len(drivers)} choferes, {len(clients)} clientes", flush=True)
    return routes
