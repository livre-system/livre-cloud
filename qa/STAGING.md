# Staging local

Este directorio documenta el entorno aislado para pruebas futuras.

## Estado

- Livre Cloud requiere PostgreSQL; este equipo no tiene Docker ni `psql` instalados.
- Por eso el `Suite Doctor` ejecuta actualmente contratos, tests, compilación y un flujo controlado en producción usando `activity_type=test`.
- El flujo controlado limpia el viaje cancelándolo y no envía avisos externos.

## Cuando se habilite Docker

```bash
docker compose -f qa/staging.compose.yml up -d
set DATABASE_URL=postgresql://livre_staging:livre_staging_local_only@localhost:55432/livre_staging
```

1. Levantar PostgreSQL aislado.
2. Configurar `DATABASE_URL` sólo dentro del entorno local.
3. Ejecutar migraciones.
4. Cargar fixtures de conductor, pasajero y CRM.
5. Ejecutar `qa/lifecycle_runner.py` y los flow runners HTTP contra esa URL.

Nunca apuntar este perfil a la base productiva.
