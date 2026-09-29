"""Item 1 regressions: binaries survive checkout, and failed files are loud."""

import json
import subprocess

import pytest

from conftest import REPO_DOCUMENTS, ROOT


def _attr_text(path: str) -> str:
    out = subprocess.run(["git", "check-attr", "text", "--", path], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout
    return out.rsplit(":", 1)[-1].strip()


@pytest.mark.parametrize("path", [
    "data/documents/INC-2026-0042_Seal_Failure_P-2104B.pdf",
    "data/documents/PID-CDU2-003_Column_Bottoms_Schematic.png",
    "data/documents/MOC-2026-0087_Seal_Upgrade_P-2104.docx",
    "data/documents/VIB-CDU2-2026_Vibration_Log.xlsx",
    "data/generated/x.pptx", "data/accounts.db", "data/index/vectors.npy",
    "photo.jpg",
])
def test_binaries_are_never_line_ending_converted(path):
    assert _attr_text(path) == "unset", path


@pytest.mark.parametrize("pdf", sorted(REPO_DOCUMENTS.glob("*.pdf")),
                         ids=lambda p: p.name)
def test_every_corpus_pdf_parses(pdf):
    import pdfplumber
    with pdfplumber.open(str(pdf)) as doc:
        assert len(doc.pages) >= 1


def test_incident_report_extracts_and_chunks():
    from core import chunker, extract, kb
    path = REPO_DOCUMENTS / "INC-2026-0042_Seal_Failure_P-2104B.pdf"
    res = extract.extract(path, allow_vision=False)
    assert res["ok"], res["notes"]
    text = "\n".join(b["text"] for b in res["blocks"])
    assert "P-2104B" in text
    manifest = json.loads((REPO_DOCUMENTS / "manifest.json")
                          .read_text(encoding="utf-8"))
    chunks = chunker.chunk_blocks(res["blocks"],
                                  kb._doc_meta_for(path, manifest))
    assert len(chunks) >= 10


@pytest.fixture
def isolated_kb(tmp_path, monkeypatch, audit_file):
    """Point kb's index files and in-memory state at a scratch location."""
    from core import kb
    for name, fname in (("CHUNKS_FILE", "chunks.json"),
                        ("VECTORS_FILE", "vectors.npy"),
                        ("META_FILE", "index_meta.json")):
        monkeypatch.setattr(kb, name, tmp_path / fname)
    for name in ("_CHUNKS", "_VECTORS", "_META", "_BM25", "_TAG_MAP",
                 "_LOADED"):
        monkeypatch.setattr(kb, name, getattr(kb, name))
    return kb


def test_rebuild_reports_and_audits_unparseable_files(tmp_path, isolated_kb,
                                                     audit_file):
    kb = isolated_kb
    good = tmp_path / "GOOD-001_notes.txt"
    good.write_text("Pump P-2104B vibration alert limit is 7.1 mm/s.",
                    encoding="utf-8")
    broken = tmp_path / "BROKEN-002_report.pdf"
    real = (REPO_DOCUMENTS / "SC-2026-11_Hot_Work_Restriction_CDU2.pdf")
    broken.write_bytes(real.read_bytes()[:900])        # truncated PDF

    rep = kb.build_index([good, broken], embed=False)

    assert [f["filename"] for f in rep["failed"]] == [broken.name]
    assert rep["failed"][0]["reason"]                  # says why
    assert rep["chunks"] >= 1                          # the good file is in
    assert [f["filename"] for f in kb.failed_documents()] == [broken.name]

    events = [json.loads(l) for l in audit_file.read_text().splitlines()]
    failures = [e for e in events if e["event"] == "kb.index_failed"]
    assert [e["payload"]["filename"] for e in failures] == [broken.name]
    indexed = next(e for e in events if e["event"] == "kb.indexed")
    assert indexed["payload"]["failed"] == [broken.name]


def test_failed_documents_derived_from_legacy_meta(isolated_kb):
    kb = isolated_kb
    kb._META = {"per_document": [
        {"filename": "a.pdf", "doc_id": "A", "ok": False, "chunks": 0,
         "notes": ["PdfminerException: Unexpected EOF"]},
        {"filename": "b.pdf", "doc_id": "B", "ok": True, "chunks": 4,
         "notes": []}]}
    kb._LOADED = True
    assert kb.failed_documents() == [{
        "filename": "a.pdf", "doc_id": "A",
        "reason": "PdfminerException: Unexpected EOF"}]
