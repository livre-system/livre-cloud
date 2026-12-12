ALTER TABLE livi_payments ADD COLUMN IF NOT EXISTS pay_token TEXT;
ALTER TABLE livi_payments ADD COLUMN IF NOT EXISTS pay_token_expires_at TIMESTAMPTZ;
CREATE UNIQUE INDEX IF NOT EXISTS idx_livi_payments_pay_token ON livi_payments (pay_token) WHERE pay_token IS NOT NULL;
