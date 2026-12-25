# Livre Cloud

Servidor central de **Viaja Livre**, la suite de remises de la cooperativa de Bahía Blanca.
Todas las apps (pasajeros, conductor y centro de control) y Livi, la asistente de IA,
hablan solo con este servidor. Ninguna app se conecta directo a proveedores externos.

- Producción: https://livre-cloud-production.up.railway.app (API, no es una pantalla)
- Stack: Python 3.12 · FastAPI · PostgreSQL · Railway
- Desarrollado por Estudio HASH

## Qué hace

| Área | Carpeta | Qué resuelve |
|---|---|---|
| Viajes | `app/mobility` | Cotizar, pedir, asignar chofer, estados, GPS, seguimiento con link privado, paradas, viajes programados |
| Pagos | `app/payments`, `app/passenger` | Mercado Pago (Checkout Pro): link de pago, webhook, viajes Ahorro que se pagan antes de buscar chofer, billetera |
| Centro de control | `app/crm` | Datos del dashboard: viajes en vivo, choferes, vehículos, pasajeros, tarifas, métricas |
| Comisiones | `app/commissions` | Cálculo y aviso de comisiones a choferes |
| Livi (IA) | `app/voice`, `app/chat`, `app/llm` | Agentes de ElevenLabs (WhatsApp, chofer, pasajero, centro de control), herramientas que usa Livi, chat de texto del dashboard |
| WhatsApp | `app/voice/elevenlabs_trip.py`, `app/integrations` | Conversación de WhatsApp por ElevenLabs, plantillas (seguimiento, llegada, mensajes del chofer) |
| Cuentas | `app/auth` | Login de central, choferes y pasajeros (JWT), OTP por WhatsApp |
| Mantenimiento | `app/maintenance` | Semáforo técnico (`/health/semaforo`), cierre de viajes trabados, tareas internas |
| Memoria | `app/memory`, `app/context`, `app/compiler` | Memoria de conversaciones y contexto para Livi |

## Cómo se conectan las piezas

```text
Pasajero (WhatsApp) ─► ElevenLabs (Livi) ─► Livre Cloud ◄─ App pasajeros
                                               ▲   ▲
                                 App conductor ┘   └ Centro de control
                                               │
                              PostgreSQL · Mercado Pago · Google Maps / Nominatim
```

## Al arrancar el servidor

En `app/main.py` (lifespan) el servidor deja configurados los agentes de ElevenLabs. Cada
paso es idempotente (si ya está aplicado, no cambia nada) y deja una línea `>>> [...]` en el log:

- Prompts y reglas de Livi (WhatsApp, chofer, pasajero, centro de control).
- Herramientas de Livi: mensajes chofer↔pasajero, consultar viaje, guardar nombre del pasajero, viaje actual del chofer.
- Voz y motor de voz de Livi (`app/voice/voice_profile.py`).
- **WhatsApp** (`whatsapp_tool_vars.py` y `whatsapp_health.py`): las herramientas usan `system__caller_id`, se revisa y, si falta, se restaura el webhook de inicio (`/elevenlabs/initiation`) y se deja en el log el estado de las últimas conversaciones. Ver "Incidente de WhatsApp" en `AGENT.md`.
- Worker del outbox de eventos de viaje.

## Correr en local

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export DATABASE_URL=postgresql://...  JWT_SECRET=...  CREDENTIALS_SECRET=<clave Fernet>
uvicorn app.main:app --reload
```

## Tests

```bash
pip install -r requirements-dev.txt
CREDENTIALS_SECRET=<clave Fernet de prueba> JWT_SECRET=<32+ caracteres> python -m pytest -q
```

## Variables de entorno (solo nombres; los valores viven en Railway)

- Base y seguridad: `DATABASE_URL`, `JWT_SECRET`, `CREDENTIALS_SECRET`, `SESSION_SECRET`, `ADMIN_DB_TOKEN`, `AUTO_MIGRATE`
- ElevenLabs: `ELEVENLABS_API_KEY`, `ELEVENLABS_AGENT_ID` (WhatsApp), `ELEVENLABS_DRIVER_AGENT_ID`, `ELEVENLABS_DASHBOARD_AGENT_ID`, `PASSENGER_VOICE_AGENT_ID`, `ELEVENLABS_CANCEL_TOOL_SECRET`, `ELEVENLABS_WEBHOOK_SECRET`, plantillas `ELEVENLABS_WHATSAPP_*`
- Pagos: `MERCADOPAGO_ACCESS_TOKEN`, `PUBLIC_API_URL`
- Mapas: `GOOGLE_MAPS_API_KEY` (si Google rechaza por facturación se usa Nominatim)
- IA de texto: `OPENAI_API_KEY`, `GROQ_API_KEY`, `GEMINI_API_KEY`
- Interruptores: `LIVI_PATCH_WHATSAPP_PROMPT`, `LIVI_REGISTER_DRIVER_MESSAGE_TOOL`, `LIVI_DEMO_VOICE`, `LIVI_FIX_WA_TOOL_VARS`, `OUTBOX_WORKER_ENABLED`

Nunca subir valores de claves al repositorio.

## Base de datos

- PostgreSQL en Railway (servicio `Postgres`).
- Migraciones SQL en `app/migrations/`. Con `AUTO_MIGRATE=false` cada migración nueva se aplica de forma controlada antes de publicar el código que la usa.

## Publicar

1. Rama desde `main`, commit y `git push -u origin <rama>`.
2. Pull request y merge a `main`.
3. Railway publica solo al mergear. Verificar que el deploy quede en SUCCESS.

## Backups

El historial de backups está en `AGENT.md` → "Registro de backups".

## Documentación histórica

El README anterior (arquitectura inicial, MAGIIS, contratos viejos) quedó en `docs/README-historico.md`.
