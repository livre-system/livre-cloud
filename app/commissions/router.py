from datetime import date, datetime

from fastapi import APIRouter, Depends, Query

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
