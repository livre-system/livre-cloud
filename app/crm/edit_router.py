"""Edición de choferes y clientes, asignación de vehículo y lista de datos a revisar del panel."""
import json

import bcrypt
from fastapi import APIRouter, Body, Depends, HTTPException, Query

from app.core.database import get_cursor_dep
from app.core.names import split_name
from app.crm.router import _require_crm_operator
from app.maintenance.data_health import DRIVER_HAS_VEHICLE, PHONE_KEY

router = APIRouter(prefix="/crm", tags=["crm"])

# campo del panel -> columna de la ficha del chofer
_PROFILE = {
    "cuil": "cuil", "bornDate": "born_date", "genre": "genre", "city": "city", "province": "province", "country": "country",
    "streetName": "street_name", "streetNumber": "street_number", "typeOfLivingPlace": "type_of_living_place",
    "floorNumber": "floor_number", "postalCode": "postal_code", "travelPercentage": "travel_percentage",
    "costPercentage": "cost_percentage", "vehicleOwnerId": "vehicle_owner_id", "driverImage": "driver_image",
}
_NOT_NULL = {"city": "", "province": "", "country": "Argentina", "travelPercentage": 15, "costPercentage": 0}


def _text(value) -> str:
    return str(value or "").strip()


def _digits(value) -> str:
    return "".join(c for c in str(value or "") if c.isdigit())


def app_password(value) -> str:
    """Clave de la app de conductor que define la central. Se guarda cifrada."""
    password = str(value or "")
    if len(password) < 8 or len(password.encode()) > 72:
        raise HTTPException(status_code=422, detail="La clave de la app debe tener al menos 8 caracteres")
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def current_vehicle(cur, driver_id: str) -> dict | None:
    """El vehículo que hoy usa el chofer, con el mismo orden que usan los viajes."""
    cur.execute(
        """SELECT dv.vehicle_magiis_id AS link, cv.id, cv.plate, cv.brand, cv.model, cv.owner_id
             FROM livre_driver_vehicles dv LEFT JOIN livre_crm_vehicles cv ON UPPER(cv.plate) = UPPER(dv.vehicle_label)
            WHERE dv.driver_user_id = %s ORDER BY dv.is_primary DESC, dv.updated_at DESC LIMIT 1""", (driver_id,))
    return cur.fetchone()


def assign_vehicle(cur, driver_id: str, vehicle_id: int | None) -> None:
    """Cambia el vehículo que usa el chofer. Los viajes ya hechos quedan con el vehículo anterior."""
    previous = current_vehicle(cur, driver_id)
    if (previous["id"] if previous else None) == vehicle_id and (previous or vehicle_id is None):
        return
    vehicle = None
    if vehicle_id is not None:
        cur.execute("SELECT id, plate, owner_id, source_magiis_id FROM livre_crm_vehicles WHERE id = %s FOR UPDATE", (vehicle_id,))
        vehicle = cur.fetchone()
        if not vehicle:
            raise HTTPException(status_code=404, detail="Ese vehículo no existe")
    if previous:
        if previous["id"]:
            # La comisión se calcula por el vehículo del chofer: sin esto, el cambio movería viajes viejos a otro propietario.
            cur.execute("""UPDATE livi_trips SET vehicle_id = %s, owner_id = COALESCE(owner_id, %s)
                            WHERE assigned_driver_user_id = %s AND status = 'completed' AND vehicle_id IS NULL""",
                        (previous["id"], previous["owner_id"], driver_id))
            cur.execute("""UPDATE livre_vehicle_driver_assignments SET active = FALSE, unassigned_at = NOW(), updated_at = NOW()
                            WHERE driver_user_id = %s AND vehicle_id = %s AND active""", (driver_id, previous["id"]))
        cur.execute("DELETE FROM livre_driver_vehicles WHERE driver_user_id = %s AND vehicle_magiis_id = %s", (driver_id, previous["link"]))
    if not vehicle:
        return
    link = vehicle["source_magiis_id"]
    if link is None:  # vehículo cargado en Livre: clave propia, negativa para no chocar con las históricas
        link = -(1_000_000 + vehicle["id"])
        cur.execute("UPDATE livre_crm_vehicles SET source_magiis_id = %s WHERE id = %s", (link, vehicle["id"]))
    cur.execute("UPDATE livre_driver_vehicles SET is_primary = FALSE WHERE driver_user_id = %s", (driver_id,))
    cur.execute("""INSERT INTO livre_driver_vehicles (driver_user_id, vehicle_magiis_id, vehicle_label, is_primary) VALUES (%s, %s, %s, TRUE)
                   ON CONFLICT (driver_user_id, vehicle_magiis_id)
                   DO UPDATE SET vehicle_label = EXCLUDED.vehicle_label, is_primary = TRUE, updated_at = NOW()""",
                (driver_id, link, vehicle["plate"]))
    cur.execute("""UPDATE livre_vehicle_driver_assignments SET active = FALSE, unassigned_at = NOW(), updated_at = NOW()
                    WHERE driver_user_id = %s AND active""", (driver_id,))
    # Un auto puede tener varios choferes, pero la base admite un solo principal por auto.
    cur.execute("""INSERT INTO livre_vehicle_driver_assignments (vehicle_id, driver_user_id, owner_id, is_primary, active)
                   VALUES (%s, %s, %s, NOT EXISTS (SELECT 1 FROM livre_vehicle_driver_assignments x
                                                    WHERE x.vehicle_id = %s AND x.active AND x.is_primary), TRUE)""",
                (vehicle["id"], driver_id, vehicle["owner_id"], vehicle["id"]))


