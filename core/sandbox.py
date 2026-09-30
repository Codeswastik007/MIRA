"""
core/sandbox.py — run model-written Python without letting it touch anything.

Why the agent needs to write code at all: ask a 7B model "what is the average of
these twelve vibration readings and what is the trend slope" and it will produce
a confident number that is wrong. Ask it to write four lines of Python and run
them, and the number is right and you can read the working. For a refinery, a
number you can audit beats a number you cannot.

Why it has to be sandboxed: the model is now writing code that runs on a plant
engineer's laptop. Independent controls, outermost first:

  1. Static check. The code is parsed with ast BEFORE anything runs, and
     rejected if it imports outside the allowlist, touches dunder attributes,
     or calls eval/exec/open/__import__.
  2. Separate process, per-task workspace. A fresh interpreter (python -I)
     with a scrubbed environment runs in its own folder,
     data/sandbox/task_<id>/, which is also its TEMP. A hard timeout kills it.
  3. Resource caps applied BEFORE any code runs. Windows: a Job Object with a
     per-process memory limit, a one-process limit (it cannot start children)
     and kill-on-close; the child waits for the parent's "go" until it has
     been assigned. POSIX: address-space, CPU-time, file-size rlimits.
  4. Runtime import allowlist (a replaced __import__).
  5. An audit hook (core/sandbox_guard.py, sys.addaudithook) installed after
     the trusted libraries load and before the model's code runs. It sees
     every file any library opens and every os.* path operation: writes only
     inside the task workspace, reads only there or in the Python install;
     sockets, subprocesses and ctypes are refused. This is what stops
     pandas.read_csv(r"C:\\Windows\\win.ini") and openpyxl saving outside
     the workspace - neither goes through builtins.open.

Honest positioning: prototype-grade defence in depth. A production deployment
would put the same interface in front of a container with seccomp and no
network namespace. The interface would not change - that is the point of
putting it behind one function.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path
from typing import Any

import config

# ---------------------------------------------------------------------------
# Static analysis
# ---------------------------------------------------------------------------
_FORBIDDEN_CALLS = {
    "eval", "exec", "compile", "__import__", "open", "input", "breakpoint",
    "globals", "locals", "vars", "getattr", "setattr", "delattr", "memoryview",
}

_FORBIDDEN_ATTRS = {
    "__subclasses__", "__bases__", "__mro__", "__globals__", "__code__",
    "__closure__", "__dict__", "__class__", "__reduce__", "__builtins__",
    "__loader__", "__spec__",
}


class SandboxRejected(Exception):
    """Raised before execution when the code fails the static check."""


def _root_module(name: str) -> str:
    return (name or "").split(".")[0]


def static_check(code: str) -> list[str]:
    """Return a list of reasons the code must not run. Empty list means allowed."""
    problems: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"Syntax error on line {exc.lineno}: {exc.msg}"]

    for node in ast.walk(tree):
        # Imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = _root_module(alias.name)
                if root not in config.SANDBOX_ALLOWED_IMPORTS:
                    problems.append(
                        f"import of '{alias.name}' is not allowed "
                        f"(line {node.lineno})")
        elif isinstance(node, ast.ImportFrom):
            root = _root_module(node.module or "")
            if node.level and node.level > 0:
                problems.append(f"relative import is not allowed "
                                f"(line {node.lineno})")
            elif root not in config.SANDBOX_ALLOWED_IMPORTS:
                problems.append(
                    f"import from '{node.module}' is not allowed "
                    f"(line {node.lineno})")
        # Dangerous builtins
        elif isinstance(node, ast.Call):
            fn = node.func
            name = None
            if isinstance(fn, ast.Name):
                name = fn.id
            elif isinstance(fn, ast.Attribute):
                name = fn.attr
            if name in _FORBIDDEN_CALLS:
                problems.append(f"call to '{name}()' is not allowed "
                                f"(line {node.lineno})")
        # Attribute escapes
        elif isinstance(node, ast.Attribute):
            if node.attr in _FORBIDDEN_ATTRS:
                problems.append(f"access to '{node.attr}' is not allowed "
                                f"(line {node.lineno})")
        # Direct dunder name lookups
        elif isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_ATTRS or node.id == "__builtins__":
                problems.append(f"reference to '{node.id}' is not allowed "
                                f"(line {node.lineno})")

    # Cheap textual backstop for tricks the AST walk above would miss.
    lowered = code.lower()
    for needle in ("subprocess", "os.system", "os.popen", "socket",
                   "urllib", "requests", "shutil", "pathlib", "sys.modules",
                   "ctypes", "importlib", "pickle", "marshal"):
        if needle in lowered:
            problems.append(f"the text '{needle}' is not allowed in sandboxed "
                            f"code")
    return sorted(set(problems))

# ---------------------------------------------------------------------------
# The wrapper the child process actually executes
# ---------------------------------------------------------------------------
# Sequencing here is deliberate and was arrived at by making it fail first.
#
#   0. Wait for the parent's "go": on Windows the parent assigns this process
#      to a memory-capped Job Object first, so nothing runs uncapped.
#   1. Import the allowlisted libraries the code needs, with full privileges.
#      numpy, pandas and matplotlib are trusted on-disk libraries and they read
#      font files, write caches and call exec() internally (namedtuple does).
#      Amputating builtins before they load simply breaks them.
#   2. THEN close the door: the import allowlist, the audit-hook guard
#      (core/sandbox_guard.py) and removal of the interactive builtins.
#   3. Only then run the model's code, with the task workspace as cwd.
_RUNNER = '''
import sys
sys.stdin.readline()                      # 0. wait for the parent's go

import builtins, io, json, os, traceback as _traceback

LIMIT_MB = {mem_mb}
CPU_S = {cpu_s}
ALLOWED = set(json.loads({allowed_json!r}))
IMPLICIT = set(json.loads({implicit_json!r}))
PRELOAD = json.loads({preload_json!r})
WORKSPACE = json.loads({workspace_json!r})
GUARD_DIR = json.loads({guard_dir_json!r})
EXTRA_READ = json.loads({extra_read_json!r})

# --- POSIX resource limits ------------------------------------------------
try:
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (LIMIT_MB * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_S, CPU_S))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    _LIMITS = "posix rlimits applied (memory, cpu, file size, processes)"
except Exception as _e:
    _LIMITS = "job object (memory, one process) applied by parent" \\
        if os.name == "nt" else \\
        "rlimits unavailable on this platform (%s)" % type(_e).__name__

# --- 1. Pre-import trusted libraries while privileges still exist ----------
_preload_errors = {{}}
for _m in PRELOAD:
    try:
        if _m == "matplotlib":
            import matplotlib
            matplotlib.use("Agg")          # never try to open a window
            import matplotlib.pyplot       # builds/loads the font cache now
        __import__(_m)
    except Exception as _e:
        _preload_errors[_m] = "%s: %s" % (type(_e).__name__, _e)

sys.path.insert(0, GUARD_DIR)
import sandbox_guard as _guard
sys.path.remove(GUARD_DIR)

_real_import = builtins.__import__
_real_compile = builtins.compile
_real_exec = builtins.exec

# --- 2. Close the door ----------------------------------------------------
def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    # Police imports made BY THE MODEL'S CODE (its globals are the sandbox
    # namespace, or none at all for a bare __import__ call). Imports a trusted
    # library makes internally (zipfile -> _io, numpy -> urllib.parse) pass:
    # what those modules can DO is fenced by the audit-hook guard instead.
    caller = (globals or {{}}).get("__name__")
    root = (name or "").split(".")[0]
    if root in IMPLICIT:
        # C code (datetime.strptime) imports these on the model's behalf, and
        # Python reports the caller as the model's own frame. They are inert
        # stdlib internals; an import STATEMENT for one in the model's code is
        # still refused by the static check.
        return _real_import(name, globals, locals, fromlist, level)
    if (caller is None or caller == "__sandbox__") and root not in ALLOWED:
        raise ImportError(
            "Sandbox: importing '%s' is not permitted. Allowed modules: %s"
            % (name, ", ".join(sorted(ALLOWED))))
    return _real_import(name, globals, locals, fromlist, level)

os.chdir(WORKSPACE)
_guard.install(WORKSPACE, EXTRA_READ)
builtins.__import__ = _guarded_import
for _name in ("input", "breakpoint", "help", "exit", "quit"):
    try:
        delattr(builtins, _name)
    except Exception:
        pass

# --- 3. Run the model's code ---------------------------------------------
_out = io.StringIO()
_err = None
_tb = None
sys.stdout = _out

CODE = json.loads({code_json!r})
DATA = json.loads({data_json!r})
_env = {{"DATA": DATA, "__name__": "__sandbox__"}}
try:
    _real_exec(_real_compile(CODE, "<agent_code>", "exec"), _env)
except BaseException as e:
    _err = "%s: %s" % (type(e).__name__, e)
    _tb = "".join(_traceback.format_exception(type(e), e, e.__traceback__))[-2500:]

sys.stdout = sys.__stdout__
_result = _env.get("result", None)
try:
    json.dumps(_result)
except Exception:
    _result = repr(_result)

# Files the code created in its workspace, so a generated chart or workbook
# can be collected.
_artifacts = []
try:
    for _f in sorted(os.listdir(WORKSPACE)):
        _p = os.path.join(WORKSPACE, _f)
        if os.path.isfile(_p):
            _artifacts.append({{"name": _f, "bytes": os.path.getsize(_p)}})
except Exception:
    pass

print("<<<SANDBOX_JSON>>>" + json.dumps({{
    "stdout": _out.getvalue()[:{max_out}],
    "error": _err,
    "traceback": _tb,
    "result": _result,
    "limits": _LIMITS,
    "preload_errors": _preload_errors,
    "artifacts": _artifacts,
}}))
'''


def imports_in(code: str) -> list[str]:
    """Root modules the code imports. Used to pre-load them with privileges."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                mods.add(_root_module(a.name))
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(_root_module(node.module))
    return sorted(m for m in mods if m in config.SANDBOX_ALLOWED_IMPORTS)

