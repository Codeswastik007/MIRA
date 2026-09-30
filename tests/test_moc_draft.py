"""DRAFT MOC request from a drawing revision diff (core/moc_draft.py)."""

import json
import re
import sys

import pytest

from conftest import REPO_DOCUMENTS, ROOT

sys.path.insert(0, str(ROOT / "scripts"))

import config  # noqa: E402
import make_pid_revisions as mk  # noqa: E402
from core import moc_draft, revdiff  # noqa: E402
from docx.oxml.ns import qn  # noqa: E402


@pytest.fixture(scope="module")
def change_list(tmp_path_factory):
    d = tmp_path_factory.mktemp("moc")
    s = mk.build(d / "drawings")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "AUDIT_FILE", d / "audit.jsonl")
        res = revdiff.compare(s["rev_a_pdf"], s["rev_b_pdf"],
                              out_dir=d / "out")
    assert res["ok"], res.get("reason")
    return res


@pytest.fixture(autouse=True)
def _generated(tmp_path, monkeypatch, audit_file):
    monkeypatch.setattr(config, "GENERATED", tmp_path)


def _text(path):
    """All paragraph and table text of a DOCX, headers included."""
    from docx import Document
    doc = Document(path)
    parts = [p.text for p in doc.paragraphs]
    for t in doc.tables:
        for row in t.rows:
            parts += [c.text for c in row.cells]
    parts += [p.text for s in doc.sections for p in s.header.paragraphs]
    return doc, "\n".join(parts)


@pytest.fixture
def draft(change_list):
    rec = moc_draft.make_moc_draft(change_list)
    doc, text = _text(rec["path"])
    return rec, doc, text


def test_docx_opens_and_is_marked_draft(draft):
    rec, doc, text = draft
    assert rec["ok"] and rec["filename"].endswith(".docx")
    assert "DRAFT FOR HUMAN REVIEW - NOT AN APPROVED MOC" in text
    assert all("DRAFT - NOT APPROVED" in s.header.paragraphs[0].text
               for s in doc.sections)
    assert "MOC-2026" not in text             # no real MOC number invented


def test_contains_every_change_and_tag(draft, change_list):
    _, doc, text = draft
    assert len(change_list["changes"]) == 4
    for ch in change_list["changes"]:
        assert ch["summary"] in text
        for tag in ch["tags_added"] + ch["tags_removed"]:
            assert tag in text
        for old, new in ch["renamed"]:
            assert f"{old} -> {new}" in text
    # One redline thumbnail per change, plus the full overlay in Annex A.
    assert len(doc.inline_shapes) == len(change_list["changes"]) + 1


def test_follows_the_site_moc_form(draft):
    _, _, text = draft
    for section in ["1. Reason for change", "2. Summary of drawing changes",
                    "4. Affected tags", "5. Impact assessment",
                    "6. HAZOP screening prompts", "7. Documents to update",
                    "8. Required reviews", "10. Approval route",
                    "PROVENANCE AND CHAIN OF CUSTODY"]:
        assert section in text, section
    for field in ["MOC Number", "Change type", "Risk rank", "Originator",
                  "Current status", "Arising from"]:
        assert field in text
    assert "[TO BE COMPLETED BY ORIGINATOR:" in text     # reason placeholder


def test_hazop_guidewords_for_every_change(draft, change_list):
    _, doc, _ = draft
    hazop = [t for t in doc.tables
             if t.rows[0].cells[0].text == "Guideword"]
    assert len(hazop) == len(change_list["changes"])
    for t in hazop:
        assert [r.cells[0].text for r in t.rows[1:]] == \
            ["No", "More", "Less", "Reverse", "Other than"]
        assert all(r.cells[2].text == "" for r in t.rows[1:])  # team fills


def test_documents_reviews_and_signoff(draft):
    _, doc, text = draft
    for d in ["P&ID PID-CDU2-007", "Line list", "Operating procedure",
              "Alarm list", "PSV register and relief study"]:
        assert d in text, d
    for r in ["Process", "Safety (HAZOP screening)", "Mechanical / Piping",
              "Instrumentation / Control"]:
        assert r in text
    for stage in ["Prepared by", "Reviewed by", "Approved by"]:
        assert stage in text
    sign = next(t for t in doc.tables if t.rows[0].cells[0].text == "Stage")
    assert all(r.cells[2].text == "" and r.cells[4].text == "Pending"
               for r in sign.rows[1:])


