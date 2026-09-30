"""DRAFT MOC request from a drawing revision diff (core/moc_draft.py)."""

import json
import sys

import pytest

from conftest import ROOT

sys.path.insert(0, str(ROOT / "scripts"))

import config  # noqa: E402
import make_pid_revisions as mk  # noqa: E402
from core import moc_draft, revdiff  # noqa: E402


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
    rec = moc_draft.make_moc_draft(change_list, originator="S. Pai")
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
