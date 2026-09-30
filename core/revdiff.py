"""
core/revdiff.py — what changed between two revisions of a drawing.

Deterministic by design. The pixels decide what changed; no model is asked.
The pipeline:

  1. load      PDFs are rasterised at 300 dpi (pypdfium2), images read as-is;
               everything becomes grayscale and is binarised (Otsu).
  2. align     Rev B is registered onto Rev A: ORB features + RANSAC
               homography, falling back to ECC. Alignment quality is measured
               (inliers, reprojection error, how much ink agrees afterwards)
               and a poor alignment is REFUSED with a reason, never diffed.
  3. diff      ink present in only one revision (with a small positional
               tolerance), cleaned up, split into connected components and
               merged into change regions, each classified added / removed /
               modified by how much of its ink is new vs gone.
  4. read      the tags in and around every region: the PDF text layer when
               there is one (exact), Tesseract OCR otherwise. ISA-5.1 style
               tags (FIC-101, PSV-1203, P-2104B), balloon tags (FIC over 2105)
               and line numbers (6"-HC-1023-A1A). A tag only counts as added
               or removed if its own box touches changed ink, so an OCR
               wobble on an unchanged label cannot invent a change.
  5. report    change-list JSON plus a redlined overlay (green added, red
               removed, numbered callouts) as PNG and PDF.

The title block (revision letter, date, status) is found, read and reported
separately, so "Rev A -> Rev B" is metadata, not one of the changes.

Entry point: compare(rev_a, rev_b) -> dict (ok False + reason on refusal).

Knobs live in the REVDIFF_* constants below (to move into config.py when this
is integrated; the pass-5 session owns config.py right now).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import numpy as np

import config

SCHEMA = "mira.revdiff/1"

# ---------------------------------------------------------------------------
# Knobs (move to config.py at integration)
# ---------------------------------------------------------------------------
REVDIFF_DPI = 300                  # PDF rasterisation
REVDIFF_ALIGN_MAX_SIDE = 2400      # feature matching runs on a downscaled copy
REVDIFF_ORB_FEATURES = 8000
REVDIFF_MIN_INLIERS = 40
REVDIFF_MIN_INLIER_RATIO = 0.30
REVDIFF_MAX_REPROJ_PX = 3.0        # full-resolution px, RMS over inliers
REVDIFF_MIN_INK_OVERLAP = 0.80     # below this the drawings are not the same
REVDIFF_GOOD_INK_OVERLAP = 0.93
REVDIFF_TOLERANCE_MM = 0.35        # alignment-quality check, and the most
                                   # positional slack the diff may use
REVDIFF_MIN_COMPONENT_PX = 20      # speckle filter
REVDIFF_MIN_REGION_MM2 = 0.5       # a change smaller than this is ignored
REVDIFF_MERGE_GAP_MM = 6.0         # components closer than this are one change
REVDIFF_OCR_MARGIN_MM = 8.0        # text read around a region
REVDIFF_ADDED_MAX_RATIO = 0.30     # removed/(added+removed) below -> added
REVDIFF_REMOVED_MIN_RATIO = 0.70   # ... above -> removed; between -> modified

NOTICE = ("Deterministic pixel comparison (alignment, difference, OCR/text "
          "layer). No language or vision model decided what changed. A "
          "person must check every change before it is used.")


class RevDiffError(Exception):
    """A comparison that cannot be trusted. `.detail` says why."""

    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message)
        self.detail = detail or {}


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------
# ISA-5.1 style instrument and equipment tags: FIC-101, PSV-1203, P-2104B,
# HV-2131. Not part of a longer hyphenated id (MOC-2026-0087, PID-CDU2-007)
# and not the middle of a line number.
TAG_RE = re.compile(r'(?<![\w\-"”])([A-Z]{1,4})-(\d{3,5})([A-Z]{0,2})'
                    r'(?![\w\-])')
# Line numbers: size"-fluid-number-spec, e.g. 6"-HC-1023-A1A. OCR reads the
# inch mark as " '' ” or an unknown glyph; some drawings write "in".
LINE_RE = re.compile(r'(?<![\w.])(\d{1,2}(?:\.\d)?)\s?(?:in|[^\w\s\-]{1,2})\s?-\s?'
                     r'([A-Z]{1,4})\s?-\s?(\d{3,5})\s?-\s?([A-Z0-9]{2,5})'
                     r'(?![\w])')
_BALLOON_LETTERS = re.compile(r"^[A-Z]{2,4}$")
_BALLOON_NUMBER = re.compile(r"^\d{3,5}[A-Z]?$")
_NOT_FUNCTIONS = {"TO", "IN", "OF", "ON", "NO", "REV", "SET", "NTS", "AND",
                  "THE", "FOR", "ALL", "SEE", "MOC", "PER", "DATE", "FROM",
                  "UNIT", "NOTE", "ONE", "TYP"}
# Digits OCR likes to read as letters, inside the numeric part of a tag.
_DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "D": "0", "I": "1", "l": "1",
                            "|": "1", "S": "5", "B": "8", "Z": "2"})


def _repair_token(tok: str) -> str:
    """Fix OCR letter-for-digit swaps in the number part of TAG-1234X."""
    if TAG_RE.fullmatch(tok):
        return tok
    m = re.match(r"^([A-Z]{1,4})[-~—–](\w{3,6})$", tok)
    if not m:
        return tok
    letters, rest = m.groups()
    # Shortest number part first, so a real suffix letter (P-2104B) is kept.
    num = re.match(r"^([0-9OoDIlSBZ|]{3,5}?)([A-Z]{0,2})$", rest)
    if not num or sum(ch.isdigit() for ch in num.group(1)) < 2:
        return tok
    digits = num.group(1).translate(_DIGIT_FIX)
    return f"{letters}-{digits}{num.group(2)}"


def normalise_line_number(m: "re.Match[str]") -> str:
    size, fluid, number, spec = m.groups()
    return f'{size}"-{fluid}-{number}-{spec}'


def tags_in_text(text: str) -> list[str]:
    """Every ISA-style tag and line number in a piece of text, normalised."""
    text = text or ""
    found = {normalise_line_number(m) for m in LINE_RE.finditer(text)}
    stripped = LINE_RE.sub(" ", text)
    for tok in re.split(r"\s+", stripped):
        tok = _repair_token(tok.strip(".,;:()[]"))
        for m in TAG_RE.finditer(tok):
            found.add(m.group(0))
    return sorted(found)


@dataclass
class Word:
    text: str
    box: tuple[float, float, float, float]      # x0, y0, x1, y1 in A-frame px

    @property
    def cx(self) -> float:
        return (self.box[0] + self.box[2]) / 2

    @property
    def cy(self) -> float:
        return (self.box[1] + self.box[3]) / 2

    @property
    def h(self) -> float:
        return self.box[3] - self.box[1]


@dataclass
class Tag:
    tag: str
    box: tuple[float, float, float, float]
    how: str = "text"                           # text | balloon | line


def _union(a, b):
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]),
            max(a[3], b[3]))


def _lines(words: list[Word]) -> list[list[Word]]:
    """Group words into text lines: rows first (overlapping vertical
    extent), then left to right, split where the gap is wider than a
    couple of characters. Rows are found before ordering by x because a
    hyphen or a round letter has a slightly different centre from its
    neighbours."""
    rows: list[list[Word]] = []
    for w in sorted(words, key=lambda w: w.cy):
        for row in rows:
            top = min(v.box[1] for v in row)
            bottom = max(v.box[3] for v in row)
            if top - 0.2 * w.h <= w.cy <= bottom + 0.2 * w.h and \
                    abs(w.cy - (top + bottom) / 2) < 0.5 * max(w.h,
                                                               bottom - top, 1):
                row.append(w)
                break
        else:
            rows.append([w])
    out: list[list[Word]] = []
    for row in rows:
        row.sort(key=lambda w: w.box[0])
        line = [row[0]]
        for w in row[1:]:
            last = line[-1]
            h = max(w.h, last.h, 1)
            if -0.3 * h <= w.box[0] - last.box[2] < 1.6 * h:
                line.append(w)
            else:
                out.append(line)
                line = [w]
        out.append(line)
    return out


def tags_from_words(words: list[Word]) -> list[Tag]:
    """Tags with their boxes: inline tags, line numbers and ISA balloons."""
    tags: list[Tag] = []
    used: set[int] = set()
    for line in _lines(words):
        text = " ".join(w.text for w in line)
        box = line[0].box
        for w in line[1:]:
            box = _union(box, w.box)
        for m in LINE_RE.finditer(text):
            tags.append(Tag(normalise_line_number(m), box, "line"))
        for w in line:
            tok = _repair_token(w.text.strip(".,;:()[]"))
            if LINE_RE.search(w.text):
                continue
            for m in TAG_RE.finditer(tok):
                tags.append(Tag(m.group(0), w.box, "text"))
                used.add(id(w))
    # Balloons: function letters directly above a loop number.
    letters = [w for w in words if _BALLOON_LETTERS.match(w.text)
               and w.text not in _NOT_FUNCTIONS and id(w) not in used]
    numbers = [w for w in words if _BALLOON_NUMBER.match(w.text)]
    for lw in letters:
        best, best_gap = None, None
        for nw in numbers:
            gap = nw.box[1] - lw.box[3]
            width = max(lw.box[2] - lw.box[0], nw.box[2] - nw.box[0])
            if -0.3 * lw.h <= gap <= 1.4 * lw.h \
                    and abs(nw.cx - lw.cx) <= 0.6 * width:
                if best_gap is None or gap < best_gap:
                    best, best_gap = nw, gap
        if best is not None:
            tags.append(Tag(f"{lw.text}-{best.text}", _union(lw.box, best.box),
                            "balloon"))
    return tags


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
@dataclass
class Sheet:
    path: Path
    gray: np.ndarray                  # uint8, 0 = ink
    dpi: float
    kind: str                         # pdf | image
    page: int = 1
    words: list[Word] | None = None   # PDF text layer, own pixel frame
    sha256: str = ""
    meta: dict = field(default_factory=dict)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _pdf_words(page, dpi: float) -> list[Word]:
    """Words from a PDF page's text layer, in pixel coordinates at `dpi`."""
    tp = page.get_textpage()
    try:
        n = tp.count_chars()
        _, height = page.get_size()
        k = dpi / 72.0
        words: list[Word] = []
        cur, box = "", None
        for i in range(n):
            ch = tp.get_text_range(i, 1)
            if not ch or ch.isspace():
                if cur:
                    words.append(Word(cur, box))
                cur, box = "", None
                continue
            left, bottom, right, top = tp.get_charbox(i)
            cb = (left * k, (height - top) * k, right * k,
                  (height - bottom) * k)
            # New word on a gap, or when the char sits outside the word's
            # rows (hyphens and inch marks have short boxes: centre test).
            cy = (cb[1] + cb[3]) / 2
            if box is not None and (cb[0] - box[2] > 0.7 * (box[3] - box[1])
                                    or cb[0] < box[0]
                                    or not box[1] - 1 <= cy <= box[3] + 1):
                words.append(Word(cur, box))
                cur, box = "", None
            cur += ch
            box = cb if box is None else _union(box, cb)
        if cur:
            words.append(Word(cur, box))
        return words
    finally:
        tp.close()


