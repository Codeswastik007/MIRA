"""Item 15: masthead badges reflect what is actually true."""

import pytest

import agent as agent_mod
import config
from conftest import sign_in
from core import netguard, status

UP = {"reachable": True, "models": ["qwen2.5:7b-instruct", "nomic-embed-text:latest"]}


@pytest.fixture
def roomy(fake_models):
    """Fixed hardware with plenty of free memory: badges depend only on
    what is installed, never on this machine's RAM/VRAM."""
    fake_models([], ram_free=12, vram_free=5.9)


def test_model_green_when_installed_and_answering(roomy):
    b = status.model_badge(UP, ping=lambda m: {"ok": True})
    assert b["state"] == "normal" and b["label"] == "qwen2.5:7b-instruct"


def test_model_amber_when_ollama_up_but_model_missing(roomy):
    b = status.model_badge({"reachable": True,
                            "models": ["nomic-embed-text:latest"]},
                           ping=lambda m: pytest.fail("no ping expected"))
    assert b["state"] == "caution" and "not installed" in b["label"]


def test_model_amber_when_installed_but_ping_fails(roomy):
    b = status.model_badge(UP, ping=lambda m: {"ok": False,
                                              "detail": "HTTP 500"})
    assert b["state"] == "caution" and "not answering" in b["label"]


def test_model_red_when_ollama_down():
    b = status.model_badge({"reachable": False, "error": "refused"})
    assert b["state"] == "alarm" and "Ollama down" in b["label"]


def test_fallback_model_counts_as_installed(roomy):
    b = status.model_badge({"reachable": True, "models": ["llama3.1:8b"]},
                           ping=lambda m: {"ok": True})
    assert b["state"] == "normal" and b["label"] == "llama3.1:8b"


def test_model_amber_when_only_a_memory_tight_model_is_available(
        fake_models):
    fake_models([], ram_free=3.0, vram_free=1.0)
    b = status.model_badge(UP, ping=lambda m: {"ok": True})
    assert b["state"] == "caution" and "memory-tight" in b["label"]


def test_badge_detail_is_the_routers_why(roomy):
    b = status.model_badge(UP, ping=lambda m: {"ok": True})
    assert b["route"]["task"] == "doc_qa"
    assert b["detail"].startswith("qwen2.5:7b-instruct")


def test_ping_model_really_calls_ollama_show(monkeypatch):
    from core import llm
    calls = []

    class R:
        status_code = 404

    monkeypatch.setattr(llm._SESSION, "post",
                        lambda url, **kw: calls.append((url, kw)) or R())
    llm._PING_CACHE.clear()
    assert llm.ping_model("ghost:1b")["ok"] is False
    assert calls[0][0].endswith("/api/show")
    assert calls[0][1]["json"] == {"model": "ghost:1b"}
    llm.ping_model("ghost:1b")
    assert len(calls) == 1                           # cached


def test_airgap_badge_follows_the_real_socket_patch():
    netguard.install()
    assert status.airgap_badge()["state"] == "normal"
    netguard.uninstall()
    try:
        b = status.airgap_badge()
        assert b["state"] == "alarm" and b["label"] == "Air-gap NOT active"
    finally:
        netguard.install()
    assert netguard.is_active()


def test_airgap_badge_red_when_disabled(monkeypatch):
    monkeypatch.setattr(config, "ENFORCE_AIRGAP", False)
    assert status.airgap_badge()["label"] == "Air-gap OFF"


def test_approval_badge_green_for_real_agent_tools():
    b = status.approval_badge(agent_mod.Agent().tools,
                              agent_mod.SIDE_EFFECT_TOOLS)
    assert b["state"] == "normal" and b["label"] == "Approval gate on"


def test_approval_badge_red_if_a_side_effect_tool_is_ungated():
    tools = agent_mod.Agent().tools
    tools["generate_chart"]["requires_approval"] = False
    b = status.approval_badge(tools, agent_mod.SIDE_EFFECT_TOOLS)
    assert b["state"] == "alarm" and "generate_chart" in b["detail"]


def test_approval_badge_red_if_gate_disabled(monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_APPROVAL", False)
    b = status.approval_badge(agent_mod.Agent().tools,
                              agent_mod.SIDE_EFFECT_TOOLS)
    assert b["label"] == "Approval gate OFF"


def test_every_side_effect_tool_exists():
    assert set(agent_mod.SIDE_EFFECT_TOOLS) <= set(agent_mod.Agent().tools)


def test_app_masthead_shows_amber_when_model_missing(app, monkeypatch):
    from core import llm
    monkeypatch.setattr(llm, "health", lambda: {
        "reachable": True, "models": ["nomic-embed-text:latest"],
        "resident": [], "vram_in_use_gb": 0})
    sign_in(app)
    html = " ".join(m.value for m in app.markdown)
    assert "not installed" in html
    assert "Air-gap enforced" in html and "Approval gate on" in html
    assert any("search-only mode" in w.value for w in app.warning)
