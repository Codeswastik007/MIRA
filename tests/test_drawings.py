"""Drawing revision comparison integrated into the workbench: the agent's
compare_drawing_revisions / draft_moc_from_revision_diff tools, the router,
the Drawings page, the MOC clause hook and the MOC guidance document."""

import json
import re

import pytest

import agent as agent_mod
import config
from conftest import REPO_DOCUMENTS, button, sign_in
from core import (accounts, answercache, chatstore, drawings, kb, llm,
                  moc_draft, rbac, revdiff, router)

MOC_HW = "Permanent - Engineering / Hardware"


def _events(path, name=None, actor=None):
    recs = [json.loads(line) for line in path.read_text(encoding="utf-8")
            .splitlines() if line.strip()] if path.exists() else []
    return [r for r in recs if (name is None or r["event"] == name)
            and (actor is None or r["actor"] == actor)]


@pytest.fixture(scope="session")
def sample_dir(tmp_path_factory):
    """The sample revisions, generated once per session."""
    d = tmp_path_factory.mktemp("drawings")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "DRAWINGS", d)
        drawings.samples(build=True)
    return d


@pytest.fixture
def dwg(sample_dir, tmp_path, monkeypatch, fresh_dbs, audit_file):
    """Samples in place; uploads and outputs in a scratch folder."""
    monkeypatch.setattr(config, "DRAWINGS", sample_dir)
    monkeypatch.setattr(config, "DRAWING_UPLOADS", tmp_path / "uploads")
    monkeypatch.setattr(config, "GENERATED", tmp_path / "generated")
    monkeypatch.setattr(answercache, "_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(answercache, "_embed", lambda _q: None)
    return drawings.samples()


def _approve_direct(ag, name, args, actor="op"):
    events = ag.request_tool(name, args)
    assert events[-1]["type"] == "approval_required", events
    return ag.approve(actor=actor)


# --- router -------------------------------------------------------------------
@pytest.mark.parametrize("q", [
    "Compare these drawing revisions",
    "What changed between Rev A and Rev B of PID-CDU2-007?",
    "Compare PID-CDU2-007_RevA.pdf with PID-CDU2-007_RevB_scan.jpg",
    "Diff the two P&IDs and draft an MOC from the revision diff",
])
def test_drawing_requests_go_to_the_tools_not_a_vision_model(q, fake_models):
    fake_models(["llama3.2:3b", "granite3.2-vision:2b"],
                caps={"llama3.2:3b": ["completion", "tools"],
                      "granite3.2-vision:2b": ["completion", "vision",
                                               "tools"]})
    for has_image in (False, True):
        c = router.classify(q, has_image=has_image)
        assert c.task == "drawing_diff", (q, has_image, c.scores)
    d = router.route("drawing_diff", need_tools=True, log=False)
    assert d.model == "llama3.2:3b"                 # not the vision model
    assert "vision" not in d.requires and "tools" in d.requires
    # And the agent offers the drawing tools for it.
    names = {t["function"]["name"]
             for t in agent_mod.Agent(role="operator").tool_schemas()}
    assert {"compare_drawing_revisions",
            "draft_moc_from_revision_diff"} <= names


def test_other_questions_are_not_drawing_comparisons():
    for q in ("What does this drawing show?", "What happened in "
              "INC-2026-0042?", "Compare the vibration of P-2104A and "
              "P-2104B", "Summarise the incident report"):
        assert router.classify(q).task != "drawing_diff", q


def test_drafting_is_an_alias_of_the_drafting_task(fake_models):
    fake_models(["llama3.2:3b"])
    assert router.route("drafting", log=False).task == "summarize"


def test_drawing_tools_are_gated_side_effect_tools():
    tools = agent_mod.Agent(role="operator").tools
    for name in ("compare_drawing_revisions", "draft_moc_from_revision_diff"):
        assert name in agent_mod.SIDE_EFFECT_TOOLS
        assert tools[name]["requires_approval"]
        assert rbac.TOOL_PERMISSIONS[name] == "tool.drawings"


# --- the compare tool ------------------------------------------------------------
def test_model_request_to_compare_waits_at_the_gate_then_runs(
        dwg, fake_models, monkeypatch, audit_file):
    fake_models(["llama3.2:3b"])
    replies = iter([
        {"content": "", "model": "m", "elapsed_s": 0.1,
         "raw_message": {"role": "assistant", "content": ""},
         "tool_calls": [{"function": {
             "name": "compare_drawing_revisions",
             "arguments": {"rev_a": "PID-CDU2-007_RevA.pdf",
                           "rev_b": "PID-CDU2-007_RevB.pdf"}}}]}])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: next(
        replies, {"content": "Four changes were found.", "model": "m",
                  "elapsed_s": 0.1, "tool_calls": [],
                  "raw_message": {"role": "assistant",
                                  "content": "Four changes were found."}}))
    ag = agent_mod.Agent(actor="op", role="operator", chat_id="c1")
    events = ag.ask("Compare these drawing revisions")
    assert ag.decision.task == "drawing_diff"
    assert events[-1]["type"] == "approval_required"
    assert not list((config.GENERATED / "revdiff").glob("**/*.json")) \
        if config.GENERATED.exists() else True       # nothing ran yet
    events = ag.approve(actor="op")
    res = events[0]["result"]
    assert res["ok"] and len(res["changes"]) == 4
    assert res["revisions"] == ["A", "B"] and res["changelist"].endswith(
        ".json")
    # The model sees the summary, never the private full result.
    tool_msgs = [m["content"] for m in ag.messages if m["role"] == "tool"]
    assert "_revdiff" not in tool_msgs[-1] and "changelist" in tool_msgs[-1]
    # Overlay files belong to this user and chat only.
    files = {f["filename"] for f in chatstore.list_files("op", "c1")}
    assert any(n.endswith("_overlay.pdf") for n in files)
    assert chatstore.list_files("other") == []
    assert events[-1]["type"] == "answer"


