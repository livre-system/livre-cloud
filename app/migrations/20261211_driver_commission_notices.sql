CREATE TABLE IF NOT EXISTS livre_driver_commission_notices (
    id BIGSERIAL PRIMARY KEY,
    driver_user_id TEXT NOT NULL,
    driver_name TEXT,
    period_start DATE NOT NULL,
    period_end DATE NOT NULL,
    mode TEXT NOT NULL,
    recipient TEXT,
    trips INTEGER NOT NULL DEFAULT 0,
    total NUMERIC(14,2) NOT NULL DEFAULT 0,
    commission NUMERIC(14,2) NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    provider_status INTEGER,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at TIMESTAMPTZ,
    UNIQUE (driver_user_id, period_start, mode)
);
CREATE INDEX IF NOT EXISTS idx_driver_commission_notices_period
    ON livre_driver_commission_notices (period_start, mode);
