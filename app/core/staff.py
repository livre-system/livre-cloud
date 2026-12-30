"""Permiso de operador para las rutas internas del panel (chat, memoria, voz saliente)."""
from fastapi import Depends

from app.core.database import get_cursor
from app.core.jwt import require_auth


def require_staff(user: dict = Depends(require_auth)) -> dict:
    # Import tardío: el módulo del CRM importa otras partes de la app.
    from app.crm.router import _require_crm_operator

    # Suelta la conexión antes de responder: el chat puede tardar varios segundos.
    with get_cursor() as cur:
        return _require_crm_operator(user=user, cur=cur)
