# Contexto completo: suite Livre (Bahía Blanca)

## 1. Qué es y quién lo usa
Suite de movilidad para remises/taxis en Bahía Blanca. Usuario principal: el administrador (habla en español rioplatense, quiere respuestas cortas y cambios visibles al recargar). Los conductores son en parte adultos mayores o poco técnicos, así que la interfaz tiene que ser grande y clara. Quiere usar la suite como demo para vender a otros clientes.

## 2. Componentes y repos
| Componente | Repo (GitHub, `livre-system/`) | Stack | URL |
|---|---|---|---|
| Backend | `livre-cloud` | FastAPI, psycopg2 (`get_cursor()`), PostgreSQL en Railway | https://livre-cloud-production.up.railway.app |
| Dashboard admin | `livre-chatbot` | JS vanilla, Leaflet + markerCluster, CSS (`style.css` + `branding.css` como capa final) | https://livre-chatbot-production.up.railway.app |
| App de conductor (web) | `livre-conductor` | JS vanilla, `js/app.js` (~3000 líneas), `css/styles.css`, `sw.js`, carpeta `android/` | https://livre-conductor-production.up.railway.app |
| App de pasajeros | `livre-pasajeros` | HTML único `index.html` (+ posible shell Capacitor/APK en `livre-pasajeros-apk`) | (en Railway) |
| Bot WhatsApp / voz | Agente ElevenLabs + herramientas en el backend | | |

Railway: proyecto `2b48f541-0813-4f3e-b1f6-ba5d929473d4`, entorno `ef2da46f-8aff-49eb-be94-2febe59ef1b6`, servicio backend `1807f1fa-374d-4c31-b166-f6cc25347ca6`, frontend `60067db2-3c76-458e-bb6b-4970039c36f7`. Cada push a `main` despliega. Migraciones SQL en `app/migrations/` se aplican al arrancar el backend.

## 3. Backend: piezas que hay que conocer
- **Livi (asistente):** cadena de modelos: OpenAI `gpt-4.1-mini` primero, luego Groq (Grok, con Q), luego Gemini. Las reglas las define el código, no el modelo. Respuestas directas desde la base (sin modelo) para consultas clave, con flag `LIVI_RULES_FIRST`: último viaje, viajes pendientes (`_last_company_trip_reply`, `_pending_trips_reply`, `_first_company_trip_reply`). Los logs muestran `[LLM] provider=... tools=[...]`. Latencia actual: 2 a 8 s por consulta.
- **Estados de viaje:** `searching`, `pending`, `scheduled`, `assigned`, `arriving`, `in_progress`, `completed`, `cancelled`, `lost`. Los "pendientes" para el admin son `searching`/`pending`.
- **Cotización:** `compute_trip_quote(payload)` en `app/mobility/router.py`. Geocodifica (Google, con fallback a Nominatim), calcula distancia y ruta (`route_distance_km`, `route_geometry`), tarifa por `historical_options`. Es la única ruta compartida por dashboard, Livi y bot. Valida localidad (ver sección 6).
- **Viajes del conductor:** `driver_trips` (en `app/mobility/router.py`). Devuelve: viajes abiertos disponibles para el conductor (si tiene sesión de app activa y no los excluyó), viajes asignados a él y cancelados en los últimos 2 minutos. Un viaje `searching` se ve hasta que alguien lo acepta. Un viaje `scheduled` pasa a `searching` cuando faltan `SCHEDULED_TRIP_LEAD_MINUTES` (40 por defecto). Un viaje sin conductor después de `TRIP_SEARCH_TIMEOUT_MINUTES` pasa a `lost` solo si no hay ningún conductor activo.
- **Conteo "en línea":** `_operational_snapshot` en `app/crm/router.py`. Incluye conductores con sesión en `livre_driver_device_sessions` (activa, sin revocar, vista desde la medianoche local de Argentina). Campos: `sessionActive`, `gpsLostToday`, `lastSee`, `lastPlace`, `locationFresh`, `operationalStatus`.
- **Tablas relevantes:** `livi_trips` (origen/destino con coordenadas `origen_latitude/longitude`, `destino_latitude/longitude`, `origen_corta`, `destino_corta`, `assigned_driver_user_id`, `status`, `scheduled_at`, `fare`, `tracking_latitude/longitude`, `whatsapp_user`, `passenger_name`, `conversation_id`), `livre_users`, `livre_driver_accounts`, `livre_driver_device_sessions`, `livre_trip_driver_exclusions`, `livre_tariff_configuration`, `livre_trip_audit_events`, `livre_crm_*` (incluye `livre_crm_passengers`), `livre_custom_channel_sessions`, `livi_whatsapp_quotes`.
- **Direcciones:** `app/mobility/address.py` tiene `short_address()`. Las copias JS están en `livre-conductor/js/app.js` (`shortAddress`) y `livre-chatbot/js/app.js` (`shortAddressText`). Si cambia el formato, cambiar las tres.
- **ElevenLabs (bot WhatsApp y voz):** rutas en `app/voice/elevenlabs_trip.py` (`/elevenlabs/quote`, `/trip`, `/status`, `/tracking/{token}`, `/cancel`, `/initiation`) y gateway de canal personalizado en `app/integrations/custom_channel.py`. Las herramientas del agente no firman el body. `/cancel` acepta el header `x-livre-tool-secret` (variable `ELEVENLABS_CANCEL_TOOL_SECRET`) o la firma de webhook.

