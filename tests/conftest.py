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


_KB_FILES = (("CHUNKS_FILE", "chunks.json"), ("VECTORS_FILE", "vectors.npy"),
             ("META_FILE", "index_meta.json"))
_KB_STATE = ("_CHUNKS", "_VECTORS", "_META", "_BM25", "_TAG_MAP", "_LOADED")


@pytest.fixture
def isolated_kb(tmp_path, monkeypatch, audit_file):
    """Point kb's index files and in-memory state at a scratch location."""
    from core import kb
    for name, fname in _KB_FILES:
        monkeypatch.setattr(kb, name, tmp_path / fname)
    for name in _KB_STATE:
        monkeypatch.setattr(kb, name, getattr(kb, name))
    return kb


@pytest.fixture(scope="session")
def repo_index_dir(tmp_path_factory):
    """The real corpus indexed once per test session (keyword-only, no
    Ollama). OCR is used if Tesseract happens to be installed."""
    import config
    from core import kb
    out = tmp_path_factory.mktemp("repo_index")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(config, "DOCUMENTS", REPO_DOCUMENTS)
        mp.setattr(config, "AUDIT_FILE", out / "audit.jsonl")
        for name, fname in _KB_FILES:
            mp.setattr(kb, name, out / fname)
        for name in _KB_STATE:
            mp.setattr(kb, name, getattr(kb, name))
        paths = sorted(p for p in REPO_DOCUMENTS.iterdir()
                       if p.suffix.lower() != ".json")
        kb.build_index(paths, embed=False)
    return out


@pytest.fixture
def repo_kb(isolated_kb, repo_index_dir, monkeypatch):
    """kb loaded with the real corpus index (see repo_index_dir)."""
    import config
    kb = isolated_kb
    monkeypatch.setattr(config, "DOCUMENTS", REPO_DOCUMENTS)
    for name, fname in _KB_FILES:
        monkeypatch.setattr(kb, name, repo_index_dir / fname)
    kb._LOADED = False
    assert kb.load(force=True)
    return kb


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    """Runtime settings (e.g. Global mode) never leak between tests."""
    from core import settings
    monkeypatch.setattr(settings, "_path", lambda: tmp_path / "settings.json")


@pytest.fixture
def fake_models(monkeypatch):
    """Mock Ollama + hardware for routing tests. Call it to set the scene:

        fake_models(["qwen2.5:7b-instruct"], vram_free=5.9, ram_free=10)

    Patches llm.health / ping_model, router's Ollama state and
    hardware.detect / headroom, so nothing touches a real model or GPU.
    caps: {installed name: Ollama capability list} to fake what Ollama
    reports (e.g. ["completion", "tools"]); omitted = registry only.
    Resident entries are (name, vram_gb, size_gb)."""
    import config
    from core import hardware, llm, router

    def apply(installed=(), *, resident=(), ram_total=16.0, ram_free=10.0,
              gpu=True, vram_total=6.0, vram_free=5.9, reachable=True,
              ping_ok=True, caps=None):
        vram_total = vram_total if gpu else 0.0
        hw = hardware.Hardware(
            ram_total_gb=ram_total, cpu_threads=8,
            gpu_name="Test GPU" if gpu else None, vram_total_gb=vram_total,
            profile=hardware.choose_profile(ram_total, vram_total, gpu),
            detail=f"{ram_total} GB RAM, test hardware")
        res = [{"name": n, "vram_gb": v, "size_gb": s}
               for (n, v, s) in resident]
        health = {"reachable": reachable, "host": "http://127.0.0.1:11434",
                  "models": sorted(installed) if reachable else [],
                  "resident": res if reachable else [],
                  "version": "test", "vram_in_use_gb": 0,
                  "model_details": [{"name": n, "size_gb": 1.0,
                                     "digest": f"sha256:{i:064d}",
                                     "capabilities": (caps or {}).get(n)}
                                    for i, n in enumerate(sorted(installed))],
                  "error": None if reachable else "refused"}

        def headroom(resident=None):
            resident = resident or []
            return {"ram_available_gb": ram_free, "ram_total_gb": ram_total,
                    "vram_free_gb": vram_free if gpu else 0.0,
                    "vram_total_gb": vram_total,
                    "ollama_resident": [m.get("name") for m in resident],
                    "ollama_held_ram_gb": round(sum(
                        max(0.0, (m.get("size_gb") or 0)
                            - (m.get("vram_gb") or 0)) for m in resident), 2),
                    "ollama_held_vram_gb": round(sum(
                        m.get("vram_gb") or 0 for m in resident), 2),
                    "reserve_ram_gb": config.ROUTER_RESERVE_RAM_GB,
                    "reserve_vram_gb": config.ROUTER_RESERVE_VRAM_GB,
                    "sequential_loading": True}

        monkeypatch.setattr(hardware, "detect", lambda: hw)
        monkeypatch.setattr(hardware, "headroom", headroom)
        monkeypatch.setattr(llm, "health", lambda: health)
        monkeypatch.setattr(llm, "ping_model",
                            lambda m: {"ok": ping_ok, "detail": "test"})
        router.invalidate_cache()
        return hw

    yield apply
    router.invalidate_cache()
