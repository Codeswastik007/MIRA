"""
core/moc_draft.py — a DRAFT Management of Change request from a drawing
revision diff (core/revdiff.py).

The structure follows the site's MOC form (MOC-2026-0087 in the corpus):
header table, reason for change, existing/proposed arrangement, impact
assessment, HAZOP screening, documents to update, reviews and the approval
route. What the diff can know is filled in: the changes (with a redline
thumbnail each), the affected tags, which documents and reviews those tags
imply. What only a person can know (the reason, the risk rank, the
responses to the HAZOP prompts, the signatures) is left as a highlighted
placeholder. The document says DRAFT on its face and in every page header.

Two parts would benefit from a model, and are written as hooks with a
deterministic fallback so they can be wired to core/router.py later:

  classify_moc_category(change_list, llm=...)   LLM HOOK
  retrieve_clauses(change_list, search=...)     RETRIEVAL HOOK

Without the hooks the draft is fully deterministic (rules + templates), and
it says which method produced each part.
"""

from __future__ import annotations

import io
import re
from datetime import date
from pathlib import Path
from typing import Callable, Iterable

import config
from core import revdiff

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------
MOC_CATEGORIES = [
    "Permanent - Engineering / Hardware",
    "Permanent - Instrumentation / Control",
    "Permanent - Documentation / Tag change",
    "Temporary - Engineering / Hardware",
]
GUIDEWORDS = ["No", "More", "Less", "Reverse", "Other than"]
DRAFT_BANNER = ("DRAFT FOR HUMAN REVIEW - NOT AN APPROVED MOC. Generated "
                "from a deterministic comparison of two drawing revisions. "
                "Every entry must be checked by the originator and the "
                "reviewers before this request is registered.")
PLACEHOLDER = "[TO BE COMPLETED BY {who}: {what}]"
# Shown (highlighted) until the integration passes the signed-in user's
# display name. Never filled from the sample MOC or any other document.
ORIGINATOR_PLACEHOLDER = "[Originator]"
DETERMINISTIC_MODEL = "none (deterministic drawing comparison and rules)"

element_class = revdiff.element_class


def _change_tags(ch: dict) -> list[str]:
    return (list(ch.get("tags_added", [])) + list(ch.get("tags_removed", []))
            + [t for pair in ch.get("renamed", []) for t in pair])


def _classes(change_list: dict) -> set[str]:
    return {element_class(t) for ch in change_list.get("changes", [])
            for t in _change_tags(ch)}


# ---------------------------------------------------------------------------
# LLM HOOK: MOC category
# ---------------------------------------------------------------------------
def classify_moc_category(change_list: dict, *,
                          llm: Callable[[str], str] | None = None) -> dict:
    """LLM HOOK. Which MOC category this drawing revision falls under.

    `llm` is a callable prompt -> text (wire it to the router's "drafting"
    model later). Its answer is accepted only if it names exactly one of
    MOC_CATEGORIES; anything else falls back to the rules below, and the
    result says which method decided. Without `llm` the rules decide:

      * any added/removed linework, valve, line or relief device -> hardware
      * only instrument tags changed (renamed)                    -> tag change
      * instrument added/removed                                   -> control
    """
    changes = change_list.get("changes", [])
    ra, rb = change_list.get("rev_a") or {}, change_list.get("rev_b") or {}
    context = (f"Drawing {ra.get('drawing_no') or '?'} Rev "
               f"{ra.get('revision') or '?'} -> Rev {rb.get('revision') or '?'}"
               f"; title-block status {ra.get('status') or '?'} -> "
               f"{rb.get('status') or '?'}")
    # Nothing on the drawing says "temporary": then a model's "Temporary"
    # is a guess (llama3.2:3b made it on the live run) and is not accepted.
    says_temporary = "temporar" in (context + " ".join(
        c.get("summary", "") for c in changes)).lower()
    if llm is not None:
        prompt = ("Classify this drawing revision into exactly one Management "
                  "of Change category. Answer with the category text only.\n"
                  "A revised drawing is a permanent change unless the drawing "
                  "or the changes say it is temporary.\n"
                  + context + "\n"
                  "Categories:\n" + "\n".join(f"- {c}" for c in MOC_CATEGORIES)
                  + "\nChanges:\n" + "\n".join(f"- {c.get('summary', '')}"
                                              for c in changes))
        try:
            answer = llm(prompt) or ""
        except Exception as e:  # noqa: BLE001 - a failed hook must not stop a draft
            answer, err = "", str(e)
        else:
            err = ""
        hits = [c for c in MOC_CATEGORIES if c.lower() in answer.lower()]
        if len(hits) == 1 and (says_temporary
                               or not hits[0].startswith("Temporary")):
            return {"category": hits[0], "method": "llm",
                    "rationale": "Model classification, to be confirmed by "
                                 "the originator."}
        fallback_note = (
            f"model call failed: {err}" if err else
            "model answer rejected (it chose a Temporary category but "
            "nothing on the drawing says temporary)" if len(hits) == 1 else
            "model answer rejected (did not name exactly one category)")
    else:
        fallback_note = ""

    classes = _classes(change_list)
    types = {c.get("type") for c in changes}
    renamed_only = changes and all(
        c.get("renamed") and not c.get("tags_added")
        and not c.get("tags_removed") for c in changes)
    if renamed_only:
        cat = "Permanent - Documentation / Tag change"
        why = "Only tags were renamed; no linework was added or removed."
    elif classes & {"relief", "valve", "line", "pump", "exchanger", "vessel",
                    "column", "drum", "tank", "compressor", "furnace"} \
            or types & {"added", "removed"}:
        cat = "Permanent - Engineering / Hardware"
        why = ("Equipment, valves, relief devices or piping were added or "
               "removed on the drawing.")
    else:
        cat = "Permanent - Instrumentation / Control"
        why = "Only instrumentation changed."
    rationale = why + (" Rule-based; " + fallback_note if fallback_note
                       else " Rule-based fallback (no model used).")
    return {"category": cat, "method": "rules", "rationale": rationale}


