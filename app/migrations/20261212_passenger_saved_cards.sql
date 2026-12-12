CREATE TABLE IF NOT EXISTS livre_passenger_payment_profiles (
    user_id TEXT PRIMARY KEY,
    mp_customer_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS livre_passenger_saved_cards (
    id SERIAL PRIMARY KEY,
    user_id TEXT NOT NULL,
    mp_card_id TEXT NOT NULL,
    brand TEXT,
    last_four TEXT,
    expiration_month INTEGER,
    expiration_year INTEGER,
    cardholder_name TEXT,
    is_default BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at TIMESTAMPTZ,
    UNIQUE (user_id, mp_card_id)
);

CREATE INDEX IF NOT EXISTS idx_passenger_saved_cards_user ON livre_passenger_saved_cards (user_id) WHERE deleted_at IS NULL;
