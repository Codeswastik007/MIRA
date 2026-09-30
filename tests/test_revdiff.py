"""Drawing revision diff (core/revdiff.py) against a synthetic P&ID pair with
known changes (scripts/make_pid_revisions.py). No model is involved."""

import json
import sys
from pathlib import Path

import numpy as np
import pytest

from conftest import REPO_DOCUMENTS, ROOT

sys.path.insert(0, str(ROOT / "scripts"))

import config  # noqa: E402
import make_pid_revisions as mk  # noqa: E402
from core import extract, revdiff  # noqa: E402

needs_ocr = pytest.mark.skipif(not extract.tesseract_available(),
                               reason="Tesseract not installed")


def _events(path, name):
    if not path.exists():
        return []
    recs = [json.loads(l) for l in path.read_text(encoding="utf-8")
            .splitlines() if l.strip()]
    return [r for r in recs if r["event"] == name]


@pytest.fixture(scope="module")
def samples(tmp_path_factory):
    return mk.build(tmp_path_factory.mktemp("drawings"))


@pytest.fixture(scope="module")
def module_audit(tmp_path_factory):
    path = tmp_path_factory.mktemp("audit") / "audit_chain.jsonl"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "AUDIT_FILE", path)
        yield path


PAIRS = {
    # Vector PDFs: tags from the text layer.
    "pdf": ("rev_a_pdf", "rev_b_pdf"),
    # Rev B scanned: rotated 0.6 deg, offset, blurred, speckled JPEG; OCR.
    "scan": ("rev_a_png", "rev_b_scan"),
}


@pytest.fixture(scope="module")
def results(samples, module_audit, tmp_path_factory):
    out = tmp_path_factory.mktemp("revdiff_out")
    return {k: revdiff.compare(samples[a], samples[b], out_dir=out)
            for k, (a, b) in PAIRS.items()}


def _overlaps(a, b, pad=2.0):
    return not (a[2] + pad < b[0] or b[2] + pad < a[0]
                or a[3] + pad < b[1] or b[3] + pad < a[1])


def _match(res, truth):
    """Pair every ground-truth change with a detected change (one-to-one)."""
    found = {}
    free = list(res["changes"])
    for gt in truth["changes"]:
        hit = next((c for c in free if _overlaps(c["bbox_mm"], gt["bbox_mm"])),
                   None)
        assert hit is not None, f"missed: {gt['description']}"
        free.remove(hit)
        found[gt["key"]] = hit
    assert not free, f"unexpected extra changes: {free}"
    return found


# --- every known change is found and classified --------------------------------
@pytest.mark.parametrize("pair", PAIRS)
def test_detects_every_ground_truth_change(results, samples, pair):
    res = results[pair]
    assert res["ok"], res.get("reason")
    truth = samples["truth"]
    assert len(res["changes"]) == len(truth["changes"])
    found = _match(res, truth)
    for gt in truth["changes"]:
        assert found[gt["key"]]["type"] == gt["type"], gt["key"]


@pytest.mark.parametrize("pair", [
    "pdf", pytest.param("scan", marks=needs_ocr)])
def test_tags_per_change_match_ground_truth(results, samples, pair):
    found = _match(results[pair], samples["truth"])
    for gt in samples["truth"]["changes"]:
        ch = found[gt["key"]]
        assert ch["tags_added"] == gt["tags_added"], gt["key"]
        assert ch["tags_removed"] == gt["tags_removed"], gt["key"]
        assert ch["renamed"] == gt["renamed"], gt["key"]


@pytest.mark.parametrize("pair", [
    "pdf", pytest.param("scan", marks=needs_ocr)])
def test_whole_drawing_tag_diff(results, pair):
    td = results[pair]["tag_diff"]
    assert td["added"] == ["HV-2131", "PSV-2142"]
    assert td["removed"] == ['2"-HC-1023-A1A']
    assert td["renamed"] == [["FIC-2105", "FIC-2115"]]
    assert td["moved"] == []
    assert results[pair]["warnings"] == []


def test_text_layer_cross_check_agrees(results):
    check = results["pdf"]["tag_diff"]["text_layer_check"]
    assert check == {"only_in_a": ['2"-HC-1023-A1A', "FIC-2105"],
                     "only_in_b": ["FIC-2115", "HV-2131", "PSV-2142"]}
    assert results["pdf"]["rev_a"]["text_source"] == "pdf-text-layer"


def test_scan_is_aligned_and_read_by_ocr(results):
    res = results["scan"]
    al = res["alignment"]
    assert al["ok"] and al["quality"] == "good"
    assert abs(abs(al["rotation_deg"]) - 0.6) < 0.1
    assert res["rev_b"]["text_source"] == "ocr"


@pytest.mark.parametrize("pair", [
    "pdf", pytest.param("scan", marks=needs_ocr)])
