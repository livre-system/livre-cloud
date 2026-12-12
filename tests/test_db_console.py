import os

import pytest
from fastapi import HTTPException

from app.maintenance import db_console


def test_rejects_missing_or_wrong_token(monkeypatch):
    monkeypatch.setenv("ADMIN_DB_TOKEN", "secreto-largo-123")
    with pytest.raises(HTTPException) as e:
        db_console._check_token(None)
    assert e.value.status_code == 403
    with pytest.raises(HTTPException):
        db_console._check_token("otro")


def test_rejects_everything_when_token_not_configured(monkeypatch):
    monkeypatch.delenv("ADMIN_DB_TOKEN", raising=False)
    with pytest.raises(HTTPException):
        db_console._check_token("")


def test_accepts_correct_token(monkeypatch):
    monkeypatch.setenv("ADMIN_DB_TOKEN", "secreto-largo-123")
    db_console._check_token("secreto-largo-123")
