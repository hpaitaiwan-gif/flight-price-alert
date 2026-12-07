"""Export price history CSVs to docs/prices.json for the chart page.

Run:  python src/export_json.py
"""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
HISTORY_DIR = ROOT / "data" / "history"
OUT = ROOT / "docs" / "prices.json"


def export(history_dir: Path = HISTORY_DIR, out: Path = OUT, config: Path = ROOT / "config.yaml") -> dict:
    settings = {}
    if config.exists():
        settings = (yaml.safe_load(config.read_text(encoding="utf-8")) or {}).get("settings") or {}

    groups: dict[str, dict] = {}
    for path in sorted(history_dir.glob("*/*.csv")):
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                adults = max(int(r.get("adults") or 1), 1)
                ret = r.get("return_date") or ""
                key = f"{r['search']}|{r['origin']}|{r['destination']}|{r['depart_date']}|{ret}"
                g = groups.setdefault(key, {
                    "id": key, "search": r["search"], "origin": r["origin"], "destination": r["destination"],
                    "depart_date": r["depart_date"], "return_date": ret, "currency": r.get("currency", ""),
                    "rows": [],
                })
                total = float(r["price"])
                # [run_at, airline, flight_numbers, per_person, total, adults, stops]
                g["rows"].append([r["run_at"], r["airlines"] or "?", r["flight_numbers"],
                                  round(total / adults), round(total), adults, int(r.get("stops") or 0)])

    data = {
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "settings": {
            "min_samples": int(settings.get("min_samples", 30)),
            "history_window": int(settings.get("history_window", 60)),
            "z_threshold": float(settings.get("z_threshold", 1.5)),
        },
        "groups": sorted(groups.values(), key=lambda g: (g["search"], g["depart_date"], g["return_date"])),
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return data


if __name__ == "__main__":
    d = export()
    print(f"已匯出 {len(d['groups'])} 組、{sum(len(g['rows']) for g in d['groups'])} 筆到 {OUT.relative_to(ROOT)}")
