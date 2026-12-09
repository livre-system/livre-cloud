-- Direcciones cortas ("Calle número, Localidad, Provincia") guardadas junto al viaje.
-- Las completa la aplicación al crear el viaje (app/mobility/address.py).
ALTER TABLE livi_trips
    ADD COLUMN IF NOT EXISTS origen_corta TEXT,
    ADD COLUMN IF NOT EXISTS destino_corta TEXT;
