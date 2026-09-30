"""Item 11: every user-visible action lands in the audit chain, by name."""

import json

import pytest

from conftest import ADMIN_PW, button, sign_in
from core import accounts, audit


def _events(path, name=None):
    recs = [json.loads(l) for l in path.read_text(encoding="utf-8")
            .splitlines() if l.strip()] if path.exists() else []
    return [r for r in recs if name is None or r["event"] == name]


@pytest.fixture
def seeded(fresh_dbs, audit_file):
    accounts.init(bootstrap_admin={"username": "admin", "password": ADMIN_PW,
                                   "full_name": "A"})
    accounts.register(username="dev", password="dev-pass-123", full_name="D")
    return audit_file


# --- logins ------------------------------------------------------------------
def test_successful_login_is_audited(seeded):
    assert accounts.authenticate("admin", ADMIN_PW)["ok"]
    [e] = _events(seeded, "user.login")
    assert e["actor"] == "admin" and e["payload"]["role"] == "admin"


@pytest.mark.parametrize("user,pw,reason", [
    ("admin", "wrong-password", "bad_password"),
    ("ghost", "whatever-123", "unknown_user"),
    ("dev", "dev-pass-123", "status_pending"),
])
def test_failed_login_is_audited_without_password(seeded, user, pw, reason):
    assert not accounts.authenticate(user, pw)["ok"]
    [e] = _events(seeded, "user.login_failed")
    assert e["actor"] == user and e["payload"]["reason"] == reason
    assert pw not in json.dumps(e)


# --- approvals carry the real username -----------------------------------------
def _agent_with_pending(monkeypatch):
    import agent as agent_mod
    ag = agent_mod.Agent(role="operator")
    monkeypatch.setattr(ag, "_advance", lambda: [])       # no LLM needed
    ag.pending = {"name": "run_python_calculation",
                  "tool": {"fn": lambda args: {"ok": True, "result": 2},
                           "requires_approval": True},
                  "arguments": {"code": "result = 1 + 1"}}
    return ag


def test_approval_records_username(audit_file, monkeypatch):
    ag = _agent_with_pending(monkeypatch)
    ag.approve(actor="alice")
    [e] = _events(audit_file, "agent.tool_approved")
    assert e["actor"] == "alice"
    assert not [r for r in _events(audit_file) if r["actor"] == "human"]


def test_rejection_records_username(audit_file, monkeypatch):
    ag = _agent_with_pending(monkeypatch)
    ag.reject("bob", "not today")
    [e] = _events(audit_file, "agent.tool_declined")
    assert e["actor"] == "bob" and e["payload"]["reason"] == "not today"


# --- uploads -------------------------------------------------------------------
def test_upload_is_saved_inside_uploads_and_audited(tmp_path, monkeypatch,
                                                    audit_file):
    import config
    from core import kb
    monkeypatch.setattr(config, "UPLOADS", tmp_path / "uploads")
    dest = kb.save_upload(r"..\..\evil/../MOC-99_note.txt", b"hello",
                          user={"username": "carol", "role": "admin"})
    assert dest == tmp_path / "uploads" / "MOC-99_note.txt"
    assert dest.read_bytes() == b"hello"
    [e] = _events(audit_file, "corpus.upload")
    assert e["actor"] == "carol" and e["payload"]["filename"] == dest.name
    assert len(e["payload"]["sha256"]) == 64


# --- through the real app ----------------------------------------------------
def test_app_audits_failed_login_login_and_logout(app, audit_file):
    sign_in(app, password="not-the-password")
    assert app.session_state["user"] is None
    assert _events(audit_file, "user.login_failed")

    sign_in(app)
    assert _events(audit_file, "user.login")[-1]["actor"] == "admin"

    button(app, "Sign out").click().run()
    [e] = _events(audit_file, "user.logout")
    assert e["actor"] == "admin"


def test_app_audits_question_cache_hit_and_source_view(app, audit_file,
                                                       tmp_path, monkeypatch):
    from core import answercache
    monkeypatch.setattr(answercache, "_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(answercache, "_embed", lambda _q: None)
    q = "What is the changeover procedure for P-2104B?"
    answercache.put(q, "Follow SOP-CDU2-014 step 5 [SOP-CDU2-014 p.3].",
                    username="admin", citations=["SOP-CDU2-014 p.3"],
                    verification={"ok": True, "verified": [],
                                  "unverified": [], "summary": "ok"})

    sign_in(app)
    app.chat_input[0].set_value(q).run()

    [asked] = _events(audit_file, "chat.question")
    assert asked["actor"] == "admin" and asked["payload"]["question"] == q
    [hit] = _events(audit_file, "answer.cache_hit")
    assert hit["actor"] == "admin" and hit["payload"]["match"] == "exact"

    button(app, "Open SOP-CDU2-014").click().run()
    [seen] = _events(audit_file, "source.viewed")
    assert seen["actor"] == "admin"
    assert seen["payload"]["citation"] == "SOP-CDU2-014 p.3"
