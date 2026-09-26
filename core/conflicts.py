"""
core/conflicts.py — find where the corpus disagrees with itself.

Refinery documents contradict each other constantly, and that is a real
safety problem, not a data-quality nuisance: a safety circular can suspend
hot work in a zone while a work order or MOC tie-in is independently
scheduled inside that same window. Almost no RAG demo looks for this,
because it requires reading two documents against each other rather than
answering one question against one passage.

This module runs two checks, both over the same kb.search() path the chat
and Plant Watch use, so every result is cited and can be opened in the
source viewer:

  1. conflicting_restriction - a time-bound restriction (a suspension, an
     embargo, a "do not proceed without a permit" clause) whose window
     overlaps a scheduled piece of work that touches the same equipment or
     the same change reference. This is never asserted as a confirmed
     violation - a deviation permit or an approved exception may exist
     that the corpus does not capture in these two passages. It is raised
     as something a human should check, with both sources cited, which is
     the honest thing to claim and exactly what a plant actually needs.

  2. revision_ambiguity - a document whose own indexed text mentions more
     than one revision number (a current Rev N alongside "Draft Rev N+1
     under review", or two different documents that appear to be the same
     procedure at different revisions). The answer should come from the
     latest one; this flags it so nobody has to notice by accident.

Like plantwatch.py, a rule that fails does not take the scan down, and a
finding with no citation is never produced.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Iterable

from core import audit, chunker, kb
from core.plantwatch import Finding          # same shape, same renderer

# ---------------------------------------------------------------------------
# Small, local date parsing.
#
# plantwatch.py has an equivalent parser already. It is not imported from
# here on purpose: this module should stay addable on its own, without
# requiring plantwatch.py to expose anything it does not already expose for
# its own reasons. Thirty duplicated lines is a fair price for that.
# ---------------------------------------------------------------------------
_DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%d-%b-%Y",
                 "%b %d, %Y", "%d %B %Y", "%Y/%m/%d")
_DATE_RE = re.compile(
    r"\b("
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}"
    r"|\d{1,2}[-/]\d{1,2}[-/]\d{4}"
    r"|\d{1,2}[ -][A-Za-z]{3,9},?[ -]\d{4}"
    r"|[A-Za-z]{3,9} \d{1,2}, \d{4}"
    r")\b")


def _parse_date(raw: str) -> date | None:
    raw = raw.strip().replace(",", "")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _dates_in(text: str) -> list[date]:
    out = []
    for m in _DATE_RE.finditer(text or ""):
        d = _parse_date(m.group(1))
        if d:
            out.append(d)
    return out


def _clip(s: str, n: int = 190) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s if len(s) <= n else s[: n - 1] + "…"


_MOC_RE = re.compile(r"\bMOC-\d{4}-\d+\b", re.IGNORECASE)
_REV_RE = re.compile(r"\bRev(?:ision)?\.?\s*(\d{1,2})\b", re.IGNORECASE)
_DRAFT_RE = re.compile(r"\bdraft\b", re.IGNORECASE)


def _moc_ids(text: str) -> set[str]:
    return {m.group(0).upper() for m in _MOC_RE.finditer(text or "")}


def _exception_language(text: str) -> bool:
    """Does this line already account for the restriction some other way?

    If a scheduled item explicitly says it is under a deviation permit or
    inside the approved shutdown window, it is not a contradiction - it is
    the corpus working correctly. Only raise a finding when none of this
    is present.
    """
    low = (text or "").lower()
    return any(p in low for p in (
        "deviation permit", "shutdown window", "approved exception",
        "countersigned", "outside the restricted", "cold work only"))


# ---------------------------------------------------------------------------
# Check 1: a restriction whose window overlaps scheduled work
# ---------------------------------------------------------------------------
_RESTRICTION_QUERY = ("restriction suspended embargo hot work prohibited "
                      "deviation permit effective from until in force")
_SCHEDULE_QUERY = ("work order scheduled tie-in date shutdown window "
                   "MOC planned start")


def _restriction_windows(k: int) -> list[dict]:
    """Every time-bound restriction the corpus states, with its tags and
    any MOC reference, cited."""
    out = []
    for h in kb.search(_RESTRICTION_QUERY, k=k) or []:
        body = h.get("body") or h.get("text") or ""
        low = body.lower()
        if not any(w in low for w in ("suspend", "restrict", "prohibit",
                                      "embargo", "not permitted")):
            continue
        dates = sorted(_dates_in(body))
        if len(dates) < 2:
            continue
        start, end = dates[0], dates[-1]
        if end < start:
            start, end = end, start
        tags = set(h.get("tags", [])) | set(chunker.find_tags(body))
        out.append({
            "citation": h.get("citation", ""), "doc_id": h.get("doc_id", ""),
            "start": start, "end": end, "tags": tags,
            "moc": _moc_ids(body), "excerpt": _clip(body),
        })
    return out


def _scheduled_items(k: int) -> list[dict]:
    """Every dated, tagged piece of scheduled or logged work, cited."""
    out = []
    for h in kb.search(_SCHEDULE_QUERY, k=k) or []:
        body = h.get("body") or h.get("text") or ""
        for ln in body.splitlines():
            dates = _dates_in(ln)
            if not dates:
                continue
            tags = set(chunker.find_tags(ln))
            moc = _moc_ids(ln)
            if not tags and not moc:
                continue
            out.append({
                "citation": h.get("citation", ""),
                "doc_id": h.get("doc_id", ""),
                "date": dates[0], "tags": tags, "moc": moc,
                "line": ln.strip(),
            })
    return out


def check_restriction_conflicts(k: int = 12) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[tuple] = set()
    windows = _restriction_windows(k)
    if not windows:
        return findings
    items = _scheduled_items(k)

    for w in windows:
        for it in items:
            if it["doc_id"] == w["doc_id"]:
                continue                     # a document doesn't conflict with itself
            if not (w["start"] <= it["date"] <= w["end"]):
                continue
            shares_tag = bool(w["tags"] & it["tags"])
            shares_moc = bool(w["moc"] & it["moc"])
            if not (shares_tag or shares_moc):
                continue
            if _exception_language(it["line"]):
                continue                     # the corpus already accounts for it
            key = (w["citation"], it["citation"], it["line"])
            if key in seen:
                continue
            seen.add(key)
            findings.append(Finding(
                rule="conflicting_restriction",
                severity="alarm",
                headline="Scheduled work falls inside an active restriction "
                         "window",
                detail=(f"{_clip(it['line'], 140)} — inside the window from "
                       f"{w['start'].isoformat()} to {w['end'].isoformat()} "
                       f"described in {w['doc_id']}: {_clip(w['excerpt'], 110)}"),
                citation=it["citation"],
                doc_id=it["doc_id"],
                metric="check",
                metric_label="needs human review",
                tags=sorted(w["tags"] | it["tags"])[:4],
                follow_up=(f"Does the work referenced in {it['doc_id']} have a "
                          f"deviation permit under the restriction in "
                          f"{w['doc_id']}, and who approved it?"),
            ))
    return findings


# ---------------------------------------------------------------------------
# Check 2: a document that references more than one revision
# ---------------------------------------------------------------------------
def check_revision_ambiguity(k: int = 8) -> list[Finding]:
    """Flag a document that mentions more than one revision number.

    A draft-marked revision is never recommended as the one to answer from,
    even when its number is higher - "Draft Rev 5 under review" is not yet
    in effect, and telling a reader to follow an unissued draft would be a
    wrong answer of exactly the kind this whole project exists to prevent.
    The finding always points at the highest STATED (non-draft) revision as
    current, and separately notes any draft beyond it as informational.
    """
    findings: list[Finding] = []
    seen: set[str] = set()
    for d in kb.documents():
        doc_id = d["doc_id"]
        if doc_id in seen:
            continue
        seen.add(doc_id)
        hits = kb.search(doc_id, k=k, doc_filter=[doc_id]) or []
        stated: dict[str, list[str]] = {}
        drafts: dict[str, list[str]] = {}
        for h in hits:
            body = h.get("body") or h.get("text") or ""
            for m in _REV_RE.finditer(body):
                rev = m.group(1)
                where = h.get("citation", doc_id)
                if _DRAFT_RE.search(body[max(0, m.start() - 40): m.start()]):
                    drafts.setdefault(rev, []).append(where)
                else:
                    stated.setdefault(rev, []).append(where)
        if len(stated) + len(drafts) < 2:
            continue                       # only one revision mentioned at all

        if stated:
            current = max(stated, key=int)
            current_where = ", ".join(stated[current][:2])
        else:
            # Nothing indexed states a current revision at all - everything
            # found is a draft. Say so plainly rather than picking one.
            findings.append(Finding(
                rule="revision_ambiguity", severity="caution",
                headline=f"{doc_id} has no stated current revision on record",
                detail=f"Only draft revision(s) {', '.join(drafts)} were "
                      f"found indexed. Confirm which revision is actually "
                      f"in effect before relying on this document.",
                citation=hits[0].get("citation", doc_id) if hits else doc_id,
                doc_id=doc_id, metric="—", metric_label="unconfirmed",
                tags=[],
                follow_up=f"What is the currently effective revision of "
                          f"{doc_id}?"))
            continue

        extra_drafts = {r: w for r, w in drafts.items()
                        if int(r) > int(current)}
        stale_stated = sorted((r for r in stated if r != current), key=int)
        if not extra_drafts and not stale_stated:
            continue                       # one stated revision, no conflict

        parts = [f"Rev {current} is the current stated revision "
                f"({current_where})"]
        if extra_drafts:
            parts.append("; ".join(
                f"Rev {r} is a draft under review ({', '.join(w[:2])}), "
                f"not yet in effect" for r, w in sorted(extra_drafts.items())))
        if stale_stated:
            parts.append(f"earlier stated revision(s) {', '.join(stale_stated)} "
                        f"also appear in the indexed text")

        findings.append(Finding(
            rule="revision_ambiguity",
            severity="caution",
            headline=f"{doc_id} references more than one revision",
            detail=". ".join(parts) + f". Answer from Rev {current}.",
            citation=hits[0].get("citation", doc_id) if hits else doc_id,
            doc_id=doc_id,
            metric=f"Rev {current}",
            metric_label="currently in effect",
            tags=[],
            follow_up=(f"Has the draft revision of {doc_id} been formally "
                      f"issued yet, and if not, is Rev {current} still "
                      f"correct to follow?") if extra_drafts else
                     (f"Which revision of {doc_id} is currently in effect?"),
        ))
    return findings


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def scan(k: int = 12) -> dict:
    """Run both checks. Same return shape as plantwatch.scan(), so the UI
    can merge the two feeds without knowing which rule produced what."""
    if not kb.info().get("ready"):
        return {"ready": False, "findings": [], "errors": [],
                "message": "Build the knowledge base first."}

    findings: list[Finding] = []
    errors: list[dict] = []
    for name, fn, kwarg in (
        ("Conflicting restriction", check_restriction_conflicts, k),
        ("Revision ambiguity", check_revision_ambiguity, max(6, k // 2)),
    ):
        try:
            findings.extend(fn(kwarg))
        except Exception as exc:  # noqa: BLE001
            errors.append({"rule": name, "error": f"{type(exc).__name__}: {exc}"})

    order = {"alarm": 0, "caution": 1, "normal": 2}
    findings.sort(key=lambda f: order.get(f.severity, 3))
    counts = {"alarm": 0, "caution": 0, "normal": 0}
    for f in findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1

    out = {"ready": True, "findings": [f.as_dict() for f in findings],
          "counts": counts, "errors": errors,
          "message": ("No conflicts found in the indexed corpus." if not findings
                     else f"{len(findings)} item(s) need a look.")}
    try:
        audit.log("conflicts.scan", {"findings": len(findings),
                                     "counts": counts, "errors": len(errors)},
                  actor="agent")
    except Exception:  # noqa: BLE001
        pass
    return out