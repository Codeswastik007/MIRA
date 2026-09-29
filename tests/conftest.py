"""Shared test setup.

Every test runs against a throwaway data directory (SIH_DATA_DIR), so the
suite never appends to the tracked audit log, databases or index under data/.
Tests that need the real corpus read it from REPO_DOCUMENTS explicitly.
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO_DOCUMENTS = ROOT / "data" / "documents"

# Must happen before anything imports config.
os.environ["SIH_DATA_DIR"] = tempfile.mkdtemp(prefix="mira-test-data-")
sys.path.insert(0, str(ROOT))


@pytest.fixture
def audit_file(tmp_path, monkeypatch):
    """A fresh, empty audit chain for one test."""
    import config
    path = tmp_path / "audit_chain.jsonl"
    monkeypatch.setattr(config, "AUDIT_FILE", path)
    return path
