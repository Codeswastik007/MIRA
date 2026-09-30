"""Item 19: every claim on the Security page is backed by a test that exists,
the page shows exactly those claims, and the old over-claims are gone."""

import ast
import html
import json
import os
import subprocess
import sys

import pytest

import agent as agent_mod
from conftest import ADMIN_PW, ROOT, button, sign_in
from core import accounts, citecheck, claims, globalfetch, llm

OVERCLAIMS = ["FAISS", "fully air-gapped", "zero data leaves",
              "incapable of an outbound", "Role-based access control",
              "proven, by"]


def _test_names(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}


@pytest.mark.parametrize("claim", claims.SECURITY_CLAIMS,
                         ids=lambda c: c["text"][:40])
def test_every_claim_names_existing_tests(claim):
    assert claim["evidence"], "a claim with no test does not go on the page"
    for ref in claim["evidence"]:
        file, _, func = ref.partition("::")
        path = ROOT / file
        assert path.is_file(), ref
        assert func in _test_names(path), ref


def test_security_page_shows_exactly_the_claims(app):
    sign_in(app)
    button(app, "Security").click().run()
    assert not app.exception
    page = "\n".join(m.value for m in app.markdown)
    for c in claims.SECURITY_CLAIMS:
        assert html.escape(c["text"], quote=True) in page, c["text"][:60]
    for phrase in OVERCLAIMS:
        assert phrase not in page, phrase
    assert page.count('<div class="wb-checkitem">') == \
        len(claims.SECURITY_CLAIMS)


# --- tests for claims that had none -------------------------------------------
def test_admin_panel_is_admin_only(app, fresh_dbs):
    sign_in(app)
    assert [b for b in app.button if b.label == "Admin Panel"]
    accounts.register(username="op", password="op-pass-1234", full_name="O")
    accounts.approve("op", approved_by="admin", role="operator")
    button(app, "Sign out").click().run()
    sign_in(app, "op", "op-pass-1234")
    assert not [b for b in app.button if b.label == "Admin Panel"]
    app.session_state["page"] = "admin"          # try to navigate anyway
    app.run()
    assert any("Administrator role required" in e.value for e in app.error)
    assert not [t for t in app.tabs if "Pending Requests" in str(t.label)]


def test_non_loopback_ollama_host_is_refused():
    env = {**os.environ, "ADMIN_PASSWORD": ADMIN_PW,
           "OLLAMA_HOST": "http://ollama.example.com:11434"}
    out = subprocess.run([sys.executable, str(ROOT / "launch.py"), "--check",
                          "--json"], cwd=ROOT, env=env, capture_output=True,
                         text=True, timeout=120)
    assert out.returncode == 2
    state = json.loads(out.stdout.strip().splitlines()[-1])
    assert state["refused"] and "not a loopback address" in \
        state["checks"][0]["detail"]


def test_global_answer_never_sees_private_corpus(repo_kb, monkeypatch,
                                                 fake_models):
    fake_models(["qwen2.5:7b-instruct"])
    globalfetch.set_enabled(True, user={"username": "admin",
                                        "role": "admin"})
    seen = []

    def fake_chat(messages, **kw):
        seen.extend(messages)
        return {"content": "Per [Source 1] pumps exist.", "model": "m"}

    monkeypatch.setattr(llm, "chat", fake_chat)
    globalfetch.answer(
        "What is the vibration alert limit for P-2104B?",
        [{"label": "Source 1", "url": "https://example.org/pumps",
          "title": "Pumps", "text": "Centrifugal pumps move liquids."}],
        [], user={"username": "admin", "role": "admin"})
    prompt = "\n".join(m["content"] for m in seen)
    assert "Centrifugal pumps move liquids." in prompt
    corpus = " ".join(c["text"] for c in repo_kb._CHUNKS)
    for private in ("ISO 10816-3", "7.1 mm/s", "SOP-CDU2-014",
                    "Kulkarni", "WO-26-15118"):
        assert private in corpus
        assert private not in prompt


def test_fabricated_citation_is_flagged():
    returned = ["SOP-CDU2-014 p.1 (4. VIBRATION AND TEMPERATURE LIMITS)",
                "VIB-CDU2-2026, sheet 'Vibration Log'"]
    answer = ("The alert limit is 7.1 mm/s [SOP-CDU2-014, page 1]. August "
              "read 9.6 [VIB-CDU2-2026, sheet 'Vibration Log']. A new rule "
              "applies [SOP-CDU2-019 p.3]. Wrong page [SOP-CDU2-014 p.4].")
    report = citecheck.verify(answer, returned)
    assert report["ok"] is False
    assert sorted(report["unverified"]) == ["SOP-CDU2-014 p.4",
                                            "SOP-CDU2-019 p.3"]
    assert report["counts"]["verified"] == 2
    marked = citecheck.annotate(answer, report)
    assert "[SOP-CDU2-019 p.3 — unverified]" in marked
    assert "[SOP-CDU2-014, page 1]" in marked       # a real one is untouched


def test_gated_tool_does_not_run_before_approval(monkeypatch, audit_file,
                                                 fake_models):
    fake_models(["qwen2.5:7b-instruct"])
    from core import sandbox
    runs = []
    monkeypatch.setattr(sandbox, "run", lambda code, data=None, **k:
                        runs.append(code) or {"ok": True, "result": 2,
                                              "stdout": "", "error": None,
                                              "rejected_because": [],
                                              "elapsed_s": 0.1,
                                              "artifacts": []})
    replies = iter([
        {"content": "", "model": "m", "elapsed_s": 0.1, "raw_message": {
            "role": "assistant", "content": ""},
         "tool_calls": [{"function": {"name": "run_python_calculation",
                                      "arguments": {"code": "result=1+1"}}}]},
        {"content": "The answer is 2.", "model": "m", "elapsed_s": 0.1,
         "tool_calls": [], "raw_message": {"role": "assistant",
                                           "content": "The answer is 2."}},
    ])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: next(replies))

    ag = agent_mod.Agent(role="operator")
    events = ag.ask("Calculate 1 + 1")
    assert [e["type"] for e in events] == ["route", "approval_required"]
    assert ag.pending and ag.pending["name"] == "run_python_calculation"
    assert runs == []                               # nothing ran yet

    events = ag.approve(actor="alice")
    assert runs == ["result=1+1"]
    assert events[-1]["type"] == "answer"
