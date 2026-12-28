"""Saca de los resúmenes los viajes 711 y 712: pruebas de "Viaje de la calle" de 0 km, a pedido del dueño.

No se borran: quedan cancelados, marcados como prueba y con sus importes guardados en la auditoría.
Repetirlo no cambia nada.
"""

from app.core.database import get_cursor

_SQL = """
WITH target AS (
    SELECT id, assigned_driver_user_id, status, fare, original_fare, final_fare
      FROM livi_trips
     WHERE id IN (711, 712) AND source = 'street' AND status = 'completed'
       AND COALESCE(route_distance_km, 0) = 0
), logged AS (
    INSERT INTO livre_trip_audit_events (trip_id, actor_role, event_type, previous_status, new_status, event_key, metadata)
    SELECT id, 'system', 'street_test_trip_excluded', status, 'cancelled', 'street_test_trip_excluded:' || id,
           jsonb_build_object('fare', fare, 'original_fare', original_fare, 'final_fare', final_fare)
      FROM target
)
UPDATE livi_trips t
   SET status = 'cancelled', activity_type = 'test', conflict_reason = 'viaje de prueba',
       fare = NULL, original_fare = NULL, final_fare = NULL, discount_amount = NULL
  FROM target
 WHERE t.id = target.id
"""


def exclude_street_test_trips() -> None:
    with get_cursor() as cur:
        cur.execute(_SQL)
        changed = cur.rowcount
        cur.execute("SELECT id, status, activity_type, original_fare FROM livi_trips WHERE id IN (711, 712) AND source = 'street' ORDER BY id")
        print(f">>> [PRUEBAS CALLE] cambiados={changed} quedan={[tuple(row.values()) for row in cur.fetchall()]}", flush=True)
