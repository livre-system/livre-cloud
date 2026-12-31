"""Acciones de Livi en el dashboard: editar choferes, vehículos, propietarios y clientes, y mandar WhatsApp.

Todo se prepara primero (propuesta) y se aplica recién cuando el operador responde "confirmar".
"""
from __future__ import annotations

import logging
import os
import re

import httpx

from app.chat.admin_lookup import _ai, _words
from app.chat.livi_drivers import propose_assign, propose_driver_message
from app.core.database import get_cursor

log = logging.getLogger(__name__)

# tipo -> campo dicho por el operador -> (tabla, columna, clase de valor)
_FIELDS: dict[str, dict[str, tuple[str, str, str]]] = {
    "chofer": {
        "nombre": ("livre_users", "name", "text"),
        "telefono": ("livre_crm_driver_profiles", "phone_number", "phone"),
        "dni": ("livre_crm_driver_profiles", "dni", "int"),
        "ciudad": ("livre_crm_driver_profiles", "city", "text"),
        "calle": ("livre_crm_driver_profiles", "street_name", "text"),
        "altura": ("livre_crm_driver_profiles", "street_number", "text"),
        "porcentaje": ("livre_crm_driver_profiles", "travel_percentage", "number"),
        "activo": ("livre_driver_accounts", "active", "bool"),
    },
    "vehiculo": {
        "patente": ("livre_crm_vehicles", "plate", "plate"),
        "marca": ("livre_crm_vehicles", "brand", "text"),
        "modelo": ("livre_crm_vehicles", "model", "text"),
        "año": ("livre_crm_vehicles", "year", "int"),
        "color": ("livre_crm_vehicles", "color", "text"),
        "tipo": ("livre_crm_vehicles", "vehicle_type", "text"),
    },
    "propietario": {
        "nombre": ("livre_crm_vehicle_owners", "first_name", "text"),
        "apellido": ("livre_crm_vehicle_owners", "last_name", "text"),
        "telefono": ("livre_crm_vehicle_owners", "phone", "phone"),
        "email": ("livre_crm_vehicle_owners", "email", "email"),
        "cuit": ("livre_crm_vehicle_owners", "identification", "text"),
        "ciudad": ("livre_crm_vehicle_owners", "city", "text"),
        "provincia": ("livre_crm_vehicle_owners", "province", "text"),
        "calle": ("livre_crm_vehicle_owners", "street", "text"),
        "altura": ("livre_crm_vehicle_owners", "street_number", "text"),
        "notas": ("livre_crm_vehicle_owners", "notes", "text"),
    },
    "cliente": {
        "nombre": ("livre_crm_passengers", "first_name", "text"),
        "apellido": ("livre_crm_passengers", "last_name", "text"),
        "telefono": ("livre_crm_passengers", "phone", "phone"),
        "email": ("livre_crm_passengers", "email", "email"),
    },
}

_TYPE_ALIASES = {
    "chofer": "chofer", "choferes": "chofer", "conductor": "chofer", "conductora": "chofer",
    "vehiculo": "vehiculo", "vehículo": "vehiculo", "auto": "vehiculo", "movil": "vehiculo", "móvil": "vehiculo",
    "propietario": "propietario", "propietaria": "propietario", "dueño": "propietario", "titular": "propietario",
    "cliente": "cliente", "pasajero": "cliente", "pasajera": "cliente",
}
_FIELD_ALIASES = {
    "teléfono": "telefono", "celular": "telefono", "whatsapp": "telefono", "numero": "telefono", "número": "telefono",
    "ano": "año", "anio": "año", "nombre completo": "nombre", "mail": "email", "correo": "email",
    "direccion": "calle", "dirección": "calle", "domicilio": "calle", "numero de calle": "altura",
    "comision": "porcentaje", "comisión": "porcentaje", "porcentaje de viaje": "porcentaje",
    "estado": "activo", "habilitado": "activo",
}