def load(path: str | Path, page: int = 1, dpi: int = REVDIFF_DPI) -> Sheet:
    """A drawing as a grayscale array. PDFs at `dpi`, images at their own."""
    path = Path(path)
    if not path.exists():
        raise RevDiffError(f"File not found: {path.name}")
    if path.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(str(path))
        try:
            if not 1 <= page <= len(doc):
                raise RevDiffError(f"{path.name} has {len(doc)} page(s); "
                                   f"page {page} requested")
            pg = doc[page - 1]
            gray = np.asarray(pg.render(scale=dpi / 72, grayscale=True)
                              .to_pil().convert("L")).copy()
            words = _pdf_words(pg, dpi)
        finally:
            doc.close()
        return Sheet(path, gray, float(dpi), "pdf", page,
                     words if len(words) >= 5 else None, _sha256(path))
    from PIL import Image
    try:
        img = Image.open(path)
        img.seek(page - 1)
    except (OSError, EOFError) as e:
        raise RevDiffError(f"Cannot read {path.name} as an image: {e}")
    img_dpi = img.info.get("dpi", (dpi, dpi))[0] or dpi
    gray = np.asarray(img.convert("L")).copy()
    return Sheet(path, gray, float(img_dpi), "image", page, None,
                 _sha256(path))


def binarise(gray: np.ndarray) -> np.ndarray:
    """Ink mask (bool) by Otsu, after a light denoise."""
    import cv2
    g = cv2.medianBlur(gray, 3)
    _, bw = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    return bw > 0


# ---------------------------------------------------------------------------
# Alignment
# ---------------------------------------------------------------------------
def _scale_mat(s: float) -> np.ndarray:
    return np.diag([s, s, 1.0])


def _decompose(H: np.ndarray) -> dict:
    a, b, c, d = H[0, 0], H[0, 1], H[1, 0], H[1, 1]
    return {"rotation_deg": round(float(np.degrees(np.arctan2(c, a))), 3),
            "scale": round(float(np.sqrt(abs(a * d - b * c))), 4),
            "translation_px": [round(float(H[0, 2]), 1),
                               round(float(H[1, 2]), 1)],
            "perspective": [float(H[2, 0]), float(H[2, 1])]}


def _sane(H: np.ndarray | None) -> bool:
    if H is None or not np.all(np.isfinite(H)):
        return False
    p = _decompose(H)
    return (0.75 <= p["scale"] <= 1.33 and abs(p["rotation_deg"]) <= 15
            and max(abs(v) for v in p["perspective"]) < 2e-4)


