import uuid
from datetime import datetime, timezone
from typing import Optional
import psycopg2
import psycopg2.extras
from app.core.config import DATABASE_URL
from app.core.encryption import encrypt, decrypt


def _conn():
    return psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    """Crea las tablas si no existen. Llamar al startup."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS chats (
                    chat_id   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    user_id   TEXT NOT NULL,
                    title     TEXT NOT NULL DEFAULT 'Nueva conversación',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                CREATE INDEX IF NOT EXISTS idx_chats_user_id ON chats(user_id);

                CREATE TABLE IF NOT EXISTS chat_messages (
                    id         BIGSERIAL PRIMARY KEY,
                    chat_id    UUID NOT NULL REFERENCES chats(chat_id) ON DELETE CASCADE,
                    role       TEXT NOT NULL,
                    content    TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON chat_messages(chat_id);

                CREATE TABLE IF NOT EXISTS chat_operational_context (
                    chat_id UUID PRIMARY KEY REFERENCES chats(chat_id) ON DELETE CASCADE,
                    entity_type TEXT,
                    entity_name TEXT,
                    passenger_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                    driver_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                    trip_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                    last_query_type TEXT,
                    intent TEXT,
                    conversation_step TEXT,
                    origin TEXT,
                    destination TEXT,
                    passenger TEXT,
                    whatsapp_user TEXT,
                    fare NUMERIC(12,2),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                ALTER TABLE chat_operational_context ADD COLUMN IF NOT EXISTS intent TEXT;
                ALTER TABLE chat_operational_context ADD COLUMN IF NOT EXISTS conversation_step TEXT;
                ALTER TABLE chat_operational_context ADD COLUMN IF NOT EXISTS origin TEXT;
                ALTER TABLE chat_operational_context ADD COLUMN IF NOT EXISTS destination TEXT;
                ALTER TABLE chat_operational_context ADD COLUMN IF NOT EXISTS passenger TEXT;
                ALTER TABLE chat_operational_context ADD COLUMN IF NOT EXISTS whatsapp_user TEXT;
                ALTER TABLE chat_operational_context ADD COLUMN IF NOT EXISTS fare NUMERIC(12,2);
                ALTER TABLE chat_operational_context ADD COLUMN IF NOT EXISTS pending_action TEXT;
            """)
        conn.commit()


# ── Chats ────────────────────────────────────────────────────────────────────

def create_chat(user_id: str, title: str = "Nueva conversación") -> dict:
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO chats (user_id, title)
                VALUES (%s, %s)
                RETURNING chat_id, title, created_at, updated_at
                """,
                (user_id, title),
            )
            row = dict(cur.fetchone())
        conn.commit()
    row["chat_id"] = str(row["chat_id"])
    return row


def list_chats(user_id: str) -> list[dict]:
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT chat_id, title, created_at, updated_at
                FROM chats
                WHERE user_id = %s
                ORDER BY updated_at DESC
                """,
                (user_id,),
            )
            rows = cur.fetchall()
    return [dict(r) | {"chat_id": str(r["chat_id"])} for r in rows]


def get_chat(chat_id: str, user_id: str) -> Optional[dict]:
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT chat_id, title, created_at, updated_at FROM chats WHERE chat_id = %s AND user_id = %s",
                (chat_id, user_id),
            )
            row = cur.fetchone()
    if not row:
        return None
    return dict(row) | {"chat_id": str(row["chat_id"])}


def update_chat_title(chat_id: str, user_id: str, title: str):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE chats SET title = %s, updated_at = NOW() WHERE chat_id = %s AND user_id = %s",
                (title, chat_id, user_id),
            )
        conn.commit()


def delete_chat(chat_id: str, user_id: str):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM chats WHERE chat_id = %s AND user_id = %s",
                (chat_id, user_id),
            )
        conn.commit()


