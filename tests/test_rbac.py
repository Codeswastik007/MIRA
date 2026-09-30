"""Pass 5, item 3: real roles. Every role is tried against every permission
through the function that actually performs the action (not the UI), and
every refusal must be in the audit chain as rbac.denied."""

import ast
import json

import pytest

import agent as agent_mod
import config
from conftest import ADMIN_PW, ROOT, button, sign_in
from core import (accounts, answercache, audit, chatstore, globalfetch, kb,
                  llm, rbac, sandbox)

ROLES = rbac.ROLES


def _user(role):
    return {"username": f"u_{role}", "role": role}


def _allowed(perm, role):
    return role in rbac._BY_ID[perm]["roles"]


def _events(path, name=None, actor=None):
    recs = [json.loads(line) for line in path.read_text(encoding="utf-8")
            .splitlines() if line.strip()] if path.exists() else []
    return [r for r in recs if (name is None or r["event"] == name)
            and (actor is None or r["actor"] == actor)]


def _denied(path, role, perm):
    return [e for e in _events(path, "rbac.denied", f"u_{role}")
            if e["payload"]["permission"] == perm]


def _reply(content="", call=None):
    calls = [{"function": {"name": call[0], "arguments": call[1]}}] \
        if call else []
    return {"content": content, "tool_calls": calls, "model": "m",
            "elapsed_s": 0.1, "raw_message": {"role": "assistant",
                                              "content": content}}


def _script(monkeypatch, *replies, seen=None):
    """llm.chat returns these replies in order, then a plain answer."""
    it = iter(replies)

    def chat(messages, **kw):
        if seen is not None:
            seen.append({"messages": [dict(m) for m in messages],
                         "tools": kw.get("tools")})
        return next(it, _reply("Done [SOP-CDU2-014 p.1]."))

    monkeypatch.setattr(llm, "chat", chat)


@pytest.fixture
def ran(monkeypatch):
    """Record sandbox runs and file generation instead of doing them."""
    calls = []
    monkeypatch.setattr(sandbox, "run", lambda code, data=None, **k: (
        calls.append(("code", code)) or {"ok": True, "result": 2,
                                         "stdout": "", "error": None,
                                         "rejected_because": [],
                                         "elapsed_s": 0.1, "artifacts": []}))
    return calls


# --- the table itself --------------------------------------------------------
def test_every_role_against_every_permission():
    """Each permission has its own matrix test below, and the policy
    refuses unknown roles and unknown permissions."""
    names = {n.name for n in ast.walk(ast.parse(
        (ROOT / "tests" / "test_rbac.py").read_text(encoding="utf-8")))
        if isinstance(n, ast.FunctionDef)}
    for p in rbac.PERMISSIONS:
        matrix = "test_matrix_" + p["id"].split(".", 1)[-1] \
            .replace(".", "_") if p["id"].startswith("tool.") else \
            "test_matrix_" + p["id"].replace(".", "_")
        assert f"tests/test_rbac.py::{matrix}" in p["evidence"], p["id"]
        assert matrix in names, matrix
        for role in ROLES:
            assert rbac.can(role, p["id"]) == (role in p["roles"])
            assert rbac.can({"role": role}, p["id"]) == (role in p["roles"])
    assert not rbac.can("superuser", "read")
    assert not rbac.can("admin", "no.such.permission")
    assert not rbac.can(None, "read")
    # Employee: read only. Operator: + code/files via the gate. Admin: all.
    assert [p["id"] for p in rbac.PERMISSIONS if rbac.can("employee", p["id"])
            ] == ["read"]
    assert {p["id"] for p in rbac.PERMISSIONS if rbac.can("operator", p["id"])
            } == {"read", "tool.run_code", "tool.generate_files",
                  "tool.drawings", "tool.approve"}
    assert all(rbac.can("admin", p["id"]) for p in rbac.PERMISSIONS)


def test_every_permission_names_existing_tests():
    for p in rbac.PERMISSIONS:
        assert p["evidence"]
        for ref in p["evidence"]:
            file, _, func = ref.partition("::")
            tree = ast.parse((ROOT / file).read_text(encoding="utf-8"))
            assert func in {n.name for n in ast.walk(tree)
                            if isinstance(n, ast.FunctionDef)}, ref


def test_security_page_shows_the_permission_table(app):
    sign_in(app)
    button(app, "Security").click().run()
    assert not app.exception
    tables = [d.value.to_dict("records") for d in app.dataframe]
    assert rbac.table() in tables
    page = "\n".join(m.value for m in app.markdown)
    for p in rbac.PERMISSIONS:
        for ref in p["evidence"]:
            assert ref in page


