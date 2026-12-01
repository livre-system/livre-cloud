from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form
from fastapi.responses import StreamingResponse, Response
from app.core.jwt import require_auth
from app.voice.factory import get_voice_provider
from app.llm.factory import get_llm_provider
from app.context.provider import get_livre_sources
from app.compiler.base_compiler import compile_base_context
from app.compiler.style_compiler import compile_style_context
from app.memory.service import read_user_memory, save_message_to_memory
from app.memory.repository import search_memory_by_embedding
from app.core.config import MEMORY_USER_ID
from app.core.database import get_cursor
from app.core.encryption import decrypt
from app.context.local_data import get_local_data_context, is_local_data_query
from app.chat.models import ChatRequest, SynthesizeRequest
import app.chat.repository as repo
import re
import unicodedata

router = APIRouter(prefix="/chat", tags=["chat"])

import logging as _logging
_log = _logging.getLogger(__name__)


def _get_all_memory(user_id: str = None) -> str:
    """Trae la memoria operativa global de LIVI, excluyendo chat_log.

    La identidad del administrador sirve para autenticar y separar sus chats,
    pero no para aislar la base de conocimiento compartida.
    """
    target_users = [MEMORY_USER_ID]
    try:
        with get_cursor() as cur:
            cur.execute("""
                SELECT md.name, mr.data
                FROM memory_rows mr
                JOIN memory_documents md ON md.id = mr.document_id
                WHERE md.user_id = ANY(%s) AND md.key NOT LIKE 'chat_log%%'
                ORDER BY mr.created_at ASC
            """, (target_users,))
            rows = cur.fetchall()
        if not rows:
            return ""
        lines = []
        for r in rows:
            try:
                name = r["name"] if hasattr(r, "keys") else r[0]
                data = r["data"] if hasattr(r, "keys") else r[1]
            except Exception as pe:
                _log.error(f"[MEMORY DEBUG] _get_all_memory parse error: {pe} row={r!r}")
                continue
            if isinstance(data, str):
                import json
                try:
                    data = json.loads(data)
                except Exception:
                    data = {}
            msg = data.get("message", "") if isinstance(data, dict) else ""
            if not msg:
                continue
            try:
                msg = decrypt(msg)
            except Exception:
                pass
            lines.append(f"[{name}]\n{msg.strip()}")
        return "\n\n".join(lines)
    except Exception as e:
        _log.error(f"[MEMORY DEBUG] _get_all_memory error: {e}", exc_info=True)
        return ""


def _search_memory(user_id: str = None, query: str = "") -> str:
    """Busca en la memoria operativa global de LIVI."""
    target_users = [MEMORY_USER_ID]
    _log.info(f"[MEMORY DEBUG] SEARCH START memory_users={target_users} query={query!r}")

    try:
        rows = []
        for target_user in target_users:
            # Recuperar poco: esta ruta es la que realmente atiende /chat/stream.
            rows.extend(search_memory_by_embedding(target_user, query, limit=8, min_similarity=0.30))
        rows.sort(
            key=lambda row: float(row["similarity"] if hasattr(row, "keys") else row[2]),
            reverse=True,
        )
        rows = rows[:8]
    except Exception as e:
        _log.error(f"[MEMORY DEBUG] search_memory_by_embedding ERROR: {e}", exc_info=True)
        return ""

    _log.info(f"[MEMORY DEBUG] SEARCH RESULTS={len(rows)}")

    if not rows:
        return ""

    lines = []
    for i, r in enumerate(rows, 1):
        try:
            name       = r["name"]       if hasattr(r, "keys") else r[0]
            data       = r["data"]       if hasattr(r, "keys") else r[1]
            similarity = r["similarity"] if hasattr(r, "keys") else r[2]
        except Exception as pe:
            _log.error(f"[MEMORY DEBUG] result parse error {i}: {pe} row={r!r}")
            continue
        if isinstance(data, str):
            import json
            try:
                data = json.loads(data)
            except Exception:
                data = {}
        msg = data.get("message", "") if isinstance(data, dict) else ""
        if not msg:
            continue
        try:
            msg = decrypt(msg)
        except Exception:
            pass
        msg = msg.strip()[:2500]
        candidate = f"[{name}]\n{msg}"
        current_chars = sum(len(line) for line in lines)
        if current_chars + len(candidate) > 12000:
            remaining = max(0, 12000 - current_chars)
            if remaining > 100:
                lines.append(candidate[:remaining])
            break
        lines.append(candidate)

    _log.info(f"[MEMORY DEBUG] FINAL MEMORY CHARS={sum(len(l) for l in lines)}")
    return "\n\n".join(lines)


