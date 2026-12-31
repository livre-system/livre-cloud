from datetime import date, datetime, timezone

from app.chat.operational import _STATUS_ES, _pesos
from app.mobility.router import CLOSURE_STREET_TRIPS_SQL, _history_bounds


def test_el_dia_del_chofer_es_el_de_argentina():
    start, end = _history_bounds(date(2026, 12, 30), date(2026, 12, 30))
    at_23_local = datetime(2026, 12, 31, 2, 0, tzinfo=timezone.utc)
    assert start <= at_23_local < end
    assert end == datetime(2026, 12, 31, 3, 0, tzinfo=timezone.utc)
    assert CLOSURE_STREET_TRIPS_SQL.count("America/Argentina/Buenos_Aires") == 2


def test_livi_dice_estado_y_precio_como_los_ve_el_cliente():
    assert _STATUS_ES["searching"] == "buscando chofer"
    assert _pesos(6776) == "$6.776" and _pesos(None) == "—"


def test_livi_sabe_que_dia_es_en_argentina():
    from zoneinfo import ZoneInfo

    from app.compiler.base_compiler import compile_base_context
    today = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires")).strftime("%Y-%m-%d")
    assert f"hoy es {today}" in compile_base_context({})["fecha_actual"]


def test_el_cierre_acepta_identificador_numerico_o_uuid():
    from app.mobility.schemas import DriverShiftClosure
    assert DriverShiftClosure(id=7, closure_date=date(2026, 12, 30), trip_count=3).id == "7"
