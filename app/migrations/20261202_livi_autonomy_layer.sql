-- Livi autonomous operating layer: bounded, auditable, reversible actions.
CREATE TABLE IF NOT EXISTS livi_autonomy_policies (
    id BIGSERIAL PRIMARY KEY,
    policy_key TEXT UNIQUE NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    requires_confirmation BOOLEAN NOT NULL DEFAULT FALSE,
    max_daily_runs INTEGER NOT NULL DEFAULT 100,
    config JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS livi_autonomy_runs (
    id BIGSERIAL PRIMARY KEY,
    policy_key TEXT NOT NULL REFERENCES livi_autonomy_policies(policy_key),
    requested_by TEXT,
    status TEXT NOT NULL CHECK (status IN ('proposed','approved','executing','completed','reverted','failed','rejected')),
    target_type TEXT,
    target_id TEXT,
    input JSONB NOT NULL DEFAULT '{}'::jsonb,
    result JSONB NOT NULL DEFAULT '{}'::jsonb,
    error TEXT,
    idempotency_key TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS livi_memory_facts (
    id BIGSERIAL PRIMARY KEY,
    subject_type TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    fact_key TEXT NOT NULL,
    fact_value JSONB NOT NULL,
    source TEXT NOT NULL,
    confidence NUMERIC(5,4) NOT NULL DEFAULT 1.0 CHECK (confidence >= 0 AND confidence <= 1),
    approved BOOLEAN NOT NULL DEFAULT FALSE,
    valid_from TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    valid_until TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(subject_type, subject_id, fact_key)
);

INSERT INTO livi_autonomy_policies (policy_key, requires_confirmation, config) VALUES
('audit_incomplete_relationships', FALSE, '{"safe":true,"reversible":true}'::jsonb),
('refresh_operational_memory', FALSE, '{"safe":true,"reversible":true}'::jsonb),
('propose_data_correction', TRUE, '{"safe":false,"reversible":true}'::jsonb)
ON CONFLICT (policy_key) DO NOTHING;

CREATE INDEX IF NOT EXISTS idx_livi_memory_subject ON livi_memory_facts(subject_type, subject_id);
CREATE INDEX IF NOT EXISTS idx_livi_autonomy_runs_policy_status ON livi_autonomy_runs(policy_key, status, created_at DESC);
