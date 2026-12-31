import os
from app.llm.provider import LLMProvider


def get_llm_provider(provider: str | None = None) -> LLMProvider:
    provider = (provider or os.getenv("LLM_PROVIDER", "auto")).lower()

    # El panel manda "gemini" por defecto: todo entra por la cadena, que empieza en OpenAI.
    if provider in {"gemini", "auto", "openai"}:
        from app.llm.chain import ChainProvider
        return ChainProvider()
    elif provider == "groq":
        from app.llm.groq import GroqProvider
        return GroqProvider()
    else:
        raise ValueError(f"Proveedor LLM no soportado: {provider}")