def test_title_block_is_revision_metadata_not_a_change(results, samples,
                                                       pair):
    res = results[pair]
    tb = res["title_block"]
    assert tb["changed"] is True
    assert tb["rev_a"] == {"drawing_no": "PID-CDU2-007", "revision": "A",
                           "date": "2026-05-14",
                           "status": "ISSUED FOR CONSTRUCTION"}
    assert tb["rev_b"] == {"drawing_no": "PID-CDU2-007", "revision": "B",
                           "date": "2026-09-22",
                           "status": "REVISED - SEE MOC"}
    assert tb["legend"] == [
        "TITLE BLOCK  PID-CDU2-007", "REV A \u2192 B",
        "DATE 2026-05-14 \u2192 2026-09-22",
        "STATUS ISSUED FOR CONSTRUCTION \u2192 REVISED - SEE MOC"]
    title_top_mm = samples["truth"]["title_block_mm"][1]
    assert all(c["bbox_mm"][3] < title_top_mm for c in res["changes"])


def _overlay(res):
    from PIL import Image
    return np.asarray(Image.open(res["outputs"]["overlay_png"])
                      .convert("RGB"))


def _has(pixels, colour):
    return bool((pixels.reshape(-1, 3) == colour).all(axis=1).any())


@pytest.mark.parametrize("pair", PAIRS)
def test_overlay_masks_the_title_block(results, pair):
    """Old and new title-block text are never drawn on top of each other:
    the block is blank inside a blue outline, and the values are in the
    legend box instead."""
    res = results[pair]
    img = _overlay(res)
    x0, y0, x1, y1 = res["title_block"]["bbox_px"]
    inner = img[y0 + 12:y1 - 12, x0 + 12:x1 - 12]
    for colour in ("added", "removed", "modified"):
        assert not _has(inner, revdiff.COLOURS[colour]), colour
    # No drawing ink left inside (only the blue "masked" note).
    grey = (175, 180, 188)
    assert not _has(inner, grey)
    edge = img[y0:y0 + 12, x0:x1]
    assert _has(edge, revdiff.COLOURS["title_block"])


@pytest.mark.parametrize("pair", [
    "pdf", pytest.param("scan", marks=needs_ocr)])
def test_modified_tag_shows_rev_b_with_was_label(results, pair):
    """A renamed tag is drawn as Rev B only (no red old digits under the
    new ones), labelled with what it was."""
    res = results[pair]
    img = _overlay(res)
    [ch] = [c for c in res["changes"] if c["type"] == "modified"]
    assert ch["overlay_label"] == "was FIC-2105"
    x0, y0, x1, y1 = ch["overlay_bbox_px"]
    region = img[y0:y1, x0:x1]
    assert not _has(region, revdiff.COLOURS["removed"])
    assert _has(region, revdiff.COLOURS["modified"])
    # The label sits beside the change box, inside the thumbnail extent.
    bx0, by0, bx1, by1 = ch["bbox_px"]
    assert x1 > bx1 + 100
    others = [c for c in res["changes"] if c["type"] != "modified"]
    assert all(c["overlay_label"] is None for c in others)


def test_summaries_name_the_items(results):
    summaries = {c["summary"] for c in results["pdf"]["changes"]}
    assert summaries == {"Added relief device PSV-2142",
                         "Added valve HV-2131",
                         "Instrument FIC-2105 renamed FIC-2115",
                         'Removed line 2"-HC-1023-A1A'}


# --- outputs and audit ------------------------------------------------------------
def test_writes_json_and_redlined_overlay(results):
    from PIL import Image
    res = results["pdf"]
    out = res["outputs"]
    assert json.loads(open(out["json"], encoding="utf-8").read())["changes"] \
        == res["changes"]
    assert all(Path(v).exists() for v in out.values())
    with open(out["overlay_pdf"], "rb") as fh:
        assert fh.read(5) == b"%PDF-"
    img = np.asarray(Image.open(out["overlay_png"]).convert("RGB"))
    for ch in res["changes"]:
        x0, y0, x1, y1 = ch["bbox_px"]
        roi = img[y0:y1, x0:x1].reshape(-1, 3)
        colour = revdiff.COLOURS[ch["type"]]
        assert (roi == colour).all(axis=1).any(), ch["summary"]


def test_comparison_is_audited(results, module_audit):
    [e] = [e for e in _events(module_audit, "revdiff.compare")
           if e["payload"]["rev_b"].endswith(".pdf")]
    p = e["payload"]
    assert p["changes"] == 4 and p["drawing_no"] == "PID-CDU2-007"
    assert p["revisions"] == ["A", "B"]
    assert len(p["sha256_a"]) == 64


