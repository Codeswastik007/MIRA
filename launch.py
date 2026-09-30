"""
launch.py — the one supported way to start the workbench.

    python launch.py [--port 8501] [--check]

Order matters, and is the whole point of this file:

  1. The air-gap guard (core/netguard.py) is installed FIRST, before Streamlit
     or any other third-party code is imported. `streamlit run app.py` used
     to call checkip.amazonaws.com and "connect" to 8.8.8.8 while starting
     up - before app.py could install the guard - so those attempts were
     never blocked or counted. Here, anything that tries is refused and
     written to the audit trail.
  2. Preflight: refuse to start if ADMIN_PASSWORD is unset / a placeholder /
     under 8 characters, if SIH_TESSERACT_CMD is set but not a working
     tesseract, or if .streamlit/config.toml would expose the server or
     phone home.
  3. Streamlit is imported and started programmatically, in this process,
     bound to 127.0.0.1 only.

--check runs steps 1-2 and exits (0 = would start, 2 = refused).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def prepare() -> dict:
    """Steps 1 and 2. Returns what happened, for printing and for tests."""
    os.chdir(ROOT)                      # .streamlit/config.toml is read from cwd
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    streamlit_loaded_before_guard = "streamlit" in sys.modules

    from core import netguard           # imports only stdlib + config
    from core import preflight
    try:
        netguard.install()
    except netguard.EgressBlocked as exc:   # e.g. OLLAMA_HOST not loopback
        checks = [preflight._r("Air-gap guard", preflight.FAIL, str(exc))]
        return {"guard_active": False,
                "streamlit_loaded_before_guard": streamlit_loaded_before_guard,
                "checks": checks, "refused": True,
                "report": preflight.format_report(checks)}

    checks = preflight.launch_checks()
    return {
        "guard_active": netguard.is_active(),
        "streamlit_loaded_before_guard": streamlit_loaded_before_guard,
        "checks": checks,
        "refused": preflight.any_failed(checks),
        "report": preflight.format_report(checks),
    }


def warmup() -> dict:
    """Preload the model the router would use for document Q&A, so the first
    question is not a 10-35 s cold start. It stays resident for
    config.KEEP_ALIVE. The decision and the load are both audited."""
    from core import audit, llm, router
    d = router.route("doc_qa", need_tools=True, actor="launcher")
    if not d.model:
        result = {"ok": False, "model": None, "error": d.why}
    else:
        result = llm.warmup(d.model)
    audit.log("llm.warmup", result, actor="launcher")
    print(f"Warm-up: {result.get('model') or 'no chat model'} - "
          + (f"loaded in {result['load_s']} s" if result["ok"]
             else result["error"]), flush=True)
    return result


def start_warmup():
    import threading
    t = threading.Thread(target=warmup, name="mira-warmup", daemon=True)
    t.start()
    return t


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--port", type=int, default=8501)
    ap.add_argument("--check", action="store_true",
                    help="run the preflight checks and exit")
    ap.add_argument("--json", action="store_true",
                    help="with --check: print the result as JSON")
    ap.add_argument("--no-warmup", action="store_true",
                    help="do not preload the chat model at start-up")
    args = ap.parse_args(argv)

    state = prepare()
    if args.check and args.json:
        print(json.dumps({k: v for k, v in state.items() if k != "report"}))
    else:
        print("MIRA preflight:\n" + state["report"])
    if state["refused"]:
        print("\nRefusing to start: fix the FAIL item(s) above.",
              file=sys.stderr)
        return 2
    if args.check:
        return 0
    if not args.no_warmup:
        start_warmup()

    # Step 3: only now does Streamlit get imported.
    from streamlit.web import cli as stcli
    sys.argv = ["streamlit", "run", str(ROOT / "app.py"),
                "--server.address=127.0.0.1",
                f"--server.port={args.port}",
                "--server.headless=true",
                "--server.enableCORS=true",
                "--server.enableXsrfProtection=true",
                "--browser.gatherUsageStats=false",
                "--browser.serverAddress=127.0.0.1",
                f"--browser.serverPort={args.port}"]
    try:
        stcli.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
