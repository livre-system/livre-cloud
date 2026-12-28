"""Viaje de la calle: los kilómetros que se cobran salen del recorrido real."""
import random
from datetime import datetime, timedelta, timezone

import pytest

from app.mobility import street_trips as st

T0 = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
M = 1 / 111195


def p(seconds, north_m, east_m=0.0):
    return {"latitude": -38.72 + north_m * M, "longitude": -62.27 + east_m * M / 0.78, "recorded_at": T0 + timedelta(seconds=seconds)}


def straight(seconds, speed=10, step=2):
    return [p(t, t * speed) for t in range(0, seconds + 1, step)]


def test_recorrido_limpio():
    assert st.path_km(straight(300)) == pytest.approx(3.0, abs=0.05)


def test_detenido_no_suma():
    rnd = random.Random(1)
    parado = [p(t, rnd.gauss(0, 6), rnd.gauss(0, 6)) for t in range(0, 1200, 2)]
    assert st.path_km(parado) == 0


def test_salto_de_gps_no_suma():
    path = straight(300)
    path[50] = p(100, 1000, 800)
    assert st.path_km(path) == pytest.approx(3.0, abs=0.05)


def test_posiciones_atrasadas_no_suman():
    path = straight(300) + [p(t + 1, max(0, t - 8) * 10) for t in range(0, 300, 10)]
    assert st.path_km(path) == pytest.approx(3.0, abs=0.08)


def test_ida_y_vuelta_cuenta_las_dos_veces():
    ida = straight(200)
    vuelta = [p(200 + t, 2000 - t * 10) for t in range(2, 201, 2)]
    assert st.path_km(ida + vuelta) == pytest.approx(4.0, abs=0.1)


def test_corte_de_internet_se_mide_por_calle():
    path = [x for x in straight(300) if not 60 < (x["recorded_at"] - T0).total_seconds() < 200]
    assert st.path_km(path, lambda a, b: st.meters(a, b) / 1000 * 1.5) == pytest.approx(3.7, abs=0.1)
    assert st.path_km(path, lambda a, b: 99) == pytest.approx(3.0, abs=0.05)

    def sin_mapa(a, b):
        raise RuntimeError

    assert st.path_km(path, sin_mapa) == pytest.approx(3.0, abs=0.05)


def test_precio_con_tarifa():
    assert st.fare_for(3.0, {"price_per_km": 1610, "fixed_cost": 2153.1}) == 6983
    assert st.fare_for(0, {"price_per_km": 1610, "fixed_cost": 2153.1}) == 2153


def by_street(factor):
    return lambda points: [st.meters(a, b) * factor for a, b in zip(points, points[1:])]


def test_por_calle_reemplaza_las_curvas_cortadas():
    path = straight(600, step=12)
    assert st.path_km(path, None, by_street(1.3)) == pytest.approx(7.8, abs=0.1)


def test_calle_mal_reconocida_no_cambia_el_precio():
    path = straight(300)
    for bad in (by_street(0.5), by_street(3), lambda points: None):
        assert st.path_km(path, None, bad) == pytest.approx(3.0, abs=0.05)


def test_sin_respuesta_los_huecos_van_por_ruta():
    calls = []

    def street(a, b):
        calls.append(1)
        return st.meters(a, b) / 1000 * 1.3

    assert st.path_km(straight(600, step=30), street, lambda points: None) == pytest.approx(7.8, abs=0.1)
    assert len(calls) == 20


def test_viaje_largo_se_divide_sin_perder_tramos():
    sizes = []

    def legs(points):
        sizes.append(len(points))
        return by_street(1.02)(points)

    assert st.path_km(straight(3000, step=4), None, legs) == pytest.approx(30.6, abs=0.1)
    assert len(sizes) >= 3 and max(sizes) <= st.ROUTE_POINTS
