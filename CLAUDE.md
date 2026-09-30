# CLAUDE.md — MIRA (SIH26117, MRPL Sovereign AI Workbench)

On-premise, air-gapped agentic document workbench. Streamlit UI → `agent.py`
tool loop → `core/*` engine → Ollama on loopback. See `STATE.md` for the
current audit (what works, what's broken, requirement traceability).

## Run

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
```

External runtimes (install once, while online):
- Ollama (serves on `127.0.0.1:11434`). Which models to pull depends on the hardware: the Models page (or `router.recommend()`) says. The reference laptop (RTX 3050 6 GB, 16 GB RAM, Windows) has `llama3.2:3b`, `qwen2.5:7b-instruct` (and alias `qwen2.5:7b`), `qwen2.5-coder:7b`, `granite3.2-vision:2b` and `nomic-embed-text`. On it, Ollama can put at most ~4.3 GB of a model on the GPU, so **7B models always split** across GPU+RAM (~18 tok/s). The router therefore sends document Q&A to `llama3.2:3b` (fully on GPU, ~60 tok/s) and uses the 7B coder only for code/calculation. The calibration is `ROUTER_RESERVE_VRAM_GB` (1.2 GB on Windows, `SIH_VRAM_RESERVE_GB` to override). A browser running on the NVIDIA GPU (Brave did) takes ~1 GB more; set it to the integrated GPU in Windows graphics settings.
- Tesseract OCR 5.4 (Windows: UB-Mannheim build at `C:\Program Files\Tesseract-OCR\tesseract.exe`). Pass the full path in `SIH_TESSERACT_CMD` rather than relying on PATH; if it's set, `launch.py` refuses to start unless it points at a working tesseract.

```bash
ollama serve
```

Before a demo (moves runtime data to `data/_reset_backups/`, rebuilds the index and fails loudly on any unparseable file, seeds admin, prints READY / NOT READY):

```bash
.venv/Scripts/python scripts/demo_reset.py
```

Start the app. **Always use the launcher, never `streamlit run app.py`**: it installs netguard before Streamlit is imported and refuses to start on a bad `ADMIN_PASSWORD`, `SIH_TESSERACT_CMD` or `.streamlit/config.toml`.

```bash
.venv/Scripts/python launch.py
```

- `ADMIN_PASSWORD` is required (8+ chars, not a placeholder). It seeds the `admin` account only when `data/accounts.db` has no admin (the DB is local, never committed).
- `.venv/Scripts/python launch.py --check` runs the preflight only.
- Regenerate the synthetic corpus: `.venv/Scripts/python scripts/make_corpus.py`

## Test / self-checks

```bash
.venv/Scripts/python -m pip install -r requirements-dev.txt
```

```bash
.venv/Scripts/python -m pytest
```

The pytest suite (`tests/`) needs no LLM. It runs against a throwaway `SIH_DATA_DIR`, and UI flows are driven through Streamlit's `AppTest`. Every fix ships with a regression test there.

Retrieval eval (needs Ollama + `nomic-embed-text`; Tesseract for the scanned docs):

```bash
.venv/Scripts/python scripts/eval_retrieval.py
```

Live end-to-end check against the REAL models (5 golden questions with verified citations, a sandbox calculation and a DOCX+XLSX deliverable through the approval gate, vision on the scanned log and the P&ID). It runs on a throwaway data dir and exits 0 only if everything passes; `--force-model <tag>` pins the agent checks:

```bash
.venv/Scripts/python scripts/live_check.py
```

Router scorecard (routed + every registry model forced; uninstalled ones are marked "not run"; results go to `data/scorecards/latest.json` and the Models page):

```bash
.venv/Scripts/python scripts/eval_router.py
```

Built-in runtime self-checks:

```bash
.venv/Scripts/python -c "from core import netguard; netguard.install(); print(netguard.self_test()['passed'])"
```

```bash
.venv/Scripts/python -c "from core import sandbox; r=sandbox.self_test(); print(r['passed'])"
```

```bash
.venv/Scripts/python -c "from core import audit; print(audit.verify())"
```

- Eval set: `data/eval/golden_questions.json` (15 questions: `must_cite` / `must_contain`). `scripts/eval_retrieval.py` scores retrieval only; there's no answer-level runner yet. The root `golden_questions.json` is a stale placeholder.
- Running the app appends to files under `data/` (audit log, chats DB, index, generated), some of which are still tracked. Run experiments with `SIH_DATA_DIR` pointing elsewhere, or revert `data/` before committing.

## Directory map

| Path | What |
|---|---|
| `launch.py` | The entry point: netguard first, preflight (`core/preflight.py`), then Streamlit in-process on 127.0.0.1. |
| `app.py` | Streamlit script: auth, pages (Chat / Watch / Corpus / Security / Admin). |
| `core/status.py`, `core/claims.py` | Live masthead badges; the Security page's claims, each mapped to the tests that prove it. |
| `core/settings.py` | Runtime admin settings (`data/settings.json`), e.g. Global mode on/off. Changes are audited. |
| `agent.py` | Agent loop (max 8 steps), tool schemas, human approval gate. |
| `config.py` | Every knob: models, paths, limits, allow-lists. |
| `core/llm.py` | The only Ollama client (chat, tools, embed, vision, VRAM unload). |
| `config/models.yaml`, `core/registry.py` | Model registry: capabilities, memory, licence, quality/speed per model. Adding a model = one entry + `ollama pull`. |
| `core/hardware.py`, `core/router.py` | Hardware profile (psutil + nvidia-smi). Rule-based task classifier (IDs, tags, dates and numbers never mean Calculation without intent words). Per-task model choice: installed, capable per what **Ollama reports**, and a model that fits **fully in VRAM** beats one that splits. Audited as `router.decision`. |
| `core/vision.py` | Reading scans/drawings: Tesseract OCR + tiled transcription by the routed vision model + JSON-mode field extraction by the routed text model. |
| `core/scorecard.py`, `scripts/eval_router.py`, `data/eval/router_tasks.json` | Router scorecard: task suite with hidden code tests and field-level extraction checks. |
| `core/netguard.py` | Monkey-patches socket connect/DNS to loopback-only; egress counters. |
| `core/kb.py` | Hybrid retrieval: dense (numpy) + BM25 + exact equipment-tag boost, RRF. |
| `core/extract.py`, `core/chunker.py` | PDF/DOCX/XLSX/image/CSV extraction (pdfplumber, pypdfium2, Tesseract, vision), chunking, OCR tag repair. |
| `core/sandbox.py`, `core/sandbox_guard.py` | Model-written Python: AST allow-list, separate process in a per-task workspace, Job Object/rlimit caps, audit-hook guard (file access confined to the workspace; no sockets or subprocesses). |
| `core/outputs.py` | DOCX/XLSX/PPTX/PDF/PNG generators with provenance block. |
| `core/audit.py` | Hash-chained JSONL audit log (`data/logs/audit_chain.jsonl`). |
| `core/citecheck.py` | Mechanical check of `[DOC-ID p.N]` citations against retrieved passages. |
| `core/plantwatch.py`, `core/conflicts.py` | Rule-based proactive findings over kb.search. |
| `core/preview.py` | Source viewer: the cited PDF page (pypdfium2) with the passage boxed (text layer, or OCR on scans), images as-is, and DOCX/XLSX/TXT as text with the passage marked. |
| `core/accounts.py`, `core/chatstore.py`, `core/answercache.py` | SQLite users/roles, chat history, index-keyed answer cache. |
| `core/globalfetch.py`, `services/fetcher.py` | Global mode: off by default, admin-only, bannered. A URL fetch runs in a separate `-I` process with no auto-redirects, per-hop checks and pinned DNS (it goes online, by design). |
| `ui/theme.py`, `.streamlit/config.toml` | All styling. No hex colours in app.py. |
| `scripts/` | Synthetic MRPL corpus generator (reportlab/docx/openpyxl/PIL). |
| `data/` | Corpus, index, DBs, logs, generated outputs (runtime state, partly committed). |

## Project rules (non-negotiable)

1. **No cloud APIs, ever.** Don't add an SDK or HTTP call to any hosted model, search, OCR, telemetry or analytics service. Don't use CDN assets or web fonts. Everything the browser loads is served by the local Streamlit server.
2. **Models only from local endpoints.** All inference goes through `core/llm.py` to `config.OLLAMA_HOST`, which must be loopback. No runtime `ollama pull`, HuggingFace hub download or pip/npm install. Weights are provisioned in advance. Any new model library must run with `HF_HUB_OFFLINE=1` / `TRANSFORMERS_OFFLINE=1` and local paths.
3. **The LLM never does arithmetic.** Any number derived from other numbers (sums, averages, trends, unit conversions, cost, days overdue) is computed by deterministic code (`core/sandbox.py`, a tool, or a module like plantwatch) and shown with its working. The model may only quote numbers verbatim from sources or tool results.
4. **All deliverables go through generator modules.** DOCX/XLSX/PPTX/PDF/charts are produced only by `core/outputs.py` (or a new module beside it). They always carry the provenance block (question, model, citations, audit head hash) and are exposed to the agent as approval-gated tools.
5. **Every agent/tool action is logged.** Every user query, tool call (arguments + outcome), approval/rejection, file generation, sandbox run, fetch and blocked egress goes through `core/audit.log()`. New tools must log. Don't write to the audit file any other way.
6. Side-effecting tools (code execution, file writes) stay behind the human approval gate (`requires_approval=True`).
7. `netguard.install()` must run before anything opens a socket. Nothing in the app process may get an egress exception. Anything that needs the network runs in a separate, audited process.
8. Keep `app.py` thin: tool logic goes in `agent.py`/`core`, styling goes in `ui/theme.py`, and configuration goes in `config.py`.
9. A claim on the Security page goes in `core/claims.py` together with the test(s) that prove it. No test, no claim.
10. Never hard-code a model name in code. Every model call goes through `core/router.py` (`route()` / `Agent`), and new models go in `config/models.yaml`. The router must never pick a model that lacks the task's capabilities.
11. The agent never shows a tool call as an answer: tool calls written as text are parsed and run, and anything that still looks like one is retried or reported as an error.
12. Document answers must be grounded: the agent retries once if a model answered without searching or without citing, and an uncited document answer is shown with the amber "Answer not backed by a cited source" warning, never as fine.
