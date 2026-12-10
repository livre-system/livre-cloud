"""Dirección corta para mostrar en todas las apps: "Calle número, Localidad".

No cambia el dato guardado en livi_trips; sólo define cómo se muestra.
Las apps reciben origin_short y destination_short en cada viaje.
"""

import re

_NUMBER = re.compile(r"^\d+[a-zA-Z]?$")
_POSTAL = re.compile(r"^([A-Z]?\d{4}[A-Z]{0,3}|[A-Z]\d{4}[A-Z]{3})$", re.IGNORECASE)
_NOISE = re.compile(r"^(Centro .*|Cuartel .*|Barrio .*|Partido de .*|Municipio .*)$", re.IGNORECASE)
_PARTIDO = re.compile(r"^Partido de\s+", re.IGNORECASE)


def short_address(raw: str | None) -> str:
    text = str(raw or "").strip()
    text = re.sub(r",\s*Argentina$", "", text, flags=re.IGNORECASE).strip()
    if not text:
        return ""
    parts = [re.sub(r"^[A-Z]?\d{4}[A-Z]{0,3}\s+", "", p.strip(), flags=re.IGNORECASE) for p in text.split(",") if p.strip()]
    parts = [p for p in parts if p and not re.match(r"^Provincia de ", p, re.IGNORECASE) and not re.match(r"^Buenos Aires$", p, re.IGNORECASE)]
    if not parts:
        return text
    if _NUMBER.match(parts[0]) and len(parts) > 1:
        street = f"{parts[1]} {parts[0]}"
    elif len(parts) > 1 and _NUMBER.match(parts[1]):
        street = f"{parts[0]} {parts[1]}"
    else:
        street = parts[0]
    street_name = " ".join(street.split(" ")[:-1])
    rest = [
        p for p in parts
        if p not in (street, street_name) and not _NUMBER.match(p) and not _POSTAL.match(p)
        and not re.match(r"^Argentina$", p, re.IGNORECASE)
    ]
    partido = next((p for p in parts if _PARTIDO.match(p)), None)
    city = next(
        (p for p in rest if not _NOISE.match(p) and not re.match(r"^Buenos Aires$", p, re.IGNORECASE)),
        None,
    ) or (_PARTIDO.sub("", partido) if partido else "")
    province = next((p for p in rest if re.match(r"^Buenos Aires$", p, re.IGNORECASE)), None) or (rest[-1] if rest else "")
    return f"{street}, {city}" if city else street
