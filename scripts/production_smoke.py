#!/usr/bin/env python3
"""Smoke checks read-only para los servicios públicos de Livre."""

from __future__ import annotations

import json
import sys
import urllib.request
from dataclasses import dataclass


@dataclass(frozen=True)
class Check:
    name: str
    url: str
    expected: str | None = None


CHECKS = (
    Check("cloud health", "https://livre-cloud-production.up.railway.app/health", '"status":"ok"'),
    Check("cloud ready", "https://livre-cloud-production.up.railway.app/ready", '"status":"ready"'),
    Check("dashboard", "https://livre-chatbot-production.up.railway.app/"),
    Check("passengers", "https://livre-pasajeros-production.up.railway.app/"),
    Check("conductor", "https://livre-conductor-production.up.railway.app/"),
)


def run(checks: tuple[Check, ...] = CHECKS) -> int:
    results = []
    for check in checks:
        try:
            request = urllib.request.Request(check.url, headers={"Cache-Control": "no-cache"})
            with urllib.request.urlopen(request, timeout=20) as response:
                body = response.read().decode("utf-8", "replace")
                ok = response.status == 200 and (check.expected is None or check.expected in body)
                results.append({"name": check.name, "ok": ok, "status": response.status})
        except Exception as exc:  # pragma: no cover - exercised against production
            results.append({"name": check.name, "ok": False, "error": str(exc)})
    print(json.dumps({"ok": all(item["ok"] for item in results), "checks": results}, ensure_ascii=False))
    return 0 if all(item["ok"] for item in results) else 1


if __name__ == "__main__":
    sys.exit(run())
