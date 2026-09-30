"""
make_pid_revisions.py — a synthetic P&ID revision pair with known changes.

    python scripts/make_pid_revisions.py [out_dir]

Writes (default out_dir: data/drawings/):

  PID-CDU2-007_RevA.pdf / .png     the drawing as issued (Rev A)
  PID-CDU2-007_RevB.pdf / .png     the revised drawing (Rev B)
  PID-CDU2-007_RevB_scan.jpg       Rev B as a skewed, noisy "scan"
  PID-CDU2-008_Rev0.pdf / .png     an UNRELATED drawing on the same template
  PID-CDU2-007_ground_truth.json   every deliberate change, with its box

Rev A -> Rev B changes (what core/revdiff.py must find):
  1. an added isolation valve HV-2131 on the pump suction line
  2. the flow controller FIC-2105 renamed FIC-2115
  3. the 2" closed-drain line 2"-HC-1023-A1A (and its valve) removed
  4. a new relief valve PSV-2142 on the feed surge drum, to flare
plus the title block revision A -> B.

The drawing is vector (reportlab) so the PDF has a real text layer; the PNGs
are the PDF rasterised at 300 dpi, the way core/revdiff.py reads a PDF.
Everything is deterministic: same code, same pixels.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from reportlab.lib.pagesizes import A3, landscape
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "data" / "drawings"
DPI = 300
PAGE_W_MM, PAGE_H_MM = 420.0, 297.0
DRAWING = "PID-CDU2-007"
UNRELATED = "PID-CDU2-008"
INK = (0.12, 0.16, 0.24)


class Sheet:
    """reportlab canvas in millimetres with a top-left origin, recording the
    extent of everything drawn while a change is being tracked."""

    def __init__(self, path: Path):
        self.c = canvas.Canvas(str(path), pagesize=landscape(A3))
        self.c.setStrokeColorRGB(*INK)
        self.c.setFillColorRGB(*INK)
        self.c.setLineCap(0)
        self._track: list[float] | None = None

    # -- bookkeeping ------------------------------------------------------
    def _y(self, y: float) -> float:
        return (PAGE_H_MM - y) * mm

    def _extend(self, x0, y0, x1, y1):
        if self._track is not None:
            t = self._track
            t[0], t[1] = min(t[0], x0), min(t[1], y0)
            t[2], t[3] = max(t[2], x1), max(t[3], y1)

    def begin(self):
        self._track = [1e9, 1e9, -1e9, -1e9]

    def end(self) -> list[float]:
        box, self._track = self._track, None
        return [round(v, 2) for v in box]

    # -- primitives -------------------------------------------------------
    def line(self, x1, y1, x2, y2, w=0.7, dash=None):
        c = self.c
        c.setLineWidth(w * mm)
        c.setDash(*(dash or ([], 0)))
        c.line(x1 * mm, self._y(y1), x2 * mm, self._y(y2))
        c.setDash([], 0)
        self._extend(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))

    def poly(self, pts, w=0.5, fill=False, close=True):
        c = self.c
        c.setLineWidth(w * mm)
        p = c.beginPath()
        p.moveTo(pts[0][0] * mm, self._y(pts[0][1]))
        for x, y in pts[1:]:
            p.lineTo(x * mm, self._y(y))
        if close:
            p.close()
        if fill == "white":
            c.setFillColorRGB(1, 1, 1)
            c.drawPath(p, stroke=1, fill=1)
            c.setFillColorRGB(*INK)
        else:
            c.drawPath(p, stroke=1, fill=1 if fill else 0)
        xs, ys = [q[0] for q in pts], [q[1] for q in pts]
        self._extend(min(xs), min(ys), max(xs), max(ys))

    def rect(self, x0, y0, x1, y1, w=0.5, r=0.0):
        c = self.c
        c.setLineWidth(w * mm)
        c.setFillColorRGB(1, 1, 1)
        if r:
            c.roundRect(x0 * mm, self._y(y1), (x1 - x0) * mm, (y1 - y0) * mm,
                        r * mm, stroke=1, fill=1)
        else:
            c.rect(x0 * mm, self._y(y1), (x1 - x0) * mm, (y1 - y0) * mm,
                   stroke=1, fill=1)
        c.setFillColorRGB(*INK)
        self._extend(x0, y0, x1, y1)

    def circle(self, x, y, r, w=0.45):
        c = self.c
        c.setLineWidth(w * mm)
        c.setFillColorRGB(1, 1, 1)
        c.circle(x * mm, self._y(y), r * mm, stroke=1, fill=1)
        c.setFillColorRGB(*INK)
        self._extend(x - r, y - r, x + r, y + r)

    def text(self, x, y, s, size=8.0, bold=False, anchor="l"):
        """(x, y) is the baseline start (anchor l) or centre (anchor c)."""
        font = "Helvetica-Bold" if bold else "Helvetica"
        self.c.setFont(font, size)
        w = stringWidth(s, font, size) / mm
        x0 = x - w / 2 if anchor == "c" else x
        self.c.drawString(x0 * mm, self._y(y), s)
        h = size * 0.352778          # pt -> mm
        self._extend(x0, y - 0.75 * h, x0 + w, y + 0.22 * h)

    # -- P&ID symbols -----------------------------------------------------
    def gate_valve(self, x, y, vertical=False, s=3.2):
        """Bow-tie gate valve centred on (x, y), drawn over the line."""
        if vertical:
            self.poly([(x - s, y - s), (x + s, y - s), (x, y)], fill="white")
            self.poly([(x - s, y + s), (x + s, y + s), (x, y)], fill="white")
        else:
            self.poly([(x - s, y - s), (x - s, y + s), (x, y)], fill="white")
            self.poly([(x + s, y - s), (x + s, y + s), (x, y)], fill="white")

    def check_valve(self, x, y, s=3.2):
        self.rect(x - s, y - s, x + s, y + s, w=0.45)
        self.poly([(x - s, y + s), (x + s, y - s), (x + s, y + s)], fill=True)

    def control_valve(self, x, y, s=3.2):
        self.gate_valve(x, y, s=s)
        self.line(x, y, x, y - 6, w=0.4)
        self.poly([(x - 3.5, y - 6), (x + 3.5, y - 6), (x + 3.5, y - 7.2),
                   (x - 3.5, y - 7.2)], w=0.4)

    def psv(self, x, y):
        """Relief valve: inlet from below at (x, y), outlet to the right."""
        self.poly([(x - 3, y), (x + 3, y), (x, y - 4.5)], fill="white")
        self.poly([(x, y - 4.5), (x + 4.5, y - 7.5), (x + 4.5, y - 1.5)],
                  fill="white")
        self.line(x, y - 4.5, x, y - 10, w=0.4)
        self.poly([(x - 2, y - 10), (x + 2, y - 10), (x, y - 12)], w=0.4)

    def bubble(self, x, y, letters, number, r=6.0):
        """ISA-5.1 instrument balloon: function letters over loop number."""
        self.circle(x, y, r)
        self.text(x, y - 0.6, letters, size=7.5, anchor="c")
        self.text(x, y + 3.4, number, size=7.5, anchor="c")

    def pump(self, x, y, r=8.0):
        self.circle(x, y, r, w=0.55)
        self.poly([(x - 3, y - 4.5), (x - 3, y + 4.5), (x + 5, y)], fill=True)


# ---------------------------------------------------------------------------
# Shared template: frame and title block
# ---------------------------------------------------------------------------
def _frame(s: Sheet, number: str, rev: str, date: str, status: str,
           title: str, subtitle: str):
    s.rect(10, 10, 410, 287, w=0.7)
    s.line(10, 250, 410, 250, w=0.7)
    s.line(280, 250, 280, 287, w=0.7)
    s.text(18, 22, title, size=14, bold=True)
    s.text(18, 29, subtitle, size=8.5)
    s.text(16, 259, "Mangalore Refinery and Petrochemicals Limited", size=11,
           bold=True)
    s.text(16, 266, "Crude Distillation Unit - 2 (CDU-2)", size=9)
    s.text(16, 273, subtitle.title(), size=9)
    s.text(16, 282, "SYNTHETIC DOCUMENT - generated for SIH26117 prototype "
           "evaluation. Not an actual MRPL record.", size=6.5)
    s.text(286, 259, f"DRAWING No. {number}", size=11, bold=True)
    s.text(286, 266, f"REV {rev}", size=9.5)
    s.text(330, 266, "SCALE NTS", size=9.5)
    s.text(286, 273, f"DATE {date}", size=9.5)
    s.text(286, 280, status, size=9.5)


# ---------------------------------------------------------------------------
# PID-CDU2-007: crude charge pumps and feed surge drum
# ---------------------------------------------------------------------------
def draw_pid_007(path: Path, rev: str) -> dict:
    """Draw Rev "A" or "B". Returns {change_key: bbox_mm} for the changes
    drawn (Rev B additions) or drawn-then-removed (Rev A-only items)."""
    b = rev == "B"
    s = Sheet(path)
    boxes: dict[str, list[float]] = {}
    _frame(s, DRAWING, rev, "2026-09-22" if b else "2026-05-14",
           "STATUS REVISED - SEE MOC" if b else "STATUS ISSUED FOR CONSTRUCTION",
           "PIPING AND INSTRUMENTATION DIAGRAM",
           "CRUDE CHARGE PUMPS AND FEED SURGE DRUM")

    # Feed surge drum V-2101 and its inlet.
    s.line(18, 80, 40, 80)
    s.poly([(36, 78), (40, 80), (36, 82)], fill=True)
    s.text(18, 75, "FROM DESALTER", size=7)
    s.text(18, 88, '10"-HC-1020-A1A', size=7)
    s.rect(40, 68, 120, 98, w=0.6, r=14)
    s.text(42, 110, "V-2101", size=10, bold=True)
    s.text(42, 115, "FEED SURGE DRUM", size=7)
    s.line(120, 84, 131, 76, w=0.3, dash=([1.5 * mm, 1 * mm], 0))
    s.bubble(137, 74, "LIC", "2101")

    # Suction line and header.
    s.line(80, 98, 80, 140)
    s.line(80, 140, 150, 140)
    s.text(90, 136, '8"-HC-1021-A1A', size=7)
    s.line(150, 140, 150, 200)
    s.line(150, 200, 182, 200)
    s.line(150, 140, 182, 140)
    s.gate_valve(166, 140)
    s.gate_valve(166, 200)
    s.pump(190, 140)
    s.pump(190, 200)
    s.text(180, 157, "P-2102A", size=9, bold=True)
    s.text(180, 217, "P-2102B", size=9, bold=True)

    # Change 1 (Rev B): isolation valve HV-2131 on the suction line.
    if b:
        s.begin()
        s.gate_valve(80, 119, vertical=True)
        s.text(86, 121, "HV-2131", size=8, bold=True)
        boxes["added_valve"] = s.end()

    # Discharge branches, header and line to the exchanger.
    for y, pi in ((140, "2103"), (200, "2104")):
        s.line(198, y, 255, y)
        s.check_valve(214, y)
        s.gate_valve(236, y)
        s.line(226, y, 226, y - 9, w=0.3)
        s.bubble(226, y - 15, "PI", pi)
    s.line(255, 110, 255, 200)
    s.line(255, 110, 330, 110)
    s.text(259, 106, '6"-HC-1022-A1A', size=7)

    # Flow loop: FT on the line, FIC in the control room, FV on the line.
    s.line(285, 110, 285, 101, w=0.3)
    s.bubble(285, 95, "FT", "2105")
    s.line(291, 95, 304, 83, w=0.3, dash=([1.5 * mm, 1 * mm], 0))
    s.line(316, 83, 318, 102.8, w=0.3, dash=([1.5 * mm, 1 * mm], 0))
    if b:
        s.begin()
    s.bubble(310, 80, "FIC", "2115" if b else "2105")
    if b:
        boxes["renamed_tag"] = s.end()
    s.control_valve(318, 110)
    s.text(311, 121, "FV-2105", size=7.5)

    # Exchanger and outlet.
    s.rect(330, 97, 385, 123, w=0.6)
    for yy in (104, 110, 116):
        s.line(333, yy, 382, yy, w=0.3)
    s.text(330, 131, "E-2103", size=10, bold=True)
    s.text(330, 136, "FEED / RESIDUE EXCHANGER", size=7)
    s.line(385, 110, 403, 110)
    s.poly([(399, 108), (403, 110), (399, 112)], fill=True)
    s.text(372, 92, "TO FURNACE F-2101", size=7)

    # Change 3 (Rev A only): the closed-drain line off the discharge header.
    if not b:
        s.begin()
        s.line(255, 200, 255, 236, w=0.5)
        s.gate_valve(255, 214, vertical=True, s=2.6)
        s.line(255, 236, 292, 236, w=0.5)
        s.text(260, 222, '2"-HC-1023-A1A', size=7)
        s.text(262, 233, "TO CLOSED DRAIN", size=7)
        boxes["removed_line"] = s.end()

    # Change 4 (Rev B): relief valve PSV-2142 on the drum, to flare.
    if b:
        s.begin()
        s.line(100, 68, 100, 50, w=0.5)
        s.psv(100, 50)
        s.line(104.5, 45.5, 122, 45.5, w=0.5)
        s.line(122, 45.5, 122, 38, w=0.5)
        s.text(125, 40, "TO FLARE", size=7)
        s.text(106, 54, "PSV-2142", size=8, bold=True)
        s.text(106, 59, "SET 12.5 kg/cm2g", size=6.5)
        boxes["new_psv"] = s.end()

    # Notes.
    s.text(18, 196, "NOTES", size=8, bold=True)
    s.text(18, 202, "1. ALL PIPING TO SPEC A1A UNLESS NOTED.", size=6.5)
    s.text(18, 207, "2. PUMPS P-2102A/B: ONE RUNNING, ONE STANDBY.", size=6.5)
    s.text(18, 212, "3. INSTRUMENT TAGS PER ISA-5.1.", size=6.5)

    s.c.showPage()
    s.c.save()
    return boxes


# ---------------------------------------------------------------------------
# PID-CDU2-008: a different drawing on the same template (negative control)
# ---------------------------------------------------------------------------
def draw_pid_008(path: Path) -> None:
    s = Sheet(path)
    _frame(s, UNRELATED, "0", "2026-03-02", "STATUS ISSUED FOR CONSTRUCTION",
           "PIPING AND INSTRUMENTATION DIAGRAM",
           "ATMOSPHERIC COLUMN OVERHEAD SYSTEM")
    s.rect(40, 45, 75, 235, w=0.6, r=16)
    s.text(40, 243, "C-2201", size=10, bold=True)
    s.line(57, 45, 57, 35)
    s.line(57, 35, 170, 35)
    s.rect(170, 25, 200, 55, w=0.6)
    s.text(170, 62, "E-2205 CONDENSER", size=8, bold=True)
    s.line(200, 40, 260, 40)
    s.line(260, 40, 260, 70)
    s.rect(240, 70, 330, 95, w=0.6, r=12)
    s.text(250, 105, "D-2206 REFLUX DRUM", size=9, bold=True)
    s.line(285, 95, 285, 170)
    s.pump(285, 180)
    s.text(272, 197, "P-2207A", size=9, bold=True)
    s.line(293, 180, 380, 180)
    s.gate_valve(330, 180)
    s.line(380, 180, 380, 215)
    s.line(380, 215, 75, 215)
    s.text(150, 211, '4"-HC-2210-A1A  REFLUX', size=7)
    s.bubble(355, 82, "PIC", "2206")
    s.bubble(220, 140, "TIC", "2201")
    s.bubble(130, 120, "LIC", "2206")
    s.control_valve(345, 180)
    s.text(338, 191, "FV-2210", size=7.5)
    s.text(100, 170, "NAPHTHA TO STABILISER", size=7)
    s.c.showPage()
    s.c.save()


# ---------------------------------------------------------------------------
# Rasterising and the "scan"
# ---------------------------------------------------------------------------
def rasterise(pdf: Path, png: Path, dpi: int = DPI) -> None:
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(str(pdf))
    try:
        img = doc[0].render(scale=dpi / 72).to_pil().convert("L")
    finally:
        doc.close()
    img.save(png, dpi=(dpi, dpi))


def fake_scan(png: Path, out: Path, *, angle: float = 0.6,
              shift: tuple[int, int] = (23, -17), seed: int = 7) -> None:
    """Rev B as it comes back from a scanner: rotated, offset, a little blur
    and some speckle. Deterministic (seeded)."""
    import numpy as np
    from PIL import Image, ImageFilter
    img = Image.open(png).convert("L")
    img = img.rotate(angle, resample=Image.BICUBIC, translate=shift,
                     fillcolor=255)
    img = img.filter(ImageFilter.GaussianBlur(0.8))
    arr = np.asarray(img).astype(np.int16)
    rng = np.random.default_rng(seed)
    arr = arr + rng.normal(0, 6, arr.shape).astype(np.int16)
    speckle = rng.random(arr.shape) < 0.0004
    arr[speckle] = 40
    Image.fromarray(np.clip(arr, 0, 255).astype("uint8")).save(
        out, dpi=(DPI, DPI), quality=80)


def _px(box_mm: list[float], dpi: int = DPI) -> list[int]:
    k = dpi / 25.4
    return [int(box_mm[0] * k), int(box_mm[1] * k),
            int(round(box_mm[2] * k)), int(round(box_mm[3] * k))]


GROUND_TRUTH = [
    {"key": "added_valve", "type": "added",
     "description": "Isolation valve HV-2131 added on the pump suction line "
                    '8"-HC-1021-A1A',
     "tags_added": ["HV-2131"], "tags_removed": [], "renamed": []},
    {"key": "renamed_tag", "type": "modified",
     "description": "Flow controller FIC-2105 renamed FIC-2115",
     "tags_added": [], "tags_removed": [], "renamed": [["FIC-2105",
                                                         "FIC-2115"]]},
    {"key": "removed_line", "type": "removed",
     "description": 'Closed-drain line 2"-HC-1023-A1A and its drain valve '
                    "removed from the discharge header",
     "tags_added": [], "tags_removed": ['2"-HC-1023-A1A'], "renamed": []},
    {"key": "new_psv", "type": "added",
     "description": "New relief valve PSV-2142 (set 12.5 kg/cm2g) on V-2101, "
                    "discharging to flare",
     "tags_added": ["PSV-2142"], "tags_removed": [], "renamed": []},
]


def build(out: Path = DEFAULT_OUT) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "rev_a_pdf": out / f"{DRAWING}_RevA.pdf",
        "rev_b_pdf": out / f"{DRAWING}_RevB.pdf",
        "rev_a_png": out / f"{DRAWING}_RevA.png",
        "rev_b_png": out / f"{DRAWING}_RevB.png",
        "rev_b_scan": out / f"{DRAWING}_RevB_scan.jpg",
        "unrelated_pdf": out / f"{UNRELATED}_Rev0.pdf",
        "unrelated_png": out / f"{UNRELATED}_Rev0.png",
    }
    boxes = draw_pid_007(files["rev_a_pdf"], "A")
    boxes.update(draw_pid_007(files["rev_b_pdf"], "B"))
    draw_pid_008(files["unrelated_pdf"])
    for pdf, png in (("rev_a_pdf", "rev_a_png"), ("rev_b_pdf", "rev_b_png"),
                     ("unrelated_pdf", "unrelated_png")):
        rasterise(files[pdf], files[png])
    fake_scan(files["rev_b_png"], files["rev_b_scan"])

    changes = []
    for i, gt in enumerate(GROUND_TRUTH, 1):
        box = boxes[gt["key"]]
        changes.append({"n": i, **gt, "bbox_mm": box,
                        "bbox_px_300dpi": _px(box)})
    truth = {
        "drawing_no": DRAWING,
        "rev_a": "A", "rev_b": "B",
        "page_mm": [PAGE_W_MM, PAGE_H_MM], "dpi": DPI,
        "bbox_origin": "top-left of the page",
        "title_block_mm": [10, 250, 410, 287],
        "changes": changes,
        "files": {k: v.name for k, v in files.items()},
    }
    gt_path = out / f"{DRAWING}_ground_truth.json"
    gt_path.write_text(json.dumps(truth, indent=2), encoding="utf-8")
    return {**{k: str(v) for k, v in files.items()},
            "ground_truth": str(gt_path), "truth": truth}


if __name__ == "__main__":
    res = build(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT)
    for k, v in res.items():
        if k != "truth":
            print(f"{k:14s} {v}")
