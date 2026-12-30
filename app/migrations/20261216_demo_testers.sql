-- Teléfonos que prueban la demo por el número compartido, con vencimiento.
CREATE TABLE IF NOT EXISTS livre_demo_testers (
    phone TEXT PRIMARY KEY,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
