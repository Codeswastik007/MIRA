"""
live_check.py — end-to-end check against the REAL local models.

    python scripts/live_check.py [--questions 5] [--skip vision,deliverables]

Unlike the pytest suite (which mocks Ollama), this drives the real agent,
router, sandbox, generators and vision model, on a throwaway copy of the
corpus (SIH_DATA_DIR), so the repo's own data/ is never touched:

  1. Golden document questions: the answer must contain the expected facts,
     cite sources, and every citation must verify against what was retrieved.
  2. A calculation through the approval gate and the sandbox (numbers are
     checked against a deterministic computation, not the model's word).
  3. A DOCX + XLSX deliverable request through the approval gate.
  4. Vision (granite3.2-vision:2b via the router) on the scanned handover log
     and on the P&ID, with field-level checks.

Prints PASS/FAIL with timings (and cold-start vs warm) per check, writes
live_check.json next to the throwaway data, and exits 0 only if all pass.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

VIB = [3.9, 4.0, 4.1, 4.6, 5.2, 6.4, 7.8, 9.6]          # VIB-CDU2-2026, P-2104B
GOLDEN_PICK = [0, 1, 3, 8, 6]   # reading, root cause, stock (2 hops), OCR log, HAZOP
FORCE: str | None = None        # --force-model: pin every agent check


def _setup() -> Path:
    data = Path(tempfile.mkdtemp(prefix="mira-live-"))
    shutil.copytree(ROOT / "data" / "documents", data / "documents")
    os.environ["SIH_DATA_DIR"] = str(data)
    os.environ.setdefault("ADMIN_PASSWORD", "live-check-only-9")
    sys.path.insert(0, str(ROOT))
    return data


def _drive(ag, question: str, *, approve: bool, max_gates: int = 4):
    """Ask, then approve (or reject) every gated tool call. Returns events."""
    events = ag.ask(question)
    gates = 0
    while ag.pending and gates < max_gates:
        gates += 1
        events += (ag.approve(actor="live-check") if approve
                   else ag.reject("live-check", "Live check: no side effects."))
    return events


def _answer(events) -> str:
    return next((e["text"] for e in reversed(events) if e["type"] == "answer"),
                "")


def _t(ag) -> dict:
    return dict(getattr(ag, "timing", {}) or {})


def check_questions(n: int) -> list[dict]:
    import agent as agent_mod
    from core import citecheck
    gold = json.loads((ROOT / "data" / "eval" / "golden_questions.json")
                      .read_text(encoding="utf-8"))["questions"]
    out = []
    for i in GOLDEN_PICK[:n]:
        q = gold[i]
        ag = agent_mod.Agent(actor="live-check", role="operator",
                             force_model=FORCE)
        t0 = time.time()
        events = _drive(ag, q["q"], approve=False)
        wall = round(time.time() - t0, 1)
        text = _answer(events)
        rep = citecheck.verify(text, ag.last_citations, require_citations=True)
        verified_docs = " ".join(v["matched"] for v in rep["verified"]).upper()
        missing_facts = [s for s in q["must_contain"]
                         if s.lower() not in text.lower()]
        missing_cites = [d for d in q["must_cite"]
                         if d.upper() not in verified_docs]
        ok = bool(text) and not missing_facts and not missing_cites \
            and rep["level"] == "ok"
        out.append({
            "check": f"Q: {q['q'][:60]}", "pass": ok, "wall_s": wall,
            "model": (ag.decision.model if ag.decision else None),
            "task": (ag.decision.task if ag.decision else None),
            "timing": _t(ag), "citation_check": rep["summary"],
            "detail": "" if ok else
            f"missing facts {missing_facts}; unverified/missing sources "
            f"{missing_cites}; {rep['summary']}"
            + ("" if text else f"; no answer: {events[-1].get('text', '')[:120]}"),
            "answer": text[:600]})
    return out


def check_calculation() -> dict:
    import numpy as np
    import agent as agent_mod
    mean = round(sum(VIB) / len(VIB), 2)
    slope = round(float(np.polyfit(range(len(VIB)), VIB, 1)[0]), 2)
    ag = agent_mod.Agent(actor="live-check", role="operator",
                         force_model=FORCE)
    q = ("Calculate the mean and the least-squares trend slope per month of "
         "these P-2104B overall vibration readings in mm/s: "
         + ", ".join(map(str, VIB)) + ". Use the Python calculation tool.")
    t0 = time.time()
    events = _drive(ag, q, approve=True)
    wall = round(time.time() - t0, 1)
    ran = [e for e in events if e["type"] == "tool_result"
           and e["name"] == "run_python_calculation"]
    gated = any(e["type"] == "approval_required" for e in events)
    result = ran[-1]["result"] if ran else {}
    text = _answer(events)
    blob = json.dumps(result.get("result")) + " " + (result.get("stdout") or "")
    import re
    nums = [float(x) for x in re.findall(r"-?\d+\.\d+|-?\d+", blob)]
    nums_ok = any(abs(n - mean) < 0.01 for n in nums) and \
        any(abs(n - slope) < 0.01 for n in nums)
    ok = bool(ran) and gated and result.get("ok") and nums_ok
    return {"check": "Calculation via approval gate + sandbox", "pass": ok,
            "wall_s": wall, "model": ag.decision.model if ag.decision else None,
            "task": ag.decision.task if ag.decision else None,
            "timing": _t(ag),
            "detail": "" if ok else
            f"gated={gated} ran={bool(ran)} sandbox_ok={result.get('ok')} "
            f"expected mean {mean} slope {slope}; got {blob[:160]} "
            f"{(result.get('error') or '')[:120]}",
            "answer": text[:400]}


def check_deliverables() -> dict:
    import agent as agent_mod
    ag = agent_mod.Agent(actor="live-check", role="operator",
                         force_model=FORCE)
    q = ("Create a Word report (docx) summarising the P-2104B vibration "
         "readings for 2026 against the 7.1 mm/s alert limit, citing the "
         "vibration log, and also an Excel workbook with the monthly "
         "readings table. Search the documents first.")
    t0 = time.time()
    events = _drive(ag, q, approve=True, max_gates=6)
    wall = round(time.time() - t0, 1)
    made = {e["result"].get("filename", "").rsplit(".", 1)[-1]: e["result"]
            for e in events if e["type"] == "tool_result"
            and e["name"] in ("generate_document", "generate_spreadsheet")
            and isinstance(e.get("result"), dict) and e["result"].get("ok")}
    gates = [e["name"] for e in events if e["type"] == "approval_required"]
    opened = {}
    if "docx" in made:
        from docx import Document
        opened["docx"] = "PROVENANCE" in "\n".join(
            p.text for p in Document(made["docx"]["path"]).paragraphs)
    if "xlsx" in made:
        import openpyxl
        opened["xlsx"] = "Provenance" in openpyxl.load_workbook(
            made["xlsx"]["path"]).sheetnames
    ok = opened.get("docx") and opened.get("xlsx") and len(gates) >= 2
    return {"check": "Deliverables DOCX + XLSX via approval gate",
            "pass": bool(ok), "wall_s": wall,
            "model": ag.decision.model if ag.decision else None,
            "task": ag.decision.task if ag.decision else None,
            "timing": _t(ag),
            "detail": "" if ok else f"approval gates {gates}; produced "
                                    f"{sorted(made)}; provenance {opened}",
            "files": {k: v["filename"] for k, v in made.items()}}


def check_vision() -> list[dict]:
    """core/vision.py on the real scans: OCR + tiled transcription by the
    routed vision model + routed field extraction. Also reports what the
    vision model manages on its own."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "eval_router", ROOT / "scripts" / "eval_router.py")
    ev = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ev)
    import config
    from core import vision
    tasks = [t for t in json.loads((ROOT / "data" / "eval" /
                                    "router_tasks.json").read_text(
        encoding="utf-8"))["extraction"] if t["task"] == "vision"]
    out = []
    for t in tasks:
        src = str(Path(config.DOCUMENTS) / t["source"])
        n = len(t["expected"])
        t0 = time.time()
        r = vision.extract_fields(src, t["prompt"], page=t.get("page", 1),
                                  actor="live-check")
        wall = round(time.time() - t0, 1)
        ok, missing = ev.fields_match(r.get("fields"), t["expected"])
        alone = vision.extract_fields(src, t["prompt"], page=t.get("page", 1),
                                      use_ocr=False, actor="live-check")
        ok_a, missing_a = ev.fields_match(alone.get("fields"), t["expected"])
        out.append({
            "check": f"Vision: {t['source']}", "pass": ok, "wall_s": wall,
            "model": r["reading"].get("vision_model"), "task": "vision",
            "fields": f"{n - len(missing)}/{n} (OCR + vision + "
                      f"{r.get('extraction_model')}); vision model alone "
                      f"{n - len(missing_a)}/{n}",
            "timings": r.get("timings"),
            "detail": ("" if ok else f"fields wrong/missing {missing}; got "
                       f"{json.dumps(r.get('fields'))[:200]}; ")
            + f"vision alone got {n - len(missing_a)}/{n}"})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--questions", type=int, default=5)
    ap.add_argument("--skip", default="")
    ap.add_argument("--force-model", default=None,
                    help="pin the agent checks to one registry model")
    args = ap.parse_args(argv)
    global FORCE
    FORCE = args.force_model
    skip = set(args.skip.split(",")) - {""}

    data = _setup()
    from core import netguard
    netguard.install()
    import config
    from core import extract, hardware, kb, llm, router
    print(f"Hardware: {hardware.detect().detail}")
    print(f"OCR: {'yes' if extract.tesseract_available() else 'NO'}")
    t0 = time.time()
    # Built the way a rebuild from the UI builds it (kb.rebuild): OCR plus
    # the vision pipeline for scanned pages, images and drawings.
    rep = kb.build_index(embed=True,
                         allow_vision=bool(config.INDEX_WITH_VISION))
    vis = [d["filename"] for d in rep["per_document"]
           if "vision" in d["extraction_paths"]]
    print(f"Index: {rep['documents']} files, {rep['chunks']} chunks, "
          f"embedded={rep['embedded']}, failed={len(rep['failed'])}, "
          f"vision-read={vis}, {time.time() - t0:.0f}s")

    d = router.route("doc_qa", need_tools=True, actor="live-check",
                     force=FORCE)
    w = llm.warmup(d.model) if d.model else {"ok": False, "error": d.why}
    print(f"Warm-up: {d.model} {w.get('load_s')} s load ({d.why[:120]})")

    results: list[dict] = []
    if "questions" not in skip:
        results += check_questions(args.questions)
    if "calculation" not in skip:
        results.append(check_calculation())
    if "deliverables" not in skip:
        results.append(check_deliverables())
    if "vision" not in skip:
        results += check_vision()

    print()
    for r in results:
        t = r.get("timing") or {}
        heat = ("" if not t else
                f" [{t.get('total_s')}s model, "
                f"{'cold ' + str(t.get('load_s')) + 's load' if t.get('cold') else 'warm'}, "
                f"{t.get('tokens_per_s')} tok/s]")
        print(f"{'PASS' if r['pass'] else 'FAIL'}  {r['wall_s']:6.1f}s  "
              f"{(r.get('model') or '-'):22} {r['check'][:62]}{heat}"
              + (f" [{r['fields']}]" if r.get("fields") else ""))
        if not r["pass"]:
            print(f"        {r['detail'][:300]}")
    passed = sum(r["pass"] for r in results)
    walls = [r["wall_s"] for r in results]
    print(f"\n{passed}/{len(results)} passed; median {statistics.median(walls)}s")
    out = data / "live_check.json"
    out.write_text(json.dumps(results, indent=2, default=str),
                   encoding="utf-8")
    print(f"Details: {out}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
