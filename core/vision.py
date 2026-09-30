"""
core/vision.py — read a scanned page, drawing or photo, and pull fields out.

What the first live run showed (granite3.2-vision:2b on this corpus):
  * Asked for JSON directly, it answered as if it had not seen the image.
  * On a whole page, small print (a drawing's title block, a handwritten log)
    is lost at the model's input resolution; it looped repeating lines.
  * Even when it reads, digits drift: "9.4 mm/s" came back as "8 4 ton's",
    "Plan 52" as "Plan S2". Tesseract read those correctly.

So reading is a pipeline, each part doing what it is good at:
  1. OCR (Tesseract, deterministic) for exact characters, if available.
  2. The routed vision model transcribes overlapping TILES of the image
     (bands for a tall scan, a 2x2 grid for a drawing), which keeps small
     print at a resolution it can read; repeat_penalty stops the loops.
  3. Fields are extracted by the routed text model (task "extraction") in
     Ollama's JSON mode, from both readings, told to prefer what they agree
     on and never to guess.

Every model call is routed (core/router.py), so every decision is audited.
"""

from __future__ import annotations

import base64
import io
import json
import re
import time
from pathlib import Path
from typing import Any

TRANSCRIBE_PROMPT = (
    "Transcribe all the text in this image exactly as written, line by line, "
    "including tables, handwriting, labels and any title block. Do not "
    "summarise, do not describe the picture, and do not repeat lines.")


def load_image(path: str | Path, page: int = 1, scale: float = 1.5):
    """A PIL image of an image file or one PDF page."""
    from PIL import Image
    p = Path(path)
    if p.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(p))
        try:
            return pdf[page - 1].render(scale=scale).to_pil().convert("RGB")
        finally:
            pdf.close()
    return Image.open(p).convert("RGB")


def tiles(img, overlap: float = 0.08) -> list:
    """Overlapping crops: 3 horizontal bands for a portrait page, a 2x2 grid
    for a landscape drawing."""
    w, h = img.size
    rows, cols = (3, 1) if h > w * 1.15 else (2, 2)
    out = []
    for r in range(rows):
        for c in range(cols):
            x0 = max(0, int((c / cols - overlap) * w))
            x1 = min(w, int(((c + 1) / cols + overlap) * w))
            y0 = max(0, int((r / rows - overlap) * h))
            y1 = min(h, int(((r + 1) / rows + overlap) * h))
            out.append(img.crop((x0, y0, x1, y1)))
    return out


def _b64(img) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


# granite3.2-vision:2b sometimes answers a tile as if it had no image
# ("To proceed with your request, I need an image to analyze..."). That is
# not a reading of the page and must never be indexed or extracted from.
_REFUSAL = re.compile(
    r"(need (an|the|to see the|to see an) image|upload (the|an) image|"
    r"need to see it|provide (a|the) link|(can(no|')t|unable to) (see|view|"
    r"access) (the|an|this) image|no image (was|has been) (provided|"
    r"attached|uploaded)|as an ai\b|is depicted below)", re.I)


def is_refusal(text: str) -> bool:
    return bool(_REFUSAL.search(text or ""))


_WORD = re.compile(r"[a-z0-9][a-z0-9\-./]*[a-z0-9]|[a-z0-9]", re.I)


def _words(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text or "") if len(w) >= 2]


def novel_lines(vision_text: str, ocr_text: str,
                max_known: float = 0.6) -> str:
    """The lines of a vision transcription that add something the OCR text
    of the same page does not already have. A line is dropped when it is a
    refusal, repeats an earlier line, has fewer than 2 words, or when more
    than `max_known` of its words already appear in the OCR text (a copy -
    often a misread copy - of a line OCR read). With no OCR text, every
    non-refusal, non-repeated line is kept."""
    known = set(_words(ocr_text))
    seen: set[str] = set()
    keep = []
    for line in (vision_text or "").splitlines():
        words = _words(line)
        key = " ".join(words)
        if len(words) < 2 or key in seen or is_refusal(line):
            continue
        seen.add(key)
        if known and sum(w in known for w in words) / len(words) > max_known:
            continue
        keep.append(line.strip())
    return "\n".join(keep)


