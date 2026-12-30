"""Datos inventados de la demo. Ningún nombre, teléfono, DNI o patente es de una persona real."""
import json
import os
import random
from datetime import datetime, timedelta, timezone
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
HISTORY_DAYS = 30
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


def _people(cur, rng) -> list[dict]:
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


def _history(cur, rng, drivers, clients, routes) -> int:
    now, total = datetime.now(timezone.utc), 0
    for day in range(HISTORY_DAYS, -1, -1):
        for _ in range(rng.randint(14, 26)):
            hour = rng.choices(range(24), weights=[2, 1, 1, 1, 1, 2, 4, 7, 9, 7, 6, 7, 9, 8, 5, 5, 6, 8, 9, 9, 8, 6, 4, 3])[0]
            created = (now - timedelta(days=day)).replace(hour=(hour + 3) % 24, minute=rng.randint(0, 59), second=rng.randint(0, 59))
            route = rng.choice(routes)
            minutes = 6 + route["km"] * 3
            ended = created + timedelta(minutes=minutes)
            if ended > now:
                continue
            driver, client = rng.choice(drivers), rng.choice(clients)
            source = rng.choices(["whatsapp", "web", "street"], weights=[6, 2, 2])[0]
            service = "1" if source == "street" or rng.random() < 0.7 else "2"
            status = "completed" if source == "street" else rng.choices(["completed", "cancelled", "lost"], weights=[88, 9, 3])[0]
            taken = status == "completed"
            amount = fare(route["km"], service)
            cur.execute(
                """INSERT INTO livi_trips
                       (conversation_id, origen, destino, origen_latitude, origen_longitude, destino_latitude, destino_longitude,
                        whatsapp_user, whatsapp_phone, passenger_name, passenger_id, status, source, activity_type,
                        service_type_id, service_type_name, fare, original_fare, final_fare, fare_source, route_distance_km,
                        assigned_driver_user_id, tracking_driver_name, tracking_plate, tracking_vehicle_model, tracking_vehicle_color,
                        vehicle_id, owner_id, driver_user_id, payment_status, payment_method, created_at, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'real',%s,%s,%s,%s,%s,'official',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   RETURNING id""",
                (f"demo-{day}-{total}", route["origin"], route["destination"], *route["from"], *route["to"],
                 None if source == "street" else client["phone"].lstrip("+"), "" if source == "street" else client["phone"],
                 "Pasajero de la calle" if source == "street" else client["name"], None if source == "street" else client["id"],
                 status, source, service, "Livre Express" if service == "1" else "Livre Ahorro", amount, amount, amount, route["km"],
                 driver["id"] if taken else None, driver["name"] if taken else None, driver["plate"] if taken else None,
                 driver["model"] if taken else None, driver["color"] if taken else None,
                 driver["vehicle_id"] if taken else None, driver["owner_id"] if taken else None,
                 driver["id"] if taken else None,
                 "paid" if taken else None, ("cash" if service == "1" else "mercadopago") if taken else None, created, ended))
            trip_id = cur.fetchone()["id"]
            total += 1
            if not taken:
                continue
            if day <= 7:
                points = route["points"]
                step = max(1, len(points) // 40)
                sampled = points[::step] + ([points[-1]] if (len(points) - 1) % step else [])
                begin = created + timedelta(minutes=5)
                cur.executemany(
                    """INSERT INTO livre_trip_location_history (trip_id, driver_user_id, latitude, longitude, recorded_at)
                       VALUES (%s, %s, %s, %s, %s)""",
                    [(trip_id, driver["id"], lat, lon, begin + (ended - begin) * i / max(1, len(sampled) - 1)) for i, (lat, lon) in enumerate(sampled)])
            if service == "1" and day > 15:
                cur.execute("""INSERT INTO livre_crm_commissions (trip_id, vehicle, vehicle_model, total, commission, commission_percent, settled_at)
                               VALUES (%s, %s, %s, %s, %s, 15, %s)""",
                            (trip_id, driver["plate"], driver["model"], amount, (amount * Decimal("0.15")).quantize(Decimal("0.01")), ended + timedelta(days=2)))
    return total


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
        return routes
    rng = random.Random(20261230)
    for transport, per_km, fixed in (("1", PER_KM, FIXED), ("2", PER_KM * AHORRO, FIXED * AHORRO)):
        cur.execute("""INSERT INTO livre_quote_profiles (rate_id, transport_type_id, price_per_km, fixed_cost, source)
                       SELECT 6243, %s, %s, %s, 'demo' WHERE NOT EXISTS (SELECT 1 FROM livre_quote_profiles WHERE transport_type_id::text = %s)""",
                    (transport, per_km, fixed, transport))
    cur.execute("UPDATE livre_tariff_configuration SET premium_price_per_km = %s, premium_fixed_cost = %s, ahorro_discount_percentage = 25 WHERE id = 1",
                (PER_KM, FIXED))
    drivers = _people(cur, rng)
    trips = _history(cur, rng, drivers, _clients(cur), routes)
    cur.execute("INSERT INTO livre_demo_state (key, value) VALUES ('seeded', %s::jsonb)", (json.dumps({"trips": trips}),))
    print(f">>> [DEMO] datos inventados listos: {len(drivers)} choferes, {trips} viajes", flush=True)
    return routes
