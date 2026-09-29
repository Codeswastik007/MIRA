"""
core/scorecard.py — where router scorecards live, and how they are read.

scripts/eval_router.py writes one JSON file per run to config.SCORECARDS
(scorecard_<timestamp>.json) and copies it to latest.json; the app's Models
page shows latest.json.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import config


def directory() -> Path:
    d = Path(config.SCORECARDS)
    d.mkdir(parents=True, exist_ok=True)
    return d


def save(card: dict) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = directory() / f"scorecard_{stamp}.json"
    path.write_text(json.dumps(card, indent=2, default=str), encoding="utf-8")
    shutil.copyfile(path, directory() / "latest.json")
    return path


def load_latest() -> dict | None:
    p = Path(config.SCORECARDS) / "latest.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def summary_rows(card: dict) -> list[dict]:
    """One row per mode, for a table."""
    rows = []
    for mode, m in (card.get("modes") or {}).items():
        s = m.get("summary") or {}
        by_cat = s.get("by_category") or {}
        rows.append({
            "Mode": mode,
            "Status": m.get("status", ""),
            "Pass rate": (f"{s['pass_rate']:.0%}" if s.get("pass_rate")
                          is not None else "—"),
            "Passed / run": (f"{s.get('passed', 0)} / {s.get('run', 0)}"
                             if s.get("run") else "—"),
            **{f"{c}": (f"{v['passed']}/{v['run']}" if v.get("run")
                        else "n/a") for c, v in by_cat.items()},
            "Median latency (s)": s.get("median_latency_s"),
            "Peak model memory (GB)": s.get("peak_memory_gb"),
            "Note": m.get("reason", ""),
        })
    return rows
