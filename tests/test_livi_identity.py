from app.chat import operational as chat_router
from app.chat.operational import _address_variants, _fuzzy_name_match, _person_search_words, _safe_person_label


def test_fuzzy_name_match_accepts_reasonable_typo_and_reordered_name():
    assert _fuzzy_name_match("Fabio Perz", "PEREZ FABIO ARIEL") is True


def test_fuzzy_name_match_rejects_unrelated_person():
    assert _fuzzy_name_match("Fabio Perz", "María Gómez") is False


def test_livi_address_variants_cover_common_lainez_typo():
    assert "lainez 871" in _address_variants("laínz 871")


def test_livi_person_search_words_ignore_operational_question_noise():
    assert _person_search_words("qué viajes hizo Fabio Pérez?") == ["fabio", "perez"]
    assert _person_search_words("Fabio Pérez es chofer?") == ["fabio", "perez"]


def test_livi_masks_phone_like_passenger_labels_and_hides_synthetic_web_label():
    assert _safe_person_label("5492915650870") == "54*********70"
    assert _safe_person_label("Pasajero web") == "—"


def test_livi_quotes_trip_price_instead_of_searching_existing_trip(monkeypatch):
    def fake_quote_trip(payload, request=None):
        assert payload.origin == "tucuman 151"
        assert payload.destination == "lainez 871"
        return {
            "origin": "Tucumán 151",
            "destination": "Láinez 871",
            "distance_km": 4.25,
            "options": [
                {"service_type_id": 1, "name": "Livre Express", "fare": 7000, "currency": "ARS", "payment_label": "Efectivo al conductor"},
                {"service_type_id": 2, "name": "Livre Ahorro", "fare": 5250, "currency": "ARS", "payment_label": "Mercado Pago al solicitar"},
            ],
        }

    monkeypatch.setattr(chat_router, "quote_trip", fake_quote_trip)

    reply = chat_router._direct_operational_reply("cuanto sale viaje desde tucuman 151 hasta lainez 871")

    assert reply is not None
    assert "Tucumán 151 → Láinez 871" in reply
    assert "Livre Express" in reply
    assert "$7000" in reply
    assert "Livre Ahorro" in reply
    assert "$5250" in reply
    assert "no tengo registro" not in reply.casefold()


def test_livi_operational_context_resolves_follow_up_last_trip(monkeypatch):
    class FakeCursor:
        def execute(self, sql, *args):
            if "livre_crm_passengers" in sql:
                self.rows = [{"id": 1, "first_name": "Fabio", "last_name": "Perez", "phone": "5492915650870", "whatsapp_user": None}]
            elif "livre_driver_accounts" in sql:
                self.rows = []
            else:
                self.rows = [{"id": 577, "status": "completed", "passenger_name": "Fabio Perez", "whatsapp_user": None, "origen": "Tucuman 151", "destino": "Lainez 871", "driver_name": "PEREZ FABIO ARIEL", "fare": 11090, "tracking_message_status": "delivered", "tracking_message_sent_at": None, "created_at": "2026-11-30", "updated_at": "2026-11-30"}]
        def fetchall(self): return self.rows
        def fetchone(self): return self.rows[0] if self.rows else None

    class FakeContext:
        def __enter__(self): return FakeCursor()
        def __exit__(self, *args): pass

    monkeypatch.setattr(chat_router, "get_cursor", lambda: FakeContext())
    first = chat_router._direct_operational_reply("quién es Fabio Pérez")
    follow_up = chat_router._direct_operational_reply("¿y cuál fue su último viaje?")
    assert first is not None
    assert follow_up is not None
    assert "Viaje 577" in follow_up