EDIT_TOOL_SPECS = [
    {
        "name": "proponer_edicion",
        "description": "Prepara un cambio en la ficha de un chofer, vehículo, propietario o cliente. No cambia nada hasta que el operador responda 'confirmar'. "
                       "Campos: chofer (nombre, telefono, dni, ciudad, calle, altura, porcentaje, activo); vehiculo (patente, marca, modelo, año, color, tipo); "
                       "propietario (nombre, apellido, telefono, email, cuit, ciudad, provincia, calle, altura, notas); cliente (nombre, apellido, telefono, email).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "tipo": {"type": "STRING", "description": "chofer, vehiculo, propietario o cliente"},
                "buscar": {"type": "STRING", "description": "Nombre, apellido, patente o teléfono para encontrar la ficha"},
                "campo": {"type": "STRING", "description": "Campo a cambiar"},
                "valor": {"type": "STRING", "description": "Valor nuevo"},
            },
            "required": ["tipo", "buscar", "campo", "valor"],
        },
    },
    {
        "name": "proponer_whatsapp",
        "description": "Prepara un mensaje de WhatsApp para un chofer, propietario o cliente (por nombre) o para un número. No lo envía hasta que el operador responda 'confirmar'.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "destinatario": {"type": "STRING", "description": "Nombre del chofer, propietario o cliente, o un número de celular"},
                "mensaje": {"type": "STRING", "description": "Texto del mensaje, tal como lo dictó el operador"},
            },
            "required": ["destinatario", "mensaje"],
        },
    },
]


def _clean_value(kind: str, raw: str):
    value = str(raw or "").strip()
    if kind == "text":
        if not value:
            raise ValueError("El valor nuevo está vacío.")
        return value[:200]
    if kind == "plate":
        plate = re.sub(r"[^A-Za-z0-9]", "", value).upper()
        if not re.fullmatch(r"[A-Z]{2,3}\d{3}[A-Z]{0,2}", plate):
            raise ValueError(f"'{value}' no parece una patente.")
        return plate
    if kind == "phone":
        digits = re.sub(r"\D", "", value)
        if len(digits) < 8:
            raise ValueError(f"'{value}' no parece un teléfono.")
        return digits
    if kind == "email":
        if "@" not in value or " " in value:
            raise ValueError(f"'{value}' no parece un email.")
        return value.lower()
    if kind == "int":
        digits = re.sub(r"\D", "", value)
        if not digits:
            raise ValueError(f"'{value}' no es un número.")
        return int(digits)
    if kind == "number":
        try:
            return float(value.replace("%", "").replace(",", ".").strip())
        except ValueError as exc:
            raise ValueError(f"'{value}' no es un número.") from exc
    if kind == "bool":
        low = value.casefold()
        if re.search(r"\b(no|inactiv|desactiv|baja|deshabilit|false)", low):
            return False
        if re.search(r"\b(s[ií]|activ|alta|habilit|true)", low):
            return True
        raise ValueError("Decime si queda activo o inactivo.")
    raise ValueError("Campo no válido.")


