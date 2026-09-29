"""
core/settings.py — the few settings an administrator can change at run time.

Kept in one small JSON file (config.DATA / "settings.json", never committed)
so a change survives a restart. Every change is written to the audit trail
with who made it and the old and new value. Anything not set falls back to
DEFAULTS, which are the safe values.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import config

DEFAULTS: dict[str, Any] = {
    # Global mode is the only feature that reaches the internet (through a
    # separate, audited fetcher process). Off unless an admin turns it on.
    "global_mode_enabled": False,
}

_LOCK = threading.Lock()


def _path() -> Path:
    return Path(config.DATA) / "settings.json"


def _load() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def get(key: str) -> Any:
    if key not in DEFAULTS:
        raise KeyError(f"Unknown setting '{key}'")
    return _load().get(key, DEFAULTS[key])


def set(key: str, value: Any, *, actor: str) -> None:  # noqa: A001
    from core import audit
    if key not in DEFAULTS:
        raise KeyError(f"Unknown setting '{key}'")
    with _LOCK:
        data = _load()
        old = data.get(key, DEFAULTS[key])
        data[key] = value
        _path().parent.mkdir(parents=True, exist_ok=True)
        _path().write_text(json.dumps(data, indent=2), encoding="utf-8")
    audit.log("settings.changed", {"key": key, "old": old, "new": value},
              actor=actor)
