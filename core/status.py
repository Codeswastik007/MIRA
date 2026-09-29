"""
core/status.py — the masthead badges, computed from what is actually true.

Each badge used to be derived from a config flag ("Approval gate on" whenever
REQUIRE_APPROVAL was True) or from one fact standing in for another (the
model badge went green whenever Ollama answered, even with the model not
installed). Each function here checks the thing itself and returns
{"label", "state", "detail"} where state is a ui.theme state:

    normal  (green)  verified working
    caution (amber)  configured, but not usable right now
    alarm   (red)    off, broken, or cannot be checked
"""

from __future__ import annotations

from typing import Iterable

import config


def model_badge(health: dict, ping=None) -> dict:
    """Green: Ollama is up, a configured chat model is installed and Ollama
    answers a ping for it. Amber: Ollama is up but no configured chat model
    is installed (or it does not answer). Red: Ollama is unreachable."""
    from core import llm
    ping = ping or llm.ping_model
    if not health.get("reachable"):
        return {"label": f"{config.CHAT_MODEL} · Ollama down",
                "state": "alarm",
                "detail": health.get("error") or "Ollama is not reachable."}
    model = llm.pick_model(config.CHAT_MODEL, config.CHAT_MODEL_FALLBACKS,
                           health.get("models", []))
    if not model:
        return {"label": f"{config.CHAT_MODEL} · not installed",
                "state": "caution",
                "detail": f"Ollama is running but none of "
                          f"{[config.CHAT_MODEL, *config.CHAT_MODEL_FALLBACKS]}"
                          f" is pulled."}
    p = ping(model)
    if not p.get("ok"):
        return {"label": f"{model} · not answering", "state": "caution",
                "detail": f"Installed, but Ollama did not answer a ping for "
                          f"it ({p.get('detail')})."}
    return {"label": model, "state": "normal",
            "detail": "Installed and answering on "
                      f"{config.OLLAMA_HOST}."}


def airgap_badge() -> dict:
    """Green only if the socket guard is enforced AND its functions are the
    ones currently installed on the socket module."""
    from core import netguard
    if not config.ENFORCE_AIRGAP:
        return {"label": "Air-gap OFF", "state": "alarm",
                "detail": "config.ENFORCE_AIRGAP is False."}
    if not netguard.is_active():
        return {"label": "Air-gap NOT active", "state": "alarm",
                "detail": "The socket guard is not installed in this "
                          "process."}
    return {"label": "Air-gap enforced", "state": "normal",
            "detail": "Non-loopback connects and DNS lookups are refused "
                      "in this process."}


def approval_badge(tools: dict, side_effect_tools: Iterable[str]) -> dict:
    """Green only if the gate is on AND every tool that runs code or writes
    a file is registered, and marked as requiring approval."""
    if not config.REQUIRE_APPROVAL:
        return {"label": "Approval gate OFF", "state": "alarm",
                "detail": "config.REQUIRE_APPROVAL is False: code and file "
                          "tools run without a human click."}
    ungated = sorted(n for n in side_effect_tools
                     if not tools.get(n, {}).get("requires_approval"))
    if ungated:
        return {"label": "Approval gate incomplete", "state": "alarm",
                "detail": f"These tools run without approval: "
                          f"{', '.join(ungated)}."}
    return {"label": "Approval gate on", "state": "normal",
            "detail": f"{len(list(side_effect_tools))} code/file tools pause "
                      f"for a human click."}