def _find(cur, tipo: str, buscar: str) -> list[dict]:
    text = str(buscar or "").strip()
    digits = re.sub(r"\D", "", text)
    words = _words(text)
    if tipo == "vehiculo":
        plate = re.sub(r"[^A-Za-z0-9]", "", text).upper()
        cur.execute(
            "SELECT id, plate || ' ' || COALESCE(brand,'') || ' ' || COALESCE(model,'') AS label FROM livre_crm_vehicles "
            "WHERE UPPER(plate) = %s OR (%s <> '' AND " + _ai("brand || ' ' || model") + " LIKE %s) ORDER BY id LIMIT 6",
            (plate, " ".join(words), "%" + " ".join(words) + "%"),
        )
        return [dict(r) for r in cur.fetchall()]
    if tipo == "chofer":
        if len(digits) >= 6:
            cur.execute(
                "SELECT a.user_id AS id, u.name AS label FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id "
                "LEFT JOIN livre_crm_driver_profiles dp ON dp.driver_user_id = a.user_id "
                "WHERE regexp_replace(COALESCE(dp.phone_number,''), '\\D', '', 'g') LIKE %s ORDER BY u.name LIMIT 6",
                ("%" + digits[-8:],),
            )
            return [dict(r) for r in cur.fetchall()]
        if not words:
            return []
        where = " AND ".join([f"{_ai('u.name')} LIKE %s"] * len(words))
        cur.execute(
            f"SELECT a.user_id AS id, u.name AS label FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id WHERE {where} ORDER BY u.name LIMIT 6",
            [f"%{w}%" for w in words],
        )
        return [dict(r) for r in cur.fetchall()]
    table = "livre_crm_vehicle_owners" if tipo == "propietario" else "livre_crm_passengers"
    if len(digits) >= 6:
        cur.execute(
            f"SELECT id, first_name || ' ' || last_name AS label FROM {table} WHERE regexp_replace(COALESCE(phone,''), '\\D', '', 'g') LIKE %s ORDER BY id LIMIT 6",
            ("%" + digits[-8:],),
        )
        return [dict(r) for r in cur.fetchall()]
    if not words:
        return []
    full = _ai("first_name || ' ' || last_name")
    where = " AND ".join([f"{full} LIKE %s"] * len(words))
    cur.execute(f"SELECT id, first_name || ' ' || last_name AS label FROM {table} WHERE {where} ORDER BY id LIMIT 6", [f"%{w}%" for w in words])
    return [dict(r) for r in cur.fetchall()]


def propose_edit(args: dict) -> tuple[str, dict | None]:
    tipo = _TYPE_ALIASES.get(str(args.get("tipo", "")).strip().casefold())
    if not tipo:
        return "Decime si es un chofer, un vehículo, un propietario o un cliente.", None
    raw_field = str(args.get("campo", "")).strip().casefold()
    field = _FIELD_ALIASES.get(raw_field, raw_field)
    if field not in _FIELDS[tipo]:
        return f"En un {tipo} puedo cambiar: {', '.join(_FIELDS[tipo])}.", None
    table, column, kind = _FIELDS[tipo][field]
    try:
        value = _clean_value(kind, args.get("valor", ""))
    except ValueError as exc:
        return str(exc), None
    with get_cursor() as cur:
        rows = _find(cur, tipo, args.get("buscar", ""))
    if not rows:
        return f"No encontré ningún {tipo} con '{args.get('buscar', '')}'.", None
    if len(rows) > 1:
        return f"Hay más de un {tipo} que coincide ({', '.join(str(r['label']).strip() for r in rows)}). Decime cuál.", None
    row = rows[0]
    shown = ("activo" if value else "inactivo") if kind == "bool" else value
    pending = {"kind": "edit", "tipo": tipo, "id": str(row["id"]), "label": str(row["label"]).strip(),
               "table": table, "column": column, "field": field, "value": value}
    return (f"Propuesta lista, todavía sin cambiar: {tipo} {pending['label']}, {field} → {shown}. "
            "Pedile al operador que responda 'confirmar' para guardarlo."), pending


def execute_edit(pending: dict) -> str:
    table, column, value, rid = pending["table"], pending["column"], pending["value"], pending["id"]
    key = {"livre_users": "id", "livre_driver_accounts": "user_id", "livre_crm_driver_profiles": "driver_user_id"}.get(table, "id")
    stamp = ", updated_at = now()" if table in ("livre_crm_vehicles", "livre_crm_vehicle_owners") else ""
    try:
        with get_cursor() as cur:
            cur.execute(f"UPDATE {table} SET {column} = %s{stamp} WHERE {key}::text = %s RETURNING {key}", (value, rid))
            if not cur.fetchone():
                return f"No encontré la ficha de {pending['label']} (puede que no tenga los datos personales cargados); no cambié nada."
        shown = ("activo" if value else "inactivo") if isinstance(value, bool) else value
        return f"Listo: {pending['tipo']} {pending['label']}, {pending['field']} ahora es {shown}."
    except Exception as exc:  # noqa: BLE001
        log.exception("[LIVI EDIT] no se pudo guardar")
        return f"No pude guardar el cambio: {str(exc)[:200]}"


