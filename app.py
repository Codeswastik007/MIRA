"""
app.py — the Sovereign AI Workbench interface.

Still deliberately thin. Every decision about what the assistant may do lives
in agent.py; every decision about how the interface looks lives in ui/theme.py.
This file wires the two together plus accounts/chatstore/globalfetch. If you
are about to write `if tool == ...` here, it belongs in agent.py; if you are
about to write a hex colour here, it belongs in ui/theme.py.

The app is now multi-user and multi-conversation, which changes the shape of
session state from the single-chat prototype this grew out of:

  * Login lives in st.session_state["user"] - a dict from core.accounts, not
    a token. There is no separate frontend/backend boundary here to hand a
    token across, so a JWT would be solving a problem this architecture does
    not have.
  * Each chat is a row in core.chatstore, and each open chat gets its own
    agent.Agent, cached in SS.agents[chat_id]. Message history renders FROM
    chatstore, not from a session list - that is what makes "Recent Chats"
    in the sidebar actually work across a rerun.
  * Global Knowledge Mode does not use agent.Agent's tool loop at all - see
    core/globalfetch.py's docstring for why fetching a public URL cannot
    safely happen inside this (air-gapped) process, and why a fixed
    fetch-then-answer pipeline is more reliable than teaching a small local
    model to call a new tool correctly.

Two Streamlit facts that still shape everything below:

  1. The whole script reruns on every interaction. Anything that must
     survive a rerun lives in st.session_state.
  2. The approval gate is a real stop, not a modal. While an Agent's
     .pending is set, the question box is replaced by Approve/Reject.
     Nothing the model asked for has run at that point.
"""

from __future__ import annotations

import json
import os
import time
from datetime import date
from pathlib import Path

import streamlit as st

import config

st.set_page_config(page_title=config.APP_NAME, page_icon="\u2b22",
                   layout="wide", initial_sidebar_state="expanded")

# The air-gap guard patches this process's socket layer, so it has to be
# installed before any other import opens one.
from core import netguard                                        # noqa: E402
netguard.install()

from core import (accounts, answercache, audit, chatstore, citecheck,  # noqa: E402
                  conflicts, drawings, globalfetch, kb, llm, plantwatch,
                  preview, sandbox)
from core import claims, rbac                                     # noqa: E402
from core import hardware, registry, router, scorecard            # noqa: E402
from core import status as badges                                # noqa: E402
from ui import theme                                             # noqa: E402
import agent as agent_mod                                        # noqa: E402

theme.install()

# ---------------------------------------------------------------------------
# One-time-per-process setup. CREATE TABLE IF NOT EXISTS underneath, so this
# is cheap and safe to run on every rerun rather than trying to gate it.
# ---------------------------------------------------------------------------
#
# ADMIN_PASSWORD seeds the admin account the first time the app runs against
# an empty accounts database. The app refuses to run without a real one, so
# a fresh install can never come up with no way in - or a guessable way in.
_admin_password = os.environ.get("ADMIN_PASSWORD")
try:
    accounts.validate_admin_password(_admin_password)
except ValueError as _exc:
    st.error(f"Refusing to start: {_exc}\n\nSet the ADMIN_PASSWORD "
             f"environment variable to a real password (at least "
             f"{accounts.ADMIN_PASSWORD_MIN_LEN} characters) and restart. "
             f"On first run it becomes the password of the `admin` account.")
    st.stop()
accounts.init(bootstrap_admin={"username": "admin",
                               "password": _admin_password,
                               "full_name": "Administrator"})
chatstore.init()

SS = st.session_state
SS.setdefault("user", None)
SS.setdefault("auth_screen", "login")        # login | register
SS.setdefault("auth_error", "")
SS.setdefault("auth_notice", "")


# ---------------------------------------------------------------------------
# Auth gate — nothing below this runs for a signed-out visitor.
# ---------------------------------------------------------------------------
def _render_login() -> None:
    theme.auth_shell_open(config.APP_NAME, config.ORG, "Sign In",
                          "Enter your credentials to access the workbench.")
    if SS.auth_error:
        st.error(SS.auth_error)
    if SS.auth_notice:
        st.success(SS.auth_notice)
    username = st.text_input("Username", key="li_user")
    password = st.text_input("Password", type="password", key="li_pass")
    if st.button("Sign in", type="primary", use_container_width=True):
        SS.auth_error = ""
        SS.auth_notice = ""     # a fresh attempt retires the old "Registered" banner
        res = accounts.authenticate(username.strip(), password)
        if res["ok"]:
            SS.user = res["user"]
            st.rerun()
        else:
            SS.auth_error = res["error"]
            st.rerun()
    st.caption("Don't have an account?")
    if st.button("Register here", use_container_width=True):
        SS.auth_screen = "register"
        SS.auth_error = ""
        st.rerun()
    theme.auth_shell_close()


def _render_register() -> None:
    theme.auth_shell_open(config.APP_NAME, config.ORG, "Register",
                          "Create an account. An administrator must approve "
                          "it before you can sign in.")
    if SS.auth_error:
        st.error(SS.auth_error)
    full_name = st.text_input("Full name", key="rg_name")
    username = st.text_input("Username", key="rg_user")
    mobile = st.text_input("Mobile (optional)", key="rg_mobile")
    company = st.text_input("Company", value=config.ORG, key="rg_company")
    password = st.text_input("Password", type="password", key="rg_pass")
    confirm = st.text_input("Confirm password", type="password", key="rg_conf")
    if st.button("Create account", type="primary", use_container_width=True):
        if password != confirm:
            SS.auth_error = "Passwords do not match."
        else:
            try:
                accounts.register(username=username.strip(), password=password,
                                  full_name=full_name.strip() or username,
                                  mobile=mobile.strip(), company=company.strip())
                audit.log("user.registered", {"username": username},
                         actor="system")
                SS.auth_screen = "login"
                SS.auth_error = ""
                SS.auth_notice = ("Registered. An administrator must "
                                  "approve your account before you can "
                                  "sign in.")
            except ValueError as exc:
                SS.auth_error = str(exc)
        st.rerun()
    if st.button("\u2190 Back to sign in", use_container_width=True):
        SS.auth_screen = "login"
        SS.auth_error = ""
        st.rerun()
    theme.auth_shell_close()


if SS.user is None:
    (_render_login if SS.auth_screen == "login" else _render_register)()
    st.stop()

USER = SS.user
# Re-check live status every run - a disabled account should lose access on
# its very next interaction, not only after a page reload.
_fresh = accounts.get_user(USER["username"])
if _fresh is None or _fresh["status"] != "approved":
    SS.user = None
    st.warning("Your session has ended (the account is no longer approved). "
              "Please sign in again.")
    st.rerun()
USER = _fresh
SS.user = USER


# ---------------------------------------------------------------------------
# Session state (post-login)
# ---------------------------------------------------------------------------
SS.setdefault("page", "chat")
SS.setdefault("agents", {})              # chat_id -> agent.Agent
SS.setdefault("active_chat", None)
SS.setdefault("default_mode", "private")
SS.setdefault("trace", [])
SS.setdefault("focus", None)
SS.setdefault("watch", None)
SS.setdefault("queued", None)


def _status() -> dict:
    try:
        health = llm.health()
    except Exception as exc:                                     # noqa: BLE001
        health = {"reachable": False, "error": str(exc)}
    try:
        kbi = kb.info()
    except Exception:                                            # noqa: BLE001
        kbi = {}
    try:
        chain = audit.verify()
    except Exception:                                            # noqa: BLE001
        chain = {"ok": False, "records": 0, "message": "unavailable"}
    # Cached-answer counts: your own, or everyone's for an administrator.
    mine = None if rbac.can(USER, "outputs.view_all") else USER["username"]
    return {"llm": health, "kb": kbi, "chain": chain,
            "net": netguard.status(), "cache": answercache.stats(mine)}