def _driver_form(cur, driver_id: str) -> dict:
    cur.execute("""SELECT u.name, u.username, u.email, d.raw_payload AS imported, to_jsonb(p) AS profile
                     FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id
                     LEFT JOIN livre_crm_driver_profiles p ON p.driver_user_id = a.user_id
                     LEFT JOIN magiis_crm_drivers d ON d.magiis_id = a.magiis_driver_id
                    WHERE a.user_id = %s""", (driver_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Chofer no encontrado")
    imported, profile = row["imported"] or {}, row["profile"] or {}
    form = {key: (profile.get(column) if profile.get(column) not in (None, "") else imported.get(key)) for key, column in _PROFILE.items()}
    # Los propietarios importados usan otra numeración: sólo vale el de la ficha propia.
    form["vehicleOwnerId"] = profile.get("vehicle_owner_id")
    vehicle = current_vehicle(cur, driver_id)
    first, last = split_name(row["name"])
    return {
        **form, "firstName": first, "lastName": last, "username": row["username"], "id": driver_id, "name": row["name"] or row["username"],
        "email": row["email"] or imported.get("driverUserEmail"),
        "phone": profile.get("phone_number") or imported.get("phoneNumber"),
        "dni": profile.get("dni") or imported.get("dni"),
        "vehicleId": vehicle["id"] if vehicle else None, "source": "livre-cloud",
    }


@router.get("/drivers/{driver_id}/form")
def driver_form(driver_id: str, user: dict = Depends(_require_crm_operator), cur=Depends(get_cursor_dep)):
    return _driver_form(cur, driver_id)


@router.put("/drivers/{driver_id}")
def update_driver(driver_id: str, payload: dict = Body(...), user: dict = Depends(_require_crm_operator), cur=Depends(get_cursor_dep)):
    """Guarda sólo los campos enviados."""
    form = _driver_form(cur, driver_id)
    if "name" in payload:
        name = " ".join(_text(payload["name"]).split())
        if len(name) < 2:
            raise HTTPException(status_code=422, detail="El nombre es obligatorio")
        cur.execute("UPDATE livre_users SET name = %s WHERE id = %s", (name, driver_id))
    if payload.get("password"):
        cur.execute("UPDATE livre_users SET password_hash = %s WHERE id = %s", (app_password(payload["password"]), driver_id))
    if "email" in payload:
        email = _text(payload["email"]).lower()
        if email != _text(form["email"]).lower():
            if "@" not in email:
                raise HTTPException(status_code=422, detail="Ingresá un email válido")
            cur.execute("SELECT 1 FROM livre_users WHERE (LOWER(email) = %s OR LOWER(username) = %s) AND id <> %s", (email, email, driver_id))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="Ya existe un usuario con ese email")
            # Si entra a la app con el email, el usuario acompaña el cambio; si tiene otro usuario, se conserva.
            cur.execute("""UPDATE livre_users SET username = CASE WHEN LOWER(username) = LOWER(COALESCE(email, '')) THEN %s ELSE username END,
                                                  email = %s WHERE id = %s""", (email, email, driver_id))
    if set(payload) & (set(_PROFILE) | {"phone", "dni"}):
        dni = _digits(payload.get("dni", form["dni"]))
        values = {key: payload.get(key, form[key]) for key in _PROFILE}
        values = {key: (_NOT_NULL.get(key) if value in (None, "") else value) for key, value in values.items()}
        columns = ["driver_user_id", "dni", "phone_number", *(_PROFILE[key] for key in values)]
        data = [driver_id, int(dni or 0), _text(payload.get("phone", form["phone"])), *values.values()]
        updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in columns[1:])
        cur.execute(f"""INSERT INTO livre_crm_driver_profiles ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))})
                        ON CONFLICT (driver_user_id) DO UPDATE SET {updates}, updated_at = NOW()""", data)
    if "vehicleId" in payload:
        assign_vehicle(cur, driver_id, int(payload["vehicleId"]) if payload["vehicleId"] else None)
    return _driver_form(cur, driver_id)