def test_refusal_reason_is_returned_as_is(dwg, audit_file):
    ag = agent_mod.Agent(actor="op", role="operator", chat_id="c1")
    events = _approve_direct(ag, "compare_drawing_revisions",
                             {"rev_a": "PID-CDU2-007_RevA.pdf",
                              "rev_b": "PID-CDU2-008_Rev0.pdf"})
    res = events[0]["result"]
    direct = revdiff.compare(dwg["rev_a_pdf"], dwg["unrelated_pdf"],
                             out_dir=config.GENERATED / "x")
    assert res["ok"] is False and res["refused"] is True
    assert res["reason"] == direct["reason"]               # verbatim
    assert res["alignment"]["ink_overlap"] < config.REVDIFF_MIN_INK_OVERLAP
    assert res["alignment"]["min_ink_overlap"] == \
        config.REVDIFF_MIN_INK_OVERLAP
    assert _events(audit_file, "revdiff.refused")
    assert chatstore.list_files("op") == []                  # nothing written


def test_revisions_are_named_not_pathed(dwg, tmp_path):
    secret = tmp_path / "secret.png"
    secret.write_bytes(b"x")
    ag = agent_mod.Agent(actor="op", role="operator", chat_id="c1")
    for bad in (str(secret), "../../config.py", r"C:\Windows\win.ini"):
        events = _approve_direct(ag, "compare_drawing_revisions",
                                 {"rev_a": bad,
                                  "rev_b": "PID-CDU2-007_RevB.pdf"})
        assert "No drawing named" in events[0]["result"]["error"]
    # Another user's upload is not reachable either.
    drawings.save_upload("Mine_RevA.pdf", dwg["rev_a_pdf"].read_bytes(),
                         user={"username": "alice", "role": "operator"},
                         chat_id="a1")
    with pytest.raises(FileNotFoundError):
        drawings.resolve("Mine_RevA.pdf", username="bob", chat_id="b1")
    assert drawings.resolve("Mine_RevA.pdf", username="alice",
                            chat_id="a9").name == "Mine_RevA.pdf"


def test_upload_needs_the_drawings_permission(dwg, audit_file):
    with pytest.raises(rbac.PermissionDenied):
        drawings.save_upload("X_RevA.pdf", b"%PDF",
                             user={"username": "emp", "role": "employee"},
                             chat_id="c")
    [e] = _events(audit_file, "rbac.denied", "emp")
    assert e["payload"]["permission"] == "tool.drawings"
    assert not (config.DRAWING_UPLOADS / "emp").exists()


