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
    key: str = ""                   # identity for de-duplication across hits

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


def _to_float(cell: str) -> float | None:
    s = (cell or "").strip()
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return None                 # "ISO 10816-3", "7.1 mm/s", "" -> not a value
    return float(s)


def _is_limit_header(h: str) -> bool:
    return any(w in h for w in ("limit", "alert", "trip", "alarm", "threshold"))


def parse_limit_table(text: str, header: list[str] | None = None
                      ) -> list[dict]:
    """Rows of a condition-monitoring table where each reading can be paired
    with the alert (and optionally trip) limit IN THE SAME ROW.

    The old rule took the largest number on the first line containing
    "limit" as the limit - which for the Limits sheet was the '2' in
    'CDU2-2026' - and treated every line mentioning vibration as a reading,
    including the limit definitions themselves. That produced alarms like
    "Reading 4.5 is above the 2 limit". Now a reading is only ever compared,
    as a number, with limits from its own row's columns.

    `header` supplies the column names when this chunk is a continuation of
    a table whose header row is in an earlier chunk.
    Returns [{tag, when, reading, alert, trip, unit, line}].
    """
    from core import chunker

    lines = [ln for ln in (text or "").splitlines() if "|" in ln]
    rows: list[dict] = []
    for i, ln in enumerate(lines):
        cells = [c.strip() for c in ln.split("|")]
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if re.fullmatch(r"[\s\-|]+", nxt or "x") and "-" in nxt:
            header = [c.lower() for c in cells]      # this line is a header
            continue
        if re.fullmatch(r"[\s\-|]+", ln):
            continue
        if not header:
            continue
        col = {h: j for j, h in enumerate(header)}
        alert_j = next((j for h, j in col.items() if "alert" in h), None)
        trip_j = next((j for h, j in col.items() if "trip" in h), None)
        if alert_j is None:
            continue                                  # no limit to pair with
        tag_j = next((j for h, j in col.items()
                      if "tag" in h or "equipment" in h), None)
        when_j = next((j for h, j in col.items()
                       if "month" in h or "date" in h), None)
        reading_cols = [(j, h) for h, j in col.items()
                        if ("mm/s" in h or "vibration" in h)
                        and not _is_limit_header(h)]

        def cell(j):
            return cells[j] if j is not None and j < len(cells) else ""

        alert, trip = _to_float(cell(alert_j)), _to_float(cell(trip_j))
        if alert is None:
            continue
        for j, h in reading_cols:
            value = _to_float(cell(j))
            if value is None:
                continue
            header_tags = chunker.find_tags(h.upper())
            tag = cell(tag_j) or (header_tags[0] if header_tags else "")
            rows.append({"tag": tag, "when": cell(when_j), "reading": value,
                         "alert": alert, "trip": trip,
                         "unit": "mm/s" if "mm/s" in h else "",
                         "line": ln.strip()})
    return rows


def limit_status(reading: float, alert: float,
                 trip: float | None) -> str | None:
    """'trip' / 'alert' / None. Numeric, and 'at or above' - SOP-CDU2-014
    section 4: 'A reading at or above the alert value of 7.1 mm/s RMS
    requires a corrective work order'."""
    if trip is not None and reading >= trip:
        return "trip"
    if reading >= alert:
        return "alert"
    return None


def _table_header_for(hit: dict) -> list[str] | None:
    """The header row of the table this chunk belongs to, which may live in
    an earlier chunk of the same sheet or section."""
    for c in kb.chunks_for(hit.get("doc_id", ""), hit.get("section")):
        lines = [ln for ln in (c.get("body") or c.get("text") or "")
                 .splitlines() if "|" in ln]
        for a, b in zip(lines, lines[1:]):
            if re.fullmatch(r"[\s\-|]+", b) and "-" in b:
                return [x.strip().lower() for x in a.split("|")]
    return None


def _rule_limit_breach(hit: dict, _today: date) -> list[Finding]:
    """The LATEST reading per equipment tag that is at or above the alert or
    trip limit given in its own row of a monitoring table."""
    body = hit.get("body") or hit.get("text") or ""
    rows = parse_limit_table(body, _table_header_for(hit))
    latest: dict[str, dict] = {}
    history: dict[str, list[dict]] = {}
    for r in rows:
        key = r["tag"] or "?"
        history.setdefault(key, []).append(r)
        if key not in latest or r["when"] >= latest[key]["when"]:
            latest[key] = r

    out = []
    for key, r in sorted(latest.items()):
        level = limit_status(r["reading"], r["alert"], r["trip"])
        if level is None:
            continue
        limit = r["trip"] if level == "trip" else r["alert"]
        exceed = [h for h in history[key]
                  if limit_status(h["reading"], h["alert"], h["trip"])]
        unit = f" {r['unit']}" if r["unit"] else ""
        since = (f" At or above alert in {len(exceed)} reading(s) since "
                 f"{min(h['when'] for h in exceed)}."
                 if len(exceed) > 1 and all(h["when"] for h in exceed)
                 else "")
        out.append(Finding(
            rule="limit_breach",
            severity="alarm",
            headline=(f"{r['tag'] or 'Reading'} {r['reading']:g}{unit} is at "
                      f"or above its {level} limit of {limit:g}{unit}"),
            detail=_clip(f"{r['when']}: {r['line']}.{since}", 190),
            citation=hit.get("citation", ""),
            doc_id=hit.get("doc_id", ""),
            metric=f"{r['reading']:g}",
            metric_label=f"{level} {limit:g}",
            tags=[r["tag"]] if r["tag"] else hit.get("tags", [])[:4],
            follow_up=f"Plot the trend for {r['tag'] or 'this reading'} in "
                      f"{hit.get('doc_id', 'the monitoring log')} and fit the "
                      f"slope against the alert limit.",
            key=f"limit_breach|{r['tag']}|{r['when']}|{r['reading']:g}",
        ))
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
                    # The same reading can arrive via two sheets (the log
                    # and its trend view) or two chunks of one sheet.
                    key = f.key or (f.rule, f.citation, f.headline)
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