def test_provenance_and_audit(draft, audit_file, change_list):
    rec, _, text = draft
    assert change_list["rev_a"]["sha256"] in text
    assert "none (deterministic drawing comparison and rules)" in text
    events = [json.loads(l) for l in audit_file.read_text(encoding="utf-8")
              .splitlines() if l.strip()]
    [e] = [e for e in events if e["event"] == "output.generated"]
    assert e["payload"]["filename"] == rec["filename"]
    assert rec["moc"]["draft"] is True


def test_refused_comparison_cannot_become_an_moc():
    with pytest.raises(ValueError, match="refused"):
        moc_draft.make_moc_draft({"ok": False, "refused": True,
                                  "reason": "Alignment is poor"})


# --- hooks: the LLM / retrieval parts fall back deterministically ---------------
def test_category_rules_without_model(change_list):
    c = moc_draft.classify_moc_category(change_list)
    assert c == {"category": "Permanent - Engineering / Hardware",
                 "method": "rules", "rationale": c["rationale"]}
    rename_only = {"changes": [{"type": "modified", "tags_added": [],
                                "tags_removed": [],
                                "renamed": [["FIC-2105", "FIC-2115"]]}]}
    assert moc_draft.classify_moc_category(rename_only)["category"] == \
        "Permanent - Documentation / Tag change"


def test_category_hook_accepts_only_a_listed_category(change_list):
    ok = moc_draft.classify_moc_category(
        change_list, llm=lambda p: "Permanent - Instrumentation / Control")
    assert ok["method"] == "llm"
    assert ok["category"] == "Permanent - Instrumentation / Control"
    for bad in (lambda p: "Probably a hardware change, I think",
                lambda p: " / ".join(moc_draft.MOC_CATEGORIES)):
        r = moc_draft.classify_moc_category(change_list, llm=bad)
        assert r["method"] == "rules" and "rejected" in r["rationale"]

    def boom(p):
        raise RuntimeError("model offline")
    r = moc_draft.classify_moc_category(change_list, llm=boom)
    assert r["method"] == "rules" and "model offline" in r["rationale"]


def test_temporary_is_not_accepted_unless_the_drawing_says_so(change_list):
    """Live run: llama3.2:3b called a drawing issued for construction
    'Temporary - Engineering / Hardware'."""
    seen = []
    r = moc_draft.classify_moc_category(
        change_list, llm=lambda p: seen.append(p) or
        "Temporary - Engineering / Hardware")
    assert r["method"] == "rules"
    assert r["category"] == "Permanent - Engineering / Hardware"
    assert "nothing on the drawing says temporary" in r["rationale"]
    assert "title-block status" in seen[0] and "Rev A -> Rev B" in seen[0]
    temp = {**change_list, "changes": [
        {**c, "summary": c["summary"] + " (temporary bypass)"}
        for c in change_list["changes"]]}
    r = moc_draft.classify_moc_category(
        temp, llm=lambda p: "Temporary - Engineering / Hardware")
    assert r == {**r, "method": "llm",
                 "category": "Temporary - Engineering / Hardware"}


def test_clause_hook_uses_cited_passages_only(change_list):
    hits = [{"citation": "ENG-STD-SUMM-119 p.2", "body": "Relief valves..."},
            {"citation": "", "body": "uncited passage"}]
    got = moc_draft.retrieve_clauses(change_list, search=lambda q, k: hits)
    assert [c["reference"] for c in got] == ["ENG-STD-SUMM-119 p.2"]
    assert got[0]["method"] == "retrieved"
    fallback = moc_draft.retrieve_clauses(change_list,
                                          search=lambda q, k: [])
    assert fallback and all(c["method"] == "checklist (not retrieved)"
                            for c in fallback)
    assert {c["for"] for c in fallback} == {"relief", "valve", "instrument",
                                            "line"}


def test_draft_with_hooks_records_the_model_and_citations(change_list):
    rec = moc_draft.make_moc_draft(
        change_list, classify_llm=lambda p: MOC_HW,
        clause_search=lambda q, k: [{"citation": "SOP-CDU2-014 p.3",
                                     "body": "Isolate the pump..."}],
        model="test-model")
    _, text = _text(rec["path"])
    assert "SOP-CDU2-014 p.3" in text and "retrieved" in text
    assert rec["provenance"]["model"] == "test-model"
    assert "SOP-CDU2-014 p.3" in rec["provenance"]["sources"]
    assert rec["moc"]["category"]["method"] == "llm"


MOC_HW = "Permanent - Engineering / Hardware"


@pytest.mark.parametrize("tag,cls", [
    ("PSV-2142", "relief"), ("HV-2131", "valve"), ("FIC-2115", "instrument"),
    ('2"-HC-1023-A1A', "line"), ("P-2102A", "pump"), ("V-2101", "vessel"),
    ("E-2103", "exchanger")])
