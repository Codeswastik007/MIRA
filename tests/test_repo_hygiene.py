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
