"""Pass 5, item 4: a rebuild from the UI reads scanned pages, images and
drawings with core/vision.py (OCR + tiled vision transcription), the same
pipeline the scorecard and live check use. Only what the vision reading adds
beyond the OCR text is indexed. No model is called here: the vision step is
faked, and the tiling itself is covered in test_live_fixes."""

import pytest

import config
from conftest import REPO_DOCUMENTS, button, sign_in
from core import extract, kb, vision

SCAN = REPO_DOCUMENTS / "SHL-2026-08-27_Shift_Handover_SCANNED.pdf"
DRAWING = REPO_DOCUMENTS / "PID-CDU2-003_Column_Bottoms_Schematic.png"
NATIVE = next(p for p in REPO_DOCUMENTS.glob("SOP-CDU2-014*.pdf"))
# A line OCR never read, and one it already has (as granite misreads it).
NOVEL = "Strainer ST-2199 bypass valve locked open"
KNOWN = "P-2104B vibration checked with handheld: 9.4 mm/s DE horizontal"


@pytest.fixture
def fake_vision(monkeypatch):
    """vision.transcribe as the routed model would answer, recording the
    images it was given."""
    seen = []

    def transcribe(img, *, model=None, actor="vision"):
        seen.append({"size": img.size, "actor": actor})
        return {"ok": True, "text": NOVEL + "\n" + KNOWN,
                "model": "granite3.2-vision:2b", "route": None,
                "error": None, "elapsed_s": 0.1}

    monkeypatch.setattr(vision, "transcribe", transcribe)
    return seen


def _vision_blocks(res):
    return [b for b in res["blocks"] if b["kind"] == "vision"]


def test_scanned_page_is_read_by_the_vision_pipeline(fake_vision):
    res = extract.extract(SCAN, allow_vision=True)
    [vb] = _vision_blocks(res)
    assert vb["page"] == 1 and NOVEL in vb["text"]
    assert "Vision transcription of" in vb["text"] and \
        "granite3.2-vision:2b" in vb["text"] and "trust the OCR" in vb["text"]
    assert "vision" in res["extraction_paths"]
    assert "vision" in res["page_report"][0]["path"]
    assert fake_vision[0]["actor"] == "kb"
    if extract.tesseract_available():             # OCR is kept alongside
        assert any(b["kind"] == "ocr" for b in res["blocks"])
        assert res["page_report"][0]["path"] == "ocr+vision"
        assert KNOWN not in vb["text"]            # OCR already had it


def test_drawing_image_is_read_by_the_vision_pipeline(fake_vision):
    res = extract.extract(DRAWING, allow_vision=True)
    [vb] = _vision_blocks(res)
    assert "PID-CDU2-003_Column_Bottoms_Schematic.png" in vb["text"]
    assert NOVEL in vb["text"]
    assert "vision" in res["extraction_paths"] and res["ok"]


def test_native_text_pages_never_call_vision(fake_vision):
    res = extract.extract(NATIVE, allow_vision=True)
    assert res["ok"] and not _vision_blocks(res) and fake_vision == []


def test_vision_off_or_unavailable_keeps_ocr_and_says_why(monkeypatch):
    calls = []
    monkeypatch.setattr(vision, "transcribe", lambda img, **k: calls.append(1)
                        or {"ok": False, "text": "", "model": None,
                            "route": None, "elapsed_s": 0.0,
                            "error": "No installed model can do Vision"})
    res = extract.extract(SCAN, allow_vision=False)
    assert calls == [] and not _vision_blocks(res)
    res = extract.extract(SCAN, allow_vision=True)
    assert calls and not _vision_blocks(res)
    assert any("vision reading skipped" in n and "Vision" in n
               for n in res["notes"])


def test_index_contains_the_vision_reading(isolated_kb, fake_vision):
    rep = kb.build_index([SCAN, DRAWING], embed=False, allow_vision=True)
    assert not rep["failed"]
    text = " ".join(c["text"] for c in kb._CHUNKS)
    assert "Vision transcription of" in text and NOVEL in text
    assert any("vision" in d["extraction_paths"] for d in rep["per_document"])


def test_ui_rebuild_uses_the_vision_pipeline(app, monkeypatch, tmp_path):
    from core import answercache
    monkeypatch.setattr(answercache, "_FILE", tmp_path / "cache.json")
    calls = []
    monkeypatch.setattr(kb, "build_index", lambda **kw: calls.append(kw) or
                        {"chunks": 3, "documents": 2, "elapsed_s": 0.1,
                         "failed": []})
    monkeypatch.setattr(config, "INDEX_WITH_VISION", True)
    sign_in(app)
    button(app, "Corpus").click().run()
    button(app, "Rebuild index").click().run()
    assert not app.exception
    assert calls and calls[0]["allow_vision"] is True
    assert any("Indexed 3 passages" in s.value for s in app.success)


def test_demo_reset_uses_the_same_reading():
    src = (REPO_DOCUMENTS.parent.parent / "scripts" / "demo_reset.py") \
        .read_text(encoding="utf-8")
    assert "allow_vision=vision_on" in src and "INDEX_WITH_VISION" in src


# --- what the vision reading may add (found on the pass-5 live run) -----------
def test_refusal_tiles_are_dropped(monkeypatch):
    from PIL import Image
    from core import llm
    replies = iter([
        "To proceed with your request, I need an image to analyze and "
        "provide a description of its contents. Please upload the image.",
        "To provide a detailed description of the diagram, I would need to "
        "see it first. Please upload the image or provide a link.",
        "E-2107 RCO/crude exchanger\nPSV-2141 set 24 kg/cm2g",
        "unanswerable"])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: {
        "content": next(replies)})
    v = vision.transcribe(Image.new("RGB", (800, 500)), model="m")
    assert v["ok"]
    assert v["text"] == "E-2107 RCO/crude exchanger\nPSV-2141 set 24 kg/cm2g"
    assert vision.is_refusal("The simplified flow schematic for a column "
                             "bottoms circuit is depicted below:")


def test_only_lines_ocr_did_not_read_are_indexed():
    ocr = ("P-2104B - oil mist / Weeping seen at seal area. Wiped and "
           "cleaned. Plan 52 pot level LOW, approx 20%. Topped up manually "
           "with 2 litre.\nAdvised by rotating eqpt engineer to continue "
           "monitoring and keep P-2104A ready for hot standby changeover. No "
           "work order raised in this shift.")
    granite = "\n".join([
        "23:40 P-2104B oil mist/weeping seen at seal area. Wiped and "
        "cleaned. Plan S2 pot level LOW, approx 20%. Topped",
        "advised by rotating enginesto continue monitoring and keep "
        "P-2104A ready for hot standby changeover. He",
        "D. Pratt",
        NOVEL,
        NOVEL,
    ])
    assert vision.novel_lines(granite, ocr) == NOVEL
    # With no OCR text, every real (non-refusal, non-repeat) line stays.
    assert vision.novel_lines(
        "E-2107 exchanger\nE-2107 exchanger\nPlease upload the image", "") \
        == "E-2107 exchanger"


def test_a_reading_that_adds_nothing_is_not_indexed(monkeypatch):
    monkeypatch.setattr(vision, "transcribe", lambda img, **k: {
        "ok": True, "text": KNOWN, "model": "m", "route": None,
        "error": None, "elapsed_s": 0.1})
    res = extract.extract(SCAN, allow_vision=True)
    if extract.tesseract_available():
        assert not _vision_blocks(res)
        assert any("added nothing beyond the OCR text" in n
                   for n in res["notes"])
