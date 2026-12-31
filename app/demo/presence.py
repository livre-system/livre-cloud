"""Qué choferes de prueba tienen la aplicación abierta en este momento.

Se los reconoce porque la app consulta sus viajes cada pocos segundos. No depende de la ubicación:
en una computadora, o sin dar el permiso, el chofer igual está ahí y el viaje es para él.
"""
import time

from fastapi import APIRouter, Depends

from app.core.database import get_cursor_dep
from app.core.jwt import require_driver

ALIVE = 90  # segundos; con la pestaña de fondo el navegador consulta una vez por minuto
_seen: dict[str, float] = {}
router = APIRouter(prefix="/demo", tags=["demo"])


def seen(cur, driver_id: str) -> None:
    """Anota que está conectado. Al abrir la app queda Disponible: si no, quien prueba no recibe ningún viaje."""
    if str(driver_id) not in connected():
        cur.execute("UPDATE livre_driver_accounts SET operational_status = 'available' WHERE user_id = %s AND operational_status <> 'available'", (driver_id,))
    _seen[str(driver_id)] = time.monotonic()


def connected() -> list[str]:
    now = time.monotonic()
    return [driver for driver, at in _seen.items() if now - at < ALIVE]


@router.post("/trips/{trip_id}/dismiss")
def dismiss(trip_id: int, cur=Depends(get_cursor_dep), user: dict = Depends(require_driver)):
    """«No aceptar»: el viaje deja de esperar a este chofer y lo toma otro auto."""
    cur.execute("""INSERT INTO livre_trip_driver_exclusions (trip_id, driver_user_id, reason)
                   SELECT id, %s, 'No aceptado' FROM livi_trips
                    WHERE id = %s AND assigned_driver_user_id IS NULL
                   ON CONFLICT (trip_id, driver_user_id) DO NOTHING""", (user["id"], trip_id))
    return {"status": "ok"}
