import os
from app.llm.provider import LLMProvider


def get_llm_provider(provider: str | None = None) -> LLMProvider:
    provider = (provider or os.getenv("LLM_PROVIDER", "auto")).lower()

    # Gemini usaba una clave gratis: todo lo que lo pedía (el panel lo manda por defecto) va a OpenAI.
    if provider in {"gemini", "auto"}:
        try:
            from app.llm.openai import OpenAIProvider
            return OpenAIProvider()
        except RuntimeError:
            from app.llm.groq import GroqProvider
            return GroqProvider()
    elif provider == "groq":
        from app.llm.groq import GroqProvider
        return GroqProvider()
    elif provider == "openai":
        from app.llm.openai import OpenAIProvider
        return OpenAIProvider()
    elif provider == "anthropic":
        from app.llm.anthropic import AnthropicProvider
        return AnthropicProvider()
    elif provider == "grok":
        from app.llm.grok import GrokProvider
        return GrokProvider()
    elif provider == "ollama":
        from app.llm.ollama import OllamaProvider
        return OllamaProvider()
    else:
        raise ValueError(f"Proveedor LLM no soportado: {provider}")
