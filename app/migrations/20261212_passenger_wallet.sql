CREATE TABLE IF NOT EXISTS livre_wallet_accounts (
    user_id TEXT PRIMARY KEY,
    balance NUMERIC(12, 2) NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS livre_wallet_deposits (
    id SERIAL PRIMARY KEY,
    user_id TEXT NOT NULL,
    amount NUMERIC(12, 2) NOT NULL,
    status TEXT NOT NULL DEFAULT 'created',
    external_reference TEXT NOT NULL UNIQUE,
    provider_preference_id TEXT,
    provider_payment_id TEXT,
    payment_url TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    credited_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_wallet_deposits_user ON livre_wallet_deposits (user_id, created_at DESC);
