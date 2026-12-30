"""Geocodificación y distancia vial para cotizaciones locales."""

import logging
import os
import re
from urllib.parse import quote_plus

GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "")
GOOGLE_GEOCODING_URL = "https://maps.googleapis.com/maps/api/geocode/json"
GOOGLE_ROUTES_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
OSRM_ROUTE_URL = "https://router.project-osrm.org/route/v1/driving"

log = logging.getLogger("uvicorn.error")


class GeocodingError(RuntimeError):
    """La dirección o la ruta no pudo resolverse de forma segura."""


def parse_geocode_response(data: dict, requested_address: str = "") -> dict:
    """Extrae coordenadas y rechaza resultados que no respetan el número."""
    status = data.get("status")
    results = data.get("results") or []

    if status == "ZERO_RESULTS" or not results:
        raise GeocodingError("dirección no encontrada")
    if status != "OK":
        raise GeocodingError(f"error de geocodificación: {status or 'desconocido'}")
    requested_number = re.search(r"\b(\d{1,5})\b", requested_address or "")
    if len(results) != 1:
        # Varios resultados: sirve si uno solo tiene la altura pedida.
        if requested_number:
            same = [r for r in results if re.search(rf"\b{requested_number.group(1)}\b", r.get("formatted_address", ""))]
            if len(same) == 1:
                results = same
        if len(results) != 1:
            raise GeocodingError("resultados ambiguos para la dirección")

    result = results[0]
    returned_number = re.search(r"\b(\d{1,5})\b", result.get("formatted_address", ""))
    if requested_number and not returned_number:
        raise GeocodingError("el mapa no confirmó la altura solicitada")
    if requested_number and returned_number and requested_number.group(1) != returned_number.group(1):
        raise GeocodingError("el mapa devolvió otra altura para la dirección")
    location = (result.get("geometry") or {}).get("location") or {}
    if "lat" not in location or "lng" not in location:
        raise GeocodingError("la respuesta no contiene coordenadas")

    return {
        "latitude": float(location["lat"]),
        "longitude": float(location["lng"]),
        "placeId": result.get("place_id"),
        "formatted_address": result.get("formatted_address", ""),
    }


def geocode_address(address: str) -> dict:
    """Convierte una dirección escrita en coordenadas de Bahía Blanca.

    Google sigue siendo la fuente principal. Nominatim es el fallback
    verificable cuando Google no encuentra una dirección local.
    """
    if not GOOGLE_MAPS_API_KEY:
        found = _from_main_suite("/mobility/geocode", address)
        if found and "latitude" in found:
            return {key: found[key] for key in ("latitude", "longitude", "formatted_address") if key in found}
        # Sin Google se usa el mapa abierto, que resuelve las direcciones con altura.
        from app.integrations.nominatim import geocode_address as nominatim_geocode
        try:
            return nominatim_geocode(address)
        except Exception as exc:
            raise GeocodingError(f"dirección no encontrada: {exc}") from exc

    query = f"{address}, Bahía Blanca, Buenos Aires, Argentina"
    try:
        import httpx

        response = httpx.get(
            f"{GOOGLE_GEOCODING_URL}?address={quote_plus(query)}&language=es&region=ar&key={GOOGLE_MAPS_API_KEY}",
            timeout=15,
        )
        response.raise_for_status()
        return parse_geocode_response(response.json(), address)
    except GeocodingError as exc:
        from app.integrations.nominatim import geocode_address as nominatim_geocode
        try:
            return nominatim_geocode(address)
        except Exception:
            pass
        nearby = _geocode_nearby_number(address)
        if nearby:
            return nearby
        log.warning("geocode_failed reason=%s", exc)
        raise exc
    except Exception as exc:
        log.warning("geocode_google_error %s", str(exc).replace(GOOGLE_MAPS_API_KEY or "-", "***")[:300])
        raise GeocodingError(f"no se pudo geocodificar la dirección: {exc}") from exc


# Alturas vecinas (misma vereda primero) para cuando el mapa no tiene cargado
# ese número exacto: la cuadra es la misma, la diferencia es de pocos metros.
_NEARBY_OFFSETS = (2, -2, 4, -4, 6, -6, 10, -10)