def _normalized_query(query: str) -> str:
    normalized = unicodedata.normalize("NFD", query or "")
    normalized = "".join(c for c in normalized if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", normalized.lower()).strip()


def _is_latest_trip_query(query: str) -> bool:
    normalized = _normalized_query(query)
    return (
        "ultimo viaje" in normalized
        or "viaje anterior" in normalized
        or "viaje mas reciente" in normalized
    )


def _is_driver_query(query: str) -> bool:
    normalized = _normalized_query(query)
    return bool(re.search(r"\b(chofer|conductor|conductores|choferes)\b", normalized))


def _get_local_driver_context(query: str) -> str:
    """Busca conductores únicamente en la identidad y operación propias de Livre."""
    normalized = _normalized_query(query)
    terms = [term for term in normalized.split() if len(term) >= 3]
    stopwords = {"necesitaria", "necesito", "informacion", "sobre", "datos", "chofer", "choferes", "conductor", "conductores", "del", "de", "un", "una", "por", "favor"}
    terms = [term for term in terms if term not in stopwords]
    try:
        with get_cursor() as cur:
            if terms:
                conditions = []
                params = []
                for term in terms:
                    pattern = f"%{term}%"
                    conditions.append("(u.name ILIKE %s OR u.username ILIKE %s OR u.email ILIKE %s)")
                    params.extend([pattern, pattern, pattern])
                driver_filter = " AND ".join(conditions)
                cur.execute(
                    f"""
                    SELECT a.user_id AS id, u.name, u.username, u.email,
                           a.active, a.operational_status, a.location_updated_at,
                           COALESCE(v.vehicle_labels, ARRAY[]::text[]) AS vehicle_labels
                      FROM livre_driver_accounts a
                      JOIN livre_users u ON u.id = a.user_id
                      LEFT JOIN LATERAL (
                          SELECT ARRAY_AGG(DISTINCT vehicle_label ORDER BY vehicle_label)
                            FILTER (WHERE NULLIF(trim(vehicle_label), '') IS NOT NULL) AS vehicle_labels
                            FROM livre_driver_vehicles
                           WHERE driver_user_id = a.user_id
                      ) v ON TRUE
                     WHERE a.active = TRUE
                       AND {driver_filter}
                     ORDER BY u.name NULLS LAST, a.user_id
                     LIMIT 10
                    """,
                    params,
                )
                rows = cur.fetchall()
            else:
                rows = []
        if not rows:
            return (
                "Consulta de choferes: no se encontró un conductor coincidente en los registros operativos propios de Livre Cloud. "
                "No consultes ni menciones proveedores históricos; pedí nombre completo, teléfono o ID de Livre si hace falta."
            )
        lines = ["Consulta de choferes: fuente autoritativa = registros operativos propios de Livre Cloud."]
        for row in rows:
            vehicles = ", ".join(row["vehicle_labels"] or []) or "sin vehículo informado"
            lines.append(
                f"Chofer: {row['name'] or row['username'] or 'sin nombre'}; "
                f"ID Livre: {row['id']}; email: {row['email'] or 'no informado'}; "
                f"estado operativo: {row['operational_status'] or 'no informado'}; "
                f"vehículo: {vehicles}; última ubicación: {row['location_updated_at'] or 'no informada'}"
            )
        return "\n".join(lines)
    except Exception as exc:
        _log.warning("No se pudo consultar choferes locales: %s", exc)
        return (
            "Consulta de choferes: la fuente local de Livre Cloud no está disponible en este momento. "
            "No uses proveedores históricos ni inventes datos; informá que la consulta no pudo completarse."
        )


def _build_system_prompt(user_id: str = None, query: str = "") -> str:
    _log.info(f"[MEMORY DEBUG] BUILD START memory_user={user_id or MEMORY_USER_ID} QUERY={query!r}")

    sources = get_livre_sources()
    base_context = compile_base_context(sources)
    style_context = compile_style_context(sources)

    latest_trip_query = _is_latest_trip_query(query)
    local_data_query = is_local_data_query(query)
    semantic_memory = ""
    local_data_context = get_local_data_context(query) if local_data_query else ""
    if query and query.strip() and not latest_trip_query and not local_data_query:
        semantic_memory = _search_memory(user_id, query)
    elif latest_trip_query:
        _log.info("[MEMORY DEBUG] SEARCH SKIPPED: consulta operacional de último viaje")
    elif local_data_query:
        _log.info("[MEMORY DEBUG] SEARCH SKIPPED: consulta de datos locales de Livre")
    else:
        _log.info("[MEMORY DEBUG] SEARCH SKIPPED: query vacío")

    # Para una consulta concreta, la memoria semántica ya es el contexto
    # relevante. No adjuntar toda la memoria histórica (puede superar 27 MB).
    static_memory = ""
    if not semantic_memory and not latest_trip_query and not local_data_query:
        static_memory = _get_all_memory(user_id)
    _log.info(f"[MEMORY DEBUG] static_memory_chars={len(static_memory)}")

    _log.info(f"[MEMORY DEBUG] FINAL MEMORY CHARS={len(static_memory) + len(semantic_memory) + len(local_data_context)}")
    print(
        f">>> [MEMORY DEBUG] static={len(static_memory)}c semantic={len(semantic_memory)}c local_data={len(local_data_context)}c",
        flush=True,
    )

    parts = [f"Fecha y hora actual: {base_context['fecha_actual']}"]

    if local_data_context:
        parts.append(local_data_context)

    if static_memory:
        parts.append(f"Memoria del usuario:\n{static_memory}")

    if semantic_memory:
        parts.append(
            "Información relevante recuperada de la memoria "
            f"(búsqueda semántica):\n{semantic_memory}"
        )

    operational_trip = _get_last_operational_trip(user_id) if latest_trip_query else None
    if latest_trip_query and operational_trip:
        parts.append(
            "FUENTE OPERACIONAL AUTORITATIVA (livi_trips, relación explícita con el panel): "
            f"Último viaje registrado: trip_id={operational_trip['id']}, "
            f"Origen: {operational_trip['origen']}, "
            f"Destino: {operational_trip['destino']}, "
            f"WhatsApp solicitante: {operational_trip['whatsapp_user'] or 'no informado'}. "
            "Para esta consulta usa exclusivamente estos datos; no uses viajes de la memoria."
        )
    elif latest_trip_query:
        parts.append(
            "No hay viajes asociados al usuario autenticado en livi_trips. "
            "Informa que no hay viajes asociados y no inventes ni uses viajes de otros usuarios."
        )

    if not static_memory and not semantic_memory and not local_data_context and not latest_trip_query:
        parts.append(
            "IMPORTANTE: No tienes información personal del usuario en memoria. "
            "No inventes datos. Responde solo con lo que sabes."
        )

    parts.append(f"Estilo:\n{style_context['sources']['style']}")
    return "\n\n".join(parts)


def _bounded_chat_messages(messages) -> list:
    """Evita reenviar historial gigante aunque el cliente mande datos viejos."""
    selected = list(messages or [])[-20:]
    bounded = []
    total = 0
    for message in reversed(selected):
        content = str(message.content or "")[:4000]
        if total + len(content) > 24000:
            content = content[:max(0, 24000 - total)]
        if not content and total >= 24000:
            break
        bounded.append({"role": message.role, "content": content})
        total += len(content)
        if total >= 24000:
            break
    return list(reversed(bounded))


def _is_quota_error(e: Exception) -> bool:
    msg = str(e)
    return "429" in msg or "503" in msg or "fallaron" in msg


def _get_last_operational_trip(user_id: str | None = None) -> dict | None:
    """Devuelve el último viaje general; user_id solo protege la ruta."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT t.id, t.origen, t.destino, t.whatsapp_user, t.created_at
            FROM livi_trips AS t
            ORDER BY t.created_at DESC
            LIMIT 1;""")
        return cur.fetchone()



