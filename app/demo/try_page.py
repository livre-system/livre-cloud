"""Página /probar de la demo: cualquiera con la clave anota su teléfono y prueba por WhatsApp o llamada."""
import hmac
import os

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from app import demo
from app.core.rate_limit import SlidingWindowLimiter, client_key
from app.demo.bridge import _digits, _secret

router = APIRouter(tags=["demo-probar"])
_limiter = SlidingWindowLimiter(limit=8, window_seconds=300)

PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Probar la demo</title><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0f1115;color:#f4f4f5;font:16px/1.45 system-ui,sans-serif;padding:20px}
main{width:100%;max-width:400px;background:#1a1d24;border-radius:18px;padding:24px}h1{font-size:22px;margin:0 0 6px}p{margin:0 0 16px;color:#b8bcc6}
label{display:block;font-weight:600;margin:14px 0 6px}input{width:100%;font-size:16px;padding:13px;border-radius:11px;border:1px solid #3a3f4b;background:#0f1115;color:#fff}
button,a.b{display:block;width:100%;margin-top:18px;padding:14px;border:0;border-radius:11px;background:#f2b705;color:#111;font:700 16px system-ui;text-align:center;text-decoration:none}
a.s{background:#2b303b;color:#fff;margin-top:10px}#m{margin-top:14px;color:#ffb4a8}</style></head><body><main>
<form id="f"><h1>Probar por WhatsApp</h1><p>Anotá tu teléfono. Por 24 horas, lo que escribas o llames a la central va a la demo, con datos inventados.</p>
<label for="t">Tu teléfono</label><input id="t" type="tel" autocomplete="tel" placeholder="291 555 1234" required>
<label for="k">Clave de la demo</label><input id="k" type="password" autocomplete="current-password" required>
<button>Empezar</button><p id="m" role="alert"></p></form>
<div id="ok" hidden><h1>Listo</h1><p>Ya podés pedir un viaje de prueba durante 24 horas.</p>
<a class="b" href="https://wa.me/5492915650870?text=Hola">Escribir por WhatsApp</a><a class="b s" href="tel:+5492915650870">Llamar</a>
<button type="button" id="x" class="s" style="background:none;color:#b8bcc6">Terminar la prueba</button></div></main>
<script>
const $=i=>document.getElementById(i),send=async remove=>{const r=await fetch('/probar',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({phone:$('t').value,password:$('k').value,remove})});const d=await r.json().catch(()=>({}));if(!r.ok)throw Error(d.detail||'No se pudo. Probá de nuevo.')};
$('f').onsubmit=async e=>{e.preventDefault();$('m').textContent='';try{await send(false);$('f').hidden=true;$('ok').hidden=false}catch(x){$('m').textContent=x.message}};
$('x').onclick=async()=>{try{await send(true);location.reload()}catch(x){alert(x.message)}};
</script></body></html>"""


def _only_demo() -> None:
    if not demo.enabled():
        raise HTTPException(status_code=404, detail="Not Found")


@router.get("/probar", include_in_schema=False)
def try_page():
    _only_demo()
    return HTMLResponse(PAGE)


@router.post("/probar", include_in_schema=False)
def register(payload: dict, request: Request):
    _only_demo()
    _limiter.check(client_key(request, "probar"))
    expected = os.getenv("LIVRE_DEMO_PASSWORD", "").strip()
    if not expected or not hmac.compare_digest(str(payload.get("password") or "").strip().encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="La clave no es correcta")
    phone = _digits(payload.get("phone"))
    if len(phone) < 10:
        raise HTTPException(status_code=422, detail="Escribí el teléfono con característica, sin 0 ni 15")
    base = os.getenv("LIVRE_DEMO_MAIN_URL", "").strip().rstrip("/")
    try:
        response = httpx.post(f"{base}/internal/demo/testers", headers={"x-livre-demo-relay": _secret()},
                              json={"phone": phone, "remove": bool(payload.get("remove"))}, timeout=15)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="No se pudo conectar. Probá de nuevo.") from exc
    if response.status_code == 409:
        raise HTTPException(status_code=409, detail="Ese teléfono tiene un viaje real en curso. Probá cuando termine.")
    if response.is_error:
        raise HTTPException(status_code=502, detail="No se pudo anotar el teléfono. Probá de nuevo.")
    return {"ok": True}