# ---------------------------------------------------------------------------
# RETRIEVAL HOOK: applicable clauses
# ---------------------------------------------------------------------------
_CHECKLIST = {
    "relief": ["Relief system design basis and set pressure (API 520 / API "
               "521 or site relief philosophy)",
               "Flare header capacity for the new relief load",
               "PSV register and inspection/test interval (site inspection "
               "procedure)"],
    "valve": ["Valve specification against the line's piping class",
              "Car-sealed / locked valve register, if the valve isolates a "
              "relief path or drain",
              "Isolation philosophy in the operating procedure"],
    "instrument": ["Instrument index and loop diagram for the changed tag",
                   "DCS configuration and alarm list entry for the tag",
                   "ISA-5.1 tag numbering in the site instrument standard"],
    "line": ["Line list entry (size, fluid, number, spec) for the line",
             "Piping class for the fluid and design conditions",
             "Drain and vent philosophy (closed drain routing)"],
}


ELEMENT_NOUN_Q = {"relief": "relief device", "valve": "valve",
                  "instrument": "instrument and tag", "line": "line and "
                  "piping"}


def retrieve_clauses(change_list: dict, *,
                     search: Callable[[str, int], list[dict]] | None = None,
                     k: int = 2) -> list[dict]:
    """RETRIEVAL HOOK. The clauses a reviewer should read for these changes.

    `search(query, k)` returns passages shaped like core.kb.search() results
    (a "citation" and a "body" or "text"); wire it to kb.search later. Only
    passages that come back with a citation are used, and they are shown as
    retrieved evidence to be verified. Without `search` (or when it returns
    nothing) a generic checklist per element type is returned instead,
    labelled as such: never presented as a retrieved clause.
    """
    # One query per element type, worded like a procedure clause ("relief
    # device changes - requirements"): the tag numbers themselves appear in
    # no procedure, and querying by them ranked the wrong clauses first.
    by_class: dict[str, list[str]] = {}
    for ch in change_list.get("changes", []):
        for t in _change_tags(ch):
            by_class.setdefault(element_class(t), []).append(t)
    queries = [(", ".join(dict.fromkeys(tags)), cls,
                f"{ELEMENT_NOUN_Q.get(cls, cls)} changes requirements "
                "management of change")
               for cls, tags in by_class.items()]
    if queries:
        queries += [("all changes", "screening", "hazard screening HAZOP "
                     "requirement guidewords"),
                    ("all changes", "approval", "approval authority risk "
                     "rank category")]
    out: list[dict] = []
    seen: set[str] = set()
    if search is not None:
        for tag, cls, q in queries:
            try:
                hits = search(q, k) or []
            except Exception:  # noqa: BLE001 - fall back to the checklist
                hits = []
            for h in hits[:k]:
                cite = (h.get("citation") or "").strip()
                if not cite or cite in seen:
                    continue
                seen.add(cite)
                body = (h.get("body") or h.get("text") or "").strip()
                out.append({"for": tag, "reference": cite,
                            "excerpt": body[:300], "method": "retrieved"})
    if out:
        return out
    for cls in sorted({cls for _, cls, _ in queries} & set(_CHECKLIST)):
        for item in _CHECKLIST[cls]:
            out.append({"for": cls, "reference": item, "excerpt": "",
                        "method": "checklist (not retrieved)"})
    return out


