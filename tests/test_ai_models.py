"""Nada pasa por la clave gratis de Gemini y los agentes de voz quedan con el modelo elegido."""
import httpx
import pytest

from app.llm import openai as openai_module
from app.llm.factory import get_llm_provider
from app.voice import agent_models


@pytest.mark.parametrize("asked", ["gemini", "auto", "openai"])
def test_gemini_requests_go_to_openai(monkeypatch, asked):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    assert type(get_llm_provider(asked)).__name__ == "OpenAIProvider"


def test_groq_is_the_backup(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "x")
    assert type(get_llm_provider("gemini")).__name__ == "GroqProvider"


def test_openai_answers_and_reports_errors(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    ok = {"choices": [{"message": {"content": "hola"}}]}
    monkeypatch.setattr(openai_module.httpx, "post", lambda url, **k: httpx.Response(200, json=ok))
    assert get_llm_provider().generate([{"role": "user", "content": "hola"}]) == "hola"
    monkeypatch.setattr(openai_module.httpx, "post", lambda url, **k: httpx.Response(429, text="sin saldo"))
    from app.chat.router import _is_quota_error
    with pytest.raises(RuntimeError) as error:
        get_llm_provider().generate([])
    assert _is_quota_error(error.value)


def test_openai_stream(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    body = 'data: {"choices":[{"delta":{"content":"ho"}}]}\n\ndata: {"choices":[{"delta":{"content":"la"}}]}\n\ndata: [DONE]\n\n'
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=body)))
    monkeypatch.setattr(openai_module.httpx, "stream", client.stream)
    assert "".join(get_llm_provider().generate_stream([])) == "hola"


class _Client:
    def __init__(self, llm):
        self.llm, self.sent = llm, []

    def get(self, url, **k):
        return httpx.Response(200, json={"conversation_config": {"agent": {"prompt": {"llm": self.llm}}}})

    def patch(self, url, json=None, **k):
        self.sent.append((url.rsplit("/", 1)[1], json["conversation_config"]["agent"]["prompt"]["llm"]))
        return httpx.Response(200)


def test_voice_agents_model(monkeypatch):
    for key, value in {"ELEVENLABS_API_KEY": "x", "ELEVENLABS_AGENT_ID": "wa", "PASSENGER_VOICE_AGENT_ID": "pas", "ELEVENLABS_DRIVER_AGENT_ID": "con"}.items():
        monkeypatch.setenv(key, value)
    client = _Client("gemini-2.5-flash")
    agent_models.apply_voice_models(client)
    assert client.sent == [("pas", agent_models.VOICE_LLM), ("con", agent_models.VOICE_LLM)]
    client = _Client(agent_models.VOICE_LLM)
    agent_models.apply_voice_models(client)
    assert client.sent == []
    monkeypatch.setenv("ELEVENLABS_DRIVER_AGENT_ID", "wa")  # compartido con WhatsApp: no se toca
    client = _Client("x")
    agent_models.apply_voice_models(client)
    assert client.sent == [("pas", agent_models.VOICE_LLM)]
