"""
core/accounts.py — real user accounts for the Streamlit app: registration,
bcrypt password hashing, roles, and the admin approval workflow from the
reference screenshots (a new signup sits in "pending" until an admin clicks
Approve).

This deliberately does NOT issue JWTs. A Streamlit app has no separate
frontend/backend boundary to hand a token across - the whole app is one
Python process talking to one browser tab via st.session_state, which is
already a private, server-side place to remember "this session is logged in
as akif". Adding a JWT here would be solving a problem this architecture
doesn't have.

Password hashing uses the `bcrypt` package directly (not passlib - passlib's
bcrypt backend has a known break against bcrypt>=4.0 that throws on import;
see the earlier backend/auth.py note this was lifted from).

Storage is SQLite, one file, no server to install - consistent with
"on-premise, nothing extra to configure" being the whole pitch of this
project. It sits next to the corpus index rather than in the repo, so a
fresh clone never ships someone else's accounts.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import bcrypt

import config
from core import audit

DB_PATH = Path(config.DATA) / "accounts.db"
ROLES = ("admin", "operator", "employee")
ROLE_RANK = {"employee": 0, "operator": 1, "admin": 2}
_BCRYPT_MAX_BYTES = 72

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id              TEXT PRIMARY KEY,
    username        TEXT UNIQUE NOT NULL,
    full_name       TEXT NOT NULL,
    mobile          TEXT DEFAULT '',
    company         TEXT DEFAULT '',
    password_hash   TEXT NOT NULL,
    role            TEXT NOT NULL DEFAULT 'employee',
    status          TEXT NOT NULL DEFAULT 'pending',
    created_at      REAL NOT NULL,
    approved_by     TEXT DEFAULT '',
    approved_at     REAL,
    last_login_at   REAL
);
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


# Values that must never protect the admin account: the README's
# placeholder and the usual suspects.
ADMIN_PASSWORD_PLACEHOLDERS = {
    "choose-a-real-password", "changeme", "change-me", "change_me",
    "password", "admin", "admin123", "administrator", "default", "secret",
    "12345678", "123456789", "password1", "sih26117", "mrpl",
}
ADMIN_PASSWORD_MIN_LEN = 8


def validate_admin_password(raw: str | None) -> str:
    """Return the password if it is fit to protect the admin account, else
    raise ValueError saying why. The app refuses to run until this passes."""
    pw = (raw or "").strip()
    if not pw:
        raise ValueError("ADMIN_PASSWORD is not set.")
    if pw.lower() in ADMIN_PASSWORD_PLACEHOLDERS:
        raise ValueError("ADMIN_PASSWORD is still a default/placeholder "
                         "value. Choose a real password.")
    if len(pw) < ADMIN_PASSWORD_MIN_LEN:
        raise ValueError(f"ADMIN_PASSWORD must be at least "
                         f"{ADMIN_PASSWORD_MIN_LEN} characters.")
    return raw  # type: ignore[return-value]


def init(bootstrap_admin: dict | None = None) -> None:
    """Create the table if absent, and seed one approved admin if the
    database has no admin yet. Call once at app start - it is cheap and
    idempotent, same pattern as netguard.install()."""
    with _cursor() as cur:
        cur.executescript(_SCHEMA)
        if bootstrap_admin:
            cur.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1")
            if cur.fetchone() is None:
                now = time.time()
                cur.execute(
                    "INSERT INTO users (id, username, full_name, mobile, "
                    "company, password_hash, role, status, created_at, "
                    "approved_by, approved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()), bootstrap_admin["username"],
                     bootstrap_admin["full_name"], "", config.ORG,
                     _hash(bootstrap_admin["password"]), "admin", "approved",
                     now, "system", now))


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------
def _clip(raw: str) -> bytes:
    return raw.encode("utf-8")[:_BCRYPT_MAX_BYTES]


def _hash(raw: str) -> str:
    return bcrypt.hashpw(_clip(raw), bcrypt.gensalt()).decode("ascii")


def _verify(raw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(_clip(raw), hashed.encode("ascii"))
    except (ValueError, TypeError):  # noqa: BLE001 - a bad hash isn't a crash
        return False


# ---------------------------------------------------------------------------
# Registration / authentication
# ---------------------------------------------------------------------------
def register(*, username: str, password: str, full_name: str,
            mobile: str = "", company: str = "") -> dict:
    """Create a pending account. Raises ValueError on a taken username."""
    username = username.strip()
    if not username or any(c.isspace() for c in username):
        raise ValueError("Username cannot be empty or contain spaces.")
    if len(password) < 6:
        raise ValueError("Password must be at least 6 characters.")
    with _cursor() as cur:
        cur.execute("SELECT 1 FROM users WHERE username=?", (username,))
        if cur.fetchone():
            raise ValueError(f"Username '{username}' is already taken.")
        uid = str(uuid.uuid4())
        cur.execute(
            "INSERT INTO users (id, username, full_name, mobile, company, "
            "password_hash, role, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (uid, username, full_name.strip() or username, mobile.strip(),
             company.strip() or config.ORG, _hash(password), "employee",
             "pending", time.time()))
        # Read back on the SAME cursor/connection - a second connection
        # opened before this transaction commits would not see the new row.
        cur.execute("SELECT * FROM users WHERE username=?", (username,))
        return dict(cur.fetchone())


def authenticate(username: str, password: str) -> dict:
    """Returns {ok, user|None, error|None}. Never raises - the caller always
    gets a shape it can render without a try/except of its own.

    Every attempt is audited: user.login on success, user.login_failed
    (with the attempted username and why, never the password) otherwise."""
    user = get_user(username)
    if user is None or not _verify(password, user["password_hash"]):
        audit.log("user.login_failed",
                  {"username": username,
                   "reason": "unknown_user" if user is None
                   else "bad_password"}, actor=username or "anonymous")
        return {"ok": False, "user": None,
                "error": "Incorrect username or password."}
    if user["status"] != "approved":
        msg = ("Your registration is awaiting administrator approval."
              if user["status"] == "pending" else
              f"This account is {user['status']}. Contact an administrator.")
        audit.log("user.login_failed",
                  {"username": username, "reason": f"status_{user['status']}"},
                  actor=username)
        return {"ok": False, "user": None, "error": msg}
    with _cursor() as cur:
        cur.execute("UPDATE users SET last_login_at=? WHERE username=?",
                   (time.time(), username))
    audit.log("user.login", {"username": username, "role": user["role"]},
              actor=username)
    return {"ok": True, "user": user, "error": None}


def get_user(username: str) -> dict | None:
    with _cursor() as cur:
        cur.execute("SELECT * FROM users WHERE username=?", (username,))
        row = cur.fetchone()
        return dict(row) if row else None


def list_users(status: str | None = None) -> list[dict]:
    with _cursor() as cur:
        if status:
            cur.execute("SELECT * FROM users WHERE status=? "
                       "ORDER BY created_at DESC", (status,))
        else:
            cur.execute("SELECT * FROM users ORDER BY created_at DESC")
        return [dict(r) for r in cur.fetchall()]


def set_role(username: str, role: str) -> None:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    with _cursor() as cur:
        cur.execute("UPDATE users SET role=? WHERE username=?",
                   (role, username))


def approve(username: str, *, approved_by: str, role: str = "employee") -> None:
    set_role(username, role)
    with _cursor() as cur:
        cur.execute("UPDATE users SET status='approved', approved_by=?, "
                   "approved_at=? WHERE username=?",
                   (approved_by, time.time(), username))


def reject(username: str) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE users SET status='rejected' WHERE username=?",
                   (username,))


def disable(username: str) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE users SET status='disabled' WHERE username=?",
                   (username,))


def enable(username: str, *, approved_by: str) -> None:
    with _cursor() as cur:
        cur.execute("UPDATE users SET status='approved', approved_by=? "
                   "WHERE username=?", (approved_by, username))


def remove(username: str) -> None:
    with _cursor() as cur:
        cur.execute("DELETE FROM users WHERE username=?", (username,))


def counts() -> dict:
    with _cursor() as cur:
        cur.execute("SELECT status, COUNT(*) n FROM users GROUP BY status")
        by_status = {r["status"]: r["n"] for r in cur.fetchall()}
        cur.execute("SELECT role, COUNT(*) n FROM users GROUP BY role")
        by_role = {r["role"]: r["n"] for r in cur.fetchall()}
        cur.execute("SELECT COUNT(*) n FROM users")
        total = cur.fetchone()["n"]
    return {"total": total, "pending": by_status.get("pending", 0),
           "approved": by_status.get("approved", 0),
           "disabled": by_status.get("disabled", 0),
           "rejected": by_status.get("rejected", 0),
           "employees": by_role.get("employee", 0),
           "operators": by_role.get("operator", 0),
           "admins": by_role.get("admin", 0)}