"""Registro en memoria de las últimas llamadas al modelo (para diagnóstico en logs/endpoint)."""

import threading
from collections import deque
from datetime import datetime, timezone

_LOCK = threading.Lock()
_CALLS: deque = deque(maxlen=50)


def record(provider: str, model: str, tools_used: list[str], ms: int, ok: bool, error: str | None = None) -> None:
    entry = {
        "at": datetime.now(timezone.utc).isoformat(),
        "provider": provider,
        "model": model,
        "tools_used": tools_used,
        "ms": ms,
        "ok": ok,
        "error": (error or "")[:300] or None,
    }
    with _LOCK:
        _CALLS.appendleft(entry)
    print(f">>> [LLM] provider={provider} model={model} ok={ok} tools={tools_used} ms={ms} error={error or '-'}", flush=True)


def recent(limit: int = 20) -> list[dict]:
    with _LOCK:
        return list(_CALLS)[:limit]