def _prep(gray: np.ndarray, s: float) -> np.ndarray:
    import cv2
    small = cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    return small


def _orb(a: np.ndarray, b: np.ndarray, sa: float, sb: float) -> dict:
    import cv2
    orb = cv2.ORB_create(nfeatures=REVDIFF_ORB_FEATURES, scaleFactor=1.2,
                         nlevels=8, fastThreshold=10)
    ka, da = orb.detectAndCompute(_prep(a, sa), None)
    kb, db = orb.detectAndCompute(_prep(b, sb), None)
    res = {"method": "orb+ransac", "keypoints": [len(ka), len(kb)],
           "matches": 0, "inliers": 0, "inlier_ratio": 0.0, "H": None}
    if da is None or db is None or len(ka) < 10 or len(kb) < 10:
        return res
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(db, da, k=2)
    good = [p[0] for p in pairs
            if len(p) == 2 and p[0].distance < 0.8 * p[1].distance]
    res["matches"] = len(good)
    if len(good) < 12:
        return res
    pb = np.float32([kb[m.queryIdx].pt for m in good])
    pa = np.float32([ka[m.trainIdx].pt for m in good])
    Hs, mask = cv2.findHomography(pb, pa, cv2.RANSAC, 2.0, maxIters=5000,
                                  confidence=0.999)
    if Hs is None:
        return res
    inl = mask.ravel().astype(bool)
    H = np.linalg.inv(_scale_mat(sa)) @ Hs @ _scale_mat(sb)
    # Reprojection error of the inliers at full resolution.
    fb = np.c_[pb[inl] / sb, np.ones(inl.sum())]
    proj = (H @ fb.T).T
    proj = proj[:, :2] / proj[:, 2:3]
    err = np.sqrt(np.mean(np.sum((proj - pa[inl] / sa) ** 2, axis=1)))
    res.update(inliers=int(inl.sum()),
               inlier_ratio=round(float(inl.mean()), 3),
               reproj_rmse_px=round(float(err), 2), H=H)
    return res


def _ecc(a: np.ndarray, b: np.ndarray, sa: float, sb: float,
         init: np.ndarray | None = None) -> dict:
    """ECC (intensity) registration, affine then homography, on a blurred
    downscaled copy. Used when features fail, and to polish ORB."""
    import cv2
    res = {"method": "ecc", "ecc_cc": None, "H": None}
    s = min(sa, sb)
    A = cv2.GaussianBlur(_prep(a, s).astype(np.float32) / 255, (0, 0), 1.5)
    B = cv2.GaussianBlur(_prep(b, s).astype(np.float32) / 255, (0, 0), 1.5)
    if init is not None:
        # ECC's warp maps template (A) coords into the input (B): invert.
        warp = (_scale_mat(s) @ np.linalg.inv(init) @
                np.linalg.inv(_scale_mat(s))).astype(np.float32)
        warp /= warp[2, 2]
        mode = cv2.MOTION_HOMOGRAPHY
    else:
        warp = np.eye(2, 3, dtype=np.float32)
        mode = cv2.MOTION_AFFINE
    crit = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 200, 1e-6)
    try:
        cc, warp = cv2.findTransformECC(A, B, warp, mode, crit, None, 5)
    except cv2.error:
        return res
    if warp.shape[0] == 2:
        warp = np.vstack([warp, [0, 0, 1]])
    Hs = np.linalg.inv(warp.astype(np.float64))     # B -> A
    res.update(ecc_cc=round(float(cc), 4),
               H=np.linalg.inv(_scale_mat(s)) @ Hs @ _scale_mat(s))
    return res


def _dilate(mask: np.ndarray, r: int) -> np.ndarray:
    import cv2
    if r <= 0:
        return mask
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    return cv2.dilate(mask.astype(np.uint8), k) > 0


def _ink_overlap(ink_a: np.ndarray, ink_b: np.ndarray, r: int,
                 area: np.ndarray | None) -> float:
    """min over both directions of: share of one revision's ink that has ink
    of the other revision within r px. 1.0 = identical drawings."""
    if area is not None:
        ink_a, ink_b = ink_a & area, ink_b & area
    na, nb = int(ink_a.sum()), int(ink_b.sum())
    if na == 0 or nb == 0:
        return 0.0
    fa = (ink_a & _dilate(ink_b, r)).sum() / na
    fb = (ink_b & _dilate(ink_a, r)).sum() / nb
    return round(float(min(fa, fb)), 4)


def diff_tolerance(ink_a: np.ndarray, ink_b: np.ndarray, max_px: int,
                   area: np.ndarray | None) -> int:
    """The positional slack for the diff: the smallest radius at which the
    two revisions' linework agrees within 0.5% of what it does at `max_px`.
    A clean PDF pair gets 1 px (a one-digit change in a 2 mm balloon still
    shows); a stretched or blurred scan gets more, so line edges don't turn
    into slivers of fake change."""
    target = _ink_overlap(ink_a, ink_b, max_px, area) - 0.005
    for r in range(1, max_px):
        if _ink_overlap(ink_a, ink_b, r, area) >= target:
            return r
    return max_px


def warp_to(gray_b: np.ndarray, H: np.ndarray, shape) -> np.ndarray:
    import cv2
    return cv2.warpPerspective(gray_b, H, (shape[1], shape[0]),
                               flags=cv2.INTER_LINEAR,
                               borderMode=cv2.BORDER_CONSTANT,
                               borderValue=255)


