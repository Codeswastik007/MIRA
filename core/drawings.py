"""
core/drawings.py — where drawing revisions come from and where comparison
results go, for the Drawings page and the agent's drawing tools.

Revisions are referred to by FILE NAME only, never by path: a name is looked
up in the signed-in user's own uploads for the chat, then their other
uploads, then the sample revisions (scripts/make_pid_revisions.py). So a
model (or a crafted request) cannot point the comparison at an arbitrary
file on the machine, and one user cannot reach another user's drawings.
Results (overlay, change list) are written under a per-user folder.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
from pathlib import Path

import config

SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}


def _safe(part: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-]+", "_", str(part or "")).strip("._") \
        or "_"


def _basename(name: str) -> str:
    return Path(str(name or "").replace("\\", "/")).name.strip()


def upload_dir(username: str, chat_id: str = "") -> Path:
    return Path(config.DRAWING_UPLOADS) / _safe(username) / _safe(chat_id)


def out_dir(username: str) -> Path:
    p = Path(config.GENERATED) / "revdiff" / _safe(username)
    p.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------------------
# Sample revisions (scripts/make_pid_revisions.py)
# ---------------------------------------------------------------------------
SAMPLE_KEYS = ("rev_a_pdf", "rev_b_pdf", "rev_a_png", "rev_b_png",
               "rev_b_scan", "unrelated_pdf", "unrelated_png")


def _generator():
    path = Path(config.ROOT) / "scripts" / "make_pid_revisions.py"
    spec = importlib.util.spec_from_file_location("make_pid_revisions", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def samples(build: bool = False) -> dict[str, Path]:
    """The sample revision files by key. Generated into config.DRAWINGS the
    first time they are asked for with build=True (deterministic, ~10 s)."""
    folder = Path(config.DRAWINGS)
    mk = _generator()
    names = {"rev_a_pdf": f"{mk.DRAWING}_RevA.pdf",
             "rev_b_pdf": f"{mk.DRAWING}_RevB.pdf",
             "rev_a_png": f"{mk.DRAWING}_RevA.png",
             "rev_b_png": f"{mk.DRAWING}_RevB.png",
             "rev_b_scan": f"{mk.DRAWING}_RevB_scan.jpg",
             "unrelated_pdf": f"{mk.UNRELATED}_Rev0.pdf",
             "unrelated_png": f"{mk.UNRELATED}_Rev0.png"}
    files = {k: folder / n for k, n in names.items()}
    if build and not all(p.exists() for p in files.values()):
        mk.build(folder)
    return {k: p for k, p in files.items() if p.exists()}


# ---------------------------------------------------------------------------
# Uploads and lookup
# ---------------------------------------------------------------------------
def save_upload(filename: str, data: bytes, *, user: dict,
                chat_id: str) -> Path:
    """Store a drawing revision uploaded on the Drawings page, for this
    user and chat. Needs the drawings permission (checked here, refusals
    audited); the upload itself is audited with its hash."""
    from core import audit, rbac
    rbac.require(user, "tool.drawings", detail={"action": "drawing.upload",
                                                "filename": str(filename)})
    name = _basename(filename) or "drawing"
    if Path(name).suffix.lower() not in SUFFIXES:
        raise ValueError(f"{name}: a drawing must be one of "
                         f"{', '.join(sorted(SUFFIXES))}")
    dest = upload_dir(user["username"], chat_id) / _safe(name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    audit.log("drawing.upload", {
        "filename": dest.name, "chat_id": chat_id,
        "size_kb": round(len(data) / 1024, 1),
        "sha256": hashlib.sha256(data).hexdigest()},
        actor=user["username"])
    return dest


def available(username: str, chat_id: str = "") -> list[str]:
    """Names a comparison can use, in lookup order, without duplicates."""
    seen: list[str] = []
    for p in _candidates(username, chat_id):
        if p.name not in seen:
            seen.append(p.name)
    return seen


def _candidates(username: str, chat_id: str):
    own = upload_dir(username, chat_id)
    if own.is_dir():
        yield from sorted(p for p in own.iterdir() if p.is_file())
    root = Path(config.DRAWING_UPLOADS) / _safe(username)
    if root.is_dir():
        for d in sorted(q for q in root.iterdir() if q.is_dir() and q != own):
            yield from sorted(p for p in d.iterdir() if p.is_file())
    yield from samples().values()


def resolve(name: str, *, username: str, chat_id: str = "") -> Path:
    """A revision by file name, from the places listed in the module
    docstring. Raises FileNotFoundError naming what is available."""
    want = _basename(name)
    if want:
        for p in _candidates(username, chat_id):
            if p.name.lower() in (want.lower(), _safe(want).lower()):
                return p
    have = available(username, chat_id)
    raise FileNotFoundError(
        f"No drawing named '{want or name}'. Available: "
        + (", ".join(have) if have else "none - upload Rev A and Rev B on "
           "the Drawings page, or generate the samples there."))


def resolve_changelist(name: str, *, username: str) -> Path:
    """A change-list JSON written by a comparison for this user."""
    want = _basename(name)
    p = out_dir(username) / want
    if not want.lower().endswith(".json") or not p.is_file():
        raise FileNotFoundError(
            f"No change list named '{want}' among your drawing comparisons. "
            "Run compare_drawing_revisions first.")
    return p
