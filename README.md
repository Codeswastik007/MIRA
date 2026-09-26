# Sovereign AI Workbench — SIH26117 (MRPL)

An air-gapped, local AI assistant for refinery documents: ingest SOPs,
maintenance logs, inspection checklists and incident reports, ask questions
grounded in them, get audited calculations and generated Word/Excel/
PowerPoint/PDF reports out — all on one laptop, no internet required.

## Folder structure

```
project_root/
  config.py           every setting: models, folders, limits, feature flags
  agent.py            the reasoning loop: LLM + tools + approval gate
  app.py              Streamlit UI (thin — renders agent.py, no logic of its own)
  requirements.txt
  core/
    __init__.py
    llm.py            the only file that talks to Ollama (chat, embed, vision)
    kb.py             hybrid search: dense + BM25 + exact tag match, fused with RRF
    chunker.py        splits extracted text into searchable chunks, finds tags
    extract.py        PDF/DOCX/image -> text, with OCR fallback for scans
    sandbox.py         runs model-written Python safely (static check + subprocess + rlimits)
    outputs.py         generates docx/xlsx/pptx/pdf/png with a provenance stamp
    netguard.py        blocks any outbound socket except loopback, provably
    audit.py           hash-chained, tamper-evident log of everything that happened
  data/
    documents/         the corpus
    uploads/           documents added at demo time
    index/             chunks.json, vectors.npy, index_meta.json
    eval/              golden_questions.json (see below)
    generated/         docx/xlsx/pptx/png the agent produces
    logs/               audit_chain.jsonl
    sandbox/            scratch space for executed code
```

Everything under `core/` uses absolute imports (`from core import audit`),
which is why the folder layout above has to match exactly — `config.py`,
`agent.py` and `app.py` sit one level above the `core/` package.

## The two demo differentiators

1. **Air-gap enforcement, proven not claimed.** `netguard.install()` (called
   once, at the top of `app.py`) patches this process's socket layer so it
   physically cannot open a connection to anything but `127.0.0.1`. You can
   leave Wi-Fi on during the demo and run the self-test on the **Air-Gap**
   tab — it deliberately tries to reach a public address and you watch it
   get blocked, live, with a counter.

2. **Human approval gate.** Anything that runs code (`run_python_calculation`)
   or writes a file (`generate_document`, `generate_spreadsheet`,
   `generate_chart`) pauses. The model's request sits in `agent.pending`,
   the UI shows exactly what it wants to do, and nothing executes until a
   person clicks Approve. This is real — verified end to end, not a UI mock.

## Why hybrid search instead of a vector database (ChromaDB)

A refinery question is half meaning, half identifier: *"what's the alert
limit for P-2104B?"* Embeddings are good at "alert limit" and bad at
"P-2104B" — a pure vector store will happily confuse P-2104B with P-2104A
because they're nearly identical in embedding space. `kb.py` runs three
searches (dense cosine, BM25, exact tag match) and fuses them with
Reciprocal Rank Fusion, so an exact tag hit always outranks a fuzzy
semantic near-miss. It's plain numpy + stdlib — no extra install, no extra
failure mode, and if the corpus ever grew past a few hundred thousand
chunks the seam to swap in FAISS is exactly `kb.search()`'s signature.

## Running it

```bash
pip install -r requirements.txt --break-system-packages   # Linux/macOS shown; Windows: drop the flag
ollama pull qwen2.5:7b-instruct
ollama pull nomic-embed-text
ollama serve                       # separate terminal, leave running
streamlit run app.py
```

First run: go to the **Knowledge Base** tab, upload documents (or point
`data/documents/` at the pre-built corpus), click **Rebuild index**. Only
then will the Chat tab have anything to answer from.

Tesseract OCR is a separate Windows install (not pip) — needed only for
scanned/image documents. `config.py` has the common install-path guesses
built in; the `.exe` itself has to be downloaded and installed manually on
each laptop.

## Testing the tool-calling loop

Test read-only first, before anything sandbox/document related:

> "What is SOP-CDU2-014 about?"

This should call `search_knowledge_base`, not pause for approval, and answer
with a citation. Once that works, try something that should trigger the
approval gate:

> "Calculate the average of these vibration readings: 3.9, 4.2, 5.1, 7.8, 9.4"

You should see an Approve/Reject prompt before any code runs.

## What's still needed before demo day (tracked separately)

- Populate `data/eval/golden_questions.json` with real questions/answers once
  the corpus is final (`golden_questions.json` at the project root is a
  starter template showing the shape — move it into `data/eval/`).
- Confirm Tesseract is installed on both laptops.
- Run `kb.build_index()` once against the real corpus and confirm it worked.
- Local Qwen install on the RTX 3050 laptop (currently borrowing the RTX
  5060 over the network as a stopgap — `netguard.py` will block that once
  each laptop runs its own independent copy, which is the actual fix).
