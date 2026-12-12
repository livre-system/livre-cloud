-- El registro de pasajeros guarda el rol 'passenger', que la restricción original no admitía.
-- Se amplía la lista de roles permitidos sin tocar los roles existentes.
ALTER TABLE livre_user_roles DROP CONSTRAINT IF EXISTS livre_user_roles_role_check;
ALTER TABLE livre_user_roles
    ADD CONSTRAINT livre_user_roles_role_check
    CHECK (role IN ('crm', 'crm_admin', 'admin', 'passenger'));
