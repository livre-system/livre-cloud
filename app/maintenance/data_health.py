"""Control de los datos cargados: informa cantidades en el registro al arrancar. No escribe nada ni muestra datos de personas."""
import threading

from app.core.database import get_cursor

PHONE_KEY = "RIGHT(regexp_replace(COALESCE({}, ''), '[^0-9]', '', 'g'), 10)"
DRIVER_HAS_VEHICLE = """(EXISTS (SELECT 1 FROM livre_driver_vehicles v WHERE v.driver_user_id = a.user_id)
            OR EXISTS (SELECT 1 FROM livre_vehicle_driver_assignments v WHERE v.driver_user_id = a.user_id AND v.active))"""
CHECKS = {
    "cuentas_nombre_imitado": "SELECT count(*) AS n FROM livre_users WHERE LOWER(TRIM(username)) IN ('livreuser', 'smoreno', 'mgiagante') AND username NOT IN ('livreuser', 'smoreno', 'mgiagante')",
    "cuentas_reservadas": "SELECT count(*) AS n FROM livre_users WHERE username IN ('livreuser', 'smoreno', 'mgiagante')",
    "cuentas_operador": "SELECT count(DISTINCT user_id) AS n FROM livre_user_roles WHERE role IN ('crm', 'crm_admin', 'admin')",
    "cuentas_sin_funcion": "SELECT count(*) AS n FROM livre_users u WHERE u.username NOT LIKE '%@%' AND LOWER(TRIM(u.username)) NOT IN ('livreuser', 'smoreno', 'mgiagante') AND NOT EXISTS (SELECT 1 FROM livre_user_roles r WHERE r.user_id = u.id AND r.role <> 'passenger') AND NOT EXISTS (SELECT 1 FROM livre_driver_accounts a WHERE a.user_id = u.id)",
    "choferes_activos": "SELECT count(*) AS n FROM livre_driver_accounts a WHERE a.active",
    "choferes_sin_auto": f"SELECT count(*) AS n FROM livre_driver_accounts a WHERE a.active AND NOT {DRIVER_HAS_VEHICLE}",
    "choferes_sin_ficha": "SELECT count(*) AS n FROM livre_driver_accounts a WHERE a.active AND NOT EXISTS (SELECT 1 FROM livre_crm_driver_profiles p WHERE p.driver_user_id = a.user_id)",
    "choferes_sin_nombre": "SELECT count(*) AS n FROM livre_driver_accounts a JOIN livre_users u ON u.id = a.user_id WHERE a.active AND COALESCE(TRIM(u.name), '') = ''",
    "choferes_disponibles_sin_gps_1h": "SELECT count(*) AS n FROM livre_driver_accounts a WHERE a.active AND a.operational_status = 'available' AND (a.location_updated_at IS NULL OR a.location_updated_at < NOW() - INTERVAL '1 hour')",
    "autos": "SELECT count(*) AS n FROM livre_crm_vehicles",
    "autos_sin_patente": "SELECT count(*) AS n FROM livre_crm_vehicles WHERE COALESCE(TRIM(plate), '') = ''",
    "autos_patente_repetida": "SELECT COALESCE(SUM(c - 1), 0) AS n FROM (SELECT count(*) AS c FROM livre_crm_vehicles WHERE COALESCE(TRIM(plate), '') <> '' GROUP BY UPPER(regexp_replace(plate, '\\s', '', 'g')) HAVING count(*) > 1) x",
    "autos_sin_dueno": "SELECT count(*) AS n FROM livre_crm_vehicles WHERE owner_id IS NULL",
    "clientes": "SELECT count(*) AS n FROM livre_crm_passengers",
    "clientes_sin_telefono": f"SELECT count(*) AS n FROM livre_crm_passengers WHERE length({PHONE_KEY.format('phone')}) < 10",
    "clientes_telefono_repetido": f"SELECT COALESCE(SUM(c - 1), 0) AS n FROM (SELECT count(*) AS c FROM livre_crm_passengers WHERE length({PHONE_KEY.format('phone')}) = 10 GROUP BY {PHONE_KEY.format('phone')} HAVING count(*) > 1) x",
    "viajes_abiertos_mas_de_12h": "SELECT count(*) AS n FROM livi_trips WHERE status IN ('pending', 'searching', 'assigned', 'arriving', 'in_progress', 'conflict') AND created_at < NOW() - INTERVAL '12 hours' AND (scheduled_at IS NULL OR scheduled_at < NOW() - INTERVAL '12 hours')",
    "viajes_en_conflicto": "SELECT count(*) AS n FROM livi_trips WHERE status = 'conflict'",
    "terminados_sin_precio": "SELECT count(*) AS n FROM livi_trips WHERE status = 'completed' AND COALESCE(final_fare, fare, 0) = 0 AND activity_type = 'real'",
    "terminados_sin_chofer": "SELECT count(*) AS n FROM livi_trips WHERE status = 'completed' AND assigned_driver_user_id IS NULL AND activity_type = 'real'",
    "terminados": "SELECT count(*) AS n FROM livi_trips WHERE status = 'completed' AND activity_type = 'real'",
    "mensajes_central": "SELECT count(*) AS n FROM livre_central_messages",
}


def report() -> dict:
    result = {}
    for name, query in CHECKS.items():
        try:
            with get_cursor() as cur:
                cur.execute(query)
                result[name] = int(cur.fetchone()["n"])
        except Exception as exc:  # noqa: BLE001
            result[name] = type(exc).__name__
    print(">>> [DATOS SALUD] " + " ".join(f"{key}={value}" for key, value in result.items()), flush=True)
    return result


def start_check() -> None:
    threading.Thread(target=report, daemon=True).start()
