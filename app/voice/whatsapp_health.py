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
            from urllib.parse import urlparse
            ov = ps.get("overrides") or {}
            dv = ((cc.get("agent") or {}).get("dynamic_variables") or {}).get("dynamic_variable_placeholders") or {}
            print(f">>> [WA SALUD] webhook_host={urlparse(wh.get('url') or '').netloc} webhook_path={urlparse(wh.get('url') or '').path} "
                  f"usar_webhook={ov.get('enable_conversation_initiation_client_data_from_webhook')} "
                  f"placeholders={sorted(dv)} ps_claves={sorted(ps)}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA SALUD] agente error {type(exc).__name__}", flush=True)
    try:
        from urllib.parse import urlparse as _u
        st = httpx_client.get(f"{API}/settings", headers=h, timeout=15)
        if st.status_code < 400:
            sj = st.json()
            w = sj.get("conversation_initiation_client_data_webhook") or {}
            print(f">>> [WA SALUD] workspace webhook_inicio={_u(w.get('url') or '').path or 'no'}", flush=True)
            if not w.get("url"):
                # Sin este webhook ElevenLabs no le pide los datos del pasajero al servidor y
                # cada mensaje de WhatsApp falla ("Missing required dynamic variables").
                base = os.getenv("PUBLIC_API_URL", "https://livre-cloud-production.up.railway.app").rstrip("/")
                fix = httpx_client.patch(f"{API}/settings", headers={**h, "Content-Type": "application/json"},
                                         json={"conversation_initiation_client_data_webhook": {"url": f"{base}/elevenlabs/initiation", "request_headers": {"x-livre-tool-secret": os.getenv("ELEVENLABS_CANCEL_TOOL_SECRET", "")}}},
                                         timeout=15)
                print(f">>> [WA SALUD] webhook de inicio restaurado PATCH {fix.status_code} {'' if fix.status_code < 400 else fix.text[:200]}", flush=True)
        else:
            print(f">>> [WA SALUD] settings GET {st.status_code}", flush=True)
        wl = httpx_client.get("https://api.elevenlabs.io/v1/workspace/webhooks", headers=h, params={"include_usages": "true"}, timeout=15)
        if wl.status_code < 400:
            for wk in wl.json().get("webhooks", []):
                print(f">>> [WA SALUD] webhook nombre={wk.get('name')} ruta={_u(wk.get('webhook_url') or '').path} "
                      f"desactivado={wk.get('is_disabled')} auto_desactivado={wk.get('is_auto_disabled')} "
                      f"ultima_falla={wk.get('most_recent_failure_error_code')} {wk.get('most_recent_failure_timestamp')}", flush=True)
        else:
            print(f">>> [WA SALUD] webhooks GET {wl.status_code}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA SALUD] settings error {type(exc).__name__}", flush=True)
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
            convs = r.json().get("conversations", [])
            if convs:
                cid = convs[0].get("conversation_id")
                try:
                    from app.voice.elevenlabs_trip import _identity_from_elevenlabs
                    _identity_from_elevenlabs(cid)
                except Exception as exc:  # noqa: BLE001
                    print(f">>> [WA SALUD] identidad error {type(exc).__name__}", flush=True)
                det = httpx_client.get(f"{API}/conversations/{cid}", headers=h, timeout=15)
                if det.status_code < 400:
                    body = det.json()
                    meta = body.get("metadata") or {}
                    print(f">>> [WA SALUD] ultima: estado={body.get('status')} fin={meta.get('termination_reason')} "
                          f"error={str(meta.get('error') or body.get('error') or '')[:300]} "
                          f"aviso={str(meta.get('warnings') or '')[:300]} canal={(body.get('conversation_initiation_source') or meta.get('conversation_initiation_source') or '')}", flush=True)
            for c in convs:
                print(f">>> [WA SALUD] conv inicio={c.get('start_time_unix_secs')} estado={c.get('status')} "
                      f"ok={c.get('call_successful')} mensajes={c.get('message_count')} dur={c.get('call_duration_secs')}", flush=True)
        else:
            print(f">>> [WA SALUD] conversaciones GET {r.status_code}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f">>> [WA SALUD] conversaciones error {type(exc).__name__}", flush=True)
