"""Router: task classification and model choice, with Ollama mocked."""

import json

import pytest

import config
from core import router


# --- classification ------------------------------------------------------------
@pytest.mark.parametrize("text,task", [
    ("What is the vibration alert limit for P-2104B?", "doc_qa"),
    ("Which HAZOP Node 7 actions are overdue?", "doc_qa"),
    ("Is hot work allowed near C-2101 this week?", "doc_qa"),
    ("Summarise the incident report INC-2026-0042", "summarize"),
    ("Draft a briefing note on the P-2104B return to service", "summarize"),
    ("Write a Python function to compute a moving average", "code"),
    ("Generate a script that parses equipment tags", "code"),
    ("Calculate the average vibration for July and August", "calculation"),
    ("How many days overdue is action H7-03?", "calculation"),
    ("Convert 7.1 mm/s into inches per second", "calculation"),
    ("Extract every work order for P-2104B as a table", "extraction"),
    ("List all equipment tags in the MOC", "extraction"),
    ("What does the P&ID drawing show?", "doc_qa"),     # no image attached
    ("", "doc_qa"),
])
def test_classifier_rules(text, task):
    assert router.classify(text).task == task


def test_image_attached_is_vision():
    c = router.classify("What does this show?", has_image=True)
    assert c.task == "vision" and "<image attached>" in c.matched["vision"]


def test_drawing_question_without_image_is_answered_from_text():
    c = router.classify("Read the scanned handover log for P-2104B")
    assert c.task == "doc_qa" and c.scores["vision"] == 0


def test_tie_goes_to_more_specific_task():
    c = router.classify("summarise and extract")        # 4 vs 4
    assert c.scores["summarize"] == c.scores["extraction"]
    assert c.task == "extraction" and "tie with" in c.reason


def test_llm_tiebreak_only_on_ties_and_only_among_tied():
    calls = []

    def tb(text, tied):
        calls.append(tied)
        return "summarize"
    assert router.classify("summarise and extract", tiebreak=tb).task \
        == "summarize"
    assert router.classify("What is the limit for P-2104B?",
                           tiebreak=tb).task == "doc_qa"
    assert calls == [["extraction", "summarize"]]         # asked once
    assert router.classify("summarise and extract",
                           tiebreak=lambda t, tied: "code").task \
        == "extraction"                                   # outside the tie


# --- choosing a model ------------------------------------------------------------
def test_never_picks_a_model_that_cannot_do_the_task(fake_models):
    # Two installed models, neither can answer questions with tools.
    fake_models(["nomic-embed-text:latest", "moondream:latest"])
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model is None and d.status == "unavailable"
    assert "no installed model can do Document Q&A" in d.why
    assert d.suggestion and d.suggestion.startswith("ollama pull ")
    by_tag = {c["tag"]: c for c in d.candidates}
    assert by_tag["moondream"]["rejected_because"].startswith("cannot do")
    # ...but the vision model is used for vision.
    v = router.route("vision", log=False)
    assert v.model == "moondream:latest" and v.status == "ok"


def test_code_without_a_code_model_is_unavailable(fake_models):
    fake_models(["qwen2.5vl:7b", "nomic-embed-text:latest"])
    d = router.route("code", log=False)
    assert d.model is None


def test_picks_model_that_fits_free_memory(fake_models):
    both = ["qwen2.5:7b-instruct", "qwen2.5:3b-instruct"]
    fake_models(both, vram_total=12, vram_free=11.5, ram_free=10)
    assert router.route("doc_qa", need_tools=True, log=False).model \
        == "qwen2.5:7b-instruct"
    fake_models(both, vram_free=3.0, ram_free=4.5)        # 7b fits nowhere
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model == "qwen2.5:3b-instruct" and d.status == "ok"
    c7 = next(c for c in d.candidates if c["tag"] == "qwen2.5:7b-instruct")
    assert c7["rejected_because"].startswith("does not fit memory now")


def test_degraded_when_only_capable_model_does_not_fit(fake_models):
    fake_models(["qwen2.5:7b-instruct"], vram_free=1.0, ram_free=3.0)
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model == "qwen2.5:7b-instruct" and d.status == "degraded"
    assert "no installed Document Q&A-capable model fits" in d.reason


def test_sequential_loading_counts_memory_held_by_other_models(fake_models):
    # Free memory is low only because a vision model is loaded; sequential
    # loading will unload it, so the chat model fits.
    fake_models(["qwen2.5:7b-instruct", "qwen2.5vl:7b"], vram_free=0.5,
                ram_free=3.0, resident=[("qwen2.5vl:7b", 5.5, 7.5)])
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model == "qwen2.5:7b-instruct" and d.status == "ok"


def test_resident_model_is_used_as_is(fake_models):
    fake_models(["qwen2.5:7b-instruct"], vram_free=0.1, ram_free=1.0,
                resident=[("qwen2.5:7b-instruct", 5.6, 5.6)])
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.status == "ok" and d.placement == "resident"


