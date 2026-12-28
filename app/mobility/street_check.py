"""Al iniciar comprueba que el servicio que mide por calle responde bien, con un recorrido de prueba fijo."""
import random
import threading
from datetime import datetime, timedelta, timezone


def _check() -> None:
    from app.integrations.google_maps import route_geometry
    from app.mobility.street_trips import match_streets, meters, path_km

    try:
        # Recorrido inventado por el centro de Bahía Blanca: no es de ningún viaje.
        route = route_geometry({"latitude": -38.7183, "longitude": -62.2663}, {"latitude": -38.7010, "longitude": -62.2400})
        line = [{"latitude": lat, "longitude": lng} for lng, lat in route["coordinates"]]
        real = sum(meters(a, b) for a, b in zip(line, line[1:]))
        rnd = random.Random(7)
        for step in (30, 150):  # app abierta y segundo plano
            points, walked, pending = [], 0.0, 0.0
            for a, b in zip(line, line[1:]):
                leg = meters(a, b)
                while leg and pending <= leg:
                    k = pending / leg
                    points.append({
                        "latitude": a["latitude"] + (b["latitude"] - a["latitude"]) * k + rnd.gauss(0, 5) / 111195,
                        "longitude": a["longitude"] + (b["longitude"] - a["longitude"]) * k + rnd.gauss(0, 5) / 86700,
                        "recorded_at": datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=(walked + pending) / 10),
                    })
                    pending += step
                pending -= leg
                walked += leg
            print(f">>> [MAPA SALUD] cada={step}m real_km={real / 1000:.2f} gps_km={path_km(points)} por_calle_km={path_km(points, None, match_streets)}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [MAPA SALUD] error: {type(exc).__name__}", flush=True)


def start_check() -> None:
    threading.Thread(target=_check, daemon=True).start()