def test_element_class(tag, cls):
    assert moc_draft.element_class(tag) == cls


# --- review fixes -------------------------------------------------------------
def _sample_moc_names():
    """Every person named in the corpus MOC (originator, reviewers,
    approvers, owners of actions)."""
    from docx import Document
    doc = Document(REPO_DOCUMENTS / "MOC-2026-0087_Seal_Upgrade_P-2104.docx")
    names = set()
    for t in doc.tables:
        for row in t.rows:
            for c in row.cells:
                names |= set(re.findall(r"\b[A-Z]\. [A-Z][A-Za-z']+", c.text))
    for p_ in doc.paragraphs:
        names |= set(re.findall(r"\b[A-Z]\. [A-Z][A-Za-z']+", p_.text))
    return names


def test_originator_defaults_to_highlighted_placeholder(draft):
    from docx.enum.text import WD_COLOR_INDEX
    _, doc, text = draft
    runs = [r for t in doc.tables for row in t.rows for c in row.cells
            for p_ in c.paragraphs for r in p_.runs
            if r.text == moc_draft.ORIGINATOR_PLACEHOLDER]
    assert len(runs) == 2              # header table + "Prepared by" row
    assert all(r.font.highlight_color == WD_COLOR_INDEX.YELLOW for r in runs)
    names = _sample_moc_names()
    assert {"S. Pai", "N. Bhat", "A. Fernandes"} <= names
    assert not [n for n in names if n in text]


def test_originator_comes_from_the_parameter(change_list):
    rec = moc_draft.make_moc_draft(change_list, originator="Test Engineer")
    doc, text = _text(rec["path"])
    assert text.count("Test Engineer") == 2
    assert moc_draft.ORIGINATOR_PLACEHOLDER not in text


def test_no_strike_formatting_anywhere(draft):
    """The running header ("DRAFT - NOT APPROVED") must never render struck
    through: no strike in any part, the header rule is a bottom border, and
    the body starts well below the header."""
    import zipfile
    from docx.shared import Inches
    rec, doc, _ = draft
    with zipfile.ZipFile(rec["path"]) as z:
        for name in z.namelist():
            if name.endswith(".xml"):
                xml = z.read(name).decode("utf-8")
                assert "<w:strike" not in xml.replace('<w:strike w:val="0"/>',
                                                      "") and \
                    "<w:dstrike" not in xml, name
    for sec in doc.sections:
        hp = sec.header.paragraphs[0]
        assert "DRAFT - NOT APPROVED" in hp.text
        assert all(not r.font.strike for r in hp.runs)
        assert hp._p.pPr.find(qn("w:pBdr")).find(qn("w:bottom")) is not None
        assert sec.top_margin - sec.header_distance >= Inches(0.5)


def test_table_rows_never_split_across_pages(draft):
    _, doc, _ = draft
    for t in doc.tables:
        for row in t.rows:
            assert row._tr.trPr.find(qn("w:cantSplit")) is not None
    summary = next(t for t in doc.tables if t.rows[0].cells[0].text == "No."
                   and t.rows[0].cells[1].text == "Redline")
    assert summary.rows[0]._tr.trPr.find(qn("w:tblHeader")) is not None


def _thumbnails(doc):
    """Images in the change summary table, in change order."""
    import io
    import numpy as np
    from PIL import Image
    summary = next(t for t in doc.tables if len(t.columns) > 1
                   and t.rows[0].cells[1].text == "Redline")
    out = []
    for row in summary.rows[1:]:
        blip = row.cells[1]._tc.xpath(".//a:blip")[0]
        part = doc.part.related_parts[blip.get(qn("r:embed"))]
        out.append(np.asarray(Image.open(io.BytesIO(part.blob))
                              .convert("RGB")))
    return out


def test_modified_thumbnail_shows_rev_b_not_both(draft, change_list):
    import numpy as np
    _, doc, _ = draft
    thumbs = _thumbnails(doc)
    assert len(thumbs) == len(change_list["changes"])

    def near(img, colour, tol=40):
        return int((np.abs(img.astype(int) - colour).sum(axis=2) < tol).sum())

    for ch, img in zip(change_list["changes"], thumbs):
        if ch["type"] == "modified":
            assert near(img, revdiff.COLOURS["removed"]) == 0
            assert near(img, revdiff.COLOURS["modified"]) > 50
            # Thumbnail is wide enough to carry the "was ..." label.
            assert img.shape[1] > img.shape[0]
