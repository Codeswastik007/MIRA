# MIRA — Sovereign AI Workbench

**Smart India Hackathon 2026 · Problem Statement SIH26117 · Team LocalHost (S155)**

An on-premise, agentic AI workbench for confidential industrial document intelligence — built for **Mangalore Refinery and Petrochemicals Limited (MRPL)**.

MIRA (Multi-Modal Intelligent Retrieval and Automation) lets a plant engineer ask questions across SOPs, incident reports, maintenance logs, and inspection checklists in plain English, and get back cited, verifiable answers — without a single byte of company data ever leaving the machine it runs on.

---

## Why this exists

Refinery operations run on paper: SOPs, safety circulars, HAZOP registers, work orders, scanned handover logs. Finding the right fact today means digging through folders by hand. Sending that data to a cloud AI service isn't an option for confidential industrial work — so MIRA runs entirely local, with every safety property proven in code, not just claimed in a slide.

## What makes it different

| Feature | What it does |
|---|---|
| **Proven air-gap** | The process is code-level incapable of an outbound connection — not just "offline by convention." Demonstrable live: try to reach the internet, watch it get blocked and logged, even with Wi-Fi on. |
| **Tamper-evident audit trail** | Every query, approval, and file generated is hash-chained. Edit one byte anywhere in the log and verification catches it instantly. |
| **Hybrid retrieval** | Dense embeddings + BM25 keyword search + exact equipment-tag matching (`P-2104A` ≠ `P-2104B`, and pure semantic search gets that wrong). |
| **Mechanical citation verification** | Every answer's citations are checked in code against what was actually retrieved — not just requested by prompt. Unverified claims are flagged, never hidden. |
| **Plant Watch** | Scans the corpus unprompted and surfaces overdue actions, expiring certifications, and out-of-limit readings before anyone asks. |
| **Conflict detection** | Cross-checks documents against each other — a safety restriction that contradicts a scheduled job, or a procedure referencing an unapproved draft revision. |
| **Human approval gate** | Code execution and file generation pause for an explicit human click. Nothing runs unattended. |
| **Private / Global knowledge modes** | Private mode answers only from indexed company documents. Global mode answers only from explicit, user-approved public URLs — fetched through an isolated subprocess so the reasoning engine itself never touches the network. |
| **Role-based accounts** | Registration → admin approval → Admin / Operator / Employee roles, all logged. |

## Architecture

```
Browser  ──►  Streamlit app (app.py)
                 │
                 ├── core/accounts.py     user accounts, roles, approval workflow
                 ├── core/chatstore.py    persisted chats & messages
                 ├── core/kb.py           hybrid retrieval (dense + BM25 + tags)
                 ├── core/llm.py          local model calls via Ollama
                 ├── core/citecheck.py    mechanical citation verification
                 ├── core/plantwatch.py   unprompted findings scan
                 ├── core/conflicts.py    cross-document contradiction checks
                 ├── core/globalfetch.py  Global-mode answer pipeline
                 ├── services/fetcher.py  isolated subprocess — the ONLY thing
                 │                        that may open a socket, ever
                 ├── core/sandbox.py      restricted code execution for the agent
                 ├── core/audit.py        hash-chained tamper-evident log
                 ├── core/netguard.py     process-level air-gap enforcement
                 └── agent.py             tool-calling agent loop + approval gate

Ollama (local)  ◄── qwen2.5:7b-instruct (chat) · nomic-embed-text (embeddings)
```

