CREATE TABLE IF NOT EXISTS livre_passenger_places (
    id SERIAL PRIMARY KEY,
    user_id TEXT NOT NULL,
    label TEXT NOT NULL,
    address TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_passenger_places_user ON livre_passenger_places (user_id);

CREATE TABLE IF NOT EXISTS livre_coupons (
    code TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT '',
    max_uses INTEGER,
    used_count INTEGER NOT NULL DEFAULT 0,
    expires_at TIMESTAMPTZ,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS livre_coupon_redemptions (
    user_id TEXT NOT NULL,
    code TEXT NOT NULL REFERENCES livre_coupons(code),
    redeemed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, code)
);
