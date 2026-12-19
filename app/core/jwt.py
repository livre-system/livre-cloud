import jwt
from datetime import datetime, timedelta, timezone
from fastapi import Depends, HTTPException, Header, status
from typing import Optional
from app.core.config import JWT_SECRET, JWT_ALGORITHM, JWT_EXPIRE_MINUTES


def create_token(id: str, name: str, email: str, device_id: str | None = None, roles: list[str] | None = None) -> str:
    payload = {
        "sub": id,
        "name": name,
        "email": email,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=JWT_EXPIRE_MINUTES),
    }
    if device_id:
        payload["device_id"] = device_id
    payload["roles"] = roles or ["passenger"]
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expirado")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token inválido")


def decode_token_for_refresh(token: str, grace_seconds: int) -> dict:
    """Valida la firma y acepta un token vencido hace menos de `grace_seconds`.

    Solo se usa para renovar la sesión de un chofer: el teléfono puede quedar
    apagado o sin señal cuando vence el token y no debe perder el GPS por eso.
    """
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM], options={"verify_exp": False})
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token inválido")
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or exp + grace_seconds < datetime.now(timezone.utc).timestamp():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expirado")
    return payload


def require_auth(authorization: str | None = Header(default=None)) -> dict:
    if not authorization:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token requerido")
    token = authorization.removeprefix("Bearer ")
    payload = decode_token(token)
    return {
        "id": payload.get("sub"),
        "name": payload.get("name"),
        "email": payload.get("email"),
        "device_id": payload.get("device_id"),
        "roles": payload.get("roles", ["passenger"]),
    }


def optional_auth(authorization: str | None = Header(default=None)) -> dict | None:
    """Read an optional passenger session without making guest flows fail."""
    if not authorization:
        return None
    try:
        return require_auth(authorization)
    except HTTPException:
        # Una sesión vencida o inválida no debe impedir pedir un viaje como invitado.
        return None


def require_driver(user: dict = Depends(require_auth)) -> dict:
    """Require an authenticated token carrying the driver role."""
    if "driver" not in (user.get("roles") or []):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Se requiere el rol de conductor")
    return user
