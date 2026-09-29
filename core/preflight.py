"""
core/preflight.py — "is this machine fit to start / to demo?" checks.

Shared by launch.py (refuse to start on a FAIL) and scripts/demo_reset.py
(print a ready / not-ready summary). Each check returns
{"name", "status": "ok" | "warn" | "fail", "detail"}. No check opens a
connection to anything but loopback.
"""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path

import config

OK, WARN, FAIL = "ok", "warn", "fail"
STREAMLIT_CONFIG = config.ROOT / ".streamlit" / "config.toml"


def _r(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def check_admin_password() -> dict:
    from core import accounts
    try:
        accounts.validate_admin_password(os.environ.get("ADMIN_PASSWORD"))
    except ValueError as exc:
        return _r("ADMIN_PASSWORD", FAIL, str(exc))
    return _r("ADMIN_PASSWORD", OK, "set, not a placeholder, "
                                    f"{accounts.ADMIN_PASSWORD_MIN_LEN}+ chars")


def check_tesseract() -> dict:
    """SIH_TESSERACT_CMD, if set, must point at a working tesseract. If it
    is not set, OCR falls back to PATH / the default install location."""
    cmd = os.environ.get("SIH_TESSERACT_CMD")
    if not cmd:
        from core import extract
        if extract.tesseract_available():
            return _r("Tesseract", WARN,
                      "SIH_TESSERACT_CMD not set; found Tesseract by "
                      "auto-detection. Set it explicitly for the demo.")
        return _r("Tesseract", WARN,
                  "SIH_TESSERACT_CMD not set and Tesseract not found: "
                  "scanned PDFs and images will not be OCR'd.")
    p = Path(cmd)
    if not p.is_file():
        return _r("Tesseract", FAIL,
                  f"SIH_TESSERACT_CMD points to '{cmd}', which does not "
                  f"exist.")
    try:
        out = subprocess.run([str(p), "--version"], capture_output=True,
                             text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _r("Tesseract", FAIL,
                  f"SIH_TESSERACT_CMD='{cmd}' could not be run: {exc}")
    if out.returncode != 0:
        return _r("Tesseract", FAIL,
                  f"SIH_TESSERACT_CMD='{cmd}' exited {out.returncode}.")
    version = (out.stdout or out.stderr).splitlines()[0].strip()
    return _r("Tesseract", OK, f"{version} at {cmd}")


def check_streamlit_config(path: Path | None = None) -> dict:
    """The server must only listen on loopback, never phone home, and keep
    CORS and XSRF protection on."""
    path = path or STREAMLIT_CONFIG
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return _r("Streamlit config", FAIL, f"cannot read {path}: {exc}")
    server, browser = cfg.get("server", {}), cfg.get("browser", {})
    problems = []
    if server.get("address") != "127.0.0.1":
        problems.append('server.address must be "127.0.0.1"')
    if browser.get("gatherUsageStats") is not False:
        problems.append("browser.gatherUsageStats must be false")
    if server.get("enableCORS") is not True:
        problems.append("server.enableCORS must be true")
    if server.get("enableXsrfProtection") is not True:
        problems.append("server.enableXsrfProtection must be true")
    if problems:
        return _r("Streamlit config", FAIL, "; ".join(problems))
    return _r("Streamlit config", OK,
              "loopback only, no usage stats, CORS + XSRF on")


def check_ollama() -> dict:
    from core import llm
    h = llm.health()
    if not h.get("reachable"):
        return _r("Ollama", WARN, f"not reachable at {config.OLLAMA_HOST}")
    from core import router
    routes = {t: router.route(t, need_tools=t in ("doc_qa", "calculation"),
                              health=h, log=False)
              for t in ("doc_qa", "code", "calculation", "vision", "embed")}
    missing = {t: d for t, d in routes.items() if not d.model}
    have = ", ".join(f"{t}={d.model}" for t, d in routes.items() if d.model)
    if missing:
        hints = "; ".join(f"{t}: {d.suggestion or 'no suitable model'}"
                          for t, d in missing.items())
        return _r("Models", WARN, f"routable: {have or 'none'}. Missing - "
                                  f"{hints}")
    return _r("Models", OK, have)


def check_airgap() -> dict:
    from core import netguard
    if not config.ENFORCE_AIRGAP:
        return _r("Air-gap guard", FAIL, "config.ENFORCE_AIRGAP is False")
    if not netguard.is_active():
        return _r("Air-gap guard", FAIL, "netguard is not installed")
    return _r("Air-gap guard", OK, "installed before anything else")


def launch_checks() -> list[dict]:
    """What launch.py requires. A FAIL here means: do not start."""
    return [check_airgap(), check_admin_password(), check_tesseract(),
            check_streamlit_config()]


def format_report(results: list[dict]) -> str:
    mark = {OK: "OK  ", WARN: "WARN", FAIL: "FAIL"}
    return "\n".join(f"  [{mark[r['status']]}] {r['name']}: {r['detail']}"
                     for r in results)


def any_failed(results: list[dict]) -> bool:
    return any(r["status"] == FAIL for r in results)