# --- one test per permission, through the real enforcement point --------------
def test_matrix_read(repo_kb, fake_models, monkeypatch, audit_file):
    fake_models(["qwen2.5:7b-instruct"])
    for role in ROLES:
        _script(monkeypatch,
                _reply(call=("search_knowledge_base",
                             {"query": "P-2104B vibration alert limit"})),
                _reply("The alert limit is 7.1 mm/s [SOP-CDU2-014 p.1]."))
        ag = agent_mod.Agent(actor=f"u_{role}", role=role)
        events = ag.ask("What is the vibration alert limit for P-2104B?")
        results = [e for e in events if e["type"] == "tool_result"]
        assert results and not results[0]["result"].get("denied"), role
        assert events[-1]["type"] == "answer", role
        assert not _events(audit_file, "rbac.denied", f"u_{role}")


def _check_gated(tool, args, perm, fake_models, monkeypatch, audit_file,
                 ran, question):
    fake_models(["qwen2.5:7b-instruct"])
    for role in ROLES:
        _script(monkeypatch, _reply(call=(tool, args)))
        ag = agent_mod.Agent(actor=f"u_{role}", role=role)
        events = ag.ask(question)
        kinds = [e["type"] for e in events]
        if _allowed(perm, role):
            assert kinds[-1] == "approval_required", (role, kinds)
            assert ag.pending and ag.pending["name"] == tool
            assert not _denied(audit_file, role, perm)
        else:
            assert "approval_required" not in kinds, (role, kinds)
            assert ag.pending is None
            err = next(e for e in events if e["type"] == "tool_error"
                       and e["name"] == tool)
            assert err["result"]["denied"] and "Not permitted" in \
                err["result"]["error"]
            [d] = _denied(audit_file, role, perm)
            assert d["payload"]["tool"] == tool and \
                d["payload"]["stage"] == "request"
    assert ran == []                    # nothing ran: nobody approved


def test_matrix_run_code(fake_models, monkeypatch, audit_file, ran):
    _check_gated("run_python_calculation", {"code": "result = 1 + 1"},
                 "tool.run_code", fake_models, monkeypatch, audit_file, ran,
                 "Calculate 1 + 1")


def test_matrix_generate_files(fake_models, monkeypatch, audit_file, ran):
    _check_gated("generate_document",
                 {"format": "docx", "title": "T", "content_markdown": "# T"},
                 "tool.generate_files", fake_models, monkeypatch, audit_file,
                 ran, "Calculate the total and write it up")


def test_employee_code_request_is_denied_before_the_gate(
        fake_models, monkeypatch, audit_file, ran):
    fake_models(["qwen2.5:7b-instruct"])
    seen = []
    _script(monkeypatch, _reply(call=("run_python_calculation",
                                      {"code": "result = 6 * 7"})),
            seen=seen)
    ag = agent_mod.Agent(actor="u_employee", role="employee")
    events = ag.ask("Calculate 6 * 7")
    offered = {t["function"]["name"] for t in seen[0]["tools"]}
    assert offered.isdisjoint(rbac.TOOL_PERMISSIONS)     # not even offered
    assert "not permitted to" in seen[0]["messages"][0]["content"]
    assert ag.pending is None and ran == []
    assert not _events(audit_file, "agent.approval_requested")
    assert _denied(audit_file, "employee", "tool.run_code")
    assert events[-1]["type"] == "answer"


def test_text_tool_call_is_checked_too(fake_models, monkeypatch, audit_file,
                                       ran):
    """A tool call written as text (not offered, but parsed anyway) is
    refused the same way."""
    fake_models(["qwen2.5:7b-instruct"])
    text = json.dumps({"name": "generate_chart", "arguments": {
        "title": "t", "x": [1, 2], "series": {"a": [1, 2]}}})
    _script(monkeypatch, _reply(text))
    ag = agent_mod.Agent(actor="u_employee", role="employee")
    events = ag.ask("Calculate the trend of 1 and 2")
    assert ag.pending is None
    assert any(e["type"] == "tool_error" and e["name"] == "generate_chart"
               and e["result"].get("denied") for e in events)
    assert _denied(audit_file, "employee", "tool.generate_files")


