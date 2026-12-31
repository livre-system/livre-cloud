"""Mantiene viva la demo: autos conectados que atienden, por calles reales, los viajes que piden quienes la prueban.

No inventa pedidos: todo viaje nuevo lo pidió una persona.

Usa la base de la demo con los mismos estados que la aplicación. Si alguien cancela o reasigna desde el panel,
el auto suelta el viaje. Si alguien pide un viaje y ningún chofer humano lo toma, lo toma el auto más cercano.
"""
import asyncio
import os
import time

from app.core.database import get_cursor
from app.core.operational_events import record_trip_event
from app.demo import places, seed

TICK = 8
SPEED = 11.0          # metros por segundo, unos 40 km/h
HUMAN_WAIT = 60       # con un chofer humano libre, segundos que se lo espera antes de que tome el viaje un auto simulado
ALONE_WAIT = 12       # sin choferes humanos conectados
KEEP_DAYS = 45


class Car:
    def __init__(self, driver_id: str, position):
        self.id, self.position = driver_id, tuple(position)
        self.path: list = []
        self.trip: int | None = None
        self.stage = ""
        self.wait_until = 0.0

    def go(self, target) -> None:
        points, _ = places.street_path(self.position, target)
        self.path = [tuple(p) for p in points[1:]]

    def advance(self, distance: float) -> bool:
        """Mueve el auto; True cuando llegó."""
        while self.path:
            step = places.meters(self.position, self.path[0])
            if step > distance:
                part = distance / step
                self.position = tuple(a + (b - a) * part for a, b in zip(self.position, self.path[0]))
                return False
            distance -= step
            self.position = self.path.pop(0)
        return True