def delete_all_chats(user_id: str) -> int:
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT chat_id FROM chats WHERE user_id = %s", (user_id,))
            count = cur.rowcount
            cur.execute("DELETE FROM chats WHERE user_id = %s", (user_id,))
        conn.commit()
    return count


def save_operational_context(chat_id: str, context: dict):
    """Persiste entidad y estado conversacional para continuar un flujo."""
    import json
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO chat_operational_context
                    (chat_id, entity_type, entity_name, passenger_ids, driver_ids, trip_ids,
                     last_query_type, intent, conversation_step, origin, destination, passenger,
                     whatsapp_user, fare, pending_action)
                VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (chat_id) DO UPDATE SET
                    entity_type = COALESCE(EXCLUDED.entity_type, chat_operational_context.entity_type),
                    entity_name = COALESCE(EXCLUDED.entity_name, chat_operational_context.entity_name),
                    passenger_ids = EXCLUDED.passenger_ids,
                    driver_ids = EXCLUDED.driver_ids,
                    trip_ids = EXCLUDED.trip_ids,
                    last_query_type = EXCLUDED.last_query_type,
                    intent = COALESCE(EXCLUDED.intent, chat_operational_context.intent),
                    conversation_step = COALESCE(EXCLUDED.conversation_step, chat_operational_context.conversation_step),
                    origin = COALESCE(EXCLUDED.origin, chat_operational_context.origin),
                    destination = COALESCE(EXCLUDED.destination, chat_operational_context.destination),
                    passenger = COALESCE(EXCLUDED.passenger, chat_operational_context.passenger),
                    whatsapp_user = COALESCE(EXCLUDED.whatsapp_user, chat_operational_context.whatsapp_user),
                    fare = COALESCE(EXCLUDED.fare, chat_operational_context.fare),
                    pending_action = COALESCE(EXCLUDED.pending_action, chat_operational_context.pending_action),
                    updated_at = NOW()
                """,
                (chat_id, context.get("entity_type"), context.get("entity_name"),
                 json.dumps(context.get("passenger_ids", [])), json.dumps(context.get("driver_ids", [])),
                 json.dumps(context.get("trip_ids", [])), context.get("last_query_type"),
                 context.get("intent"), context.get("conversation_step"), context.get("origin"),
                 context.get("destination"), context.get("passenger"), context.get("whatsapp_user"),
                 context.get("fare"), context.get("pending_action")),
            )
        conn.commit()


def get_operational_context(chat_id: str) -> dict | None:
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM chat_operational_context WHERE chat_id = %s", (chat_id,))
            row = cur.fetchone()
    return dict(row) if row else None



def save_message(chat_id: str, role: str, content: str):
    encrypted = encrypt(content)
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chat_messages (chat_id, role, content) VALUES (%s, %s, %s)",
                (chat_id, role, encrypted),
            )
            # Actualizar updated_at del chat
            cur.execute(
                "UPDATE chats SET updated_at = NOW() WHERE chat_id = %s",
                (chat_id,),
            )
        conn.commit()


def get_messages(chat_id: str, user_id: str) -> list[dict]:
    # Verificar que el chat pertenece al usuario
    if not get_chat(chat_id, user_id):
        return []
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT role, content FROM chat_messages WHERE chat_id = %s ORDER BY id ASC",
                (chat_id,),
            )
            rows = cur.fetchall()

    messages = []
    for r in rows:
        try:
            content = decrypt(r["content"])
        except Exception:
            # Mensaje viejo sin cifrar o clave distinta — lo saltea
            continue
        messages.append({"role": r["role"], "content": content})
    return messages


def count_user_messages(user_id: str) -> int:
    """Cuenta los mensajes enviados por el usuario (role=user) en las últimas 24hs."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT COUNT(*) as total
                FROM chat_messages cm
                JOIN chats c ON c.chat_id = cm.chat_id
                WHERE c.user_id = %s AND cm.role = 'user'
                AND cm.created_at >= NOW() - INTERVAL '24 hours'
            """, (user_id,))
            row = cur.fetchone()
    return row["total"] if row else 0