# ---------------------------------------------------------------------------
# The hooks, wired to the router and the knowledge base
# ---------------------------------------------------------------------------
def routed_hooks(*, actor: str = "moc_draft"
                 ) -> tuple[Callable[[str], str] | None,
                            Callable[[str, int], list[dict]], str | None]:
    """(classify_llm, clause_search, model) for make_moc_draft.

    classify_llm asks the model the router picks for "drafting" (audited as
    a router.decision); None when no model can draft, so the rules decide.
    clause_search is kb.search, restricted to config.MOC_CLAUSE_SOURCES when
    that lists documents, so section 9 cites procedure clauses rather than
    whatever else mentions the tag."""
    from core import kb, llm, router
    d = router.route("drafting", actor=actor)

    def classify(prompt: str) -> str:
        r = llm.chat([{"role": "user", "content": prompt}], model=d.model,
                     temperature=0.0, num_predict=40)
        return r.get("content") or ""

    sources = list(getattr(config, "MOC_CLAUSE_SOURCES", []) or [])

    def search(query: str, k: int) -> list[dict]:
        hits = kb.search(query, k=max(6, 3 * k), doc_filter=sources or None)
        return best_clauses(hits, query, k)

    return (classify if d.model else None), search, d.model


_CLAUSE_START = re.compile(r"(?m)^(\d{1,2}(?:\.\d{1,2})?)\.?\s+(?=[A-Z])")
_QUERY_STOP = {"changes", "change", "requirements", "requirement",
               "management", "and", "the", "for"}


def best_clauses(hits: list[dict], query: str, k: int) -> list[dict]:
    """The numbered clauses inside retrieved passages that best match the
    query, each cited by document, page and clause number.

    A passage (chunk) often holds the end of one clause and the start of
    the next, and its section label is the last heading in it, so citing
    the passage as-is pointed reviewers at the wrong clause. Each passage is
    split at its numbered clause headings ("6.1 Relief device changes",
    "4.2 HAZOP requirement: ..."), and the clause whose heading and text
    share the most words with the query is returned. Deterministic."""
    words = {w for w in re.findall(r"[a-z]{3,}", query.lower())
             if w not in _QUERY_STOP}
    scored: list[tuple[float, int, dict]] = []
    for rank, h in enumerate(hits):
        text = h.get("text") or h.get("body") or ""
        if text.startswith("[") and "\n" in text:        # chunk header line
            text = text.split("\n", 1)[1]
        where = (h.get("citation") or "").split(" (")[0].strip()
        if not where:
            continue
        starts = [m.start() for m in _CLAUSE_START.finditer(text)]
        for i, s in enumerate(starts):
            part = text[s: starts[i + 1] if i + 1 < len(starts) else None]
            head = part.split("\n", 1)[0]
            num = _CLAUSE_START.match(part).group(1)
            title = re.split(r"[:.]\s", head[len(num):].lstrip(". "),
                             maxsplit=1)[0]
            body = " ".join(part.split())
            hw = set(re.findall(r"[a-z]{3,}", head.lower()))
            bw = set(re.findall(r"[a-z]{3,}", body.lower()))
            score = 3 * len(words & hw) + len(words & bw)
            if score and len(body.split()) >= 8:
                scored.append((score, -rank, {
                    "citation": f"{where} §{num} {title[:70]}".strip(),
                    "body": body, "text": body,
                    "_clause": (where.split()[0], num)}))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    out, seen = [], set()
    top = scored[0][0] if scored else 0
    for score, _, c in scored:
        # The same clause found in two overlapping passages is one clause;
        # a much weaker runner-up is noise, not a second reference.
        if c["_clause"] in seen or score < 0.6 * top:
            continue
        seen.add(c.pop("_clause"))
        out.append(c)
        if len(out) >= k:
            break
    return out


# ---------------------------------------------------------------------------
# Deterministic content: HAZOP prompts, documents, reviews, impacts
# ---------------------------------------------------------------------------
def _subject(ch: dict) -> tuple[str, str]:
    """(element class, tag) the prompts talk about."""
    for old, new in ch.get("renamed", []):
        return element_class(new), f"{old} (now {new})"
    for t in ch.get("tags_added", []) + ch.get("tags_removed", []):
        return element_class(t), t
    ctx = ch.get("context_tags") or []
    return "item", (f"the changed item near {ctx[0]}" if ctx
                    else "the changed item")


