#!/usr/bin/env python3
"""Diagnóstico autónomo y reproducible de la suite Livre.

Ejecutar desde cualquier carpeta:
    python qa/suite_doctor.py
    python qa/suite_doctor.py --json report.json
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPOS = {
    "cloud": ROOT / "livre-cloud",
    "dashboard": ROOT / "livre-chatbot",
    "passengers": ROOT / "livre-pasajeros",
    "conductor": ROOT / "livre-conductor",
}
PUBLIC = {
    "cloud_health": "https://livre-cloud-production.up.railway.app/health",
    "cloud_ready": "https://livre-cloud-production.up.railway.app/ready",
    "dashboard": "https://livre-chatbot-production.up.railway.app/",
    "passengers": "https://livre-pasajeros-production.up.railway.app/",
    "conductor": "https://livre-conductor-production.up.railway.app/",
}
# Clave Fernet sintética sólo para imports de tests; nunca se usa en producción.
LOCAL_TEST_SECRET = "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="


@dataclass
class Result:
    name: str
    ok: bool
    duration_seconds: float
    detail: str


def run_command(name: str, command: list[str], cwd: Path, env: dict[str, str] | None = None) -> Result:
    started = time.monotonic()
    merged = os.environ.copy()
    if env:
        merged.update(env)
    try:
        completed = subprocess.run(command, cwd=cwd, env=merged, capture_output=True, text=True, timeout=900)
        output = (completed.stdout + "\n" + completed.stderr).strip()
        return Result(name, completed.returncode == 0, time.monotonic() - started, output[-2500:])
    except Exception as exc:
        return Result(name, False, time.monotonic() - started, f"{type(exc).__name__}: {exc}")


def public_check(name: str, url: str) -> Result:
    started = time.monotonic()
    try:
        request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read().decode("utf-8", "replace")
            expected = '"status":"ok"' if name == "cloud_health" else '"status":"ready"' if name == "cloud_ready" else None
            ok = response.status == 200 and (expected is None or expected in body)
            return Result(name, ok, time.monotonic() - started, f"HTTP {response.status}")
    except Exception as exc:
        return Result(name, False, time.monotonic() - started, f"{type(exc).__name__}: {exc}")


def contract_check() -> Result:
    started = time.monotonic()
    required = {
        "cancel_backend": [ROOT / "livre-cloud/app/mobility/router.py", "/tracking/{tracking_token}/cancel"],
        "cancel_passenger_ui": [ROOT / "livre-pasajeros/index.html", "askCancellationReason"],
        "cancel_driver_ui": [ROOT / "livre-conductor/js/app.js", "cancelled"],
        "timeline": [ROOT / "livre-cloud/app/crm/router.py", "/trips/{trip_id}/timeline"],
        "test_cleanup": [ROOT / "livre-cloud/app/crm/router.py", "/test-trips/cleanup"],
        "test_mode_dashboard": [ROOT / "livre-chatbot/js/app.js", "activity_type"],
    }
    missing = []
    for name, (path, marker) in required.items():
        if marker not in path.read_text(encoding="utf-8", errors="replace"):
            missing.append(f"{name}: {path.name} no contiene {marker}")
    return Result("contracts", not missing, time.monotonic() - started, "ok" if not missing else "\n".join(missing))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", dest="json_path", help="Guardar el informe JSON en esta ruta")
    args = parser.parse_args()
    results: list[Result] = []
    npm_command = "npm.cmd" if os.name == "nt" else "npm"
    results.append(run_command("dashboard_tests", [npm_command, "test"], REPOS["dashboard"]))
    results.append(run_command("passengers_tests", [npm_command, "test"], REPOS["passengers"]))
    results.append(run_command("conductor_tests", ["node", "--test", *[str(path.relative_to(REPOS["conductor"])) for path in sorted((REPOS["conductor"] / "tests").glob("*.test.js"))]], REPOS["conductor"]))
    cloud_env = {"PYTHONPATH": ".", "CREDENTIALS_SECRET": os.getenv("CREDENTIALS_SECRET", LOCAL_TEST_SECRET)}
    pytest_command = ["uv", "run", "--python", "3.13", "--with-requirements", "requirements.txt", "--with-requirements", "requirements-dev.txt", "--with", "pytest", "pytest", "-q"] if shutil.which("uv") else [sys.executable, "-m", "pytest", "-q"]
    results.append(run_command("cloud_tests", pytest_command, REPOS["cloud"], cloud_env))
    results.append(run_command("cloud_compile", [sys.executable, "-m", "compileall", "-q", "app", "tests"], REPOS["cloud"]))
    results.append(run_command("lifecycle_contracts", [sys.executable, "qa/lifecycle_runner.py"], REPOS["cloud"]))
    results.append(contract_check())
    results.extend(public_check(name, url) for name, url in PUBLIC.items())
    report = {"ok": all(item.ok for item in results), "results": [asdict(item) for item in results]}
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    print(rendered)
    if args.json_path:
        Path(args.json_path).write_text(rendered + "\n", encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