def align(a: Sheet, b: Sheet, ink_a: np.ndarray, area: np.ndarray | None,
          tol_px: int) -> tuple[np.ndarray, np.ndarray, dict]:
    """Register B onto A. Returns (warped B gray, H, quality). Raises
    RevDiffError when the result cannot be trusted."""
    sa = min(1.0, REVDIFF_ALIGN_MAX_SIDE / max(a.gray.shape))
    sb = min(1.0, REVDIFF_ALIGN_MAX_SIDE / max(b.gray.shape))
    tried: list[dict] = []
    candidates: list[tuple[np.ndarray, dict]] = []

    orb = _orb(a.gray, b.gray, sa, sb)
    tried.append({k: v for k, v in orb.items() if k != "H"})
    orb_ok = (orb["H"] is not None and _sane(orb["H"])
              and orb["inliers"] >= REVDIFF_MIN_INLIERS
              and orb["inlier_ratio"] >= REVDIFF_MIN_INLIER_RATIO
              and orb.get("reproj_rmse_px", 99) <= REVDIFF_MAX_REPROJ_PX)
    if orb_ok:
        candidates.append((orb["H"], orb))
        polish = _ecc(a.gray, b.gray, sa, sb, init=orb["H"])
        tried.append({k: v for k, v in polish.items() if k != "H"})
        if polish["H"] is not None and _sane(polish["H"]):
            polish["method"] = "orb+ransac, ecc-refined"
            candidates.append((polish["H"], polish))
    else:
        ecc = _ecc(a.gray, b.gray, sa, sb)
        tried.append({k: v for k, v in ecc.items() if k != "H"})
        if ecc["H"] is not None and _sane(ecc["H"]):
            candidates.append((ecc["H"], ecc))

    best = None
    for H, info in candidates:
        wb = warp_to(b.gray, H, a.gray.shape)
        ov = _ink_overlap(ink_a, binarise(wb), tol_px, area)
        if best is None or ov > best[2]:
            best = (H, wb, ov, info)

    quality = {"tried": tried, "min_ink_overlap": REVDIFF_MIN_INK_OVERLAP}
    if best is None:
        raise RevDiffError(
            "Could not align the two drawings: neither feature matching "
            f"(ORB: {orb['inliers']} inliers of {orb['matches']} matches) nor "
            "ECC produced a plausible transform. They are probably not two "
            "revisions of the same sheet.", {**quality, "ok": False,
                                             "quality": "failed"})
    H, wb, ov, info = best
    grade = ("good" if ov >= REVDIFF_GOOD_INK_OVERLAP else
             "fair" if ov >= REVDIFF_MIN_INK_OVERLAP else "poor")
    quality.update({"method": info["method"], "ink_overlap": ov,
                    "quality": grade, "ok": grade != "poor",
                    "inliers": orb["inliers"],
                    "inlier_ratio": orb["inlier_ratio"],
                    "reproj_rmse_px": orb.get("reproj_rmse_px"),
                    "ecc_cc": info.get("ecc_cc"), **_decompose(H)})
    quality.pop("perspective", None)
    if grade == "poor":
        raise RevDiffError(
            f"Alignment is poor: after the best transform ({info['method']}) "
            f"only {ov:.0%} of the drawing's linework agrees, below the "
            f"{REVDIFF_MIN_INK_OVERLAP:.0%} needed. These do not look like "
            "two revisions of the same drawing (or one is a bad scan). "
            "Refusing to produce a change list.", quality)
    return wb, H, quality


# ---------------------------------------------------------------------------
# Title block
# ---------------------------------------------------------------------------
def find_title_block(ink: np.ndarray) -> tuple[int, int, int, int] | None:
    """The strip between the lowest full-width rule above the frame's bottom
    edge and that edge. None if the sheet has no such rule."""
    import cv2
    h, w = ink.shape
    k = cv2.getStructuringElement(cv2.MORPH_RECT, (max(50, w // 3), 1))
    horiz = cv2.morphologyEx(ink.astype(np.uint8), cv2.MORPH_OPEN, k)
    rows = np.where(horiz.sum(axis=1) > 0.6 * w)[0]
    if len(rows) == 0:
        return None
    groups: list[list[int]] = [[int(rows[0])]]
    for r in rows[1:]:
        if r - groups[-1][-1] <= 3:
            groups[-1].append(int(r))
        else:
            groups.append([int(r)])
    lines = [(g[0], g[-1]) for g in groups]
    bottom = lines[-1]
    above = [ln for ln in lines[:-1]
             if ln[0] > 0.6 * h and bottom[0] - ln[1] > 0.03 * h]
    if not above:
        return None
    top = above[-1]
    cols = np.where(horiz[top[0]:top[1] + 1].any(axis=0))[0]
    return (int(cols.min()), int(top[0]), int(cols.max()) + 1, bottom[1] + 1)


_DWG_RE = re.compile(r"DRAWING\s*N[O0o]\.?\s*:?\s*([A-Z0-9][A-Z0-9\-/]{3,})",
                     re.I)
_REV_RE = re.compile(r"\bREV(?:ISION)?\.?\s*:?\s*([A-Z0-9]{1,3})\b", re.I)


_DATE_RE = re.compile(r"\bDATE\s*:?\s*(\d{4}-\d{2}-\d{2}|"
                      r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4})", re.I)
_STATUS_RE = re.compile(r"\bSTATUS\s*:?\s*([^\n]+)", re.I)


def read_title_block(text: str) -> dict:
    """Drawing number, revision, date and status from title-block text
    (one text line per line: the status runs to the end of its line)."""
    text = text or ""
    dwg = _DWG_RE.search(text)
    rev = _REV_RE.search(text)
    day = _DATE_RE.search(text)
    status = _STATUS_RE.search(text)
    return {"drawing_no": dwg.group(1).upper() if dwg else None,
            "revision": rev.group(1).upper() if rev else None,
            "date": day.group(1) if day else None,
            "status": re.sub(r"\s+", " ", status.group(1)).strip().upper()
            if status else None}


def _as_lines(words: list[Word]) -> str:
    return "\n".join(" ".join(w.text for w in line)
                     for line in _lines(words))


def title_block_legend(rev_a: dict, rev_b: dict) -> list[str]:
    """The overlay's title-block box: old -> new for each field read."""
    def pair(key):
        a, b = rev_a.get(key) or "?", rev_b.get(key) or "?"
        return a if a == b else f"{a} → {b}"
    dwg = rev_a.get("drawing_no") or rev_b.get("drawing_no") or "?"
    return [f"TITLE BLOCK  {dwg}", f"REV {pair('revision')}",
            f"DATE {pair('date')}", f"STATUS {pair('status')}"]


# ---------------------------------------------------------------------------
# Text: PDF text layer, else OCR
# ---------------------------------------------------------------------------
OCR_MAX_GLYPH_MM = 6.0             # bigger connected ink isn't a character
OCR_UPSCALE = 2                    # drawing text is small; Tesseract likes it big


def text_only(gray: np.ndarray, dpi: float) -> np.ndarray:
    """The crop with everything that isn't character-sized removed: lines,
    balloons, symbols. Tesseract can't segment text inside a circle, but
    reads it fine once the circle is gone."""
    import cv2
    ink = binarise(gray).astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    big = _mm_to_px(OCR_MAX_GLYPH_MM, dpi)
    keep = np.zeros(n, bool)
    keep[1:] = ((st[1:, cv2.CC_STAT_WIDTH] <= big)
                & (st[1:, cv2.CC_STAT_HEIGHT] <= big)
                & (st[1:, cv2.CC_STAT_AREA] >= 4))
    return np.where(keep[lab], 0, 255).astype(np.uint8)


def _ocr_words(gray: np.ndarray, box: tuple[int, int, int, int],
               dpi: float = REVDIFF_DPI) -> list[Word]:
    """Tesseract words inside `box` (x0, y0, x1, y1), in page coordinates.
    Words touching the crop edge are dropped (they may be cut off)."""
    from core import extract
    if not extract.tesseract_available():
        return []
    import cv2
    import pytesseract
    from PIL import Image
    x0, y0, x1, y1 = box
    crop = gray[y0:y1, x0:x1]
    if crop.size == 0:
        return []
    up = OCR_UPSCALE
    clean = cv2.resize(text_only(crop, dpi), None, fx=up, fy=up,
                       interpolation=cv2.INTER_CUBIC)
    data = pytesseract.image_to_data(
        Image.fromarray(clean), config="--psm 11 --oem 1",
        lang=config.OCR_LANG, output_type=pytesseract.Output.DICT)
    out = []
    ch, cw = crop.shape
    for i, t in enumerate(data["text"]):
        t = (t or "").strip()
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1
        if not t or conf < 30:
            continue
        L, T = data["left"][i] / up, data["top"][i] / up
        W, Hh = data["width"][i] / up, data["height"][i] / up
        if L <= 1 or T <= 1 or L + W >= cw - 1 or T + Hh >= ch - 1:
            continue
        out.append(Word(t, (x0 + L, y0 + T, x0 + L + W, y0 + T + Hh)))
    return out


def _words_to_a(words: list[Word], H: np.ndarray) -> list[Word]:
    """Map words from B's pixel frame into A's with the homography."""
    out = []
    for w in words:
        x0, y0, x1, y1 = w.box
        pts = np.array([[x0, y0, 1], [x1, y0, 1], [x0, y1, 1], [x1, y1, 1]],
                       dtype=float)
        p = (H @ pts.T).T
        p = p[:, :2] / p[:, 2:3]
        out.append(Word(w.text, (p[:, 0].min(), p[:, 1].min(),
                                 p[:, 0].max(), p[:, 1].max())))
    return out


class TextSource:
    """Words in A's frame for one revision, from its text layer or by OCR on
    the (aligned) raster."""

    def __init__(self, sheet: Sheet, gray_in_a: np.ndarray,
                 H: np.ndarray | None, use_text_layer: bool = True,
                 dpi: float = REVDIFF_DPI):
        self.gray = gray_in_a
        self.dpi = dpi
        self.layer = None
        if use_text_layer and sheet.words:
            self.layer = _words_to_a(sheet.words, H) if H is not None \
                else list(sheet.words)
        self.kind = "pdf-text-layer" if self.layer is not None else "ocr"

    def words(self, box: tuple[int, int, int, int]) -> list[Word]:
        if self.layer is not None:
            x0, y0, x1, y1 = box
            return [w for w in self.layer
                    if x0 <= w.cx <= x1 and y0 <= w.cy <= y1]
        return _ocr_words(self.gray, box, self.dpi)


# ---------------------------------------------------------------------------
# Change regions
# ---------------------------------------------------------------------------
def _components(mask: np.ndarray, min_px: int) -> list[tuple]:
    import cv2
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8),
                                                      connectivity=8)
    return [(int(x), int(y), int(x + w), int(y + h))
            for x, y, w, h, area in stats[1:] if area >= min_px]


