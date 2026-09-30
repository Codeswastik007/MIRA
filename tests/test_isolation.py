"""Pass 5, item 2: per-user isolation. Cached answers and generated files
belong to the user (and chat) that produced them. User B never sees user A's;
an administrator can, but only on the Admin page, and every view is audited."""

import json

import pytest

import agent as agent_mod
from conftest import button, sign_in
from core import accounts, answercache, chatstore, outputs

Q = "What is the changeover procedure for P-2104B?"
SECRET = "ALICE-ONLY answer: follow SOP-CDU2-014 step 5 [SOP-CDU2-014 p.3]."


def _events(path, name=None, actor=None):
    recs = [json.loads(line) for line in path.read_text(encoding="utf-8")
            .splitlines() if line.strip()] if path.exists() else []
    return [r for r in recs if (name is None or r["event"] == name)
            and (actor is None or r["actor"] == actor)]


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(answercache, "_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(answercache, "_embed", lambda _q: None)
    return answercache


def _ok():
    return {"ok": True, "verified": [], "unverified": [], "summary": "ok"}


# --- the cache ---------------------------------------------------------------
def test_cache_lookup_never_crosses_users(cache, monkeypatch):
    cache.put(Q, SECRET, username="alice", chat_id="c1", verification=_ok())
    assert cache.get(Q, username="bob") is None
    assert cache.get(Q, username="") is None
    hit = cache.get(Q, username="alice")
    assert hit["answer"] == SECRET and hit["chat_id"] == "c1"
    # A reworded question is matched on its embedding - still per user.
    monkeypatch.setattr(answercache, "_embed", lambda _q: [1.0, 0.0, 0.0])
    cache.put(Q, SECRET, username="alice", chat_id="c1", verification=_ok())
    reworded = "How do I change over P-2104B?"
    assert cache.get(reworded, username="alice")["match"] == "similar"
    assert cache.get(reworded, username="bob") is None
    assert cache.stats("bob")["entries"] == 0
    assert cache.stats("alice")["entries"] == 1
    assert [e["question"] for e in cache.entries("alice")] == [Q]
    assert cache.entries("bob") == []


def test_unowned_legacy_entries_are_never_served(cache):
    fp = answercache.index_fingerprint()
    answercache._FILE.write_text(json.dumps({"fingerprint": fp, "entries": {
        answercache._qkey(Q): {"question": Q, "answer": SECRET, "ts": 1}}}),
        encoding="utf-8")
    for user in ("alice", "bob", "admin"):
        assert answercache.get(Q, username=user) is None


# --- files -------------------------------------------------------------------
def test_files_are_listed_per_user_and_chat(fresh_dbs):
    chatstore.record_file(filename="a1.docx", path="p", username="alice",
                          chat_id="c1", kind="docx", size_kb=1)
    chatstore.record_file(filename="a2.xlsx", path="p", username="alice",
                          chat_id="c2", kind="xlsx", size_kb=1)
    assert [f["filename"] for f in chatstore.list_files("alice", "c1")] == \
        ["a1.docx"]
    assert {f["filename"] for f in chatstore.list_files("alice")} == \
        {"a1.docx", "a2.xlsx"}
    assert chatstore.list_files("bob") == []
    assert chatstore.list_files("bob", "c1") == []


def test_agent_records_file_owner_and_chat(fresh_dbs, audit_file,
                                           monkeypatch, tmp_path):
    made = tmp_path / "report_x.docx"
    made.write_bytes(b"docx")
    monkeypatch.setattr(outputs, "make_docx", lambda *a, **k: {
        "ok": True, "path": str(made), "filename": made.name,
        "size_kb": 0.1})
    ag = agent_mod.Agent(actor="alice", role="operator", chat_id="chat-A")
    monkeypatch.setattr(ag, "_model", lambda: "m")
    monkeypatch.setattr(ag, "_advance", lambda: [])
    ag.pending = {"name": "generate_document",
                  "tool": ag.tools["generate_document"],
                  "arguments": {"format": "docx", "title": "T",
                                "content_markdown": "# T"}}
    ag.approve(actor="alice")
    [f] = chatstore.list_files("alice", "chat-A")
    assert f["filename"] == made.name and f["username"] == "alice"
    assert chatstore.list_files("alice", "chat-B") == []
    assert chatstore.list_files("bob") == []


# --- through the real app ----------------------------------------------------
def _two_users(app):
    sign_in(app)                                    # creates the DBs + admin
    for u in ("alice", "bob"):
        accounts.register(username=u, password=f"{u}-pass-123", full_name=u)
        accounts.approve(u, approved_by="admin", role="operator")
    button(app, "Sign out").click().run()


def test_user_b_never_gets_user_a_cached_answer_in_the_app(
        app, cache, repo_kb, fake_models, audit_file):
    fake_models([])                  # no chat model: B gets search-only
    _two_users(app)
    cache.put(Q, SECRET, username="alice", chat_id="c1",
              citations=["SOP-CDU2-014 p.3"], verification=_ok())

    sign_in(app, "bob", "bob-pass-123")
    app.chat_input[0].set_value(Q).run()
    assert not app.exception
    assert not _events(audit_file, "answer.cache_hit", "bob")
    assert not any("ALICE-ONLY" in m.value for m in app.markdown)
    button(app, "Sign out").click().run()

    sign_in(app, "alice", "alice-pass-123")         # the owner still gets it
    app.chat_input[0].set_value(Q).run()
    assert _events(audit_file, "answer.cache_hit", "alice")
    assert any("ALICE-ONLY" in m.value for m in app.markdown)


def _downloads(app):
    return [d.proto.label for d in app.get("download_button")]


def test_user_b_never_sees_user_a_files_in_the_app(app, fake_models,
                                                   tmp_path):
    fake_models([])
    _two_users(app)
    f = tmp_path / "alice_report.docx"
    f.write_bytes(b"alice")

    sign_in(app, "alice", "alice-pass-123")
    chat_a = app.session_state["active_chat"]
    chatstore.record_file(filename=f.name, path=str(f), username="alice",
                          chat_id=chat_a, kind="docx", size_kb=0.1)
    app.run()
    assert any(f.name in d for d in _downloads(app))
    button(app, "+ New Chat").click().run()        # another chat of hers
    assert not any(f.name in d for d in _downloads(app))
    button(app, "Sign out").click().run()

    sign_in(app, "bob", "bob-pass-123")
    assert not any(f.name in d for d in _downloads(app))
    app.session_state["active_chat"] = chat_a       # try to open her chat
    app.run()
    assert app.session_state["active_chat"] != chat_a
    assert not any(f.name in d for d in _downloads(app))


def test_admin_view_of_other_users_outputs_is_audited(app, cache, fake_models,
                                                      audit_file, tmp_path):
    fake_models([])
    _two_users(app)
    cache.put(Q, SECRET, username="alice", chat_id="c1", verification=_ok())
    f = tmp_path / "alice_sheet.xlsx"
    f.write_bytes(b"x")
    chatstore.record_file(filename=f.name, path=str(f), username="alice",
                          chat_id="c1", kind="xlsx", size_kb=0.1)

    sign_in(app)                                    # admin
    assert not any(f.name in d for d in _downloads(app))   # not in own chat
    assert not _events(audit_file, "admin.outputs_viewed")
    button(app, "Admin Panel").click().run()
    app.selectbox(key="outputs_owner").select("alice").run()
    button(app, "Show this user's answers and files").click().run()
    assert not app.exception
    [e] = _events(audit_file, "admin.outputs_viewed", "admin")
    assert e["payload"] == {"owner": "alice", "answers": 1, "files": 1}
    rows = [r for d in app.dataframe for r in d.value.to_dict("records")]
    assert any(r.get("Question") == Q for r in rows)
    assert any(f.name in d for d in _downloads(app))
