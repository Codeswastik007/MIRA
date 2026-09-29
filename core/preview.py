"""
core/preview.py — show the cited source itself, not a paraphrase of it.

The chat panel's "Open <DOC>" buttons call render(citation, passage). The
page (or file) the citation points at is returned ready to display, with the
cited passage marked where it can be found:

  * PDF    -> the cited page rasterised with pypdfium2. The passage is found
              in the page's text layer and boxed. A scanned page has no text
              layer, so if Tesseract is available the passage is located with
              OCR word boxes instead.
  * image  -> the original image bytes, as-is.
  * text   -> TXT / MD / CSV as text; DOCX and XLSX as their extracted text
              (for a sheet citation, just that sheet). The passage is marked.

Contract (used by app.py):

    render(citation, passage="") -> {
        ok, error, kind ("pdf" | "image" | "text"),
        doc_id, filename, page, pages,
        located (bool), method (how the highlight was found, or why not),
        image (PNG/JPEG bytes, for pdf/image), text (str, for text),
        spans ([(start, end)] into text, for text)
    }
    describe(doc_id) -> {doc_id, title, filename, doc_type, pages, chunks}
    text_html(out) -> escaped HTML of a text result with the spans in <mark>

Files are found by name in config.DOCUMENTS / config.UPLOADS, never by the
absolute source_path stored in the index (the committed index carries paths
from another machine).
"""

from __future__ import annotations

import html
import io
import json
import re
from pathlib import Path
from typing import Any

import config
from core import kb

PDF_SCALE = 1.6                     # ~115 dpi: readable, not huge
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".gif"}
TEXT_EXT = {".txt", ".md", ".csv"}
EXTRACTED_EXT = {".docx", ".xlsx", ".xlsm"}
MAX_TEXT_CHARS = 60_000

_DOCID_RE = re.compile(r"^\s*([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)")
_PAGE_RE = re.compile(r"\bpp?\.\s*(\d+)(?:\s*-\s*(\d+))?")
_SHEET_RE = re.compile(r"sheet '([^']+)'")


# ---------------------------------------------------------------------------
# Resolving a citation to a file, a page and a passage
# ---------------------------------------------------------------------------
def _parse_citation(citation: str) -> dict:
    m = _DOCID_RE.match(citation or "")
    pm = _PAGE_RE.search(citation or "")
    sm = _SHEET_RE.search(citation or "")
    return {
        "doc_id": m.group(1) if m else "",
        "page_start": int(pm.group(1)) if pm else None,
        "page_end": int(pm.group(2) or pm.group(1)) if pm else None,
        "sheet": sm.group(1) if sm else None,
    }


def _manifest_entry(doc_id: str) -> dict:
    p = Path(config.DOCUMENTS) / "manifest.json"
    try:
        docs = json.loads(p.read_text(encoding="utf-8")).get("documents", [])
    except (OSError, json.JSONDecodeError):
        return {}
    return next((d for d in docs if d.get("doc_id") == doc_id), {})


def _filename_by_id(doc_id: str) -> str:
    """A not-yet-indexed file whose name yields this id the way kb derives
    ids for files the manifest has never seen (text before the first '_')."""
    if not doc_id:
        return ""
    for folder in (config.DOCUMENTS, config.UPLOADS):
        try:
            names = sorted(p.name for p in Path(folder).iterdir()
                           if p.is_file())
        except OSError:
            continue
        for name in names:
            if re.split(r"[_ ]", Path(name).stem)[0].upper() == doc_id:
                return name
    return ""


def _find_file(filename: str, fallback: str = "") -> Path | None:
    for folder in (config.DOCUMENTS, config.UPLOADS):
        p = Path(folder) / filename
        if filename and p.is_file():
            return p
    if fallback and Path(fallback).is_file():
        return Path(fallback)
    return None


def _passage_of(chunk: dict) -> str:
    body = chunk.get("body")
    if body:
        return body
    text = chunk.get("text") or ""
    if text.startswith("["):                  # "[DOC | title | page ...]"
        text = text.split("\n", 1)[1] if "\n" in text else ""
    return text