def _gap(a, b) -> float:
    dx = max(0, max(a[0], b[0]) - min(a[2], b[2]))
    dy = max(0, max(a[1], b[1]) - min(a[3], b[3]))
    return float(np.hypot(dx, dy))


def merge_boxes(boxes: list[tuple], gap: float) -> list[tuple]:
    """Merge boxes closer than `gap` until nothing changes."""
    boxes = [tuple(b) for b in boxes]
    changed = True
    while changed:
        changed = False
        out: list[tuple] = []
        for b in boxes:
            for i, o in enumerate(out):
                if _gap(b, o) <= gap:
                    out[i] = _union(o, b)
                    changed = True
                    break
            else:
                out.append(b)
        boxes = out
    return sorted(boxes, key=lambda b: (b[1], b[0]))


def _touches(box, mask: np.ndarray, pad: int) -> bool:
    h, w = mask.shape
    x0, y0 = max(0, int(box[0]) - pad), max(0, int(box[1]) - pad)
    x1, y1 = min(w, int(box[2]) + pad), min(h, int(box[3]) + pad)
    return x1 > x0 and y1 > y0 and bool(mask[y0:y1, x0:x1].any())


def _classify(added: int, removed: int) -> str:
    ratio = removed / max(1, added + removed)
    if ratio < REVDIFF_ADDED_MAX_RATIO:
        return "added"
    if ratio > REVDIFF_REMOVED_MIN_RATIO:
        return "removed"
    return "modified"


def _tags_within(words: list[Word], box) -> list[Tag]:
    x0, y0, x1, y1 = box
    return [t for t in tags_from_words(words)
            if x0 <= (t.box[0] + t.box[2]) / 2 <= x1
            and y0 <= (t.box[1] + t.box[3]) / 2 <= y1]


def _pair_renames(removed: list[str], added: list[str]):
    """Removed/added tags in one region that are the same item renamed:
    same function letters, or same number, or the only one of each."""
    removed, added = list(removed), list(added)
    pairs = []

    def key(t):
        m = re.match(r"^([A-Z]+)-(\d+)", t)
        return m.groups() if m else (None, None)

    for r in list(removed):
        for a in added:
            (rl, rn), (al, an) = key(r), key(a)
            if rl and (rl == al or rn == an):
                pairs.append([r, a])
                removed.remove(r)
                added.remove(a)
                break
    if len(removed) == 1 and len(added) == 1 and '"' not in removed[0] + \
            added[0]:
        pairs.append([removed.pop(), added.pop()])
    return removed, added, pairs


# What kind of item a tag is, from its ISA-5.1 letters.
_RELIEF = {"PSV", "PRV", "RV", "TSV", "PVSV", "BDV"}
_VALVE = {"HV", "XV", "FV", "LV", "PV", "TV", "MOV", "SDV", "ESDV", "BV",
          "GV"}
_EQUIPMENT = {"P": "pump", "E": "exchanger", "C": "column", "D": "drum",
              "T": "tank", "K": "compressor", "F": "furnace", "V": "vessel"}
ELEMENT_NOUN = {"relief": "relief device", "valve": "valve",
                "instrument": "instrument", "line": "line", "item": "item"}


def element_class(tag: str) -> str:
    """relief | valve | instrument | line | pump, exchanger, vessel... |
    item. Decided by the tag's letters alone."""
    if '"' in tag:
        return "line"
    m = re.match(r"^([A-Z]+)-", tag)
    if not m:
        return "item"
    letters = m.group(1)
    if letters in _RELIEF:
        return "relief"
    if letters in _VALVE:
        return "valve"
    if letters in _EQUIPMENT:
        return _EQUIPMENT[letters]
    return "instrument" if len(letters) >= 2 else "item"


def _noun(tag: str) -> str:
    cls = element_class(tag)
    return f"{ELEMENT_NOUN.get(cls, cls)} {tag}"


