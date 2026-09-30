"""
config.py — every knob for the whole workbench lives here.

If something needs changing (model name, a limit, a folder), change it HERE.
No other file should need editing for normal configuration.
"""

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Folders (created automatically on import)
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
# SIH_DATA_DIR lets tests (and side-by-side demo copies) point every runtime
# path somewhere other than the repo's own data/ folder.
DATA = Path(os.environ.get("SIH_DATA_DIR") or ROOT / "data")
DOCUMENTS = DATA / "documents"          # the corpus
UPLOADS = DATA / "uploads"              # documents added at demo time
INDEX = DATA / "index"                  # knowledge base files
EVAL = DATA / "eval"                    # golden question set
GENERATED = DATA / "generated"          # docx/xlsx/pptx/png the agent produces
LOGS = DATA / "logs"                    # hash-chained audit trail
SANDBOX = DATA / "sandbox"              # scratch space for executed code
DRAWINGS = DATA / "drawings"            # sample P&ID revisions (make_pid_revisions.py)
DRAWING_UPLOADS = DATA / "drawing_uploads"  # Rev A/B added on the Drawings page, per user

for _p in (DATA, DOCUMENTS, UPLOADS, INDEX, EVAL, GENERATED, LOGS, SANDBOX):
    _p.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Ollama — the local model server
# ---------------------------------------------------------------------------
# Loopback only. If this is ever pointed at a non-local address the air-gap
# guard in core/netguard.py will refuse to start.
OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
OLLAMA_TIMEOUT = 300          # seconds; first call after a cold start is slow

# ---------------------------------------------------------------------------
# Models: the router (core/router.py) picks one per task from the registry
# ---------------------------------------------------------------------------
# Every model the workbench may use is described in config/models.yaml
# (capabilities, memory, licence, quality/speed). Adding one is an entry there
# plus `ollama pull` - no code change. SIH_MODEL_REGISTRY overrides the path.
MODEL_REGISTRY = ROOT / "config" / "models.yaml"

# The three fixed roles this used to be. They are now PREFERENCES: set one
# (or SIH_CHAT_MODEL / SIH_EMBED_MODEL / SIH_VISION_MODEL) and the router
# prefers that model whenever it is installed, capable and fits in memory.
CHAT_MODEL = os.environ.get("SIH_CHAT_MODEL", "qwen2.5:7b-instruct")
CHAT_MODEL_FALLBACKS = ["llama3.1:8b", "qwen2.5:3b-instruct", "qwen2.5:7b"]
EMBED_MODEL = os.environ.get("SIH_EMBED_MODEL", "nomic-embed-text")
EMBED_DIM_HINT = 768
VISION_MODEL = os.environ.get("SIH_VISION_MODEL", "moondream")
VISION_MODEL_FALLBACKS = ["llava:7b", "qwen2.5vl:7b", "minicpm-v"]

# Memory the router always leaves free for the OS, the app and the browser.
ROUTER_RESERVE_RAM_GB = 2.0
# VRAM the router assumes Ollama cannot use, below what nvidia-smi reports
# free. Ollama keeps a 457 MiB minimum, and on Windows (WDDM) it also sees
# ~0.8 GB less free VRAM than nvidia-smi. Calibrated on the RTX 3050 6 GB:
# with 5.9 GB free per nvidia-smi, Ollama put at most 4.3 GB of a 7B model on
# the GPU (5.38 GB needed -> split) while 3.1 GB and 2.4 GB models loaded
# fully. 1.2 GB reproduces exactly that. Override with SIH_VRAM_RESERVE_GB.
ROUTER_RESERVE_VRAM_GB = float(os.environ.get(
    "SIH_VRAM_RESERVE_GB", "1.2" if os.name == "nt" else "0.5"))
# Optional small-model tie-break for the task classifier. Off by default: the
# rule-based classifier decides; the model is only asked when two task types
# tie and it is installed.
ROUTER_LLM_TIEBREAK = os.environ.get("SIH_ROUTER_LLM_TIEBREAK", "0") == "1"
ROUTER_TIEBREAK_MODEL = "qwen2.5:1.5b-instruct"

# Where scripts/eval_router.py writes its scorecards (the app shows latest).
SCORECARDS = DATA / "scorecards"