def _whatsapp_number(raw: str) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("549"):
        return digits
    if digits.startswith("54"):
        return "549" + digits[2:]
    digits = digits.lstrip("0")
    return "549" + digits if len(digits) == 10 else ""


def propose_whatsapp(args: dict) -> tuple[str, dict | None]:
    message = " ".join(str(args.get("mensaje", "")).split())[:900]
    target = str(args.get("destinatario", "")).strip()
    if not message:
        return "Decime qué mensaje querés mandar.", None
    if not target:
        return "Decime a quién se lo mando.", None
    number, label = "", target
    if len(re.sub(r"\D", "", target)) >= 8 and not _words(re.sub(r"\d", "", target)):
        number = _whatsapp_number(target)
    else:
        found = []
        with get_cursor() as cur:
            for tipo in ("chofer", "propietario", "cliente"):
                for row in _find(cur, tipo, target):
                    if tipo == "chofer":
                        cur.execute("SELECT phone_number AS phone FROM livre_crm_driver_profiles WHERE driver_user_id::text = %s", (str(row["id"]),))
                    else:
                        cur.execute(f"SELECT phone FROM {'livre_crm_vehicle_owners' if tipo == 'propietario' else 'livre_crm_passengers'} WHERE id = %s", (row["id"],))
                    phone = (cur.fetchone() or {}).get("phone")
                    found.append((tipo, str(row["label"]).strip(), phone))
        if not found:
            return f"No encontré a nadie con '{target}'. Podés decirme el número.", None
        if len(found) > 1:
            return "Hay varias personas que coinciden: " + ", ".join(f"{t} {n}" for t, n, _ in found[:6]) + ". Decime cuál.", None
        tipo, name, phone = found[0]
        label = f"{tipo} {name}"
        number = _whatsapp_number(phone or "")
        if not number:
            return f"{label} no tiene un celular válido cargado.", None
    if not number:
        return f"'{target}' no parece un celular válido.", None
    pending = {"kind": "whatsapp", "to": number, "label": label, "message": message}
    return (f"Propuesta lista, todavía sin enviar: WhatsApp a {label} (+{number}): \"{message}\". "
            "Pedile al operador que responda 'confirmar' para enviarlo."), pending


def execute_whatsapp(pending: dict) -> str:
    from app.voice import elevenlabs_trip as et

    template = (os.getenv("LIVI_WHATSAPP_OPERATOR_TEMPLATE_NAME") or os.getenv(et.DRIVER_MESSAGE_TEMPLATE_ENV) or "").strip()
    api_key = os.getenv("ELEVENLABS_API_KEY")
    if not template or not api_key:
        return "No pude enviarlo: falta configurar la plantilla de WhatsApp para mensajes de la central."
    payload = {
        "whatsapp_phone_number_id": et.ELEVENLABS_WHATSAPP_PHONE_NUMBER_ID,
        "whatsapp_user_id": "+" + pending["to"],
        "template_name": template,
        "template_language_code": et.ELEVENLABS_WHATSAPP_TEMPLATE_LANGUAGE,
        "template_params": [{"type": "body", "parameters": [{"text": pending["message"]}]}],
        "agent_id": et.ELEVENLABS_AGENT_ID,
    }
    try:
        response = et._wa_post(et.ELEVENLABS_API_URL, headers={"xi-api-key": api_key, "Content-Type": "application/json"}, json=payload, timeout=20.0)
    except httpx.HTTPError:
        return "No pude enviar el WhatsApp: falló la conexión. Probá de nuevo."
    if response.is_error:
        log.error("[LIVI WHATSAPP] rechazo status=%s body=%s", response.status_code, response.text[:300])
        return f"WhatsApp rechazó el mensaje ({response.status_code}). No se envió."
    et._delete_outbound_conversation((response.json() or {}).get("conversation_id") or "")
    return f"WhatsApp enviado a {pending['label']}."


# Herramientas que preparan algo y esperan el "confirmar" del operador.
PROPOSALS = {
    "proponer_edicion": propose_edit,
    "proponer_whatsapp": propose_whatsapp,
    "proponer_mensaje_chofer": propose_driver_message,
    "asignar_viaje": propose_assign,
}