## 4. Dashboard (`livre-chatbot`)
- Secciones: Operaciones (KPIs, mapa de choferes con filtros EN VIAJE, DISPONIBLE, NO DISPONIBLE, FUERA DE SERVICIO, GPS PERDIDO), Visor de mapa, Livi IA, Crear un viaje, Gestión de viajes (filtros: asignar, en curso, programados, en conflicto, perdidas, canceladas, finalizados), Choferes, Vehículos, Propietarios, Clientes, Comisiones, Tarifa.
- Refresco de Operaciones cada 20 s (`refreshVisibleCrm`).
- Tema oscuro/claro. Tamaño de objetos: `applyUiScale(px)` cambia la fuente raíz (rem). Botones del header con estilo de la barra lateral.
- Crear viaje: autocompletado con `/mobility/geocode/suggestions`. Al elegir, el campo muestra la versión corta y se envía la completa (`dataset.fullAddress`). Cotizar y luego confirmar.
- Caché: `index.html` tiene `js/app.js?v=dashboard-release-...` y `sw.js` con `CACHE_NAME`. Subir ambos en cada cambio (olvidarlo hizo que cambios no se vieran).

## 5. App de conductor (`livre-conductor`)
- Pantallas: lista de viajes, tarjeta de oferta ("¿Aceptás este viaje?"), viaje activo (fases: retiro del cliente → en viaje → llegué), estados (Disponible, No disponible, Fuera de servicio), chat con pasajero, Livi (voz con ElevenLabs), notificaciones (campanita), configuración (tono de llegada, tema, velocidad de voz de Livi, tamaño de objetos, volumen).
- GPS: `watchPosition` + `getCurrentPosition`, heartbeat `GPS_HEARTBEAT_MS = 30000`, watchdog `GPS_WATCHDOG_MS = 15000`. Solo envía con la pestaña visible (`visibilityState`). LED en el header junto a Actualizar (`#gpsLed`).
- Polling de viajes: `TRIPS_POLL_MS = 3000`. Lo que ve el conductor se filtra por `DRIVER_CARD_STATUSES` y por rechazos de la sesión (no se guardan entre recargas).
- Aviso de viaje nuevo: sonido con tono elegido (bocina de auto, colectivo, camión, etc.).
- Livi voz: `startHandieConversation` pide token en `POST /mobility/driver/handie` (manda `trip_id` solo si el viaje está asignado/en camino/en curso). Usa el SDK de ElevenLabs. Hay reintentos (máximo 2) y el mensaje "Livi no pudo conectarse". Estado: no conecta, se corta con `reason: "error"` (sin resolver, prioridad baja por decisión del usuario).
- Caché: `index.html` tiene `css/styles.css?v=...` y `js/app.js?v=...`; `sw.js` con `CACHE_NAME` (`livre-conductor-shell-vNN`). Subir siempre.
- Android: carpeta `android/` con Java (`MainActivity`, `LocationService`, `PermissionGate`, `SessionStore`, `TripNotificationStore`) escrito por una sesión anterior, poco robusto. `ANDROID.md` describe la idea: servicio en primer plano que envía ubicación cada 10–15 s. Workflow `android-apk.yml` genera la APK como artifact de GitHub Actions.

