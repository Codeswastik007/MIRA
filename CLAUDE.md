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
- Ollama (serves on `127.0.0.1:11434`): `ollama pull qwen2.5:7b-instruct`, `ollama pull nomic-embed-text`, optional `ollama pull moondream` (vision)
- Tesseract OCR 5.4 (Windows: UB-Mannheim build at `C:\Program Files\Tesseract-OCR\tesseract.exe`). Pass the full path through the env var rather than relying on PATH. Today the code reads `SIH_TESSERACT_CMD` (`config.py:87`); the planned rename is `TESSERACT_CMD`.
- ⚠ Windows checkouts corrupt PDFs until `.gitattributes` marks binaries (`*.pdf binary` etc.). See STATE.md bug 0.

```bash
ollama serve
```

```bash
ADMIN_PASSWORD=<choose one> .venv/Scripts/python -m streamlit run app.py --server.address 127.0.0.1
```

- `ADMIN_PASSWORD` is required on every start (8+ chars, not a placeholder). The app refuses to run without it. It seeds the `admin` account only when `data/accounts.db` has no admin (the DB is local, never committed).
- Rebuild the index from the UI (Corpus → Rebuild index), or run: `.venv/Scripts/python -c "from core import kb; print(kb.build_index(allow_vision=True))"`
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
| `app.py` | Streamlit entrypoint: auth, pages (Chat / Watch / Corpus / Security / Admin). Installs netguard before other imports. |
| `agent.py` | Agent loop (max 8 steps), tool schemas, human approval gate. |
| `config.py` | Every knob: models, paths, limits, allow-lists. |
| `core/llm.py` | The only Ollama client (chat, tools, embed, vision, VRAM unload). |
| `core/netguard.py` | Monkey-patches socket connect/DNS to loopback-only; egress counters. |
| `core/kb.py` | Hybrid retrieval: dense (numpy) + BM25 + exact equipment-tag boost, RRF. |
| `core/extract.py`, `core/chunker.py` | PDF/DOCX/XLSX/image/CSV extraction (pdfplumber, pypdfium2, Tesseract, vision), chunking, OCR tag repair. |
| `core/sandbox.py` | AST allow-list + subprocess runner for model-written Python. |
| `core/outputs.py` | DOCX/XLSX/PPTX/PDF/PNG generators with provenance block. |
| `core/audit.py` | Hash-chained JSONL audit log (`data/logs/audit_chain.jsonl`). |
| `core/citecheck.py` | Mechanical check of `[DOC-ID p.N]` citations against retrieved passages. |
| `core/plantwatch.py`, `core/conflicts.py` | Rule-based proactive findings over kb.search. |
| `core/preview.py` | **Broken:** a copy of plantwatch.py. `render()`/`describe()` are missing. |
| `core/accounts.py`, `core/chatstore.py`, `core/answercache.py` | SQLite users/roles, chat history, index-keyed answer cache. |
| `core/globalfetch.py`, `services/fetcher.py` | Global mode: URL fetch in a separate process (it goes online, by design). |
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
