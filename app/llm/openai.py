import json
import os
from typing import Iterator

import httpx

from app.llm.provider import LLMProvider

OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_MODEL = "gpt-4.1-mini"


class OpenAIProvider(LLMProvider):
    """Los errores salen como RuntimeError: el chat los usa para pasar al respaldo (Groq)."""

    def __init__(self):
        self.api_key = os.getenv("OPENAI_API_KEY")
        self.model = os.getenv("OPENAI_MODEL", DEFAULT_MODEL)
        if not self.api_key:
            raise RuntimeError("No hay OPENAI_API_KEY definida en las variables de entorno")

    def _request(self, messages: list[dict], stream: bool) -> dict:
        return {
            "url": OPENAI_API_URL,
            "headers": {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            "json": {"model": self.model, "messages": messages, "stream": stream},
            "timeout": 60,
        }

    def generate(self, messages: list[dict]) -> str:
        try:
            response = httpx.post(**self._request(messages, False))
        except httpx.HTTPError as exc:
            raise RuntimeError(f"OpenAI no respondió: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            raise RuntimeError(f"OpenAI HTTP {response.status_code}: {response.text[:300]}")
        return response.json()["choices"][0]["message"]["content"] or ""

    def generate_stream(self, messages: list[dict]) -> Iterator[str]:
        try:
            with httpx.stream("POST", **self._request(messages, True)) as response:
                if response.status_code >= 400:
                    response.read()
                    raise RuntimeError(f"OpenAI HTTP {response.status_code}: {response.text[:300]}")
                for line in response.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    if line[6:] == "[DONE]":
                        return
                    try:
                        text = json.loads(line[6:])["choices"][0]["delta"].get("content") or ""
                    except (KeyError, IndexError, json.JSONDecodeError):
                        continue
                    if text:
                        yield text
        except httpx.HTTPError as exc:
            raise RuntimeError(f"OpenAI no respondió: {type(exc).__name__}") from exc