## 6. Reglas de negocio acordadas
- **Localidad obligatoria:** toda dirección de viaje debe incluir Bahía Blanca, Cerri, Ingeniero White o Grünbein. Validado en el backend (`compute_trip_quote`, devuelve 422 con mensaje) y en el dashboard (no cotiza).
- **Dirección corta:** "Calle número, Localidad". Sin código postal ni provincia. Ej.: "Tucumán 677, Bahía Blanca".
- **Kilómetros en la oferta:** solo "Recorrido del viaje: X km" (origen→destino). Sin distancia al pasajero, porque cambia con el GPS. Si no hay coordenadas, no se muestra.
- **Conteo de conductores:** solo los que tienen sesión de app abierta desde las 00:00 (Argentina). Si cerraron sesión, no aparecen.
- **Viajes visibles:** un viaje `searching` queda visible a los conductores hasta que se acepta.
- **Cancelación:** si el dashboard cancela un viaje asignado, el conductor ve un aviso de "Viaje cancelado" (el servidor deja de listarlo; la app lo detecta por desaparición). Desde WhatsApp, el bot cancela el último viaje activo, pidiendo antes el motivo.
- **Un viaje abierto por pasajero (WhatsApp):** si el número ya tiene un viaje abierto, no se crea otro. Pendiente de implementar.
- **Avisos:** la app de conductor no muestra avisos informativos (GPS, Livi, conexión, nuevo viaje). Solo acciones importantes. Los avisos no van dentro de la tarjeta del viaje.
- **Todo cambio aplica a toda la suite** cuando corresponde (dirección corta, localidad, cancelación, etc.).

## 7. Preferencias del usuario
- Respuestas cortas, español rioplatense. Nota corta al final cuando sirve.
- No quiere que el asistente diga "ya está listo" sin verificar. Quiere cambios que se noten al recargar.
- Quiere autonomía: diagnosticar y arreglar sin que él entre a Railway ni a ElevenLabs.
- Prefiere push directo a `main` (ya autorizado).
- Desconfía de lo que no pudo probar: pedir confirmación en el navegador antes de dar algo por hecho.
- No quiere notificaciones ni mensajes flotantes que se muevan encima de la tarjeta del viaje.
- Quiere que el botón de Livi sea más grande que los de estado, pero con marco fino y texto legible. Mascota animada al final (la hace él con Higgsfield).

