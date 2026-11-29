#!/usr/bin/env python3
"""Valida la máquina de estados completa sin tocar producción."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.mobility.status import can_transition  # noqa: E402

SCENARIOS = {
    "normal": ["searching", "assigned", "arriving", "in_progress", "completed"],
    "cancelled_before_accept": ["searching", "cancelled"],
    "cancelled_after_accept": ["searching", "assigned", "cancelled"],
    "reassignment": ["searching", "assigned", "conflict", "searching", "assigned"],
}


def main() -> int:
    failures = []
    for name, states in SCENARIOS.items():
        invalid = [(previous, new) for previous, new in zip(states, states[1:]) if not can_transition(previous, new)]
        if invalid:
            failures.append({"scenario": name, "invalid": invalid})
    result = {"ok": not failures, "scenarios": len(SCENARIOS), "failures": failures}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