# --- refusals -------------------------------------------------------------------
@pytest.mark.parametrize("other", ["unrelated_pdf", "unrelated_png"])
def test_refuses_unrelated_drawing_on_same_template(samples, other, tmp_path,
                                                    audit_file):
    out = tmp_path / "out"
    res = revdiff.compare(samples["rev_a_pdf"], samples[other], out_dir=out)
    assert res["ok"] is False and res["refused"] is True
    assert "not look like two revisions" in res["reason"]
    assert res["alignment"]["quality"] == "poor"
    assert res["alignment"]["ink_overlap"] < revdiff.REVDIFF_MIN_INK_OVERLAP
    assert not out.exists() or not list(out.iterdir()),         "no change list or overlay written"
    [e] = _events(audit_file, "revdiff.refused")
    assert e["payload"]["rev_b"] == Path(samples[other]).name


def test_refuses_a_different_sheet_entirely(samples, tmp_path, audit_file):
    res = revdiff.compare(
        samples["rev_a_png"],
        REPO_DOCUMENTS / "PID-CDU2-003_Column_Bottoms_Schematic.png",
        out_dir=tmp_path)
    assert res["ok"] is False and res["refused"] is True
    assert res["alignment"]["ok"] is False


def test_refuses_different_drawing_numbers(samples, tmp_path, audit_file,
                                           monkeypatch):
    numbers = iter(["PID-CDU2-007", "PID-CDU2-099"])
    monkeypatch.setattr(revdiff, "read_title_block",
                        lambda text: {"drawing_no": next(numbers),
                                      "revision": "A"})
    res = revdiff.compare(samples["rev_a_pdf"], samples["rev_b_pdf"],
                          out_dir=tmp_path)
    assert res["refused"] and "Different drawing numbers" in res["reason"]


def test_identical_revisions_have_no_changes(samples, tmp_path, audit_file):
    res = revdiff.compare(samples["rev_a_pdf"], samples["rev_a_pdf"],
                          out_dir=tmp_path)
    assert res["ok"] and res["changes"] == []
    assert res["title_block"]["changed"] is False


def test_missing_file_is_refused(tmp_path, audit_file):
    res = revdiff.compare(tmp_path / "nope.pdf", tmp_path / "nope2.pdf",
                          out_dir=tmp_path)
    assert res["refused"] and "not found" in res["reason"]


# --- tag parsing -------------------------------------------------------------------
@pytest.mark.parametrize("text,tags", [
    ("FIC-101 and PSV-1203 on P-2104B", ["FIC-101", "P-2104B", "PSV-1203"]),
    ('line 6"-HC-1023-A1A to drain', ['6"-HC-1023-A1A']),
    ("line 6”-HC-1023-A1A", ['6"-HC-1023-A1A']),       # curly inch mark (OCR)
    ("line 6''-HC-1023-A1A", ['6"-HC-1023-A1A']),
    ("FIC-1O5 read by OCR", ["FIC-105"]),              # letter O for zero
    ("MOC-2026-0087 on PID-CDU2-007", []),             # document ids, not tags
])
def test_tags_in_text(text, tags):
    assert revdiff.tags_in_text(text) == tags


def test_balloon_tags_pair_letters_over_number():
    W = revdiff.Word
    words = [W("FIC", (100, 100, 140, 120)), W("2105", (95, 128, 145, 148)),
             W("TO", (300, 100, 320, 120)), W("FLARE", (325, 100, 380, 120)),
             W("LIC", (500, 100, 540, 120)), W("2101", (495, 400, 545, 420))]
    tags = {t.tag for t in revdiff.tags_from_words(words)}
    assert tags == {"FIC-2105"}           # LIC's number is far below


def test_merge_boxes():
    boxes = [(0, 0, 10, 10), (15, 0, 25, 10), (200, 200, 210, 210)]
    assert revdiff.merge_boxes(boxes, 6) == [(0, 0, 25, 10),
                                             (200, 200, 210, 210)]
    assert len(revdiff.merge_boxes(boxes, 4)) == 3


def test_output_names_take_a_suffix(samples, tmp_path, audit_file):
    res = revdiff.compare(samples["rev_a_pdf"], samples["rev_b_pdf"],
                          out_dir=tmp_path / "o", name_suffix="_scan")
    assert Path(res["outputs"]["json"]).name.endswith("_scan.json")
    assert Path(res["outputs"]["overlay_png"]).name.endswith(
        "_scan_overlay.png")


def test_read_title_block_fields():
    text = ("DRAWING No. PID-CDU2-007\nREV B\nSCALE NTS\n"
            "DATE 2026-09-22\nSTATUS REVISED - SEE MOC")
    assert revdiff.read_title_block(text) == {
        "drawing_no": "PID-CDU2-007", "revision": "B",
        "date": "2026-09-22", "status": "REVISED - SEE MOC"}
    same = {"drawing_no": "X-1", "revision": "A", "date": None,
            "status": "IFC"}
    assert revdiff.title_block_legend(same, same) == [
        "TITLE BLOCK  X-1", "REV A", "DATE ?", "STATUS IFC"]