## Running it locally

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Make sure Ollama is running with the models pulled
#    (set the Ollama settings in "Ollama settings" below first).
#    These are the five models the router uses on the reference laptop
#    (RTX 3050 6 GB, 16 GB RAM), about 14 GB of downloads in total:
ollama pull llama3.2:3b             # 2.0 GB  document Q&A, drafting, extraction
ollama pull qwen2.5-coder:7b        # 4.7 GB  code and calculations
ollama pull qwen2.5:7b              # 4.7 GB  general 7B chat model
ollama cp qwen2.5:7b qwen2.5:7b-instruct   # same weights under the registry's tag, no second download
ollama pull granite3.2-vision:2b    # 2.4 GB  vision: scans, drawings, photos
ollama pull nomic-embed-text        # 0.3 GB  embeddings for search
ollama list                         # all five, plus the qwen2.5:7b-instruct alias
#    Different hardware? The Models page (or router.recommend()) says
#    which models fit. `ollama serve` is only needed if the Ollama app
#    isn't already running.
ollama serve

# 3. Set your admin password (required on every start; the app refuses to run
#    without a real one). On first run, when no accounts database exists yet,
#    it creates the `admin` account with this password. data/accounts.db is
#    local state and is never committed.
export ADMIN_PASSWORD="<your own password, 8+ chars>"      # Mac/Linux
$env:ADMIN_PASSWORD = "<your own password, 8+ chars>"       # Windows PowerShell

# 4. (Recommended) point at Tesseract explicitly - if set, it must be valid
$env:SIH_TESSERACT_CMD = "C:\Program Files\Tesseract-OCR\tesseract.exe"

# 5. Before a demo: clean state, fresh index, admin seeded, READY/NOT READY
python scripts/demo_reset.py

