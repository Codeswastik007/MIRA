"""
eval_router.py — the router scorecard.

    python scripts/eval_router.py [--modes routed,forced] [--models a,b]
                                  [--categories doc_qa,code,extraction,vision]
                                  [--limit N] [--no-embed]

Runs a task suite in two kinds of mode:
  routed          every task goes to the model the router picks
  forced:<tag>    every task goes to that one registry model - if it is
                  installed and CAN do the task; otherwise the task is
                  "not applicable" for it (never counted as a failure)

Suite
  doc_qa      the 15 golden questions (data/eval/golden_questions.json):
              pass = the answer contains every must_contain string and the
              agent retrieved every must_cite document
  code        6 functions (data/eval/router_tasks.json): pass = the hidden
              unit tests, which the model never sees, all pass in the sandbox
  extraction  2 tasks on OCR text of the scanned log / the drawing
  vision      2 tasks on the page images themselves
              pass = every expected field value appears in the model's JSON

Records per mode: pass rate (overall and per category), median latency and
peak model memory (sampled from Ollama /api/ps), plus the model tags and
digests used. A registry model that is not installed is marked "not run".
Results go to data/scorecards/ (the app's Models page shows latest.json).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CATEGORIES = ("doc_qa", "code", "extraction", "vision")


# ---------------------------------------------------------------------------
# Suite
# ---------------------------------------------------------------------------
def load_suite(categories=CATEGORIES, limit: int | None = None) -> list[dict]:
    import config
    tasks: list[dict] = []
    gold = json.loads((ROOT / "data" / "eval" / "golden_questions.json")
                      .read_text(encoding="utf-8"))["questions"]
    extra = json.loads((ROOT / "data" / "eval" / "router_tasks.json")
                       .read_text(encoding="utf-8"))
    if "doc_qa" in categories:
        for i, q in enumerate(gold[:limit] if limit else gold, 1):
            tasks.append({"id": f"doc_qa_{i:02d}", "category": "doc_qa",
                          "task": "doc_qa", **q})
    if "code" in categories:
        code = extra["code"][:limit] if limit else extra["code"]
        tasks += [{"category": "code", "task": "code", **t} for t in code]
    for cat in ("extraction", "vision"):
        if cat in categories:
            items = [t for t in extra["extraction"] if t["task"] == cat]
            tasks += [{"category": cat, **t}
                      for t in (items[:limit] if limit else items)]
    for t in tasks:
        if "source" in t:
            t["source_path"] = str(Path(config.DOCUMENTS) / t["source"])
    return tasks


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
_CODE_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.S)


def extract_code(text: str) -> str:
    blocks = _CODE_RE.findall(text or "")
    return (max(blocks, key=len) if blocks else (text or "")).strip()


def parse_json(text: str) -> dict | None:
    text = text or ""
    for candidate in [*re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text,
                                  re.S),
                      *re.findall(r"\{.*\}", text, re.S)]:
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _norm(s) -> str:
    return re.sub(r"\s+", "", str(s)).lower()


def fields_match(got: dict | None, expected: dict) -> tuple[bool, list[str]]:
    """Every expected value must appear inside the model's value for that
    key (case- and whitespace-insensitive)."""
    if not got:
        return False, list(expected)
    got_n = {_norm(k): _norm(v) for k, v in got.items()}
    missing = [k for k, v in expected.items()
               if _norm(v) not in got_n.get(_norm(k), "")]
    return not missing, missing


_OCR_CACHE: dict[str, str] = {}


def ocr_text(path: str) -> str:
    """OCR/native text of a document (cached). '' if OCR is unavailable."""
    if path not in _OCR_CACHE:
        from core import extract
        res = extract.extract(path, allow_vision=False)
        _OCR_CACHE[path] = "\n".join(b["text"] for b in res["blocks"])
    return _OCR_CACHE[path]


def page_image(path: str, page: int = 1) -> str:
    """A PNG of the task's source to show a vision model (temp file)."""
    p = Path(path)
    if p.suffix.lower() != ".pdf":
        return str(p)
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(str(p))
    try:
        img = pdf[page - 1].render(scale=2.0).to_pil()
    finally:
        pdf.close()
    out = Path(tempfile.mkdtemp(prefix="mira-eval-img-")) / f"{p.stem}_p{page}.png"
    img.save(out)
    return str(out)


