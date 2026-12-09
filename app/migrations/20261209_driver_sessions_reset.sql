-- Reinicio del tablero de Operaciones: cierra todas las sesiones de app de
-- conductor excepto Fabio Pérez y Sánchez Aníbal, y el tablero cuenta sólo
-- sesiones abiertas desde ahora. Se ejecuta una sola vez (schema_migrations).
UPDATE livre_driver_device_sessions s
   SET active = FALSE,
       revoked_at = COALESCE(s.revoked_at, NOW())
 WHERE s.active = TRUE
   AND s.user_id NOT IN (
       SELECT u.id
         FROM livre_users u
        WHERE translate(lower(COALESCE(u.name, u.username, '')), 'áéíóúüñ', 'aeiouun') LIKE 'fabio perez%'
           OR translate(lower(COALESCE(u.name, u.username, '')), 'áéíóúüñ', 'aeiouun') LIKE 'sanchez anibal%'
   );