S = _status()
# Global mode: off by default, admin-only, re-read every run so a toggle
# takes effect on everyone's next interaction.
GLOBAL_ON = globalfetch.enabled()
GLOBAL_ALLOWED = globalfetch.allowed_for(USER)

# Every badge is checked against reality, not read from a config flag.
BADGES = {
    "airgap": badges.airgap_badge(),
    "approval": badges.approval_badge(agent_mod.Agent().tools,
                                      agent_mod.SIDE_EFFECT_TOOLS),
    "model": badges.model_badge(S["llm"]),
}


def _ensure_active_chat() -> dict:
    if SS.active_chat:
        chat = chatstore.get_chat(SS.active_chat)
        if chat and chat["username"] == USER["username"]:
            return chat
    chat = chatstore.create_chat(USER["username"], mode=SS.default_mode)
    SS.active_chat = chat["id"]
    return chat


def _get_or_restore_agent(chat_id: str) -> agent_mod.Agent:
    ag = SS.agents.get(chat_id)
    if ag is not None:
        ag.set_role(USER["role"])        # a role change applies at once
        return ag
    ag = agent_mod.Agent(actor=USER["username"], role=USER["role"],
                         chat_id=chat_id, display_name=USER["full_name"])
    for m in chatstore.list_messages(chat_id):
        if m["role"] in ("user", "assistant"):
            ag.messages.append({"role": m["role"], "content": m["content"]})
            if m["role"] == "user":
                ag.last_question = m["content"]
    SS.agents[chat_id] = ag
    return ag


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------
with st.sidebar:
    theme.raw(
        '<div style="display:flex;align-items:center;gap:.55rem;'
        'margin-bottom:.9rem">'
        f'<div class="wb-authmark" style="width:30px;height:30px;'
        f'font-size:.85rem">{theme._esc(config.APP_NAME[:1])}</div>'
        f'<div><div style="font-weight:700;font-size:.86rem">'
        f'{theme._esc(config.APP_NAME)}</div>'
        f'<div style="font-size:.66rem;color:var(--faint)">'
        f'{theme._esc(config.PROBLEM_ID)}</div></div></div>')

    if st.button("+ New Chat", type="primary", use_container_width=True):
        chat = chatstore.create_chat(USER["username"], mode=SS.default_mode)
        SS.active_chat = chat["id"]
        SS.trace, SS.focus = [], None
        SS.page = "chat"
        st.rerun()

    theme.nav_section("Knowledge Mode")
    if not GLOBAL_ALLOWED:
        SS.default_mode = "private"
        st.caption("Company knowledge \u00b7 on-premise documents only. "
                   "Global mode is " + ("restricted to administrators."
                                        if GLOBAL_ON else "off."))
    else:
        m1, m2 = st.columns(2)
        if m1.button(("\u25cf " if SS.default_mode == "private" else "")
                     + "Private", use_container_width=True,
                     type="primary" if SS.default_mode == "private"
                     else "secondary"):
            SS.default_mode = "private"
            st.rerun()
        if m2.button(("\u25cf " if SS.default_mode == "global" else "")
                     + "Global", use_container_width=True,
                     type="primary" if SS.default_mode == "global"
                     else "secondary"):
            SS.default_mode = "global"
            st.rerun()
        st.caption("Company knowledge \u00b7 on-premise documents only" if
                   SS.default_mode == "private" else
                   "Public knowledge \u00b7 explicitly provided sources "
                   "only \u00b7 CONTROLLED EGRESS")

    theme.nav_section("Recent Chats")
    chats = chatstore.list_chats(USER["username"], limit=12)
    if not chats:
        st.caption("No chats yet.")
    for c in chats:
        icon = "\U0001F512" if c["mode"] == "private" else "\U0001F310"
        label = f"{icon} {c['title'][:26]}"
        active = c["id"] == SS.active_chat
        if st.button(label, key=f"chat_{c['id']}", use_container_width=True,
                    type="primary" if active else "secondary"):
            SS.active_chat = c["id"]
            SS.trace, SS.focus = [], None
            SS.page = "chat"
            st.rerun()

    theme.nav_section("Workspace")
    for key, label in (("chat", "Chat"), ("watch", "Watch"),
                       ("drawings", "Drawings"), ("corpus", "Corpus"),
                       ("models", "Models"), ("security", "Security")):
        if st.button(label, key=f"nav_{key}", use_container_width=True,
                    type="primary" if SS.page == key else "secondary"):
            SS.page = key
            st.rerun()

    if rbac.can(USER, "users.manage"):
        theme.nav_section("Administration")
        if st.button("Admin Panel", key="nav_admin", use_container_width=True,
                    type="primary" if SS.page == "admin" else "secondary"):
            SS.page = "admin"
            st.rerun()

    theme.nav_section("Session")
    st.caption(f"{USER['full_name']}  ·  {USER['role']}  ·  "
              f"{USER['company']}")
    if st.button("Sign out", use_container_width=True):
        audit.log("user.logout", {"username": USER["username"]},
                  actor=USER["username"])
        SS.user = None
        SS.active_chat = None
        SS.agents = {}
        SS.outputs_view = None           # another user's data, admin-only
        SS.drawing_agent = None
        SS.drawing_result = None
        SS.drawing_moc = None
        SS.drawing_notice = None
        st.rerun()


# ---------------------------------------------------------------------------
# Masthead (every page)
# ---------------------------------------------------------------------------
_pills = [theme.pill(BADGES[k]["label"], BADGES[k]["state"])
          for k in ("airgap", "approval", "model")]
theme.masthead(config.APP_NAME, config.PROBLEM_ID,
               f"{config.ORG} \u2014 {config.APP_SUBTITLE}", _pills)
if GLOBAL_ON:
    theme.egress_banner(
        "CONTROLLED EGRESS \u2014 Global mode is ON",
        "Administrators can fetch explicitly pasted public URLs through a "
        "separate, SSRF-checked fetcher process. Every fetch is audited. "
        "The reasoning process itself still cannot open a connection.")

if not S["llm"].get("reachable"):
    st.error(f"The local model server is not answering on "
             f"{config.OLLAMA_HOST}. Start it with `ollama serve`, then "
             f"reload. {S['llm'].get('error', '')}")
elif BADGES["model"]["state"] != "normal":
    st.warning(f"{BADGES['model']['detail']} Questions are answered in "
               f"search-only mode (cited passages, no AI answer) until a "
               f"chat model is available.")


# ---------------------------------------------------------------------------
# PAGE: Chat
# ---------------------------------------------------------------------------
def _verify_and_store_private(chat_id: str, question: str,
                              ag: agent_mod.Agent, events: list[dict]) -> None:
    answer_event = next((e for e in events if e["type"] == "answer"), None)
    pending_event = next((e for e in events
                          if e["type"] == "approval_required"), None)
    SS.trace = events

    if answer_event:
        task = (answer_event.get("route") or {}).get("task")
        report = citecheck.verify(
            answer_event["text"], ag.last_citations,
            require_citations=task in ("doc_qa", "extraction"))
        text = citecheck.annotate(answer_event["text"], report)
        chatstore.add_message(chat_id, "assistant", text,
                              {"model": answer_event.get("model"),
                               "elapsed_s": answer_event.get("elapsed_s"),
                               "citations": list(ag.last_citations),
                               "verification": report,
                               "route": answer_event.get("route"),
                               "timing": answer_event.get("timing")})
        audit.log("answer.citations_verified",
                 {"chat_id": chat_id, "ok": report["ok"],
                  "counts": report["counts"]}, actor=USER["username"])
        answercache.put(question, text, username=USER["username"],
                        chat_id=chat_id, citations=list(ag.last_citations),
                        verification=report,
                        model=answer_event.get("model", ""),
                        elapsed_s=answer_event.get("elapsed_s", 0.0))
    elif pending_event:
        pass   # nothing to persist yet - the approval card renders live state
    else:
        error_event = next((e for e in events
                            if e["type"] in ("error", "tool_error")), None)
        msg = (error_event.get("text") or str(error_event.get("result")))\
            if error_event else "No response was produced."
        if error_event and error_event.get("llm_unavailable"):
            _store_search_only(chat_id, question, msg,
                               route=error_event.get("route"))
            return
        chatstore.add_message(chat_id, "assistant", f"\u26a0 {msg}",
                              {"error": True})