class Simulator:
    def __init__(self, routes: list[dict]):
        self.routes, self.cars = routes, []
        self.last_tick = time.monotonic()

    def start(self) -> None:
        with get_cursor() as cur:
            cur.execute("""SELECT user_id, current_latitude, current_longitude FROM livre_driver_accounts
                            WHERE user_id LIKE 'demo-sim-%%' AND active = TRUE ORDER BY user_id""")
            rows = cur.fetchall()
        for n, row in enumerate(rows):
            start = (row["current_latitude"], row["current_longitude"])
            self.cars.append(Car(row["user_id"], start if start[0] is not None else self.routes[n % len(self.routes)]["from"]))

    # ── un paso ────────────────────────────────────────────────────────────
    def tick(self) -> None:
        now = time.monotonic()
        elapsed, self.last_tick = min(now - self.last_tick, 30), now
        with get_cursor() as cur:
            self._approve_payments(cur)
            cur.execute("""SELECT user_id, operational_status FROM livre_driver_accounts
                            WHERE user_id LIKE 'demo-sim-%%' AND active = TRUE""")
            state = {row["user_id"]: row["operational_status"] for row in cur.fetchall()}
            cur.execute("""SELECT id, assigned_driver_user_id AS driver, status, origen_latitude, origen_longitude,
                                  destino_latitude, destino_longitude
                             FROM livi_trips WHERE assigned_driver_user_id LIKE 'demo-sim-%%'
                              AND status IN ('assigned', 'arriving', 'in_progress') ORDER BY id""")
            open_trips = {}
            for row in cur.fetchall():
                open_trips.setdefault(row["driver"], dict(row))
        for car in list(self.cars):
            if car.id not in state:
                continue
            with get_cursor() as cur:
                self._move(cur, car, state[car.id], open_trips.get(car.id), elapsed)
        with get_cursor() as cur:
            self._take_waiting(cur, state)

    def _move(self, cur, car: Car, status: str, trip: dict | None, elapsed: float) -> None:
        if status == "out_of_service" and not trip:
            return
        if not trip:
            if car.trip:
                car.trip, car.path, car.stage = None, [], ""
        else:
            if trip["origen_latitude"] is None or trip["destino_latitude"] is None:
                self._status(cur, trip, "cancelled")
                return
            origin = (trip["origen_latitude"], trip["origen_longitude"])
            target = (trip["destino_latitude"], trip["destino_longitude"])
            if car.trip != trip["id"] or car.stage != trip["status"]:
                car.trip, car.stage = trip["id"], trip["status"]
                if trip["status"] == "assigned":
                    car.go(origin)
                elif trip["status"] == "arriving":
                    car.path, car.wait_until = [], time.monotonic() + 20
                else:
                    car.go(target)
            arrived = car.advance(SPEED * elapsed)
            if arrived and time.monotonic() >= car.wait_until:
                self._status(cur, trip, {"assigned": "arriving", "arriving": "in_progress", "in_progress": "completed"}[trip["status"]])
        self._report(cur, car)

    @staticmethod
    def _report(cur, car: Car) -> None:
        lat, lon = car.position
        cur.execute("""UPDATE livre_driver_accounts SET current_latitude = %s, current_longitude = %s,
                              location_updated_at = NOW(), updated_at = NOW() WHERE user_id = %s""", (lat, lon, car.id))
        cur.execute("""UPDATE livi_trips SET tracking_latitude = %s, tracking_longitude = %s, tracking_location_updated_at = NOW(),
                              tracking_location_visible_at = NOW(), updated_at = NOW()
                        WHERE assigned_driver_user_id = %s AND status IN ('assigned', 'arriving', 'in_progress') RETURNING id""", (lat, lon, car.id))
        for row in cur.fetchall():
            cur.execute("""INSERT INTO livre_trip_location_history (trip_id, driver_user_id, latitude, longitude)
                           VALUES (%s, %s, %s, %s)""", (row["id"], car.id, lat, lon))

    @staticmethod
    def _status(cur, trip: dict, status: str) -> None:
        cur.execute("""UPDATE livi_trips SET status = %s, updated_at = NOW(),
                              payment_status = CASE WHEN %s = 'completed' THEN 'paid' ELSE payment_status END,
                              payment_method = CASE WHEN %s = 'completed' THEN COALESCE(payment_method, 'cash') ELSE payment_method END
                        WHERE id = %s AND status = %s RETURNING id""", (status, status, status, trip["id"], trip["status"]))
        if cur.fetchone():
            record_trip_event(cur, trip_id=trip["id"], actor_user_id=trip["driver"], actor_role="driver",
                              event_type="status_changed", previous_status=trip["status"], new_status=status)

    def _take_waiting(self, cur, state: dict) -> None:
        cur.execute("""SELECT 1 FROM livre_driver_accounts a
                        WHERE a.active = TRUE AND a.user_id NOT LIKE 'demo-sim-%%' AND a.operational_status = 'available'
                          AND a.location_updated_at > NOW() - INTERVAL '2 minutes'
                          AND NOT EXISTS (SELECT 1 FROM livi_trips t WHERE t.assigned_driver_user_id = a.user_id
                                           AND t.status IN ('assigned', 'arriving', 'in_progress')) LIMIT 1""")
        wait = HUMAN_WAIT if cur.fetchone() else ALONE_WAIT
        # FOR UPDATE SKIP LOCKED: si un chofer humano lo está aceptando en este instante, es suyo.
        cur.execute("""SELECT id, status, origen_latitude, origen_longitude FROM livi_trips t
                        WHERE assigned_driver_user_id IS NULL AND origen_latitude IS NOT NULL AND destino_latitude IS NOT NULL
                          AND ((status = 'searching' AND GREATEST(created_at, COALESCE(paid_at, created_at)) < NOW() - (%s || ' seconds')::interval)
                               OR (status = 'scheduled' AND scheduled_at <= NOW()))
                          AND created_at > NOW() - INTERVAL '2 days'
                        ORDER BY created_at LIMIT 3 FOR UPDATE SKIP LOCKED""", (str(wait),))
        for trip in cur.fetchall():
            cur.execute("SELECT driver_user_id FROM livre_trip_driver_exclusions WHERE trip_id = %s", (trip["id"],))
            excluded = {row["driver_user_id"] for row in cur.fetchall()}
            free = [car for car in self.cars if not car.trip and state.get(car.id) == "available" and car.id not in excluded]
            if not free:
                return
            origin = (trip["origen_latitude"], trip["origen_longitude"])
            car = min(free, key=lambda c: places.meters(c.position, origin))
            cur.execute("""UPDATE livi_trips t
                              SET assigned_driver_user_id = u.id, driver_user_id = u.id, tracking_driver_name = u.name, tracking_plate = dv.vehicle_label,
                                  tracking_vehicle_model = cv.model, tracking_vehicle_color = cv.color,
                                  vehicle_id = cv.id, owner_id = cv.owner_id, status = 'assigned', updated_at = NOW()
                             FROM livre_users u
                             JOIN livre_driver_vehicles dv ON dv.driver_user_id = u.id AND dv.is_primary = TRUE
                             LEFT JOIN livre_crm_vehicles cv ON upper(cv.plate) = upper(dv.vehicle_label)
                            WHERE t.id = %s AND u.id = %s AND t.assigned_driver_user_id IS NULL""", (trip["id"], car.id))
            record_trip_event(cur, trip_id=trip["id"], actor_user_id=car.id, actor_role="driver",
                              event_type="status_changed", previous_status=trip["status"], new_status="assigned")
            car.trip, car.stage = trip["id"], ""

    @staticmethod
    def _approve_payments(cur) -> None:
        """En la demo no se cobra: el pago de Livre Ahorro se aprueba solo a los pocos segundos."""
        cur.execute("""UPDATE livi_trips SET status = 'searching', payment_status = 'paid', payment_method = 'mercadopago',
                              payment_provider = 'demo', paid_at = NOW(), updated_at = NOW()
                        WHERE status = 'pending' AND service_type_id = '2' AND assigned_driver_user_id IS NULL
                          AND created_at < NOW() - INTERVAL '20 seconds'""")


