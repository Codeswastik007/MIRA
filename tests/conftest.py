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


@pytest.fixture
def fresh_dbs(tmp_path, monkeypatch):
    """Empty accounts/chats databases for one test."""
    from core import accounts, chatstore
    monkeypatch.setattr(accounts, "DB_PATH", tmp_path / "accounts.db")
    monkeypatch.setattr(chatstore, "DB_PATH", tmp_path / "chats.db")
    return tmp_path


ADMIN_PW = "correct-horse-battery-staple"


@pytest.fixture
def app(fresh_dbs, audit_file, monkeypatch):
    """Run app.py in-process with Streamlit's AppTest, isolated DBs + audit."""
    from streamlit.testing.v1 import AppTest
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN_PW)
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60)
    return at


def button(at, label):
    return next(b for b in at.button if b.label == label)


def sign_in(at, username="admin", password=ADMIN_PW):
    at.run()
    at.text_input(key="li_user").input(username)
    at.text_input(key="li_pass").input(password)
    button(at, "Sign in").click().run()
    return at
