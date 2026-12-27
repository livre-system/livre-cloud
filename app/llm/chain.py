"""Orden de proveedores del servidor: OpenAI (pago) y, si falla, los gratis.

Groq va primero entre los gratis y con dos modelos, porque su cupo es por modelo y uno solo
alcanza para cerca de una consulta del panel por minuto. Gemini queda último: al 27/12/2026
rechaza con HTTP 402 (cuenta sin saldo); si se reactiva, vuelve a servir solo.
DeepSeek no tiene plan gratis permanente ni clave cargada.
"""
import os
from typing import Iterator

from app.llm.provider import LLMProvider

OPENAI_MODEL = os.getenv("LIVI_OPENAI_MODEL", "gpt-6-luna")
GEMINI_MODEL = os.getenv("LLM_MODEL", "gemini-3.1-flash-lite")
# Groq retiró llama-3.3-70b-versatile del plan gratis en agosto de 2026.
GROQ_TOOL_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")


def configured() -> list[tuple[str, str, bool]]:
    from app.llm.gemini import _load_api_keys
    return [
        ("openai", OPENAI_MODEL, bool(os.getenv("OPENAI_API_KEY"))),
        *[("groq", model, bool(os.getenv("GROQ_API_KEY"))) for model in GROQ_TOOL_MODELS],
        ("gemini", GEMINI_MODEL, bool(_load_api_keys())),
    ]


def run_tools(name: str, model: str, system_prompt: str, messages: list[dict], specs: list[dict], execute) -> tuple[str, list[str]]:
    """Devuelve (respuesta, herramientas usadas) con el proveedor pedido."""
    from app.llm.tools_loop import run_openai_compatible, run_openai_responses
    if name == "openai":
        return run_openai_responses(os.getenv("OPENAI_API_KEY"), model, system_prompt, messages, specs, execute)
    if name == "groq":
        return run_openai_compatible("https://api.groq.com/openai/v1/chat/completions", os.getenv("GROQ_API_KEY"),
                                     model, system_prompt, messages, specs, execute)
    from app.llm.gemini import generate_with_tools
    used: list[str] = []

    def tracked(tool: str, args: dict) -> str:
        used.append(tool)
        return execute(tool, args)
    return generate_with_tools(system_prompt, messages, specs, tracked, model=model), used


def _build(name: str) -> LLMProvider:
    if name == "openai":
        from app.llm.openai import OpenAIProvider
        return OpenAIProvider()
    if name == "gemini":
        from app.llm.gemini import GeminiProvider
        return GeminiProvider()
    from app.llm.groq import GroqProvider
    return GroqProvider()


class ChainProvider(LLMProvider):
    """Prueba cada proveedor en orden y pasa al siguiente si falla."""

    def _names(self) -> list[str]:
        return list(dict.fromkeys(name for name, _, ready in configured() if ready))

    def generate(self, messages: list[dict]) -> str:
        last_error = None
        for name in self._names():
            try:
                return _build(name).generate(messages)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
        raise RuntimeError(f"Ningún proveedor respondió: {last_error}")

    def generate_stream(self, messages: list[dict]) -> Iterator[str]:
        last_error = None
        for name in self._names():
            sent = False
            try:
                for text in _build(name).generate_stream(messages):
                    sent = True
                    yield text
                return
            except Exception as exc:  # noqa: BLE001
                if sent:  # ya salió media respuesta: repetirla con otro la duplicaría
                    raise RuntimeError("Se cortó la respuesta") from exc
                last_error = exc
        raise RuntimeError(f"Ningún proveedor respondió: {last_error}")
