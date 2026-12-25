"""Recupera nombres que el 25/12/2026 quedaron guardados en el número de la empresa.

Cuando el pasajero respondía a un mensaje de Livre, "me llamo Ezequiel" se guardaba en el
contacto con el número de Livre y no en el suyo. Se corrige solo con evidencia: el contacto
propio tiene únicamente un apellido y ese mismo teléfono pidió un viaje a ese nombre.
No borra nada y se puede correr las veces que sea.
"""
from app.core.database import get_cursor
from app.core.names import first_name


def recover_contact_names(business_id: str) -> int:
    if not business_id:
        return 0
    fixed = 0
    with get_cursor() as cur:
        cur.execute(
            """SELECT first_name, last_name FROM livre_crm_passengers
               WHERE regexp_replace(COALESCE(phone, ''), '[^0-9]', '', 'g') = %s
                  OR regexp_replace(COALESCE(whatsapp_user, ''), '[^0-9]', '', 'g') = %s""",
            (business_id, business_id),
        )
        names = {first_name(row["first_name"]) for row in cur.fetchall()} - {""}
        for name in sorted(names):
            cur.execute(
                """SELECT DISTINCT p.id, p.first_name, p.last_name
                   FROM livre_crm_passengers p
                   JOIN livi_trips t
                     ON RIGHT(regexp_replace(COALESCE(t.whatsapp_phone, t.whatsapp_user, ''), '[^0-9]', '', 'g'), 10)
                      = RIGHT(regexp_replace(COALESCE(NULLIF(p.phone, ''), p.whatsapp_user, ''), '[^0-9]', '', 'g'), 10)
                   WHERE LOWER(TRIM(t.passenger_name)) = LOWER(%s)
                     AND t.source = 'whatsapp'
                     AND LENGTH(regexp_replace(COALESCE(NULLIF(p.phone, ''), p.whatsapp_user, ''), '[^0-9]', '', 'g')) BETWEEN 10 AND 13""",
                (name,),
            )
            for row in cur.fetchall():
                full = " ".join(x for x in (row["first_name"], row["last_name"]) if x and x != "-")
                if not full or first_name(full):
                    continue  # ya tiene nombre propio
                cur.execute(
                    "UPDATE livre_crm_passengers SET first_name=%s, last_name=%s, updated_at=NOW() WHERE id=%s",
                    (name, full[:120], row["id"]),
                )
                fixed += 1
    return fixed
