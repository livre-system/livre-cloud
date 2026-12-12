from datetime import date
from decimal import Decimal

from app.commissions import driver_notices as dn


def test_period_on_day_1_covers_16_to_end_of_previous_month():
    assert dn.period_for_run(date(2026, 12, 1)) == (date(2026, 11, 16), date(2026, 11, 30))


def test_period_on_day_16_covers_1_to_15():
    assert dn.period_for_run(date(2026, 12, 16)) == (date(2026, 12, 1), date(2026, 12, 15))


def test_no_period_on_other_days():
    assert dn.period_for_run(date(2026, 12, 10)) is None


def test_period_label_and_money_format():
    assert dn.period_label(date(2026, 12, 1), date(2026, 12, 15)) == "del 1 al 15 de diciembre"
    assert dn.period_label(date(2026, 11, 16), date(2026, 12, 15)) == "del 16 de noviembre al 15 de diciembre"
    assert dn._money(Decimal("25000")) == "$25.000"
    assert dn._money(Decimal("3750.4")) == "$3.750"


def test_off_mode_never_sends_or_claims(monkeypatch):
    monkeypatch.setenv("DRIVER_COMMISSION_MODE", "off")
    monkeypatch.setattr(dn, "build_driver_summaries", lambda s, e: [{
        "driver_user_id": "d1", "driver_name": "Juan", "phone": "+5491100000000",
        "trips": 5, "total": Decimal("25000"), "commission": Decimal("3750.00")}])
    sent = []
    monkeypatch.setattr(dn, "_send_template", lambda *a, **k: sent.append(a) or 200)
    result = dn.run_period(date(2026, 12, 1), date(2026, 12, 15))
    assert sent == []
    assert result["items"][0]["status"] == "off"


def test_dry_run_lists_drivers_without_sending(monkeypatch):
    monkeypatch.setattr(dn, "build_driver_summaries", lambda s, e: [{
        "driver_user_id": "d1", "driver_name": "Juan", "phone": "",
        "trips": 2, "total": Decimal("10000"), "commission": Decimal("1500.00")}])
    monkeypatch.setattr(dn, "_send_template", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no debe enviar")))
    result = dn.run_period(date(2026, 12, 1), date(2026, 12, 15), mode="live", dry_run=True)
    assert result["items"][0]["status"] == "dry_run"


def test_one_off_run_waits_for_configured_time(monkeypatch):
    from datetime import datetime
    monkeypatch.setenv("DRIVER_COMMISSION_RUN_AT", "2026-12-12T16:30")
    monkeypatch.setattr(dn, "_ONE_OFF_DONE", False)
    before = datetime(2026, 12, 12, 16, 24, tzinfo=dn.BA_TZ)
    after = datetime(2026, 12, 12, 16, 31, tzinfo=dn.BA_TZ)
    assert dn.one_off_period_due(before) is None
    assert dn.one_off_period_due(after) == (date(2026, 12, 1), date(2026, 12, 15))