def _resolve(citation: str, passage: str) -> dict:
    cit = _parse_citation(citation)
    chunks = kb.chunks_by_citation(citation)
    chunk = chunks[0] if chunks else None
    doc_id = (chunk or {}).get("doc_id") or cit["doc_id"]
    filename = (chunk or {}).get("filename", "")
    if not filename:
        filename = next((d["filename"] for d in kb.documents()
                         if d["doc_id"] == doc_id), "") \
            or _manifest_entry(doc_id).get("filename", "") \
            or _filename_by_id(doc_id)
    if not passage and chunk:
        passage = _passage_of(chunk)
    return {
        "doc_id": doc_id, "filename": filename,
        "path": _find_file(filename, (chunk or {}).get("source_path", "")),
        "page_start": (chunk or {}).get("page_start") or cit["page_start"],
        "page_end": (chunk or {}).get("page_end") or cit["page_end"],
        "sheet": (chunk or {}).get("section") if (chunk or {}).get("kind")
        == "sheet" else cit["sheet"],
        "passage": passage or "",
    }


# ---------------------------------------------------------------------------
# Passage matching
# ---------------------------------------------------------------------------
def _snippets(passage: str, limit: int = 10) -> list[str]:
    """Distinctive, exact-looking fragments of the passage to search for.
    Table text was re-flowed into 'a | b | c' by extraction, so each cell is
    a candidate too."""
    out: list[str] = []
    for line in (passage or "").splitlines():
        for part in (line.split("|") if "|" in line else [line]):
            part = re.sub(r"\s+", " ", part).strip()
            if len(part) < 12 or set(part) <= set("-| "):
                continue
            out.append(part[:70])
            if len(out) >= limit:
                return out
    return out


def _tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9][a-z0-9.\-/]*", text.lower())
            if len(t) >= 3]


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------
def _draw_boxes(img, boxes: list[tuple[float, float, float, float]]):
    from PIL import Image, ImageDraw
    if not boxes:
        return img
    img = img.convert("RGBA")
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    for (x0, y0, x1, y1) in boxes:
        d.rectangle((x0 - 2, y0 - 2, x1 + 2, y1 + 2),
                    fill=(255, 214, 0, 90))
    img = Image.alpha_composite(img, overlay)
    x0 = min(b[0] for b in boxes) - 6
    y0 = min(b[1] for b in boxes) - 6
    x1 = max(b[2] for b in boxes) + 6
    y1 = max(b[3] for b in boxes) + 6
    ImageDraw.Draw(img).rectangle((x0, y0, x1, y1), outline=(200, 30, 30, 255),
                                  width=3)
    return img.convert("RGB")


def _pdf_text_boxes(page, textpage, passage: str) -> list[tuple]:
    _, height = page.get_size()
    boxes = []
    for snip in _snippets(passage):
        searcher = textpage.search(snip, match_case=False)
        hit = searcher.get_next()
        if not hit:
            continue
        start, count = hit
        for i in range(textpage.count_rects(start, count)):
            left, bottom, right, top = textpage.get_rect(i)
            boxes.append((left * PDF_SCALE, (height - top) * PDF_SCALE,
                          right * PDF_SCALE, (height - bottom) * PDF_SCALE))
    return boxes


def _ocr_boxes(img, passage: str) -> list[tuple]:
    """Locate the passage on a scanned page from Tesseract word boxes."""
    from core import extract
    if not extract.tesseract_available():
        return []
    import pytesseract
    data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
    words = [(w.lower().strip(".,:;()"), (data["left"][i], data["top"][i],
              data["left"][i] + data["width"][i],
              data["top"][i] + data["height"][i]))
             for i, w in enumerate(data["text"]) if w.strip()]
    want = _tokens(passage)[:40]
    if not words or len(want) < 3:
        return []
    wanted = set(want)
    # The window of the page's words that best overlaps the passage.
    span = min(len(want), len(words))
    best, best_i = 0, 0
    for i in range(0, len(words) - span + 1):
        score = sum(1 for w, _ in words[i:i + span] if w in wanted)
        if score > best:
            best, best_i = score, i
    if best < max(3, span // 3):
        return []
    return [box for w, box in words[best_i:best_i + span] if w in wanted]


def _render_pdf(r: dict) -> dict:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(r["path"]))
    try:
        pages = len(pdf)
        first = min(max(1, r["page_start"] or 1), pages)
        last = min(max(first, r["page_end"] or first), pages)
        candidates = list(range(first, last + 1))
        chosen, boxes, method = first, [], ""
        for n in candidates:
            page = pdf[n - 1]
            textpage = page.get_textpage()
            if textpage.count_chars() > 20:
                found = _pdf_text_boxes(page, textpage, r["passage"])
                method = "text layer search"
            else:
                img = page.render(scale=PDF_SCALE).to_pil()
                found = _ocr_boxes(img, r["passage"])
                method = ("OCR word boxes (scanned page)" if found else
                          "scanned page; passage not located (OCR unavailable"
                          " or no match)")
            if found:
                chosen, boxes = n, found
                break
        if not boxes and not method.startswith("scanned"):
            method = ("page shown; passage not found in its text layer"
                      if r["passage"] else "page shown (no passage given)")
        img = pdf[chosen - 1].render(scale=PDF_SCALE).to_pil()
    finally:
        pdf.close()
    img = _draw_boxes(img, boxes)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return {"kind": "pdf", "image": buf.getvalue(), "page": chosen,
            "pages": pages, "located": bool(boxes), "method": method}