def _store_search_only(chat_id: str, question: str, reason: str,
                       route: dict | None = None) -> None:
    """No chat model can answer: show the retrieved passages themselves,
    labelled as such, rather than only an error. Never cached."""
    res = agent_mod.search_only_answer(question, reason)
    chatstore.add_message(chat_id, "assistant", res["text"],
                          {"citations": res["citations"],
                           "search_only": True, "route": route})
    audit.log("answer.search_only",
              {"chat_id": chat_id, "question": question,
               "reason": reason.splitlines()[0] if reason else "",
               "passages": res["count"]}, actor=USER["username"])


def _trace_steps() -> list[dict]:
    steps = []
    for ev in SS.trace:
        t = ev.get("type")
        if t == "tool_result":
            res = ev.get("result") or {}
            body = ""
            if isinstance(res, dict) and "results" in res:
                body = f"Returned {res.get('count')} passage(s) from the corpus."
            elif isinstance(res, dict) and res.get("filename"):
                body = f"Wrote {res['filename']} ({res.get('size_kb', '?')} KB)."
            elif isinstance(res, dict) and "result" in res:
                body = f"Computed: {theme._esc(str(res.get('result'))[:120])}"
            steps.append({"title": ev["name"].replace("_", " "),
                         "state": "err" if isinstance(res, dict) and
                                  res.get("error") else "ok", "body": body,
                         "code": json.dumps(ev.get("arguments") or {},
                                            default=str)[:220],
                         "ms": "approved" if ev.get("was_approved") else ""})
        elif t == "approval_required":
            steps.append({"title": f"{ev['name'].replace('_', ' ')} \u2014 "
                                   f"waiting for a human", "state": "wait",
                         "body": "Nothing has run. The gate is holding."})
        elif t == "tool_error":
            steps.append({"title": ev["name"], "state": "err",
                         "body": theme._esc(str(
                             (ev.get("result") or {}).get("error", "")))})
        elif t == "answer":
            steps.append({"title": "Answer composed", "state": "ok",
                         "ms": f"{ev.get('elapsed_s', 0)}s",
                         "body": theme._esc(
                             f"by {(ev.get('route') or {}).get('model')}")})
        elif t == "route":
            steps.append({"title": f"Model selected — "
                                   f"{ev.get('task_label')}",
                         "state": {"ok": "ok", "degraded": "wait"}.get(
                             ev.get("status"), "err"),
                         "body": theme._esc(ev.get("why") or "")})
    return steps


def _timing_line(t: dict | None) -> str:
    """'14.2 s - warm - 3 steps - 21 tok/s', or with the cold-start cost."""
    if not t or not t.get("steps"):
        return ""
    heat = (f"cold start (model load {t['load_s']:g} s)" if t.get("cold")
            else "warm")
    speed = (f" · {t['tokens_per_s']:g} tok/s"
             if t.get("tokens_per_s") else "")
    return (f"⏱ {t['total_s']:g} s · {heat} · "
            f"{t['steps']} model call{'s' if t['steps'] != 1 else ''}{speed}")


def _route_caption(route: dict | None, timing: dict | None = None) -> None:
    """The model that produced a message, a one-line why, and how long it
    took (cold start vs warm)."""
    line = _timing_line(timing)
    if line:
        st.caption(line)
    if route:
        st.caption(f"🧭 {route.get('model') or 'no model'} "
                   f"· {route.get('task_label', '')} · "
                   f"{route.get('why', '')}")


