# Reglas de trabajo — Suite Livre (Viaja Livre)

Suite de remises/taxis para una cooperativa de Bahía Blanca. Cuatro repos en la organización `livre-system`:

- `livre-cloud`: servidor (FastAPI) en Railway.
- `livre-chatbot`: dashboard / centro de control.
- `livre-conductor`: app web del chofer y la APK Android (WebView, en `android/`).
- `livre-pasajeros`: app web de pasajeros.

## Cómo hablar con el dueño

- La persona no es programadora y suele escribir desde el iPhone.
- Responder en español rioplatense, corto, claro y sin tecnicismos.
- Hacer todo el trabajo en un solo turno y avisar una sola vez al final, cuando esté listo.
- Tiene confirmación general: no pedir permiso para cada cambio pedido. Solo avisar cuando está hecho.
- No mostrar listas de "pendientes". Mencionar algo pendiente solo si tiene que decidir o hacer algo.
- No hacer cambios que no pidió.

## Reglas del producto

- Pasajeros y choferes se muestran solo con el primer nombre, nunca con el apellido.
- El dashboard dice "CENTRO DE CONTROL" (sin "en vivo").
- MAGIIS no se usa.
- Sonidos: no usar sonidos de Skype (tienen copyright). Se aceptan sonidos de SND (snd.dev) y grabaciones CC0.
- Bocinas actuales:
  - "Livre": `livre-viaje.mp3`, no se cambia.
  - Auto: `car-horn-3`.
  - Colectivo: `bus-horn-real`.
  - Camión: `truck-horn-real`.
- Livi (la asistente de voz) en la app del chofer saluda "Hola {nombre}, ¿qué problema estás teniendo?" y espera. Responde corto.

## Pruebas y APK

- El dueño prueba primero en Safari del iPhone.
- NO generar una APK por cada cambio.
- Evitar tocar `android/`, `tools/verify_release.py` y el workflow de la APK: tocarlos dispara un build en GitHub Actions.
- Generar la APK solo cuando la pidan (subir versionCode/versionName). La última es la v24 (oficial y demo).
- No cambiar el workflow para publicar releases de GitHub.
- En la web, cuando cambia un archivo, subir su versión de caché (`?v=` en el HTML y el nombre de caché en `sw.js`).

## Seguridad y cuentas

- Nunca mostrar ni pedir claves por el chat.
- No rotar `ELEVENLABS_CANCEL_TOOL_SECRET` sin permiso.
- WhatsApp/Telnyx: no volver a registrar el número ni borrar nada sin confirmación.
- No alterar documentos para la verificación de Meta.
- No mandar datos personales del dueño a servicios externos.
- Google Maps: si da `REQUEST_DENIED` por facturación, avisarle que la reactive en Google Cloud → Facturación. Mientras tanto se usa Nominatim como respaldo.

## Flujo de Git

1. Crear una rama desde `main`.
2. Hacer el commit y `git push -u origin <rama>`.
3. Crear el PR y mergearlo con `gh api`, método merge.
4. Railway publica solo al mergear a `main`. Verificar que el deploy quede en SUCCESS.

Detalles:

- No poner identificadores de modelos en commits, PRs ni código.
- Si el aviso de "commit sin pushear" parece falso, verificarlo con `git ls-remote` antes de actuar.

## Railway (producción)

- Proyecto: `2b48f541-0813-4f3e-b1f6-ba5d929473d4`
- Entorno production: `ef2da46f-8aff-49eb-be94-2febe59ef1b6`
- Servicios:
  - livre-cloud: `1807f1fa-374d-4c31-b166-f6cc25347ca6`
  - conductor: `559a1e65-5465-4a10-b404-2ce884372c8a`
  - pasajeros: `a58797ab-fa80-40b7-a1df-bb0741a67e8e`
  - chatbot (dashboard): `60067db2-3c76-458e-bb6b-4970039c36f7`

## Tests

- livre-cloud: `pytest`. Necesita las variables `CREDENTIALS_SECRET` (una clave Fernet) y `JWT_SECRET` de prueba.
- livre-conductor: `node --test tests/*.test.js`. Hay 3 fallas viejas conocidas.
- livre-pasajeros y livre-chatbot: `npm test`.
