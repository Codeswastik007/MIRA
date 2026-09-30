"""Item 14: demo_reset moves runtime data aside, rebuilds the index loudly,
seeds the admin and reports ready / not ready."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from conftest import ADMIN_PW, REPO_DOCUMENTS, ROOT

TESSERACT = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")


def _data_dir(extra_runtime=True):
    data = Path(tempfile.mkdtemp(prefix="mira-reset-"))
    shutil.copytree(REPO_DOCUMENTS, data / "documents")
    if extra_runtime:
        (data / "logs").mkdir()
        (data / "logs" / "audit_chain.jsonl").write_text("old\n")
        (data / "generated").mkdir()
        (data / "generated" / "old_report.docx").write_bytes(b"x")
        (data / "settings.json").write_text('{"global_mode_enabled": true}')
        con = sqlite3.connect(data / "accounts.db")
        con.execute("CREATE TABLE users (x)")
        con.commit()
        con.close()
    return data


def _reset(data, *args, pw=ADMIN_PW, tesseract=True):
    env = {k: v for k, v in os.environ.items()
           if k not in ("ADMIN_PASSWORD", "SIH_TESSERACT_CMD")}
    env["SIH_DATA_DIR"] = str(data)
    if pw is not None:
        env["ADMIN_PASSWORD"] = pw
    if tesseract and TESSERACT.exists():
        env["SIH_TESSERACT_CMD"] = str(TESSERACT)
    return subprocess.run([sys.executable, str(ROOT / "scripts" /
                                               "demo_reset.py"), "--yes",
                           "--no-embed", "--no-vision", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=600)


@pytest.mark.skipif(not TESSERACT.exists(), reason="needs Tesseract")
def test_reset_moves_state_rebuilds_and_is_ready():
    data = _data_dir()
    out = _reset(data)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "READY for the demo." in out.stdout

    [backup] = list((data / "_reset_backups").iterdir())
    assert (backup / "generated" / "old_report.docx").exists()
    # The old chain is archived intact (plus the guard's own start record).
    assert (backup / "logs" / "audit_chain.jsonl").read_text() \
        .startswith("old\n")
    assert (backup / "settings.json").exists()
    assert not (data / "settings.json").exists()     # Global mode back off
    assert not list((data / "generated").iterdir())
    assert (data / "documents").exists()             # the corpus is kept

    meta = json.loads((data / "index" / "index_meta.json").read_text(
        encoding="utf-8"))
    corpus = json.loads((REPO_DOCUMENTS / "manifest.json").read_text(
        encoding="utf-8"))["document_count"]
    assert meta["failed"] == [] and meta["documents"] == corpus == 14

    import bcrypt
    con = sqlite3.connect(data / "accounts.db")
    row = con.execute("SELECT password_hash FROM users "
                      "WHERE username='admin'").fetchone()
    con.close()
    assert bcrypt.checkpw(ADMIN_PW.encode(), row[0].encode())

    events = [json.loads(l) for l in (data / "logs" / "audit_chain.jsonl")
              .read_text().splitlines()]
    assert events[0]["seq"] == 1                     # a fresh chain
    assert any(e["event"] == "demo.reset" for e in events)


def test_corrupt_document_makes_reset_not_ready():
    data = _data_dir(extra_runtime=False)
    pdf = data / "documents" / "SC-2026-11_Hot_Work_Restriction_CDU2.pdf"
    pdf.write_bytes(pdf.read_bytes()[:900])
    out = _reset(data)
    assert out.returncode == 1
    assert "FAILED TO INDEX: SC-2026-11_Hot_Work_Restriction_CDU2.pdf" \
        in out.stderr
    assert "NOT READY" in out.stdout


def test_missing_ocr_makes_reset_not_ready():
    data = _data_dir(extra_runtime=False)
    env_path = os.environ.get("PATH", "")
    out = _reset(data, tesseract=False)
    if TESSERACT.exists():
        # Tesseract is still auto-detected at its default location, so the
        # scanned documents index; this run must then be READY.
        assert out.returncode == 0, out.stdout + out.stderr
    else:
        assert out.returncode == 1 and "Scanned / image docs" in out.stdout
    assert env_path == os.environ.get("PATH", "")


@pytest.mark.skipif(os.name != "nt", reason="Windows file locking")
def test_locked_database_aborts_and_rolls_back():
    data = _data_dir()
    con = sqlite3.connect(data / "accounts.db")      # the "running app"
    con.execute("BEGIN EXCLUSIVE")
    try:
        out = _reset(data)
    finally:
        con.close()
    assert out.returncode == 4 and "Is the app still running" in out.stderr
    assert not (data / "_reset_backups").exists() or \
        not list((data / "_reset_backups").iterdir())
    assert (data / "generated" / "old_report.docx").exists()
    assert (data / "logs" / "audit_chain.jsonl").read_text() \
        .startswith("old\n")


@pytest.mark.parametrize("pw", [None, "choose-a-real-password"])
def test_refuses_without_admin_password_and_changes_nothing(pw):
    data = _data_dir()
    out = _reset(data, pw=pw)
    assert out.returncode == 2 and "Refusing to reset" in out.stderr
    assert not (data / "_reset_backups").exists()
    assert (data / "generated" / "old_report.docx").exists()