def hazop_prompts(ch: dict) -> list[tuple[str, str]]:
    """Guideword prompts (No / More / Less / Reverse / Other than) for one
    change. Templates only: the HAZOP team writes causes, consequences and
    safeguards."""
    cls, tag = _subject(ch)
    kind = ch.get("type", "modified")
    if kind == "removed":
        verb = f"with {tag} removed"
    elif kind == "added":
        verb = f"with the new {tag}"
    else:
        verb = f"after the change to {tag}"
    t = {
        "relief": {
            "No": f"No relief: {tag} fails to lift or its inlet/outlet is "
                  "isolated. Is the vessel still protected?",
            "More": f"More pressure than the set pressure of {tag}: is the "
                    "relief load (fire, blocked outlet) covered, and can the "
                    "flare header take it?",
            "Less": f"Less than set pressure: {tag} passing or chattering. "
                    "Is there leak detection on the outlet?",
            "Reverse": f"Reverse flow from the flare header back through "
                       f"{tag}: back-pressure within the valve's rating?",
            "Other than": f"Other than normal: two-phase or fouling service "
                          f"at {tag}; testing and inspection interval.",
        },
        "valve": {
            "No": f"No flow {verb}: valve closed in error or left shut after "
                  "maintenance. What does that do upstream and downstream?",
            "More": f"More flow {verb}: valve left open when it should "
                    "isolate. Is there a passing-valve risk?",
            "Less": f"Less flow {verb}: valve partly closed. Effect on pump "
                    "suction (NPSH) or on the downstream unit?",
            "Reverse": f"Reverse flow {verb}: can the line back-flow when the "
                       "valve position changes?",
            "Other than": f"Other than: locking/car-seal status and position "
                          f"indication {verb}; operator access.",
        },
        "instrument": {
            "No": f"No signal {verb}: does the control loop, alarm or trip "
                  "still reference the right tag in the DCS?",
            "More": f"More (high reading) {verb}: are high alarms and trips "
                    "on the new tag configured and tested?",
            "Less": f"Less (low reading) {verb}: are low alarms and trips on "
                    "the new tag configured and tested?",
            "Reverse": f"Reverse action {verb}: is the controller action "
                       "direction unchanged?",
            "Other than": f"Other than: operator displays, alarm list, "
                          f"interlock logic and loop drawings {verb}.",
        },
        "line": {
            "No": f"No flow path {verb}: where does the fluid go now "
                  "(draining, flushing, maintenance)?",
            "More": f"More inventory trapped {verb}: can the equipment still "
                    "be drained and made safe for maintenance?",
            "Less": f"Less drainage capacity {verb}: impact on shutdown and "
                    "start-up procedures?",
            "Reverse": f"Reverse flow {verb}: can process fluid enter the "
                       "system the line connected to?",
            "Other than": f"Other than: dead legs, open ends or blinds left "
                          f"{verb}; line list and isometrics.",
        },
    }
    rows = t.get(cls)
    if rows is None:
        rows = {g: f"{g}: what deviation could arise {verb}? Consider flow, "
                   "pressure, temperature and level." for g in GUIDEWORDS}
    return [(g, rows[g]) for g in GUIDEWORDS]


def documents_to_update(change_list: dict) -> list[dict]:
    """The documents this revision touches: the four the form always asks
    about, then any the changed tags imply."""
    classes = _classes(change_list)
    dwg = change_list.get("rev_a", {}).get("drawing_no") or "the P&ID"
    rev_b = change_list.get("rev_b", {}).get("revision") or "new"
    tags = sorted({t for ch in change_list.get("changes", [])
                   for t in _change_tags(ch)})
    lines = [t for t in tags if element_class(t) == "line"]
    instr = [t for t in tags if element_class(t) == "instrument"]
    docs = [
        {"document": f"P&ID {dwg}",
         "why": f"Issue Rev {rev_b} as the as-built drawing once approved.",
         "status": "Required"},
        {"document": "Line list",
         "why": ("Lines changed: " + ", ".join(lines)) if lines else
                "Check: no line number changed on the drawing.",
         "status": "Required" if lines or "relief" in classes else "Check"},
        {"document": "Operating procedure(s) for the unit",
         "why": "Isolation, draining and start-up steps that mention the "
                "changed items: " + (", ".join(tags) or "see change list"),
         "status": "Required" if tags else "Check"},
        {"document": "Alarm list / DCS database",
         "why": ("Tags changed: " + ", ".join(instr)) if instr else
                "Check: no instrument tag changed.",
         "status": "Required" if instr else "Check"},
    ]
    if "instrument" in classes:
        docs.append({"document": "Instrument index and loop diagrams",
                     "why": "Instrument tags added, removed or renamed.",
                     "status": "Required"})
    if "relief" in classes:
        docs.append({"document": "PSV register and relief study",
                     "why": "Relief device added or removed.",
                     "status": "Required"})
    if "valve" in classes:
        docs.append({"document": "Valve list / car-seal register",
                     "why": "Valve added or removed.", "status": "Check"})
    return docs


