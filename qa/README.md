# Livre QA

## Diagnóstico autónomo

Desde `livre-cloud`:

```bash
python qa/suite_doctor.py --json qa/last-suite-report.json
```

El comando ejecuta las cuatro suites, compilación, contratos críticos y smoke tests públicos de Railway. Devuelve código `0` sólo si todo está verde.

## Flujo punta a punta controlado

```bash
python qa/flow_runner.py --live
```

Crea un único viaje `activity_type=test`, comprueba tracking, cancela con motivo y verifica el estado final. Si falla, informa la etapa exacta; si funciona, deja el viaje cancelado y no genera avisos externos.
## Backups

```bash
python qa/backup_repos.py
```

Crea ramas y tags locales `backup-before-push-YYYYMMDD` y `stable-YYYYMMDD` en los cuatro repositorios.

Las credenciales de prueba usadas para importar el backend son sintéticas y sólo locales; nunca se usan en Railway.
