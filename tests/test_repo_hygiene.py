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


def test_virtualenv_and_caches_are_ignored():
    for p in (".venv/Lib/site.py", "venv/x", "core/__pycache__/kb.cpython-314.pyc",
              ".pytest_cache/v", ".env"):
        assert _ignored(p), p
