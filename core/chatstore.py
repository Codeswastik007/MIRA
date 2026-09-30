"""
core/chatstore.py — durable chat history, so "Recent Chats" in the sidebar
survives a page reload instead of vanishing the moment Streamlit reruns.

The live agent.Agent for a chat still lives in st.session_state (it holds
things - a pending approval, exact tool-call history - that are not worth
serialising to SQLite for a hackathon demo). What THIS module persists is
the plain transcript and the Global-mode source list, which is enough to:

  * show every past conversation in the sidebar and reopen it to re-read,
  * survive a Streamlit rerun without special-casing session_state,
  * give a new agent.Agent something to replay into if its in-memory state
    was lost (a fresh "New Chat" click, or the process restarting).

Same SQLite file as core/accounts.py would be a reasonable choice too; kept
separate here so a demo can wipe chat history without touching accounts, or
vice versa.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import config

DB_PATH = Path(config.DATA) / "chats.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    id          TEXT PRIMARY KEY,
    username    TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT 'New Chat',
    mode        TEXT NOT NULL DEFAULT 'private',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id          TEXT PRIMARY KEY,
    chat_id     TEXT NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    meta_json   TEXT DEFAULT '{}',
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS global_sources (
    id          TEXT PRIMARY KEY,
    chat_id     TEXT NOT NULL,
    url         TEXT NOT NULL,
    final_url   TEXT NOT NULL,
    title       TEXT DEFAULT '',
    text        TEXT NOT NULL,
    label       TEXT NOT NULL,
    added_by    TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    filename    TEXT PRIMARY KEY,
    path        TEXT NOT NULL,
    username    TEXT NOT NULL,
    chat_id     TEXT NOT NULL DEFAULT '',
    kind        TEXT DEFAULT '',
    size_kb     REAL DEFAULT 0,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id);
CREATE INDEX IF NOT EXISTS idx_files_owner ON files(username, chat_id);
CREATE INDEX IF NOT EXISTS idx_sources_chat ON global_sources(chat_id);
CREATE INDEX IF NOT EXISTS idx_chats_user ON chats(username);
"""


@contextmanager
def _cursor():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        cur = conn.cursor()
        yield cur
        conn.commit()
    finally:
        conn.close()


def init() -> None:
    with _cursor() as cur:
        cur.executescript(_SCHEMA)


# ---------------------------------------------------------------------------
# Chats
# ---------------------------------------------------------------------------
def create_chat(username: str, mode: str = "private") -> dict:
    with _cursor() as cur:
        cid = str(uuid.uuid4())
        now = time.time()
        cur.execute("INSERT INTO chats (id, username, title, mode, "
                   "created_at, updated_at) VALUES (?,?,?,?,?,?)",
                   (cid, username, "New Chat", mode, now, now))
        cur.execute("SELECT * FROM chats WHERE id=?", (cid,))
        return dict(cur.fetchone())


def list_chats(username: str, limit: int = 30) -> list[dict]:
    with _cursor() as cur:
        cur.execute("SELECT * FROM chats WHERE username=? "
                   "ORDER BY updated_at DESC LIMIT ?", (username, limit))
        return [dict(r) for r in cur.fetchall()]


def get_chat(chat_id: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT * FROM chats WHERE id=?", (chat_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def rename_if_default(chat_id: str, title: str) -> None:
    with _cursor() as cur:
        cur.execute("SELECT title FROM chats WHERE id=?", (chat_id,))
        row = cur.fetchone()
        if row and row["title"] == "New Chat":
            short = (title[:52] + "…") if len(title) > 52 else title
            cur.execute("UPDATE chats SET title=?, updated_at=? WHERE id=?",
                       (short, time.time(), chat_id))


def touch(chat_id: str) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE chats SET updated_at=? WHERE id=?",
                   (time.time(), chat_id))


def delete_chat(chat_id: str) -> None:
    with _cursor() as cur:
        cur.execute("DELETE FROM chats WHERE id=?", (chat_id,))
        cur.execute("DELETE FROM messages WHERE chat_id=?", (chat_id,))
        cur.execute("DELETE FROM global_sources WHERE chat_id=?", (chat_id,))


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
def add_message(chat_id: str, role: str, content: str,
                meta: dict | None = None) -> None:
    with _cursor() as cur:
        cur.execute("INSERT INTO messages (id, chat_id, role, content, "
                   "meta_json, created_at) VALUES (?,?,?,?,?,?)",
                   (str(uuid.uuid4()), chat_id, role, content,
                    json.dumps(meta or {}, default=str), time.time()))