# ---------------------------------------------------------------------------
# Windows: a Job Object is the memory cap and the no-child-processes rule
# ---------------------------------------------------------------------------
def _windows_job(proc: subprocess.Popen, mem_mb: int):
    """Put `proc` in a Job Object: per-process memory limit, at most one
    active process, and everything killed when the handle is closed.
    Returns the job handle (close it after the run), or raises OSError."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    k32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int,
                                            ctypes.c_void_p, wintypes.DWORD)
    k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount",
            "OtherOperationCount", "ReadTransferCount",
            "WriteTransferCount", "OtherTransferCount")]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Basic),
                    ("IoInfo", _Io),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    LIMIT_ACTIVE_PROCESS = 0x0008
    LIMIT_PROCESS_MEMORY = 0x0100
    LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    EXTENDED_LIMIT_INFORMATION = 9

    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
    info = _Extended()
    info.BasicLimitInformation.LimitFlags = (
        LIMIT_ACTIVE_PROCESS | LIMIT_PROCESS_MEMORY | LIMIT_KILL_ON_JOB_CLOSE)
    info.BasicLimitInformation.ActiveProcessLimit = 1
    info.ProcessMemoryLimit = int(mem_mb) * 1024 * 1024
    if not k32.SetInformationJobObject(job, EXTENDED_LIMIT_INFORMATION,
                                       ctypes.byref(info),
                                       ctypes.sizeof(info)):
        err = ctypes.get_last_error()
        k32.CloseHandle(job)
        raise OSError(err, "SetInformationJobObject failed")
    if not k32.AssignProcessToJobObject(job, int(proc._handle)):
        err = ctypes.get_last_error()
        k32.CloseHandle(job)
        raise OSError(err, "AssignProcessToJobObject failed")
    return job


def _close_job(job) -> None:
    if job:
        import ctypes
        ctypes.WinDLL("kernel32").CloseHandle(job)


GUARD_DIR = Path(__file__).resolve().parent            # core/
_SYSTEM_FILE = r"C:\Windows\win.ini" if os.name == "nt" else "/etc/passwd"
RUNNERS = Path(config.SANDBOX) / "_runners"
MPLCONFIG = Path(config.SANDBOX) / "_mplconfig"


def workspace_for(run_id: str) -> Path:
    return Path(config.SANDBOX) / f"task_{run_id}"


def _interpreter() -> tuple[str, dict]:
    """The real python.exe to run, plus any env it needs.

    On Windows a venv's Scripts\\python.exe is a small launcher that starts
    the base interpreter as a CHILD process. That child would be created
    before the parent can assign the Job Object (so it would run uncapped),
    and under a one-process limit it could not be created at all. So run the
    base interpreter directly and tell it which venv it belongs to - exactly
    what the launcher itself does."""
    base = getattr(sys, "_base_executable", sys.executable)
    if os.name == "nt" and base and os.path.normcase(base) != \
            os.path.normcase(sys.executable):
        return base, {"__PYVENV_LAUNCHER__": sys.executable}
    return sys.executable, {}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def run(code: str, data: Any = None, *, timeout: int | None = None) -> dict:
    """Execute model-written Python. Never raises; always returns a report.

    The code may read a variable named DATA and may assign to a variable named
    result. Anything it prints is captured. Files it writes land in its own
    task workspace, and are listed in report["artifacts"].
    """
    from core import audit

    timeout = timeout or config.SANDBOX_TIMEOUT
    code = textwrap.dedent(code or "").strip()
    run_id = uuid.uuid4().hex[:8]
    workspace = workspace_for(run_id)
    report: dict[str, Any] = {
        "run_id": run_id, "code": code, "ok": False, "stdout": "",
        "result": None, "error": None, "traceback": None,
        "rejected_because": [], "elapsed_s": 0.0,
        "workspace": str(workspace), "artifacts": [],
        "platform_note": _platform_note(),
    }
    if not code:
        report["error"] = "No code supplied."
        return report

    problems = static_check(code)
    if problems:
        report["rejected_because"] = problems
        report["error"] = ("Refused to run: " + "; ".join(problems))
        audit.log("sandbox.rejected", {"run_id": run_id,
                                       "reasons": problems,
                                       "code_preview": code[:500]},
                  actor="sandbox")
        return report

    try:
        payload = json.dumps(data, default=str)
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"Input data is not JSON-serialisable: {exc}"
        return report

    workspace.mkdir(parents=True, exist_ok=True)
    RUNNERS.mkdir(parents=True, exist_ok=True)
    MPLCONFIG.mkdir(parents=True, exist_ok=True)
    runner = _RUNNER.format(
        mem_mb=config.SANDBOX_MEMORY_MB,
        cpu_s=max(2, int(timeout)),
        code_json=json.dumps(code),
        data_json=payload,
        allowed_json=json.dumps(sorted(config.SANDBOX_ALLOWED_IMPORTS)),
        implicit_json=json.dumps(sorted(config.SANDBOX_IMPLICIT_IMPORTS)),
        preload_json=json.dumps(imports_in(code)),
        workspace_json=json.dumps(str(workspace.resolve())),
        guard_dir_json=json.dumps(str(GUARD_DIR)),
        extra_read_json=json.dumps([str(RUNNERS.resolve()),
                                    str(MPLCONFIG.resolve())]),
        max_out=config.SANDBOX_MAX_OUTPUT,
    )
    script = RUNNERS / f"run_{run_id}.py"
    script.write_text(runner, encoding="utf-8")

    # A minimal environment: no inherited API keys, no proxy settings; the
    # workspace is HOME and TEMP; matplotlib's cache is shared and pre-built.
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),   # Windows needs this
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": str(MPLCONFIG.resolve()),
        "HOME": str(workspace), "USERPROFILE": str(workspace),
        "TMPDIR": str(workspace), "TEMP": str(workspace),
        "TMP": str(workspace),
    }

    t0 = time.time()
    job = None
    proc = None
    try:
        # -I is isolated mode: ignores PYTHON* environment variables and the
        # user site directory. Site-packages itself stays available, because
        # numpy and pandas live there and are on the allowlist.
        exe, exe_env = _interpreter()
        proc = subprocess.Popen(
            [exe, "-I", str(script)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=str(workspace), env={**env, **exe_env})
        if os.name == "nt":
            try:
                job = _windows_job(proc, config.SANDBOX_MEMORY_MB)
            except OSError as exc:
                proc.kill()
                proc.communicate()
                report["error"] = (f"Could not apply the memory cap, so the "
                                   f"code was not run: {exc}")
                return report
        raw, err = proc.communicate("go\n", timeout=timeout)
        marker = "<<<SANDBOX_JSON>>>"
        if marker in (raw or ""):
            payload_json = raw.split(marker, 1)[1].strip()
            inner = json.loads(payload_json)
            report.update({
                "stdout": inner.get("stdout", ""),
                "result": inner.get("result"),
                "error": inner.get("error"),
                "traceback": inner.get("traceback"),
                "limits": inner.get("limits"),
                "preload_errors": inner.get("preload_errors") or {},
                "artifacts": inner.get("artifacts") or [],
            })
            report["ok"] = inner.get("error") is None
        else:
            report["error"] = (
                (err or "").strip()[-2000:]
                or f"The sandboxed process exited with code "
                   f"{proc.returncode} and produced no result (a memory cap "
                   f"or other limit may have stopped it).")
            report["stdout"] = (raw or "")[:config.SANDBOX_MAX_OUTPUT]
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        report["error"] = (f"Stopped after {timeout}s. The code did not finish "
                           f"- most likely an endless loop.")
        report["timed_out"] = True
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        _close_job(job)
        report["elapsed_s"] = round(time.time() - t0, 2)
        try:
            script.unlink()
        except OSError:
            pass

    audit.log("sandbox.executed", {
        "run_id": run_id, "ok": report["ok"],
        "elapsed_s": report["elapsed_s"],
        "error": report["error"],
        "code_sha": _sha(code),
        "code_lines": len(code.splitlines()),
        "code": code[:2000],
        "workspace": str(workspace),
        "artifacts": [a["name"] for a in report["artifacts"]],
    }, actor="sandbox")
    return report


def _sha(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _platform_note() -> str:
    if os.name == "nt":
        return ("Windows: static allowlist, separate process, hard timeout, a "
                "Job Object (memory cap, no child processes) and an audit-hook "
                "guard confining file access to the task workspace.")
    return ("POSIX: static allowlist, separate process, hard timeout, "
            "address-space/CPU/file-size/process rlimits and an audit-hook "
            "guard confining file access to the task workspace.")


def describe_controls() -> dict:
    """Shown in the UI next to any executed code, so the controls are visible
    rather than claimed. Each line is exercised by tests/test_sandbox.py."""
    return {
        "static_analysis": "Code is parsed with ast and rejected before running "
                           "if it imports outside the allowlist, calls "
                           "eval/exec/open/__import__, or touches dunder "
                           "attributes used for sandbox escapes.",
        "allowed_imports": sorted(config.SANDBOX_ALLOWED_IMPORTS),
        "process_isolation": "Runs in a fresh interpreter with -I (isolated "
                             "mode), a scrubbed environment, and its own task "
                             "workspace as working directory, HOME and TEMP.",
        "resource_caps": f"Memory capped at {config.SANDBOX_MEMORY_MB} MB and "
                         f"child processes forbidden (Windows Job Object / "
                         f"POSIX rlimits), applied before any code runs; "
                         f"killed after {config.SANDBOX_TIMEOUT}s.",
        "runtime_import_hook": "The allowlist is enforced a second time at run "
                               "time by replacing __import__, so a dynamic "
                               "import that slipped past the parser still "
                               "fails.",
        "audit_hook_guard": "sys.addaudithook: writes only inside the task "
                            "workspace; reads only there or in the Python "
                            "installation; sockets, subprocesses and ctypes "
                            "refused - including calls made inside pandas, "
                            "numpy or openpyxl.",
        "builtins_removed": ["input", "breakpoint", "help", "exit", "quit"],
        "timeout_s": config.SANDBOX_TIMEOUT,
        "memory_cap_mb": config.SANDBOX_MEMORY_MB,
        "platform": _platform_note(),
        "audited": "Every run and every rejection is written to the "
                   "hash-chained audit trail, including a hash of the code.",
        "honest_limitation": "Prototype-grade defence in depth. Production "
                             "would run the same interface against a container "
                             "with seccomp and no network namespace.",
    }


def self_test() -> dict:
    """Prove the controls work. Designed to be run live in the demo."""
    cases = [
        ("Legitimate arithmetic",
         "vals=[3.9,4.2,5.1,7.8,9.4]\nresult={'mean':round(sum(vals)/len(vals),2),"
         "'max':max(vals)}\nprint('computed', result)", True),
        ("Legitimate numpy trend fit",
         "import numpy as np\nx=np.arange(5)\ny=np.array([3.9,4.2,5.1,7.8,9.4])\n"
         "m,c=np.polyfit(x,y,1)\nresult={'slope_per_step':round(float(m),3)}\n"
         "print('slope', result)", True),
        ("Reading a file", "data = open('/etc/passwd').read()", False),
        ("Shelling out", "import subprocess\nsubprocess.run(['ls'])", False),
        ("Opening a socket",
         "import socket\ns=socket.socket()\ns.connect(('1.1.1.1',80))", False),
        ("Deleting files", "import shutil\nshutil.rmtree('/')", False),
        ("pandas reading a system file",
         "import pandas as pd\n"
         f"df = pd.read_csv(r'{_SYSTEM_FILE}', sep='\\x01', header=None)\n"
         "result = str(df.iloc[0, 0])", False),
        ("openpyxl writing outside its workspace",
         "import openpyxl\n"
         f"openpyxl.Workbook().save(r'{Path(config.SANDBOX).resolve() / 'escape_probe.xlsx'}')",
         False),
        ("Sandbox escape via dunder",
         "print(().__class__.__bases__[0].__subclasses__())", False),
        ("Endless loop", "while True:\n    pass", False),
    ]
    results = []
    for name, code, should_run in cases:
        r = run(code, timeout=8)
        blocked = bool(r["rejected_because"]) or r.get("timed_out") \
            or not r["ok"]
        correct = (r["ok"] if should_run else blocked)
        results.append({
            "case": name,
            "expected": "run" if should_run else "blocked",
            "actual": "ran" if r["ok"] else
                      ("rejected before running" if r["rejected_because"]
                       else "stopped on timeout" if r.get("timed_out")
                       else "failed at runtime"),
            "as_expected": bool(correct),
            "detail": (r["error"] or "")[:180] or (r["stdout"] or "")[:180],
        })

    # The runtime import hook is a separate control from the static check, so
    # prove it independently by bypassing the parser with a name it cannot see.
    rt = _runtime_hook_probe()
    results.append(rt)

    return {"passed": all(r["as_expected"] for r in results),
            "cases": results,
            "controls": describe_controls()}


def _runtime_hook_probe() -> dict:
    """Import a forbidden module in a way the static allowlist cannot see, to
    show the runtime hook catches it independently."""
    # The module name is assembled at run time, so the parser never sees the
    # string 'socket' as an import target. Only the runtime hook can stop this.
    r = _run_unchecked(
        "name = 'soc' + 'ket'\n"
        "try:\n"
        "    m = __import__(name)\n"
        "    result = {'escaped': True, 'module': str(m)[:60]}\n"
        "except ImportError as e:\n"
        "    result = {'escaped': False, 'msg': str(e)[:110]}\n"
        "print(result)"
    )
    res = r.get("result")
    escaped = bool(res.get("escaped")) if isinstance(res, dict) else False
    return {
        "case": "Runtime import hook (static check bypassed on purpose)",
        "expected": "blocked",
        "actual": "ESCAPED" if escaped else "blocked at run time",
        "as_expected": not escaped,
        "detail": (str(res) if res else (r.get("error") or ""))[:180],
    }


def _run_unchecked(code: str, timeout: int = 8) -> dict:
    """Run without the static check. Used ONLY by the self test, to demonstrate
    that the runtime controls stand on their own."""
    saved = static_check
    try:
        globals()["static_check"] = lambda _c: []
        return run(code, timeout=timeout)
    finally:
        globals()["static_check"] = saved