def transcribe(img, *, model: str | None = None, actor: str = "vision"
               ) -> dict:
    """Tiled transcription by the routed (or given) vision model."""
    from core import llm, router
    route = None
    if not model:
        d = router.route("vision", actor=actor)
        model, route = d.model, d.brief()
        if not model:
            return {"ok": False, "text": "", "model": None, "route": route,
                    "error": d.why, "elapsed_s": 0.0}
    t0 = time.time()
    parts = []
    for tile in tiles(img):
        r = llm.chat([{"role": "user", "content": TRANSCRIBE_PROMPT,
                       "images": [_b64(tile)]}], model=model,
                     temperature=0.0, num_predict=800,
                     extra_options={"repeat_penalty": 1.2})
        text = (r.get("content") or "").replace("<doc>", "") \
            .replace("</doc>", "").strip()
        if text and text.lower() != "unanswerable" and not is_refusal(text):
            parts.append(text)
    return {"ok": bool(parts), "text": "\n".join(parts), "model": model,
            "route": route, "error": None if parts else
            "the vision model returned no text",
            "elapsed_s": round(time.time() - t0, 1)}


def ocr(img) -> str:
    from core import extract
    if not extract.tesseract_available():
        return ""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return extract._ocr_bytes(buf.getvalue())


def read(path: str | Path, page: int = 1, *, vision_model: str | None = None,
         use_ocr: bool = True, actor: str = "vision") -> dict:
    """Both readings of one page: {ocr, vision, vision_model, route,
    timings}."""
    img = load_image(path, page)
    t0 = time.time()
    ocr_text = ocr(img) if use_ocr else ""
    t_ocr = round(time.time() - t0, 1)
    v = transcribe(img, model=vision_model, actor=actor)
    return {"ocr": ocr_text, "vision": v["text"], "vision_ok": v["ok"],
            "vision_model": v["model"], "route": v["route"],
            "error": v["error"],
            "timings": {"ocr_s": t_ocr, "vision_s": v["elapsed_s"]}}


def extract_fields(path: str | Path, instruction: str, *, page: int = 1,
                   vision_model: str | None = None,
                   extraction_model: str | None = None,
                   use_ocr: bool = True, actor: str = "vision") -> dict:
    """Read a page (OCR + tiled vision) and return the fields asked for in
    `instruction` as a dict, with where each reading came from."""
    from core import llm, router
    reading = read(path, page, vision_model=vision_model, use_ocr=use_ocr,
                   actor=actor)
    if not reading["ocr"].strip() and not reading["vision"].strip():
        return {"ok": False, "fields": None, "reading": reading,
                "error": reading["error"] or "nothing could be read"}
    ext_route = None
    if not extraction_model:
        d = router.route("extraction", actor=actor)
        extraction_model, ext_route = d.model, d.brief()
        if not extraction_model:
            return {"ok": False, "fields": None, "reading": reading,
                    "error": d.why}
    prompt = (
        f"{instruction}\n\nYou are given two independent readings of the "
        f"same page. OCR is exact about characters but can garble layout; "
        f"the vision transcription keeps layout but can misread digits. "
        f"Where they disagree, prefer the value that appears in the OCR "
        f"reading. Use only values that appear in the readings; if a value "
        f"is not there, use an empty string. Reply with JSON only.\n\n"
        f"--- OCR reading ---\n{reading['ocr'][:5000] or '(none)'}\n\n"
        f"--- Vision transcription ({reading['vision_model']}) ---\n"
        f"{reading['vision'][:5000] or '(none)'}")
    t0 = time.time()
    r = llm.chat([{"role": "user", "content": prompt}],
                 model=extraction_model, temperature=0.0, num_predict=400,
                 json_mode=True)
    try:
        fields = json.loads(r.get("content") or "")
    except json.JSONDecodeError:
        fields = None
    return {"ok": isinstance(fields, dict), "fields": fields,
            "reading": reading, "extraction_model": extraction_model,
            "extraction_route": ext_route,
            "timings": {**reading["timings"],
                        "extraction_s": round(time.time() - t0, 1)},
            "error": None if isinstance(fields, dict) else
            "the extraction model did not return JSON"}
