# STATE.md — MIRA repo audit (SIH26117 / MRPL)

_Original audit: 2026-09-29 at commit `639e27c` (sections 1–10 below
started as that audit and have been updated pass by pass). Last updated
2026-09-30 after pass 6 (drawing revision comparison and draft MOC
integrated: agent tools, Drawings page, MOC procedure document; **not
committed yet**). **A new session should read "Start here" first, then
CLAUDE.md (now a local, untracked file).**_

---

## Start here (state as of 2026-09-30)

### Where the code is
- Branch `main`. Passes 1–5 and the drawing-diff feature are committed:
  - Pass 1: `1bcda68` … `1f6369b`
  - Pass 2: `20ab93f`
  - Pass 3 (router): `34f05bf`
  - Pass 4 (real-model fixes): `3eefdbd`
  - Pass 5 (isolation, roles, vision indexing, docs, VRAM): `683a5a0`,
    `f6141a7`
  - `core/revdiff.py` + `core/moc_draft.py` (branch `feature/revdiff`,
    merged in `7006eb5`); opencv added and CLAUDE.md untracked in `323b262`
  - **Pass 6** (integrating the drawing diff): in the working tree,
    **uncommitted** when this was written. See "Pass 6" in §0.
- Runtime data is untracked: `data/chats.db`, `data/index/`, `data/logs/`,
  `data/generated/` and `accounts.db` were removed from the index. Only
  `data/documents/` (the corpus) and `data/eval/` (golden sets) are tracked.
- Old bcrypt hashes from the original `accounts.db` still exist in git
  history (rewrite history if that matters).

### Reference machine (the demo laptop)
- Windows 11, i5-13450HX (16 threads), 15.7 GB RAM, NVIDIA RTX 3050 Laptop
  GPU 6 GB (Optimus, with Intel UHD).
- Python 3.14.7 with a project `.venv`.
- Tesseract 5.4 at `C:\Program Files\Tesseract-OCR\tesseract.exe`
  (pass it as `SIH_TESSERACT_CMD`).
- **RAM is the tight resource**: only 0.5–4 GB was free during testing, so
  close heavy apps (Docker Desktop, extra browsers and IDEs) before a demo.
- **Ollama 0.34.4**, running as the tray app. It is configured through
  **user environment variables** (set 2026-09-30):
  - `OLLAMA_FLASH_ATTENTION=1`
  - `OLLAMA_KV_CACHE_TYPE=q8_0`

  The tray app only reads them when it starts. Setting them does NOT
  restart it: the first attempt left the old server running with flash
  attention off. **Verify** in `%LOCALAPPDATA%\Ollama\server.log`: the
  latest `server config` line must show `OLLAMA_FLASH_ATTENTION:true
  OLLAMA_KV_CACHE_TYPE:q8_0`. If not, quit Ollama from the tray and start
  it again from the Start menu.
- **Brave is set to the integrated GPU** (Windows Settings → Display →
  Graphics). While it ran on the NVIDIA GPU it held ~1 GB of VRAM.
- Installed models, all registered in `config/models.yaml` (README step 2
  has the exact `ollama pull` / `ollama cp` commands and sizes):
  - `llama3.2:3b`
  - `qwen2.5:7b-instruct` (also installed as the alias `qwen2.5:7b`; the
    router uses the tag)
  - `qwen2.5-coder:7b`
  - `granite3.2-vision:2b`
  - `nomic-embed-text`

### Measured GPU/VRAM facts (don't re-derive; re-measure only if hardware or Ollama changes)
Measured on 2026-09-30 with `num_ctx` 8192 (`config.NUM_CTX`), flash
attention on and a q8_0 KV cache:

| Model | Size | On GPU | Result | Speed |
|---|---|---|---|---|
| qwen2.5:7b-instruct | 5.15 GB | 4.20 GB (25/29 layers) | **SPLIT** | ~22 tok/s |
| qwen2.5-coder:7b | 5.15 GB | 4.20 GB | **SPLIT** | ~21 tok/s |
| llama3.2:3b | 2.67 GB | 2.67 GB | full | ~61 tok/s |
| granite3.2-vision:2b | 2.08 GB | 2.08 GB | full | ~73 tok/s |

- A smaller context doesn't help: the 7B still splits at 6144 (5.08 GB) and
  at 4096 (5.01 GB).
- Before the q8_0/flash-attention change the sizes were 5.38 / 3.11 /
  2.39 GB, with the same split/full outcome.
