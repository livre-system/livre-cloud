import time
from contextlib import contextmanager

import jwt
import pytest
from fastapi import HTTPException

import app.auth.router as auth_router
from app.core.config import JWT_ALGORITHM, JWT_SECRET


class FakeCursor:
    def __init__(self, user_row, roles=("driver",)):
        self.user_row = user_row
        self.roles = roles
        self.calls = []

    def execute(self, query, params=()):
        self.calls.append((query, params))

    def fetchone(self):
        return self.user_row

    def fetchall(self):
        return [{"role": r} for r in self.roles]


def make_token(exp_offset, roles=("driver",), device_id="device-a"):
    payload = {"sub": "driver-a", "name": "Carlos", "email": "carlos", "roles": list(roles),
               "exp": int(time.time()) + exp_offset}
    if device_id:
        payload["device_id"] = device_id
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


@pytest.fixture
def cursor(monkeypatch):
    holder = {}

    def install(user_row, roles=("driver",)):
        cur = FakeCursor(user_row, roles)
        holder["cur"] = cur

        @contextmanager
        def fake_get_cursor():
            yield cur

        monkeypatch.setattr(auth_router, "get_cursor", fake_get_cursor)
        monkeypatch.setattr(auth_router, "_roles_for_user", lambda c, uid: list(roles))
        return cur

    return install


ROW = {"id": "driver-a", "name": "Carlos", "username": "carlos"}


def test_refresh_returns_new_token_for_active_device(cursor):
    cursor(ROW)
    result = auth_router.refresh_driver_token("Bearer " + make_token(600))
    payload = jwt.decode(result["token"], JWT_SECRET, algorithms=[JWT_ALGORITHM])
    assert payload["sub"] == "driver-a" and payload["device_id"] == "device-a"
    assert payload["exp"] > time.time() + 600


def test_recently_expired_token_can_be_refreshed(cursor):
    cursor(ROW)
    result = auth_router.refresh_driver_token("Bearer " + make_token(-3600))
    assert result["token"]


def test_long_expired_token_is_rejected(cursor):
    cursor(ROW)
    with pytest.raises(HTTPException) as exc:
        auth_router.refresh_driver_token("Bearer " + make_token(-8 * 24 * 3600))
    assert exc.value.status_code == 401


def test_revoked_device_session_is_rejected(cursor):
    cursor(None)
    with pytest.raises(HTTPException) as exc:
        auth_router.refresh_driver_token("Bearer " + make_token(600))
    assert exc.value.status_code == 401


def test_passenger_token_cannot_refresh(cursor):
    cursor(ROW)
    with pytest.raises(HTTPException) as exc:
        auth_router.refresh_driver_token("Bearer " + make_token(600, roles=("passenger",)))
    assert exc.value.status_code == 401


def test_bad_signature_is_rejected(cursor):
    cursor(ROW)
    forged = jwt.encode({"sub": "driver-a", "roles": ["driver"], "device_id": "d", "exp": int(time.time()) + 600}, "otra-clave-de-prueba-suficientemente-larga", algorithm=JWT_ALGORITHM)
    with pytest.raises(HTTPException):
        auth_router.refresh_driver_token("Bearer " + forged)
