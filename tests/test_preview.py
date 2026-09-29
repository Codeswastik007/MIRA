"""Item 2: the source viewer renders every file type the corpus holds, and
every "Open <DOC>" button in the chat works."""

import io

import pytest
from PIL import Image

from conftest import REPO_DOCUMENTS, button, sign_in
from core import extract, preview

HAS_OCR = extract.tesseract_available()


def _first_chunk(kb, doc_id):
    return next(c for c in kb._CHUNKS if c["doc_id"] == doc_id)


@pytest.mark.parametrize("doc_id", ["SOP-CDU2-014", "INC-2026-0042",
                                    "HAZOP-CDU2-2024", "ENG-STD-SUMM-119",
                                    "OPS-MR-2026-08", "SC-2026-11"])
def test_native_pdf_page_rendered_with_passage_boxed(repo_kb, doc_id):
    chunk = _first_chunk(repo_kb, doc_id)
    out = preview.render(chunk["citation"])
    assert out["ok"], out["error"]
    assert out["kind"] == "pdf" and out["doc_id"] == doc_id
    assert out["page"] == chunk["page_start"] and out["pages"] >= 1
    assert out["located"], out["method"]
    assert out["method"] == "text layer search"
    img = Image.open(io.BytesIO(out["image"]))
    assert img.format == "PNG" and img.width > 500


def test_highlight_is_actually_drawn(repo_kb):
    chunk = _first_chunk(repo_kb, "SOP-CDU2-014")
    boxed = Image.open(io.BytesIO(preview.render(chunk["citation"])["image"]))
    plain = Image.open(io.BytesIO(
        preview.render("SOP-CDU2-014 p.%d" % chunk["page_start"],
                       passage="zzzz no such passage zzzz")["image"]))
    assert boxed.size == plain.size
    import numpy as np
    b = np.asarray(boxed.convert("RGB")).astype(int)
    red = ((b[..., 0] > 180) & (b[..., 1] < 60) & (b[..., 2] < 60)).sum()
    assert red > 100                        # the red outline box
    assert not np.array_equal(b, np.asarray(plain.convert("RGB")))


def test_multi_page_citation_picks_page_containing_passage(repo_kb):
    chunk = next(c for c in repo_kb._CHUNKS
                 if c["page_end"] > c["page_start"])
    out = preview.render(chunk["citation"])
    assert out["ok"] and chunk["page_start"] <= out["page"] <= \
        chunk["page_end"]


def test_scanned_pdf_renders_page(repo_kb):
    out = preview.render("SHL-2026-08-27 p.1",
                         passage="P-2104B vibration checked with handheld: "
                                 "9.4 mm/s DE horizontal. Above alert.")
    assert out["ok"], out["error"]
    assert out["kind"] == "pdf" and out["page"] == 1
    if HAS_OCR:
        assert out["located"] and out["method"].startswith("OCR word boxes")
    else:
        assert not out["located"] and "scanned page" in out["method"]


def test_image_shown_as_is(repo_kb):
    path = REPO_DOCUMENTS / "PID-CDU2-003_Column_Bottoms_Schematic.png"
    out = preview.render("PID-CDU2-003 p.1")
    assert out["ok"] and out["kind"] == "image"
    assert out["image"] == path.read_bytes()


def test_docx_rendered_as_text_with_passage_marked(repo_kb):
    chunk = _first_chunk(repo_kb, "MOC-2026-0087")
    out = preview.render(chunk["citation"])
    assert out["ok"] and out["kind"] == "text" and out["located"]
    html = preview.text_html(out)
    assert '<mark id="cited">' in html
    assert "MOC-2026-0087" in out["text"]


def test_xlsx_sheet_citation_shows_that_sheet(repo_kb):
    out = preview.render("VIB-CDU2-2026, sheet 'Limits'")
    assert out["ok"] and out["kind"] == "text" and out["located"]
    assert "Worksheet 'Limits'" in out["text"]
    assert "Worksheet 'Vibration Log'" not in out["text"]


def test_text_upload_rendered_as_text(repo_kb, tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "UPLOADS", tmp_path)
    (tmp_path / "NOTE-001_shift_note.txt").write_text(
        "Line one.\nP-2104B seal flush checked at 02:00, pot level 60%.\n",
        encoding="utf-8")
    out = preview.render("NOTE-001 p.1", passage="P-2104B seal flush "
                                                 "checked at 02:00")
    assert out["kind"] == "text" and out["located"]
    assert "<script" not in preview.text_html(
        {**out, "text": "<script>x</script>", "spans": []})


def test_every_corpus_file_opens(repo_kb):
    for path in sorted(REPO_DOCUMENTS.iterdir()):
        if path.suffix == ".json":
            continue
        doc_id = path.name.split("_")[0]
        out = preview.render(f"{doc_id} p.1")
        assert out["ok"], (path.name, out["error"])


@pytest.mark.parametrize("citation", ["ZZZ-9999 p.1", "no document here", ""])
def test_unknown_citation_is_an_error_not_a_crash(repo_kb, citation):
    out = preview.render(citation)
    assert out["ok"] is False and out["error"]


def test_describe(repo_kb):
    d = preview.describe("SOP-CDU2-014")
    assert d["doc_type"] == "Standard Operating Procedure"
    assert d["filename"].endswith(".pdf") and d["chunks"] > 0


# --- every "Open <DOC>" button path through the real app ----------------------
OPEN_CASES = {
    "pdf": ("SOP-CDU2-014", None),
    "scanned pdf": ("SHL-2026-08-27", "SHL-2026-08-27 p.1"),
    "image": ("PID-CDU2-003", "PID-CDU2-003 p.1"),
    "docx": ("MOC-2026-0087", None),
    "xlsx": ("VIB-CDU2-2026", "VIB-CDU2-2026, sheet 'Vibration Log'"),
}


@pytest.mark.parametrize("kind", list(OPEN_CASES))
def test_open_button_renders_source(app, repo_kb, kind):
    from core import chatstore
    doc_id, citation = OPEN_CASES[kind]
    citation = citation or _first_chunk(repo_kb, doc_id)["citation"]
    sign_in(app)
    chatstore.init()
    chat = chatstore.create_chat("admin")
    chatstore.add_message(chat["id"], "user", "q")
    chatstore.add_message(chat["id"], "assistant", f"See [{citation}].",
                          {"citations": [citation], "model": "m"})
    app.session_state["active_chat"] = chat["id"]
    app.run()

    button(app, f"Open {doc_id}").click().run()

    assert not app.exception, app.exception
    assert not [w for w in app.warning if "render" in w.value.lower()]
    if kind in ("docx", "xlsx"):
        assert any('<mark id="cited">' in m.value for m in app.markdown)
    else:
        assert len(app.image) == 1