## 8. Estado y problemas abiertos (prioridad)
1. **Bot WhatsApp: chequeo de viaje abierto** antes de crear otro viaje (`_save_trip` en `app/voice/elevenlabs_trip.py`). Pendiente.
2. **Bot WhatsApp: saludo por nombre.** Si el número ya está en `livre_crm_passengers` (o en `livi_trips.passenger_name`), saludar por nombre y no volver a pedirlo. Pendiente; revisar también el prompt del agente.
3. **Bot WhatsApp: mensajería pasajero → conductor.** Cuando el conductor acepta, el bot avisa que el pasajero puede escribirle. Los mensajes del pasajero se reenvían al chat de la app de conductor (ya existe en la app de conductor, hoy conectado solo a la app de pasajeros). Pendiente. No requiere plantilla de Meta mientras el pasajero escriba primero o dentro de la ventana de 24 horas.
4. **Bot WhatsApp: primer mensaje sin respuesta** después de un viaje. Causa probable: la conversación de ElevenLabs se reutiliza por número (`livre_custom_channel_sessions`). Se cierra al dar el viaje y se reabre con el tracking y el aviso de llegada. No reiniciar la conversación al terminar el viaje sin revisar ese ciclo.
5. **Pantalla de oferta (`livre-conductor`):** teléfono del pasajero tocable (`tel:`), botón "No aceptar" y chat abierto automático al aceptar. Pendiente.
6. **Livi por voz en la app de conductor:** no conecta. Prioridad baja.
7. **Sugerencias de dirección en Crear viaje:** resuelto (Google Cloud pagado).
8. **Sonido del aviso de viaje:** resuelto, no priorizar.
9. **GPS en Brave:** limitación del navegador. Safari sí. La APK resuelve el GPS en segundo plano.
10. **GPS en segundo plano en Safari:** dura unos 20–30 min con la pestaña en segundo plano. Esperado en web; la APK lo soluciona.
11. **Dashboard:** resto de secciones con la estética nueva (Choferes, Vehículos, Propietarios, Clientes, Comisiones, Tarifa, Gestión de viajes, Crear viaje). El usuario manda capturas.
12. **App de pasajeros:** seguimiento usa direcciones cortas. Revisar estética y probar.
13. **Mercado Pago** en el modal de upgrade del dashboard: sin decidir.
14. **Credenciales:** `credenciales-renombradas-187.md` se borró del repo de conductor, pero sigue en el historial git. El usuario lo rota.
15. **Diagnóstico autónomo:** logs y variables de Railway con herramientas MCP; la API de Railway funciona con token de proyecto. ElevenLabs con clave de lectura (`ELEVENLABS_READ_KEY`) y clave de API (`ELEVENLABS_API_KEY`), ambas en las variables de Railway del backend.

## 9. Lo que ya se descartó (no volver a intentar sin motivo)
- Mostrar la última ubicación conocida del conductor cuando el GPS no responde: se descartó, porque sería mentir sobre la posición.
- Abrir Google Maps o Waze desde la app de conductor: el conductor se guía dentro de la app, con el trazo del mapa.
- Cambiar de proveedor de LLM: el usuario decidió mantener la cadena actual (OpenAI, Groq, Gemini) y que las reglas las defina el código.
- Override de velocidad de voz en el SDK de ElevenLabs como causa del corte de Livi: se probó y no era la causa.
- Quitar la validación de firma de ElevenLabs sin reemplazarla: no se hace. Se agrega autorización por header y se mantiene la firma.

## 10. Cómo probar
- Dashboard: Crear viaje, escribir "Tucumán 566" o similar, ver sugerencias, elegir, cotizar.
- Conductor: Ctrl+Shift+R, pedir un viaje de prueba, revisar la tarjeta, el LED de GPS y los botones.
- Consola del navegador: F12, pestaña Console. Los logs de la app están con prefijo `[LIVRE_APP]` y eventos `diag`.
- Logs del backend: Railway, servicio backend. Filtrar por `[MOBILITY TRACKING]`, `[ELEVEN CANCEL]`, `[ELEVEN TRIP]`.
- Cancelación del bot: probar siempre sin `reason` primero, para no cancelar un viaje real.

## 11. Últimos commits de referencia
- livre-cloud: `90d40a9` (autorización por header en cancelación del agente), `69d3777` (localidad obligatoria en cotización), `b359fc0` (viajes searching visibles), `131f04a` (formato corto sin CP ni provincia).
- livre-conductor: `7e713e9` (formato corto), `14703cf` (versiones de caché), `3ff1ced` (cancelación detectada).
- livre-chatbot: `746a8c5` (localidad en Crear viaje), `8cffaa8` (formato corto), `410aa1f` (caché).

## 12. Detalle por app

### livre-cloud (backend)
- FastAPI + psycopg2 en Railway. Migraciones en `app/migrations/` (se aplican al arrancar).
- Módulos clave: `app/mobility/` (viajes, cotización, conductores, direcciones), `app/crm/` (operaciones, snapshot, travels live), `app/voice/` (bot WhatsApp y voz vía ElevenLabs: `elevenlabs_trip.py`, `elevenlabs_postcall.py`), `app/integrations/` (gateway de canal personalizado `custom_channel.py`, webhook de Meta `meta_webhook.py`), `app/llm/` (cadena de modelos de Livi), `app/payments/` (Mercado Pago).
- Es la única fuente de verdad: dashboard, apps de conductor y pasajeros y bot consumen esta API.
- Un push a `main` despliega solo. Revisar `CONTEXTO.md` antes de cambiar contratos.

