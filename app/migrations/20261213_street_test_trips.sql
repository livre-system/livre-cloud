-- Viajes 711 y 712: pruebas de "Viaje de la calle" de 0 km. El dueño pidió sacarlos de los resúmenes.
-- No se borran: quedan cancelados, marcados como prueba y con sus importes guardados en la auditoría.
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
 WHERE t.id = target.id;

-- Si alguno siguiera sumando, la migración falla y no se publica esta versión.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM livi_trips WHERE id IN (711, 712) AND source = 'street' AND status = 'completed') THEN
        RAISE EXCEPTION 'los viajes de prueba 711 y 712 siguen finalizados';
    END IF;
END $$;
