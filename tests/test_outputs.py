"""Item 7: a clean install can produce every deliverable format."""

import pytest

import config
from core import outputs

MD = ("# Summary\nP-2104B overall vibration 9.6 mm/s exceeds the 7.1 alert "
      "limit [VIB-CDU2-2026, sheet 'Vibration Log'].\n- Raise work order\n"
      "- Check Plan 52 pot\n## Next steps\nSwitch to P-2104A per SOP-CDU2-014.")
CITES = ["VIB-CDU2-2026, sheet 'Vibration Log'", "SOP-CDU2-014 p.3"]


@pytest.fixture(autouse=True)
def _generated(tmp_path, monkeypatch, audit_file):
    monkeypatch.setattr(config, "GENERATED", tmp_path)


def _check(rec, ext):
    assert rec["ok"] and rec["filename"].endswith(ext)
    assert rec["size_kb"] > 0
    return rec["path"]


def test_docx():
    from docx import Document
    path = _check(outputs.make_docx("P-2104B RTS", MD, question="q",
                                    citations=CITES), ".docx")
    text = "\n".join(p.text for p in Document(path).paragraphs)
    assert "P-2104B RTS" in text and "PROVENANCE" in text


def test_xlsx():
    import openpyxl
    path = _check(outputs.make_xlsx(
        "Vibration", [{"Month": "Jul", "mm/s": 7.8}, {"Month": "Aug",
                                                     "mm/s": 9.6}],
        citations=CITES, chart={"x": "Month", "y": ["mm/s"]}), ".xlsx")
    wb = openpyxl.load_workbook(path)
    assert wb.sheetnames == ["Data", "Provenance"]


def test_pptx():
    from pptx import Presentation
    path = _check(outputs.make_pptx("Briefing", MD, citations=CITES), ".pptx")
    assert len(Presentation(path).slides) >= 3


def test_pdf():
    import pdfplumber
    path = _check(outputs.make_pdf("P-2104B report", MD, citations=CITES),
                  ".pdf")
    with pdfplumber.open(path) as pdf:
        text = "\n".join(p.extract_text() or "" for p in pdf.pages)
    assert "P-2104B report" in text and "PROVENANCE" in text


def test_chart_png():
    path = _check(outputs.make_chart("Trend", ["Jul", "Aug"],
                                     {"mm/s": [7.8, 9.6]},
                                     hlines=[{"y": 7.1, "label": "Alert"}]),
                  ".png")
    with open(path, "rb") as fh:
        assert fh.read(8) == b"\x89PNG\r\n\x1a\n"
