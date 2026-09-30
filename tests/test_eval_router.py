"""scripts/eval_router.py: the task suite is sound, and a full scorecard run
works end to end with Ollama mocked."""

import importlib.util
import json
import re

import pytest

import config
from conftest import ROOT

spec = importlib.util.spec_from_file_location(
    "eval_router", ROOT / "scripts" / "eval_router.py")
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

TASKS = json.loads((ROOT / "data" / "eval" / "router_tasks.json")
                   .read_text(encoding="utf-8"))

# Reference solutions: prove every hidden test is passable (and so a model
# failing it is the model's fault, not the suite's).
REFERENCE = {
    "vibration_zone": "def vibration_zone(reading, alert, trip):\n"
                      "    if reading >= trip:\n        return 'trip'\n"
                      "    if reading >= alert:\n        return 'alert'\n"
                      "    return 'normal'\n",
    "trend_slope": "def trend_slope(values):\n    n = len(values)\n"
                   "    if n < 2:\n        return 0.0\n"
                   "    mx = (n - 1) / 2\n    my = sum(values) / n\n"
                   "    num = sum((i - mx) * (v - my) for i, v in "
                   "enumerate(values))\n"
                   "    den = sum((i - mx) ** 2 for i in range(n))\n"
                   "    return num / den\n",
    "days_overdue": "from datetime import date\n"
                    "def days_overdue(due, today):\n"
                    "    return max(0, (date.fromisoformat(today) - "
                    "date.fromisoformat(due)).days)\n",
    "mm_s_to_in_s": "def mm_s_to_in_s(v):\n    return round(v / 25.4, 4)\n",
    "parse_tag": "import re\ndef parse_tag(tag):\n"
                 "    m = re.fullmatch(r'([A-Z]{1,3})-(\\d{3,5})([A-Z]?)', tag)"
                 "\n    return ({'prefix': m.group(1), 'number': m.group(2), "
                 "'suffix': m.group(3)} if m else None)\n",
    "moving_average": "def moving_average(values, window):\n"
                      "    if window < 1 or window > len(values):\n"
                      "        return []\n"
                      "    return [sum(values[i:i + window]) / window\n"
                      "            for i in range(len(values) - window + 1)]\n",
}


@pytest.fixture
def sandbox_dir(tmp_path, monkeypatch, audit_file):
    from core import sandbox
    monkeypatch.setattr(config, "SANDBOX", tmp_path / "sbx")
    monkeypatch.setattr(sandbox, "RUNNERS", tmp_path / "sbx" / "_runners")
    monkeypatch.setattr(sandbox, "MPLCONFIG", tmp_path / "sbx" / "_mpl")


@pytest.mark.parametrize("task", TASKS["code"], ids=lambda t: t["id"])
def test_hidden_tests_accept_a_correct_solution(task, sandbox_dir):
    from core import sandbox
    r = sandbox.run(REFERENCE[task["function"]] + "\n" + task["hidden_tests"]
                    + "\nresult = 'PASS'", timeout=30)
    assert r["result"] == "PASS", r["error"]


@pytest.mark.parametrize("task", TASKS["code"], ids=lambda t: t["id"])
def test_hidden_tests_reject_a_wrong_solution(task, sandbox_dir):
    from core import sandbox
    wrong = f"def {task['function']}(*a, **k):\n    return None\n"
    r = sandbox.run(wrong + "\n" + task["hidden_tests"] + "\nresult = 'PASS'",
                    timeout=30)
    assert r["result"] != "PASS"


def test_hidden_tests_are_not_in_the_prompt():
    for t in TASKS["code"]:
        assert "assert" not in t["prompt"]


def test_suite_shape():
    suite = ev.load_suite()
    cats = {c: sum(t["category"] == c for t in suite) for c in ev.CATEGORIES}
    assert cats == {"doc_qa": 15, "code": 6, "extraction": 2, "vision": 2}
    for t in suite:
        if "source_path" in t:
            assert (ROOT / "data" / "documents" / t["source"]).exists()


# --- helpers -------------------------------------------------------------------
def test_extract_code_prefers_python_block():
    text = "Sure!\n```python\ndef f():\n    return 1\n```\nDone."
    assert ev.extract_code(text) == "def f():\n    return 1"


@pytest.mark.parametrize("text", [
    '{"a": "PID-CDU2-003"}',
    'Here you go:\n```json\n{"a": "PID-CDU2-003"}\n```',
    'Result: {"a": "PID-CDU2-003"} hope that helps',
])
def test_parse_json_variants(text):
    assert ev.parse_json(text) == {"a": "PID-CDU2-003"}