class MemorySampler:
    """Polls Ollama /api/ps and keeps the peak total size of loaded models."""

    def __init__(self, interval: float = 0.5):
        self.interval, self.peak_gb = interval, 0.0
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        from core import llm
        while not self._stop.is_set():
            try:
                ps = llm._get("/api/ps", timeout=3)
                gb = sum(m.get("size", 0) for m in ps.get("models", [])) / 1e9
                self.peak_gb = max(self.peak_gb, gb)
            except Exception:  # noqa: BLE001
                pass
            self._stop.wait(self.interval)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join(timeout=5)


# ---------------------------------------------------------------------------
# Running one task
# ---------------------------------------------------------------------------
def _decision(task: dict, forced: str | None, need_tools: bool):
    from core import router
    return router.route(task["task"], need_tools=need_tools, force=forced,
                        actor="eval")


def run_doc_qa(task: dict, forced: str | None) -> dict:
    import agent as agent_mod
    ag = agent_mod.Agent(force_model=forced, actor="eval",
                         role="operator")
    events = ag.ask(task["q"])
    guard = 0
    while ag.pending and guard < 4:              # the suite has no side effects
        events += ag.reject("eval", "Evaluation run: no code or files.")
        guard += 1
    d = ag.decision
    if not d or not d.model:
        return {"status": "n/a", "model": None,
                "detail": d.why if d else "no decision"}
    answer = next((e["text"] for e in reversed(events)
                   if e["type"] == "answer"), "")
    cites = " ".join(ag.last_citations).upper()
    missing_facts = [s for s in task["must_contain"]
                     if s.lower() not in answer.lower()]
    missing_docs = [c for c in task["must_cite"] if c.upper() not in cites]
    ok = bool(answer) and not missing_facts and not missing_docs
    return {"status": "pass" if ok else "fail", "model": d.model,
            "detail": "" if ok else
            f"missing facts {missing_facts}, missing sources {missing_docs}"
            + ("" if answer else "; no answer produced"),
            "answer": answer[:500], "citations": ag.last_citations[:10]}


def run_code(task: dict, forced: str | None) -> dict:
    from core import llm, sandbox
    d = _decision(task, forced, need_tools=False)
    if not d.model:
        return {"status": "n/a", "model": None, "detail": d.why}
    reply = llm.chat([
        {"role": "system", "content": "You are a careful Python programmer. "
         "Reply with exactly one ```python code block containing the "
         "function and nothing else. Standard library only."},
        {"role": "user", "content": task["prompt"]}],
        model=d.model, num_predict=700, temperature=0.0)
    code = extract_code(reply.get("content", ""))
    r = sandbox.run(code + "\n\n" + task["hidden_tests"]
                    + "\nresult = 'PASS'", timeout=30)
    ok = r.get("result") == "PASS"
    return {"status": "pass" if ok else "fail", "model": d.model,
            "detail": "" if ok else (r.get("error") or "wrong result")[:200]}


def run_extraction(task: dict, forced: str | None) -> dict:
    from core import llm
    text = ocr_text(task["source_path"])
    if not text.strip():
        return {"status": "not run", "model": None,
                "detail": "no OCR text (is Tesseract installed?)"}
    d = _decision(task, forced, need_tools=False)
    if not d.model:
        return {"status": "n/a", "model": None, "detail": d.why}
    reply = llm.chat([{"role": "user",
                       "content": f"{task['prompt']}\n\n---\n{text[:6000]}"}],
                     model=d.model, num_predict=400, temperature=0.0)
    ok, missing = fields_match(parse_json(reply.get("content", "")),
                               task["expected"])
    return {"status": "pass" if ok else "fail", "model": d.model,
            "detail": "" if ok else f"missing/wrong fields {missing}"}


