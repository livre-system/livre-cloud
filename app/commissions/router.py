import os
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.commissions.driver_notices import BA_TZ, _mode, period_for_run, run_period
from app.core.database import get_cursor
from app.crm.router import _require_crm_operator

router = APIRouter(prefix="/crm/driver-commissions", tags=["driver-commissions"])


@router.get("/status")
def driver_commission_status(user: dict = Depends(_require_crm_operator)):
    return {"mode": _mode(), "template": "comision_chofer_quincenal"}


@router.get("/notices")
def driver_commission_notices(
    period_start: str = Query(default="", max_length=10),
    limit: int = Query(default=100, ge=1, le=500),
    user: dict = Depends(_require_crm_operator),
):
    with get_cursor() as db:
        filters, params = [], []
        if period_start:
            filters.append("period_start = %s")
            params.append(date.fromisoformat(period_start))
        where = (" WHERE " + " AND ".join(filters)) if filters else ""
        db.execute(
            f"""SELECT driver_name, period_start, period_end, mode, recipient, trips, total, commission,
                       status, provider_status, error, created_at, sent_at
                FROM livre_driver_commission_notices{where}
                ORDER BY created_at DESC LIMIT %s""",
            (*params, limit),
        )
        rows = db.fetchall()
    return {"items": [
        {**r, "period_start": str(r["period_start"]), "period_end": str(r["period_end"]),
         "total": str(r["total"]), "commission": str(r["commission"]),
         "created_at": r["created_at"].isoformat() if r["created_at"] else None,
         "sent_at": r["sent_at"].isoformat() if r["sent_at"] else None}
        for r in rows
    ]}


@router.post("/run")
def driver_commission_run(
    dry_run: bool = Query(default=True),
    period_start: str = Query(default="", max_length=10),
    period_end: str = Query(default="", max_length=10),
    user: dict = Depends(_require_crm_operator),
):
    if period_start and period_end:
        start, end = date.fromisoformat(period_start), date.fromisoformat(period_end)
    else:
        period = period_for_run(datetime.now(BA_TZ).date())
        if not period:
            return {"items": [], "detail": "Hoy no es día de aviso (1 o 16). Indicá period_start y period_end."}
        start, end = period
    return run_period(start, end, dry_run=dry_run)


@router.get("/diagnostics")
def driver_commission_diagnostics(
    request: Request,
    period_start: str = Query(default="2026-12-01", max_length=10),
    period_end: str = Query(default="2026-12-15", max_length=10),
    list_owners: bool = Query(default=False),
):
    """Solo lectura: conteos para ver qué datos faltan (requiere header x-diagnostics-key).
    Con list_owners=true devuelve los propietarios que recibirían el aviso (nombre, teléfono, monto)."""
    import hmac
    expected = os.getenv("COMMISSION_DIAGNOSTICS_KEY", "")
    if not expected or not hmac.compare_digest(request.headers.get("x-diagnostics-key", ""), expected):
        raise HTTPException(status_code=401, detail="No autorizado")
    start = date.fromisoformat(period_start)
    end = date.fromisoformat(period_end)
    begin = datetime(start.year, start.month, start.day, tzinfo=BA_TZ)
    stop = datetime(end.year, end.month, end.day, tzinfo=BA_TZ)
    from datetime import timedelta
    stop = stop + timedelta(days=1)
    with get_cursor() as db:
        db.execute("SELECT COUNT(*) AS n FROM livre_driver_accounts")
        drivers = db.fetchone()["n"]
        db.execute("SELECT COUNT(DISTINCT driver_user_id) AS n FROM livre_vehicle_driver_assignments WHERE active")
        drivers_with_vehicle = db.fetchone()["n"]
        db.execute("SELECT COUNT(*) AS n, COUNT(DISTINCT driver_user_id) AS d FROM livre_driver_vehicles")
        legacy = db.fetchone()
        db.execute(
            """SELECT COUNT(*) AS n FROM livre_driver_vehicles dv
               JOIN livre_crm_vehicles cv ON UPPER(cv.plate) = UPPER(dv.vehicle_label)
               WHERE cv.owner_id IS NOT NULL"""
        )
        legacy_matched = db.fetchone()["n"]
        db.execute("SELECT COUNT(*) AS n FROM livre_crm_vehicles")
        vehicles = db.fetchone()["n"]
        db.execute("SELECT COUNT(*) AS n FROM livre_crm_vehicles WHERE owner_id IS NOT NULL")
        vehicles_with_owner = db.fetchone()["n"]
        db.execute("SELECT COUNT(*) AS n FROM livre_crm_vehicle_owners")
        owners = db.fetchone()["n"]
        db.execute("SELECT COUNT(*) AS n FROM livre_crm_vehicle_owners WHERE COALESCE(phone, '') <> ''")
        owners_with_phone = db.fetchone()["n"]
        db.execute(
            """SELECT COUNT(*) AS n FROM livi_trips
               WHERE status = 'completed' AND service_type_id = '1'
                 AND COALESCE(updated_at, created_at) >= %s AND COALESCE(updated_at, created_at) < %s""",
            (begin, stop),
        )
        premium_completed = db.fetchone()["n"]
        db.execute(
            """SELECT COUNT(*) AS n FROM livi_trips
               WHERE status = 'completed' AND service_type_id = '1'
                 AND assigned_driver_user_id IS NOT NULL
                 AND COALESCE(updated_at, created_at) >= %s AND COALESCE(updated_at, created_at) < %s""",
            (begin, stop),
        )
        with_driver = db.fetchone()["n"]
        db.execute(
            """SELECT COUNT(*) AS n FROM livi_trips t
               WHERE t.status = 'completed' AND t.service_type_id = '1'
                 AND COALESCE(t.updated_at, t.created_at) >= %s AND COALESCE(t.updated_at, t.created_at) < %s
                 AND (t.vehicle_id IS NOT NULL OR EXISTS (
                      SELECT 1 FROM livre_vehicle_driver_assignments a
                      WHERE a.driver_user_id = t.assigned_driver_user_id AND a.active))""",
            (begin, stop),
        )
        with_vehicle_link = db.fetchone()["n"]
    owners_list = None
    if list_owners:
        from app.commissions.driver_notices import build_owner_summaries
        owners_list = [
            {"name": x["driver_name"], "phone": x["phone"], "trips": x["trips"],
             "total": str(x["total"]), "commission": str(x["commission"])}
            for x in build_owner_summaries(start, end)
        ]
    return {
        "owners_to_notify": owners_list,
        "period": [period_start, period_end],
        "drivers_accounts": drivers,
        "drivers_with_active_vehicle": drivers_with_vehicle,
        "legacy_driver_vehicle_links": legacy["n"],
        "legacy_drivers_with_vehicle": legacy["d"],
        "legacy_links_matched_to_owner": legacy_matched,
        "vehicles": vehicles,
        "vehicles_with_owner": vehicles_with_owner,
        "owners": owners,
        "owners_with_phone": owners_with_phone,
        "premium_completed_trips": premium_completed,
        "premium_trips_with_driver": with_driver,
        "premium_trips_with_vehicle_link": with_vehicle_link,
    }
