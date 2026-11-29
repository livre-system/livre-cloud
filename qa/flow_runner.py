#!/usr/bin/env python3
"""Smoke punta a punta seguro del flujo operativo público.

Por defecto sólo muestra el flujo. Con --live crea un viaje activity_type=test,
comprueba tracking y lo cancela inmediatamente; nunca crea un viaje real.
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request

BASE = "https://livre-cloud-production.up.railway.app"


def request(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Cache-Control": "no-cache"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail)
        except json.JSONDecodeError:
            pass
        return exc.code, {"error": detail}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="crear y cancelar un viaje de prueba en producción")
    args = parser.parse_args()
    flow = [
        "POST /mobility/requests activity_type=test",
        "GET /mobility/tracking/{tracking_token}",
        "POST /mobility/tracking/{tracking_token}/cancel",
        "GET /mobility/tracking/{tracking_token} status=cancelled",
    ]
    if not args.live:
        print(json.dumps({"ok": True, "mode": "dry-run", "flow": flow}, ensure_ascii=False, indent=2))
        return 0

    suffix = str(int(time.time()))
    payload = {
        "origin": "Alsina 1, Bahía Blanca",
        "destination": "Sarmiento 100, Bahía Blanca",
        "passenger": "Livre QA",
        "whatsapp_user": f"suite-test-{suffix}",
        "fare": 100,
        "service_type_id": 1,
        "activity_type": "test",
        "origin_latitude": -38.7188,
        "origin_longitude": -62.2791,
        "destination_latitude": -38.7098,
        "destination_longitude": -62.2926,
    }
    created_status, created = request("POST", "/mobility/requests", payload)
    if created_status != 201 or not created.get("tracking_token"):
        print(json.dumps({"ok": False, "stage": "create", "status": created_status, "response": created}, ensure_ascii=False, indent=2))
        return 1
    token = created["tracking_token"]
    tracking_status, tracking = request("GET", f"/mobility/tracking/{token}")
    if tracking_status != 200 or tracking.get("id") != created.get("trip_id"):
        print(json.dumps({"ok": False, "stage": "tracking_before_cancel", "status": tracking_status, "response": tracking}, ensure_ascii=False, indent=2))
        return 1
    cancel_status, cancelled = request("POST", f"/mobility/tracking/{token}/cancel", {"reason": "suite_qa_cleanup"})
    final_status, final = request("GET", f"/mobility/tracking/{token}")
    ok = cancel_status == 200 and cancelled.get("status") == "cancelled" and final_status == 200 and final.get("status") == "cancelled"
    print(json.dumps({"ok": ok, "trip_id": created.get("trip_id"), "created_status": created_status, "cancel_status": cancel_status, "final_status": final_status, "final_trip_status": final.get("status")}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