def page_chat() -> None:
    chat = _ensure_active_chat()
    mode = chat["mode"]
    col_a, col_b = st.columns([1.35, 1], gap="medium")

    with col_a:
        theme.raw(theme.pill(
            "Private \u2014 company knowledge only" if mode == "private"
            else "Global \u2014 explicit public sources only",
            "normal" if mode == "private" else "info", dot=False))

        for m in chatstore.list_messages(chat["id"]):
            if m["role"] not in ("user", "assistant"):
                continue
            # Explicit avatars, not Streamlit's default. The defaults render
            # through a Google-hosted "Material Symbols" icon font (literally
            # named "face" / "smart_toy") - if that font can't load, the
            # browser prints the raw name as text instead of an icon, which
            # is the bug this sidesteps. A real single-codepoint emoji needs
            # no font fetch and is validated by Streamlit as an avatar; note
            # a plain dingbat like "⬢" is NOT accepted here - Streamlit's
            # avatar check only recognises genuine emoji and otherwise tries
            # to open the string as an image file path, which crashes.
            avatar = "\U0001F464" if m["role"] == "user" else "\U0001F6E2\uFE0F"
            with st.chat_message(m["role"], avatar=avatar):
                st.markdown(m["content"])
                meta = m.get("meta") or {}
                v = meta.get("verification")
                if v:
                    chips = "".join(theme.citation(c.get("claimed", c), True)
                                    for c in v.get("verified", []) or [])
                    chips += "".join(theme.citation(c, False)
                                     for c in v.get("unverified", []) or [])
                    state = {"ok": "normal", "warn": "caution",
                             "fail": "alarm"}.get(
                        v.get("level") or ("ok" if v.get("ok") else "fail"))
                    if chips:
                        theme.raw(f'<div style="margin:.3rem 0 .1rem 0">'
                                  f'{chips}</div>')
                    theme.raw(theme.pill(v.get("summary", ""), state,
                                        dot=False))
                if meta.get("citations") and mode == "private":
                    cits = meta["citations"][:4]
                    picks = st.columns(len(cits))
                    for i, c in enumerate(cits):
                        if picks[i].button(f"Open {c.split()[0].rstrip(',')}",
                                           key=f"op_{m['id']}_{i}"):
                            audit.log("source.viewed",
                                      {"chat_id": chat["id"], "citation": c},
                                      actor=USER["username"])
                            SS.focus = {"citation": c, "passage": ""}
                            st.rerun()
                if meta.get("model") and not meta.get("timing"):
                    st.caption(f"{meta['model']} \u00b7 "
                              f"{meta.get('elapsed_s', 0)}s \u00b7 "
                              f"computed on this machine")
                _route_caption(meta.get("route"), meta.get("timing"))

        ag = _get_or_restore_agent(chat["id"]) if mode == "private" else None
        pending = ag.pending if ag else None

        if pending:
            theme.raw(theme.pill(
                f"{pending['name'].replace('_', ' ')} is waiting for approval",
                "caution"))
            st.markdown("Nothing has run. This is exactly what will happen "
                        "if you approve it:")
            args = pending["arguments"] or {}
            if "code" in args:
                st.code(args["code"], language="python")
                extra = {k: v for k, v in args.items() if k != "code"}
                if extra:
                    st.json(extra)
            else:
                st.json(args)
            if not rbac.can(USER, "tool.approve"):
                st.caption(f"Your role ({USER['role']}) cannot approve this "
                           f"step; an approval attempt is refused and "
                           f"audited.")
            a, b = st.columns(2)
            if a.button("Approve and run", type="primary",
                       use_container_width=True):
                events = ag.approve(actor=USER["username"], role=USER["role"])
                _verify_and_store_private(chat["id"], ag.last_question, ag,
                                          events)
                st.rerun()
            if b.button("Reject", use_container_width=True):
                events = ag.reject(USER["username"],
                                   "Declined by the operator.")
                _verify_and_store_private(chat["id"], ag.last_question, ag,
                                          events)
                st.rerun()
        elif mode == "global" and not GLOBAL_ALLOWED:
            st.info("This is a Global-mode chat. Global mode is "
                    + ("restricted to administrators." if GLOBAL_ON
                       else "currently off.")
                    + " Its history is read-only.")
        else:
            question = st.chat_input(
                "Ask about an SOP, work order, incident or equipment tag"
                if mode == "private" else
                "Ask a question about the sources you've added")
            if SS.queued and not question:
                question = SS.queued
                SS.queued = None
            if question:
                audit.log("chat.question",
                          {"chat_id": chat["id"], "mode": mode,
                           "question": question}, actor=USER["username"])
                chatstore.add_message(chat["id"], "user", question)
                chatstore.rename_if_default(chat["id"], question)
                chatstore.touch(chat["id"])
                SS.trace = []

                if mode == "private":
                    # Only this user's own earlier answers are reused.
                    cached = answercache.get(question,
                                             username=USER["username"])
                    if cached:
                        audit.log("answer.cache_hit",
                                  {"chat_id": chat["id"], "question": question,
                                   "match": cached.get("match"),
                                   "similarity": cached.get("similarity"),
                                   "cached_question": cached.get("question"),
                                   "age_s": cached.get("age_s")},
                                  actor=USER["username"])
                        chatstore.add_message(
                            chat["id"], "assistant", cached["answer"],
                            {"model": cached.get("model"),
                             "citations": cached.get("citations", []),
                             "verification": cached.get("verification"),
                             "cached": True, "match": cached.get("match")})
                    else:
                        # The agent routes the question first; if no
                        # installed model can do it, the events say so and
                        # the answer falls back to search-only mode.
                        with st.spinner("Choosing a model and searching "
                                        "the corpus\u2026"):
                            events = ag.ask(question)
                        _verify_and_store_private(chat["id"], question, ag,
                                                  events)
                else:
                    sources = chatstore.get_sources_text(chat["id"])
                    history = [{"role": m["role"], "content": m["content"]}
                              for m in chatstore.list_messages(chat["id"])[-12:-1]
                              if m["role"] in ("user", "assistant")]
                    with st.spinner("Answering from the added sources\u2026"):
                        result = globalfetch.answer(
                            question, sources, history, user=USER)
                    chatstore.add_message(
                        chat["id"], "assistant", result["text"],
                        {"model": result.get("model"),
                         "elapsed_s": result.get("elapsed_s"),
                         "citations": result.get("citations", []),
                         "verification": result.get("verification"),
                         "route": result.get("route")})
                st.rerun()

        steps = _trace_steps()
        if steps:
            with st.expander("How this answer was reached", expanded=False):
                theme.trace(steps)

        # Only files this user produced in this chat.
        made = chatstore.list_files(USER["username"], chat["id"])
        if made:
            st.markdown("###### Files produced")
            for f in made[:6]:
                p = Path(f["path"])
                if p.exists():
                    st.download_button(f"{f['filename']} \u00b7 {f['size_kb']} KB",
                                       data=p.read_bytes(),
                                       file_name=f["filename"],
                                       key=f"dl_{f['filename']}")

    with col_b:
        if mode == "private":
            theme.raw(theme.panel_open("Source", "the page, not a paraphrase")
                      + "</div>")
            if not SS.focus:
                st.caption("Answer a question, then open one of its "
                          "citations. The original page appears here with "
                          "the cited passage boxed.")
            else:
                cit = SS.focus["citation"]
                with st.spinner(f"Rendering {cit}\u2026"):
                    out = preview.render(cit, SS.focus.get("passage", ""))
                if not out.get("ok"):
                    st.warning(out.get("error")
                               or "Could not render this source.")
                else:
                    meta = preview.describe(out["doc_id"])
                    where = (f"page {out['page']} of {out['pages']}"
                             if out["kind"] == "pdf" else out["kind"])
                    theme.raw(theme.pill(where, "info", dot=False)
                             + theme.pill("passage located" if out["located"]
                                         else "passage not located",
                                         "normal" if out["located"]
                                         else "caution", dot=False))
                    if out["kind"] == "text":
                        theme.raw(preview.text_html(out))
                    else:
                        st.image(out["image"], use_container_width=True)
                    st.caption(f"{out['filename']} \u2014 "
                              f"{meta.get('doc_type', '')}. "
                              f"{out['method'].capitalize()}.")
                if st.button("Close source"):
                    SS.focus = None
                    st.rerun()
        else:
            theme.raw(theme.panel_open("Global Knowledge Sources",
                                       "local inference · public web text")
                      + "</div>")
            url = st.text_input("Paste a public URL",
                                label_visibility="collapsed",
                                placeholder="https://example.com/article")
            if st.button("+ Add Source", type="primary",
                        use_container_width=True):
                if not url.strip():
                    st.warning("Paste a URL first.")
                else:
                    try:
                        with st.spinner("Fetching (in an isolated process, "
                                        "SSRF-checked)\u2026"):
                            result = globalfetch.fetch_url(
                                url.strip(), user=USER)
                        chatstore.add_source(
                            chat["id"], url=url.strip(),
                            final_url=result.get("final_url", url.strip()),
                            title=result.get("title", ""),
                            text=result.get("text", ""),
                            added_by=USER["username"])
                        st.rerun()
                    except globalfetch.GlobalFetchError as exc:
                        st.error(str(exc))

            srcs = chatstore.list_sources(chat["id"])
            if not srcs:
                st.caption("No public sources added yet. Paste a URL above "
                          "and click \u201c+ Add Source\u201d.")
            for s in srcs:
                theme.raw(theme.source_chip(s["label"], s["title"], s["url"]))
                if st.button("Remove", key=f"rm_{s['id']}"):
                    chatstore.remove_source(chat["id"], s["id"])
                    st.rerun()


# ---------------------------------------------------------------------------
# PAGE: Watch
# ---------------------------------------------------------------------------
def page_watch() -> None:
    left, right = st.columns([3, 1], gap="medium")
    with right:
        st.markdown("###### Scan")
        as_of = st.date_input("As of", value=date.today())
        if st.button("Run scan", type="primary", use_container_width=True):
            with st.spinner("Reading the register, the log and the matrix\u2026"):
                watch = plantwatch.scan(as_of=as_of)
            with st.spinner("Checking documents against each other\u2026"):
                conf = conflicts.scan()
            watch["findings"] = (watch.get("findings", [])
                                 + conf.get("findings", []))
            for sev, n in conf.get("counts", {}).items():
                watch["counts"][sev] = watch["counts"].get(sev, 0) + n
            watch["errors"] = watch.get("errors", []) + conf.get("errors", [])
            watch["conflict_count"] = len(conf.get("findings", []))
            order = {"alarm": 0, "caution": 1, "normal": 2}
            watch["findings"].sort(key=lambda f: order.get(f.get("severity", ""), 3))
            SS.watch = watch
            st.rerun()
        if SS.watch:
            c = SS.watch.get("counts", {})
            theme.tiles([theme.tile(str(c.get("alarm", 0)), "At alarm",
                                    state="alarm"),
                        theme.tile(str(c.get("caution", 0)), "At caution",
                                  state="caution")])
            st.caption(f"Scanned {SS.watch.get('rules_run', 0)} plant-state "
                      f"rules and cross-checked documents \u00b7 "
                      f"{S['kb'].get('chunks', 0)} indexed passages.")

    with left:
        if SS.watch is None:
            st.markdown("###### Nothing scanned yet")
            st.caption("Run a scan on the right to check the corpus.")
        elif not SS.watch.get("findings"):
            st.markdown("###### Clear")
            st.caption(SS.watch.get("message", ""))
        else:
            st.markdown(f"###### {len(SS.watch['findings'])} findings as of "
                       f"{SS.watch['as_of']}")
            for i, f in enumerate(SS.watch["findings"]):
                body = (theme._esc(f["detail"]) + " "
                       + theme.citation(f["citation"], verified=True))
                theme.raw(theme.finding(f["headline"], body,
                                       f.get("metric", ""),
                                       f.get("metric_label", ""),
                                       f.get("severity", "caution")))
                if f.get("follow_up") and st.button("Ask about this",
                                                     key=f"fu_{i}"):
                    SS.queued = f["follow_up"]
                    SS.page = "chat"
                    st.rerun()


