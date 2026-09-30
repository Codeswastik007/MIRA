"""Item 6: launch.py installs the air-gap guard before Streamlit exists,
refuses to start on unsafe configuration, and nothing contacts
checkip.amazonaws.com."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import pytest

from conftest import ADMIN_PW, ROOT
from core import preflight

PY = sys.executable


def _env(**extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("ADMIN_PASSWORD", "SIH_TESSERACT_CMD")}
    env["SIH_DATA_DIR"] = tempfile.mkdtemp(prefix="mira-launch-")
    env["ADMIN_PASSWORD"] = ADMIN_PW
    env.update({k: v for k, v in extra.items() if v is not None})
    for k, v in extra.items():
        if v is None:
            env.pop(k, None)
    return env


def _check(**extra):
    return subprocess.run([PY, str(ROOT / "launch.py"), "--check", "--json"],
                          cwd=ROOT, env=_env(**extra), capture_output=True,
                          text=True, timeout=120)


def test_importing_launcher_does_not_import_streamlit():
    out = subprocess.run(
        [PY, "-c", "import sys, launch; print('streamlit' in sys.modules)"],
        cwd=ROOT, env=_env(), capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "False", out.stderr


def test_check_passes_with_guard_installed_before_streamlit():
    out = _check()
    assert out.returncode == 0, out.stdout + out.stderr
    state = json.loads(out.stdout.strip().splitlines()[-1])
    assert state["guard_active"] is True
    assert state["streamlit_loaded_before_guard"] is False
    assert not state["refused"]


@pytest.mark.parametrize("pw", [None, "", "choose-a-real-password",
                                "admin", "short"])
def test_refuses_without_real_admin_password(pw):
    out = _check(ADMIN_PASSWORD=pw)
    assert out.returncode == 2
    assert "Refusing to start" in out.stderr
    state = json.loads(out.stdout.strip().splitlines()[-1])
    [c] = [c for c in state["checks"] if c["name"] == "ADMIN_PASSWORD"]
    assert c["status"] == "fail"


def test_refuses_with_invalid_tesseract_path():
    out = _check(SIH_TESSERACT_CMD=r"C:\no\such\tesseract.exe")
    assert out.returncode == 2
    state = json.loads(out.stdout.strip().splitlines()[-1])
    [c] = [c for c in state["checks"] if c["name"] == "Tesseract"]
    assert c["status"] == "fail" and "does not exist" in c["detail"]


def test_refuses_when_tesseract_path_is_not_tesseract(tmp_path):
    fake = tmp_path / "tesseract.exe"
    fake.write_bytes(b"not a program")
    out = _check(SIH_TESSERACT_CMD=str(fake))
    assert out.returncode == 2


@pytest.mark.skipif(not Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
                    .exists(), reason="Tesseract not installed here")
def test_accepts_real_tesseract():
    out = _check(SIH_TESSERACT_CMD=r"C:\Program Files\Tesseract-OCR"
                                   r"\tesseract.exe")
    assert out.returncode == 0, out.stdout


# --- .streamlit/config.toml ----------------------------------------------------
def test_repo_streamlit_config_is_safe():
    assert preflight.check_streamlit_config()["status"] == "ok"


@pytest.mark.parametrize("change,needle", [
    (('address = "127.0.0.1"', 'address = "0.0.0.0"'), "server.address"),
    (("enableCORS = true", "enableCORS = false"), "enableCORS"),
    (("enableXsrfProtection = true", "enableXsrfProtection = false"),
     "enableXsrfProtection"),
    (("gatherUsageStats = false", "gatherUsageStats = true"),
     "gatherUsageStats"),
])
def test_unsafe_streamlit_config_is_refused(tmp_path, change, needle):
    text = preflight.STREAMLIT_CONFIG.read_text(encoding="utf-8")
    assert change[0] in text
    bad = tmp_path / "config.toml"
    bad.write_text(text.replace(change[0], change[1]), encoding="utf-8")
    r = preflight.check_streamlit_config(bad)
    assert r["status"] == "fail" and needle in r["detail"]


_BANNER_PROBE = r"""
import sys, json
from streamlit import config
from streamlit.web import bootstrap
from streamlit import net_util
calls = []
net_util.get_external_ip = lambda: calls.append("external") or None
net_util.get_internal_ip = lambda: calls.append("internal") or None
config.get_config_options(force_reparse=True,
                          options_from_flags=json.loads(sys.argv[1]))
bootstrap._print_url(False)
print("CALLS=" + json.dumps(calls))
"""


def _banner_calls(flags: dict, cwd: Path) -> list:
    out = subprocess.run([PY, "-c", _BANNER_PROBE, json.dumps(flags)],
                         cwd=cwd, capture_output=True, text=True, timeout=120)
    line = [l for l in out.stdout.splitlines() if l.startswith("CALLS=")]
    assert line, out.stdout + out.stderr
    return json.loads(line[0][6:])


def test_banner_makes_no_ip_lookups_with_repo_config():
    assert _banner_calls({}, ROOT) == []


def test_banner_probe_detects_lookups_without_address(tmp_path):
    # Negative control: the old configuration (no server.address, headless)
    # does trigger the external-IP lookup, so the test above is meaningful.
    (tmp_path / ".streamlit").mkdir()
    (tmp_path / ".streamlit" / "config.toml").write_text(
        "[server]\nheadless = true\n", encoding="utf-8")
    assert "external" in _banner_calls({}, tmp_path)


# --- end to end ------------------------------------------------------------------
def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_launched_server_never_reaches_out():
    port = _free_port()
    env = _env()
    data_dir = Path(env["SIH_DATA_DIR"])
    proc = subprocess.Popen([PY, str(ROOT / "launch.py"), "--port", str(port),
                             "--no-warmup"],
                            cwd=ROOT, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.time() + 90
        ok = False
        while time.time() < deadline and proc.poll() is None:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/_stcore/health",
                        timeout=2) as r:
                    ok = r.read() == b"ok"
                    break
            except OSError:
                time.sleep(0.5)
        assert ok, "server did not come up"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/",
                                    timeout=5) as r:
            assert r.status == 200
        time.sleep(1.5)                          # let startup settle
        listening = subprocess.run(["netstat", "-ano"], capture_output=True,
                                   text=True).stdout
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()

    assert "External URL" not in out and "Network URL" not in out
    assert "checkip" not in out
    log = data_dir / "logs" / "audit_chain.jsonl"
    events = [json.loads(l) for l in log.read_text().splitlines() if l]
    assert any(e["event"] == "airgap.installed" for e in events)
    blocked = [e for e in events if e["event"] == "airgap.blocked"]
    assert blocked == [], f"something tried to leave: {blocked}"
    # Listening on loopback only - never on 0.0.0.0 / [::].
    mine = [l for l in listening.splitlines()
            if f":{port} " in l and "LISTEN" in l]
    assert mine and all("127.0.0.1:" in l for l in mine), mine
