"""Limpieza única de viajes abiertos que quedaron colgados.

Variable MAINTENANCE_CLOSE_STALE:
  - "dry":   solo informa cuántos viajes cumplen la condición (no escribe).
  - "apply": marca como cancelados (status 'cancelled') los viajes activos con más de 60 minutos.
Los viajes creados en los últimos 60 minutos no se tocan.
"""

import os

from app.core.database import get_cursor
from app.mobility.status import ACTIVE_STATUSES


def close_stale_trips() -> None:
    mode = (os.getenv("MAINTENANCE_CLOSE_STALE") or "").strip().lower()
    if mode not in {"dry", "apply"}:
        return
    statuses = sorted(ACTIVE_STATUSES)
    with get_cursor() as cur:
        cur.execute(
            """
            SELECT id, status, created_at
              FROM livi_trips
             WHERE status = ANY(%s)
               AND created_at < now() - interval '60 minutes'
             ORDER BY id
            """,
            (statuses,),
        )
        rows = cur.fetchall()
        ids = [r["id"] for r in rows]
        by_status: dict[str, int] = {}
        for r in rows:
            by_status[r["status"]] = by_status.get(r["status"], 0) + 1
        print(f">>> [CLEANUP] modo={mode} viajes_a_cerrar={len(ids)} por_estado={by_status} ids={ids}", flush=True)
        if mode == "apply" and ids:
            cur.execute(
                """
                UPDATE livi_trips
                   SET status = 'cancelled', updated_at = now()
                 WHERE id = ANY(%s) AND status = ANY(%s)
                """,
                (ids, statuses),
            )
            print(f">>> [CLEANUP] cerrados={cur.rowcount}", flush=True)