def _clean() -> None:
    with get_cursor() as cur:
        cur.execute("DELETE FROM livi_trips WHERE created_at < NOW() - (%s || ' days')::interval AND status IN ('completed', 'cancelled', 'lost')", (str(KEEP_DAYS),))
        cur.execute("DELETE FROM livre_trip_location_history WHERE recorded_at < NOW() - INTERVAL '10 days'")


def _remove_invented(cur) -> int:
    """Saca los pedidos que inventaba la versión anterior; conserva los que atendió un chofer humano."""
    cur.execute("""DELETE FROM livi_trips WHERE conversation_id LIKE 'demo-live-%%'
                    AND (assigned_driver_user_id IS NULL OR assigned_driver_user_id LIKE 'demo-sim-%%') RETURNING id""")
    ids = [row["id"] for row in cur.fetchall()]
    if ids:
        cur.execute("DELETE FROM livre_trip_location_history WHERE trip_id = ANY(%s)", (ids,))
    return len(ids)


def _prepare() -> Simulator:
    with get_cursor() as cur:
        routes = seed.run(cur)
        print(f">>> [DEMO] pedidos inventados retirados: {_remove_invented(cur)}", flush=True)
    simulator = Simulator(routes)
    simulator.start()
    return simulator


async def loop() -> None:
    simulator = None
    for attempt in range(5):
        try:
            simulator = await asyncio.to_thread(_prepare)
            break
        except Exception as exc:  # noqa: BLE001
            print(f">>> [DEMO] no se pudieron preparar los datos: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
            await asyncio.sleep(20)
    if simulator is None or os.getenv("LIVRE_DEMO_SIMULATOR", "1") != "1":
        return
    print(f">>> [DEMO] simulador en marcha con {len(simulator.cars)} autos", flush=True)
    cleaned = 0.0
    while True:
        try:
            await asyncio.to_thread(simulator.tick)
            if time.monotonic() - cleaned > 6 * 3600:
                await asyncio.to_thread(_clean)
                cleaned = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            print(f">>> [DEMO] simulador: {type(exc).__name__}: {str(exc)[:200]}", flush=True)
        await asyncio.sleep(TICK)
