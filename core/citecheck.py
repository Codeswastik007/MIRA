"""
core/citecheck.py — check the model's citations against what tools returned.

The system prompt asks the model to cite only sources a tool actually gave it.
Asking is not the same as checking. A 7B model under an awkward question will
occasionally produce a citation-shaped string that no tool ever returned, and
because it is shaped correctly it reads as evidence.

So: after an answer is produced, every [bracketed] citation in it is matched
against the citations the tools really returned this turn. The result is shown
in the interface and written to the audit trail.

This is the difference between two claims:

    "We instructed the model not to invent sources."
    "We verify mechanically that it did not."

Only the second one is worth anything in a regulated environment, and it costs
about forty lines.

Matching is deliberately forgiving about form and strict about substance. A
model that writes [SOP-CDU2-014, page 3] when the tool returned
"SOP-CDU2-014 p.3" is citing a real passage in slightly different words, and
failing that is a false alarm that teaches people to ignore the check. A model
that writes [SOP-CDU2-019 p.3] when no such document was retrieved is
inventing a source, and that must always be caught.
"""

from __future__ import annotations

import re
from typing import Iterable

# Anything in square brackets that looks like a reference rather than prose:
# it has to contain a document-id-ish token (letters, digits and a hyphen).
_BRACKET_RE = re.compile(r"\[([^\[\]\n]{3,120})\]")
_LOOKS_LIKE_ID = re.compile(r"[A-Z]{2,}[A-Z0-9]*-[A-Z0-9]")

_PAGE_RE = re.compile(r"\b(?:p{1,2}\.?|pages?|pg\.?)\s*(\d+)", re.IGNORECASE)
_DOCID_RE = re.compile(r"\b([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\b")


def _doc_ids(text: str) -> set[str]:
    return {m.group(1).upper() for m in _DOCID_RE.finditer((text or "").upper())}


def _pages(text: str) -> set[int]:
    return {int(m.group(1)) for m in _PAGE_RE.finditer(text or "")}


def extract_citations(answer: str) -> list[str]:
    """Every citation-looking bracket in an answer, in order, deduplicated."""
    out, seen = [], set()
    for m in _BRACKET_RE.finditer(answer or ""):
        inner = m.group(1).strip()
        if not _LOOKS_LIKE_ID.search(inner.upper()):
            continue                      # [see below], [1], [note] - not a cite
        if inner.lower() in seen:
            continue
        seen.add(inner.lower())
        out.append(inner)
    return out


def _matches(claimed: str, returned: str) -> bool:
    """Does a claimed citation refer to a passage a tool actually returned?"""
    c_docs, r_docs = _doc_ids(claimed), _doc_ids(returned)
    if not c_docs or not (c_docs & r_docs):
        return False                      # different document, or no id at all
    c_pages, r_pages = _pages(claimed), _pages(returned)
    if c_pages and r_pages and not (c_pages & r_pages):
        return False                      # right document, wrong page
    return True


UNCITED = "Answer not backed by a cited source"


def verify(answer: str, returned_citations: Iterable[str], *,
           require_citations: bool = False) -> dict:
    """Compare an answer's citations with the ones tools returned.

    require_citations: the question asked for facts from the documents
    (document Q&A / extraction). Then an answer with NO citations is not
    "fine" - it is flagged (level "warn", amber) and ok is False, so it is
    never cached.

    Returns:
      claimed   - every citation found in the answer
      verified  - those matched to a retrieved passage
      unverified- those that match nothing retrieved (possible fabrication)
      unused    - retrieved passages the answer never cited (not a fault)
      ok        - True when nothing is unverified (and, if citations are
                  required, at least one was given)
      level     - "ok" (green) | "warn" (amber: uncited factual answer) |
                  "fail" (red: a citation matches nothing retrieved)
      summary   - one line for the interface
    """
    returned = [c for c in (returned_citations or []) if c]
    claimed = extract_citations(answer)

    verified, unverified, matched_to = [], [], set()
    for c in claimed:
        hit = next((r for r in returned if _matches(c, r)), None)
        if hit:
            verified.append({"claimed": c, "matched": hit})
            matched_to.add(hit)
        else:
            unverified.append(c)

    unused = [r for r in returned if r not in matched_to]
    n, v = len(claimed), len(verified)

    level = "ok"
    if n == 0 and require_citations:
        summary = (f"{UNCITED}. Check it against the documents before "
                   f"relying on it.")
        level = "warn"
    elif n == 0:
        summary = "No sources cited (conversational reply)."
    elif not unverified:
        summary = f"{v} of {n} citations matched a retrieved passage."
    else:
        summary = (f"{len(unverified)} of {n} citations do not match anything "
                   f"retrieved this turn.")
        level = "fail"

    return {
        "ok": level == "ok",
        "level": level,
        "claimed": claimed,
        "verified": verified,
        "unverified": unverified,
        "unused": unused,
        "counts": {"claimed": n, "verified": v, "unverified": len(unverified),
                   "retrieved": len(returned)},
        "summary": summary,
    }


def annotate(answer: str, report: dict) -> str:
    """Rewrite an answer so each citation carries its verification state.

    Verified citations keep their brackets. An unverified one is marked
    inline - it is never silently deleted, because hiding it would leave the
    reader with a claim whose source has quietly vanished.
    """
    bad = {c.lower() for c in report.get("unverified", [])}
    if not bad:
        return answer

    def sub(m: "re.Match[str]") -> str:
        inner = m.group(1).strip()
        if inner.lower() in bad:
            return f"[{inner} — unverified]"
        return m.group(0)

    return _BRACKET_RE.sub(sub, answer or "")