# --- the MOC tool and its hooks --------------------------------------------------
def test_draft_moc_tool_uses_the_routed_model_and_cited_clauses(
        dwg, repo_kb, fake_models, monkeypatch, audit_file):
    fake_models(["llama3.2:3b"])
    asked = []

    def chat(messages, **kw):
        asked.append(kw.get("model"))
        return {"content": MOC_HW, "model": kw.get("model")}

    monkeypatch.setattr(llm, "chat", chat)
    ag = agent_mod.Agent(actor="op", role="operator", chat_id="c1",
                         display_name="Operator One")
    res = _approve_direct(ag, "compare_drawing_revisions",
                          {"rev_a": "PID-CDU2-007_RevA.pdf",
                           "rev_b": "PID-CDU2-007_RevB.pdf"})[0]["result"]
    moc = _approve_direct(ag, "draft_moc_from_revision_diff",
                          {"changelist": res["changelist"]})[0]["result"]
    assert moc["ok"] and moc["filename"].endswith(".docx")
    assert moc["category"] == {"category": MOC_HW, "method": "llm",
                               "rationale": moc["category"]["rationale"]}
    assert asked == ["llama3.2:3b"]                    # via router "drafting"
    decisions = [e for e in _events(audit_file, "router.decision")
                 if e["payload"]["task"] == "summarize"]
    assert decisions
    cited = " ".join(moc["cited_clauses"])
    for clause in ("6.1 Relief device", "6.2 Valve", "6.3 Instrument",
                   "6.4 Line"):
        assert f"MOC-GUIDE-001 p.2 \u00a7{clause}" in cited, clause
    from docx import Document
    doc = Document(moc["path"])
    text = "\n".join(c.text for t in doc.tables for r in t.rows
                     for c in r.cells)
    assert "Operator One" in text and "[Originator]" not in text
    assert "retrieved" in text
    assert moc["filename"] in {f["filename"]
                               for f in chatstore.list_files("op", "c1")}


def test_best_clauses_cites_the_clause_not_the_chunk_label():
    hits = [{"citation": "MOC-GUIDE-001 p.2 (6.2 Valve changes - "
                         "requirements)",
             "text": "[MOC-GUIDE-001 | x | page 2 | section: 6.2]\n"
                     "6.1 Relief device changes - requirements\n"
                     "Adding, removing or re-setting a relief valve needs a "
                     "relief study and a flare load check.\n"
                     "6.2 Valve changes - requirements\n"
                     "A new isolation valve must match the piping class of "
                     "the line."}]
    [c] = moc_draft.best_clauses(hits, "relief device changes requirements",
                                 2)
    assert c["citation"] == ("MOC-GUIDE-001 p.2 \u00a76.1 Relief device "
                             "changes - requirements")
    assert c["body"].startswith("6.1 Relief") and "piping class" not in \
        c["body"]


def test_routed_hooks_without_a_drafting_model_fall_back_to_rules(
        fake_models):
    fake_models([])
    classify, search, model = moc_draft.routed_hooks(actor="t")
    assert classify is None and model is None and callable(search)


# --- the MOC guidance document -----------------------------------------------------
def test_moc_guidance_is_in_the_corpus_and_indexed(repo_kb):
    man = json.loads((REPO_DOCUMENTS / "manifest.json").read_text(
        encoding="utf-8"))
    [entry] = [d for d in man["documents"] if d["doc_id"] == "MOC-GUIDE-001"]
    assert entry["title"] == "MOC Procedure Guidance (synthetic)"
    assert entry["synthetic"] and man["document_count"] == \
        len(man["documents"])
    text = " ".join(c["text"] for c in repo_kb._CHUNKS
                    if c.get("doc_id") == "MOC-GUIDE-001")
    assert "OISD-GDN-178" in text
    for heading in ("CHANGE CATEGORIES", "HAZARD SCREENING AND HAZOP",
                    "REQUIRED REVIEWS", "DOCUMENTS TO UPDATE",
                    "APPROVAL AUTHORITY", "6.1 Relief device changes"):
        assert heading in text, heading
    assert config.MOC_CLAUSE_SOURCES == ["MOC-GUIDE-001"]


def test_revdiff_knobs_live_in_config(dwg):
    import inspect
    src = inspect.getsource(revdiff)
    assert not re.search(r"(?m)^REVDIFF_\w+\s*=", src)
    assert not re.search(r"(?m)^OCR_MAX_GLYPH_MM\s*=", src)
    for name in ("REVDIFF_DPI", "REVDIFF_MIN_INK_OVERLAP",
                 "REVDIFF_TOLERANCE_MM", "OCR_MAX_GLYPH_MM"):
        assert hasattr(config, name), name