def required_reviews(change_list: dict) -> list[dict]:
    classes = _classes(change_list)
    out = [{"discipline": "Process", "why": "Every P&ID change."},
           {"discipline": "Safety (HAZOP screening)",
            "why": "Guideword prompts in section 6 to be closed out."},
           {"discipline": "Operations", "why": "Procedures and operator "
                                               "training for the change."}]
    if classes & {"line", "valve", "relief"} or any(
            c.get("type") in ("added", "removed")
            for c in change_list.get("changes", [])):
        out.append({"discipline": "Mechanical / Piping",
                    "why": "Piping, valves or relief hardware changed."})
    if classes & {"instrument", "relief"}:
        out.append({"discipline": "Instrumentation / Control",
                    "why": "Instrument or relief tags changed."})
    if "relief" in classes:
        out.append({"discipline": "Inspection",
                    "why": "New relief device: test and inspection plan."})
    return out


def impact_prompts(change_list: dict) -> list[tuple[str, str]]:
    """The MOC form's discipline impact table, with what the diff implies."""
    classes = _classes(change_list)
    tbd = "To be assessed. "
    return [
        ("Process", tbd + "Changes to process conditions, relief loads or "
                          "operating envelope."),
        ("Piping", tbd + ("Lines/valves changed on the drawing."
                          if classes & {"line", "valve", "relief"}
                          else "No piping change detected on the drawing.")),
        ("Instrumentation", tbd + ("Instrument tags changed; DCS and alarm "
                                   "configuration affected."
                                   if "instrument" in classes else
                                   "No instrument tag change detected.")),
        ("SOP", tbd + "Operating procedures referring to the changed items."),
        ("Training", tbd + "Briefing for shift personnel before "
                           "commissioning."),
        ("Cost", tbd + "Estimate to be provided by the originator."),
    ]


