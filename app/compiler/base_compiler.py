from datetime import datetime
from zoneinfo import ZoneInfo

_DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")


def compile_base_context(sources: dict) -> dict:
    now = datetime.now(ZoneInfo("America/Argentina/Buenos_Aires"))
    fecha = f"{_DIAS[now.weekday()]} {now:%d/%m/%Y, %H:%M} (hora argentina; para las herramientas, hoy es {now:%Y-%m-%d})"

    return {
        "type": "base",
        "sources": {
            "personal_log": sources.get("personal_log", ""),
            "cognitive_base": sources.get("cognitive_base", ""),
            "destilador": sources.get("destilador", ""),
        },
        "fecha_actual": fecha,
        "compiled_at": now.isoformat(),
    }