def _get_fallback_provider(provider_name: str):
    if provider_name != "groq":
        from app.llm.groq import GroqProvider
        return GroqProvider()
    return None


# ── Chats CRUD ────────────────────────────────────────────────────────────────

@router.get("/list")
def list_chats(user: dict = Depends(require_auth)):
    """Devuelve todos los chats del usuario ordenados por actividad."""
    return repo.list_chats(user["id"])


@router.post("/new")
def new_chat(user: dict = Depends(require_auth)):
    """Crea un chat vacío y devuelve su ID."""
    chat = repo.create_chat(user["id"])
    return chat


@router.get("/{chat_id}/messages")
def get_messages(chat_id: str, user: dict = Depends(require_auth)):
    """Devuelve el historial de mensajes de un chat."""
    chat = repo.get_chat(chat_id, user["id"])
    if not chat:
        raise HTTPException(status_code=404, detail="Chat no encontrado")
    messages = repo.get_messages(chat_id, user["id"])
    return {"chat_id": chat_id, "title": chat["title"], "messages": messages}


@router.patch("/{chat_id}/title")
def update_title(chat_id: str, body: dict, user: dict = Depends(require_auth)):
    """Actualiza el título del chat."""
    title = body.get("title", "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="El título no puede estar vacío")
    repo.update_chat_title(chat_id, user["id"], title)
    return {"ok": True}


@router.delete("/all")
def delete_all_chats(user: dict = Depends(require_auth)):
    with get_cursor() as cur:
        cur.execute("""
            DELETE FROM memory_rows WHERE document_id IN (
                SELECT id FROM memory_documents WHERE user_id = %s AND chat_id IS NOT NULL
            )
        """, (user["id"],))
        cur.execute("DELETE FROM memory_documents WHERE user_id = %s AND chat_id IS NOT NULL", (user["id"],))
    deleted = repo.delete_all_chats(user["id"])
    return {"ok": True, "deleted": deleted}


@router.delete("/{chat_id}")
def delete_chat(chat_id: str, user: dict = Depends(require_auth)):
    """Elimina un chat, todos sus mensajes y sus documentos de memoria."""
    with get_cursor() as cur:
        cur.execute("""
            DELETE FROM memory_rows WHERE document_id IN (
                SELECT id FROM memory_documents WHERE user_id = %s AND chat_id = %s
            )
        """, [user["id"], chat_id])
        cur.execute(
            "DELETE FROM memory_documents WHERE user_id = %s AND chat_id = %s",
            [user["id"], chat_id]
        )
    repo.delete_chat(chat_id, user["id"])
    return {"ok": True}


# ── Chat (enviar mensaje) ─────────────────────────────────────────────────────

@router.post("")
def chat(body: ChatRequest, user: dict = Depends(require_auth)):
    try:
        chat_id = body.chat_id
        if not chat_id:
            new = repo.create_chat(user["id"])
            chat_id = new["chat_id"]

        bounded_messages = _bounded_chat_messages(body.messages)
        last_user_msg = body.messages[-1] if body.messages else None
        if last_user_msg and last_user_msg.role == "user":
            repo.save_message(chat_id, "user", last_user_msg.content)
            save_message_to_memory(user["id"], "user", last_user_msg.content)

            chat = repo.get_chat(chat_id, user["id"])
            if chat and chat["title"] == "Nueva conversación":
                auto_title = last_user_msg.content[:50].strip()
                repo.update_title(chat_id, user["id"], auto_title)

        query = last_user_msg.content if last_user_msg else ""
        system_prompt = _build_system_prompt(user_id=user["id"], query=query)
        messages = [{"role": "system", "content": system_prompt}] + bounded_messages
        llm = get_llm_provider(body.provider)

        try:
            reply = llm.generate(messages)
        except RuntimeError as e:
            if _is_quota_error(e):
                fallback = _get_fallback_provider(llm.__class__.__name__.lower().replace("provider", ""))
                if fallback:
                    reply = fallback.generate(messages)
                else:
                    raise
            else:
                raise

        repo.save_message(chat_id, "assistant", reply)
        save_message_to_memory(user["id"], "assistant", reply)

        return {"reply": reply, "chat_id": chat_id}

    except NotImplementedError as e:
        raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Proveedor no disponible")
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en /chat")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")