- **Why no 7B fits:** Ollama's log always reports `free="5.0 GiB"
  available="4.6 GiB" minimum="457 MiB"`, even when `nvidia-smi` shows
  ~6.0 GB free. Windows (WDDM) keeps ~1 GiB of this laptop GPU from CUDA,
  and moving Brave off the GPU did not change that. A 7B needs ≥4.7 GiB.
- **The router is calibrated to this** by `ROUTER_RESERVE_VRAM_GB = 1.2` on
  Windows (`SIH_VRAM_RESERVE_GB` overrides). `nvidia-smi` free minus 1.2
  predicts Ollama's split/full outcome for every model above. **No
  recalibration was needed after the q8_0 change**: the outcomes are
  identical.
- `config/models.yaml` `vram_gb` for the four installed chat/vision models
  now holds these **q8_0 measurements** (5.15 / 5.15 / 2.67 / 2.08; pass 5).
  They assume the two Ollama settings above; with an f16 KV cache each needs
  0.2–0.4 GB more. The routing outcome is the same either way
  (`tests/test_registry.py::test_measured_vram_is_the_q8_0_figure_and_routing_is_unchanged`).

### Resulting routing on this laptop
| Task | Model | Placement |
|---|---|---|
| Document Q&A, summarising/drafting, extraction | llama3.2:3b | fully on GPU |
| Code, calculation | qwen2.5-coder:7b | split, ~20 tok/s, ~10 s cold load |
| Vision | granite3.2-vision:2b, via `core/vision.py` (OCR + tiles + extraction) | fully on GPU |
| Embeddings | nomic-embed-text | on the CPU (`EMBED_ON_CPU`) |

This is also the better choice for quality, not just speed. On the same
live checks the split 7B scored 2/5 at 12–31 s, against the 3B's 3/5 at
8–10 s. In the scorecard's document Q&A the 7B scored 6/15 and the 3B 5/15,
at 3× the latency.

### How to verify the current state (in this order)
- `.venv/Scripts/python -m pytest`: **542 passed** (~5.3 min, no
  models needed; the revdiff tests need Tesseract for the scan cases).
- `.venv/Scripts/python launch.py --check`: preflight (needs
  `ADMIN_PASSWORD`, 8+ chars).
- `.venv/Scripts/python scripts/eval_retrieval.py`: **13/15 all-docs,
  15/15 any-doc, 28/29 facts** (retrieval only; unchanged with the 14th
  document).
- `.venv/Scripts/python scripts/live_check.py`: real models. It now
  builds its index the way the UI rebuild does (OCR + vision). Final pass-5
  run: **7/9**, the same two failures as pass 4 (all runs are in "Pass 5").
- `.venv/Scripts/python scripts/eval_router.py`: full scorecard, about 25
  min. Last run (pass 4; not re-run in pass 5): **routed 15/25**. A copy is
  in the local (gitignored) `data/scorecards/latest.json`.

### Open issues, most important first
1. **Document Q&A quality is bound by the 3B model**: 7/15 on the
   scorecard. The two consistent live failures are model choices:
   - it reports the handheld 9.4 mm/s instead of the logged 9.6 mm/s for
     P-2104B in August;
   - it omits the 0.19 mm misalignment from the root cause.
2. **Graders are strict substring checks** (`must_contain`), so
   paraphrases and date formats fail. Answers are now stored in the
   scorecard JSON for review.
3. **Vision:** a rebuild now reads scans, images and drawings with
   `core/vision.py` and indexes only what it adds beyond OCR (pass 5). With
   granite3.2-vision:2b that is **nothing** on this corpus: its readings
   are refusals or misread copies of lines OCR already has, so drawings are
   still indexed from their (garbled) OCR text only. There's also no
   chat-time image attachment.
4. **Plant Watch rules other than the limit rule are noisy**: duplicate
   "91 days overdue", the "expired certification" hit on the INC evidence
   section, and `blocked_work`'s lead-time parsing.
5. **Router:** one model per question (no per-step re-routing); the
   keyword classifier; the LLM tiebreak is untested with a real model;
   Global-mode answers are untested with a real model.
6. **Bug 12:** with several native tool calls in one reply, only the first
   runs, but all are recorded in the history.
7. **Auth hardening:** 6-character user passwords, no lockout or rate
   limit. Uploads have no size limit.
8. **Chunk section labels are wrong** (`core/chunker.py`): a chunk is
   labelled with the LAST heading inside it, often a trailing one, so a
   citation's "(section)" can name the next section. The MOC clause hook
   works around it (it splits passages at numbered clauses and cites the
   clause), but ordinary chat citations still carry the label. Fixing the
   chunker changes citations corpus-wide: re-run the retrieval eval and
   live check after.
9. **MOC category from llama3.2:3b is unreliable.** On the live run it
   called a drawing issued for construction "Temporary" twice (once even
   with the title-block status in the prompt); the new guard rejected the
   second answer and the rules decided. Treat the category as the rules'
   unless a better drafting model is installed.
10. **Requirement gaps** (see §6):
   - R3a: no file read/write tool;
   - R3c: no spreadsheet-into-sandbox tool;
   - R4b: handwriting;
   - R6b: code isn't exported as a deliverable;
   - R6c: calculations aren't shown step by step in the answer.

### Suggested next steps
- **Improve document Q&A without a bigger GPU:**
  - try a stronger ≤3 GB tool-capable model as a registry entry and run
    the scorecard (adding one = one YAML entry + `ollama pull`);
  - or accept the split 7B for doc Q&A only (it is not better on current
    evidence);
  - add a date/paraphrase-tolerant grader so the scorecard reflects answer
    quality rather than wording.
- **Vision:**
  - try `qwen2.5vl:3b` (3.2 GB, fits the GPU; non-commercial licence) on
    the scorecard;
  - add a chat-time "attach an image" flow using `core/vision.py`.
- **Retrieval eval with vision:** `scripts/eval_retrieval.py` still builds
  an OCR-only index, so its numbers stay comparable with passes 1–4. Add a
  `--vision` run to measure what the vision text adds (or costs).
- **Fix bug 12** (multiple native tool calls), then auth hardening
  (lockout, stronger user passwords, upload size limit).
- **Chunker:** label a chunk by the heading its content belongs to (open
  issue 8), then re-baseline retrieval and the live check.
- **Drawings:** a drawing-comparison check in `scripts/live_check.py`, and
  comparing multi-sheet PDFs (revdiff compares one page per file today).

---

### TL;DR — fix before any demo
1. ✅ ~~**Windows checkout corrupts the central incident report PDF**~~, fixed in pass 1
2. ✅ ~~**Source viewer crashes**~~, fixed in pass 2
3. ✅ ~~**Tamper demo is a no-op**~~, fixed in pass 1
4. ✅ ~~**Fresh clone can't log in**~~, fixed in pass 1
5. ✅ ~~**Streamlit phones `checkip.amazonaws.com` at startup**~~, fixed in pass 2 (launcher + config)
6. ✅ ~~**PDF output fails**~~, fixed in pass 1
7. ✅ ~~**R2 (multi-model router) doesn't exist.**~~ Built in pass 3 (registry + hardware profile + router + scorecard).
8. ✅ ~~**No chat model has been run end to end yet.**~~ Pass 4 ran everything against the real models on the reference laptop (see "Pass 4").
9. **Document Q&A on this laptop tops out around 7/15 on the golden set.** The only tool-capable model that fits fully in VRAM is a 3B; the 7B splits and is no better (see the scorecard below).

---

## 0. Fix log

### Pass 1 (committed on `main`, `1bcda68`…`1f6369b`): items 1, 3, 4, 5, 7, 11, 12

| Item | Commit | What changed | Regression tests |
|---|---|---|---|
| 12 | `1bcda68` | `gitignore` renamed to `.gitignore` (none of its rules had ever applied). Now covers `.venv/`, caches and `data/uploads/`. Added the pytest harness; tests run against a throwaway `SIH_DATA_DIR` (new env override in `config.py`). | `test_repo_hygiene.py` (2) |
| 1 | `b1e0104` | `.gitattributes` marks pdf/png/jpg/docx/xlsx/pptx/db/npy/etc. as binary. Binaries re-checked out byte-exact from their intact blobs, then `git add --renormalize .` (no blob changed). `build_index()` returns `failed` (filename + reason), writes a `kb.index_failed` audit record per file, and lists failures in `kb.indexed`. The Corpus page shows a red list of unindexed files after a rebuild and on every visit (`kb.failed_documents()`, which also reads older index metadata). | `test_corpus_integrity.py` (17): attrs, every corpus PDF parses, INC extracts to ≥10 chunks, truncated PDF is reported + audited |
| 4 | `119098d` | `audit._last_record()` read a fixed 8 KB tail. It now reads backwards block by block until it has a complete line. | `test_audit_chain.py` (9): record sizes 100 B–100 KB around the old boundary, successor linkage, blank trailing lines. 6 of them fail on the old code. |
| 3 | `a352573` | `audit.tamper_drill()` parses a record, edits a field, re-serializes it exactly as `log()` does, and verifies a byte-exact **copy**, so the live log is never modified. `verify(path)` reports `first_bad_index`. The Security page shows the edited record, BROKEN at that index, and "Real log: intact". | `test_audit_chain.py` (+8): detection at exact index 0/3/6, payload field, empty log, out of range, deleted record |
| 5 | `e71c285` | `data/accounts.db` untracked (+ WAL/SHM ignored). The admin is seeded from `ADMIN_PASSWORD` when the DB has no admin. The app **refuses to run** (error screen, `st.stop()`) if `ADMIN_PASSWORD` is unset, a placeholder (including the README's old example) or under 8 characters. README updated. | `test_accounts.py` (15), including real-app AppTest runs for the refusal and first sign-in |
| 7 | `da0c59f` | `requirements.txt` fully pinned. Added `reportlab`, `pypdf`, and the directly imported `pypdfium2`. `requirements-dev.txt` adds pytest. | `test_requirements.py` (2): every third-party import declared + pinned (verified it fails when reportlab/pypdf are removed). `test_outputs.py` (5): DOCX/XLSX/PPTX/PDF/PNG generated and re-opened. **Both pass in a brand-new venv installed only from `requirements-dev.txt`.** |
| 11 | `105edd6` | New audit events: `user.login`, `user.login_failed` (attempted username + reason, never the password), `user.logout`, `chat.question`, `answer.cache_hit`, `source.viewed`, `corpus.upload` (name, size, sha256). `Agent.approve(actor)` and `reject(actor, …)` record the signed-in username instead of `"human"`. Uploads go through `kb.save_upload()`, which keeps only the base name. | `test_audit_coverage.py` (9): unit + AppTest (failed login → login → logout; question → cache hit → source view) |

**Test suite: 68 passed** (`.venv/Scripts/python -m pytest`), ~21 s, no LLM needed.

**Golden retrieval eval** (`scripts/eval_retrieval.py`, new): run from the fixed checkout with Tesseract + nomic embeddings: 13 files, 89 chunks, **0 failed to index**.
- All required docs retrieved: **13/15**
- At least one required doc: **15/15**
- Facts in context: **28/29**
- Search latency: median 0.03 s, max 0.08 s

Before pass 1 the same checkout dropped INC-2026-0042 and scored 11/15. Remaining misses: "what is blocking the seal upgrade" (no SC-2026-11, SPR-ROT-001) and "every document that mentions P-2104B" (no SOP-CDU2-014).

**Caveats found while fixing**
- The bcrypt hashes in the old `accounts.db` remain in git history. Rewriting history is your call.
- ✅ Done after pass 2: `data/chats.db`, the audit log, `data/index/` and `data/generated/` are no longer tracked.
- ✅ Resolved: the index is no longer tracked. `scripts/demo_reset.py` builds it (13 files, 90 chunks with OCR).
- `test_app_audits_question_cache_hit_and_source_view` clicks "Open SOP-CDU2-014". The audit event is written, but the page then raises `AttributeError: preview.render` (item 2). The test only asserts the audit event.
- "Refuse to start" is enforced when the app script runs (first page load). A process-level refusal belongs in the pass-2 launcher (item 6).

### Pass 2 (committed: `20ab93f`): items 2, 6, 8, 9, 10, 13, 14, 15, 16, 17, 18, 19

| Item | What changed | Regression tests |
|---|---|---|
| 6 Launcher | New `launch.py`: installs netguard **before** Streamlit is imported, runs `core/preflight.py`, then starts Streamlit in-process on 127.0.0.1. It refuses to start (exit 2) on a bad `ADMIN_PASSWORD`, an invalid `SIH_TESSERACT_CMD`, an unsafe `.streamlit/config.toml`, or a non-loopback `OLLAMA_HOST`. `.streamlit/config.toml` now has `server.address="127.0.0.1"`, `enableCORS=true`, `enableXsrfProtection=true`, `gatherUsageStats=false`, and `browser.serverAddress`. | `test_launcher.py` (18). Includes an end-to-end launch: health OK, **zero `airgap.blocked` events** (so nothing, including checkip, even tried), no "External/Network URL", and listening on `127.0.0.1` only. A banner-probe test proves the config makes no IP lookups, with a negative control showing the old config does. |
| 17 Egress counters | `netguard.status()` is the single source. The Security tiles, the attestation and the status bar render from **one snapshot per run**; the outbound probe now re-runs the page instead of drawing mid-page. `sendto`/`sendmsg` (UDP without `connect`) are now guarded. `0.0.0.0` and `""` are no longer permitted destinations (a bind-style `getaddrinfo(None)` is still allowed). AF_UNIX is treated as local IPC. Audit failures are counted and shown. The attestation text states exactly what is and isn't covered. | `test_egress.py` (5). Every blocked TCP/UDP/DNS attempt is counted **and** audited 1:1. Tiles, attestation and status bar are equal after the probe (AppTest). |
| 2 Source viewer | New `core/preview.py`, with the contract inferred from `app.py`: `render(citation, passage)` and `describe(doc_id)`, plus `text_html()`. PDF: the cited page rendered with pypdfium2, the passage boxed via text-layer search; on scanned pages, via Tesseract word boxes. Multi-page citations pick the page that contains the passage. Images as-is. DOCX/XLSX/TXT/MD/CSV as text with `<mark>` (a sheet citation shows only that sheet). Files are resolved by name in `data/documents` / `data/uploads`, because the committed index stores paths from another machine. It never raises. | `test_preview.py` (23): every corpus file opens; highlight pixels actually drawn; scanned page located by OCR; unknown citations are errors, not crashes; **every "Open <DOC>" button path (pdf, scanned pdf, png, docx, xlsx) through the real app**. |
| 16 Search-only mode | With no chat model (Ollama down, model not pulled, or the model dying mid-answer), the chat shows the top retrieved passages with citations under **"Search-only mode: AI answer unavailable"**. The Open buttons still work. Never cached; audited as `answer.search_only`. | `test_search_only.py` (5), including AppTest for the pre-check and mid-answer paths |
| 15 Badges | New `core/status.py`. **Model:** green only if a configured chat model is installed and answers `/api/show` (cached 30 s); amber if Ollama is up but it isn't installed or doesn't answer; red if Ollama is down. The label shows the resolved model. **Air-gap:** green only if netguard's functions are actually installed on `socket` right now. **Approval gate:** green only if it's on and every code/file tool (`agent.SIDE_EFFECT_TOOLS`) requires approval. An amber model state adds a search-only notice. | `test_status_badges.py` (13) |
| 18 Icon font | The broad `span`/`[class*="st-"]` font rule now excludes `[data-testid="stIconMaterial"]`, and an explicit `!important` rule restores "Material Symbols Rounded". Verified live: the computed font on the icons is Material Symbols and the font `loaded`; the expander chevrons and password eye render as glyphs. | `test_theme_icons.py` (3); 2 fail on the old CSS, and the third errors out because the old CSS has no icon rule at all |
| 9 Plant Watch | The limit rule was taking the largest number on the first line containing "limit" (for the Limits sheet: the `2` in `CDU2-2026`) and treating limit definitions as readings. It now parses monitoring tables row by row, compares **numbers** with the alert/trip limits **from the same row**, uses "at or above" per SOP-CDU2-014 §4, reports the latest reading per tag, and de-duplicates across sheets. Real corpus: 5 bogus alarms become exactly **"P-2104B 9.6 mm/s is at or above its alert limit of 7.1 mm/s"**. | `test_plantwatch.py` (15): boundaries 7.09 / 7.1 / 7.11 / 10.99 / 11 / 11.0; numeric vs lexical; limits sheet yields nothing; continuation chunks; trend-sheet tags; real-corpus scan |
| 10 Global mode | **Off by default** (`core/settings.py`, `data/settings.json`, changes audited). **Admin-only** to toggle and to use, enforced server-side in `globalfetch._require`, with every refusal audited. A **red "CONTROLLED EGRESS" banner** shows on every page while it's on. The fetcher is spawned with `-I`. SSRF fixes: redirects are no longer auto-followed (custom opener), every hop is re-validated, **DNS is pinned** between check and connect (rebinding refused), proxies are disabled, only ports 80/443 are allowed, and `ip.is_global` checks cover IPv4-mapped IPv6, CGNAT and metadata. | `test_global_mode.py` (35), including a real 302 to an internal server that is **never contacted**, and a DNS-rebinding refusal |
| 19 Security claims | Every claim is now in `core/claims.py` with the test(s) that prove it. The page renders from it, with an "How each claim is tested" expander plus stated limits. Removed or reworded: "FAISS", "zero data leaves server", "fully air-gapped", "proven … incapable of an outbound connection", "Role-based access control (Admin/Operator/Employee)", and "Web access: ENABLED" (it's off by default). New tests were added for claims that had none: citation checking, the approval gate, the loopback-only model host, Global-mode isolation and admin-only pages. | `test_security_claims.py` (19): every evidence test exists; the page shows exactly these claims; no over-claims remain |
| 8 Sandbox | Per-task workspace `data/sandbox/task_<id>/` (cwd, HOME, TEMP). **`core/sandbox_guard.py`** (`sys.addaudithook`), installed after the trusted libraries load and before the model's code runs: writes only in the workspace, reads only there or in the Python install; sockets, subprocess, os.system/exec/spawn, ctypes and winreg are refused. It works even when the call happens inside pandas/numpy/openpyxl. **Windows Job Object**: memory cap + one process + kill-on-close, assigned before the child is allowed to start (stdin handshake). The real interpreter is started directly with `__PYVENV_LAUNCHER__`, because the venv's `python.exe` launcher would otherwise spawn the interpreter uncapped. The import allowlist now applies to the model's own imports only, which fixes openpyxl/matplotlib/`np.loadtxt` failing on `_io`/`urllib.parse`. | `test_sandbox.py` (31): **pandas cannot read `C:\Windows\win.ini`**; **openpyxl cannot write outside the workspace** (file absent); legitimate xlsx/png/csv are written inside; tasks can't read each other's workspace; socket and subprocess reached via a library import (static check bypassed) are blocked; a 768 MB allocation is refused under a 256 MB cap; timeout; 18 guard-policy unit cases |
| 13 .gitignore | Covers `data/*.db` (+ wal/shm/journal), `data/*.bak`, `data/logs/`, `data/index/`, `data/generated/`, `data/uploads/`, `data/sandbox/`, `data/settings.json`, `data/_reset_backups/`. The corpus and eval set stay tracked. | `test_repo_hygiene.py` (+2) |
| 14 demo_reset | New `scripts/demo_reset.py`: refuses without a real `ADMIN_PASSWORD`; moves (never deletes) runtime data to `data/_reset_backups/<ts>/`; rebuilds the index from `data/documents` and fails loudly on any file; requires the scanned docs to OCR; seeds admin; starts a fresh audit chain; prints READY / NOT READY (exit 0/1). If a DB is locked (app still running) it rolls back and exits 4. | `test_demo_reset.py` (6), including a corrupt PDF → NOT READY and a locked DB → full rollback |

**Test suite after pass 2: 243 passed** (was 68 after pass 1), ~2 min 20 s, no LLM needed.

**Golden retrieval eval** (`scripts/eval_retrieval.py`, fresh index with OCR + nomic embeddings): **13/15** all required docs, **15/15** at least one, **28/29** facts in context, search median 0.03 s. This is unchanged from pass 1; no retrieval code changed.

**Live run** (`demo_reset.py` → `launch.py` on a throwaway data dir, in the browser):
- The reset reports READY, with one WARN: no chat model pulled.
- The server listens only on `127.0.0.1` and prints a single URL.
- The model badge is amber "not installed", with the search-only notice.
- A question returned cited passages from the scanned handover log. "Open SHL-2026-08-27" showed the page with the passage boxed ("passage located").
- Icons render as glyphs.
- After the outbound probe, the tile and the status bar both read 2 blocked.

**To untrack the runtime data that's still committed** (run it yourself; nothing was removed from the index):

```
git rm -r --cached data/chats.db data/generated data/index data/logs
```

### Pass 3 (committed: `34f05bf`): multi-model router (R2)

| Piece | What it is | Tests |
|---|---|---|
| Registry | `config/models.yaml`: 16 models. For each one: Ollama tag + aliases, capabilities (`chat reasoning code vision embed tools`), params, download size, approximate RAM/VRAM, context, licence, and tunable per-capability quality plus speed scores. It is seeded with the three old fixed roles (and their order as `preferences`), plus code models (qwen2.5-coder 7b/3b/1.5b), small chat models, better vision models (qwen2.5vl, granite3.2-vision) and a second embedder. `core/registry.py` validates it strictly (entry + field in every error) and reloads when the file changes. `SIH_MODEL_REGISTRY` overrides the path. | `test_registry.py` (21), including **`test_adding_a_model_is_one_entry_and_no_code`**: a new YAML entry plus a (mocked) pull, and the router uses it. |
| Hardware profile | `core/hardware.py`: psutil RAM and CPU threads; `nvidia-smi` GPU/VRAM (it also looks in System32 when it's not on PATH). Profiles: `laptop-cpu`, `laptop-gpu`, `workstation`, each weighting quality vs speed differently. Live headroom (free RAM/VRAM, and what Ollama holds per `/api/ps`) is re-read on every decision. Shown on the Security page and the new **Models** page. | `test_hardware.py` (16): nvidia-smi parsing and failures, profile table, psutil mocked |
| Router | `core/router.py`. **The classifier is deterministic rules**, over document Q&A, summarisation/drafting, code, calculation, extraction and vision. An **optional small-LLM tiebreak** (`SIH_ROUTER_LLM_TIEBREAK=1`, `qwen2.5:1.5b-instruct`) is consulted only when rules tie, and only among the tied tasks. A question *about* a drawing with no image attached is document Q&A over its indexed text; vision is chosen only for an actual image. **Model choice:** registry models are filtered by capability (the agent adds `tools`), installation and whether they fit current RAM/VRAM (minus a reserve, plus memory that sequential loading will reclaim). They are then scored by quality × profile weight + speed × placement, + preference/resident bonuses. **Fallback:** eligible → capable-but-tight ("degraded", said so) → "unavailable" with an `ollama pull` suggestion that fits this hardware. **It never picks an incapable model, and never uses one that's installed but unregistered.** Status probes aren't audited; real decisions are. | `test_router.py` (35) |
| Decision record | Each real decision is written to the audit chain as `router.decision`: task, classification (scores, method), requirements, every candidate with why it was rejected, the chosen model, status, reason, profile and headroom. The UI shows a 🧭 caption under every answer ("model · task · why"), a "Model selected" step in the trace, the masthead badge (the router's live doc-Q&A pick; amber if memory-tight), and a recent-decisions table on the Models page. | `test_router.py::test_decision_is_audited_with_candidates_and_headroom`, `test_router_ui.py` (3) |
| Wiring | `agent.Agent` routes once per question (optionally `force_model`), and every event carries the route. `globalfetch.answer`, `llm.describe_image`, `kb.build_index` (the embedder is recorded in the index; **queries reuse that same model**) and `llm.chat_model()/vision_model()/embed_model()` all go through the router. `preflight`/`demo_reset` report per-task routability with suggestions. The old `CHAT_MODEL`/`VISION_MODEL`/`EMBED_MODEL` (and `SIH_*_MODEL`) remain as **preference pins**. | existing suites, updated to use a `fake_models` fixture |
| Scorecard | `scripts/eval_router.py`. The suite is 15 golden doc-Q&A questions (answer must contain the facts *and* the agent must retrieve the docs), 6 code tasks with **hidden unit tests** run in the sandbox (`data/eval/router_tasks.json`; a test proves every hidden test accepts a reference solution and rejects a wrong one), 2 OCR-text extraction tasks and 2 image (vision) extraction tasks with expected fields. It runs in **routed** mode and **forced:<model>** mode for every registry model. It records pass rate (overall and per category), median latency, and peak model memory sampled from `/api/ps`, with tags and digests. Not installed → "not run"; incapable → "n/a" (never a failure). Output goes to `data/scorecards/` (ignored); the **Scorecard** section on the Models page shows `latest.json`. | `test_eval_router.py` (21), a full mocked run |

**Test suite: 342 passed** (was 243), ~3 min, still no LLM needed (Ollama and hardware mocked in the router tests).
**Retrieval eval:** unchanged, 13/15 · 15/15 · 28/29.
**Real scorecard run on this machine:** every mode is "not run" (only `nomic-embed-text` is installed), with the exact `ollama pull` for each. That's correct behaviour, but there are no quality numbers yet.

**This machine:**
- 15.7 GB RAM, i5-13450HX (16 threads), RTX 3050 Laptop GPU with 6 GB VRAM. Profile: **laptop-gpu**.
- At the time of the check only **1.4 GB RAM was free** (5.7 GB VRAM free), so other running apps are using most of the RAM.
- The router would therefore mark even a GPU-sized 7B model "memory-tight" right now, because a partial CPU spill has no room.

### Pass 4 (committed: `3eefdbd`): real models, and what broke

Installed on the reference laptop: `qwen2.5:7b` (= `qwen2.5:7b-instruct`), `qwen2.5-coder:7b`, `granite3.2-vision:2b`, `llama3.2:3b`, `nomic-embed-text`.

**The reported failure, reproduced and fixed.** "What happened in INC-2026-0042?" went wrong in four ways:
- It was classified as Calculation: `2026-0042` matched the arithmetic rule as "2026 − 0042".
- It was routed to `qwen2.5-coder:7b`.
- That model wrote its tool call as JSON text. The fallback parser's regex stopped at the first `}` inside `"arguments"`, so the JSON was shown as the answer.
- It took 95.55 s split across GPU+RAM, and showed a green "No sources cited. Fine…" note.

Live in the app now: **Document Q&A → `llama3.2:3b` fully on GPU**, with a cited answer (6 of 6 citations verified, green). The caption reads "⏱ 16.1 s · warm · 4 model calls · 59 tok/s".

| Fix | Detail | Tests (`tests/test_live_fixes.py` unless noted) |
|---|---|---|
| 1. Classifier | IDs, tags, dates and years are masked before the calculation rules run. A minus sign only counts with spaces around it. **Calculation requires intent words** (calculate/compute/size/estimate/how much/how many days/average/convert/formula…); otherwise its score is zeroed. "Create a Word report / Excel workbook / chart" is drafting. | INC-2026-0042, P-2104B, MOC-2026-0087, WO-26-15118 and dates never classify as calculation; **all 15 golden questions are doc Q&A/extraction**; real calculation intent still is |
| 2. Tool calling | **The router trusts Ollama's per-model `capabilities`** (`/api/tags`): `tools`/`vision`/`completion`/`embedding` override the registry for installed models. Mismatches are noted in the decision and flagged on the Models page. Registry updated to match (granite reports `tools`). The text tool-call parser is now a real JSON scanner (`raw_decode`): nested args, ```json fences, `<tool_call>` tags, lists, string args. Anything that still looks like a tool call is never returned as an answer (the model is told to retry; otherwise an error). | Ollama-no-tools means no agent work; alias vs tag; 6 text shapes parsed; raw JSON never becomes an answer |
| 3. Latency | Measured with `ollama ps` on this GPU: **7B models always split** (Ollama puts ≤4.3 GB on the GPU even with 5.9 GB free per nvidia-smi); 3.1 GB and 2.4 GB models load fully. `ROUTER_RESERVE_VRAM_GB=1.2` on Windows reproduces that. **A model that fits fully in VRAM (or is already loaded fully) beats one that splits** unless no capable model fits. Embeddings run on the CPU (`EMBED_ON_CPU`, `num_gpu: 0`), and `use_model` keeps the embedder, so only one large model is resident. `KEEP_ALIVE` is 30 m. **`launch.py` warms up** the routed doc-Q&A model with the exact chat options (audited `llm.warmup`; `--no-warmup`). **Captions show cold vs warm**: total s, model-load s on a cold start, model calls, tok/s. Registry VRAM figures are the measured ones. | full-VRAM beats split; better model wins when both fit; split only when nothing fits; resident-split loses; warm-up options; embedder kept; embeddings on CPU; timing aggregation |
| 4. Citations | `citecheck.verify(require_citations=True)` for document Q&A/extraction: no citation gives **amber "Answer not backed by a cited source"** (level `warn`, not cached). The green "fine" note is gone for these. | amber pill colour checked in the real app (AppTest) |
| Found live: tool arguments | Llama sent `k:"1"`/`"0"` and `doc_filter:"[]"` (a JSON string), which the agent turned into a filter on a document called `[]`, so every search came back empty. `_clean_k` (clamp 3–12) and `_clean_doc_filter` (parse JSON; drop unknown ids and say so) fix it. | parametrised |
| Found live: retrieval | Tool results were truncated at 6,000 characters as one string, cutting off later passages and the JSON. Each passage is now shortened to fit the budget. **`get_equipment_dossier` ranks the tag's passages by the actual question** (the August reading → vibration log; the night shift → handover log) with at most 2 per document. XLSX `2026-08` cells read "2026-08 (August 2026)". | payload ≤ budget and valid JSON; dossier ranking on the real corpus |
| Found live: grounding | One retry per question when a model answered a document/drafting question **without searching**, or searched but **cited nothing**. It never fabricates a citation. `last_citations` is reset per question (audit bug 9). One reminder when a requested deliverable (Word/Excel/PPT/PDF/chart, parsed from the question) wasn't produced. | memory answer gets a search retry; uncited answer gets exactly one citation retry; listing questions aren't nudged |
| Found live: memory fallback | With 0.5 GB RAM free, both 7Bs were "degraded" and the router picked the first in registry order. It now picks the best of the smallest. | (router suite) |
| Found live: sandbox | `datetime.strptime` failed: C code imports `_strptime` on the model's behalf. `SANDBOX_IMPLICIT_IMPORTS` allows these inert stdlib helpers at run time; import statements are still refused by the static check. | `test_sandbox.py` +2 |
| Found live: vision | granite3.2-vision:2b alone: asked for JSON it answered as if it hadn't seen the image; whole pages lose small print; digits drift ("9.4 mm/s" → "8 4 ton's", "Plan 52" → "Plan S2"). New **`core/vision.py`**: Tesseract OCR + **tiled** transcription by the routed vision model (3 bands for scans, 2×2 for drawings, repeat_penalty) + **JSON-mode** field extraction by the routed text model. Used by the scorecard and the live check. | pipeline + tiling (mocked) |

**Live end-to-end check** (`scripts/live_check.py`, new; real models, throwaway data dir). The last two runs:

| Check | Run A | Run B | Model |
|---|---|---|---|
| Q: August vibration reading vs alert limit | FAIL 4.0 s (said 9.4 handheld, not 9.6 logged) | FAIL 4.0 s | llama3.2:3b, warm |
| Q: Root cause of the seal failure | FAIL 8.7 s (right cause, omitted 0.19 mm) | FAIL 8.1 s | llama3.2:3b |
| Q: Seal kit in stock for MOC-2026-0087 (2 hops) | PASS 9.2 s | PASS 9.1 s | llama3.2:3b |
| Q: Night shift handover 27 Aug (scanned doc) | PASS 5.1 s | PASS 5.1 s | llama3.2:3b |
| Q: HAZOP Node 7 overdue actions | PASS 7.7 s | PASS 18.4 s | llama3.2:3b |
| Calculation via approval gate + sandbox (mean 5.7, slope 0.79 checked numerically) | PASS 20.5 s (cold 9.1 s load) | PASS 20.3 s | qwen2.5-coder:7b (split) |
| DOCX + XLSX via approval gate (both open, provenance present) | PASS 32.5 s | PASS 34.4 s | llama3.2:3b |
| Vision: P&ID (OCR + granite + extraction) | PASS 25.7 s, 5/5 fields (granite alone 0/5) | PASS 24.9 s | granite3.2-vision:2b |
| Vision: scanned handover log | PASS 24.4 s, 5/5 fields (granite alone 2/5) | PASS 24.5 s | granite3.2-vision:2b |
| **Total** | **7/9** | **7/9** | |

For comparison, the first live run scored 1/9 (every document answer uncited; no deliverable; vision null).

**Router scorecard** (`scripts/eval_router.py`, 25 tasks, real models; copied to the local `data/scorecards/latest.json` for the Models page):

| Mode | Overall | Doc Q&A | Code | Extraction | Vision | Median | Before pass-4 fixes |
|---|---|---|---|---|---|---|---|
| **routed** | **15/25 (60%)** | 7/15 | 5/6 | 1/2 | 2/2 | 9.1 s | 12/25 |
| qwen2.5:7b-instruct | 11/23 | 6/15 | 4/6 | 1/2 | n/a | 14.4 s | 9/23 |
| qwen2.5-coder:7b | 10/23 | 4/15 | 5/6 | 1/2 | n/a | 10.9 s | 9/23 |
| llama3.2:3b | 6/17 | 5/15 | n/a | 1/2 | n/a | 9.2 s | 6/17 |
| granite3.2-vision:2b | 3/19 | 0/15 | n/a | 1/2 | 2/2 | 1.3 s | 3/19 |
| 11 registry models not installed | not run | | | | | | |

Routing beats every single model. On this GPU the 7B is not better at document Q&A than the 3B that runs 3× faster (live: qwen 7B forced 2/5 at 12–31 s vs llama 3B 3/5 at 8–10 s on the same checks). **So "fits fully in VRAM" is the right default here, not just the fast one.**

**Test suite: 421 passed** (was 342), ~2.5 min, no models needed.
**Retrieval eval:** 13/15 · 15/15 · 28/29 (unchanged).

### After pass 4: GPU/VRAM investigation (2026-09-30, no code changes)
- **Brave:** moved to the integrated GPU.
- **Ollama settings:** you set `OLLAMA_FLASH_ATTENTION=1` and
  `OLLAMA_KV_CACHE_TYPE=q8_0` as user environment variables. The first
  re-measure showed no change, because **Ollama had not actually
  restarted**: both processes dated from the previous evening and its
  `server config` line still said flash attention false and no KV type.
  After restarting the tray app with those variables, the log confirmed
  both.
- **Result:** every model shrank by 0.2–0.4 GB, but both 7Bs still split,
  even at `num_ctx` 4096. Ollama sees only 5.0 GiB free (4.6 GiB usable)
  whatever `nvidia-smi` shows. Full figures are in "Start here → Measured
  GPU/VRAM facts".
- **Therefore:** no router recalibration was needed and the live check
  wasn't rerun; routing is unchanged.

### Still open after pass 4
- **Document Q&A quality is model-bound on this laptop.** The two consistent live failures are llama3.2:3b choices (the handheld 9.4 vs the logged 9.6; omitting 0.19 mm), and doc Q&A is 7/15 in the scorecard. What would lift it:
  - ~~move Brave off the NVIDIA GPU~~ and ~~`OLLAMA_KV_CACHE_TYPE=q8_0`~~ were both done on 2026-09-30, and the 7B **still splits** (see "After pass 4: GPU/VRAM investigation");
  - a better 3–4B tool-capable model entry (the remaining option on this hardware).
- **The graders are strict substring checks.** `must_contain` misses paraphrases ("2026-08-27" vs "27 August"); answers are now stored in the scorecard for review.
- **Vision:** granite3.2-vision:2b alone isn't usable for fields on these scans; the OCR+vision pipeline is. Also:
  - `qwen2.5vl:3b` (3.2 GB, fits the GPU, non-commercial licence) is worth a scorecard run;
  - vision still isn't used when indexing images from the UI (`allow_vision=False`).
- **RAM pressure on the reference laptop:** 0.5–4 GB free during these runs; close heavy apps before a demo.
- **Router limits:**
  - one model per question (not per step), and no mid-question re-routing if memory changes;
  - the classifier is keyword rules (its misses are visible in the audit record);
  - the LLM tiebreak is untested against a real small model.
- **Embedding changes need a reindex:** if the router would now pick a different embedder than the index was built with, queries keep using the index's model. Rebuild to switch.
- **Not yet exercised with a real model:** Global-mode answers, and the optional LLM classifier tiebreak.
- **Plant Watch, other rules:** duplicate "91 days overdue" findings (two chunks of one table), an "expired certification" hit on the INC evidence section, and `blocked_work` taking the largest number on a line as the lead time. Only the limit rule was rewritten.
- **Bugs 10–12 from §7:** the answer cache is shared across users; "Files produced" is shared across users; multiple native tool calls. (Bug 9, stale citations, and bug 13, embed/chat VRAM thrash, were fixed in pass 4.)
- **Roles:** operator and employee are identical, and any approved user can approve code/file tools.
- **History:** the old `accounts.db` hashes remain in git history.
- **Deprecations:** Streamlit warns that `use_container_width` is deprecated (it still works in 1.64).

_Resolved in pass 5: the answer cache and "Files produced" are now per user
(bugs 10–11); roles are real; vision is used when indexing from the UI; the
registry VRAM figures match q8_0._

### Pass 5 (uncommitted working tree): isolation, roles, vision indexing, docs, VRAM

| Item | What changed | Regression tests |
|---|---|---|
| 1. Setup docs | README step 2 lists the five models the router uses, with download sizes (~14 GB total), plus `ollama cp qwen2.5:7b qwen2.5:7b-instruct` (the registry's tag, same weights, no second download). The README also gained an "Ollama settings" section (flash attention, q8_0 KV cache, restart, how to check `server.log`). CLAUDE.md's stale figures ("~4.3 GB", "~18 tok/s") and the "still tracked" note are fixed, and it has rule 13 (roles and per-user data). | `test_repo_hygiene.py` +2: every router model is in README step 2 with a size that matches the registry, the `ollama cp` step is present, and CLAUDE.md has none of the stale facts |
| 2. Per-user isolation | **Answer cache:** every entry stores its owner (and the chat it came from), and lookups, including the "similar question" match, see only the asking user's entries. Old unowned entries are never served. **Files:** a new `files` table in `chats.db` records who made each generated file, in which chat (written by the agent when a file is made). The chat page lists only the signed-in user's files for the open chat; unowned or legacy files are shown to nobody. **Admins** see other users' answers and files only on Admin → "User Outputs", via `chatstore.view_user_outputs`, which checks `outputs.view_all` and writes `admin.outputs_viewed` (owner, counts) to the audit chain every time. | `test_isolation.py` (7). In the real app: user B asks A's exact question and gets no cache hit and never sees A's answer, while A still does; B never sees A's file, even after forcing A's chat id into the session; A's file is shown only in the chat where it was made; the admin's view is audited, and the admin's own chat doesn't show A's files |
| 3. Real roles | New **`core/rbac.py`**: one table of 11 permissions. **Employee:** read only (ask, read answers and sources, Watch, corpus list). **Operator:** plus run code and generate files, and approve those steps. **Admin:** plus corpus upload and rebuild, clearing everyone's cache, Global mode (use and switch), user management, audit export, other users' outputs. **Enforced where the action runs:** the agent doesn't offer a role's forbidden tools, refuses them when requested (native or written as text) *before* the approval gate, refuses an approval by a role that can't approve, and checks again before running. `kb.save_upload(user=)`, `kb.rebuild(user)`, `answercache.clear_all(user)`, `audit.export_report_for(user)`, `chatstore.view_user_outputs(viewer, owner)`, `globalfetch` and the Admin page all check the role. Every refusal is audited as `rbac.denied` (permission, role, tool/stage or action). An agent defaults to the **least-privileged role**; the app passes the user's role and updates it on every run (a demotion applies at once); scripts pass `operator`. The system prompt tells a restricted role's model that calculations and files are not available, and not to compute numbers itself. The **Security page** shows the permission table and the tests behind each row; the claims were updated. | `test_rbac.py` (19): a matrix test per permission that tries all three roles through the real enforcement point and checks the audit record for every refusal; forbidden tools not offered; a text tool call is refused too; role change on an open chat; an employee in the real app never sees an approval card or corpus actions; the page table equals `rbac.table()`; every permission names existing tests. Mutation-checked: disabling the agent's check fails 5 tests, and disabling cache scoping fails 3. |
| 4. Vision when indexing | `extract` reads scanned PDF pages and images through **`core/vision.py`** (tiled transcription by the routed vision model), the same pipeline the scorecard and live check use. **Only the lines that add something beyond the page's OCR text are indexed** (`vision.novel_lines`), labelled with the model and a note that its digits are less reliable than OCR. Refusal tiles ("I need an image to analyze...") are dropped in `vision.transcribe`, which also helps extraction. A missing vision model, or a reading that adds nothing, is recorded as a note, never fatal. **Rebuild from the UI** (`kb.rebuild`) uses it when `config.INDEX_WITH_VISION` is on (default; `SIH_INDEX_WITH_VISION=0` turns it off). `demo_reset.py` does the same (`--no-vision` to skip), and so does `live_check.py`. `llm.describe_image` is no longer used by indexing. **Why only novel lines:** on the first live run, indexing granite's whole reading added three scrambled, misread copies of the handover log ("Plan S2", "D. Pratt", "He work order placed"). The night-shift answer went from 5 s to 30–74 s (6 model calls), and once ended as a raw tool call. On the P&ID, 3 of 4 tiles were refusals. | `test_vision_index.py` (10): scan → OCR + vision blocks; drawing → vision block; native pages never call vision; vision off or unavailable keeps OCR and says why; the built index contains the vision text; **the real app's Rebuild button passes `allow_vision=True`**; demo_reset uses the same switch; refusal tiles dropped; only lines OCR didn't read are kept (on text from the live run); a reading that adds nothing is not indexed |
| Found live: raw tool call shown as the answer | llama3.2:3b wrote `{"name": "generate_document", "parameters": {...` cut off mid-string (invalid JSON, so unparseable). `looks_like_tool_call` only recognised `"arguments"`, so it was shown to the user as the answer (breaks rule 11). It now also recognises `"parameters"` and `"args"`, so the agent asks the model to retry. | `test_live_fixes.py::test_truncated_call_with_parameters_key_is_never_an_answer` (the exact live reply) |
| 5. VRAM figures | `config/models.yaml` `vram_gb` = the q8_0 measurements (5.15 / 5.15 / 2.67 / 2.08), with the f16 figures in comments. | `test_registry.py` +1: the figures, and the reference-laptop routing (doc Q&A → llama3.2:3b on GPU, calculation → coder 7B not fully on GPU, vision → granite on GPU) is unchanged |

**Live end-to-end check** (`scripts/live_check.py`; real models; index built like the UI rebuild, OCR + vision), 2026-09-30:

| Run | Code | Result | What differed |
|---|---|---|---|
| A | whole vision reading indexed | 6/9 | Night-shift question answered with a **raw `generate_document` call** (the guard bug above), 29.9 s |
| B | + tool-call guard fix | 7/9 | Night-shift question passed, but took **74 s over 6 model calls** (5 s in pass 4) |
| Control | vision indexing **off** (`SIH_INDEX_WITH_VISION=0`), questions only | 2/5 | Night shift passed in 5.0 s, 1 call; HAZOP missed H7-03 (3B variance: it passed in every other run) |
| C | + only novel vision lines indexed | 6/9 | Night shift answered correctly, but cited the incident report (which retells the same night) instead of SHL-2026-08-27: citation-choice variance, same index as the control run |
| **D** | **final code** | **7/9** | Same two failures as pass 4 |

Run D in detail:

| Check | Result | Model |
|---|---|---|
| Q: August vibration reading vs alert limit | FAIL 6.5 s (9.4 handheld, not 9.6 logged; as in pass 4) | llama3.2:3b, warm |
| Q: Root cause of the seal failure | FAIL 7.4 s (omits 0.19 mm; as in pass 4) | llama3.2:3b |
| Q: Seal kit in stock for MOC-2026-0087 (2 hops) | PASS 11.1 s | llama3.2:3b |
| Q: Night shift handover 27 Aug (scanned doc) | PASS 18.4 s | llama3.2:3b |
| Q: HAZOP Node 7 overdue actions | PASS 18.1 s | llama3.2:3b |
| Calculation via approval gate + sandbox | PASS 24.7 s (cold 13.4 s load) | qwen2.5-coder:7b (split) |
| DOCX + XLSX via approval gate | PASS 43.2 s | llama3.2:3b |
| Vision: P&ID (OCR + granite + extraction) | PASS 31.2 s, 5/5 fields (granite alone 0/5) | granite3.2-vision:2b |
| Vision: scanned handover log | PASS 26.6 s, 5/5 fields (granite alone 2/5) | granite3.2-vision:2b |

**What vision indexing adds on this corpus today: nothing.** With the novel-lines filter, granite3.2-vision:2b's tiled readings of the scanned log and the P&ID added no line that OCR hadn't read, or were refusals (`vision-read=[]`, 90 chunks, the same as OCR-only). The rebuild costs ~70 s instead of ~30 s. The pipeline is in place for a better vision model (e.g. `qwen2.5vl:3b`) or for photos OCR can't read. `SIH_INDEX_WITH_VISION=0` skips it.

The live check's scripts run as `operator` (they approve the calculation and the files).

**Test suite: 462 passed** (was 421), ~3.2 min, no models needed. **Retrieval eval:** not re-run; `eval_retrieval.py` still builds an OCR-only index, and no retrieval code changed.


### Pass 6 (uncommitted working tree): drawing revision diff integrated

| Item | What changed | Regression tests |
|---|---|---|
| 1. Agent tools | `compare_drawing_revisions(rev_a, rev_b)` and `draft_moc_from_revision_diff(changelist)`. Both need the new **`tool.drawings`** permission (Operator, Admin), are approval-gated and listed in `SIDE_EFFECT_TOOLS`. Revisions are named by **file name only**: `core/drawings.py` looks them up in the user's own uploads (this chat, then the user's other chats), then the samples, so no path and no other user's file can be reached. A refusal (poor alignment, different drawing numbers) is returned with revdiff's **reason as-is** plus the alignment numbers. The full result goes to the page; the model sees a summary (private `_` keys are never sent to it). The overlay PDF/PNG and the MOC DOCX are recorded per user and chat. **Router:** a new `drawing_diff` task ("compare these drawing revisions", "what changed between Rev A and Rev B", "draft an MOC from the revision diff") needs a tool-calling chat model and zeroes vision, even with an image attached, so these requests never go to a vision model. `drafting` is an alias of the `summarize` task. | `test_drawings.py` (router with and without an image; gated tools; a model's request waits at the gate then runs; refusal reason verbatim; names not paths; another user's upload unreachable), `test_rbac.py::test_matrix_drawings` |
| 2. Drawings page | Sidebar → **Drawings**: upload Rev A and Rev B (or **Use the sample revisions**), **Compare** → approval card → overlay image, change table, redline PDF download; or, on refusal, the reason and an alignment table. Then **Draft MOC** → approval → DOCX download. It has its own agent and chat ("Drawing comparison"), with no model in the loop: `Agent.request_tool()` puts the page's request through the same role check, gate and audit, and `approve(..., resume=False)`. Originator = the signed-in user's display name. Found live and fixed: a new upload now becomes the selection (Streamlit kept the first default); a refused upload is attempted and audited once, not on every rerun; page notices survive the rerun. | `test_drawings.py`: employee refused and audited; operator compares, approves, drafts, downloads (both approvals audited by name, files owned by user and chat); refusal shows reason and numbers and no Draft MOC button |
| 3. Hooks, config | `moc_draft.routed_hooks()`: **classify_llm** = `router.route("drafting")` + `llm.chat` (audited routing decision); **clause_search** = `kb.search` restricted to `config.MOC_CLAUSE_SOURCES` (`["MOC-GUIDE-001"]`). Two fixes found while wiring them: (a) queries were built from tag numbers, which appear in no procedure, so the instrument got "Purpose and scope" and the valve clause went to the PSV. Now there is one query per element type ("relief device changes requirements", …) plus hazard-screening and approval-authority queries. (b) Chunks carry the wrong section label (open issue 8), so `best_clauses()` splits each passage at numbered clause headings and cites the clause itself (`MOC-GUIDE-001 p.2 §6.1 Relief device changes - requirements`) with that clause's text as the excerpt. Category guard: a model's "Temporary" category is rejected unless the drawing or its changes say temporary (then the rules decide); the prompt now includes the drawing number, revisions and title-block status. All `REVDIFF_*` constants and `OCR_MAX_GLYPH_MM` moved to `config.py`. | `test_drawings.py` (hooks end to end: routed model called, §6.1–6.4 cited, originator filled; `best_clauses` unit; no drafting model → rules; knobs live in config and changing one changes the result), `test_moc_draft.py::test_temporary_is_not_accepted_unless_the_drawing_says_so` |
| 4. MOC guidance document | New synthetic corpus document **`MOC-GUIDE-001` "MOC Procedure Guidance (synthetic)"** (3-page PDF): purpose and scope (names OISD-GDN-178 as the governing reference; own wording, nothing copied), change categories, initiation and risk ranking, hazard screening and HAZOP, required reviews, requirements by element type (6.1 relief devices, 6.2 valves, 6.3 instruments and tags, 6.4 lines and piping, 6.5 drawing revisions), documents to update, PSSR, approval authority, close-out. Added as a builder (`build_pdfs.build_moc_guidance`, `corpus_spec`, `make_corpus`); only this PDF was generated and its manifest entry appended, so the other 13 files are byte-identical. Local index rebuilt: 14 documents, 107 chunks. | `test_drawings.py::test_moc_guidance_is_in_the_corpus_and_indexed`; `test_demo_reset` now reads the corpus size from the manifest |
| 5. Claim | Security page: "Drawing changes are found by deterministic comparison; unrelated drawings are refused.", backed by the revdiff ground-truth and refusal tests and the router test. | `test_security_claims.py` (every claim's tests exist; the page shows it) |

**Live test through the app** (real models; `launch.py` on a throwaway data dir with test accounts; browser pane). The uploads were set on the page's file inputs by script from a localhost-only file server, because the browser tools can't open a file picker; everything else was clicks.

| Step | Result | Time |
|---|---|---|
| Operator uploads Rev A (vector PDF, 4.4 KB) and Rev B (skewed JPEG scan, 1.6 MB) | Saved under the operator's folder; `drawing.upload` audited with sha256 | < 1 s each |
| Compare → approval card → Approve | 4/4 changes: PSV-2142 and HV-2131 added, FIC-2105→FIC-2115 modified, 2"-HC-1023-A1A removed. Alignment ORB+RANSAC, ECC-refined, good (95.6% linework agrees, 1,946 inliers). Tags from PDF text layer (A) and OCR (B). Overlay shown, change table, redline PDF download (served, `%PDF`). | **12.0 s** (approve → result) |
| Draft MOC → Approve (first) | DOCX 264 KB: 10 sections + Annex A; originator "Live Test Operator"; section 9 = 8 retrieved clauses (§6.1–6.4, §4.1, §4.2, §4.4, §9). Category from llama3.2:3b: **"Temporary - Engineering / Hardware"** (wrong) → guard added | **2.9 s** |
| Draft MOC → Approve (after the guard) | llama again said Temporary; rejected; rules → Permanent - Engineering / Hardware. Download served as DOCX (`PK`, 270,682 bytes) | **1.9 s** |
| Employee: upload, then samples + Compare | Upload refused (`rbac.denied`, action `drawing.upload`); Compare refused before the gate (`rbac.denied`, stage `request`); no approval card, nothing written | instant |

**Test suite: 542 passed** (was 462). **Retrieval eval:** unchanged at 13/15 · 15/15 · 28/29 with 14 documents. The "every document that mentions P-2104B" question (already partial) now also misses SHL-2026-08-27, likely because the new document takes one of the 8 slots.

---

## 1. Repo map

```
MIRA/
├── app.py              Streamlit entrypoint (960 lines): auth gate, 5 pages, approval UI
├── agent.py            Agent loop + 8 tool schemas + approval gate (615)
├── config.py           All knobs: models, paths, limits, allow-lists (166)
├── core/
│   ├── llm.py          Only Ollama client: chat/tools/embed/vision/VRAM unload
│   ├── netguard.py     socket.connect / getaddrinfo monkey-patch (loopback only)
│   ├── kb.py           Hybrid retrieval: numpy cosine + hand-rolled BM25 + tag boost, RRF
│   ├── extract.py      PDF (pdfplumber → OCR → vision), DOCX, XLSX, image, CSV, TXT
│   ├── chunker.py      Section-aware chunking, tag extraction, OCR tag repair
│   ├── sandbox.py      AST allow-list + subprocess runner for model code
│   ├── outputs.py      DOCX / XLSX / PPTX / PDF / PNG generators + provenance block
│   ├── audit.py        SHA-256 hash-chained JSONL log
│   ├── citecheck.py    Mechanical citation verification
│   ├── plantwatch.py   5 regex rules over kb.search → proactive findings
│   ├── conflicts.py    Restriction-vs-schedule and revision-ambiguity checks
│   ├── preview.py      ⚠ byte-identical copy of plantwatch.py (source viewer missing)
│   ├── accounts.py     SQLite users, bcrypt, roles, approval workflow
│   ├── chatstore.py    SQLite chats/messages/global sources
│   ├── answercache.py  Index-fingerprinted Q→A cache (exact + embedding-similar)
│   └── globalfetch.py  Global mode: spawn fetcher, answer from fetched text
├── services/fetcher.py Stand-alone urllib fetcher with SSRF checks (goes ONLINE)
├── ui/theme.py         All CSS/HTML components (no external assets)
├── scripts/            Synthetic corpus generator (make_corpus.py + 4 builders)
├── data/               Committed runtime state: 13-doc corpus, index, DBs, audit log, generated files
├── gitignore           ⚠ missing leading dot, so it is NOT active
├── golden_questions.json  stale placeholder (real set is data/eval/golden_questions.json)
└── requirements.txt    missing reportlab and pypdf
```

**Services and ports**

| Process | Port | Start | Notes |
|---|---|---|---|
| Streamlit app (UI + agent + all core logic, one process) | 8501 (default) | `streamlit run app.py` | Binds `0.0.0.0` and `::`, CORS off |
| Ollama | 11434 (loopback) | `ollama serve` | chat `qwen2.5:7b-instruct`, embed `nomic-embed-text`, vision `moondream` |
| Sandbox child | none | spawned per `run_python_calculation` | `python -I`, no netguard |
| Fetcher child | none (outbound 80/443) | spawned per Global-mode "Add Source" | the only thing designed to go online |

There is no separate backend, no Node frontend and no Docker setup. The "frontend" is Streamlit.

**Dependencies**: streamlit, bcrypt, pdfplumber (brings pypdfium2), pymupdf
(installed but never imported), pillow, pytesseract, pandas, numpy,
python-docx, openpyxl, python-pptx, matplotlib, requests. **Used but not
listed:** `reportlab` (PDF output + corpus scripts) and `pypdf` (OCR raster
fallback). Needed on the system: Ollama and Tesseract.

---

## 2. Architecture

```mermaid
flowchart LR
  subgraph Browser
    UI[Streamlit client]
  end
  subgraph AppProc["Streamlit process (netguard installed on first page load)"]
    APP[app.py<br/>auth, pages, approval UI]
    AG[agent.py<br/>tool loop, max 8 steps]
    KB[core/kb.py<br/>dense+BM25+tag RRF]
    EX[core/extract.py + chunker.py]
    OUT[core/outputs.py<br/>docx/xlsx/pptx/pdf/png]
    CC[core/citecheck.py]
    PW[core/plantwatch.py + conflicts.py]
    AU[(core/audit.py<br/>audit_chain.jsonl)]
    NG[core/netguard.py]
    DB[(accounts.db / chats.db)]
    AC[(answer_cache.json)]
    GF[core/globalfetch.py]
  end
  subgraph Children["Child processes (NOT guarded by netguard)"]
    SB[sandbox runner<br/>python -I]
    FE[services/fetcher.py]
  end
  OL[(Ollama :11434<br/>qwen2.5 7B / nomic-embed / moondream)]
  TS[(Tesseract)]
  NET{{Internet}}

  UI <-->|websocket| APP
  APP --> AG --> KB
  AG -->|approval-gated| SB
  AG -->|approval-gated| OUT
  APP --> CC & PW & DB & AC
  KB --> EX --> TS
  AG & KB & EX & GF -->|HTTP loopback| OL
  APP & AG & OUT & PW & GF --> AU
  NG -.blocks non-loopback.-> NET
  GF --> FE -->|Global mode only| NET
  APP -. "startup: checkip.amazonaws.com (before netguard)" .-> NET
```

---

## 3. What I ran and what happened

| Part | Result | Evidence / exact error |
|---|---|---|
| `pip install -r requirements.txt` (py3.14) | ✅ installs | pandas 3.0.6, numpy 2.5.3, streamlit 1.64.0 |
| Import every module | ✅ 3.5 s | none |
| `streamlit run app.py` | ✅ starts, ⚠ leaks | Log prints `External URL: http://104.28.222.180:8599`. Streamlit fetched `checkip.amazonaws.com` before netguard was installed. Listens on `0.0.0.0:8599` and `[::]:8599`. |
| Login with `ADMIN_PASSWORD` on the committed DB | ❌ | The committed `data/accounts.db` already contains `admin` (unknown password) and pending user `swas47`, so the bootstrap never runs. It only worked after I deleted the DB. The first click of Sign in then failed with the correct password, and the second worked. |
| Chat page with Ollama down | ✅ degrades | Red banner `WinError 10061`. Each rerun waits ~2 s per failed Ollama call. |
| Security → "Tamper, verify, restore" | ❌ **demo-breaking** | Shows `After editing one byte: Chain intact. 70 records verified`. The code looks for `"actor":"system"`, but records are written as `"actor": "system"` (with a space), so nothing is edited. |
| Security → outbound test / `netguard.self_test()` | ✅ | TCP to 1.1.1.1 and DNS for example.com are both blocked in-process |
| `sandbox.self_test()` | ✅ 9 of 9 as expected (9.7 s) | none |
| Sandbox escape probes (mine) | ❌ | openpyxl `wb.save('<outside path>')` **wrote the file outside the sandbox**. `pd.read_csv('../../config.py')` **read an arbitrary file**. `np.loadtxt` failed with `ImportError: Sandbox: importing 'urllib.parse' is not permitted` (the hook also breaks legitimate numpy calls). |
| `audit.verify()` on committed log | ✅ 54 records | Max line 1014 B |
| Audit record > 8 KB (mine) | ❌ | After logging one 9 KB record: `Record 1 does not link to the previous record`. `_last_record()` only reads the last 8 KB, so the next record restarts at seq 1 and GENESIS, and the chain is broken for good. |
| `kb.search` without Ollama | ✅ BM25 + tag only, 2.4 s | The dense leg silently fails (~2 s connect timeout) |
| Committed index | ⚠ 11 of 13 docs | `SHL-2026-08-27` (scanned PDF): `OCR produced almost nothing (0 chars)`. `PID-CDU2-003` (P&ID PNG): `No text recovered from image`. It was built without Tesseract or a vision model. |
| Rebuild index from a Windows checkout | ❌ **drops the incident report** | `INC-2026-0042`: `PdfminerException: Unexpected EOF`, 0 chunks. `git ls-files --eol` shows 6 reportlab PDFs as `i/lf w/crlf attr/text=auto`: git treats them as text and adds CRs on checkout, which breaks xref offsets. The committed blob parses fine (3 pages, 8403 chars). The other 5 PDFs survive by luck. Fix: `*.pdf binary` (and `*.png`, `*.xlsx`, `*.docx`, `*.npy` binary) + `git add --renormalize .`. |
| OCR, scanned handover log (Tesseract 5.4) | ✅ 1.8–4.5 s | 1476 chars, 2 chunks. Tags P-2104A/B and C-2101 found. Golden facts `9.4` and `Plan 52` are present. OCR noise: "Infonned", "ojl mist", "flash zore", a spurious tag `SHL-2026-08`. The `CONFIDENTIAL…` banner isn't stripped (boilerplate removal skips OCR text). |
| OCR, P&ID drawing | ⚠ 0.9 s, poor | 584 chars of mostly garbled labels ("TEZIOT 118 deg CRUUE OUT"). Only `PSV-2141` and `E-2107` recovered. `P-2104A/B` and `C-2101` are missing. Drawings need the vision model. |
| Rebuild with OCR + embeddings (intact INC PDF) | ✅ 11.6 s, 13 of 13 docs, 89 chunks | Cold nomic load dominated a first run (24 s) |
| Retrieval eval (my script over `data/eval/golden_questions.json`, k=8) | ✅ | **All required docs retrieved: 13/15. At least one: 15/15. Expected facts present in retrieved text: 28/29.** Misses: "what is blocking the seal upgrade" (no SC-2026-11, SPR-ROT-001) and "every document that mentions P-2104B" (no SOP-CDU2-014). Warm search: median 0.04 s, max 0.06 s. With the corrupted INC PDF, all-docs recall drops to 11/15. |
| `plantwatch.scan()` | ⚠ runs (0.9 s warm; 10 s with embed model cold or Ollama down), wrong output | 10 alarms, including **false** ones: `Reading 4.5 is above the 2 limit`, `Reading 11 is above the 4 limit`. The first number on any line containing "limit" is treated as the limit. |
| `conflicts.scan()` | ⚠ 16–27 s cold, 5 identical findings | `Scheduled work falls inside an active restriction window` ×5 on the committed index. On a full rebuild: 12 alarms + 1 caution. |
| DOCX / PPTX / XLSX / PNG generation | ✅ 0.5–1.1 s | The first chart took 13.4 s (matplotlib font-cache build) |
| PDF generation | ❌ | `ModuleNotFoundError: No module named 'reportlab'` |
| Source viewer ("Open <DOC>" button under every cited answer) | ❌ **crashes** | `app.py:545` calls `preview.render` / `preview.describe`, which don't exist. `core/preview.py` is byte-identical to `plantwatch.py`, and the `.pyc` in commit `5e06692` is the same copy, so the original can't be recovered. |
| Frontend network | ✅ | The browser made zero non-origin requests. The Material Symbols font shows `unloaded`, so icons render as text (`keyboard_double_arrow_left`, `visibility`) because `ui/theme.py` forces the sans font onto icon spans. |
| Live LLM / vision | not run | see §3b |

### 3b. Live model run

All of this has now been run against real models. See "Pass 4" (live check
7/9, scorecard routed 15/25) and "Start here → Measured GPU/VRAM facts".
Everything the original audit listed as pending has been done, with these
exceptions:
- Global-mode answers have not been run with a real model.
- `llm.benchmark` was superseded by the timing in answer captions and the
  VRAM table.


---

## 4. Air-gap audit (hidden network calls)

| # | Where | What | Severity for an air-gapped demo |
|---|---|---|---|
| 1 | Streamlit `bootstrap._print_url` → `net_util.get_external_ip()` | HTTP GET `checkip.amazonaws.com` on every start (because `server.headless=true` and no `server.address`). Also UDP `connect(8.8.8.8)` to find the LAN IP. Both run **before** `netguard.install()`, so the "0 blocked" counter never sees them. | ✅ Fixed in pass 2: `server.address="127.0.0.1"` means no lookup at all, and `launch.py` installs the guard before Streamlit loads, so any attempt would be blocked and audited. Verified end to end: zero blocked attempts on startup. |
| 2 | Global mode (`core/globalfetch.py` → `services/fetcher.py`) | Real outbound HTTP by design, from an unguarded child process | ✅ Pass 2: off by default, admin-only, red CONTROLLED EGRESS banner, every fetch audited. |
| 3 | Ollama desktop app (Windows tray, auto-started at login and auto-restarts the server) | Background update checks to ollama.com | Medium. For the demo, quit the tray app and run `ollama serve` headless, or block `ollama*.exe` outbound in Windows Firewall. |
| 4 | `core/llm.py:pull_model` | `/api/pull` downloads from the internet | Low (never called), but it is a live capability |
| 5 | Sandbox child | netguard is not installed there. Only the import hook and the static check stop `socket`/`urllib`. | ✅ Pass 2: audit-hook guard refuses sockets in the child, plus the Job Object one-process limit. Still no OS firewall. |
| — | Browser assets, Google Fonts, next/font | None found. `theme.py` uses system fonts. There is no Node frontend. | ✅ |
| — | Telemetry | `gatherUsageStats=false` ✅. No posthog, sentry, segment, chromadb or LangSmith. | ✅ |
| — | HF hub / PaddleOCR / docling / unstructured / runtime pip or npm | None used. OCR is Tesseract, models come from Ollama. | ✅ (no `HF_HUB_OFFLINE` needed today) |

Also note: netguard is in-process monkey-patching. It doesn't cover `ctypes`,
subprocesses or other processes. The README states this honestly.

---

## 5. Feature inventory

| Feature | State |
|---|---|
| Login / register / admin approval / roles | Works. Roles are enforced (pass 5): employee reads, operator also runs code and makes files, admin manages. Permission table on the Security page. |
| Private chat with tool-calling agent | Works with real models (live check, pass 4/5) |
| Approval gate for code and file tools | Works (the UI shows the exact args or code) |
| Hybrid retrieval with tag boosting | Works |
| Citation verification + inline "unverified" marks | Works, but lenient (see bug 10) |
| Answer cache (exact + similar) | Works, per user (pass 5); admins can view others' on the Admin page (audited). |
| Source viewer with highlighted passage | ✅ Works (pass 2): PDF pages boxed, scans via OCR, DOCX/XLSX/TXT as marked text, images as-is |
| Plant Watch + conflict scan | Limit rule fixed (pass 2); the other rules still produce duplicates and one dubious hit |
| Corpus page: upload + rebuild index + tag table | Works. Admin only (enforced in `kb`). Rebuild reads scans, images and drawings with OCR + `core/vision.py` (pass 5). |
| Security page: sandbox self-test, outbound test, attestation, audit export | Works |
| Security page: tamper demo | ✅ Works (pass 1) |
| Global mode: URL fetch + answer from sources | Off by default, admin-only, bannered; SSRF fixed (pass 2) |
| Deliverables: DOCX, XLSX (+ chart), PPTX, PNG chart | Work |
| Deliverables: PDF | ✅ Works (pass 1) |
| Synthetic corpus generator | Present (not re-run) |
| Eval harness for `data/eval/golden_questions.json` | `scripts/eval_retrieval.py` (retrieval), `scripts/eval_router.py` (answers, per model), `scripts/live_check.py` (5 questions end to end) |

---

## 6. Requirement traceability

| # | Requirement (SIH26117) | File(s) | Status | How to demo today |
|---|---|---|---|---|
| R1 | Air-gapped, local open-weight models | `config.py`, `core/llm.py`, `core/netguard.py` | **Mostly done.** Models are local via Ollama. The Streamlit startup leak is fixed and Global mode is off/admin-only (pass 2). Remaining: the Ollama tray updater (use headless `ollama serve` or a firewall rule). | Security page → "Attempt an outbound connection" + Attestation. Pull the network cable first. |
| R2 | Router holding several models, picks per task, accepts new models without redesign | `config/models.yaml`, `core/registry.py`, `core/hardware.py`, `core/router.py`, `scripts/eval_router.py` | **Done in code (pass 3); not yet exercised with real models.** It covers:<br>- a registry of 16 models;<br>- a rule-based classifier across 6 task types;<br>- capability, install and memory filtering with hardware profiles;<br>- audited decisions and a "why this model" caption in the UI;<br>- a scorecard;<br>- adding a model = one YAML entry + `ollama pull` (tested). | Models page: hardware profile, current routing per task, registry, recent decisions, scorecard. Ask a code question and a document question, and compare the 🧭 captions. |
| R3 | Agent loop plans multi-step work, calls local tools, iterates | `agent.py` | **Partial.** Iterative ReAct-style loop (≤8 steps, one tool per turn), no explicit plan. Tools: KB search, equipment dossier, list docs/tags, sandboxed Python, generate docx/pdf/pptx, xlsx, chart. | Chat: "Plot P-2104B vibration vs alert limit and give me a workbook", then approve each gated step. Expand "How this answer was reached". |
| R3a | Tool: file read/write | none | **Missing.** There's no file tool. Writes happen only through generators, and the sandbox can't read inputs (by design). | none |
| R3b | Tool: sandboxed code | `core/sandbox.py` | **Done**, with the escapes in §8 | Security → Run sandbox self-test. Chat calc with approval. |
| R3c | Tool: spreadsheets | `extract.extract_xlsx` (indexing only), `outputs.make_xlsx` | **Partial.** Sheets are flattened to text for RAG. No tool to load a sheet into the sandbox for calculation, so the LLM must copy numbers into `DATA`. | Ask about the vibration log. Generate a workbook. |
| R3d | Tool: internal doc search | `core/kb.py`, `agent._tool_search_kb` | **Done** | Any chat question. Watch the trace. |
| R4 | Multimodal ingestion: scanned PDFs | `extract.extract_pdf` (<90 chars/page → pypdfium2 render → Tesseract) | **Done in code, verified.** OCR recovers the handover log's key facts. The committed index still has 0 chunks for it, so rebuild before the demo (after fixing `.gitattributes`). | Set `SIH_TESSERACT_CMD`, Corpus → Rebuild index, then ask "What did the night shift handover log on 27 Aug record about P-2104B?" |
| R4b | Handwriting | `core/vision.py` | **Partial at best.** The scanned handover log (printed plus handwritten-style entries) extracts 5/5 fields with OCR + vision, and the index now carries its vision transcription too (pass 5). There's no dedicated handwriting test set or model. | none dedicated |
| R4c | Engineering drawings | `core/vision.py`, `extract.extract_image`, `kb.rebuild` | **Partial.** Field extraction from the P&ID: 5/5 fields in the live check and scorecard (granite alone 0/5). Since pass 5 the index built from the UI includes the tiled vision transcription of the drawing next to its OCR text. No symbol or connectivity understanding. **Revision comparison** (pass 6): what changed between two revisions of a drawing, deterministically, with refusal of unrelated drawings, and a draft MOC from it (Drawings page). | Corpus → Rebuild index (admin), then ask about PID-CDU2-003; or `python scripts/live_check.py --skip questions,calculation,deliverables` |
| R4d | Photos | `core/vision.py` | **Partial.** An uploaded photo is indexed with OCR + vision (pass 5), but there's no chat-time "attach an image" flow and no photo test set. | Upload a photo (admin), rebuild, ask about it |
| R5 | Retrieval grounding on org docs | `core/kb.py`, `core/citecheck.py`, `agent._system_prompt` | **Done** (hybrid + tag boost + mechanical cite check). Caveat: bug 10. | Ask "What is the alert limit for P-2104B vs P-2104A?" |
| R6 | Real deliverables: DOCX/XLSX/PPTX | `core/outputs.py`, agent tools | **Done**. Also a DRAFT MOC request (DOCX) from a drawing revision diff, citing procedure clauses (pass 6). PDF works as of pass 1; all 5 formats are covered by tests/test_outputs.py. | "Make a 1-page Word report / a briefing deck on P-2104B return to service" |
| R6b | Working code as a deliverable | `core/sandbox.py` | **Partial.** Code runs and is shown in the approval card, but it is never saved or exported as a `.py` or notebook. | Approval card shows the code |
| R6c | Calculations with steps shown | `sandbox` + approval card | **Partial.** The code is visible before running. The result shows only `Computed: <result>` in the trace. There's no step-by-step calc sheet in the answer or deliverable, and nothing forces the LLM to use the sandbox (prompt only). | none |
| R7 | Visible proof nothing leaves the machine | `netguard.py`, Security page, title block "Egress", `audit.py` | **Done for this process.** Guard installed before Streamlit; tiles, attestation and status bar agree; the tamper drill works; every claim is test-backed (passes 1+2). The limits are stated on the page. | `python launch.py`, then Security → "Attempt an outbound connection", "Tamper with a copy and verify", and the "How each claim is tested" expander |
| R8 | Every action logged (our rule) | `core/audit.py` callers | **Mostly done (pass 1).** Questions, logins/failed logins/logouts, cache hits, uploads, source views, named approvals, every permission refusal (`rbac.denied`) and every admin view of another user's outputs are logged. Still not logged: individual LLM calls, Plant Watch "Ask about this" clicks as a separate event, and file downloads. | Admin → Activity / Audit Logs |

---

## 7. Bugs ranked by demo risk

| # | Risk | Bug | Location | Repro |
|---|---|---|---|---|
| 0 | ✅ Fixed (pass 1) | On any Windows clone, `* text=auto` converts 6 reportlab PDFs to CRLF. `INC-2026-0042` (the narrative centre of the demo) becomes unparseable, and the first "Rebuild index" silently drops it (0 chunks, the error shows only in per-doc notes). | `.gitattributes` | `git ls-files --eol data/documents/`, then rebuild |
| 1 | ✅ Fixed (pass 2) | Clicking any "Open <DOC>" citation button crashes the page with AttributeError. The source viewer module was overwritten by a plantwatch copy. | `app.py:545-549`, `core/preview.py` | Ask any cited question, click "Open …" |
| 2 | ✅ Fixed (pass 1) | The tamper demo can't tamper. It shows an error box that says "Chain intact". | `app.py:808` (compact-JSON needle vs spaced JSON in `audit.py:619`) | Security → Break the chain → Tamper |
| 3 | ✅ Fixed (pass 1) | A fresh clone can't sign in. The committed `accounts.db` has an admin with an unknown password, so `ADMIN_PASSWORD` is ignored. | `data/accounts.db`, `app.py:68-71`, `accounts.init` | Follow the README |
| 4 | ✅ Fixed (pass 2) | Streamlit phones `checkip.amazonaws.com` at startup, before netguard, and the egress counter shows 0 | `.streamlit/config.toml` | Start the app with a packet capture running |
| 5 | ✅ Fixed (pass 2 + 5) | Scanned handover log and P&ID had 0 chunks in the shipped index. The index is no longer shipped; `demo_reset.py` requires both to index, and since pass 5 they're also read by the vision pipeline. | `data/index/*`, `kb.build_index` | Corpus page after a rebuild: 13 docs |
| 6 | ✅ Fixed (pass 1) | PDF deliverable fails on a clean install | `requirements.txt` (reportlab, pypdf) | Ask for a PDF report |
| 7 | ✅ Limit alarms fixed (pass 2); other rules still noisy | Plant Watch shows false alarms ("4.5 above the 2 limit") and conflicts shows 5 duplicate identical findings. Judges will read these. | `plantwatch._rule_limit_breach`, `conflicts.check_restriction_conflicts` | Watch → Run scan |
| 8 | ✅ Fixed (pass 1) | Any audit record > 8 KB permanently breaks the chain. A long `generate_document` payload (logged in full in `agent.approval_requested` / `tool_used`) can trigger it. | `audit._last_record` (8 KB tail) | Log a 9 KB payload, then log again |
| 9 | 🟠 Medium | `Agent.last_citations` is never reset between questions. Old sources count as "verified" and get stamped onto later documents' provenance. | `agent.py:334,383`, `app.py:334` | Ask about doc A, then doc B, then cite A |
| 10 | ✅ Fixed (pass 5) | Answer cache was global: user X got user Y's cached answer. Entries now belong to their user (and record the chat); lookups never cross users. | `core/answercache.py` | `tests/test_isolation.py` |
| 11 | ✅ Fixed (pass 5) | "Files produced" listed every user's generated files. Now only the signed-in user's files for the open chat, from an ownership ledger in `chats.db`. | `app.py`, `core/chatstore.py` | `tests/test_isolation.py` |
| 12 | 🟡 Medium | If the model emits several native `tool_calls`, only the first runs, but all are recorded in history, so the next turn has unanswered calls | `agent.py:443-454` | Model-dependent |
| 13 | 🟡 Medium | Sequential VRAM loading unloads the embed model on every `chat()` call, so every search reloads nomic (thrash) | `llm.use_model` + `kb._dense` | Watch `/api/ps` during a multi-step question |
| 14 | ✅ Fixed (pass 2) | Material icons render as ligature text | `ui/theme.py` font-family overrides | Sidebar collapse arrow, password eye |
| 15 | 🟡 Low | First sign-in click failed with the correct password (seen once) | `app.py:93-102` | Type both fields, click immediately |
| 16 | 🟡 Low | Committed chats show up in a new admin's "Recent Chats" | `data/chats.db` | Log in as admin |
| 18 | 🟡 Low (kept by decision) | The Tesseract path is read from `SIH_TESSERACT_CMD` (+ Program Files guesses). The team convention should be `TESSERACT_CMD`: rename it in `config.py:87` (keep the old name as a fallback) and document it. | `config.py` | none |
| 19 | 🟡 Low | OCR text skips boilerplate stripping (banner lines land in chunks). OCR tag noise creates false tags (`SHL-2026-08`). | `extract.extract_pdf`, `chunker.find_tags` | Rebuild with OCR |
| 17 | ✅ Fixed (pass 1), partly | `gitignore` has no leading dot, so all runtime state, DBs, the audit log and generated files are committed | `/gitignore` | `git check-ignore data/accounts.db` → not ignored |

---

## 8. Security gaps

1. ✅ **(Fixed in pass 2: loopback only, CORS + XSRF on, enforced by the launcher.)** **Network exposure.** Streamlit binds `0.0.0.0`/`::` with `enableCORS=false`, and Streamlit accepts WebSockets from any origin. Anyone on the LAN (or a malicious web page, via cross-site WebSocket) can reach the app. Bind to `127.0.0.1` or set `server.allowedHosts`/`corsAllowedOrigins`.
2. ✅ **(Fixed in pass 2: audit-hook guard, per-task workspace, Job Object memory cap + no child processes.)** **Sandbox file escapes (verified).**
   - Arbitrary read via `pandas.read_*` and `np.load`. Reads are unguarded and the static check only forbids `open()`.
   - Arbitrary write via openpyxl/zipfile, which use `io.open` and bypass the patched `builtins.open`.
   - No memory cap on Windows, so a memory bomb can freeze the demo laptop.
   - No OS-level network isolation in the child.
3. ✅ **(Fixed in pass 2: no auto-redirects, per-hop validation, pinned DNS, no proxies, ports 80/443.)** **Fetcher SSRF bypass.** `urllib.request.urlopen` follows redirects automatically (HTTPRedirectHandler), so the "re-validate every hop" logic never runs: a public URL can 302 to `169.254.169.254` or `127.0.0.1:11434`. There's also a DNS-rebinding TOCTOU between `_check_host` and `urlopen`.
4. ✅ **(Fixed in pass 5: `core/rbac.py`, enforced in the agent and the core functions, refusals audited.)** ~~RBAC is cosmetic.~~ Operator and employee were identical, and any approved user could approve code execution and file writes.
5. ✅ **(Fixed in pass 5 for the cache and the file list.)** ~~Cross-user data leakage.~~ Generated files still share one folder on disk (the app only serves each user their own), and any uploaded document goes into the shared KB for all users, by design.
6. **Auth hardening.** 6-char minimum user password and no lockout or rate limit. (Login success/failure is audited, and the admin password must be 8+ non-default characters, as of pass 1.)
7. **Committed state.** Runtime data (accounts, chats, audit log, index, generated files) is no longer tracked. Old `accounts.db` hashes and an absolute path from the original author's machine (in historical `.pyc` files) remain in git history.
8. **Audit limitations.** The log is writable by the app process. Deletion or truncation is undetectable (acknowledged in the README). There's no signing or anchoring of the head hash. (The 8 KB tail bug is fixed as of pass 1.)
9. **Prompt injection.** Global-mode sources and corpus text go straight into the prompt. Mitigation is prompt wording only. The approval gate is the real backstop.
10. **Uploads.** No size limit. Files are written with the client-supplied name into `data/uploads/`, and any uploaded doc goes into the shared KB for all users.

---

## 9. Dead code

- `core/preview.py`: a duplicate of plantwatch (and what the app actually needs from it is missing)
- `core/__init__.py` `__all__` lists `tools` and `agent`, neither of which exists in `core/`
- `/golden_questions.json`: stale placeholder, superseded by `data/eval/golden_questions.json`
- Defined but never called:
  - `audit.log_session_start`, so "This session" never has a session.start record
  - `extract.ocr_status`, `extract.probe`
  - `llm.supports_native_tools`, `llm.benchmark`, `llm.pull_model`, `llm.chat_stream`
  - `kb.format_for_prompt`, `kb.get_chunk`, `kb.is_ready`
  - `chatstore.delete_chat`
  - `accounts.ROLE_RANK`
  - `agent.system_status`
  - `config.EMBED_DIM_HINT`
- `agent._tool_document` handles `image_paths`, but the tool schema never exposes it, so charts are never embedded in PDF/PPTX
- `answercache.put(trace=…)` is never passed
- `pymupdf` is in requirements but never imported
- README references `docs/` (doesn't exist) and a "Trust tab" (doesn't exist)

---

## 10. Performance bottlenecks

| Where | Cost | Why |
|---|---|---|
| Every Streamlit rerun (`app.py:198 _status()`) | 3 Ollama HTTP calls + full `audit.verify()` (re-hashes the whole log) + `answercache.stats()` (reads and parses the cache JSON). With Ollama down: +~2 s per call. | Runs on every click, including typing and navigation |
| `llm.use_model()` on every `chat()` | Extra `/api/ps` + unload calls per agent step. Evicts the embed model, so each `kb.search` cold-loads nomic. | `SEQUENTIAL_MODEL_LOADING=True` treats the embed model like the vision model |
| Cold start of qwen2.5 7B | See §3b | `OLLAMA_TIMEOUT=300` hides it behind a spinner |
| `audit.log()` | `fsync` per event + tail read | Fine now. `verify()` is O(n) on every page load. |
| `conflicts.scan()` 26.6 s, `plantwatch.scan()` 10 s | Many sequential `kb.search` calls, each embedding the query | Blocking, inside the button handler |
| `kb.search` dense leg | One embed call per query. Silent 2 s failure when Ollama is down. | No timeout tuning, no query-embedding cache |
| `outputs.make_chart` first call | 13.4 s | matplotlib font-cache build. Pre-warm at startup. |
| `answercache.get` "similar" | Embeds every question + pure-Python cosine over ≤400 entries | Adds one embed round-trip even on a cache miss |
| Everything is synchronous in the Streamlit script thread | The UI is frozen during agent runs (up to 8 LLM turns). No streaming (`chat_stream` unused). | none |
