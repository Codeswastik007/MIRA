"""
core/rbac.py — what each role may do, and the one check every guarded action
goes through.

Roles are enforced where the action happens, not by hiding buttons: the
agent checks a tool's permission before it pauses for approval, again when
someone approves, and again before it runs; the core functions behind page
actions (corpus upload and rebuild, cache clearing, audit export, Global
mode, other users' outputs) take the signed-in user and refuse when the role
lacks the permission. Every refusal is written to the audit chain as
`rbac.denied`, with who, which permission and what was attempted.

The table below is also what the Security page shows. Each permission names
the test(s) that would fail if it stopped being enforced; the tests in
tests/test_rbac.py check every role against every permission through the
real enforcement point.
"""

from __future__ import annotations

ROLES = ("employee", "operator", "admin")
_ALL = ("employee", "operator", "admin")
_OPS = ("operator", "admin")
_ADMIN = ("admin",)

PERMISSIONS: list[dict] = [
    {"id": "read", "roles": _ALL,
     "action": "Ask questions; read answers, cited sources, Watch findings "
               "and the corpus list",
     "evidence": ["tests/test_rbac.py::test_matrix_read"]},
    {"id": "tool.run_code", "roles": _OPS,
     "action": "Run sandboxed calculations (each run approved first)",
     "evidence": ["tests/test_rbac.py::test_matrix_run_code",
                  "tests/test_rbac.py::test_employee_code_request_is_denied_before_the_gate"]},
    {"id": "tool.generate_files", "roles": _OPS,
     "action": "Generate Word, PDF, PowerPoint, Excel and chart files "
               "(each approved first)",
     "evidence": ["tests/test_rbac.py::test_matrix_generate_files",
                  "tests/test_rbac.py::test_text_tool_call_is_checked_too"]},
    {"id": "tool.drawings", "roles": _OPS,
     "action": "Compare drawing revisions and draft MOC requests from them "
               "(each approved first)",
     "evidence": ["tests/test_rbac.py::test_matrix_drawings",
                  "tests/test_drawings.py::"
                  "test_employee_is_refused_on_the_drawings_page"]},
    {"id": "tool.approve", "roles": _OPS,
     "action": "Approve or reject a paused code or file step",
     "evidence": ["tests/test_rbac.py::test_matrix_approve"]},
    {"id": "corpus.upload", "roles": _ADMIN,
     "action": "Add documents to the corpus",
     "evidence": ["tests/test_rbac.py::test_matrix_corpus_upload"]},
    {"id": "corpus.rebuild", "roles": _ADMIN,
     "action": "Rebuild the index; clear everyone's cached answers",
     "evidence": ["tests/test_rbac.py::test_matrix_corpus_rebuild",
                  "tests/test_rbac.py::test_matrix_cache_clear_all"]},
    {"id": "global.use", "roles": _ADMIN,
     "action": "Use Global mode (only while it is switched on)",
     "evidence": ["tests/test_rbac.py::test_matrix_global_use"]},
    {"id": "global.toggle", "roles": _ADMIN,
     "action": "Switch Global mode on or off",
     "evidence": ["tests/test_rbac.py::test_matrix_global_toggle"]},
    {"id": "users.manage", "roles": _ADMIN,
     "action": "Approve, disable and remove users; set roles",
     "evidence": ["tests/test_rbac.py::test_matrix_users_manage",
                  "tests/test_security_claims.py::test_admin_panel_is_admin_only"]},
    {"id": "audit.export", "roles": _ADMIN,
     "action": "Export the audit report",
     "evidence": ["tests/test_rbac.py::test_matrix_audit_export"]},
    {"id": "outputs.view_all", "roles": _ADMIN,
     "action": "See other users' cached answers and files (every view "
               "audited)",
     "evidence": ["tests/test_rbac.py::test_matrix_outputs_view_all",
                  "tests/test_isolation.py::test_admin_view_of_other_users_outputs_is_audited"]},
]

_BY_ID = {p["id"]: p for p in PERMISSIONS}

# The agent's side-effecting tools and the permission each one needs.
TOOL_PERMISSIONS = {
    "run_python_calculation": "tool.run_code",
    "generate_document": "tool.generate_files",
    "generate_spreadsheet": "tool.generate_files",
    "generate_chart": "tool.generate_files",
    "compare_drawing_revisions": "tool.drawings",
    "draft_moc_from_revision_diff": "tool.drawings",
}


class PermissionDenied(PermissionError):
    pass


def _role(who) -> str:
    if isinstance(who, dict):
        return str(who.get("role") or "")
    return str(who or "")


def can(who, permission: str) -> bool:
    """True if this role (or user dict) has the permission. Unknown roles
    and unknown permissions are refused."""
    p = _BY_ID.get(permission)
    return bool(p) and _role(who) in p["roles"]


def label(permission: str) -> str:
    p = _BY_ID.get(permission)
    return p["action"] if p else permission


def phrase(permission: str) -> str:
    """The action as it reads mid-sentence ("compare drawing revisions and
    draft MOC requests ..."): only the first letter lowered, so tag and
    acronym capitals survive."""
    text = label(permission)
    return text[:1].lower() + text[1:]


def check(who, permission: str, *, actor: str | None = None,
          detail: dict | None = None) -> bool:
    """can(), plus an `rbac.denied` audit record when the answer is no."""
    if can(who, permission):
        return True
    from core import audit
    name = actor or (who.get("username") if isinstance(who, dict) else None) \
        or "anonymous"
    audit.log("rbac.denied", {"permission": permission, "role": _role(who),
                              **(detail or {})}, actor=name)
    return False


def require(who, permission: str, *, actor: str | None = None,
            detail: dict | None = None) -> None:
    """Raise PermissionDenied (after auditing it) unless allowed."""
    if not check(who, permission, actor=actor, detail=detail):
        raise PermissionDenied(
            f"Your role ({_role(who) or 'none'}) is not permitted to: "
            f"{phrase(permission)}.")


def table() -> list[dict]:
    """The permission table as the Security page shows it."""
    return [{"Action": p["action"],
             **{r.capitalize(): ("✓" if r in p["roles"] else "—")
                for r in ROLES}}
            for p in PERMISSIONS]
