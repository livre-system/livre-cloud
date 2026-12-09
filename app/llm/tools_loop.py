"""Bucle de llamadas a herramientas para APIs compatibles con OpenAI (OpenAI y Groq).

Las herramientas son de solo lectura. El ejecutor devuelve texto y el modelo redacta la respuesta.
"""

import json
import httpx


def _to_openai_schema(node):
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            else:
                out[k] = _to_openai_schema(v)
        return out
    if isinstance(node, list):
        return [_to_openai_schema(x) for x in node]
    return node


def to_openai_tools(specs: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": s["name"],
                "description": s["description"],
                "parameters": _to_openai_schema(s["parameters"]),
            },
        }
        for s in specs
    ]


def run_openai_compatible(
    url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    messages: list[dict],
    specs: list[dict],
    executor,
    max_steps: int = 6,
    timeout: int = 60,
) -> tuple[str, list[str]]:
    """Devuelve (respuesta, nombres de herramientas usadas)."""
    convo = [{"role": "system", "content": system_prompt}]
    convo += [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] in ("user", "assistant")]
    tools = to_openai_tools(specs)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    used: list[str] = []
    for _ in range(max_steps):
        body = {"model": model, "messages": convo, "tools": tools, "temperature": 0.2}
        response = httpx.post(url, headers=headers, json=body, timeout=timeout)
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
        message = response.json()["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if not calls:
            return (message.get("content") or "").strip(), used
        convo.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": calls})
        for call in calls:
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            used.append(name)
            try:
                result = executor(name, args)
            except Exception as exc:  # noqa: BLE001
                result = f"Error al consultar: {exc}"
            convo.append({"role": "tool", "tool_call_id": call["id"], "content": str(result)})
    raise RuntimeError("Se superó el máximo de pasos de herramientas")
