"""
core/answercache.py — instant answers to questions already asked.

A shift handover asks the same twenty questions every day. Recomputing a
multi-hop answer on a local 7B model for the fortieth identical question is
twenty seconds an engineer spends watching a spinner.

The rule this module exists to enforce is not "be fast", it is:

    never serve an answer that the corpus has since contradicted,
    and never serve one without saying it was cached.

So every entry is keyed to a fingerprint of the index. Rebuild the knowledge
base and every entry becomes unreachable at once - no sweeping, no expiry
guesswork, no chance of a stale procedure being quoted back after the SOP was
revised. Freshness is structural rather than a timeout someone has to tune.

Two lookups:
  * exact    - the same question, normalised for case and punctuation.
  * similar  - a different wording of the same question, matched on the
               embedding of the question itself. The matched question is
               always returned so the interface can show it and let the
               person say "no, that is not what I asked".

Cached answers are offered, never forced: the interface shows the badge and a
button to re-run against the live corpus.

Every entry belongs to the user (and records the chat) that produced it. A
lookup only ever sees the asking user's own entries: user B never gets user
A's answer, even to the identical question. Administrators can see every
user's entries, but only on the Admin page, and each such view is audited
(chatstore.view_user_outputs).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

import config

_FILE = Path(config.INDEX) / "answer_cache.json"
MAX_ENTRIES = 400
SIMILAR_THRESHOLD = 0.95        # cosine; deliberately high - a near miss here
                                # means answering a question nobody asked


# ---------------------------------------------------------------------------
def _normalise(q: str) -> str:
    q = (q or "").strip().lower()
    q = re.sub(r"[^\w\s]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def _qkey(q: str) -> str:
    return hashlib.sha256(_normalise(q).encode("utf-8")).hexdigest()[:16]


def _key(username: str, q: str) -> str:
    return f"{username}|{_qkey(q)}"


def _owned(entries: dict, username: str) -> dict:
    return {k: e for k, e in entries.items()
            if e.get("username") == username and
            k.startswith(f"{username}|")}


def index_fingerprint() -> str:
    """Identify the state of the corpus. Changes whenever the index does."""
    try:
        from core import kb
        info = kb.info() or {}
        seed = json.dumps({
            "chunks": info.get("chunks"),
            "documents": info.get("distinct_documents"),
            "built_at": info.get("built_at") or info.get("generated_at"),
            "embed": getattr(config, "EMBED_MODEL", ""),
            "chat": getattr(config, "CHAT_MODEL", ""),
        }, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        seed = "unknown"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _load() -> dict:
    if not _FILE.exists():
        return {"fingerprint": "", "entries": {}}
    try:
        return json.loads(_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"fingerprint": "", "entries": {}}


def _save(data: dict) -> None:
    try:
        _FILE.parent.mkdir(parents=True, exist_ok=True)
        _FILE.write_text(json.dumps(data, default=str), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _fresh() -> dict:
    """The cache, dropped wholesale if the corpus moved underneath it."""
    data = _load()
    fp = index_fingerprint()
    if data.get("fingerprint") != fp:
        return {"fingerprint": fp, "entries": {}}
    return data


# ---------------------------------------------------------------------------
def _embed(text: str) -> list[float] | None:
    try:
        from core import llm
        vecs = llm.embed([text])
        return list(vecs[0]) if vecs else None
    except Exception:  # noqa: BLE001
        return None


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


# ---------------------------------------------------------------------------
def get(question: str, *, username: str,
        allow_similar: bool = True) -> dict | None:
    """This user's entry for this question, or None. Adds 'match' and
    'age_s'. Other users' entries are never considered."""
    if not username:
        return None
    data = _fresh()
    entries: dict[str, Any] = _owned(data.get("entries", {}), username)
    if not entries:
        return None

    key = _key(username, question)
    if key in entries:
        e = dict(entries[key])
        e["match"] = "exact"
        e["similarity"] = 1.0
        e["age_s"] = int(time.time() - e.get("ts", 0))
        return e

    if not allow_similar:
        return None

    vec = _embed(question)
    if not vec:
        return None
    best, best_score = None, 0.0
    for e in entries.values():
        ev = e.get("qvec")
        if not ev:
            continue
        s = _cosine(vec, ev)
        if s > best_score:
            best, best_score = e, s
    if best and best_score >= SIMILAR_THRESHOLD:
        e = dict(best)
        e["match"] = "similar"
        e["similarity"] = round(best_score, 4)
        e["age_s"] = int(time.time() - e.get("ts", 0))
        return e
    return None


def put(question: str, answer: str, *, username: str, chat_id: str = "",
        citations: list[str] | None = None,
        verification: dict | None = None, model: str = "",
        elapsed_s: float = 0.0, trace: list | None = None) -> None:
    """Store an answer for `username` (asked in `chat_id`). Only answers
    whose citations all verified are kept - caching an answer we already
    know cites something unretrieved would be serving a known-bad result
    instantly, which is worse than slowly."""
    if not username:
        return
    if verification is not None and not verification.get("ok", True):
        return
    data = _fresh()
    entries = data.setdefault("entries", {})
    entries[_key(username, question)] = {
        "username": username,
        "chat_id": chat_id,
        "question": question,
        "answer": answer,
        "citations": citations or [],
        "verification": verification or {},
        "model": model,
        "elapsed_s": round(float(elapsed_s or 0), 2),
        "trace": (trace or [])[:24],
        "ts": time.time(),
        "qvec": _embed(question),
    }
    if len(entries) > MAX_ENTRIES:
        oldest = sorted(entries.items(), key=lambda kv: kv[1].get("ts", 0))
        for k, _ in oldest[: len(entries) - MAX_ENTRIES]:
            entries.pop(k, None)
    _save(data)


def stats(username: str | None = None) -> dict:
    """Counts for one user, or for everyone when username is None."""
    data = _fresh()
    entries = data.get("entries", {})
    if username is not None:
        entries = _owned(entries, username)
    return {
        "entries": len(entries),
        "fingerprint": data.get("fingerprint", ""),
        "file": str(_FILE),
        "newest_age_s": int(time.time() - max(
            (e.get("ts", 0) for e in entries.values()), default=time.time())),
    }


def entries(username: str | None = None) -> list[dict]:
    """Stored entries (newest first), for one user or all. Callers showing
    another user's entries go through chatstore.view_user_outputs, which
    checks the permission and audits the view."""
    data = _fresh().get("entries", {})
    if username is not None:
        data = _owned(data, username)
    rows = [{k: v for k, v in e.items() if k != "qvec"} for e in data.values()]
    return sorted(rows, key=lambda e: e.get("ts", 0), reverse=True)


def clear() -> int:
    """Drop every entry. Internal: the index rebuild calls this. From the UI
    use clear_all(user), which checks the permission."""
    n = len(_fresh().get("entries", {}))
    _save({"fingerprint": index_fingerprint(), "entries": {}})
    return n


def clear_all(user: dict) -> int:
    """Clear everyone's cached answers. Administrators only (audited)."""
    from core import audit, rbac
    rbac.require(user, "corpus.rebuild", detail={"action": "cache.clear_all"})
    n = clear()
    audit.log("answer.cache_cleared", {"entries": n},
              actor=user.get("username", "?"))
    return n