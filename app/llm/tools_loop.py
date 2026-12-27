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


def _allow_nulls(tools: list[dict]) -> list[dict]:
    """Groq rechaza la llamada entera si el modelo manda null en un dato opcional."""
    for tool in tools:
        schema = tool["function"]["parameters"]
        for name, prop in (schema.get("properties") or {}).items():
            if name not in (schema.get("required") or []) and isinstance(prop.get("type"), str):
                prop["type"] = [prop["type"], "null"]
                if "enum" in prop:
                    prop["enum"] = [*prop["enum"], None]
    return tools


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
    tools = _allow_nulls(to_openai_tools(specs))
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
            args = {k: v for k, v in args.items() if v is not None}
            used.append(name)
            try:
                result = executor(name, args)
            except Exception as exc:  # noqa: BLE001
                result = f"Error al consultar: {exc}"
            convo.append({"role": "tool", "tool_call_id": call["id"], "content": str(result)})
    raise RuntimeError("Se superó el máximo de pasos de herramientas")


def run_openai_responses(
    api_key: str,
    model: str,
    system_prompt: str,
    messages: list[dict],
    specs: list[dict],
    executor,
    max_steps: int = 6,
    timeout: int = 60,
) -> tuple[str, list[str]]:
    """Igual que run_openai_compatible, con la API Responses: es la que admite razonamiento y herramientas juntos."""
    items: list[dict] = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] in ("user", "assistant")]
    tools = [{"type": "function", "strict": False, **t["function"]} for t in to_openai_tools(specs)]
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    used: list[str] = []
    for _ in range(max_steps):
        body = {"model": model, "instructions": system_prompt, "input": items, "tools": tools,
                "reasoning": {"effort": "low"}, "store": False, "include": ["reasoning.encrypted_content"]}
        response = httpx.post("https://api.openai.com/v1/responses", headers=headers, json=body, timeout=timeout)
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
        output = response.json().get("output") or []
        calls = [o for o in output if o.get("type") == "function_call"]
        if not calls:
            text = "".join(c.get("text", "") for o in output if o.get("type") == "message"
                           for c in o.get("content") or [] if c.get("type") == "output_text").strip()
            if not text:
                raise RuntimeError("OpenAI devolvió una respuesta vacía")
            return text, used
        items += output
        for call in calls:
            try:
                args = json.loads(call.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            used.append(call["name"])
            try:
                result = executor(call["name"], args)
            except Exception as exc:  # noqa: BLE001
                result = f"Error al consultar: {exc}"
            items.append({"type": "function_call_output", "call_id": call["call_id"], "output": str(result)})
    raise RuntimeError("Se superó el máximo de pasos de herramientas")