# ---------------------------------------------------------------------------
# The document
# ---------------------------------------------------------------------------
def _keep_rows_whole(table, header_rows: int = 0) -> None:
    """No row breaks across a page (a split row put a thumbnail and a
    border line at the top of the next page, under the running header),
    and header rows repeat on every page the table continues onto."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    for i, row in enumerate(table.rows):
        trPr = row._tr.get_or_add_trPr()
        for tag in ["w:cantSplit"] + (["w:tblHeader"] if i < header_rows
                                      else []):
            if trPr.find(qn(tag)) is None:
                trPr.append(OxmlElement(tag))


def _thumb(overlay_png: str | None, bbox) -> bytes | None:
    if not overlay_png or not Path(overlay_png).exists():
        return None
    return revdiff.thumbnail(overlay_png, bbox)


def make_moc_draft(change_list: dict, *, unit: str = "CDU-2",
                   originator: str | None = None, question: str = "",
                   classify_llm: Callable[[str], str] | None = None,
                   clause_search: Callable[[str, int], list[dict]] | None
                   = None, model: str | None = None,
                   extra_citations: Iterable[str] | None = None,
                   name_suffix: str = "") -> dict:
    """Write the DRAFT MOC request DOCX for a revdiff change list. Returns
    the same record shape as core.outputs (ok, path, filename, provenance...),
    and logs output.generated through outputs._finish.

    `originator` is the signed-in user's display name (the caller passes
    it); without it the form shows a highlighted "[Originator]"."""
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_COLOR_INDEX
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    from core import outputs

    if not change_list.get("ok"):
        raise ValueError("The drawing comparison was refused or failed; "
                         "there is no change list to draft an MOC from: "
                         + str(change_list.get("reason", "")))
    changes = change_list.get("changes", [])
    ra, rb = change_list.get("rev_a", {}), change_list.get("rev_b", {})
    dwg = ra.get("drawing_no") or rb.get("drawing_no") or ra.get("file", "")
    rev_a, rev_b = ra.get("revision") or "?", rb.get("revision") or "?"
    overlay = change_list.get("outputs", {}).get("overlay_png")

    category = classify_moc_category(change_list, llm=classify_llm)
    clauses = retrieve_clauses(change_list, search=clause_search)
    used_model = model if (category["method"] == "llm" or any(
        c["method"] == "retrieved" for c in clauses)) else None
    cites = [f"{ra.get('file')} (Rev {rev_a}, sha256 "
             f"{(ra.get('sha256') or '')[:16]})",
             f"{rb.get('file')} (Rev {rb.get('revision') or '?'}, sha256 "
             f"{(rb.get('sha256') or '')[:16]})"]
    cites += [c["reference"] for c in clauses if c["method"] == "retrieved"]
    cites += list(extra_citations or [])
    prov = outputs.provenance(
        question or f"Draft an MOC request for {dwg} Rev {rev_a} -> "
                    f"Rev {rev_b}", cites, used_model or DETERMINISTIC_MODEL)

    blue = RGBColor(*outputs.MRPL_BLUE)
    red = RGBColor(0xB0, 0x1E, 0x1E)
    grey = RGBColor(*outputs.GREY)

    doc = Document()
    for s in doc.sections:
        # A clear gap between the running header and the body, so nothing
        # from the body (a continued table's top border) can cross it.
        s.header_distance = Inches(0.4)
        s.top_margin = Inches(1.0)
        s.bottom_margin = Inches(0.8)
        s.left_margin = s.right_margin = Inches(0.85)
        hp = s.header.paragraphs[0]
        hp.paragraph_format.space_after = Pt(6)
        hr = hp.add_run(f"DRAFT - NOT APPROVED  |  MOC request from drawing "
                        f"revision {dwg} Rev {rev_a} -> Rev {rev_b}")
        hr.font.size = Pt(8)
        hr.font.bold = True
        hr.font.strike = False
        hr.font.color.rgb = red
        # The header's own rule sits BELOW the text.
        pPr = hp._p.get_or_add_pPr()
        bdr = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        bottom.set(qn("w:val"), "single")
        bottom.set(qn("w:sz"), "6")
        bottom.set(qn("w:space"), "4")
        bottom.set(qn("w:color"), "B01E1E")
        bdr.append(bottom)
        pPr.append(bdr)
    base = doc.styles["Normal"]
    base.font.name = "Calibri"
    base.font.size = Pt(10)
    base.paragraph_format.space_after = Pt(4)

    def shade(cell, hex_fill):
        tcPr = cell._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), hex_fill)
        tcPr.append(shd)

    def placeholder(par, who, what):
        r = par.add_run(PLACEHOLDER.format(who=who, what=what))
        r.font.highlight_color = WD_COLOR_INDEX.YELLOW
        r.font.italic = True
        return r

    def heading(text):
        h = doc.add_heading(text, level=2)
        for r in h.runs:
            r.font.color.rgb = blue
        return h

    def table(headers, rows, widths=None, size=9):
        t = doc.add_table(rows=1, cols=len(headers))
        t.style = "Table Grid"
        t.alignment = WD_TABLE_ALIGNMENT.CENTER
        for i, h in enumerate(headers):
            c = t.rows[0].cells[i]
            run = c.paragraphs[0].add_run(h)
            run.font.bold = True
            run.font.size = Pt(size)
            shade(c, "DCE4EC")
        for row in rows:
            cells = t.add_row().cells
            for i, v in enumerate(row):
                run = cells[i].paragraphs[0].add_run(str(v))
                run.font.size = Pt(size)
        if widths:
            for row in t.rows:
                for i, w in enumerate(widths):
                    row.cells[i].width = Inches(w)
        _keep_rows_whole(t, header_rows=1)
        return t

    # Banner.
    bt = doc.add_table(rows=1, cols=1)
    bt.style = "Table Grid"
    bc = bt.rows[0].cells[0]
    shade(bc, "FBE3E3")
    br = bc.paragraphs[0].add_run(DRAFT_BANNER)
    br.font.bold = True
    br.font.size = Pt(9.5)
    br.font.color.rgb = red

    p = doc.add_paragraph()
    r = p.add_run("MANAGEMENT OF CHANGE REQUEST (DRAFT)")
    r.font.size = Pt(16)
    r.font.bold = True
    r.font.color.rgb = blue
    p = doc.add_paragraph()
    r = p.add_run(f"MOC number to be assigned  |  Drawing revision {dwg} "
                  f"Rev {rev_a} -> Rev {rev_b}")
    r.font.size = Pt(11)
    r.font.color.rgb = grey

    # Header table, as on the site form.
    all_tags = sorted({t for ch in changes for t in _change_tags(ch)})
    info = doc.add_table(rows=5, cols=4)
    info.style = "Table Grid"
    fields = [
        ("MOC Number", "TBA on registration", "Date raised",
         date.today().isoformat()),
        ("Change type", category["category"], "Risk rank",
         "To be assessed"),
        ("Unit", unit, "Equipment / tags", ", ".join(all_tags) or "-"),
        ("Originator", originator or ORIGINATOR_PLACEHOLDER,
         "Current status",
         "DRAFT - not submitted"),
        ("Target completion", "TBA", "Arising from",
         f"Drawing revision {dwg} Rev {rev_a} -> Rev {rev_b}"),
    ]
    for row, vals in zip(info.rows, fields):
        for i, v in enumerate(vals):
            run = row.cells[i].paragraphs[0].add_run(v)
            run.font.size = Pt(9)
            if i % 2 == 0:
                run.font.bold = True
                shade(row.cells[i], "EEF2F6")
    p = doc.add_paragraph()
    r = p.add_run(f"Change type: {category['rationale']}")
    r.font.size = Pt(8)
    r.font.italic = True
    r.font.color.rgb = grey

    # 1. Reason for change.
    heading("1. Reason for change")
    placeholder(doc.add_paragraph(), "ORIGINATOR",
                "why this change is being made; reference the incident, "
                "CAPA, HAZOP action or project that raised it")

    # 2. Summary of drawing changes.
    heading("2. Summary of drawing changes")
    doc.add_paragraph(
        f"{len(changes)} change(s) found by comparing {ra.get('file')} "
        f"(Rev {rev_a}) with {rb.get('file')} (Rev {rev_b}). Alignment: "
        f"{change_list.get('alignment', {}).get('method', '?')}, "
        f"{change_list.get('alignment', {}).get('quality', '?')}. Numbers "
        "match the callouts on the redline in Annex A.")
    t = doc.add_table(rows=1, cols=5)
    t.style = "Table Grid"
    for i, h in enumerate(["No.", "Redline", "Change", "Type", "Tags"]):
        c = t.rows[0].cells[i]
        run = c.paragraphs[0].add_run(h)
        run.font.bold = True
        run.font.size = Pt(9)
        shade(c, "DCE4EC")
    for ch in changes:
        cells = t.add_row().cells
        cells[0].paragraphs[0].add_run(str(ch["id"])).font.size = Pt(9)
        png = _thumb(overlay, ch.get("overlay_bbox_px") or ch["bbox_px"])
        if png:
            cells[1].paragraphs[0].add_run().add_picture(
                io.BytesIO(png), width=Inches(2.0))
        else:
            cells[1].paragraphs[0].add_run("(no redline)").font.size = Pt(8)
        cells[2].paragraphs[0].add_run(ch["summary"]).font.size = Pt(9)
        cells[3].paragraphs[0].add_run(ch["type"]).font.size = Pt(9)
        tags = _change_tags(ch)
        ctx = ch.get("context_tags") or []
        txt = ", ".join(tags) or "-"
        if ctx:
            txt += "\n(near " + ", ".join(ctx) + ")"
        cells[4].paragraphs[0].add_run(txt).font.size = Pt(9)
    for row in t.rows:
        for i, w in enumerate([0.4, 2.2, 2.3, 0.8, 1.3]):
            row.cells[i].width = Inches(w)
    _keep_rows_whole(t, header_rows=1)
    for w in change_list.get("warnings", []):
        wp = doc.add_paragraph()
        wr = wp.add_run("Comparison warning: " + w)
        wr.font.color.rgb = red
        wr.font.size = Pt(9)

    # 3. Existing / proposed arrangement.
    heading("3. Existing and proposed arrangement")
    p = doc.add_paragraph()
    p.add_run("Existing: ").bold = True
    p.add_run(f"as shown on {dwg} Rev {rev_a} ({ra.get('file')}).")
    p = doc.add_paragraph()
    p.add_run("Proposed: ").bold = True
    p.add_run(f"as shown on {dwg} Rev {rev_b} ({rb.get('file')}):")
    for ch in changes:
        doc.add_paragraph(f"{ch['id']}. {ch['summary']}", style="List Bullet")
    placeholder(doc.add_paragraph(), "ORIGINATOR",
                "technical justification for the proposed arrangement")

    # 4. Affected tags.
    heading("4. Affected tags")
    rows = []
    for ch in changes:
        for tg in ch.get("tags_added", []):
            rows.append((tg, "Added", "-", tg, ch["id"]))
        for tg in ch.get("tags_removed", []):
            rows.append((tg, "Removed", tg, "-", ch["id"]))
        for old, new in ch.get("renamed", []):
            rows.append((f"{old} -> {new}", "Renamed", old, new, ch["id"]))
    if rows:
        table(["Tag", "Change", f"Rev {rev_a}", f"Rev {rev_b}", "Change no."],
              rows, [1.8, 0.9, 1.4, 1.4, 0.9])
    else:
        doc.add_paragraph("No tag text changed; the changes are linework "
                          "only (see section 2).")

    # 5. Impact assessment.
    heading("5. Impact assessment")
    table(["Discipline", "Impact"], impact_prompts(change_list), [1.5, 5.4])

    # 6. HAZOP screening prompts.
    heading("6. HAZOP screening prompts")
    doc.add_paragraph("Guideword prompts generated per change from templates. "
                      "The HAZOP team records causes, consequences and "
                      "safeguards; a prompt that does not apply is marked "
                      "N/A with a reason.")
    for ch in changes:
        sp = doc.add_paragraph()
        sr = sp.add_run(f"Change {ch['id']}: {ch['summary']}")
        sr.bold = True
        sr.font.size = Pt(9.5)
        table(["Guideword", "Prompt", "Causes / consequences / safeguards"],
              [(g, q, "") for g, q in hazop_prompts(ch)], [0.9, 3.6, 2.4],
              size=8.5)

    # 7. Documents to update.
    heading("7. Documents to update")
    table(["No.", "Document", "Why", "Status", "Responsible"],
          [(i, d["document"], d["why"], d["status"], "")
           for i, d in enumerate(documents_to_update(change_list), 1)],
          [0.4, 1.7, 3.0, 0.8, 1.0])

    # 8. Required reviews.
    heading("8. Required reviews")
    table(["Discipline", "Why", "Reviewer", "Outcome"],
          [(r_["discipline"], r_["why"], "", "")
           for r_ in required_reviews(change_list)], [1.7, 3.0, 1.2, 1.0])

    # 9. References.
    heading("9. Applicable clauses and references")
    retrieved = any(c["method"] == "retrieved" for c in clauses)
    doc.add_paragraph(
        "Passages retrieved from the document corpus; verify each against "
        "the source." if retrieved else
        "Generic checklist by element type (no corpus retrieval was run). "
        "The reviewer identifies the governing clauses.")
    table(["For", "Reference", "Excerpt", "Method"],
          [(c["for"], c["reference"], c["excerpt"], c["method"])
           for c in clauses] or [("-", "-", "", "")],
          [1.1, 2.6, 2.3, 1.0], size=8.5)

    # 10. Approval route.
    heading("10. Approval route")
    table(["Stage", "Name", "Signature", "Date", "Status"],
          [("Prepared by (Originator)", originator or ORIGINATOR_PLACEHOLDER,
            "", "", "Pending"),
           ("Reviewed by - Process", "", "", "", "Pending"),
           ("Reviewed by - Safety (HAZOP screening)", "", "", "", "Pending"),
           ("Approved by", "", "", "", "Pending")],
          [2.2, 1.4, 1.2, 0.9, 0.9])
    doc.add_paragraph("This change shall not be executed until all approval "
                      "stages above show Signed and every placeholder in "
                      "this draft has been completed or removed.")

    # Annex A: the full redline.
    if overlay and Path(overlay).exists():
        doc.add_page_break()
        heading("Annex A - Redlined overlay")
        doc.add_picture(overlay, width=Inches(6.8))
        cap = doc.add_paragraph("Green: added in the new revision. Red: "
                                "removed from the old revision. Orange: "
                                "modified. Numbers match section 2.")
        cap.runs[0].font.size = Pt(8)
        cap.runs[0].font.color.rgb = grey

    # Provenance.
    hp = doc.add_paragraph()
    hr = hp.add_run("PROVENANCE AND CHAIN OF CUSTODY")
    hr.font.size = Pt(11)
    hr.font.bold = True
    hr.font.color.rgb = RGBColor(*outputs.MRPL_ACCENT)
    hp.paragraph_format.space_before = Pt(14)
    al = change_list.get("alignment", {})
    prov_rows = [(k, v) if k != "Model" or used_model else
                 (k, DETERMINISTIC_MODEL)
                 for k, v in outputs._prov_lines(prov)] + [
        ("Rev A", f"{ra.get('file')}  sha256 {ra.get('sha256')}"),
        ("Rev B", f"{rb.get('file')}  sha256 {rb.get('sha256')}"),
        ("Comparison", f"{change_list.get('schema')}  alignment "
                       f"{al.get('method')} ({al.get('quality')}, "
                       f"{al.get('ink_overlap')} linework agreement)"),
        ("Change type decided by", category["method"]),
        ("References from", "retrieval" if retrieved else "checklist"),
    ]
    table(["Item", "Value"], prov_rows, [1.5, 5.4], size=8)
    fp = doc.add_paragraph()
    fr = fp.add_run(change_list.get("notice", "") + " " + config.OUTPUT_FOOTER)
    fr.font.size = Pt(7.5)
    fr.font.italic = True
    fr.font.color.rgb = grey

    title = f"MOC DRAFT {dwg} Rev {rev_a}-{rev_b}"
    # Every table keeps its rows whole (the banner and the header table
    # included); any "[Originator]" cell is highlighted as a placeholder.
    for tb_ in doc.tables:
        _keep_rows_whole(tb_)
        for row in tb_.rows:
            for cell in row.cells:
                for par in cell.paragraphs:
                    for run in par.runs:
                        if run.text == ORIGINATOR_PLACEHOLDER:
                            run.font.highlight_color = WD_COLOR_INDEX.YELLOW
                            run.font.italic = True

    path = outputs._outpath("moc_draft",
                            f"{dwg}_Rev{rev_a}-{rev_b}{name_suffix}", "docx")
    doc.save(str(path))
    return outputs._finish(path, "docx", title, prov, moc={
        "draft": True, "drawing_no": dwg, "revisions": [rev_a, rev_b],
        "changes": len(changes), "category": category,
        "references_method": "retrieved" if retrieved else "checklist"})
