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
ollama pull qwen2.5:7b-instruct
ollama pull nomic-embed-text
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
│   └── build_scanned.py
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
