"""
core/plantwatch.py — the part of the workbench that speaks first.

Everything else here answers questions. This module finds things nobody
thought to ask about: an action past its due date, a competency expiring next
week, a reading that crossed an alert limit, a fix that is approved but
blocked on a part with a long lead time.

Design notes worth keeping in mind if you extend it:

  * It runs over the SAME retrieval path the chat uses (kb.search), so a
    finding always carries a real citation and can be opened in the source
    viewer. Nothing here reads a private index or a hardcoded fact - if a
    finding cannot be cited, it is not shown.

  * Rules are declarative and additive. Add one to RULES; do not thread new
    logic through the scanner.

  * Every rule is allowed to find nothing. An empty Plant Watch means the
    unit is clean, and the UI says so plainly rather than showing an empty
    box. Fabricating a finding to fill the panel would be the single worst
    thing this module could do.

  * The as-of date is injectable. Pass one to reproduce a scan exactly as it
    ran on an earlier day - which is what makes a finding defensible after
    the fact, and what the audit trail records alongside it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable

import config
from core import audit, kb

# ---------------------------------------------------------------------------
# Finding
# ---------------------------------------------------------------------------
Severity = str          # "alarm" | "caution" | "normal"


@dataclass
class Finding:
    rule: str                       # which rule produced this
    severity: Severity
    headline: str                   # one line, what was found
    detail: str                     # one or two lines, why it matters
    citation: str                   # where it came from - never empty
    doc_id: str = ""
    metric: str = ""                # the number that drives urgency
    metric_label: str = ""
    tags: list[str] = field(default_factory=list)
    follow_up: str = ""             # the question to ask the chat next

    def as_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Date parsing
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


def _lines_with(text: str, needles: Iterable[str]) -> list[str]:
    """Table rows / sentences mentioning any of these words."""
    needles = [n.lower() for n in needles]
    out = []
    for ln in (text or "").splitlines():
        low = ln.lower()
        if any(n in low for n in needles) and len(ln.strip()) > 8:
            out.append(ln.strip())
    return out


_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _numbers_in(line: str) -> list[float]:
    return [float(m.group(0)) for m in _NUM_RE.finditer(line or "")]


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------
# A rule is (name, query, severity_default, parser). The scanner runs the
# query through kb.search and hands each hit to the parser, which returns
# zero or more Findings.

OPEN_WORDS = ("open", "pending", "in progress", "not started", "overdue",
              "outstanding", "awaiting", "in-progress")
CLOSED_WORDS = ("closed", "complete", "completed", "done", "verified",
                "cancelled", "canceled", "n/a")


def _looks_open(line: str) -> bool:
    low = line.lower()
    if any(w in low for w in CLOSED_WORDS):
        return False
    return any(w in low for w in OPEN_WORDS)


def _rule_overdue_actions(hit: dict, today: date) -> list[Finding]:
    """Action-register rows with a due date in the past and an open status."""
    out = []
    body = hit.get("body") or hit.get("text") or ""
    for ln in _lines_with(body, ("due", "target", "action", "capa",
                                 "recommendation")):
        if not _looks_open(ln):
            continue
        dates = _dates_in(ln)
        if not dates:
            continue
        due = min(dates)
        if due >= today:
            continue
        overdue = (today - due).days
        out.append(Finding(
            rule="overdue_actions",
            severity="alarm" if overdue > 30 else "caution",
            headline=f"Action past its due date by {overdue} days",
            detail=_clip(ln, 190),
            citation=hit.get("citation", ""),
            doc_id=hit.get("doc_id", ""),
            metric=f"+{overdue}d",
            metric_label="overdue",
            tags=hit.get("tags", [])[:4],
            follow_up=f"What is the current status of the overdue action in "
                      f"{hit.get('doc_id', 'the action register')}, and what "
                      f"is blocking it?",
        ))
    return out[:4]


def _rule_expiring_competency(hit: dict, today: date) -> list[Finding]:
    """Certifications expiring inside the look-ahead window."""
    horizon = today + timedelta(days=config_int("PLANTWATCH_HORIZON_DAYS", 45))
    out = []
    body = hit.get("body") or hit.get("text") or ""
    for ln in _lines_with(body, ("expiry", "expires", "valid until", "renew",
                                 "certification", "competency", "training")):
        dates = _dates_in(ln)
        if not dates:
            continue
        exp = min(dates)
        if exp > horizon:
            continue
        days = (exp - today).days
        out.append(Finding(
            rule="expiring_competency",
            severity="alarm" if days < 0 else "caution",
            headline=("Certification already expired" if days < 0
                      else f"Certification expires in {days} days"),
            detail=_clip(ln, 190),
            citation=hit.get("citation", ""),
            doc_id=hit.get("doc_id", ""),
            metric=(f"{days}d" if days >= 0 else f"{abs(days)}d"),
            metric_label="to expiry" if days >= 0 else "expired",
            tags=hit.get("tags", [])[:4],
            follow_up=f"Who is affected by the expiring competency in "
                      f"{hit.get('doc_id', 'the competency matrix')} and what "
                      f"work does it gate?",
        ))
    return out[:4]


def _rule_limit_breach(hit: dict, _today: date) -> list[Finding]:
    """Rows naming an alert/trip limit where a reading sits above it."""
    out = []
    body = hit.get("body") or hit.get("text") or ""
    limit = None
    for ln in _lines_with(body, ("alert limit", "trip limit", "alarm limit",
                                 "threshold", "limit")):
        nums = _numbers_in(ln)
        if nums:
            limit = max(nums)
            break
    if limit is None:
        return out
    for ln in _lines_with(body, ("mm/s", "reading", "vibration", "measured",
                                 "value")):
        nums = [n for n in _numbers_in(ln) if 0 < n < limit * 6]
        breach = [n for n in nums if n > limit]
        if not breach:
            continue
        worst = max(breach)
        out.append(Finding(
            rule="limit_breach",
            severity="alarm",
            headline=f"Reading {worst:g} is above the {limit:g} limit",
            detail=_clip(ln, 190),
            citation=hit.get("citation", ""),
            doc_id=hit.get("doc_id", ""),
            metric=f"{worst:g}",
            metric_label=f"limit {limit:g}",
            tags=hit.get("tags", [])[:4],
            follow_up=f"Plot the trend for the breaching reading in "
                      f"{hit.get('doc_id', 'the monitoring log')} and fit the "
                      f"slope against the alert limit.",
        ))
        if len(out) >= 3:
            break
    return out


def _rule_blocked_work(hit: dict, _today: date) -> list[Finding]:
    """Approved work held up by a part with a long lead time."""
    out = []
    body = hit.get("body") or hit.get("text") or ""
    for ln in _lines_with(body, ("lead time", "lead-time", "backorder",
                                 "back order", "out of stock", "nil stock",
                                 "zero stock", "awaiting delivery")):
        nums = [n for n in _numbers_in(ln) if 1 <= n <= 400]
        days = max(nums) if nums else None
        out.append(Finding(
            rule="blocked_work",
            severity="alarm" if (days or 0) >= 30 else "caution",
            headline=("Approved work is blocked on a part"
                      + (f" with a {int(days)}-day lead time" if days else "")),
            detail=_clip(ln, 190),
            citation=hit.get("citation", ""),
            doc_id=hit.get("doc_id", ""),
            metric=(f"{int(days)}d" if days else "—"),
            metric_label="lead time",
            tags=hit.get("tags", [])[:4],
            follow_up="Which approved change is waiting on this part, and "
                      "what is the interim control until it arrives?",
        ))
        if len(out) >= 2:
            break
    return out


def _rule_time_bound_restriction(hit: dict, today: date) -> list[Finding]:
    """A restriction (hot work ban, isolation) that is in force right now."""
    out = []
    body = hit.get("body") or hit.get("text") or ""
    for ln in _lines_with(body, ("hot work", "restriction", "prohibited",
                                 "suspended", "not permitted", "embargo")):
        dates = sorted(_dates_in(ln))
        if len(dates) < 2:
            continue
        start, end = dates[0], dates[-1]
        if not (start <= today <= end):
            continue
        out.append(Finding(
            rule="active_restriction",
            severity="caution",
            headline="A restriction is in force today",
            detail=_clip(ln, 190),
            citation=hit.get("citation", ""),
            doc_id=hit.get("doc_id", ""),
            metric=f"{(end - today).days}d",
            metric_label="remaining",
            tags=hit.get("tags", [])[:4],
            follow_up=f"Is the restriction in {hit.get('doc_id', 'the circular')} "
                      f"still in force today, and what does it prohibit?",
        ))
        if len(out) >= 2:
            break
    return out


Rule = tuple[str, str, Callable[[dict, date], list[Finding]]]

RULES: list[Rule] = [
    ("Overdue actions",
     "action register due date status open overdue recommendation CAPA",
     _rule_overdue_actions),
    ("Expiring competency",
     "competency matrix certification expiry date renewal training valid until",
     _rule_expiring_competency),
    ("Limit breach",
     "vibration reading alert limit trip limit mm/s condition monitoring",
     _rule_limit_breach),
    ("Blocked work",
     "spare part lead time stock availability procurement backorder",
     _rule_blocked_work),
    ("Active restriction",
     "safety circular hot work restriction effective from until prohibited",
     _rule_time_bound_restriction),
]


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------
def config_int(name: str, default: int) -> int:
    return int(getattr(config, name, default))


def _clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s if len(s) <= n else s[: n - 1] + "…"


_SEV_ORDER = {"alarm": 0, "caution": 1, "normal": 2}


def scan(as_of: date | None = None, *, per_rule_k: int = 6) -> dict[str, Any]:
    """Run every rule and return findings, worst first.

    Never raises: a rule that fails is reported in 'errors' and the rest of
    the scan still runs. A half-working watch panel is useful; one that takes
    the whole app down mid-demo is not.
    """
    today = as_of or date.today()
    findings: list[Finding] = []
    errors: list[dict] = []
    seen: set[tuple] = set()

    if not kb.info().get("ready"):
        return {"ready": False, "as_of": today.isoformat(), "findings": [],
                "errors": [], "counts": {}, "rules_run": 0,
                "message": "Build the knowledge base to start the watch."}

    for name, query, parser in RULES:
        try:
            hits = kb.search(query, k=per_rule_k) or []
        except Exception as exc:  # noqa: BLE001
            errors.append({"rule": name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        for h in hits:
            try:
                for f in parser(h, today):
                    if not f.citation:
                        continue            # uncitable: drop it, never show it
                    key = (f.rule, f.citation, f.headline)
                    if key in seen:
                        continue
                    seen.add(key)
                    findings.append(f)
            except Exception as exc:  # noqa: BLE001
                errors.append({"rule": name,
                               "error": f"{type(exc).__name__}: {exc}"})

    findings.sort(key=lambda f: (_SEV_ORDER.get(f.severity, 3), f.rule))

    counts = {"alarm": 0, "caution": 0, "normal": 0}
    for f in findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1

    out = {
        "ready": True,
        "as_of": today.isoformat(),
        "findings": [f.as_dict() for f in findings],
        "counts": counts,
        "errors": errors,
        "rules_run": len(RULES),
        "message": ("Nothing outside limits in the indexed corpus."
                    if not findings else
                    f"{counts['alarm']} at alarm, {counts['caution']} at "
                    f"caution."),
    }

    # The watch is an automated judgement about plant state. Record that it
    # ran, when, against what, and what it concluded.
    try:
        audit.log("plantwatch.scan", {
            "as_of": out["as_of"],
            "rules": len(RULES),
            "findings": len(findings),
            "counts": counts,
            "errors": len(errors),
        }, actor="agent")
    except Exception:  # noqa: BLE001
        pass
    return out