### livre-chatbot (dashboard admin)
- Frontend estático: `index.html`, `js/app.js`, `css/style.css` + `css/branding.css`, `css/livi-ia.css`, `css/livre-tokens.css`. Tests en `tests/`.
- Consume solo livre-cloud. No llama a proveedores externos ni mezcla la identidad del panel con la del pasajero de WhatsApp.
- Secciones: Operaciones, Visor de mapa, Livi IA, Crear viaje, Gestión de viajes, Choferes, Vehículos, Propietarios, Clientes, Comisiones, Tarifa, Historial/cierres, Ajustes.
- Horas siempre en `America/Argentina/Buenos_Aires`.
- Operaciones, tabla, contadores, KPIs y mapa usan la misma colección `snapshot.drivers`. No mezclar con `driver_totals`.
- Estados `unavailable` y `out_of_service` no apagan el GPS del conductor; solo impiden nuevos ofrecimientos.
- Reglas de `AGENT.md`: cambios mínimos y aislados, separar visual de backend, validar `node --check js/app.js` y `git diff --check`, probar en desktop y móvil y en ambos temas, verificar el asset publicado tras el deploy. No commitear `.env.local`, `errores/` ni `.gitignore`.
- Pendiente real: probar un flujo completo autorizado de creación y programación de viajes.
- Nota: el README dice "deploy frontend: Vercel", pero el resto del contexto dice Railway. Verificar cuál es el real antes de tocar el deploy.

### livre-conductor (app de conductor)
- Web app vanilla: `js/app.js` (~3000 líneas), `css/styles.css`, `sw.js`, `android/` (APK con Capacitor/Java, poco robusto, ver sección 5).
- Ver sección 5 para pantallas, GPS, polling, Livi voz y caché.
- Pendiente: pantalla de oferta (teléfono tocable `tel:`, "No aceptar", chat abierto al aceptar). Y el chat con el pasajero hoy está conectado solo a la app de pasajeros.

### livre-pasajeros (app de pasajeros)
- Web responsive: `index.html` (seguimiento y pedido), `payment.html`, `privacy.html`, `terms.html`, `support.html`. Shell móvil con Capacitor (`android/`, `ios/`, `capacitor.config.ts`).
- Pedido: `POST /mobility/requests`. Seguimiento por token privado: `GET /mobility/tracking/{token}` y `.../route?phase=pickup|trip`. Limita los pedidos de prueba a Bahía Blanca y alrededores.
- Actualiza cada 10 s. Ya tiene chat pasajero-conductor aislado en `passenger_chat`. Ese chat es la base para la mensajería que pide el bot de WhatsApp.
- Sin token, muestra una demo visual con ruta simulada. Con token, consulta el viaje real y no mueve el vehículo.
- El navegador nunca llama directo a proveedores externos ni expone credenciales.
- Legado: aparece MAGIIS en el README. Hoy el dashboard usa snapshots locales en livre-cloud y MAGIIS no interviene en pedido, asignación, estados, GPS ni dashboard.
- Pendiente: revisar estética y probar seguimiento con direcciones cortas (sección 8, punto 10).

## Reglas fijas de trabajo (dictadas por el dueño)
- Ante cualquier problema, revisar y arreglar en TODOS los frentes afectados (livre-cloud, livre-chatbot, livre-conductor, livre-pasajeros), no solo en el que se reportó.
- Forma de respuesta: lista corta de "hecho" y "falta", sin párrafos largos. Nota corta al final.
- Horario: en las apps que muestran hora usar siempre America/Argentina/Buenos_Aires.
- Direcciones en forma corta (calle número, localidad). Sin código postal ni provincia, en todas las apps.
- Pasajero sin nombre registrado: mostrar "Pasajero libre". El nombre no es obligatorio en el dashboard.
- En la app del conductor el viaje recién asignado se muestra como "Viaje nuevo" (no "Viaje recibido").
- Mergear a main solo con OK explícito del dueño. Las ramas se suben sin mergear.