@router.post("/stream")
def chat_stream(body: ChatRequest, user: dict = Depends(require_auth)):
    try:
        chat_id = body.chat_id

        if not chat_id:
            new = repo.create_chat(user["id"])
            chat_id = new["chat_id"]

        bounded_messages = _bounded_chat_messages(body.messages)
        last_user_msg = body.messages[-1] if body.messages else None
        if last_user_msg and last_user_msg.role == "user":
            repo.save_message(chat_id, "user", last_user_msg.content)
            save_message_to_memory(user["id"], "user", last_user_msg.content)

            chat = repo.get_chat(chat_id, user["id"])
            if chat and chat["title"] == "Nueva conversación":
                auto_title = last_user_msg.content[:50].strip()
                repo.update_chat_title(chat_id, user["id"], auto_title)

        query = last_user_msg.content if last_user_msg else ""
        system_prompt = _build_system_prompt(user_id=user["id"], query=query)
        messages = [{"role": "system", "content": system_prompt}] + bounded_messages
        llm = get_llm_provider()

        full_reply = []

        def event_stream():
            try:
                for chunk in llm.generate_stream(messages):
                    full_reply.append(chunk)
                    escaped = chunk.replace("\n", "\\n")
                    yield f"data: {escaped}\n\n"
            except RuntimeError as e:
                if _is_quota_error(e):
                    try:
                        from app.llm.groq import GroqProvider
                        fallback = GroqProvider()
                        for chunk in fallback.generate_stream(messages):
                            full_reply.append(chunk)
                            escaped = chunk.replace("\n", "\\n")
                            yield f"data: {escaped}\n\n"
                    except Exception as fe:
                        yield f"data: [ERROR] {str(fe)}\n\n"
                else:
                    yield f"data: [ERROR] {str(e)}\n\n"
            except Exception as e:
                yield f"data: [ERROR] {str(e)}\n\n"
            finally:
                if full_reply:
                    complete = "".join(full_reply)
                    repo.save_message(chat_id, "assistant", complete)
                    save_message_to_memory(user["id"], "assistant", complete)
                yield f"data: [CHAT_ID] {chat_id}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en /chat/stream")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")


