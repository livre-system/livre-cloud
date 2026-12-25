"""Pasajeros y conductores se nombran por el primer nombre, nunca por el apellido."""
import pytest

from app.core.names import display_name, first_name, split_name
from app.mobility import router


@pytest.mark.parametrize("value, expected", [
    ("Ezequiel Perez", "Ezequiel"), ("Perez Ezequiel", "Ezequiel"), ("PEREZ, EZEQUIEL JOSE", "Ezequiel"),
    ("GOMEZ MARIA LAURA", "Maria"), ("José García", "José"), ("roberto", "Roberto"), ("Rosario", "Rosario"),
    ("Nehuén Quilaleo", "Nehuén"), ("Quilaleo Juan", "Juan"), ("Perez Uxue", "Uxue"), ("Uxue", "Uxue"),
    ("Franco Diaz", "Franco"), ("Perez", ""), ("Perez Gomez", ""), ("Perez -", ""), ("", ""), (None, ""), ("+54911", ""),
])
def test_first_name(value, expected):
    assert first_name(value) == expected


def test_display_and_split():
    assert display_name("PEREZ") == "Perez"
    assert split_name("Perez Ezequiel") == ("Ezequiel", "Perez")
    assert split_name("Ana") == ("Ana", "")


def test_driver_app_gets_first_names_only():
    assert router._passenger_first_name("Perez Ezequiel") == "Ezequiel"
    assert router._passenger_first_name("Pasajero web") == "Pasajero web"
    assert router._public_driver_first_name("GOMEZ MARIANO") == "Mariano"
    assert router._driver_first_name(None, {"id": "x", "name": "GOMEZ MARIANO"}) == "Mariano"
    assert router._requested_by({"contact_name": "Perez Ezequiel", "passenger_name": "Rosario"}) == "Ezequiel"
    assert router._requested_by({"contact_name": "Perez -", "passenger_name": "Rosario"}) is None
