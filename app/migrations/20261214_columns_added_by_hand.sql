-- Estas columnas se agregaron a mano en producción; acá para que una base nueva quede igual.

ALTER TABLE livi_trips
    ADD COLUMN IF NOT EXISTS whatsapp_phone TEXT NOT NULL DEFAULT '';

ALTER TABLE livi_whatsapp_quotes
    ADD COLUMN IF NOT EXISTS whatsapp_phone TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_livi_trips_whatsapp_phone
    ON livi_trips (whatsapp_phone)
    WHERE whatsapp_phone <> '';

CREATE INDEX IF NOT EXISTS idx_livi_whatsapp_quotes_whatsapp_phone
    ON livi_whatsapp_quotes (whatsapp_phone)
    WHERE whatsapp_phone <> '';


ALTER TABLE memory_documents
    ADD COLUMN IF NOT EXISTS chat_id TEXT;
