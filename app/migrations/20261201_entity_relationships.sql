-- Relaciones centrales de Livre: propietario, vehículo, chofer y viaje.
CREATE TABLE IF NOT EXISTS livre_vehicle_driver_assignments (
    id BIGSERIAL PRIMARY KEY,
    vehicle_id BIGINT NOT NULL REFERENCES livre_crm_vehicles(id) ON DELETE RESTRICT,
    driver_user_id TEXT NOT NULL REFERENCES livre_users(id) ON DELETE RESTRICT,
    owner_id BIGINT REFERENCES livre_crm_vehicle_owners(id) ON DELETE RESTRICT,
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    unassigned_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (unassigned_at IS NULL OR unassigned_at >= assigned_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_livre_active_vehicle_driver
    ON livre_vehicle_driver_assignments(vehicle_id, driver_user_id) WHERE active;
CREATE UNIQUE INDEX IF NOT EXISTS uq_livre_primary_vehicle_assignment
    ON livre_vehicle_driver_assignments(vehicle_id) WHERE active AND is_primary;
CREATE INDEX IF NOT EXISTS idx_livre_assignment_driver
    ON livre_vehicle_driver_assignments(driver_user_id, active);

ALTER TABLE livi_trips ADD COLUMN IF NOT EXISTS passenger_id BIGINT REFERENCES livre_crm_passengers(id) ON DELETE SET NULL;
ALTER TABLE livi_trips ADD COLUMN IF NOT EXISTS driver_user_id TEXT REFERENCES livre_users(id) ON DELETE SET NULL;
ALTER TABLE livi_trips ADD COLUMN IF NOT EXISTS vehicle_id BIGINT REFERENCES livre_crm_vehicles(id) ON DELETE SET NULL;
ALTER TABLE livi_trips ADD COLUMN IF NOT EXISTS owner_id BIGINT REFERENCES livre_crm_vehicle_owners(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS idx_livi_trips_entities ON livi_trips(passenger_id, driver_user_id, vehicle_id, owner_id);

CREATE TABLE IF NOT EXISTS livre_entity_audit_events (
    id BIGSERIAL PRIMARY KEY,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor_user_id TEXT,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_livre_entity_audit_entity
    ON livre_entity_audit_events(entity_type, entity_id, created_at DESC);
