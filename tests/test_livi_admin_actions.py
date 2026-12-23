import pytest

from app.chat.livi_admin_actions import _clean_value, _whatsapp_number, propose_edit


def test_whatsapp_number_argentino():
    assert _whatsapp_number("291 400-0000") == "5492914000000"
    assert _whatsapp_number("+54 291 4000000") == "5492914000000"
    assert _whatsapp_number("5492914000000") == "5492914000000"
    assert _whatsapp_number("1234") == ""


def test_clean_values():
    assert _clean_value("plate", "ab 123 cd") == "AB123CD"
    assert _clean_value("bool", "inactivo") is False
    assert _clean_value("bool", "activo") is True
    assert _clean_value("number", "15%") == 15.0
    with pytest.raises(ValueError):
        _clean_value("email", "sin arroba")


def test_campo_no_valido_no_toca_la_base():
    reply, pending = propose_edit({"tipo": "cliente", "buscar": "Juan", "campo": "patente", "valor": "AB123CD"})
    assert pending is None and "puedo cambiar" in reply