def _geocode_nearby_number(address: str) -> dict | None:
    match = re.search(r"\b(\d{1,5})\b", address or "")
    if not match:
        return None
    number = int(match.group(1))
    import httpx

    for offset in _NEARBY_OFFSETS:
        candidate_number = number + offset
        if candidate_number <= 0:
            continue
        candidate = address[:match.start(1)] + str(candidate_number) + address[match.end(1):]
        query = f"{candidate}, Bahía Blanca, Buenos Aires, Argentina"
        try:
            response = httpx.get(
                f"{GOOGLE_GEOCODING_URL}?address={quote_plus(query)}&language=es&region=ar&key={GOOGLE_MAPS_API_KEY}",
                timeout=10,
            )
            response.raise_for_status()
            found = parse_geocode_response(response.json(), candidate)
        except Exception:
            continue
        log.info("geocode_nearby requested=%s used_offset=%s", number, offset)
        # Se conserva la dirección que escribió el pasajero.
        return {**found, "formatted_address": address, "approximate": True}
    return None


def _from_main_suite(path: str, address: str) -> dict | None:
    """En la demo: resuelve la dirección con la suite real, que tiene el mapa de Google."""
    from app import demo
    base = os.getenv("LIVRE_DEMO_MAIN_URL", "").strip().rstrip("/")
    if not demo.enabled() or not base:
        return None
    import httpx
    try:
        response = httpx.get(base + path, params={"address": address}, timeout=8)
        response.raise_for_status()
        return response.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("geocode_main_suite_error path=%s %s", path, type(exc).__name__)
        return None


def geocode_suggestions(address: str) -> list[dict]:
    """Devuelve candidatos de Google aunque no confirme la altura."""
    if not address.strip():
        return []
    if not GOOGLE_MAPS_API_KEY:
        return (_from_main_suite("/mobility/geocode/suggestions", address) or {}).get("suggestions") or []
    import httpx
    query = f"{address}, Bahía Blanca, Buenos Aires, Argentina"
    response = httpx.get(
        f"{GOOGLE_GEOCODING_URL}?address={quote_plus(query)}&language=es&region=ar&key={GOOGLE_MAPS_API_KEY}",
        timeout=15,
    )
    response.raise_for_status()
    google_status = (response.json() or {}).get("status")
    if google_status not in ("OK", "ZERO_RESULTS"):
        log.warning("geocode_suggestions_google_status=%s message=%s", google_status, str((response.json() or {}).get("error_message") or "")[:200])
    output = []
    for result in (response.json().get("results") or [])[:5]:
        location = (result.get("geometry") or {}).get("location") or {}
        if "lat" not in location or "lng" not in location:
            continue
        parts = {t: c.get("long_name") for c in (result.get("address_components") or []) for t in (c.get("types") or [])}
        output.append({
            "latitude": float(location["lat"]),
            "longitude": float(location["lng"]),
            "formatted_address": result.get("formatted_address", address.strip()),
            "label": _short_label(parts.get("route"), parts.get("street_number"), parts.get("locality") or parts.get("sublocality"))
            or _label_with_number(result.get("formatted_address"), parts.get("locality")),
            "placeId": result.get("place_id"),
        })
    if not output:
        try:
            fallback = httpx.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": f"{address}, Bahía Blanca, Buenos Aires, Argentina", "format": "jsonv2", "limit": 5,
                        "countrycodes": "ar", "addressdetails": 1},
                headers={"User-Agent": "LivreCloud/1.0"},
                timeout=15,
            ).json()
        except Exception as exc:  # noqa: BLE001
            log.warning("geocode_suggestions_fallback_error %s", type(exc).__name__)
            fallback = []
        for result in fallback if isinstance(fallback, list) else []:
            a = result.get("address") or {}
            output.append({
                "latitude": float(result["lat"]),
                "longitude": float(result["lon"]),
                "formatted_address": result.get("display_name", address.strip()),
                "label": _short_label(a.get("road") or a.get("pedestrian"), a.get("house_number"),
                                      a.get("city") or a.get("town") or a.get("village")),
                "placeId": None,
                "approximate": True,
            })
    # Sin repetidos: la misma calle y altura aparece una sola vez.
    seen, unique = set(), []
    for item in output:
        key = (item.get("label") or item["formatted_address"]).casefold()
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _short_label(road: str | None, number: str | None, city: str | None) -> str | None:
    """«Gorriti 122, Bahía Blanca»: lo que el pasajero reconoce, sin barrio ni código postal."""
    if not road:
        return None
    street = f"{road} {number}".strip() if number else road
    return f"{street}, {city or 'Bahía Blanca'}"


