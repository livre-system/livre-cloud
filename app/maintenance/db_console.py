"""Consola interna de base de datos, protegida por token de administrador.

Uso (solo para operaciones internas del equipo):
    POST /internal/db/query
    Header: X-Admin-Token: <ADMIN_DB_TOKEN>
    Body:   {"sql": "...", "params": [...]}

Ejecuta una sentencia SQL y devuelve las filas (máximo 1000). Cada consulta
queda registrada en el log con su tipo de sentencia, sin valores de parámetros.
"""
import hmac
import logging
import os

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from app.core.database import get_conn

log = logging.getLogger("livre.db_console")
router = APIRouter(prefix="/internal/db", tags=["internal"])

MAX_ROWS = 1000


class DbQuery(BaseModel):
    sql: str = Field(min_length=1, max_length=20000)
    params: list = Field(default_factory=list)


def _check_token(token: str | None) -> None:
    expected = os.getenv("ADMIN_DB_TOKEN", "")
    if not expected or not token or not hmac.compare_digest(expected, token):
        raise HTTPException(status_code=403, detail="Token inválido")


@router.post("/query")
def run_query(body: DbQuery, x_admin_token: str | None = Header(default=None)):
    _check_token(x_admin_token)
    statement = body.sql.strip().split(None, 1)[0].upper() if body.sql.strip() else ""
    log.warning("db_console_query statement=%s params=%d", statement, len(body.params))
    with get_conn() as conn:
        conn.autocommit = False
        try:
            with conn.cursor() as cur:
                cur.execute(body.sql, body.params or None)
                if cur.description is not None:
                    cols = [d[0] for d in cur.description]
                    rows = cur.fetchmany(MAX_ROWS)
                    result = {
                        "columns": cols,
                        "rows": [
                            {c: (v.isoformat() if hasattr(v, "isoformat") else (str(v) if isinstance(v, (bytes, memoryview)) else v))
                             for c, v in zip(cols, r)}
                            for r in rows
                        ],
                        "truncated": len(rows) == MAX_ROWS,
                    }
                else:
                    result = {"columns": [], "rows": [], "rowcount": cur.rowcount}
            conn.commit()
            return result
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            raise HTTPException(status_code=400, detail=f"Error SQL: {str(exc)[:500]}")
