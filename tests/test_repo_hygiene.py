"""Regression tests for repository hygiene (ignore rules)."""

import subprocess

from conftest import ROOT


def _ignored(path: str) -> bool:
    r = subprocess.run(["git", "check-ignore", "-q", "--no-index", path],
                       cwd=ROOT)
    return r.returncode == 0


def test_ignore_file_is_active():
    # It used to be committed as "gitignore" (no dot), which git never reads.
    assert (ROOT / ".gitignore").is_file()
    assert not (ROOT / "gitignore").exists()


RUNTIME_PATHS = [
    "data/accounts.db", "data/chats.db", "data/accounts.db.bak",
    "data/chats.db-wal", "data/accounts.db-shm",
    "data/logs/audit_chain.jsonl", "data/index/chunks.json",
    "data/index/vectors.npy", "data/index/answer_cache.json",
    "data/generated/report_x.docx", "data/uploads/new.pdf",
    "data/sandbox/run_1/out.xlsx", "data/settings.json",
    "data/_reset_backups/20260101/accounts.db",
    "data/scorecards/latest.json",
]


def test_runtime_data_is_ignored():
    for p in RUNTIME_PATHS:
        assert _ignored(p), p


def test_corpus_and_eval_set_are_not_ignored():
    for p in ("data/documents/SOP-CDU2-014_Rev4_Pump_Changeover.pdf",
              "data/documents/manifest.json",
              "data/eval/golden_questions.json"):
        assert not _ignored(p), p


def test_virtualenv_and_caches_are_ignored():
    for p in (".venv/Lib/site.py", "venv/x", "core/__pycache__/kb.cpython-314.pyc",
              ".pytest_cache/v", ".env"):
        assert _ignored(p), p


# --- pass 5: setup docs match what the router actually uses -------------------
ROUTER_MODELS = ("llama3.2:3b", "qwen2.5-coder:7b", "qwen2.5:7b",
                 "granite3.2-vision:2b", "nomic-embed-text")


def test_readme_lists_every_model_the_router_uses_with_sizes():
    import re
    from core import registry
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    reg = registry.load()
    for tag in ROUTER_MODELS:
        line = next((ln for ln in readme.splitlines()
                     if re.match(rf"ollama pull {re.escape(tag)}(\s|$)", ln)),
                    None)
        assert line, f"README step 2 must pull {tag}"
        size = re.search(r"#\s*([\d.]+) GB", line)
        assert size, f"README must give the download size of {tag}"
        spec = reg.match_installed(tag) or reg.match_installed(f"{tag}:latest")
        assert spec, f"{tag} is not in config/models.yaml"
        assert abs(float(size.group(1)) - spec.download_gb) <= 0.1, tag
    # The registry's tag for the 7B chat model, without a second download.
    assert "ollama cp qwen2.5:7b qwen2.5:7b-instruct" in readme
    assert reg.get("qwen2.5:7b-instruct")
    assert "OLLAMA_KV_CACHE_TYPE" in readme and "server.log" in readme


def test_claude_md_has_no_stale_setup_facts():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    for stale in ("still tracked", "~4.3 GB", "~18 tok/s",
                  "partly committed"):
        assert stale not in text, stale
    assert "OLLAMA_KV_CACHE_TYPE=q8_0" in text
