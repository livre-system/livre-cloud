-- Distancia real por calle guardada al crear el viaje y pasajero identificado por cuenta.
ALTER TABLE livi_trips
    ADD COLUMN IF NOT EXISTS route_distance_km NUMERIC(8,2),
    ADD COLUMN IF NOT EXISTS user_id TEXT;
CREATE INDEX IF NOT EXISTS idx_livi_trips_user_status ON livi_trips(user_id, status);