def test_matrix_drawings(audit_file):
    """Both drawing tools, requested by a page or a model, for each role;
    and approving a drawing step with each role."""
    for role in ROLES:
        for tool, args in (("compare_drawing_revisions",
                            {"rev_a": "A.pdf", "rev_b": "B.pdf"}),
                           ("draft_moc_from_revision_diff",
                            {"changelist": "x.json"})):
            ag = agent_mod.Agent(actor=f"u_{role}", role=role, chat_id="c")
            events = ag.request_tool(tool, args)
            if _allowed("tool.drawings", role):
                assert events[-1]["type"] == "approval_required", role
                assert ag.pending["name"] == tool
            else:
                assert events[-1]["result"]["denied"] and ag.pending is None
        if not _allowed("tool.drawings", role):
            assert len(_denied(audit_file, role, "tool.drawings")) == 2
        runs = []
        ag = agent_mod.Agent(actor="u_operator", role="operator")
        ag.pending = {"name": "compare_drawing_revisions", "direct": True,
                      "tool": {"fn": lambda a: runs.append(a) or {"ok": True},
                               "requires_approval": True},
                      "arguments": {"rev_a": "A.pdf", "rev_b": "B.pdf"}}
        ag.approve(actor=f"u_{role}", role=role)
        assert bool(runs) == _allowed("tool.drawings", role), role


def test_matrix_approve(monkeypatch, audit_file):
    for role in ROLES:
        runs = []
        ag = agent_mod.Agent(actor="u_operator", role="operator")
        monkeypatch.setattr(ag, "_advance", lambda: [])
        ag.pending = {"name": "run_python_calculation",
                      "tool": {"fn": lambda a: runs.append(a) or
                               {"ok": True, "result": 2},
                               "requires_approval": True},
                      "arguments": {"code": "result = 1 + 1"}}
        events = ag.approve(actor=f"u_{role}", role=role)
        assert ag.pending is None
        if _allowed("tool.approve", role):
            assert runs and events[0]["type"] == "tool_result", role
            assert not _denied(audit_file, role, "tool.approve")
        else:
            assert runs == [] and events[0]["result"]["denied"], role
            assert _denied(audit_file, role, "tool.approve")
            assert not _events(audit_file, "agent.tool_approved",
                               f"u_{role}")


def test_role_change_applies_to_an_open_conversation():
    ag = agent_mod.Agent(actor="x", role="operator")
    assert "run_python_calculation" in {
        t["function"]["name"] for t in ag.tool_schemas()}
    ag.set_role("employee")
    assert not {t["function"]["name"] for t in ag.tool_schemas()} & \
        set(rbac.TOOL_PERMISSIONS)
    assert "not permitted to" in ag.messages[0]["content"]


def test_matrix_corpus_upload(tmp_path, monkeypatch, audit_file):
    monkeypatch.setattr(config, "UPLOADS", tmp_path / "uploads")
    for role in ROLES:
        name = f"NOTE-{role}.txt"
        if _allowed("corpus.upload", role):
            kb.save_upload(name, b"x", user=_user(role))
            assert (tmp_path / "uploads" / name).exists()
        else:
            with pytest.raises(rbac.PermissionDenied):
                kb.save_upload(name, b"x", user=_user(role))
            assert not (tmp_path / "uploads" / name).exists()
            assert _denied(audit_file, role, "corpus.upload")


def test_matrix_corpus_rebuild(monkeypatch, audit_file, tmp_path):
    monkeypatch.setattr(answercache, "_FILE", tmp_path / "cache.json")
    calls = []
    monkeypatch.setattr(kb, "build_index", lambda **kw: calls.append(kw) or
                        {"chunks": 0, "documents": 0, "elapsed_s": 0})
    for role in ROLES:
        if _allowed("corpus.rebuild", role):
            kb.rebuild(_user(role))
        else:
            with pytest.raises(rbac.PermissionDenied):
                kb.rebuild(_user(role))
            assert _denied(audit_file, role, "corpus.rebuild")
    assert len(calls) == 1                         # admin only
    assert calls[0]["allow_vision"] == bool(config.INDEX_WITH_VISION)


