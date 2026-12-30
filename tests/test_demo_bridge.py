"""El puente con la demo sólo atiende a los teléfonos de prueba; para el resto no hace nada."""
import asyncio

from starlette.requests import Request

from app.demo import bridge


def _request(path, body=b"{}", headers=()):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    return Request({"type": "http", "method": "POST", "path": path, "query_string": b"", "headers": list(headers), "scheme": "http",
                    "server": ("x", 80), "client": ("x", 1)}, receive)


def _configure(monkeypatch, numbers="+54 9 291 555-0001"):
    monkeypatch.delenv("LIVRE_DEMO", raising=False)
    monkeypatch.setenv("LIVRE_DEMO_TESTERS", numbers)
    monkeypatch.setenv("LIVRE_DEMO_URL", "http://demo.invalid")
    monkeypatch.setenv("LIVRE_DEMO_RELAY_SECRET", "s")
    monkeypatch.setattr(bridge, "_registered_testers", lambda: frozenset())
    bridge._verdicts.clear()


def test_sin_configurar_no_hace_nada(monkeypatch):
    for name in ("LIVRE_DEMO_TESTERS", "LIVRE_DEMO_URL", "LIVRE_DEMO_RELAY_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert asyncio.run(bridge.divert(_request("/elevenlabs/trip"))) is None


def test_cliente_comun_sigue_en_la_suite_real(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr("app.voice.elevenlabs_trip.resolve_passenger", lambda body, headers=None: ("5492915559999", "+5492915559999", "c1"))
    assert asyncio.run(bridge.divert(_request("/elevenlabs/trip", b'{"conversation_id":"c1"}'))) is None


def test_telefono_de_prueba_nunca_cae_en_la_real(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr("app.voice.elevenlabs_trip.resolve_passenger", lambda body, headers=None: ("5492915550001", "+5492915550001", "c2"))
    response = asyncio.run(bridge.divert(_request("/elevenlabs/trip", b'{"conversation_id":"c2"}')))
    assert response is not None and "no est" in response.body.decode()


def test_si_falla_la_revision_atiende_la_real(monkeypatch):
    _configure(monkeypatch)
    assert asyncio.run(bridge.divert(_request("/elevenlabs/trip", b"no es json"))) is None


def test_numeros_se_comparan_por_los_ultimos_diez_digitos(monkeypatch):
    _configure(monkeypatch, "2915550001, , 123")
    assert bridge.testers() == frozenset({"2915550001"})
    assert bridge.is_tester("+5492915550001") and not bridge.is_tester("", None, "5492915550002")


def _said(monkeypatch, *messages):
    class Reply:
        def raise_for_status(self): pass
        def json(self): return {"transcript": [{"role": "agent", "message": "demo"}] + [{"role": "user", "message": m} for m in messages]}
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setattr(bridge.httpx, "get", lambda *a, **k: Reply())


def test_la_palabra_demo_anota_y_desvia(monkeypatch):
    _configure(monkeypatch)
    added = []
    monkeypatch.setattr(bridge, "_add_tester", lambda phone: added.append(phone) or True)
    monkeypatch.setattr("app.voice.elevenlabs_trip.resolve_passenger", lambda body, headers=None: ("5492915559999", "+5492915559999", "conv_1"))
    _said(monkeypatch, "Hola, quiero pedir un viaje de demo")
    assert bridge._tester_phone({"conversation_id": "conv_1"}, {}, "/elevenlabs/quote") == "5492915559999" and added


def test_sin_la_palabra_queda_en_la_real(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(bridge, "_add_tester", lambda phone: (_ for _ in ()).throw(AssertionError))
    monkeypatch.setattr("app.voice.elevenlabs_trip.resolve_passenger", lambda body, headers=None: ("5492915559999", "+5492915559999", "conv_2"))
    _said(monkeypatch, "Hola, un auto a Alsina 65", "¿hay mucha demora?")
    assert bridge._tester_phone({"conversation_id": "conv_2"}, {}, "/elevenlabs/quote") == ""


def test_la_palabra_puede_llegar_despues_si_la_charla_estaba_vacia(monkeypatch):
    _configure(monkeypatch)
    _said(monkeypatch)
    assert bridge._said_demo("conv_3") is None


def test_numero_entero_en_la_demo(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setenv("LIVRE_DEMO_ALL", "1")
    monkeypatch.setattr(bridge, "_add_tester", lambda phone: phone != "5492915558888")
    monkeypatch.setattr("app.voice.elevenlabs_trip.resolve_passenger", lambda body, headers=None: (body["u"], body["u"], body["conversation_id"]))
    ask = lambda user, conversation: bridge._tester_phone({"conversation_id": conversation, "u": user}, {}, "/elevenlabs/quote")
    assert ask("5492915559999", "conv_7") == "5492915559999"
    assert ask("5492915558888", "conv_8") == ""  # tiene un viaje real en curso
    assert ask("5492915559999", "panel_1") == ""  # no es un chat ni una llamada
