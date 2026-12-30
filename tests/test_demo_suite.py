"""La suite de demostración no puede contactar servicios reales ni cargarse sobre una base con datos."""
import os
import subprocess
import sys

import pytest

GUARD = """
import os, httpx
from app.demo import guard
guard.install()
assert not [k for k in os.environ if k.startswith(('META_', 'TELNYX_', 'TWILIO_', 'MERCADOPAGO_', 'ELEVENLABS_'))], 'quedaron claves'
for url in ('https://graph.facebook.com/x', 'https://api.mercadopago.com/x', 'https://api.elevenlabs.io/v1/convai/agents', 'https://api.elevenlabs.io/v1/convai/whatsapp/outbound-message', 'https://api.telnyx.com/x',
            'https://livre-cloud-production.up.railway.app/ready'):
    try:
        httpx.get(url)
    except guard.DemoBlocked:
        pass
    else:
        raise SystemExit('salió a ' + url)
import urllib.request
try:
    urllib.request.urlopen('https://api.twilio.com/x', timeout=3)
except guard.DemoBlocked:
    print('OK')
"""


def test_candado_bloquea_servicios_reales():
    env = {**os.environ, "LIVRE_DEMO": "1", "META_WHATSAPP_ACCESS_TOKEN": "x", "MERCADOPAGO_ACCESS_TOKEN": "x",
           "ELEVENLABS_API_KEY": "x", "TELNYX_API_KEY": "x"}
    env.pop("HTTPS_PROXY", None)
    env.pop("https_proxy", None)
    done = subprocess.run([sys.executable, "-c", GUARD], env=env, capture_output=True, text=True, timeout=30)
    assert done.stdout.strip().endswith("OK"), done.stdout + done.stderr


def test_sin_la_variable_no_se_activa(monkeypatch):
    from app import demo
    monkeypatch.delenv("LIVRE_DEMO", raising=False)
    assert not demo.enabled()


def test_no_carga_datos_sobre_una_base_con_viajes():
    from app.demo import seed

    class Cursor:
        def execute(self, sql, params=None):
            self.sql = sql

        def fetchone(self):
            return {"?column?": 1} if "FROM livi_trips" in self.sql else None

    with pytest.raises(RuntimeError, match="ya tiene datos"):
        seed.run(Cursor())
