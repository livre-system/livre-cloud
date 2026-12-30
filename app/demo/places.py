"""Lugares públicos de Bahía Blanca y recorridos por calle entre ellos."""
import json
import math
import time

import httpx

# Dirección, latitud y longitud aproximadas; se afinan con el mapa la primera vez.
PLACES = [
    ("Alsina 65", -38.7185, -62.2659), ("Avenida Alem 1253", -38.7013, -62.2690),
    ("Brown 1700", -38.7343, -62.2527), ("Sarmiento 2153", -38.6990, -62.2440),
    ("Avenida Colón 80", -38.7196, -62.2668), ("Estomba 968", -38.7090, -62.2722),
    ("Donado 151", -38.7196, -62.2632), ("Zelarrayán 560", -38.7135, -62.2620),
    ("Avenida Cerri 750", -38.7256, -62.2570), ("Undiano 400", -38.7120, -62.2740),
    ("Vieytes 1500", -38.7050, -62.2790), ("Don Bosco 1200", -38.7230, -62.2850),
    ("Rondeau 800", -38.7110, -62.2600), ("Avenida Pringles 1000", -38.7080, -62.2500),
]
# Pares (origen, destino) que usan el histórico y los autos simulados.
PAIRS = [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 7), (7, 8), (8, 9), (9, 10), (10, 11), (11, 12),
         (12, 13), (13, 0), (0, 3), (3, 8), (8, 1), (1, 13), (13, 11), (11, 2), (2, 5), (5, 3), (6, 10), (10, 0)]


def meters(a, b) -> float:
    dy = (b[0] - a[0]) * 111_195
    dx = (b[1] - a[1]) * 111_195 * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot(dx, dy)


def street_path(a, b) -> tuple[list, float]:
    """Puntos por calle entre dos coordenadas y sus kilómetros. Sin mapa, una esquina en L."""
    try:
        data = httpx.get(
            f"https://router.project-osrm.org/route/v1/driving/{a[1]},{a[0]};{b[1]},{b[0]}",
            params={"overview": "full", "geometries": "geojson"}, headers={"User-Agent": "LivreCloud/1.0"}, timeout=8,
        ).json()
        route = data["routes"][0]
        points = [[lat, lon] for lon, lat in route["geometry"]["coordinates"]]
        if len(points) > 1:
            return points, round(route["distance"] / 1000, 2)
    except Exception:  # noqa: BLE001
        pass
    corner = [a[0], b[1]]
    return [list(a), corner, list(b)], round((meters(a, corner) + meters(corner, b)) / 1000, 2)


def load(cur) -> list[dict]:
    """Recorridos de la demo; se calculan una vez y quedan guardados."""
    cur.execute("CREATE TABLE IF NOT EXISTS livre_demo_state (key TEXT PRIMARY KEY, value JSONB NOT NULL)")
    cur.execute("SELECT value FROM livre_demo_state WHERE key = 'routes'")
    row = cur.fetchone()
    if row:
        return row["value"]
    from app.integrations.nominatim import geocode_address
    places = []
    for address, lat, lon in PLACES:
        try:
            found = geocode_address(address)
            if meters((lat, lon), (found["latitude"], found["longitude"])) < 4000:
                lat, lon = found["latitude"], found["longitude"]
            time.sleep(1.1)  # el mapa público admite un pedido por segundo
        except Exception:  # noqa: BLE001
            pass
        places.append((f"{address}, Bahía Blanca", lat, lon))
    routes = []
    for start, end in PAIRS:
        a, b = places[start], places[end]
        points, km = street_path(a[1:], b[1:])
        routes.append({"origin": a[0], "from": a[1:], "destination": b[0], "to": b[1:], "points": points, "km": km})
        time.sleep(0.3)
    cur.execute("INSERT INTO livre_demo_state (key, value) VALUES ('routes', %s::jsonb)", (json.dumps(routes),))
    return routes
