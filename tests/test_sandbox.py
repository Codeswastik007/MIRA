"""Item 8: model-written code can only read/write inside its own task
workspace, cannot open sockets or start processes, and is memory-capped."""

import os
from pathlib import Path

import pytest

import config
from core import sandbox, sandbox_guard

SYSTEM_FILE = (r"C:\Windows\win.ini" if os.name == "nt" else "/etc/passwd")


@pytest.fixture(autouse=True)
def _sandbox_dir(tmp_path, monkeypatch, audit_file):
    monkeypatch.setattr(config, "SANDBOX", tmp_path / "sandbox")
    monkeypatch.setattr(sandbox, "RUNNERS", tmp_path / "sandbox" / "_runners")
    monkeypatch.setattr(sandbox, "MPLCONFIG",
                        tmp_path / "sandbox" / "_mplconfig")


def _run(code, **kw):
    return sandbox.run(code, timeout=kw.pop("timeout", 60), **kw)


# --- the two required escapes ------------------------------------------------
@pytest.mark.skipif(not Path(SYSTEM_FILE).exists(), reason="no system file")
def test_pandas_cannot_read_system_file():
    r = _run("import pandas as pd\n"
             f"df = pd.read_csv(r'{SYSTEM_FILE}', sep='\\x01', header=None)\n"
             "result = str(df.iloc[0, 0])")
    assert not r["ok"]
    assert r["rejected_because"] == []            # the static check allowed it
    assert "SandboxViolation" in r["error"]
    assert "outside the task workspace" in r["error"]
    assert r["result"] is None


def test_openpyxl_cannot_write_outside_workspace(tmp_path):
    target = tmp_path / "escaped.xlsx"
    r = _run("import openpyxl\nwb = openpyxl.Workbook()\n"
             f"wb.save(r'{target}')\nresult = 'saved'")
    assert not r["ok"] and "SandboxViolation" in r["error"]
    assert "writing" in r["error"]
    assert not target.exists()


# --- legitimate work still works, inside the workspace ---------------------------
@pytest.mark.parametrize("code,artifact", [
    ("import openpyxl\nwb = openpyxl.Workbook()\nwb.active['A1'] = 7.1\n"
     "wb.save('limits.xlsx')\nresult = 'ok'", "limits.xlsx"),
    ("import matplotlib.pyplot as plt\nplt.plot([1, 2], [7.8, 9.6])\n"
     "plt.axhline(7.1)\nplt.savefig('trend.png')\nresult = 'ok'", "trend.png"),
    ("import pandas as pd\npd.DataFrame({'mm_s': [7.8, 9.6]}).to_csv('v.csv')\n"
     "result = float(pd.read_csv('v.csv')['mm_s'].max())", "v.csv"),
])
def test_libraries_can_write_inside_workspace(code, artifact):
    r = _run(code)
    assert r["ok"], r["error"]
    assert [a["name"] for a in r["artifacts"]] == [artifact]
    assert (Path(r["workspace"]) / artifact).is_file()
    assert Path(r["workspace"]).parent == Path(config.SANDBOX)


def test_numpy_calculation_and_data_passing():
    import numpy as np
    data = [3.9, 4.0, 4.1, 4.6, 5.2]
    expected = round(float(np.polyfit(range(len(data)), data, 1)[0]), 3)
    r = _run("import numpy as np\nm, c = np.polyfit(range(len(DATA)), DATA, 1)"
             "\nresult = round(float(m), 3)", data=data)
    assert r["ok"] and r["result"] == expected


def test_each_task_has_its_own_workspace():
    a = _run("open_ = None\nimport pandas as pd\n"
             "pd.DataFrame({'x': [1]}).to_csv('secret.csv')\nresult = 1")
    assert a["ok"]
    other = Path(a["workspace"]) / "secret.csv"
    b = _run("import pandas as pd\n"
             f"result = int(pd.read_csv(r'{other}')['x'][0])")
    assert a["workspace"] != b["workspace"]
    assert not b["ok"] and "SandboxViolation" in b["error"]


# --- the audit hook stands on its own (static check bypassed on purpose) ---------
def test_socket_via_library_import_is_blocked():
    r = sandbox._run_unchecked(
        "import pandas as pd\n"
        "m = pd.compat._optional.import_optional_dependency('soc' + 'ket')\n"
        "s = m.socket()\nresult = 'escaped'")
    assert not r["ok"] and "socket" in r["error"]
    assert r["result"] is None


