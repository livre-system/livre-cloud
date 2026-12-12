from datetime import datetime, timedelta, timezone

from app.passenger.router import coupon_error, normalize_coupon_code


def test_normalize_coupon_code_trims_and_uppercases():
    assert normalize_coupon_code("  livre10 ") == "LIVRE10"


def test_unknown_or_inactive_coupon_is_rejected():
    assert coupon_error(None, False)
    assert coupon_error({"active": False, "used_count": 0, "max_uses": None, "expires_at": None}, False)


def test_expired_coupon_is_rejected():
    past = datetime.now(timezone.utc) - timedelta(days=1)
    assert coupon_error({"active": True, "used_count": 0, "max_uses": None, "expires_at": past}, False) == "Ese código ya venció"


def test_exhausted_coupon_is_rejected():
    assert coupon_error({"active": True, "used_count": 5, "max_uses": 5, "expires_at": None}, False)


def test_already_redeemed_coupon_is_rejected():
    assert coupon_error({"active": True, "used_count": 0, "max_uses": None, "expires_at": None}, True) == "Ya canjeaste ese código"


def test_valid_coupon_passes():
    future = datetime.now(timezone.utc) + timedelta(days=1)
    assert coupon_error({"active": True, "used_count": 1, "max_uses": 5, "expires_at": future}, False) is None


def test_wallet_deposit_amount_limits():
    import pytest
    from fastapi import HTTPException
    from app.passenger.wallet import validate_deposit_amount
    assert validate_deposit_amount(5000) == 5000
    with pytest.raises(HTTPException):
        validate_deposit_amount(500)
    with pytest.raises(HTTPException):
        validate_deposit_amount(600000)
    with pytest.raises(HTTPException):
        validate_deposit_amount("abc")


def test_normalize_phone_argentina_variants():
    from app.passenger.otp import normalize_phone
    assert normalize_phone("2914 123456") == "5492914123456"
    assert normalize_phone("+54 9 291 412-3456") == "5492914123456"
    assert normalize_phone("0291 4123456") == "5492914123456"


def test_code_hash_depends_on_secret(monkeypatch):
    from app.passenger import otp
    monkeypatch.setenv("CREDENTIALS_SECRET", "a" * 32)
    h1 = otp._hash_code("123456")
    monkeypatch.setenv("CREDENTIALS_SECRET", "b" * 32)
    assert otp._hash_code("123456") != h1