def _render_image(r: dict) -> dict:
    return {"kind": "image", "image": r["path"].read_bytes(), "page": 1,
            "pages": 1, "located": False,
            "method": "original image, shown as-is"}


def _find_spans(text: str, passage: str) -> list[tuple[int, int]]:
    low = text.lower()
    spans = []
    for snip in _snippets(passage, limit=40):
        i = low.find(snip.lower())
        if i >= 0:
            spans.append((i, i + len(snip)))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(e, merged[-1][1]))
        else:
            merged.append((s, e))
    return merged


def _render_text(r: dict) -> dict:
    ext = r["path"].suffix.lower()
    if ext in TEXT_EXT:
        text = r["path"].read_text(encoding="utf-8", errors="replace")
        method = "plain text"
    else:
        from core import extract
        res = extract.extract(r["path"], allow_ocr=False, allow_vision=False)
        blocks = res["blocks"]
        if r["sheet"]:
            blocks = [b for b in blocks if b.get("section") == r["sheet"]] \
                or blocks
        text = "\n\n".join(b["text"] for b in blocks)
        method = f"text extracted from {ext.lstrip('.').upper()}"
    text = text[:MAX_TEXT_CHARS]
    spans = _find_spans(text, r["passage"])
    return {"kind": "text", "text": text, "spans": spans, "page": 1,
            "pages": 1, "located": bool(spans),
            "method": method + ("; passage marked" if spans else
                                "; passage not found in text")}


def render(citation: str, passage: str = "") -> dict[str, Any]:
    """Render the source a citation points at. Never raises."""
    base = {"ok": False, "error": None, "doc_id": "", "filename": "",
            "kind": None, "page": None, "pages": None, "located": False,
            "method": "", "image": None, "text": None, "spans": []}
    try:
        r = _resolve(citation, passage)
        base.update(doc_id=r["doc_id"], filename=r["filename"])
        if not r["doc_id"]:
            base["error"] = f"'{citation}' does not name a document."
            return base
        if r["path"] is None:
            base["error"] = (f"The file for {r['doc_id']} "
                             f"({r['filename'] or 'unknown file'}) is not in "
                             f"the corpus or uploads folder.")
            return base
        ext = r["path"].suffix.lower()
        if ext == ".pdf":
            base.update(_render_pdf(r))
        elif ext in IMAGE_EXT:
            base.update(_render_image(r))
        elif ext in TEXT_EXT | EXTRACTED_EXT:
            base.update(_render_text(r))
        else:
            base["error"] = f"No viewer for '{ext}' files."
            return base
        base["ok"] = True
    except Exception as exc:  # noqa: BLE001 - the viewer must not crash the page
        base["error"] = f"Could not render {citation}: " \
                        f"{type(exc).__name__}: {exc}"
    return base


def text_html(out: dict) -> str:
    """Escaped HTML for a text result, cited spans wrapped in <mark>."""
    text, parts, pos = out.get("text") or "", [], 0
    for s, e in out.get("spans") or []:
        parts.append(html.escape(text[pos:s]))
        parts.append(f'<mark id="cited">{html.escape(text[s:e])}</mark>')
        pos = e
    parts.append(html.escape(text[pos:]))
    return ('<div class="wb-sourcetext" style="white-space:pre-wrap;'
            'font-family:var(--mono);font-size:.76rem;max-height:560px;'
            'overflow:auto;border:1px solid var(--line);padding:.6rem;'
            'border-radius:3px">' + "".join(parts) + "</div>")


def describe(doc_id: str) -> dict:
    doc = next((d for d in kb.documents() if d["doc_id"] == doc_id), {})
    man = _manifest_entry(doc_id)
    return {"doc_id": doc_id,
            "title": doc.get("title") or man.get("title", ""),
            "filename": doc.get("filename") or man.get("filename", ""),
            "doc_type": doc.get("doc_type") or man.get("doc_type", ""),
            "pages": doc.get("pages"), "chunks": doc.get("chunks", 0)}