def test_subprocess_via_library_import_is_blocked():
    cmd = "['cmd', '/c', 'echo hi']" if os.name == "nt" else "['echo', 'hi']"
    r = sandbox._run_unchecked(
        "import pandas as pd\n"
        "m = pd.compat._optional.import_optional_dependency('sub' + 'process')"
        f"\nresult = str(m.run({cmd}, capture_output=True).stdout)")
    assert not r["ok"] and "subprocess" in r["error"].lower()
    assert r["result"] is None


def test_model_code_still_cannot_import_outside_allowlist():
    r = sandbox._run_unchecked("m = __import__('o' + 's')\nresult = 1")
    assert not r["ok"] and "not permitted" in r["error"]


# --- resource caps ----------------------------------------------------------------
def test_memory_cap(monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_MEMORY_MB", 256)
    r = _run("x = bytearray(768 * 1024 * 1024)\nresult = len(x)")
    assert not r["ok"] and r["result"] is None
    assert "MemoryError" in (r["error"] or "") or "limit" in r["error"]


def test_timeout_kills_endless_loop():
    r = _run("while True:\n    pass", timeout=4)
    assert r.get("timed_out") and not r["ok"]


def test_self_test_passes():
    assert sandbox.self_test()["passed"]


# --- the guard's policy, unit-tested directly ------------------------------------
@pytest.fixture
def hook(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    lib = tmp_path / "lib"
    lib.mkdir()
    return sandbox_guard.make_hook(str(ws), [str(lib)]), ws, lib, tmp_path


@pytest.mark.parametrize("event,args_fn,allowed", [
    ("open", lambda ws, lib, t: (str(ws / "a.txt"), "w", 0), True),
    ("open", lambda ws, lib, t: (str(ws / "a.txt"), "r", 0), True),
    ("open", lambda ws, lib, t: (str(lib / "font.ttf"), "rb", 0), True),
    ("open", lambda ws, lib, t: (str(lib / "evil.py"), "w", 0), False),
    ("open", lambda ws, lib, t: (str(t / "other.txt"), "r", 0), False),
    ("open", lambda ws, lib, t: (str(t / "x"), None, os.O_WRONLY), False),
    ("open", lambda ws, lib, t: (str(ws / ".." / "x.txt"), "w", 0), False),
    ("open", lambda ws, lib, t: (3, "r", 0), True),            # an fd
    ("os.remove", lambda ws, lib, t: (str(ws / "a.txt"),), True),
    ("os.remove", lambda ws, lib, t: (str(t / "a.txt"),), False),
    ("os.rename", lambda ws, lib, t: (str(ws / "a"), str(t / "b"), -1, -1),
     False),
    ("os.listdir", lambda ws, lib, t: (str(t),), False),
    ("os.listdir", lambda ws, lib, t: (str(ws),), True),
    ("socket.__new__", lambda ws, lib, t: (None, 2, 1, 0), False),
    ("socket.connect", lambda ws, lib, t: (None, ("1.1.1.1", 443)), False),
    ("subprocess.Popen", lambda ws, lib, t: ("cmd", [], None, None), False),
    ("os.system", lambda ws, lib, t: ("dir",), False),
    ("ctypes.dlopen", lambda ws, lib, t: ("kernel32",), False),
])
def test_guard_policy(hook, event, args_fn, allowed):
    fn, ws, lib, t = hook
    args = args_fn(ws, lib, t)
    if allowed:
        fn(event, args)
    else:
        with pytest.raises(sandbox_guard.SandboxViolation):
            fn(event, args)


def test_datetime_strptime_works():
    # Regression: C code imports _strptime on the model's behalf and the
    # runtime import hook refused it (found by the live scorecard).
    r = _run("from datetime import datetime\n"
             "d = datetime.strptime('2026-09-29', '%Y-%m-%d') - "
             "datetime.strptime('2026-06-30', '%Y-%m-%d')\n"
             "result = d.days")
    assert r["ok"] and r["result"] == 91, r["error"]


def test_implicit_helpers_still_refused_as_statements():
    r = _run("import calendar\nresult = 1")
    assert not r["ok"] and r["rejected_because"]