def run_vision(task: dict, forced: str | None) -> dict:
    """The production pipeline (core/vision.py): OCR + tiled transcription
    by the vision model under test + routed text-model field extraction.
    Also records what the vision model gets on its own (no OCR), so the
    scorecard shows how much each part contributes."""
    from core import vision
    d = _decision(task, forced, need_tools=False)
    if not d.model:
        return {"status": "n/a", "model": None, "detail": d.why}
    page = task.get("page", 1)
    r = vision.extract_fields(task["source_path"], task["prompt"], page=page,
                              vision_model=d.model, actor="eval")
    ok, missing = fields_match(r.get("fields"), task["expected"])
    alone = vision.extract_fields(task["source_path"], task["prompt"],
                                  page=page, vision_model=d.model,
                                  use_ocr=False, actor="eval")
    ok_alone, missing_alone = fields_match(alone.get("fields"),
                                           task["expected"])
    n = len(task["expected"])
    return {"status": "pass" if ok else "fail", "model": d.model,
            "vision_only_fields": f"{n - len(missing_alone)}/{n}",
            "pipeline_fields": f"{n - len(missing)}/{n}",
            "detail": ("" if ok else f"missing/wrong fields {missing}; ")
            + f"vision model alone {n - len(missing_alone)}/{n} fields"}


RUNNERS = {"doc_qa": run_doc_qa, "code": run_code,
           "extraction": run_extraction, "vision": run_vision}


def run_mode(suite: list[dict], forced: str | None) -> dict:
    results = []
    with MemorySampler() as mem:
        for task in suite:
            t0 = time.time()
            try:
                r = RUNNERS[task["category"]](task, forced)
            except Exception as exc:  # noqa: BLE001 - a crash is a failure
                r = {"status": "fail", "model": None,
                     "detail": f"{type(exc).__name__}: {exc}"[:200]}
            r.update(id=task["id"], category=task["category"],
                     latency_s=round(time.time() - t0, 2))
            results.append(r)
            print(f"  {r['status']:8} {task['id']:24} {r.get('model') or '-':28}"
                  f" {r['latency_s']:6.1f}s {r.get('detail', '')[:70]}")
    ran = [r for r in results if r["status"] in ("pass", "fail")]
    by_cat = {}
    for cat in CATEGORIES:
        rc = [r for r in ran if r["category"] == cat]
        if any(r["category"] == cat for r in results):
            by_cat[cat] = {"run": len(rc),
                           "passed": sum(r["status"] == "pass" for r in rc)}
    lat = [r["latency_s"] for r in ran]
    return {
        "status": "run" if ran else "nothing applicable",
        "summary": {
            "run": len(ran),
            "passed": sum(r["status"] == "pass" for r in ran),
            "pass_rate": (sum(r["status"] == "pass" for r in ran) / len(ran)
                          if ran else None),
            "median_latency_s": round(statistics.median(lat), 2)
            if lat else None,
            "peak_memory_gb": round(mem.peak_gb, 2),
            "not_applicable": sum(r["status"] == "n/a" for r in results),
            "not_run": sum(r["status"] == "not run" for r in results),
            "by_category": by_cat,
        },
        "tasks": results,
    }


# ---------------------------------------------------------------------------
# Doc Q&A needs an index: build a fresh one in a temp folder
# ---------------------------------------------------------------------------
def prepare_index(embed: bool) -> dict:
    import config
    from core import extract, kb
    tmp = Path(tempfile.mkdtemp(prefix="mira-eval-index-"))
    kb.CHUNKS_FILE = tmp / "chunks.json"
    kb.VECTORS_FILE = tmp / "vectors.npy"
    kb.META_FILE = tmp / "index_meta.json"
    kb._LOADED = False
    paths = sorted(p for p in Path(config.DOCUMENTS).iterdir()
                   if p.suffix.lower() in extract.SUPPORTED)
    rep = kb.build_index(paths, embed=embed)
    return {"documents": rep["documents"], "chunks": rep["chunks"],
            "embedded": rep["embedded"], "failed": rep["failed"]}


# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Router scorecard")
    ap.add_argument("--modes", default="routed,forced")
    ap.add_argument("--models", default="",
                    help="comma-separated registry tags for forced mode "
                         "(default: every registry model)")
    ap.add_argument("--categories", default=",".join(CATEGORIES))
    ap.add_argument("--limit", type=int, default=None,
                    help="at most N tasks per category")
    ap.add_argument("--no-embed", action="store_true")
    args = ap.parse_args(argv)

    from core import netguard
    netguard.install()
    from core import hardware, llm, registry, router, scorecard

    cats = [c for c in args.categories.split(",") if c in CATEGORIES]
    modes = set(args.modes.split(","))
    suite = load_suite(cats, args.limit)
    health = llm.health()
    router.invalidate_cache()
    reg = registry.load()
    installed = router._installed_names(reg, health.get("models") or [])
    details = {m["name"]: m for m in health.get("model_details") or []}
    wanted = [t.strip() for t in args.models.split(",") if t.strip()]
    forced_specs = [m for m in reg.models if not wanted or m.tag in wanted]

    hw = hardware.detect()
    print(f"Hardware: {hw.profile} - {hw.detail}")
    print(f"Ollama: {'reachable' if health.get('reachable') else 'NOT reachable'}"
          f"; installed registry models: {', '.join(installed) or 'none'}")

    index = None
    if "doc_qa" in cats and health.get("reachable"):
        print("Building a fresh index for the document Q&A tasks ...")
        index = prepare_index(embed=not args.no_embed)

    results: dict[str, dict] = {}
    if "routed" in modes:
        print("\n== routed ==")
        results["routed"] = (run_mode(suite, None) if health.get("reachable")
                             else {"status": "not run",
                                   "reason": "Ollama not reachable"})
    if "forced" in modes:
        for spec in forced_specs:
            name = f"forced:{spec.tag}"
            if not health.get("reachable"):
                results[name] = {"status": "not run",
                                 "reason": "Ollama not reachable",
                                 "model": spec.tag}
            elif spec.tag not in installed:
                results[name] = {"status": "not run",
                                 "reason": f"not installed (ollama pull "
                                           f"{spec.tag}, {spec.download_gb:g} "
                                           f"GB)", "model": spec.tag}
            else:
                print(f"\n== {name} ==")
                results[name] = {**run_mode(suite, spec.tag),
                                 "model": installed[spec.tag]}

    card = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "hardware": hw.as_dict(),
        "headroom_at_start": hardware.headroom(health.get("resident")),
        "ollama_reachable": bool(health.get("reachable")),
        "ollama_version": health.get("version"),
        "registry": str(registry.path()),
        "models": [{
            "tag": m.tag, "installed_as": installed.get(m.tag),
            "digest": (details.get(installed.get(m.tag)) or {}).get("digest"),
            "size_gb": (details.get(installed.get(m.tag)) or {}).get("size_gb"),
            "capabilities": sorted(m.capabilities),
            "runs_here": router.hardware_fit(m, hw),
        } for m in reg.models],
        "unregistered_installed": sorted(
            n for n in health.get("models") or []
            if not reg.match_installed(n)),
        "index": index,
        "suite": {"total": len(suite),
                  **{c: sum(t["category"] == c for t in suite)
                     for c in cats}},
        "modes": results,
    }
    path = scorecard.save(card)
    print(f"\nScorecard written to {path}")
    for row in scorecard.summary_rows(card):
        print("  " + " | ".join(f"{k}: {v}" for k, v in row.items()
                                if v not in (None, "")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
