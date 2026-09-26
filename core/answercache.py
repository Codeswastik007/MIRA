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
def get(question: str, *, allow_similar: bool = True) -> dict | None:
    """An entry for this question, or None. Adds 'match' and 'age_s'."""
    data = _fresh()
    entries: dict[str, Any] = data.get("entries", {})
    if not entries:
        return None

    key = _qkey(question)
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


def put(question: str, answer: str, *, citations: list[str] | None = None,
        verification: dict | None = None, model: str = "",
        elapsed_s: float = 0.0, trace: list | None = None) -> None:
    """Store an answer. Only answers whose citations all verified are kept -
    caching an answer we already know cites something unretrieved would be
    serving a known-bad result instantly, which is worse than slowly."""
    if verification is not None and not verification.get("ok", True):
        return
    data = _fresh()
    entries = data.setdefault("entries", {})
    entries[_qkey(question)] = {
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


def stats() -> dict:
    data = _fresh()
    entries = data.get("entries", {})
    return {
        "entries": len(entries),
        "fingerprint": data.get("fingerprint", ""),
        "file": str(_FILE),
        "newest_age_s": int(time.time() - max(
            (e.get("ts", 0) for e in entries.values()), default=time.time())),
    }


def clear() -> int:
    n = len(_fresh().get("entries", {}))
    _save({"fingerprint": index_fingerprint(), "entries": {}})
    return n