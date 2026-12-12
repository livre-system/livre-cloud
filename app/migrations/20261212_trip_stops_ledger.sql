CREATE TABLE IF NOT EXISTS livre_trip_stops (
    id SERIAL PRIMARY KEY,
    trip_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    address TEXT NOT NULL,
    latitude DOUBLE PRECISION,
    longitude DOUBLE PRECISION,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (trip_id, position)
);
CREATE INDEX IF NOT EXISTS idx_trip_stops_trip ON livre_trip_stops (trip_id, position);

CREATE TABLE IF NOT EXISTS livre_trip_balance_ledger (
    id SERIAL PRIMARY KEY,
    user_id TEXT NOT NULL,
    trip_id INTEGER,
    amount NUMERIC(12, 2) NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    settled_trip_id INTEGER,
    settled_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_trip_ledger_user_open ON livre_trip_balance_ledger (user_id, status);
