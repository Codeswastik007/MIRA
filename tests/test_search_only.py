"""Item 16: with no chat model, the user still gets cited passages, clearly
labelled as not being an AI answer."""

import json

import pytest

import agent as agent_mod
from conftest import button, sign_in
from core import llm

LABEL = "Search-only mode: AI answer unavailable"


def test_search_only_answer_lists_cited_passages(repo_kb):
    res = agent_mod.search_only_answer(
        "What is the vibration alert limit for P-2104B?",
        "Cannot reach Ollama at http://127.0.0.1:11434.\nFix: ...")
    assert res["text"].startswith(f"**{LABEL}.** Cannot reach Ollama")
    assert "Fix:" not in res["text"]                 # first line only
    assert res["count"] >= 3 and res["citations"]
    for c in res["citations"]:
        assert f"[{c}]" in res["text"]
    assert any(c.startswith("VIB-CDU2-2026") or c.startswith("SOP-CDU2-014")
               for c in res["citations"])


def test_reason_ending_in_colon_keeps_the_command(repo_kb):
    res = agent_mod.search_only_answer(
        "alert limit", "None of the chat models are pulled. Run:\n"
                       "    ollama pull qwen2.5:7b-instruct\nModels: none")
    first = res["text"].splitlines()[0]
    assert first.endswith("Run: ollama pull qwen2.5:7b-instruct")


def test_search_only_with_no_hits_says_so(isolated_kb):
    res = agent_mod.search_only_answer("anything", "down")
    assert LABEL in res["text"] and res["citations"] == []
    assert "No matching passages" in res["text"]


def _no_model(*_a, **_k):
    raise llm.LLMError("None of the chat models are pulled. Run: ollama pull "
                       "qwen2.5:7b-instruct")


@pytest.mark.parametrize("where", ["precheck", "mid_answer"])
def test_app_falls_back_to_search_only(app, repo_kb, audit_file, monkeypatch,
                                       fake_models, where):
    if where == "precheck":    # the router finds no chat model at all
        fake_models(["nomic-embed-text:latest"])
    else:   # a model is routed to, then the chat call fails mid-way
        fake_models(["qwen2.5:7b-instruct", "nomic-embed-text:latest"])
        monkeypatch.setattr(llm, "chat", _no_model)
    sign_in(app)
    app.chat_input[0].set_value("What is the alert limit for P-2104B?").run()

    assert not app.exception
    answer = [m.value for m in app.markdown if LABEL in m.value]
    assert answer, [m.value[:80] for m in app.markdown]
    assert "⚠" not in answer[0]
    assert [b for b in app.button if b.label.startswith("Open ")]
    events = [json.loads(l) for l in audit_file.read_text().splitlines()]
    [e] = [e for e in events if e["event"] == "answer.search_only"]
    assert e["actor"] == "admin" and e["payload"]["passages"] > 0
