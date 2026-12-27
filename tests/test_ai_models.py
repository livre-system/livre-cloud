"""Orden de proveedores (OpenAI, Groq, Gemini) y modelo de los agentes de voz."""
import copy

import httpx
import pytest

from app.llm import chain, tools_loop
from app.llm import openai as openai_module
from app.llm.factory import get_llm_provider
from app.voice import agent_models


class _Fake:
    def __init__(self, name, log, fail, cut=False):
        self.name, self.log, self.fail, self.cut = name, log, fail, cut

    def generate(self, messages):
        self.log.append(self.name)
        if self.name in self.fail:
            raise httpx.ConnectError("caído")
        return self.name

    def generate_stream(self, messages):
        self.log.append(self.name)
        if self.cut:
            yield "med"
        if self.name in self.fail:
            raise RuntimeError("caído")
        yield self.name


@pytest.fixture
def keys(monkeypatch):
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY"):
        monkeypatch.setenv(key, "x")


@pytest.mark.parametrize("fail,tried", [
    ((), ["openai"]), (("openai",), ["openai", "groq"]), (("openai", "groq"), ["openai", "groq", "gemini"]),
])
@pytest.mark.parametrize("asked", ["gemini", "auto", "openai"])
def test_order_of_providers(monkeypatch, keys, asked, fail, tried):
    log = []
    monkeypatch.setattr(chain, "_build", lambda name: _Fake(name, log, fail))
    assert get_llm_provider(asked).generate([]) == tried[-1]
    assert log == tried
    log.clear()
    assert "".join(get_llm_provider(asked).generate_stream([])) == tried[-1]
    assert log == tried


def test_stream_is_not_repeated_when_cut(monkeypatch, keys):
    log = []
    monkeypatch.setattr(chain, "_build", lambda name: _Fake(name, log, ("openai",), cut=True))
    with pytest.raises(RuntimeError):
        list(get_llm_provider().generate_stream([]))
    assert log == ["openai"]


def test_openai_stream(monkeypatch, keys):
    body = 'data: {"choices":[{"delta":{"content":"ho"}}]}\n\ndata: {"choices":[{"delta":{"content":"la"}}]}\n\ndata: [DONE]\n\n'
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=body)))
    monkeypatch.setattr(openai_module.httpx, "stream", client.stream)
    assert "".join(get_llm_provider().generate_stream([])) == "hola"


def test_responses_tool_loop(monkeypatch):
    call = {"type": "function_call", "call_id": "c1", "name": "ver", "arguments": '{"id": 5}'}
    thought = {"type": "reasoning", "id": "r1", "encrypted_content": "zz"}
    answers = [[thought, call], [{"type": "message", "content": [{"type": "output_text", "text": "Listo"}]}]]
    sent = []

    def post(url, headers, json, timeout):  # noqa: A002
        sent.append(copy.deepcopy(json))
        return httpx.Response(200, json={"output": answers[len(sent) - 1]})
    monkeypatch.setattr(tools_loop.httpx, "post", post)
    ran = []
    specs = [{"name": "ver", "description": "d", "parameters": {"type": "OBJECT", "properties": {}}}]
    reply = tools_loop.run_openai_responses("k", "m", "sys", [{"role": "user", "content": "hola"}], specs, lambda n, a: ran.append((n, a)) or "ok")
    assert reply == ("Listo", ["ver"]) and ran == [("ver", {"id": 5})]
    assert sent[1]["input"][1:] == [thought, call, {"type": "function_call_output", "call_id": "c1", "output": "ok"}]


def test_gemini_key_never_in_errors(monkeypatch, keys):
    from app.llm import gemini
    monkeypatch.setenv("GEMINI_API_KEY", "clave-secreta")
    monkeypatch.setattr(gemini.httpx, "post", lambda url, **k: httpx.Response(400, request=httpx.Request("POST", url)))
    with pytest.raises(RuntimeError) as error:
        gemini.generate_with_tools("s", [], [], None)
    assert "clave-secreta" not in str(error.value)


def test_groq_accepts_missing_optional_data(monkeypatch):
    call = {"id": "c", "function": {"name": "ver", "arguments": '{"id": 5, "chofer": null}'}}
    answers = [{"content": None, "tool_calls": [call]}, {"content": "Listo"}]
    sent, ran = [], []

    def post(url, headers, json, timeout):  # noqa: A002
        sent.append(json)
        return httpx.Response(200, json={"choices": [{"message": answers[len(sent) - 1]}]})
    monkeypatch.setattr(tools_loop.httpx, "post", post)
    specs = [{"name": "ver", "description": "d", "parameters": {"type": "OBJECT", "required": ["id"], "properties": {"id": {"type": "INTEGER"}, "chofer": {"type": "STRING"}}}}]
    tools_loop.run_openai_compatible("u", "k", "m", "s", [], specs, lambda n, a: ran.append(a) or "ok")
    props = sent[0]["tools"][0]["function"]["parameters"]["properties"]
    assert props == {"id": {"type": "integer"}, "chofer": {"type": ["string", "null"]}} and ran == [{"id": 5}]
    assert specs[0]["parameters"]["properties"]["chofer"] == {"type": "STRING"}


class _Client:
    def __init__(self, llm):
        self.llm, self.sent = llm, []

    def get(self, url, **k):
        return httpx.Response(200, json={"conversation_config": {"agent": {"prompt": {"llm": self.llm, "reasoning_effort": agent_models.REASONING}}}})

    def patch(self, url, json=None, **k):
        self.sent.append((url.rsplit("/", 1)[1], json["conversation_config"]["agent"]["prompt"]["llm"]))
        return httpx.Response(200)


def test_voice_agents_model(monkeypatch):
    for key, value in {"ELEVENLABS_API_KEY": "x", "ELEVENLABS_AGENT_ID": "wa", "PASSENGER_VOICE_AGENT_ID": "pas", "ELEVENLABS_DRIVER_AGENT_ID": "con", "ELEVENLABS_DASHBOARD_AGENT_ID": "pan"}.items():
        monkeypatch.setenv(key, value)
    client = _Client("gemini-2.5-flash")
    agent_models.apply_voice_models(client)
    assert client.sent == [("pas", agent_models.VOICE_LLM), ("con", agent_models.VOICE_LLM), ("pan", agent_models.VOICE_LLM)]
    client = _Client(agent_models.VOICE_LLM)
    agent_models.apply_voice_models(client)
    assert client.sent == []
    monkeypatch.setenv("ELEVENLABS_DRIVER_AGENT_ID", "wa")  # compartido con WhatsApp: no se toca
    client = _Client("x")
    agent_models.apply_voice_models(client)
    assert client.sent == [("pas", agent_models.VOICE_LLM), ("pan", agent_models.VOICE_LLM)]