# ---------------------------------------------------------------------------
# PAGE: Corpus
# ---------------------------------------------------------------------------
def page_corpus() -> None:
    c1, c2 = st.columns([1, 1], gap="medium")
    with c1:
        theme.tiles([
            theme.tile(str(S["kb"].get("distinct_documents", 0)), "Documents",
                      state="info"),
            theme.tile(str(S["kb"].get("chunks", 0)), "Passages", state="info"),
            theme.tile(str(S["cache"]["entries"]),
                       "Cached answers" if rbac.can(USER, "outputs.view_all")
                       else "Your cached answers",
                       "cleared on rebuild", state="idle"),
        ])
    with c2:
        # kb.save_upload / kb.rebuild / answercache.clear_all check the role
        # themselves; showing the controls only to administrators is a
        # convenience, not the control.
        if not rbac.can(USER, "corpus.rebuild"):
            st.caption("Adding documents and rebuilding the index are "
                       "administrator actions.")
        else:
            up = st.file_uploader("Add documents", accept_multiple_files=True,
                                 label_visibility="collapsed")
            if up:
                # Streamlit re-delivers the same files on every rerun; only
                # save (and audit) each upload once.
                done = SS.setdefault("uploaded_ids", set())
                try:
                    for f in [f for f in up if f.file_id not in done]:
                        kb.save_upload(f.name, f.getvalue(), user=USER)
                        done.add(f.file_id)
                    st.success(f"Saved {len(up)} file(s). Rebuild to index "
                               f"them.")
                except rbac.PermissionDenied as exc:
                    st.error(str(exc))
            b1, b2 = st.columns(2)
            if b1.button("Rebuild index", type="primary",
                         use_container_width=True):
                bar = st.progress(0.0, text="Starting")
                try:
                    rep = kb.rebuild(USER, progress=lambda m, p: bar.progress(
                        min(max(p, 0.0), 1.0), text=m))
                    bar.progress(1.0, text="Done")
                    SS.watch = None
                    st.success(f"Indexed {rep['chunks']} passages from "
                               f"{rep['documents']} documents in "
                               f"{rep['elapsed_s']}s.")
                except rbac.PermissionDenied as exc:
                    st.error(str(exc))
            if b2.button("Clear answer cache", use_container_width=True):
                try:
                    st.info(f"Cleared {answercache.clear_all(USER)} cached "
                            f"answers.")
                except rbac.PermissionDenied as exc:
                    st.error(str(exc))

    # Shown after every rebuild AND on every visit until fixed: a document
    # that failed to index is invisible to the assistant, which is exactly
    # the kind of gap that must never be silent.
    failed = kb.failed_documents()
    if failed:
        st.error(f"{len(failed)} file(s) could not be indexed and are NOT "
                 f"searchable:\n\n" + "\n".join(
                     f"- **{f['filename']}** — {f['reason']}"
                     for f in failed))

    docs = kb.documents()
    if docs:
        st.dataframe([{"Document": d["doc_id"], "Title": d["title"],
                      "Type": d["doc_type"], "Passages": d["chunks"],
                      "Pages": d["pages"]} for d in docs],
                    use_container_width=True, hide_index=True)
    else:
        st.caption("Nothing indexed yet. Rebuild the index to begin.")

    with st.expander("Equipment tags found in the corpus"):
        tags = kb.all_tags()
        if tags:
            st.dataframe([{"Tag": t["tag"], "Mentions": t["mentions"],
                          "Documents": ", ".join(t["documents"])}
                         for t in tags], use_container_width=True,
                        hide_index=True)
        else:
            st.caption("Build the index to see tags.")


# ---------------------------------------------------------------------------
# PAGE: Security (merges Trust + Isolation into one judge-facing page)
# ---------------------------------------------------------------------------
def page_security() -> None:
    st.markdown("### Security & Sovereignty Architecture")
    st.caption("What this workbench does to keep company data on this "
               "machine \u2014 each claim below names the automated test "
               "that proves it, and the limits are stated, not hidden.")

    model = BADGES["model"]
    c1, c2 = st.columns(2, gap="medium")
    with c1:
        html = (theme.spec_card_open("PRIVATE MODE (DEFAULT)", "normal")
               + theme.spec_row("AI inference", f"LOCAL \u00b7 {model['label']}",
                                model["state"])
               + theme.spec_row("Knowledge", "Company documents on this machine")
               + theme.spec_row("Retrieval", "In-process numpy vectors + BM25 "
                                "(no vector database)")
               + theme.spec_row("Cloud AI", "NONE \u00b7 loopback Ollama only",
                                "normal")
               + theme.spec_row("Hardware profile",
                                f"{hardware.detect().profile} \u00b7 "
                                f"{hardware.detect().detail}")
               + theme.spec_row("Model choice",
                                "Routed per task (see Models page)")
               + theme.spec_row("Network from this process",
                                "Refused except loopback (netguard)",
                                BADGES["airgap"]["state"])
               + "</div>")
        theme.raw(html)
    with c2:
        gstate = "alarm" if GLOBAL_ON else "normal"
        html = (theme.spec_card_open("GLOBAL MODE \u00b7 "
                                     + ("ON" if GLOBAL_ON else "OFF"),
                                     gstate)
               + theme.spec_row("Status", "ON \u00b7 CONTROLLED EGRESS"
                                if GLOBAL_ON else "OFF (default)", gstate)
               + theme.spec_row("Who", "Administrators only")
               + theme.spec_row("Knowledge", "Only URLs an admin pastes")
               + theme.spec_row("Fetching", "Separate process \u00b7 no auto-"
                                "redirects \u00b7 every hop & address checked")
               + theme.spec_row("AI inference", "LOCAL \u00b7 sees fetched text "
                                "only, never the private index")
               + "</div>")
        theme.raw(html)

    st.markdown("")
    theme.guarantee(
        "<b>What is guaranteed, and where it stops:</b> the process that "
        "reads your documents and runs the model refuses every non-loopback "
        "connection, datagram and DNS lookup made through Python's socket "
        "module, and records each attempt. Global mode, when an "
        "administrator turns it on, fetches pasted public URLs in a "
        "<i>separate</i> process, and every fetch is logged. The guard does "
        "not cover other processes or native code that bypasses Python's "
        "sockets \u2014 a host firewall rule is the machine-wide control.")

    st.markdown("")
    theme.checkgrid([c["text"] for c in claims.SECURITY_CLAIMS])
    with st.expander("How each claim is tested, and known limits"):
        for c in claims.SECURITY_CLAIMS:
            st.markdown(f"**{c['text']}**  \n"
                        + "  \n".join(f"`{e}`" for e in c["evidence"]))
        st.markdown("**Known limits**  \n"
                    + "  \n".join(f"- {t}" for t in claims.LIMITS))

    st.markdown("---")
    st.markdown("###### Roles and permissions")
    st.caption("Enforced where each action runs (the agent's tools and the "
               "functions behind each button), not by hiding buttons. Every "
               "refusal is recorded in the audit chain as rbac.denied. "
               f"You are signed in as {USER['role']}.")
    st.dataframe(rbac.table(), use_container_width=True, hide_index=True)
    with st.expander("How each permission is tested"):
        for p in rbac.PERMISSIONS:
            st.markdown(f"**{p['action']}**  \n"
                        + "  \n".join(f"`{e}`" for e in p["evidence"]))


    st.markdown("---")
    st.markdown("###### Audit chain")
    chain = S["chain"]
    theme.tiles([
        theme.tile("intact" if chain["ok"] else "broken", "Audit chain",
                  state="normal" if chain["ok"] else "alarm"),
        theme.tile(str(chain.get("records", 0)), "Records", state="info"),
        theme.tile(str(audit.stats().get("this_session", 0)), "This session",
                  audit.SESSION_ID, state="idle"),
    ])
    a, b, c = st.columns(3)
    if a.button("Verify the chain", type="primary", use_container_width=True):
        v = audit.verify()
        (st.success if v["ok"] else st.error)(v["message"])
    if rbac.can(USER, "audit.export") and \
            b.button("Export report", use_container_width=True):
        try:
            st.code(audit.export_report_for(USER), language="text")
        except rbac.PermissionDenied as exc:
            st.error(str(exc))
    if c.button("Run sandbox self-test", use_container_width=True):
        with st.spinner("Running legitimate and hostile code\u2026"):
            r = sandbox.self_test()
        (st.success if r["passed"] else st.error)(
            "Every control behaved as designed." if r["passed"]
            else "A control did not behave as designed.")
        st.dataframe(r["cases"], use_container_width=True, hide_index=True)

    with st.expander("Break the chain on purpose"):
        st.markdown("Takes a byte-exact copy of the log, edits one field of "
                   "one record, and runs the same verification on it "
                   "\u2014 so you can show the chain catching an edit, at "
                   "the record that was edited, rather than describing how "
                   "it would. The real log is never modified.")
        if st.button("Tamper with a copy and verify"):
            r = audit.tamper_drill()
            if not r["ok"]:
                st.warning(r["error"])
            else:
                st.markdown(f"Edited record **#{r['seq']}** (index "
                            f"{r['index']}): `{r['field']}` "
                            f"`{r['before']}` \u2192 `{r['after']}`")
                t = r["tampered"]
                (st.error if not t["ok"] else st.warning)(
                    f"Tampered copy: {'BROKEN' if not t['ok'] else 'intact'}"
                    f" \u2014 {t['message']}")
                if r["detected_at_record"]:
                    st.caption(f"Detected at exactly the edited record "
                               f"(index {t['first_bad_index']}).")
                u = r["untouched"]
                (st.success if u["ok"] else st.error)(
                    f"Real log: {u['message']}")

    st.markdown("---")
    st.markdown("###### Network isolation")
    # One snapshot (S["net"], taken once per run) feeds these tiles, the
    # attestation below and the status bar at the bottom of the page.
    n = S["net"]
    theme.tiles([
        theme.tile(str(n["external_attempts_blocked"]), "Blocked outbound",
                  "connects, datagrams and DNS", state="normal"),
        theme.tile(str(n["dns_lookups_blocked"]), "of which DNS",
                  state="normal"),
        theme.tile(str(n["local_connections_allowed"]), "Loopback allowed",
                  n["ollama_host"], state="info"),
    ])
    if n["audit_failures"]:
        st.error(f"{n['audit_failures']} blocked attempt(s) could not be "
                 f"written to the audit trail.")
    if st.button("Attempt an outbound connection", type="primary"):
        with st.spinner("Trying to reach a public address, on purpose\u2026"):
            SS.egress_test = netguard.self_test()
        st.rerun()            # re-render every counter from one new snapshot
    if SS.get("egress_test"):
        r = SS.egress_test
        (st.success if r["passed"] else st.error)(r["summary"])
        st.dataframe(r["probes"], use_container_width=True, hide_index=True)
    with st.expander("Attestation"):
        st.code(netguard.attestation_text(n), language="text")


