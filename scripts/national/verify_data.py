# -*- coding: utf-8 -*-
"""Validate generated national JSON files: must parse and carry asOf. Suffix '?' = optional.

Usage: python scripts/national/verify_data.py data/national real-data.json amount-data.json ... [lhb-data.json?]
"""
import json
import sys
from pathlib import Path

d = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/national")
bad = []
for raw in sys.argv[2:]:
    optional = raw.endswith("?")
    name = raw.rstrip("?")
    p = d / name
    if not p.exists():
        if optional:
            print(f"[SKIP] {name} (absent, optional)")
            continue
        bad.append(f"{name}: missing")
        continue
    try:
        j = json.loads(p.read_text(encoding="utf-8"))
        asof = j.get("asOf")
        print(f"[OK] {name} asOf={asof} bytes={p.stat().st_size}")
        if not asof:
            bad.append(f"{name}: no asOf")
    except Exception as e:  # noqa: BLE001
        bad.append(f"{name}: {e}")
if bad:
    print("[FAIL]", "; ".join(bad))
    sys.exit(1)