def test_changing_the_config_knob_changes_the_comparison(dwg, monkeypatch,
                                                         tmp_path):
    monkeypatch.setattr(config, "REVDIFF_MIN_INK_OVERLAP", 0.9999)
    monkeypatch.setattr(config, "REVDIFF_GOOD_INK_OVERLAP", 0.99999)
    res = revdiff.compare(dwg["rev_a_png"], dwg["rev_b_scan"],
                          out_dir=tmp_path)
    assert res["ok"] is False and "Alignment is poor" in res["reason"]


# --- the Drawings page ------------------------------------------------------------
def _user(app, name, role):
    sign_in(app)
    accounts.register(username=name, password=f"{name}-pass-123",
                      full_name=f"{name.title()} User")
    accounts.approve(name, approved_by="admin", role=role)
    button(app, "Sign out").click().run()
    sign_in(app, name, f"{name}-pass-123")
    button(app, "Drawings").click().run()
    assert not app.exception


def test_employee_is_refused_on_the_drawings_page(app, dwg, fake_models,
                                                  audit_file):
    fake_models([])
    _user(app, "emp", "employee")
    assert any("cannot compare drawings" in w.value for w in app.warning)
    app.selectbox(key="dwg_a").select("PID-CDU2-007_RevA.pdf")
    app.selectbox(key="dwg_b").select("PID-CDU2-007_RevB.pdf").run()
    button(app, "Compare").click().run()
    assert not app.exception
    assert any("Not permitted" in e.value for e in app.error)
    assert not [b for b in app.button if b.label == "Approve and run"]
    denied = [e for e in _events(audit_file, "rbac.denied", "emp")
              if e["payload"]["permission"] == "tool.drawings"]
    assert denied and denied[0]["payload"]["tool"] == \
        "compare_drawing_revisions"
    assert not _events(audit_file, "revdiff.compare")


def test_operator_compares_approves_drafts_and_downloads(
        app, dwg, repo_kb, fake_models, monkeypatch, audit_file):
    fake_models(["llama3.2:3b"])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: {
        "content": MOC_HW, "model": "llama3.2:3b"})
    _user(app, "op", "operator")
    app.selectbox(key="dwg_a").select("PID-CDU2-007_RevA.pdf")
    app.selectbox(key="dwg_b").select("PID-CDU2-007_RevB.pdf").run()
    button(app, "Compare").click().run()
    assert [b for b in app.button if b.label == "Approve and run"]
    assert not _events(audit_file, "revdiff.compare")      # gate holds
    button(app, "Approve and run").click().run()
    assert not app.exception
    [cmp_] = _events(audit_file, "revdiff.compare", "op")
    assert cmp_["payload"]["changes"] == 4
    assert app.get("imgs") or app.get("image")            # the overlay
    rows = [r for d in app.dataframe for r in d.value.to_dict("records")]
    assert {r.get("Type") for r in rows} >= {"added", "removed", "modified"}
    labels = [d.proto.label for d in app.get("download_button")]
    assert "Download the redline (PDF)" in labels

    button(app, "Draft MOC").click().run()
    button(app, "Approve and run").click().run()
    assert not app.exception
    assert any("Draft MOC written" in s.value for s in app.success)
    labels = [d.proto.label for d in app.get("download_button")]
    assert "Download the draft MOC (DOCX)" in labels
    chat_id = app.session_state["drawing_chat"]
    made = {f["filename"] for f in chatstore.list_files("op", chat_id)}
    assert any(n.startswith("moc_draft_") for n in made)
    assert any(n.endswith("_overlay.pdf") for n in made)
    [gen] = [e for e in _events(audit_file, "output.generated")
             if e["payload"]["filename"].startswith("moc_draft_")]
    approvals = _events(audit_file, "agent.tool_approved", "op")
    assert [a["payload"]["tool"] for a in approvals] == [
        "compare_drawing_revisions", "draft_moc_from_revision_diff"]


def test_refusal_on_the_page_shows_the_reason_and_numbers(app, dwg,
                                                          fake_models):
    fake_models([])
    _user(app, "op", "operator")
    app.selectbox(key="dwg_a").select("PID-CDU2-007_RevA.pdf")
    app.selectbox(key="dwg_b").select("PID-CDU2-008_Rev0.pdf").run()
    button(app, "Compare").click().run()
    button(app, "Approve and run").click().run()
    assert not app.exception
    assert any("Comparison refused:" in e.value for e in app.error)
    rows = [r for d in app.dataframe for r in d.value.to_dict("records")]
    assert any(r.get("Measure") == "ink overlap" for r in rows)
    assert not [b for b in app.button if b.label == "Draft MOC"]