def list_messages(chat_id: str) -> list[dict]:
    with _cursor() as cur:
        cur.execute("SELECT * FROM messages WHERE chat_id=? "
                   "ORDER BY created_at ASC", (chat_id,))
        out = []
        for r in cur.fetchall():
            d = dict(r)
            try:
                d["meta"] = json.loads(d.pop("meta_json") or "{}")
            except Exception:  # noqa: BLE001
                d["meta"] = {}
            out.append(d)
        return out


# ---------------------------------------------------------------------------
# Global-mode sources
# ---------------------------------------------------------------------------
def add_source(chat_id: str, *, url: str, final_url: str, title: str,
              text: str, added_by: str) -> dict:
    with _cursor() as cur:
        cur.execute("SELECT COUNT(*) n FROM global_sources WHERE chat_id=?",
                   (chat_id,))
        n = cur.fetchone()["n"] + 1
        sid = str(uuid.uuid4())
        label = f"Source {n}"
        cur.execute("INSERT INTO global_sources (id, chat_id, url, "
                   "final_url, title, text, label, added_by, created_at) "
                   "VALUES (?,?,?,?,?,?,?,?,?)",
                   (sid, chat_id, url, final_url, title, text, label,
                    added_by, time.time()))
        return {"id": sid, "url": url, "final_url": final_url,
               "title": title, "label": label}


def list_sources(chat_id: str) -> list[dict]:
    with _cursor() as cur:
        cur.execute("SELECT id, url, final_url, title, label, added_by, "
                   "created_at, LENGTH(text) as chars FROM global_sources "
                   "WHERE chat_id=? ORDER BY created_at ASC", (chat_id,))
        return [dict(r) for r in cur.fetchall()]


def get_sources_text(chat_id: str) -> list[dict]:
    with _cursor() as cur:
        cur.execute("SELECT label, url, title, text FROM global_sources "
                   "WHERE chat_id=? ORDER BY created_at ASC", (chat_id,))
        return [dict(r) for r in cur.fetchall()]


def remove_source(chat_id: str, source_id: str) -> None:
    with _cursor() as cur:
        cur.execute("DELETE FROM global_sources WHERE chat_id=? AND id=?",
                   (chat_id, source_id))


# ---------------------------------------------------------------------------
# Generated files: who made each one, in which chat
# ---------------------------------------------------------------------------
# A file lands in the shared config.GENERATED folder, so ownership is kept
# here. The chat page lists only the signed-in user's files for the open
# chat; a file with no owner record is shown to nobody but an administrator.
def record_file(*, filename: str, path: str, username: str,
                chat_id: str = "", kind: str = "", size_kb: float = 0.0
                ) -> None:
    init()
    with _cursor() as cur:
        cur.execute("INSERT OR REPLACE INTO files (filename, path, username, "
                   "chat_id, kind, size_kb, created_at) "
                   "VALUES (?,?,?,?,?,?,?)",
                   (filename, path, username, chat_id or "", kind,
                    float(size_kb or 0), time.time()))


def list_files(username: str, chat_id: str | None = None) -> list[dict]:
    """This user's files (for one chat, if given), newest first."""
    init()
    with _cursor() as cur:
        if chat_id is None:
            cur.execute("SELECT * FROM files WHERE username=? "
                       "ORDER BY created_at DESC", (username,))
        else:
            cur.execute("SELECT * FROM files WHERE username=? AND chat_id=? "
                       "ORDER BY created_at DESC", (username, chat_id))
        return [dict(r) for r in cur.fetchall()]


def file_owners() -> list[str]:
    init()
    with _cursor() as cur:
        cur.execute("SELECT DISTINCT username FROM files ORDER BY username")
        return [r["username"] for r in cur.fetchall()]


def view_user_outputs(viewer: dict, owner: str) -> dict:
    """An administrator looks at another user's cached answers and files.
    Checked server-side (outputs.view_all) and audited every time."""
    from core import answercache, audit, rbac
    rbac.require(viewer, "outputs.view_all", detail={"owner": owner})
    answers = answercache.entries(owner)
    files = list_files(owner)
    audit.log("admin.outputs_viewed",
              {"owner": owner, "answers": len(answers), "files": len(files)},
              actor=viewer.get("username", "?"))
    return {"owner": owner, "answers": answers, "files": files}
