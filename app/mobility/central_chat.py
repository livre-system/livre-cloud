"""Chat entre cada chofer y la central.

Una sola conversación por chofer, con o sin viaje. Escriben los dos (a mano o por medio de Livi)
y cada lado marca como leído lo que recibió. El chat con el pasajero es otro: vive en
livre_trip_messages y pertenece a un viaje.
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from app.core.database import get_cursor_dep
from app.core.jwt import require_driver
from app.core.names import display_name
from app.crm.router import _require_crm_operator

router = APIRouter(prefix="/mobility", tags=["central"])

_COLUMNS = "id, sender_role, body, urgent, via_livi, created_at, read_at"
HISTORY = 100


class CentralMessage(BaseModel):
    body: str = Field(min_length=1, max_length=1000)
    urgent: bool = False
    via_livi: bool = False
    client_message_id: str | None = Field(default=None, min_length=8, max_length=100)

    @field_validator("body")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("El mensaje no puede estar vacío")
        return value.strip()


class ReadUpTo(BaseModel):
    up_to: int = Field(ge=0)


def add_message(cur, driver_id: str, role: str, sender_id: str, message: CentralMessage) -> dict:
    """Guarda el mensaje. Repetir el envío (mala señal) devuelve el que ya estaba."""
    cur.execute(
        f"""INSERT INTO livre_central_messages
               (driver_user_id, sender_role, sender_id, body, urgent, via_livi, client_message_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING RETURNING {_COLUMNS}""",
        (driver_id, role, sender_id, message.body, message.urgent and role == "driver", message.via_livi, message.client_message_id),
    )
    row = cur.fetchone()
    if not row and message.client_message_id:
        cur.execute(f"SELECT {_COLUMNS} FROM livre_central_messages WHERE driver_user_id = %s AND client_message_id = %s",
                    (driver_id, message.client_message_id))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=409, detail="No se pudo registrar el mensaje")
    return dict(row)


def history(cur, driver_id: str, after: int = 0) -> list[dict]:
    cur.execute(f"""SELECT * FROM (SELECT {_COLUMNS} FROM livre_central_messages WHERE driver_user_id = %s AND id > %s
                    ORDER BY id DESC LIMIT %s) m ORDER BY id""", (driver_id, after, HISTORY))
    return [dict(row) for row in cur.fetchall()]


def mark_read(cur, driver_id: str, written_by: str, up_to: int) -> None:
    """Marca hasta el último mensaje que se vio: uno que entró recién sigue sin leer."""
    cur.execute("""UPDATE livre_central_messages SET read_at = now()
                   WHERE driver_user_id = %s AND sender_role = %s AND id <= %s AND read_at IS NULL""",
                (driver_id, written_by, up_to))


# ── Chofer ────────────────────────────────────────────────────────────────────

@router.get("/driver/central/messages")
def driver_messages(after: int = Query(default=0, ge=0), cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    return history(cur, user["id"], after)


@router.post("/driver/central/messages", status_code=201)
def driver_send(message: CentralMessage, cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    return add_message(cur, user["id"], "driver", user["id"], message)


@router.post("/driver/central/read")
def driver_read(payload: ReadUpTo, cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    mark_read(cur, user["id"], "central", payload.up_to)
    return {"ok": True}


# ── Central ───────────────────────────────────────────────────────────────────

@router.get("/central/inbox")
def inbox(after: int = Query(default=0, ge=0), cur=Depends(get_cursor_dep), user: dict = Depends(_require_crm_operator)):
    """Consulta liviana y constante del panel: cuántos hay sin leer y los que llegaron después de `after`."""
    cur.execute("""SELECT COALESCE(MAX(id), 0) AS last_id,
                          COUNT(*) FILTER (WHERE sender_role = 'driver' AND read_at IS NULL) AS unread
                     FROM livre_central_messages""")
    totals = cur.fetchone()
    cur.execute("""SELECT m.id, m.driver_user_id, u.name AS driver_name, m.body, m.urgent, m.via_livi, m.created_at
                     FROM livre_central_messages m JOIN livre_users u ON u.id = m.driver_user_id
                    WHERE m.id > %s AND m.sender_role = 'driver' AND m.read_at IS NULL
                    ORDER BY m.id DESC LIMIT 20""", (after,))
    fresh = [{**row, "driver_name": display_name(row["driver_name"]) or "Chofer"} for row in reversed(cur.fetchall())]
    return {"last_id": totals["last_id"], "unread": totals["unread"], "messages": fresh}


@router.get("/central/threads")
def threads(cur=Depends(get_cursor_dep), user: dict = Depends(_require_crm_operator)):
    """Todos los choferes activos; primero los que tienen conversación, de la más nueva a la más vieja."""
    cur.execute(
        """SELECT a.user_id AS driver_user_id, u.name AS driver_name, a.operational_status,
                  dp.phone_number AS phone, v.plate, l.body AS last_body, l.sender_role AS last_sender,
                  l.created_at AS last_at, COALESCE(n.unread, 0) AS unread, COALESCE(n.urgent, FALSE) AS urgent
             FROM livre_driver_accounts a
             JOIN livre_users u ON u.id = a.user_id
             LEFT JOIN livre_crm_driver_profiles dp ON dp.driver_user_id = a.user_id
             LEFT JOIN LATERAL (SELECT vehicle_label AS plate FROM livre_driver_vehicles
                                 WHERE driver_user_id = a.user_id ORDER BY is_primary DESC NULLS LAST LIMIT 1) v ON TRUE
             LEFT JOIN LATERAL (SELECT id, body, sender_role, created_at FROM livre_central_messages
                                 WHERE driver_user_id = a.user_id ORDER BY id DESC LIMIT 1) l ON TRUE
             LEFT JOIN LATERAL (SELECT COUNT(*) AS unread, BOOL_OR(urgent) AS urgent FROM livre_central_messages
                                 WHERE driver_user_id = a.user_id AND sender_role = 'driver' AND read_at IS NULL) n ON TRUE
            WHERE a.active = TRUE OR l.id IS NOT NULL
            ORDER BY l.id DESC NULLS LAST, u.name""")
    return [{**row, "driver_name": display_name(row["driver_name"]) or "Chofer"} for row in cur.fetchall()]


def _driver_or_404(cur, driver_id: str) -> None:
    cur.execute("SELECT 1 FROM livre_driver_accounts WHERE user_id = %s", (driver_id,))
    if not cur.fetchone():
        raise HTTPException(status_code=404, detail="No existe ese chofer")


@router.get("/central/threads/{driver_id}/messages")
def thread_messages(driver_id: str, cur=Depends(get_cursor_dep), user: dict = Depends(_require_crm_operator)):
    _driver_or_404(cur, driver_id)
    return history(cur, driver_id)


@router.post("/central/threads/{driver_id}/messages", status_code=201)
def central_send(driver_id: str, message: CentralMessage, cur=Depends(get_cursor_dep), user: dict = Depends(_require_crm_operator)):
    _driver_or_404(cur, driver_id)
    return add_message(cur, driver_id, "central", user["id"], message)


@router.post("/central/threads/{driver_id}/read")
def central_read(driver_id: str, payload: ReadUpTo, cur=Depends(get_cursor_dep), user: dict = Depends(_require_crm_operator)):
    mark_read(cur, driver_id, "driver", payload.up_to)
    return {"ok": True}