def _describe(ch: dict) -> str:
    """One line per change, e.g. 'Added relief device PSV-2142'."""
    bits = [f"{_noun(old)[0].upper()}{_noun(old)[1:]} renamed {new}"
            for old, new in ch["renamed"]]
    if ch["tags_added"]:
        bits.append("Added " + ", ".join(_noun(t) for t in ch["tags_added"]))
    if ch["tags_removed"]:
        bits.append("Removed " + ", ".join(_noun(t)
                                           for t in ch["tags_removed"]))
    if not bits:
        near = ", ".join(ch["context_tags"][:3])
        bits.append(f"Linework {ch['type']}" + (f" near {near}" if near
                                                  else ""))
    return "; ".join(bits)


# ---------------------------------------------------------------------------
# Overlay
# ---------------------------------------------------------------------------
COLOURS = {"added": (0, 150, 60), "removed": (205, 30, 30),
           "modified": (230, 130, 0), "title_block": (40, 90, 170)}


def _font(size: int):
    from PIL import ImageFont
    for name in ("arialbd.ttf", "DejaVuSans-Bold.ttf", "Arial Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _was_label(ch: dict) -> str:
    """What a modified callout says the item used to be."""
    olds = [old for old, _ in ch.get("renamed", [])] + \
        list(ch.get("tags_removed", []))
    return ("was " + ", ".join(olds)) if olds else "modified (Rev B shown)"


def render_overlay(ink_a, ink_b, added, removed, changes, title_box,
                   header: str, footer: list[str],
                   title_legend: list[str] | None = None):
    """Redline: unchanged ink grey, removed red, added green, a numbered
    callout per change, and a band under the sheet with the legend, the
    title-block changes and the provenance lines.

    Two places never show old and new ink on top of each other:
      * a modified change shows the Rev B render (new ink orange) with a
        "was FIC-2105" label beside it;
      * the title block is masked and outlined; its old -> new values are
        printed in a box in the band under it instead.
    Each change gets overlay_label and overlay_bbox_px (box + callout +
    label), which the MOC draft uses to crop its thumbnails."""
    from PIL import Image, ImageDraw
    h, w = ink_a.shape
    band = max(260, h // 9)
    img = np.full((h + band, w, 3), 255, np.uint8)
    view = img[:h]
    view[ink_a | ink_b] = (175, 180, 188)
    view[removed] = COLOURS["removed"]
    view[added] = COLOURS["added"]
    r = max(22, w // 130)
    pad = r // 2
    for ch in changes:
        if ch["type"] != "modified":
            continue
        x0, y0, x1, y1 = _clip((ch["bbox_px"][0] - pad,
                                ch["bbox_px"][1] - pad,
                                ch["bbox_px"][2] + pad,
                                ch["bbox_px"][3] + pad), (h, w))
        sub = view[y0:y1, x0:x1]
        sub[:] = 255
        sub[ink_b[y0:y1, x0:x1]] = (110, 115, 125)
        sub[added[y0:y1, x0:x1]] = COLOURS["modified"]
    if title_box:
        x0, y0, x1, y1 = title_box
        m = max(4, w // 600)      # the block's own rules go too
        view[max(0, y0 - m):y1 + m, max(0, x0 - m):x1 + m] = 255
    im = Image.fromarray(img)
    d = ImageDraw.Draw(im)
    lw = max(3, w // 900)
    f_num, f_txt = _font(max(22, w // 110)), _font(max(18, w // 170))
    for ch in changes:
        x0, y0, x1, y1 = ch["bbox_px"]
        col = COLOURS[ch["type"]]
        box = [x0 - pad, y0 - pad, x1 + pad, y1 + pad]
        d.rectangle(box, outline=col, width=lw)
        # Callout just outside the top-left corner, so it hides nothing.
        cx, cy = max(r, box[0] - r), max(r, box[1] - r)
        d.line([cx, cy, box[0], box[1]], fill=col, width=lw)
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col,
                  outline=(255, 255, 255), width=2)
        d.text((cx, cy), str(ch["id"]), fill=(255, 255, 255), font=f_num,
               anchor="mm")
        extent = [cx - r, cy - r, box[2], box[3]]
        ch["overlay_label"] = None
        if ch["type"] == "modified":
            label = _was_label(ch)
            tw = d.textlength(label, font=f_txt)
            lx = box[2] + r // 2
            if lx + tw + 12 > w:                      # no room: left side
                lx = box[0] - r // 2 - tw - 12
            ly = (box[1] + box[3]) // 2
            lb = [lx - 8, ly - r // 2 - 6, lx + tw + 8, ly + r // 2 + 6]
            d.rectangle(lb, fill=(255, 255, 255), outline=col, width=2)
            d.text((lx, ly), label, fill=col, font=f_txt, anchor="lm")
            ch["overlay_label"] = label
            extent = [min(extent[0], lb[0]), min(extent[1], lb[1]),
                      max(extent[2], lb[2]), max(extent[3], lb[3])]
        ch["overlay_bbox_px"] = [int(max(0, extent[0])),
                                 int(max(0, extent[1])),
                                 int(min(w, extent[2])),
                                 int(min(h, extent[3]))]
    if title_box:
        x0, y0, x1, y1 = title_box
        d.rectangle([x0 + lw, y0 + lw, x1 - lw, y1 - lw],
                    outline=COLOURS["title_block"], width=lw)
        d.text(((x0 + x1) // 2, (y0 + y1) // 2),
               "Title block masked: revision data in the box below",
               fill=COLOURS["title_block"], font=f_txt, anchor="mm")

    # Band. Top: header and colour legend (left), the title-block box
    # (right, under the title block). Bottom: provenance, full width.
    d.rectangle([0, h, w, h + band], fill=(240, 242, 245))
    line = max(34, w // 120)
    d.text((20, h + 14), header, fill=(20, 20, 20), font=f_num)
    items = [("added", "Added in the new revision"),
             ("removed", "Removed from the old revision"),
             ("modified", "Modified (new revision shown)"),
             ("title_block", "Title block (revision data, not a change)")]
    for i, (k, label) in enumerate(items):
        lx = 20 + (i % 2) * (w // 5)
        yy = h + 14 + line + 8 + (i // 2) * line
        d.rectangle([lx, yy + 4, lx + line // 2, yy + line // 2 + 4],
                    fill=COLOURS[k])
        d.text((lx + line // 2 + 14, yy), label, fill=(20, 20, 20),
               font=f_txt)
    if title_legend:
        bw = int(max(d.textlength(t, font=f_txt) for t in title_legend)) + 40
        bx1 = (title_box[2] if title_box else w) - 10
        bx0 = max(w // 2, bx1 - bw)
        by0 = h + 10
        d.rectangle([bx0, by0, bx1, by0 + 20 + line * len(title_legend)],
                    fill=(255, 255, 255), outline=COLOURS["title_block"],
                    width=lw)
        for i, t in enumerate(title_legend):
            d.text((bx0 + 20, by0 + 10 + i * line), t,
                   fill=COLOURS["title_block"] if i == 0 else (20, 20, 20),
                   font=f_txt)
    fy = h + band - 10 - 3 * line
    for i, text in enumerate(footer[:3]):
        d.text((20, fy + i * line), text, fill=(40, 40, 40), font=f_txt)
    return im


# ---------------------------------------------------------------------------
# The whole comparison
# ---------------------------------------------------------------------------
def _mm2_to_px(mm2: float, dpi: float) -> int:
    return int(mm2 * (dpi / 25.4) ** 2)


def _mm_to_px(v: float, dpi: float) -> int:
    return int(round(v * dpi / 25.4))


def _outdir() -> Path:
    p = Path(config.GENERATED) / "revdiff"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _clip(box, shape):
    h, w = shape
    return (max(0, int(box[0])), max(0, int(box[1])), min(w, int(box[2])),
            min(h, int(box[3])))


def compare(rev_a: str | Path, rev_b: str | Path, *, page_a: int = 1,
            page_b: int = 1, out_dir: str | Path | None = None,
            use_text_layer: bool = True, allow_different_drawing: bool =
            False, name_suffix: str = "", actor: str = "revdiff") -> dict:
    """Compare two revisions of one drawing. Returns the change list (also
    written to JSON next to the overlay PNG/PDF), or {"ok": False,
    "refused": True, "reason": ...} when the comparison can't be trusted.
    `name_suffix` (e.g. "_scan") is appended to the output file names."""
    from core import audit
    t0 = datetime.now()
    try:
        res = _compare(Path(rev_a), Path(rev_b), page_a, page_b,
                       Path(out_dir) if out_dir else _outdir(),
                       use_text_layer, allow_different_drawing, name_suffix)
    except RevDiffError as e:
        audit.log("revdiff.refused", {
            "rev_a": Path(rev_a).name, "rev_b": Path(rev_b).name,
            "reason": str(e),
            "alignment": {k: v for k, v in e.detail.items() if k != "tried"},
        }, actor=actor)
        return {"ok": False, "refused": True, "reason": str(e),
                "alignment": e.detail, "schema": SCHEMA}
    res["elapsed_s"] = round((datetime.now() - t0).total_seconds(), 2)
    Path(res["outputs"]["json"]).write_text(json.dumps(res, indent=2),
                                            encoding="utf-8")
    audit.log("revdiff.compare", {
        "rev_a": res["rev_a"]["file"], "rev_b": res["rev_b"]["file"],
        "sha256_a": res["rev_a"]["sha256"], "sha256_b": res["rev_b"]["sha256"],
        "drawing_no": res["rev_a"]["drawing_no"],
        "revisions": [res["rev_a"]["revision"], res["rev_b"]["revision"]],
        "alignment": {k: res["alignment"].get(k) for k in
                      ("method", "quality", "ink_overlap", "inliers")},
        "changes": len(res["changes"]),
        "types": [c["type"] for c in res["changes"]],
        "tag_diff": res["tag_diff"],
        "outputs": {k: Path(v).name for k, v in res["outputs"].items()},
    }, actor=actor)
    return res


def _compare(pa: Path, pb: Path, page_a: int, page_b: int, out: Path,
             use_text_layer: bool, allow_different_drawing: bool,
             name_suffix: str = "") -> dict:
    out.mkdir(parents=True, exist_ok=True)
    a = load(pa, page_a)
    b = load(pb, page_b)
    dpi = a.dpi
    ink_a = binarise(a.gray)
    title = find_title_block(ink_a)
    area = np.ones_like(ink_a)
    if title:
        x0, y0, x1, y1 = title
        area[y0:y1, x0:x1] = False
    tol = max(1, _mm_to_px(REVDIFF_TOLERANCE_MM, dpi))

    gray_b, H, quality = align(a, b, ink_a, area, tol)
    ink_b = binarise(gray_b)
    tol = diff_tolerance(ink_a, ink_b, tol, area)
    quality["diff_tolerance_px"] = tol

    # Title blocks: read both, compare drawing numbers.
    src_a = TextSource(a, a.gray, None, use_text_layer, dpi)
    src_b = TextSource(b, gray_b, H, use_text_layer, dpi)
    tb = {"bbox_px": list(title) if title else None}
    info_a = info_b = {"drawing_no": None, "revision": None, "date": None,
                       "status": None}
    if title:
        info_a = read_title_block(_as_lines(src_a.words(title)))
        info_b = read_title_block(_as_lines(src_b.words(title)))
    if (info_a.get("drawing_no") and info_b.get("drawing_no")
            and info_a["drawing_no"] != info_b["drawing_no"]
            and not allow_different_drawing):
        raise RevDiffError(
            f"Different drawing numbers in the title blocks: "
            f"{info_a['drawing_no']} vs {info_b['drawing_no']}. Refusing to "
            "compare two different drawings as revisions of one.",
            {**quality, "ok": False})

    # Difference with a positional tolerance.
    added = ink_b & ~_dilate(ink_a, tol)
    removed = ink_a & ~_dilate(ink_b, tol)
    min_px = REVDIFF_MIN_COMPONENT_PX
    comp_add = _components(added, min_px)
    comp_rem = _components(removed, min_px)
    # Keep only the pixels of surviving components (speckle filter).
    keep_add = np.zeros_like(added)
    keep_rem = np.zeros_like(removed)
    for x0, y0, x1, y1 in comp_add:
        keep_add[y0:y1, x0:x1] |= added[y0:y1, x0:x1]
    for x0, y0, x1, y1 in comp_rem:
        keep_rem[y0:y1, x0:x1] |= removed[y0:y1, x0:x1]
    added, removed = keep_add, keep_rem

    def in_title(box):
        if not title:
            return False
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        return title[0] <= cx <= title[2] and title[1] <= cy <= title[3]

    boxes = [bx for bx in comp_add + comp_rem]
    body = [bx for bx in boxes if not in_title(bx)]
    title_changed = any(in_title(bx) for bx in boxes)
    regions = merge_boxes(body, _mm_to_px(REVDIFF_MERGE_GAP_MM, dpi))
    min_region = _mm2_to_px(REVDIFF_MIN_REGION_MM2, dpi)
    margin = _mm_to_px(REVDIFF_OCR_MARGIN_MM, dpi)
    pad = max(2, tol)

    changes = []
    for box in regions:
        x0, y0, x1, y1 = box
        n_add = int(added[y0:y1, x0:x1].sum())
        n_rem = int(removed[y0:y1, x0:x1].sum())
        if n_add + n_rem < min_region:
            continue
        kind = _classify(n_add, n_rem)
        read_box = _clip((x0 - margin, y0 - margin, x1 + margin,
                          y1 + margin), ink_a.shape)
        # Read a wider window so a balloon half inside the margin is still
        # paired, then keep the tags centred inside the margin.
        wide = _clip((read_box[0] - margin, read_box[1] - margin,
                      read_box[2] + margin, read_box[3] + margin),
                     ink_a.shape)
        tags_a = _tags_within(src_a.words(wide), read_box)
        tags_b = _tags_within(src_b.words(wide), read_box)
        set_a = {t.tag for t in tags_a}
        set_b = {t.tag for t in tags_b}
        gone = sorted({t.tag for t in tags_a if t.tag not in set_b
                       and _touches(t.box, removed, pad)})
        new = sorted({t.tag for t in tags_b if t.tag not in set_a
                      and _touches(t.box, added, pad)})
        gone, new, renamed = _pair_renames(gone, new)
        changed = set(gone) | set(new) | {x for p in renamed for x in p}
        # Text beats pixel ratios: a renamed tag is a modification however
        # the glyph areas happen to balance, and so is new text replacing old.
        if renamed or (gone and new):
            kind = "modified"
        # The change region covers the whole of any tag that changed (a
        # one-digit rename otherwise boxes just the digit).
        for t in tags_a + tags_b:
            if t.tag in changed:
                box = _clip(_union(box, t.box), ink_a.shape)
        ch = {
            "id": len(changes) + 1,
            "type": kind,
            "bbox_px": [int(v) for v in box],
            "bbox_mm": [round(v * 25.4 / dpi, 1) for v in box],
            "added_px": n_add, "removed_px": n_rem,
            "tags_added": new, "tags_removed": gone, "renamed": renamed,
            "context_tags": sorted((set_a | set_b) - changed),
            "tags_rev_a": sorted(set_a), "tags_rev_b": sorted(set_b),
        }
        ch["summary"] = _describe(ch)
        changes.append(ch)

    # Whole-drawing tag diff, aggregated from the regions. A tag removed in
    # one region and added in another has moved.
    all_rem = [t for c in changes for t in c["tags_removed"]]
    all_add = [t for c in changes for t in c["tags_added"]]
    moved = sorted(set(all_rem) & set(all_add))
    tag_diff = {
        "added": sorted(set(all_add) - set(moved)),
        "removed": sorted(set(all_rem) - set(moved)),
        "renamed": [p for c in changes for p in c["renamed"]],
        "moved": moved,
    }
    warnings = []
    # Cross-check against full text layers when both drawings have one.
    if src_a.layer is not None and src_b.layer is not None:
        full_a = {t.tag for t in tags_from_words(
            [w for w in src_a.layer if not (title and in_title(w.box))])}
        full_b = {t.tag for t in tags_from_words(
            [w for w in src_b.layer if not (title and in_title(w.box))])}
        explained = set(tag_diff["added"]) | set(tag_diff["removed"]) | {
            x for p in tag_diff["renamed"] for x in p}
        for t in sorted((full_a ^ full_b) - explained):
            warnings.append(f"Tag {t} differs between the text layers but no "
                            "change region accounts for it.")
        tag_diff["text_layer_check"] = {"only_in_a": sorted(full_a - full_b),
                                        "only_in_b": sorted(full_b - full_a)}
    if src_a.kind == "ocr" or src_b.kind == "ocr":
        from core import extract
        if not extract.tesseract_available():
            warnings.append("Tesseract is not available: tags could not be "
                            "read, only the linework was compared.")
    if quality["quality"] == "fair":
        warnings.append(f"Alignment is only fair ({quality['ink_overlap']:.0%}"
                        " of linework agrees): check each change by eye.")

    if title:
        tb.update({"changed": title_changed,
                   "rev_a": info_a, "rev_b": info_b,
                   "legend": title_block_legend(info_a, info_b)})

    stem = (f"revdiff_{(info_a['drawing_no'] or pa.stem)}_"
            f"{info_a['revision'] or 'A'}-{info_b['revision'] or 'B'}_"
            f"{datetime.now():%Y%m%d_%H%M%S}{name_suffix}")
    stem = re.sub(r"[^A-Za-z0-9_\-]+", "_", stem)
    outputs = {"json": str(out / f"{stem}.json"),
               "overlay_png": str(out / f"{stem}_overlay.png"),
               "overlay_pdf": str(out / f"{stem}_overlay.pdf")}

    from core import audit
    head = (audit.verify().get("head_hash") or "")[:16]
    header = (f"{info_a['drawing_no'] or pa.name}  Rev "
              f"{info_a['revision'] or '?'} -> Rev {info_b['revision'] or '?'}")
    footer = [
        f"REDLINE (deterministic comparison) - {pa.name} vs {pb.name} - "
        f"{len(changes)} change(s) - alignment {quality['method']}, "
        f"{quality['quality']} ({quality['ink_overlap']:.1%} linework agrees)",
        f"sha256 A {a.sha256[:16]}  B {b.sha256[:16]}  |  audit head "
        f"{head or 'n/a'}  |  generated {datetime.now():%Y-%m-%d %H:%M} "
        "on-premise",
        "DRAFT FOR HUMAN REVIEW - no model decided what changed; verify "
        "every callout against both revisions.",
    ]
    im = render_overlay(ink_a, ink_b, added, removed, changes, title, header,
                        footer, tb.get("legend"))
    im.save(outputs["overlay_png"], dpi=(dpi, dpi), optimize=True)
    im.save(outputs["overlay_pdf"], "PDF", resolution=dpi)

    def side(s: Sheet, info: dict, src: TextSource) -> dict:
        h, w = s.gray.shape
        return {"file": s.path.name, "path": str(s.path), "page": s.page,
                "sha256": s.sha256, "kind": s.kind, "dpi": s.dpi,
                "size_px": [w, h], "text_source": src.kind, **info}

    return {
        "ok": True,
        "schema": SCHEMA,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "rev_a": side(a, info_a, src_a),
        "rev_b": side(b, info_b, src_b),
        "alignment": quality,
        "title_block": tb,
        "changes": changes,
        "tag_diff": tag_diff,
        "warnings": warnings,
        "params": {"max_tolerance_mm": REVDIFF_TOLERANCE_MM,
                   "tolerance_px": tol,
                   "merge_gap_mm": REVDIFF_MERGE_GAP_MM,
                   "min_region_mm2": REVDIFF_MIN_REGION_MM2,
                   "ocr_margin_mm": REVDIFF_OCR_MARGIN_MM},
        "outputs": outputs,
        "notice": NOTICE,
    }


def thumbnail(overlay_png: str | Path, bbox_px, *, margin_px: int = 120,
              max_side: int = 700) -> bytes:
    """A PNG crop of the overlay around one change (for the MOC draft)."""
    import io
    from PIL import Image
    with Image.open(overlay_png) as im:
        x0, y0, x1, y1 = bbox_px
        box = (max(0, x0 - margin_px), max(0, y0 - margin_px),
               min(im.width, x1 + margin_px), min(im.height, y1 + margin_px))
        crop = im.crop(box).convert("RGB")
    crop.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    crop.save(buf, "PNG")
    return buf.getvalue()


def load_changelist(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


__all__ = ["compare", "load", "binarise", "align", "tags_in_text",
           "tags_from_words", "merge_boxes", "find_title_block",
           "read_title_block", "thumbnail", "load_changelist", "RevDiffError"]