def test_code_prefers_code_specialist(fake_models):
    fake_models(["qwen2.5:7b-instruct", "qwen2.5-coder:7b"])
    assert router.route("code", log=False).model == "qwen2.5-coder:7b"


def test_agent_tasks_require_tool_calling(fake_models):
    # qwen2.5-coder:1.5b can write code but has no reliable tool calling.
    fake_models(["qwen2.5-coder:1.5b"])
    assert router.route("code", log=False).model == "qwen2.5-coder:1.5b"
    d = router.route("calculation", need_tools=True, log=False)
    assert d.model is None and "tools" in d.requires


def test_installed_but_unregistered_models_are_never_used(fake_models):
    fake_models(["mystery-model:13b"])
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model is None
    assert d.unregistered_installed == ["mystery-model:13b"]


def test_quantised_local_name_matches_registry_entry(fake_models):
    fake_models(["qwen2.5:7b-instruct-q4_K_M"])
    assert router.route("doc_qa", need_tools=True, log=False).model \
        == "qwen2.5:7b-instruct-q4_K_M"


def test_preference_pin_breaks_equal_scores(fake_models, monkeypatch):
    fake_models(["qwen2.5:7b-instruct", "llama3.1:8b"], vram_free=5.0,
                ram_free=12)                      # both run on CPU here
    assert router.route("doc_qa", need_tools=True, log=False).model \
        == "qwen2.5:7b-instruct"
    monkeypatch.setattr(config, "CHAT_MODEL", "llama3.1:8b")
    monkeypatch.setattr(config, "CHAT_MODEL_FALLBACKS", [])
    assert router.route("doc_qa", need_tools=True, log=False).model \
        == "llama3.1:8b"


def test_forced_model_is_refused_if_it_cannot_do_the_task(fake_models):
    fake_models(["qwen2.5:7b-instruct", "moondream"])
    d = router.route("doc_qa", need_tools=True, force="moondream", log=False)
    assert d.model is None and "cannot do Document Q&A" in d.reason
    d = router.route("doc_qa", need_tools=True, force="llama3.1:8b",
                     log=False)
    assert d.model is None and "not installed" in d.reason
    d = router.route("doc_qa", need_tools=True, force="qwen2.5:7b-instruct",
                     log=False)
    assert d.model == "qwen2.5:7b-instruct" and d.forced


def test_ollama_down_is_unavailable_not_an_exception(fake_models):
    fake_models(["qwen2.5:7b-instruct"], reachable=False)
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model is None and "Ollama is not reachable" in d.reason


def test_unknown_task_type_is_a_programming_error():
    with pytest.raises(ValueError):
        router.route("poetry")


def test_decision_is_audited_with_candidates_and_headroom(fake_models,
                                                          audit_file):
    fake_models(["qwen2.5:7b-instruct", "nomic-embed-text:latest"])
    cls = router.classify("What is the alert limit for P-2104B?")
    d = router.route(cls.task, need_tools=True, classification=cls,
                     actor="alice")
    [e] = [json.loads(l) for l in audit_file.read_text().splitlines()
           if '"router.decision"' in l]
    p = e["payload"]
    assert e["actor"] == "alice"
    assert p["task"] == "doc_qa" and p["model"] == d.model
    assert p["status"] == "ok" and p["reason"] == d.reason
    assert p["requires"] == ["chat", "tools"]
    assert {"ram_available_gb", "vram_free_gb", "ollama_resident"} \
        <= set(p["headroom"])
    assert p["classification"]["task"] == "doc_qa"
    tags = {c["tag"]: c for c in p["candidates"]}
    assert tags["qwen2.5:7b-instruct"]["rejected_because"] is None
    assert tags["nomic-embed-text"]["rejected_because"].startswith("cannot")


def test_status_probes_are_not_audited(fake_models, audit_file):
    fake_models(["qwen2.5:7b-instruct"])
    router.route("doc_qa", need_tools=True, log=False)
    assert not audit_file.exists() or \
        '"router.decision"' not in audit_file.read_text()


def test_recommend_fits_this_class_of_hardware(fake_models, monkeypatch):
    monkeypatch.setattr(config, "ROUTER_RESERVE_VRAM_GB", 1.2)
    hw = fake_models([], ram_total=16, vram_total=6.0)
    usable = 6.0 - 1.2
    chat = router.recommend("doc_qa", need_tools=True, hw=hw)
    assert chat.can("chat", "tools") and chat.vram_gb <= usable
    vision = router.recommend("vision", hw=hw)
    assert vision.vram_gb <= usable                    # fits the 6 GB GPU
    code = router.recommend("code", hw=hw)
    assert code.can("code") and code.vram_gb <= usable
    big = fake_models([], ram_total=64, vram_total=24.0)
    assert router.recommend("doc_qa", need_tools=True, hw=big).tag \
        == "qwen2.5:7b-instruct"
    cpu = fake_models([], ram_total=8, gpu=False)
    small = router.recommend("doc_qa", need_tools=True, hw=cpu)
    assert small.ram_gb <= 8 * 0.6