# Generation settings
TEMPERATURE = 0.1             # low: we want faithful extraction, not prose
NUM_CTX = 8192                # context window; raise only if VRAM allows
NUM_PREDICT = 1400            # max tokens in a reply

# VRAM discipline. With 8-12 GB shared across a team, never hold two models.
SEQUENTIAL_MODEL_LOADING = True
# Keep the chat model resident between questions: reloading a model costs
# 10-35 s on the reference laptop. launch.py preloads it at start-up.
KEEP_ALIVE = "30m"            # how long Ollama holds a model after last use
# Run embeddings on the CPU. nomic-embed-text is tiny and fast there, and on
# a 6 GB GPU its 0.3 GB of VRAM is the difference between a model fitting
# fully on the GPU or splitting.
EMBED_ON_CPU = True
KEEP_ALIVE_RELEASE = 0        # value used to force-unload a model

# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------
CHUNK_TARGET_WORDS = 220      # a chunk is roughly a paragraph or table block
CHUNK_OVERLAP_WORDS = 45
RETRIEVE_K = 6                # chunks handed to the model per search
RETRIEVE_CANDIDATES = 30      # candidates considered before fusion
RETRIEVE_PER_DOC_CAP = 3      # max chunks from one document in a focused search
RRF_K = 60                    # reciprocal-rank-fusion constant
TAG_BOOST = 2.0               # weight for an exact equipment-tag / doc-id match
PLANTWATCH_HORIZON_DAYS = 45

# A refinery runs on identifiers like P-2104B, PSV-2141, SOP-CDU2-014,
# WO-26-15118, INC-2026-0042. Pure semantic search is bad at these; exact
# matching is essential. This pattern is what makes the hybrid search work.
TAG_PATTERN = r"\b(?:[A-Z]{1,5}-\d{2,4}(?:-\d{2,5})?[A-Z]?|[A-Z]{2,6}-[A-Z0-9]{2,8}-\d{2,4}|CAPA-\d{4}-\d|H\d-\d{2})\b"

# ---------------------------------------------------------------------------
# Document extraction
# ---------------------------------------------------------------------------
# If a PDF page yields fewer than this many characters of real text, treat the
# page as a scan and send it to OCR.
OCR_TRIGGER_CHARS = 90
OCR_DPI = 300                 # render resolution for OCR
OCR_LANG = "eng"
# Rebuild from the UI (and scripts/demo_reset.py) reads scanned pages, images
# and drawings with core/vision.py: OCR plus a tiled transcription by the
# routed vision model. Off = OCR only (faster; no vision model needed).
INDEX_WITH_VISION = os.environ.get("SIH_INDEX_WITH_VISION", "1") != "0"

# Drawing revision comparison (core/revdiff.py). Deterministic: these set
# how strict alignment is and how small a change may be; no model is
# involved.
REVDIFF_DPI = 300                  # PDF rasterisation
REVDIFF_ALIGN_MAX_SIDE = 2400      # feature matching runs on a downscaled copy
REVDIFF_ORB_FEATURES = 8000
REVDIFF_MIN_INLIERS = 40
REVDIFF_MIN_INLIER_RATIO = 0.30
REVDIFF_MAX_REPROJ_PX = 3.0        # full-resolution px, RMS over inliers
REVDIFF_MIN_INK_OVERLAP = 0.80     # below this the drawings are not the same
REVDIFF_GOOD_INK_OVERLAP = 0.93
REVDIFF_TOLERANCE_MM = 0.35        # alignment-quality check, and the most
                                   # positional slack the diff may use
REVDIFF_MIN_COMPONENT_PX = 20      # speckle filter
REVDIFF_MIN_REGION_MM2 = 0.5       # a change smaller than this is ignored
REVDIFF_MERGE_GAP_MM = 6.0         # components closer than this are one change
REVDIFF_OCR_MARGIN_MM = 8.0        # text read around a region
REVDIFF_ADDED_MAX_RATIO = 0.30     # removed/(added+removed) below -> added
REVDIFF_REMOVED_MIN_RATIO = 0.70   # ... above -> removed; between -> modified
OCR_MAX_GLYPH_MM = 6.0             # bigger connected ink isn't a character
# Documents a drafted MOC request (core/moc_draft.py) cites its clauses
# from; empty = the whole corpus.
MOC_CLAUSE_SOURCES = ["MOC-GUIDE-001"]
# Windows installs Tesseract here by default. Left as None = "find it on PATH".
TESSERACT_CMD = os.environ.get("SIH_TESSERACT_CMD") or None
TESSERACT_WINDOWS_GUESSES = [
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
]

