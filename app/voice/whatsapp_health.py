"""Chequeo de solo lectura del agente de WhatsApp al arrancar (sin datos personales).

Deja en el log: modelo, si tiene el webhook de inicio, a qué agente apunta cada cuenta de
WhatsApp conectada y cómo terminaron las últimas conversaciones (sin el texto).
"""
import os

import httpx

API = "https://api.elevenlabs.io/v1/convai"


def check_whatsapp_agent(httpx_client=httpx) -> None:
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    agent = os.getenv("ELEVENLABS_AGENT_ID", "").strip()
    if not key or not agent:
        print(">>> [WA SALUD] falta la clave o el agente", flush=True)
        return
    h = {"xi-api-key": key}
    try:
        r = httpx_client.get(f"{API}/agents/{agent}", headers=h, timeout=15)
        if r.status_code >= 400:
            print(f">>> [WA SALUD] agente GET {r.status_code}", flush=True)
        else:
            d = r.json()
            cc = d.get("conversation_config") or {}
            ps = d.get("platform_settings") or {}
            prompt = (cc.get("agent") or {}).get("prompt") or {}
            wh = ((ps.get("workspace_overrides") or {}).get("conversation_initiation_client_data_webhook") or {})
            print(f">>> [WA SALUD] agente={agent[-6:]} llm={prompt.get('llm')} prompt_chars={len(prompt.get('prompt') or '')} "
                  f"tools={len(prompt.get('tool_ids') or [])} text_only={(cc.get('conversation') or {}).get('text_only')} "
                  f"webhook_inicio={'si' if wh.get('url') else 'no'} overrides_ok={bool((ps.get('overrides') or {}))}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA SALUD] agente error {type(exc).__name__}", flush=True)
    try:
        r = httpx_client.get(f"{API}/whatsapp-accounts", headers=h, timeout=15)
        if r.status_code < 400:
            items = r.json()
            items = items.get("items") or items.get("whatsapp_accounts") or items if isinstance(items, dict) else items
            for acc in items if isinstance(items, list) else []:
                assigned = str(acc.get("assigned_agent_id") or "")
                print(f">>> [WA SALUD] cuenta WhatsApp agente={assigned[-6:] or 'ninguno'} coincide={assigned == agent} "
                      f"claves={sorted(k for k in acc if 'token' not in k.lower())}", flush=True)
        else:
            print(f">>> [WA SALUD] cuentas GET {r.status_code}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA SALUD] cuentas error {type(exc).__name__}", flush=True)
    try:
        r = httpx_client.get(f"{API}/conversations", headers=h, params={"agent_id": agent, "page_size": 8}, timeout=15)
        if r.status_code < 400:
            for c in r.json().get("conversations", []):
                print(f">>> [WA SALUD] conv inicio={c.get('start_time_unix_secs')} estado={c.get('status')} "
                      f"ok={c.get('call_successful')} mensajes={c.get('message_count')} dur={c.get('call_duration_secs')}", flush=True)
        else:
            print(f">>> [WA SALUD] conversaciones GET {r.status_code}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA SALUD] conversaciones error {type(exc).__name__}", flush=True)
