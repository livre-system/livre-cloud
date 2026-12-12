"""Cuenta del pasajero: lugares guardados, historial de viajes y cupones."""

import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.database import get_cursor
from app.core.jwt import require_auth

router = APIRouter(prefix="/passenger", tags=["passenger-account"])

MAX_PLACES = 20
CODE_PATTERN = re.compile(r"^[A-Z0-9_-]{3,32}$")


def normalize_coupon_code(raw: str) -> str:
    return (raw or "").strip().upper()


def coupon_error(row: dict | None, already_redeemed: bool) -> str | None:
    """Devuelve el motivo por el que un cupón no se puede canjear, o None si sirve."""
    if not row or not row.get("active"):
        return "Ese código no existe o ya no está vigente"
    if row.get("expires_at") is not None:
        from datetime import datetime, timezone
        if row["expires_at"] < datetime.now(timezone.utc):
            return "Ese código ya venció"
    if row.get("max_uses") is not None and row["used_count"] >= row["max_uses"]:
        return "Ese código ya se usó todas las veces disponibles"
    if already_redeemed:
        return "Ya canjeaste ese código"
    return None


class PlaceIn(BaseModel):
    label: str = Field(min_length=1, max_length=30)
    address: str = Field(min_length=3, max_length=200)


class CouponIn(BaseModel):
    code: str = Field(min_length=3, max_length=32)


@router.get("/places")
def list_places(user: dict = Depends(require_auth)):
    with get_cursor() as cur:
        cur.execute(
            "SELECT id, label, address FROM livre_passenger_places WHERE user_id = %s ORDER BY created_at",
            (str(user["id"]),),
        )
        return {"places": cur.fetchall()}


@router.post("/places", status_code=201)
def add_place(payload: PlaceIn, user: dict = Depends(require_auth)):
    user_id = str(user["id"])
    with get_cursor() as cur:
        cur.execute("SELECT COUNT(*) AS total FROM livre_passenger_places WHERE user_id = %s", (user_id,))
        if cur.fetchone()["total"] >= MAX_PLACES:
            raise HTTPException(status_code=409, detail="Llegaste al máximo de lugares guardados")
        cur.execute(
            "INSERT INTO livre_passenger_places (user_id, label, address) VALUES (%s, %s, %s) RETURNING id, label, address",
            (user_id, payload.label.strip(), payload.address.strip()),
        )
        return cur.fetchone()


@router.delete("/places/{place_id}")
def delete_place(place_id: int, user: dict = Depends(require_auth)):
    with get_cursor() as cur:
        cur.execute(
            "DELETE FROM livre_passenger_places WHERE id = %s AND user_id = %s RETURNING id",
            (place_id, str(user["id"])),
        )
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Lugar no encontrado")
    return {"deleted": True}


@router.get("/trips")
def list_trips(limit: int = 50, user: dict = Depends(require_auth)):
    limit = max(1, min(limit, 100))
    with get_cursor() as cur:
        cur.execute(
            """SELECT id, origen, destino, status, service_type_name, final_fare, fare, created_at
               FROM livi_trips
               WHERE user_id = %s
               ORDER BY created_at DESC
               LIMIT %s""",
            (str(user["id"]), limit),
        )
        return {"trips": cur.fetchall()}


@router.get("/coupons")
def list_coupons(user: dict = Depends(require_auth)):
    user_id = str(user["id"])
    with get_cursor() as cur:
        cur.execute(
            """SELECT c.code, c.description, c.expires_at
               FROM livre_coupon_redemptions r JOIN livre_coupons c ON c.code = r.code
               WHERE r.user_id = %s ORDER BY r.redeemed_at DESC""",
            (user_id,),
        )
        redeemed = cur.fetchall()
        cur.execute(
            """SELECT code, description, expires_at FROM livre_coupons
               WHERE active AND (expires_at IS NULL OR expires_at > NOW())
               ORDER BY created_at DESC LIMIT 20"""
        )
        promotions = cur.fetchall()
    return {"redeemed": redeemed, "promotions": promotions}


@router.post("/coupons/redeem")
def redeem_coupon(payload: CouponIn, user: dict = Depends(require_auth)):
    code = normalize_coupon_code(payload.code)
    if not CODE_PATTERN.match(code):
        raise HTTPException(status_code=422, detail="El código tiene un formato no válido")
    user_id = str(user["id"])
    with get_cursor() as cur:
        cur.execute("SELECT * FROM livre_coupons WHERE code = %s FOR UPDATE", (code,))
        row = cur.fetchone()
        cur.execute(
            "SELECT 1 FROM livre_coupon_redemptions WHERE user_id = %s AND code = %s",
            (user_id, code),
        )
        already = cur.fetchone() is not None
        reason = coupon_error(row, already)
        if reason:
            raise HTTPException(status_code=409, detail=reason)
        cur.execute(
            "INSERT INTO livre_coupon_redemptions (user_id, code) VALUES (%s, %s)",
            (user_id, code),
        )
        cur.execute("UPDATE livre_coupons SET used_count = used_count + 1 WHERE code = %s", (code,))
    return {"code": code, "description": row.get("description") or "", "redeemed": True}