# ---------------------------------------------------------------------------
# PAGE: Drawings (revision comparison -> draft MOC)
# ---------------------------------------------------------------------------
def _drawing_agent() -> agent_mod.Agent:
    """The agent behind this page: its own chat (so its files are listed per
    user and chat like any other output) and no model in the loop - the
    page asks for the tools itself, and they wait at the approval gate."""
    ag = SS.get("drawing_agent")
    chat_id = SS.get("drawing_chat")
    chat = chatstore.get_chat(chat_id) if chat_id else None
    if ag is None or chat is None or chat["username"] != USER["username"]:
        chat = chatstore.create_chat(USER["username"], mode="private")
        chatstore.rename_if_default(chat["id"], "Drawing comparison")
        SS.drawing_chat = chat["id"]
        ag = agent_mod.Agent(actor=USER["username"], role=USER["role"],
                             chat_id=chat["id"],
                             display_name=USER["full_name"])
        SS.drawing_agent = ag
    ag.set_role(USER["role"])
    return ag


def _drawing_events(events: list[dict]) -> None:
    """Keep what the page shows from the events of a tool request (in
    session state: the page reruns straight after)."""
    SS.drawing_notice = None
    for ev in events:
        res = ev.get("result") or {}
        if ev["type"] == "tool_error":
            SS.drawing_notice = ("error", res.get("error")
                                 or "The request was refused.")
        elif ev["type"] == "tool_declined":
            SS.drawing_notice = ("info", "Declined. Nothing was run or "
                                         "written.")
        elif ev["type"] == "tool_result":
            if ev["name"] == "compare_drawing_revisions":
                SS.drawing_result = res
                SS.drawing_moc = None
            elif ev["name"] == "draft_moc_from_revision_diff":
                SS.drawing_moc = res