@router.get("/vehicles/options")
def vehicle_options(user: dict = Depends(_require_crm_operator), cur=Depends(get_cursor_dep)):
    cur.execute("SELECT id, plate, brand, model FROM livre_crm_vehicles ORDER BY plate")
    return {"items": [dict(row) for row in cur.fetchall()]}


@router.put("/clients/{client_id}")
def update_client(client_id: int, payload: dict = Body(...), user: dict = Depends(_require_crm_operator), cur=Depends(get_cursor_dep)):
    first, last, phone = _text(payload.get("firstName")), _text(payload.get("lastName")), _text(payload.get("phone"))
    if not first or len(_digits(phone)) < 8:
        raise HTTPException(status_code=422, detail="El nombre y un teléfono válido son obligatorios")
    cur.execute("SELECT phone FROM livre_crm_passengers WHERE id = %s FOR UPDATE", (client_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    if _digits(phone)[-10:] != _digits(row["phone"])[-10:]:
        cur.execute(f"SELECT 1 FROM livre_crm_passengers WHERE {PHONE_KEY.format('phone')} = %s AND id <> %s", (_digits(phone)[-10:], client_id))
        if cur.fetchone():
            raise HTTPException(status_code=409, detail="Ya existe un cliente con ese teléfono")
    changes = {"firstName": first, "lastName": last, "phone": phone, "email": _text(payload.get("email")) or None,
               "country": _text(payload.get("country")) or "Argentina"}
    cur.execute("""UPDATE livre_crm_passengers SET first_name = %s, last_name = %s, phone = %s, email = %s, country = %s,
                          raw_payload = COALESCE(raw_payload, '{}'::jsonb) || %s::jsonb, updated_at = NOW() WHERE id = %s""",
                (*changes.values(), json.dumps(changes), client_id))
    return {"id": client_id, **changes, "source": "livre-cloud"}


@router.delete("/clients/{client_id}")
def delete_repeated_client(client_id: int, user: dict = Depends(_require_crm_operator), cur=Depends(get_cursor_dep)):
    """Quita una ficha repetida. Sólo si queda otra con el mismo teléfono; los viajes no se tocan."""
    key = PHONE_KEY.format("phone")
    cur.execute(f"SELECT {key} AS key FROM livre_crm_passengers WHERE id = %s", (client_id,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    cur.execute(f"SELECT id FROM livre_crm_passengers WHERE {key} = %s ORDER BY id FOR UPDATE", (row["key"],))
    others = [r["id"] for r in cur.fetchall() if r["id"] != client_id]
    if len(row["key"]) < 10 or not others:
        raise HTTPException(status_code=409, detail="Es la única ficha con ese teléfono: no se puede quitar")
    cur.execute("UPDATE livi_trips SET passenger_id = %s WHERE passenger_id = %s", (others[0], client_id))
    cur.execute("DELETE FROM livre_crm_passengers WHERE id = %s", (client_id,))
    return {"id": client_id, "deleted": True, "kept": others[0]}


@router.get("/review")
def review(kind: str = Query(default="drivers"), page: int = Query(default=1, ge=1), user: dict = Depends(_require_crm_operator), cur=Depends(get_cursor_dep)):
    """Fichas incompletas o repetidas para que la central las corrija."""
    size, key = 50, PHONE_KEY.format("p.phone")
    drivers = f"FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id WHERE a.active AND NOT {DRIVER_HAS_VEHICLE}"
    missing = f"FROM livre_crm_passengers p WHERE length({key}) < 10"
    repeated = f"""FROM (SELECT p.*, {key} AS phone_key, count(*) OVER (PARTITION BY {key}) AS copies FROM livre_crm_passengers p) p
                   WHERE length(phone_key) = 10 AND copies > 1"""
    counts = {}
    for name, source in (("drivers", drivers), ("repeated", repeated), ("missing", missing)):
        cur.execute(f"SELECT count(*) AS n {source}")
        counts[name] = int(cur.fetchone()["n"])
    if kind == "drivers":
        cur.execute(f"SELECT a.user_id AS id, COALESCE(NULLIF(u.name, ''), u.username) AS name, u.email {drivers} ORDER BY 2 LIMIT %s OFFSET %s", (size, (page - 1) * size))
    elif kind in ("repeated", "missing"):
        source, order = (repeated, "p.phone_key, p.id") if kind == "repeated" else (missing, "p.id DESC")
        cur.execute(f"SELECT p.id, p.first_name, p.last_name, p.phone, p.email {source} ORDER BY {order} LIMIT %s OFFSET %s", (size, (page - 1) * size))
    else:
        raise HTTPException(status_code=422, detail="Lista desconocida")
    return {"kind": kind, "counts": counts, "items": [dict(row) for row in cur.fetchall()], "page": page, "size": size, "total": counts[kind]}
