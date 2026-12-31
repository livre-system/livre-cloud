-- Conversación directa entre cada chofer y la central. No depende de que haya un viaje.
CREATE TABLE IF NOT EXISTS livre_central_messages (
    id BIGSERIAL PRIMARY KEY,
    driver_user_id TEXT NOT NULL REFERENCES livre_users(id) ON DELETE CASCADE,
    sender_role TEXT NOT NULL CHECK (sender_role IN ('driver', 'central')),
    sender_id TEXT,
    body TEXT NOT NULL CHECK (char_length(body) BETWEEN 1 AND 1000),
    urgent BOOLEAN NOT NULL DEFAULT FALSE,
    via_livi BOOLEAN NOT NULL DEFAULT FALSE,
    client_message_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    read_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_livre_central_messages_driver ON livre_central_messages (driver_user_id, id);
CREATE INDEX IF NOT EXISTS idx_livre_central_messages_unread ON livre_central_messages (id) WHERE read_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_livre_central_messages_client
    ON livre_central_messages (driver_user_id, client_message_id) WHERE client_message_id IS NOT NULL;