# ── Debug ───────────────────────────────────────────────────────────────────

@router.get("/debug/memory")
def debug_memory(user: dict = Depends(require_auth)):
    """Muestra cuánto texto de memoria se está mandando al LLM."""
    test_query = "test"
    memory_text = _get_all_memory(user["id"])
    system_prompt = _build_system_prompt(user_id=user["id"], query=test_query)
    return {
        "memory_chars": len(memory_text),
        "memory_preview": memory_text[:300] if memory_text else "(vacío)",
        "total_prompt_chars": len(system_prompt),
    }


# ── Voz ──────────────────────────────────────────────────────────────────────────

@router.post("/synthesize")
def synthesize(body: SynthesizeRequest, user: dict = Depends(require_auth)):
    try:
        voice = get_voice_provider()
        audio = voice.synthesize(body.text, voice_id=body.voice_id)
        return Response(content=audio, media_type="audio/mpeg")
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Servicio de voz no disponible temporalmente")
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en synthesize")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")


@router.post("/voice")
async def voice_chat(
    audio: UploadFile = File(...),
    chat_id: str = Form(None),
    user: dict = Depends(require_auth),
):
    """Recibe audio → transcribe → responde → devuelve audio."""
    try:
        from app.llm.groq import GroqProvider
        groq = GroqProvider()

        # 1. Transcribir voz a texto
        audio_bytes = await audio.read()
        transcript = groq.transcribe(audio_bytes, filename=audio.filename or "audio.webm")
        if not transcript:
            raise HTTPException(status_code=400, detail="No se pudo transcribir el audio")

        # 2. Crear chat si no viene chat_id
        if not chat_id:
            new = repo.create_chat(user["id"])
            chat_id = new["chat_id"]

        # 3. Guardar mensaje del usuario
        repo.save_message(chat_id, "user", transcript)
        save_message_to_memory(user["id"], "user", transcript)

        # 4. Traer historial del chat
        history = repo.get_messages(chat_id, user["id"])

        # 5. Generar respuesta con el proveedor normal (Gemini/Grok)
        system_prompt = _build_system_prompt(user_id=user["id"], query=transcript)
        llm = get_llm_provider()
        messages = [{"role": "system", "content": system_prompt}]
        messages += [{"role": m["role"], "content": m["content"]} for m in history]
        reply = llm.generate(messages)

        # 6. Guardar respuesta
        repo.save_message(chat_id, "assistant", reply)
        save_message_to_memory(user["id"], "assistant", reply)

        # 6. Devolver solo texto (el navegador reproduce el audio)
        from fastapi.responses import JSONResponse
        return JSONResponse(content={
            "transcript": transcript,
            "reply": reply,
            "chat_id": chat_id,
        })
    except HTTPException:
        raise
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en /chat/voice")
        raise HTTPException(status_code=500, detail="Error en chat de voz")

def synthesize_stream(body: SynthesizeRequest, user: dict = Depends(require_auth)):
    try:
        voice = get_voice_provider()

        def audio_chunks():
            try:
                for chunk in voice.synthesize_stream(body.text, voice_id=body.voice_id):
                    yield chunk
            except Exception as e:
                print(f"Error en stream de audio: {e}")

        return StreamingResponse(
            audio_chunks(),
            media_type="audio/mpeg",
            headers={"Cache-Control": "no-cache"},
        )
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Servicio de voz no disponible temporalmente")
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Error en synthesize")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error interno del servidor")