def page_drawings() -> None:
    st.markdown("### Drawing revisions")
    st.caption("Compare two revisions of one drawing and draft a Management "
               "of Change request from the result. The comparison is "
               "deterministic (alignment and pixel difference, tags from the "
               "PDF text layer or OCR); no model decides what changed. Both "
               "steps need the Operator role and wait for your approval.")
    ag = _drawing_agent()
    chat_id = SS.drawing_chat
    if not rbac.can(USER, "tool.drawings"):
        st.warning(f"Your role ({USER['role']}) cannot compare drawings or "
                   f"draft MOC requests; any attempt is refused and "
                   f"recorded in the audit trail.")

    notice = SS.get("drawing_notice")
    if notice:
        (st.error if notice[0] == "error" else st.info)(notice[1])

    left, right = st.columns([1, 1.6], gap="medium")
    with left:
        st.markdown("###### 1. Revisions")
        if st.button("Use the sample revisions (PID-CDU2-007)",
                     use_container_width=True):
            with st.spinner("Generating the sample P&ID revisions\u2026"):
                drawings.samples(build=True)
            SS.dwg_a = "PID-CDU2-007_RevA.pdf"
            SS.dwg_b = "PID-CDU2-007_RevB_scan.jpg"
            st.rerun()
        up_a = st.file_uploader("Upload Rev A (older)", key="dwg_up_a",
                                type=[x.lstrip(".") for x in
                                      sorted(drawings.SUFFIXES)])
        up_b = st.file_uploader("Upload Rev B (newer)", key="dwg_up_b",
                                type=[x.lstrip(".") for x in
                                      sorted(drawings.SUFFIXES)])
        done = SS.setdefault("drawing_uploaded", set())
        for f, key in ((up_a, "dwg_a"), (up_b, "dwg_b")):
            if f is not None and f.file_id not in done:
                # Attempted once per file: a refused upload stays in the
                # widget, and must not be retried (and re-audited) on
                # every rerun.
                done.add(f.file_id)
                try:
                    dest = drawings.save_upload(f.name, f.getvalue(),
                                                user=USER, chat_id=chat_id)
                    SS[key] = dest.name       # a new upload is selected
                except (rbac.PermissionDenied, ValueError) as exc:
                    SS.drawing_notice = ("error", str(exc))
                    st.error(str(exc))
        names = drawings.available(USER["username"], chat_id)
        if not names:
            st.caption("Upload Rev A and Rev B, or use the sample revisions.")
            return

        def pick(label, key, prefer):
            # The selection lives in session state (set by an upload or the
            # samples button); a default is chosen only when it has none.
            if SS.get(key) not in names:
                SS[key] = prefer if prefer in names else \
                    names[0 if key == "dwg_a" else min(1, len(names) - 1)]
            return st.selectbox(label, names, key=key)

        rev_a = pick("Rev A", "dwg_a", "PID-CDU2-007_RevA.pdf")
        rev_b = pick("Rev B", "dwg_b", "PID-CDU2-007_RevB_scan.jpg")
        if st.button("Compare", type="primary", use_container_width=True,
                     disabled=bool(ag.pending)):
            _drawing_events(ag.request_tool(
                "compare_drawing_revisions", {"rev_a": rev_a, "rev_b": rev_b}))
            st.rerun()

        if ag.pending:
            st.markdown("###### Waiting for approval")
            theme.raw(theme.pill(
                f"{ag.pending['name'].replace('_', ' ')} is waiting for "
                f"approval", "caution"))
            st.caption("Nothing has run. Approving runs exactly this:")
            st.json(ag.pending["arguments"])
            a, b = st.columns(2)
            if a.button("Approve and run", type="primary",
                        use_container_width=True, key="dwg_approve"):
                with st.spinner("Running\u2026"):
                    _drawing_events(ag.approve(actor=USER["username"],
                                               role=USER["role"]))
                st.rerun()
            if b.button("Reject", use_container_width=True, key="dwg_reject"):
                _drawing_events(ag.reject(USER["username"],
                                          "Declined on the Drawings page."))
                st.rerun()

    with right:
        res = SS.get("drawing_result")
        if not res:
            st.caption("The redlined overlay and the change list appear here "
                       "after a comparison.")
            return
        full = res.get("_revdiff") or {}
        if not res.get("ok"):
            st.error(f"Comparison refused: {res.get('reason')}")
            al = res.get("alignment") or {}
            st.dataframe([{"Measure": k.replace("_", " "), "Value": v}
                          for k, v in al.items()],
                         use_container_width=True, hide_index=True)
            return
        st.markdown(f"###### {res.get('drawing_no') or ''} Rev "
                    f"{res['revisions'][0] or '?'} \u2192 Rev "
                    f"{res['revisions'][1] or '?'} \u00b7 "
                    f"{len(res['changes'])} change(s)")
        al = res.get("alignment") or {}
        st.caption(f"Alignment {al.get('method')}, {al.get('quality')} "
                   f"({(al.get('ink_overlap') or 0):.1%} of linework agrees)"
                   f" \u00b7 tags from {full.get('rev_a', {}).get('text_source')}"
                   f" / {full.get('rev_b', {}).get('text_source')} \u00b7 "
                   f"{res.get('elapsed_s')} s")
        png = (full.get("outputs") or {}).get("overlay_png")
        if png and Path(png).exists():
            st.image(png, use_container_width=True)
        st.dataframe([{"No.": c["id"], "Type": c["type"],
                       "Change": c["summary"],
                       "Tags": ", ".join(
                           c.get("tags_added", []) + c.get("tags_removed", [])
                           + [f"{o}\u2192{n}" for o, n in c.get("renamed", [])])}
                      for c in full.get("changes", [])],
                     use_container_width=True, hide_index=True)
        for w in res.get("warnings") or []:
            st.warning(w)
        pdf = (full.get("outputs") or {}).get("overlay_pdf")
        if pdf and Path(pdf).exists():
            st.download_button("Download the redline (PDF)",
                               data=Path(pdf).read_bytes(),
                               file_name=Path(pdf).name, key="dwg_dl_overlay")

        st.markdown("###### 2. Draft MOC request")
        if st.button("Draft MOC", type="primary", disabled=bool(ag.pending)):
            _drawing_events(ag.request_tool(
                "draft_moc_from_revision_diff",
                {"changelist": res["changelist"]}))
            st.rerun()
        moc = SS.get("drawing_moc")
        if moc:
            if moc.get("ok"):
                cat = moc.get("category") or {}
                st.success(f"Draft MOC written: {moc['filename']} "
                           f"({moc['size_kb']} KB). Category: "
                           f"{cat.get('category')} (decided by "
                           f"{cat.get('method')}). References: "
                           f"{moc.get('references')}.")
                if moc.get("cited_clauses"):
                    st.caption("Cited: " + "; ".join(moc["cited_clauses"]))
                path = Path(moc["path"])
                if path.exists():
                    st.download_button("Download the draft MOC (DOCX)",
                                       data=path.read_bytes(),
                                       file_name=path.name,
                                       key="dwg_dl_moc")
            else:
                st.error(moc.get("error") or moc.get("reason")
                         or "The MOC could not be drafted.")


# ---------------------------------------------------------------------------
# PAGE: Models (hardware profile, registry, routing, scorecard)
# ---------------------------------------------------------------------------
def page_models() -> None:
    st.markdown("### Models & hardware")
    st.caption("Every request is routed to the best installed model that can "
               "do the task and fits the memory free right now. Models are "
               "described in config/models.yaml \u2014 adding one is an entry "
               "there plus `ollama pull`.")

    hw = hardware.detect()
    resident = S["llm"].get("resident") or []
    head = hardware.headroom(resident)
    theme.tiles([
        theme.tile(hw.profile, "Hardware profile", hw.detail, state="info"),
        theme.tile(f"{head['ram_available_gb']:.1f} / {hw.ram_total_gb:g} GB",
                   "RAM free / total", state="idle"),
        theme.tile((f"{head['vram_free_gb']:.1f} / {hw.vram_total_gb:g} GB"
                    if hw.gpu_name else "no GPU"), "VRAM free / total",
                   hw.gpu_name or "CPU inference only", state="idle"),
        theme.tile(str(len(resident)), "Loaded in Ollama",
                   ", ".join(m.get("name") or "" for m in resident) or "none",
                   state="idle"),
    ])

    st.markdown("###### Current routing")
    rows = []
    for task, needs_tools in (("doc_qa", True), ("summarize", True),
                              ("extraction", True), ("calculation", True),
                              ("code", False), ("vision", False),
                              ("drawing_diff", True), ("embed", False)):
        d = router.route(task, need_tools=needs_tools, health=S["llm"],
                         log=False)
        rows.append({"Task": d.task_label, "Needs": ", ".join(d.requires),
                     "Model": d.model or "\u2014", "Status": d.status,
                     "Why": d.why})
    st.dataframe(rows, use_container_width=True, hide_index=True)

    try:
        reg = registry.load()
    except registry.RegistryError as exc:
        st.error(f"Model registry problem: {exc}")
        return
    installed = router._installed_names(reg, S["llm"].get("models") or [])
    ollama_caps = {d.get("name"): d.get("capabilities")
                   for d in S["llm"].get("model_details") or []}
    mismatches = []
    rows = []
    for m in reg.models:
        inst = installed.get(m.tag)
        caps, notes = router.effective_capabilities(
            m, ollama_caps.get(inst) if inst else None)
        mismatches += [f"{m.tag}: {n}" for n in notes]
        rows.append({
            "Model": m.tag, "Installed": inst or "\u2014",
            "Capabilities (used)": ", ".join(sorted(caps)),
            "Ollama reports": ", ".join(ollama_caps.get(inst) or [])
            if inst else "\u2014",
            "Params (B)": m.params_b, "Download (GB)": m.download_gb,
            "RAM / VRAM (GB)": f"{m.ram_gb:g} / {m.vram_gb:g}",
            "Runs here": router.hardware_fit(m, hw),
            "Context": m.context, "Licence": m.license,
            "Quality": ", ".join(f"{k} {v:g}" for k, v in m.quality.items()),
            "Speed": m.speed,
        })
    st.markdown("###### Registry")
    if mismatches:
        st.warning("config/models.yaml disagrees with what Ollama reports "
                   "(Ollama wins for routing): " + "; ".join(mismatches))
    st.dataframe(rows, use_container_width=True, hide_index=True)
    extra = sorted(n for n in (S["llm"].get("models") or [])
                   if not reg.match_installed(n))
    if extra:
        st.warning("Installed in Ollama but not in the registry, so never "
                   "routed to (capabilities unknown): " + ", ".join(extra)
                   + ". Add an entry to config/models.yaml to use them.")

    st.markdown("###### Recent routing decisions")
    recent = [r for r in audit.read_all(limit=600)
              if r.get("event") == "router.decision"][-12:]
    if not recent:
        st.caption("No routing decisions recorded yet.")
    else:
        st.dataframe([{
            "Time": r.get("ts"), "By": r.get("actor"),
            "Task": (r.get("payload") or {}).get("task"),
            "Model": (r.get("payload") or {}).get("model") or "\u2014",
            "Status": (r.get("payload") or {}).get("status"),
            "Reason": (r.get("payload") or {}).get("reason"),
        } for r in reversed(recent)], use_container_width=True,
            hide_index=True)

    st.markdown("###### Scorecard")
    card = scorecard.load_latest()
    if not card:
        st.caption("No scorecard yet. Run `python scripts/eval_router.py` to "
                   "measure every installed model (and the router) on the "
                   "task suite.")
        return
    st.caption(f"Run {card.get('generated_at')} on {card.get('hardware', {}).get('detail', '?')} "
               f"\u00b7 {card.get('suite', {}).get('total', '?')} tasks "
               f"\u00b7 Ollama {card.get('ollama_version', '?')}")
    st.dataframe(scorecard.summary_rows(card), use_container_width=True,
                 hide_index=True)
    with st.expander("Models and digests in this scorecard"):
        st.dataframe(card.get("models") or [], use_container_width=True,
                     hide_index=True)