def test_fields_match_is_lenient_on_form_strict_on_value():
    exp = {"approved_by": "S. Pai", "revision": "3"}
    assert ev.fields_match({"Approved_By": "s.pai", "revision": "Rev 3"},
                           exp)[0]
    ok, missing = ev.fields_match({"approved_by": "S. Rao",
                                   "revision": "3"}, exp)
    assert not ok and missing == ["approved_by"]
    assert ev.fields_match(None, exp) == (False, list(exp))


# --- a full run, mocked -------------------------------------------------------------
def _fake_chat(messages, model=None, **kw):
    prompt = messages[-1]["content"]
    for fn, code in REFERENCE.items():
        if f"function {fn}(" in prompt:
            body = code if model != "qwen2.5:3b-instruct" else \
                f"def {fn}(*a):\n    return None\n"         # a weak model
            return {"content": f"```python\n{body}```", "model": model}
    for t in TASKS["extraction"]:
        if prompt.startswith(t["prompt"]):
            return {"content": json.dumps(t["expected"]), "model": model}
    raise AssertionError(f"unexpected prompt: {prompt[:80]}")


def test_full_scorecard_run(monkeypatch, tmp_path, fake_models, sandbox_dir):
    from core import llm
    fake_models(["qwen2.5-coder:7b", "qwen2.5:3b-instruct"], vram_total=12,
                vram_free=11.5)
    monkeypatch.setattr(config, "SCORECARDS", tmp_path / "scorecards")
    monkeypatch.setattr(llm, "chat", _fake_chat)
    monkeypatch.setattr(llm, "_get", lambda path, timeout=10: {
        "models": [{"name": "qwen2.5-coder:7b", "size": 5.2e9}]})
    monkeypatch.setattr(ev, "ocr_text", lambda path: "ocr text of " + path)

    rc = ev.main(["--categories", "code,extraction,vision",
                  "--models", "qwen2.5-coder:7b,qwen2.5:3b-instruct,"
                              "qwen2.5vl:7b,nomic-embed-text"])
    assert rc == 0
    card = json.loads((tmp_path / "scorecards" / "latest.json").read_text())
    modes = card["modes"]

    routed = modes["routed"]["summary"]
    assert routed["by_category"]["code"] == {"run": 6, "passed": 6}
    assert routed["by_category"]["extraction"] == {"run": 2, "passed": 2}
    assert routed["by_category"]["vision"] == {"run": 0, "passed": 0}
    assert modes["routed"]["tasks"][-1]["status"] == "n/a"   # no vision model
    assert routed["peak_memory_gb"] == 5.2
    assert routed["median_latency_s"] is not None

    coder = modes["forced:qwen2.5-coder:7b"]["summary"]
    assert coder["pass_rate"] == 1.0
    weak = modes["forced:qwen2.5:3b-instruct"]["summary"]
    assert weak["by_category"]["code"]["passed"] == 0        # wrong code fails
    assert weak["by_category"]["extraction"]["passed"] == 2

    assert modes["forced:qwen2.5vl:7b"]["status"] == "not run"
    assert "not installed" in modes["forced:qwen2.5vl:7b"]["reason"]
    assert modes["forced:nomic-embed-text"]["status"] == "not run"

    models = {m["tag"]: m for m in card["models"]}
    assert models["qwen2.5-coder:7b"]["digest"].startswith("sha256:")
    assert models["qwen2.5vl:7b"]["installed_as"] is None
    assert card["hardware"]["profile"] == "laptop-gpu"
    assert card["suite"] == {"total": 10, "code": 6, "extraction": 2,
                             "vision": 2}
    assert len(list((tmp_path / "scorecards").glob("scorecard_*.json"))) == 1


def test_ollama_down_marks_everything_not_run(monkeypatch, tmp_path,
                                              fake_models):
    fake_models(["qwen2.5-coder:7b"], reachable=False)
    monkeypatch.setattr(config, "SCORECARDS", tmp_path / "sc")
    assert ev.main(["--categories", "code", "--models",
                    "qwen2.5-coder:7b"]) == 0
    card = json.loads((tmp_path / "sc" / "latest.json").read_text())
    assert card["modes"]["routed"]["status"] == "not run"
    assert card["modes"]["forced:qwen2.5-coder:7b"]["reason"] == \
        "Ollama not reachable"
