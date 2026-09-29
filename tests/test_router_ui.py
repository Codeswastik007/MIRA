"""The router in the app: the chosen model and a one-line why appear next to
each answer and in the step trace; the Models page shows the hardware
profile, registry, routing and the latest scorecard."""

import json

import config
from conftest import button, sign_in
from core import llm, scorecard


def _answer(messages, model=None, **kw):
    return {"content": "The alert limit is 7.1 mm/s [SOP-CDU2-014 p.1].",
            "tool_calls": [], "model": model, "elapsed_s": 0.4,
            "raw_message": {"role": "assistant",
                            "content": "The alert limit is 7.1 mm/s."}}


def test_answer_shows_model_and_why(app, repo_kb, audit_file, monkeypatch,
                                    fake_models):
    fake_models(["qwen2.5:7b-instruct", "nomic-embed-text:latest"])
    monkeypatch.setattr(llm, "chat", _answer)
    sign_in(app)
    app.chat_input[0].set_value("What is the alert limit for P-2104B?").run()
    assert not app.exception

    captions = [c.value for c in app.caption]
    route_line = [c for c in captions if c.startswith("\U0001F9ED")]
    assert route_line, captions
    assert "qwen2.5:7b-instruct" in route_line[0]
    assert "Document Q&A" in route_line[0]
    assert "best reasoning score" in route_line[0]

    trace = [e for e in app.session_state["trace"] if e["type"] == "route"]
    assert trace and trace[0]["model"] == "qwen2.5:7b-instruct"

    events = [json.loads(l) for l in audit_file.read_text().splitlines()
              if '"router.decision"' in l]
    assert events and events[-1]["actor"] == "admin"
    assert events[-1]["payload"]["model"] == "qwen2.5:7b-instruct"


def test_models_page(app, tmp_path, monkeypatch, fake_models):
    fake_models(["qwen2.5:7b-instruct", "mystery:13b"])
    monkeypatch.setattr(config, "SCORECARDS", tmp_path / "sc")
    scorecard.save({
        "generated_at": "2026-09-29T20:00:00",
        "hardware": {"detail": "test hardware"}, "ollama_version": "t",
        "suite": {"total": 25},
        "models": [{"tag": "qwen2.5:7b-instruct", "digest": "sha256:1"}],
        "modes": {
            "routed": {"status": "run", "summary": {
                "run": 10, "passed": 7, "pass_rate": 0.7,
                "median_latency_s": 3.1, "peak_memory_gb": 5.2,
                "by_category": {"code": {"run": 6, "passed": 5}}}},
            "forced:llava:7b": {"status": "not run",
                                "reason": "not installed"}}})
    sign_in(app)
    button(app, "Models").click().run()
    assert not app.exception
    page = "\n".join(m.value for m in app.markdown)
    assert "laptop-gpu" in page and "Hardware profile" in page
    assert any("mystery:13b" in w.value and "never routed" in w.value
               for w in app.warning)
    tables = [d.value for d in app.dataframe]
    routing = tables[0]
    assert "Document Q&A" in list(routing["Task"])
    assert "qwen2.5:7b-instruct" in list(routing["Model"])
    registry_table = tables[1]
    assert "qwen2.5-coder:7b" in list(registry_table["Model"])
    [score] = [t for t in tables if "Mode" in t.columns]
    assert {"routed", "forced:llava:7b"} <= set(score["Mode"])
    assert "70%" in list(score["Pass rate"])


def test_security_page_shows_hardware_profile(app, fake_models):
    fake_models(["qwen2.5:7b-instruct"])
    sign_in(app)
    button(app, "Security").click().run()
    page = "\n".join(m.value for m in app.markdown)
    assert "Hardware profile" in page and "laptop-gpu" in page
    assert "Routed per task" in page