# ---------------------------------------------------------------------------
# Sandbox for agent-written code
# ---------------------------------------------------------------------------
SANDBOX_TIMEOUT = 25          # seconds of wall clock
SANDBOX_MEMORY_MB = 1024      # enforced on Linux/macOS; advisory on Windows
SANDBOX_MAX_OUTPUT = 20000    # characters of stdout kept

# Only these modules can be imported by generated code. Anything else raises
# before it can run. Deliberately excludes os, sys, subprocess, socket,
# shutil, requests, urllib.
SANDBOX_ALLOWED_IMPORTS = {
    "math", "statistics", "json", "csv", "re", "datetime", "decimal",
    "fractions", "itertools", "functools", "collections", "textwrap",
    "random", "string", "typing", "dataclasses", "enum", "copy", "heapq",
    "bisect", "operator", "numbers", "time",
    "pandas", "numpy", "openpyxl", "matplotlib", "mpl_toolkits",
    "pandas._libs", "numpy._core",
}
# Private stdlib helpers that the allowlisted modules import lazily from C
# code, where Python reports the model's own frame as the importer.
# datetime.strptime -> _strptime failed the first live scorecard ("importing
# '_strptime' is not permitted"). The runtime hook lets these through; an
# import statement naming one in the model's code is still refused by the
# static check, which only accepts SANDBOX_ALLOWED_IMPORTS.
SANDBOX_IMPLICIT_IMPORTS = {
    "_strptime", "_datetime", "_pydatetime", "_decimal", "_pydecimal",
    "_json", "_statistics", "_random", "_heapq", "_bisect", "_csv",
    "_operator", "_functools", "_collections", "_string", "encodings",
    "calendar", "locale", "_locale",
}

# ---------------------------------------------------------------------------
# Human-in-the-loop approval gate
# ---------------------------------------------------------------------------
# When True, any tool marked requires_approval pauses and waits for a click.
# Leave this ON for the demo: it is one of the differentiators.
REQUIRE_APPROVAL = True

# ---------------------------------------------------------------------------
# Air-gap enforcement
# ---------------------------------------------------------------------------
# When True, this process physically cannot open a socket to anything except
# loopback. Any attempt is blocked and recorded in the audit trail.
ENFORCE_AIRGAP = True
# Destinations this process may connect to. 0.0.0.0 and "" are deliberately
# absent: they are bind wildcards, never a legitimate place to connect to.
AIRGAP_ALLOWED_HOSTS = {"127.0.0.1", "::1", "localhost"}

# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------
MAX_AGENT_STEPS = 8           # hard stop, so a confused model cannot spin
MAX_TOOL_RESULT_CHARS = 6000  # truncate a tool result before feeding it back

# ---------------------------------------------------------------------------
# Audit trail
# ---------------------------------------------------------------------------
AUDIT_FILE = LOGS / "audit_chain.jsonl"
AUDIT_ENABLED = True

# ---------------------------------------------------------------------------
# Branding for generated documents
# ---------------------------------------------------------------------------
APP_NAME = "Sovereign AI Workbench"
APP_SUBTITLE = "On-premise agentic document intelligence"
PROBLEM_ID = "SIH26117"
ORG = "Mangalore Refinery and Petrochemicals Limited"
OUTPUT_FOOTER = (
    "Generated on-premise by the Sovereign AI Workbench. No data left this "
    "machine. Source documents are synthetic prototype data."
)


def describe() -> dict:
    """Configuration summary, shown in the UI so nothing is hidden."""
    return {
        "chat_model": CHAT_MODEL,
        "embed_model": EMBED_MODEL,
        "vision_model": VISION_MODEL,
        "ollama_host": OLLAMA_HOST,
        "sequential_model_loading": SEQUENTIAL_MODEL_LOADING,
        "airgap_enforced": ENFORCE_AIRGAP,
        "approval_gate": REQUIRE_APPROVAL,
        "retrieve_k": RETRIEVE_K,
        "chunk_words": CHUNK_TARGET_WORDS,
        "sandbox_timeout_s": SANDBOX_TIMEOUT,
        "max_agent_steps": MAX_AGENT_STEPS,
    }
