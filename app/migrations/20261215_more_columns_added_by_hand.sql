-- Más columnas que producción ya tenía agregadas a mano; acá para que una base nueva quede igual.

ALTER TABLE memory_users
    ADD COLUMN IF NOT EXISTS email TEXT;

ALTER TABLE livre_trip_messages
    ADD COLUMN IF NOT EXISTS media_data TEXT,
    ADD COLUMN IF NOT EXISTS media_type TEXT;

-- El chofer puede hablar con la central por handie sin tener un viaje activo.
ALTER TABLE livre_trip_messages
    ALTER COLUMN trip_id DROP NOT NULL;
