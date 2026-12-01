"""Acciones de Livi con propuesta firmada y confirmación explícita."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import jwt
from fastapi import HTTPException, status
from app.core.config import JWT_SECRET, JWT_ALGORITHM


def make_proposal(action_type: str, payload: dict, operator_id: str, chat_id: str | None) -> str:
    now = datetime.now(timezone.utc)
    body = {
        "kind": "livi_action",
        "action_type": action_type,
        "payload": payload,
        "operator_id": str(operator_id),
        "chat_id": chat_id,
        "jti": __import__("secrets").token_urlsafe(18),
        "iat": now,
        "exp": now + timedelta(minutes=10),
    }
    return jwt.encode(body, JWT_SECRET, algorithm=JWT_ALGORITHM)


def read_proposal(token: str, operator_id: str, chat_id: str | None) -> dict:
    try:
        body = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Propuesta vencida o inválida") from exc
    if body.get("kind") != "livi_action" or str(body.get("operator_id")) != str(operator_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Propuesta no vinculada al operador")
    if body.get("chat_id") != chat_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Propuesta no vinculada a esta conversación")
    return body


def require_text(payload: dict, key: str, minimum: int = 2, maximum: int = 240) -> str:
    value = str(payload.get(key) or "").strip()
    if not minimum <= len(value) <= maximum:
        raise HTTPException(status_code=422, detail=f"{key} es obligatorio y debe tener entre {minimum} y {maximum} caracteres")
    return value


def require_money(payload: dict) -> Decimal:
    try:
        value = Decimal(str(payload.get("fare")))
    except Exception as exc:
        raise HTTPException(status_code=422, detail="fare debe ser un importe válido") from exc
    if value <= 0:
        raise HTTPException(status_code=422, detail="fare debe ser mayor que cero")
    return value