def _label_with_number(formatted: str | None, city: str | None) -> str | None:
    """«Brown, 1700, B8000 Bahía Blanca»: Google a veces separa la altura; sin esto se perdía."""
    parts = [part.strip() for part in str(formatted or "").split(",")]
    if len(parts) >= 3 and parts[0] and parts[1].isdigit():
        return _short_label(parts[0], parts[1], city)
    return None


def route_distance_km(origin: dict, destination: dict) -> float:
    """Obtiene distancia vial con Routes API; usa OSRM si Google rechaza la solicitud."""
    if not GOOGLE_MAPS_API_KEY:
        return _osrm_route_distance_km(origin, destination)
    try:
        import httpx

        body = {
            "origin": {"location": {"latLng": {"latitude": origin["latitude"], "longitude": origin["longitude"]}}},
            "destination": {"location": {"latLng": {"latitude": destination["latitude"], "longitude": destination["longitude"]}}},
            "travelMode": "DRIVE",
            "languageCode": "es-AR",
            "regionCode": "AR",
        }
        response = httpx.post(
            GOOGLE_ROUTES_URL,
            json=body,
            headers={
                "X-Goog-Api-Key": GOOGLE_MAPS_API_KEY,
                "X-Goog-FieldMask": "routes.distanceMeters",
            },
            timeout=15,
        )
        if response.status_code >= 400:
            raise GeocodingError(f"error de rutas: HTTP {response.status_code}")
        data = response.json()
        routes = data.get("routes") or []
        meters = routes[0].get("distanceMeters") if routes else None
        if not meters or meters <= 0:
            raise GeocodingError("la ruta no contiene una distancia válida")
        return meters / 1000
    except GeocodingError:
        return _osrm_route_distance_km(origin, destination)
    except Exception as exc:
        raise GeocodingError(f"no se pudo calcular la distancia: {exc}") from exc


def route_geometry(origin: dict, destination: dict) -> dict:
    """Devuelve la geometría vial GeoJSON y sus métricas desde OSRM.

    Se llama únicamente con coordenadas ya verificadas por Livre Cloud; el
    navegador nunca contacta directamente al proveedor de mapas.
    """
    try:
        import httpx

        coordinates = (
            f"{origin['longitude']},{origin['latitude']};"
            f"{destination['longitude']},{destination['latitude']}"
        )
        response = httpx.get(
            f"{OSRM_ROUTE_URL}/{coordinates}",
            params={"overview": "full", "geometries": "geojson", "steps": "false"},
            headers={"User-Agent": "LivreCloud/1.0"},
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()
        route = (data.get("routes") or [{}])[0]
        geometry = route.get("geometry") or {}
        coordinates_out = geometry.get("coordinates") or []
        if data.get("code") != "Ok" or len(coordinates_out) < 2:
            raise GeocodingError("la ruta no contiene una geometría válida")
        return {
            "coordinates": coordinates_out,
            "distance_km": float(route["distance"]) / 1000,
            "duration_min": float(route["duration"]) / 60,
        }
    except GeocodingError:
        raise
    except Exception as exc:
        raise GeocodingError(f"no se pudo obtener la geometría vial: {exc}") from exc


def _osrm_route_distance_km(origin: dict, destination: dict) -> float:
    """Fallback de distancia vial basado en las coordenadas ya verificadas."""
    try:
        import httpx

        coordinates = (
            f"{origin['longitude']},{origin['latitude']};"
            f"{destination['longitude']},{destination['latitude']}"
        )
        response = httpx.get(
            f"{OSRM_ROUTE_URL}/{coordinates}",
            params={"overview": "false"},
            headers={"User-Agent": "LivreCloud/1.0"},
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()
        route = (data.get("routes") or [{}])[0]
        meters = route.get("distance")
        if data.get("code") != "Ok" or not meters or meters <= 0:
            raise GeocodingError("no se pudo calcular la distancia vial")
        return meters / 1000
    except GeocodingError:
        raise
    except Exception as exc:
        raise GeocodingError(f"no se pudo calcular la distancia vial: {exc}") from exc
