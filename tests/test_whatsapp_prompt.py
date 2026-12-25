"""El guion de WhatsApp es uno solo y respeta el orden: origen, destino, quién espera, precio."""
import re
from pathlib import Path

from app.voice import whatsapp_prompt as wp

ROOT = Path(__file__).resolve().parents[1]


def test_order_origin_destination_who_price():
    steps = [wp.PROMPT.index(x) for x in ("Paso 1. Origen", "Paso 2. Destino", "Paso 3. Quién espera", "Paso 4. Precio", "Paso 5. Confirmar")]
    assert steps == sorted(steps)
    greeting = wp.PROMPT[steps[0]:steps[1]]
    assert "soy Livi. ¿Desde dónde salís?" in greeting
    assert "No pongas esquinas" in greeting
    assert "espera el auto" not in greeting
    assert wp.PROMPT.count("¿Quién espera el auto?") == 1


def test_no_old_questions():
    for old in ("para vos o para otra persona", "persona que viaja", "¿En qué puedo ayudarte?"):
        assert old not in wp.PROMPT


def test_only_known_variables():
    assert set(re.findall(r"{{(.*?)}}", wp.PROMPT)) == {"livre_passenger_name", "system__caller_id"}


def test_nobody_else_writes_the_whatsapp_prompt():
    for f in (ROOT / "app").rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        assert "LIVRE-WHATSAPP-DATOS" not in text and "LIVRE-OPEN-TRIP-RULES" not in text, f


class _Resp:
    status_code, text = 200, ""

    def __init__(self, data=None):
        self._d = data

    def json(self):
        return self._d


class _Client:
    def __init__(self, prompt):
        self.prompt, self.sent = prompt, []

    def get(self, *a, **k):
        return _Resp({"conversation_config": {"agent": {"prompt": self.prompt}}})

    def patch(self, *a, json=None, **k):
        self.sent.append(json["conversation_config"]["agent"]["prompt"])
        return _Resp()


def test_replaces_whole_prompt_once(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "x")
    monkeypatch.setenv("ELEVENLABS_AGENT_ID", "a")
    client = _Client({"prompt": "viejo", "temperature": 1.0})
    wp.apply_whatsapp_prompt(client)
    assert client.sent == [{"prompt": wp.PROMPT, "temperature": wp.TEMPERATURE}]
    client = _Client(client.sent[0])
    wp.apply_whatsapp_prompt(client)
    assert client.sent == []