def test_matrix_cache_clear_all(monkeypatch, audit_file, tmp_path):
    monkeypatch.setattr(answercache, "_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(answercache, "_embed", lambda _q: None)
    for role in ROLES:
        answercache.put("q", "a", username="alice")
        if _allowed("corpus.rebuild", role):
            assert answercache.clear_all(_user(role)) == 1
            assert answercache.get("q", username="alice") is None
        else:
            with pytest.raises(rbac.PermissionDenied):
                answercache.clear_all(_user(role))
            assert answercache.get("q", username="alice")
            assert _denied(audit_file, role, "corpus.rebuild")


def test_matrix_global_use(audit_file):
    globalfetch.set_enabled(True, user=_user("admin"))
    for role in ROLES:
        if _allowed("global.use", role):
            assert globalfetch._require(_user(role), "fetch", {}) == \
                f"u_{role}"
            assert globalfetch.allowed_for(_user(role))
        else:
            with pytest.raises(globalfetch.GlobalFetchError):
                globalfetch._require(_user(role), "fetch", {})
            assert not globalfetch.allowed_for(_user(role))
            assert _events(audit_file, "global.refused", f"u_{role}")


def test_matrix_global_toggle(audit_file):
    for role in ROLES:
        if _allowed("global.toggle", role):
            globalfetch.set_enabled(True, user=_user(role))
            assert globalfetch.enabled()
            globalfetch.set_enabled(False, user=_user(role))
        else:
            with pytest.raises(PermissionError):
                globalfetch.set_enabled(True, user=_user(role))
            assert not globalfetch.enabled()
            assert _events(audit_file, "global.toggle_refused", f"u_{role}")


def test_matrix_users_manage(app, audit_file):
    sign_in(app)                                    # creates the accounts DB
    for role in ("operator", "employee"):
        accounts.register(username=f"u_{role}", password="role-pass-123",
                          full_name=role)
        accounts.approve(f"u_{role}", approved_by="admin", role=role)
    button(app, "Sign out").click().run()
    for role in ROLES:
        user, pw = ("admin", ADMIN_PW) if role == "admin" else \
            (f"u_{role}", "role-pass-123")
        sign_in(app, user, pw)
        app.session_state["page"] = "admin"         # navigate directly
        app.run()
        tabs = [t for t in app.tabs if "Pending Requests" in str(t.label)]
        if _allowed("users.manage", role):
            assert tabs and not app.error
        else:
            assert not tabs
            assert any("Administrator role required" in e.value
                       for e in app.error)
            assert _denied(audit_file, role, "users.manage")
        button(app, "Sign out").click().run()


def test_matrix_audit_export(audit_file):
    audit.log("x", {})
    for role in ROLES:
        if _allowed("audit.export", role):
            assert "AUDIT TRAIL VERIFICATION REPORT" in \
                audit.export_report_for(_user(role))
            assert _events(audit_file, "audit.exported", f"u_{role}")
        else:
            with pytest.raises(rbac.PermissionDenied):
                audit.export_report_for(_user(role))
            assert _denied(audit_file, role, "audit.export")


def test_matrix_outputs_view_all(fresh_dbs, audit_file, monkeypatch,
                                 tmp_path):
    monkeypatch.setattr(answercache, "_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(answercache, "_embed", lambda _q: None)
    answercache.put("secret q", "secret a", username="alice", chat_id="c1")
    for role in ROLES:
        if _allowed("outputs.view_all", role):
            view = chatstore.view_user_outputs(_user(role), "alice")
            assert [a["question"] for a in view["answers"]] == ["secret q"]
        else:
            with pytest.raises(rbac.PermissionDenied):
                chatstore.view_user_outputs(_user(role), "alice")
            assert _denied(audit_file, role, "outputs.view_all")


# --- through the real app ------------------------------------------------------
def test_employee_in_the_app_never_gets_an_approval_card(
        app, fake_models, monkeypatch, audit_file, ran, tmp_path):
    monkeypatch.setattr(answercache, "_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(answercache, "_embed", lambda _q: None)
    fake_models(["qwen2.5:7b-instruct"])
    sign_in(app)
    accounts.register(username="emp", password="emp-pass-123", full_name="E")
    accounts.approve("emp", approved_by="admin", role="employee")
    button(app, "Sign out").click().run()
    _script(monkeypatch, _reply(call=("run_python_calculation",
                                      {"code": "result = 6 * 7"})),
            _reply("An operator or administrator can run this calculation."))
    sign_in(app, "emp", "emp-pass-123")
    app.chat_input[0].set_value("Calculate 6 * 7").run()
    assert not app.exception
    assert not [b for b in app.button if b.label == "Approve and run"]
    assert ran == []
    assert [e for e in _events(audit_file, "rbac.denied", "emp")
            if e["payload"]["permission"] == "tool.run_code"]
    # Corpus actions are not offered to an employee at all.
    button(app, "Corpus").click().run()
    assert not [b for b in app.button if b.label in ("Rebuild index",
                                                     "Clear answer cache")]