# ---------------------------------------------------------------------------
# PAGE: Admin
# ---------------------------------------------------------------------------
def page_admin() -> None:
    # Checked when the page runs (and audited), not only by hiding the nav
    # button: navigating here without the role shows nothing but the error.
    if not rbac.check(USER, "users.manage", detail={"page": "admin"}):
        st.error("Administrator role required.")
        return

    st.markdown("### Admin Management Panel")
    st.caption("User approvals, role-based access management, company "
              "isolation & audit logging.")

    cnt = accounts.counts()
    theme.tiles([
        theme.tile(str(cnt["total"]), "Total users", state="idle"),
        theme.tile(str(cnt["pending"]), "Pending requests",
                  state="caution" if cnt["pending"] else "normal"),
        theme.tile(str(cnt["approved"]), "Active users", state="normal"),
        theme.tile(str(cnt["disabled"]), "Disabled users",
                  state="alarm" if cnt["disabled"] else "idle"),
        theme.tile(str(cnt["employees"]), "Employees", state="idle"),
        theme.tile(str(cnt["operators"]), "Operators", state="idle"),
        theme.tile(str(cnt["admins"]), "Administrators", state="idle"),
    ])

    st.markdown("###### Controlled egress")
    st.caption("Global mode is the only feature that reaches the internet: "
               "an administrator pastes a public URL, a separate "
               "SSRF-checked process fetches it, and every fetch is audited. "
               "Off by default.")
    want = st.toggle("Enable Global mode (CONTROLLED EGRESS)",
                     value=GLOBAL_ON, key="global_toggle")
    if want != GLOBAL_ON:
        globalfetch.set_enabled(want, user=USER)
        st.rerun()

    tab_pending, tab_users, tab_outputs, tab_audit = st.tabs(
        ["Pending Requests", "User Management", "User Outputs",
         "Activity / Audit Logs"])

    with tab_pending:
        pending = accounts.list_users("pending")
        if not pending:
            st.caption("No pending registration requests.")
        for u in pending:
            cols = st.columns([2, 2, 1, 1, 1])
            cols[0].markdown(f"**{u['full_name']}**  \n`{u['username']}`")
            cols[1].markdown(u["company"])
            role = cols[2].selectbox("Role", accounts.ROLES,
                                     index=accounts.ROLES.index("employee"),
                                     key=f"role_{u['username']}",
                                     label_visibility="collapsed")
            if cols[3].button("Approve", key=f"appr_{u['username']}",
                             use_container_width=True):
                accounts.approve(u["username"], approved_by=USER["username"],
                                role=role)
                audit.log("user.approved", {"username": u["username"],
                                           "role": role}, actor=USER["username"])
                st.rerun()
            if cols[4].button("Reject", key=f"rej_{u['username']}",
                             use_container_width=True):
                accounts.reject(u["username"])
                audit.log("user.rejected", {"username": u["username"]},
                         actor=USER["username"])
                st.rerun()

    with tab_users:
        all_users = accounts.list_users()
        st.dataframe(
            [{"Full name": u["full_name"], "Username": u["username"],
              "Role": u["role"], "Company": u["company"],
              "Status": u["status"]} for u in all_users],
            use_container_width=True, hide_index=True)
        st.markdown("###### Actions")
        target = st.selectbox("User", [u["username"] for u in all_users
                                       if u["username"] != USER["username"]])
        if target:
            t = accounts.get_user(target)
            a, b, c = st.columns(3)
            if t["status"] == "approved":
                if a.button("Disable", use_container_width=True):
                    accounts.disable(target)
                    audit.log("user.disabled", {"username": target},
                             actor=USER["username"])
                    st.rerun()
            else:
                if a.button("Enable", use_container_width=True):
                    accounts.enable(target, approved_by=USER["username"])
                    audit.log("user.enabled", {"username": target},
                             actor=USER["username"])
                    st.rerun()
            if b.button("Remove", use_container_width=True):
                accounts.remove(target)
                audit.log("user.removed", {"username": target},
                         actor=USER["username"])
                st.rerun()

    with tab_outputs:
        st.caption("Each user's cached answers and generated files are "
                   "private to them. Viewing someone else's is recorded in "
                   "the audit chain.")
        owners = [u["username"] for u in accounts.list_users()]
        owner = st.selectbox("User", owners, key="outputs_owner")
        if owner and st.button("Show this user's answers and files",
                               key="outputs_show"):
            try:
                SS.outputs_view = chatstore.view_user_outputs(USER, owner)
            except rbac.PermissionDenied as exc:
                st.error(str(exc))
        view = SS.get("outputs_view")
        if view:
            st.markdown(f"###### {view['owner']}: {len(view['answers'])} "
                        f"cached answer(s), {len(view['files'])} file(s)")
            st.dataframe([{"Asked": time.strftime(
                               "%Y-%m-%d %H:%M", time.localtime(a.get("ts", 0))),
                           "Chat": a.get("chat_id", ""),
                           "Question": a.get("question", ""),
                           "Model": a.get("model", "")}
                          for a in view["answers"]],
                         use_container_width=True, hide_index=True)
            for f in view["files"]:
                p = Path(f["path"])
                if p.exists():
                    st.download_button(
                        f"{f['filename']} \u00b7 {f['size_kb']} KB "
                        f"\u00b7 chat {f['chat_id'][:8]}",
                        data=p.read_bytes(), file_name=f["filename"],
                        key=f"adm_dl_{f['filename']}")

    with tab_audit:
        records = audit.read_all(limit=200)
        v = audit.verify()
        theme.raw(theme.pill(v["message"], "normal" if v["ok"] else "alarm",
                            dot=False))
        st.dataframe(
            [{"Timestamp": r.get("ts"), "User": r.get("actor"),
              "Action": r.get("event"),
              "Details": json.dumps(r.get("payload", {}), default=str)[:120]}
             for r in reversed(records)],
            use_container_width=True, hide_index=True)


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------
{
    "chat": page_chat, "watch": page_watch, "corpus": page_corpus,
    "security": page_security, "admin": page_admin, "models": page_models,
    "drawings": page_drawings,
}.get(SS.page, page_chat)()


# ---------------------------------------------------------------------------
# Title block
# ---------------------------------------------------------------------------
theme.title_block([
    ("Plant / unit", config.ORG.split()[0] + " \u00b7 CDU-2", "idle"),
    ("Corpus", f"{S['kb'].get('distinct_documents', 0)} docs / "
              f"{S['kb'].get('chunks', 0)} passages",
     "info" if S["kb"].get("ready") else "caution"),
    ("Audit chain", f"{S['chain'].get('records', 0)} records \u00b7 "
                   f"{'intact' if S['chain']['ok'] else 'BROKEN'}",
     "normal" if S["chain"]["ok"] else "alarm"),
    ("Egress", f"{S['net']['external_attempts_blocked']} blocked",
     "normal" if config.ENFORCE_AIRGAP else "alarm"),
    ("Model", BADGES["model"]["label"], BADGES["model"]["state"]),
    ("User", f"{USER['username']} \u00b7 {USER['role']}", "idle"),
])