# 6. Run it - always through the launcher, never `streamlit run` directly:
#    it installs the air-gap guard before Streamlit loads and refuses to
#    start on an unsafe configuration
python launch.py
```

Open http://127.0.0.1:8501. First login: username `admin`, password whatever you set above. (Already have a `data/accounts.db` from an earlier run? Its admin keeps its old password; run `scripts/demo_reset.py` to re-seed.)

### Ollama settings (do this once per machine)

Turn on flash attention and an 8-bit KV cache. Every model then takes 0.2–0.4 GB less memory, which matters on a 6 GB laptop GPU.

**Windows.** Set them as user environment variables:

```powershell
setx OLLAMA_FLASH_ATTENTION 1
setx OLLAMA_KV_CACHE_TYPE q8_0
```

Then **restart Ollama**: quit it from the system tray (right-click → Quit Ollama), then start it again from the Start menu. Setting the variables does not restart Ollama, and a running Ollama ignores them.

**macOS (app):** `launchctl setenv OLLAMA_FLASH_ATTENTION 1` and `launchctl setenv OLLAMA_KV_CACHE_TYPE q8_0`, then quit and reopen Ollama.

**Linux (systemd):** `sudo systemctl edit ollama`, then add these three lines:

```
[Service]
Environment="OLLAMA_FLASH_ATTENTION=1"
Environment="OLLAMA_KV_CACHE_TYPE=q8_0"
```

Then run `sudo systemctl restart ollama`.

**Verify.** Each time Ollama starts, it logs a `server config` line. The latest one must contain `OLLAMA_FLASH_ATTENTION:true` and `OLLAMA_KV_CACHE_TYPE:q8_0`.

| OS | Where the log is |
|---|---|
| Windows | `%LOCALAPPDATA%\Ollama\server.log` |
| macOS | `~/.ollama/logs/server.log` |
| Linux | `journalctl -u ollama` |

On Windows, this prints the latest line:

```powershell
Select-String -Path "$env:LOCALAPPDATA\Ollama\server.log" -Pattern "server config" | Select-Object -Last 1
```

If it still shows `OLLAMA_FLASH_ATTENTION:false` or an empty `OLLAMA_KV_CACHE_TYPE:`, Ollama wasn't really restarted. Check Task Manager for leftover `ollama*.exe` processes, end them, and start Ollama again.

**Laptops with a small NVIDIA GPU:** set your browser to the integrated GPU (Windows Settings → Display → Graphics). A browser on the NVIDIA GPU can hold about 1 GB of VRAM.

## Drawings page: revision comparison and draft MOC

**Drawings** (sidebar) compares two revisions of one drawing and drafts a Management of Change request from what changed. No model decides what changed. `core/revdiff.py` aligns Rev B onto Rev A (ORB + RANSAC, refined with ECC), then takes the pixel difference, and reads tags from the PDF text layer or by OCR.

1. **Choose two revisions.** Either upload Rev A and Rev B (PDF, PNG, JPG, TIF or BMP; a scan works), or click **Use the sample revisions**.
2. **Compare.** The request waits at the approval gate; approve it. You get:
   - a redlined overlay: green added, red removed, orange modified, with numbered callouts;
   - the change table;
   - a downloadable redline PDF.

   If the two files are not revisions of the same drawing, the comparison is **refused**. You see the reason and the alignment numbers (e.g. how much of the linework agrees), never a change list.
3. **Draft MOC.** This also waits for approval. It writes a DRAFT MOC request (DOCX):
   - every change with a redline thumbnail;
   - the affected tags, HAZOP screening prompts, documents to update, reviews and approval route;
   - section 9 cites the clauses of the site MOC procedure (`MOC-GUIDE-001`, synthetic) that apply to each kind of change.

   The originator is your display name. The change category comes from the drafting model the router picks; a "Temporary" answer is rejected unless the drawing says temporary, and the rules decide if the model's answer is rejected.

Both steps need the **Operator** (or Admin) role. An Employee is refused, and the refusal is recorded in the audit trail. Uploads and results belong to your user and the page's own "Drawing comparison" chat. In a chat, a request like "compare these drawing revisions" is routed to the same tools.

The sample pair is a synthetic P&ID with four known changes: an added valve HV-2131, a new PSV-2142, FIC-2105 renamed FIC-2115, and a removed drain line. It also includes a skewed "scan" of Rev B and an unrelated drawing for the refusal case. To regenerate them yourself:

```bash
python scripts/make_pid_revisions.py
```

It writes to `data/drawings/` (or pass an output folder), including `PID-CDU2-007_ground_truth.json` with every deliberate change. The comparison's thresholds are the `REVDIFF_*` settings in `config.py`.

## Project structure

```
├── app.py                  Streamlit interface — the whole app's entry point
├── config.py                All configuration in one place
├── agent.py                  Tool-calling agent loop + approval gate
├── requirements.txt
├── .streamlit/config.toml    Streamlit theme (dark, matches ui/theme.py)
├── ui/
│   └── theme.py              Design system — every panel, pill, and color
├── services/
│   └── fetcher.py             Isolated SSRF-safe URL fetcher (Global mode)
├── core/                      Engine room — see architecture diagram above
├── scripts/                   Synthetic corpus generator
│   ├── make_corpus.py
│   ├── corpus_spec.py
│   ├── build_pdfs.py
│   ├── build_office.py
│   ├── build_scanned.py
│   └── make_pid_revisions.py  Sample P&ID revision pair (+ scan, unrelated sheet, ground truth)
├── docs/                      Pitch materials (judge Q&A, pitch script, etc.)
└── data/                      Runtime-generated — gitignored, not in the repo
```

## Honest limitations

Said openly, on purpose — a project that names its own limits is more credible, not less:

- The air-gap guarantee covers this Python process; it is not a claim about the entire machine or network.
- Tamper-evidence detects *alteration* of the audit log; it cannot detect a log file being deleted outright.
- The corpus is synthetic, built to be internally consistent and to exercise every extraction path — it is explicitly not real MRPL data.
- Sandbox code execution is prototype-grade: sufficient to demonstrate the control, not hardened for production.

## Team — LocalHost (S155)

| Name | Role |
|---|---|
| _add yourself_ | |
| _add teammate_ | |
| _add teammate_ | |
| _add teammate_ | |

## License

_Not yet decided as a team — add one here if you want the repo to have one. Not required for the hackathon submission itself._
