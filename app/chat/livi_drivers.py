"""Livi del centro de control con los choferes: leer sus avisos, escribirles y asignarles viajes."""
from fastapi import HTTPException

from app.core.database import get_cursor
from app.core.names import display_name

DRIVER_TOOL_SPECS = [
    {
        "name": "mensajes_choferes",
        "description": "Avisos y mensajes entre los choferes y la central: quién escribió, qué dijo y cuándo. Solo lee.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "chofer": {"type": "STRING", "description": "Nombre del chofer, para ver solo su conversación. Opcional."},
                "sin_leer": {"type": "BOOLEAN", "description": "true para ver solo lo que la central todavía no leyó. Opcional."},
            },
        },
    },
    {
        "name": "proponer_mensaje_chofer",
        "description": "Prepara un mensaje de la central para un chofer: le llega a la app con sonido y puede contestar. No se envía hasta que el operador responda 'confirmar'.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "chofer": {"type": "STRING", "description": "Nombre y/o apellido del chofer"},
                "mensaje": {"type": "STRING", "description": "Texto para el chofer, tal como lo dictó el operador"},
            },
            "required": ["chofer", "mensaje"],
        },
    },
]


def _one_driver(cur, name: str) -> tuple[dict | None, str]:
    from app.chat.livi_admin_actions import _find
    rows = _find(cur, "chofer", name)
    if not rows:
        return None, f"No encontré ningún chofer con '{name}'."
    if len(rows) > 1:
        return None, "Hay más de un chofer que coincide (" + ", ".join(str(r["label"]).strip() for r in rows) + "). Decime cuál."
    return {"id": str(rows[0]["id"]), "name": display_name(rows[0]["label"]) or "el chofer"}, ""


def driver_messages(name: str = "", unread_only: bool = False) -> str:
    from app.chat.admin_lookup import _hora
    where, params = ["TRUE"], []
    with get_cursor() as cur:
        if name.strip():
            driver, problem = _one_driver(cur, name)
            if not driver:
                return problem
            where.append("m.driver_user_id = %s")
            params.append(driver["id"])
        if unread_only:
            where.append("m.sender_role = 'driver' AND m.read_at IS NULL")
        cur.execute(f"""SELECT u.name, m.sender_role, m.body, m.urgent, m.created_at, m.read_at
                          FROM livre_central_messages m JOIN livre_users u ON u.id = m.driver_user_id
                         WHERE {' AND '.join(where)} ORDER BY m.id DESC LIMIT 20""", params)
        rows = cur.fetchall()
    if not rows:
        return "No hay mensajes de choferes sin leer." if unread_only else "No hay mensajes con los choferes."
    lines = []
    for row in reversed(rows):
        who = display_name(row["name"]) or "Chofer"
        author = f"{who} a la central" if row["sender_role"] == "driver" else f"La central a {who}"
        flags = " (urgente)" if row["urgent"] else ""
        flags += " (sin leer)" if row["sender_role"] == "driver" and row["read_at"] is None else ""
        lines.append(f"{_hora(row['created_at'])} {author}{flags}: {row['body']}")
    return "\n".join(lines)


def propose_driver_message(args: dict) -> tuple[str, dict | None]:
    text = " ".join(str(args.get("mensaje") or "").split())[:1000]
    if not text:
        return "Decime qué le querés decir al chofer.", None
    with get_cursor() as cur:
        driver, problem = _one_driver(cur, str(args.get("chofer") or ""))
    if not driver:
        return problem, None
    return (f"Propuesta lista, todavía sin enviar: mensaje para {driver['name']}: \"{text}\". "
            "Pedile al operador que responda 'confirmar' para enviarlo."), {"kind": "driver_message", **driver, "message": text}


def execute_driver_message(pending: dict, operator_id: str) -> str:
    from app.mobility.central_chat import CentralMessage, add_message
    with get_cursor() as cur:
        add_message(cur, pending["id"], "central", str(operator_id), CentralMessage(body=pending["message"], via_livi=True))
    return f"Mensaje enviado a {pending['name']}. Le aparece en la app."


def propose_assign(args: dict) -> tuple[str, dict | None]:
    try:
        trip_id = int(args.get("viaje_id"))
    except (TypeError, ValueError):
        return "Decime el número de viaje.", None
    with get_cursor() as cur:
        driver, problem = _one_driver(cur, str(args.get("chofer") or ""))
        if not driver:
            return problem, None
        cur.execute("SELECT origen, destino, status, assigned_driver_user_id FROM livi_trips WHERE id = %s", (trip_id,))
        trip = cur.fetchone()
    if not trip:
        return f"No existe el viaje {trip_id}.", None
    if trip["assigned_driver_user_id"] or trip["status"] not in ("searching", "pending"):
        return f"El viaje {trip_id} ya no está buscando chofer.", None
    return (f"Propuesta lista, todavía sin asignar: viaje {trip_id} ({trip['origen']} → {trip['destino']}) para {driver['name']}. "
            "Pedile al operador que responda 'confirmar'."), {"kind": "assign", **driver, "trip_id": trip_id}


def execute_assign(pending: dict, operator_id: str) -> str:
    from app.crm.router import assign_trip_to_driver
    try:
        with get_cursor() as cur:
            # El permiso ya se comprobó al entrar al chat: es la misma persona de la central.
            assign_trip_to_driver(pending["trip_id"], {"driver_user_id": pending["id"]}, {"id": str(operator_id), "roles": ["crm"]}, cur)
    except HTTPException as exc:
        return f"No pude asignar el viaje {pending['trip_id']}: {exc.detail}."
    return f"Viaje {pending['trip_id']} asignado a {pending['name']}."
