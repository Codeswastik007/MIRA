"""Regressions for what broke on the first run with real models:

"What happened in INC-2026-0042?" was classified as a Calculation (the
hyphen in the document ID read as subtraction), routed to qwen2.5-coder:7b,
which wrote its tool call as JSON text that was shown to the user as the
answer, after 95 s split across GPU+RAM, with a green "No sources cited -
fine" note on a factual question."""

import json

import pytest

import agent as agent_mod
import config
from conftest import sign_in
from core import citecheck, llm, router

GOLDEN = json.loads(open("data/eval/golden_questions.json",
                         encoding="utf-8").read())["questions"]


# --- 1. classifier ----------------------------------------------------------------
@pytest.mark.parametrize("q", [
    "What happened in INC-2026-0042?",
    "Summarise INC-2026-0042",
    "What is the status of P-2104B?",
    "What does MOC-2026-0087 propose?",
    "Is WO-26-15118 closed?",
    "What happened on 2026-08-27 on P-2104B?",
    "What did SOP-CDU2-014 Rev 4 change in 2026?",
    "Why did PSV-2141 lift at 12.5 bar?",
    "What is 12.5 * 4?",                    # a formula, but no intent words
], ids=lambda q: q[:40])
def test_ids_dates_and_numbers_alone_never_mean_calculation(q):
    c = router.classify(q)
    assert c.task not in ("calculation", "code"), (c.task, c.scores)
    assert c.scores["calculation"] == 0


@pytest.mark.parametrize("item", GOLDEN, ids=lambda g: g["q"][:40])
def test_golden_questions_are_document_questions(item):
    c = router.classify(item["q"])
    assert c.task in ("doc_qa", "extraction"), (c.task, c.scores)


@pytest.mark.parametrize("q", [
    "Calculate the average vibration for P-2104B in July and August",
    "Compute 12.5 * 4 for me",
    "How many days overdue is action H7-03?",
    "Convert 7.1 mm/s into inches per second",
    "Size the seal flush line for 45 m3/h",
    "What is the percentage increase from 7.8 to 9.6 mm/s?",
], ids=lambda q: q[:40])
def test_real_calculation_intent_still_routes_to_calculation(q):
    assert router.classify(q).task == "calculation"


# --- 2. tool capability comes from what Ollama reports -----------------------------
def test_ollama_says_no_tools_means_no_agent_work(fake_models):
    fake_models(["qwen2.5:7b-instruct", "qwen2.5-coder:7b"],
                caps={"qwen2.5:7b-instruct": ["completion"],
                      "qwen2.5-coder:7b": ["completion", "tools"]},
                vram_free=12, ram_free=12)
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model == "qwen2.5-coder:7b"
    c = next(c for c in d.candidates if c["tag"] == "qwen2.5:7b-instruct")
    assert c["rejected_because"] == "cannot do tools"
    assert "registry lists tools but Ollama does not report it" in \
        c["capability_notes"]


def test_ollama_tools_support_is_added(fake_models):
    fake_models(["llama3.2:3b"], caps={"llama3.2:3b": ["completion", "tools"]})
    c = next(c for c in router.route("doc_qa", need_tools=True,
                                     log=False).candidates
             if c["tag"] == "llama3.2:3b")
    assert "tools" in c["capabilities"] and c["capable"]


def test_vision_needs_ollama_vision(fake_models):
    fake_models(["granite3.2-vision:2b"],
                caps={"granite3.2-vision:2b": ["completion"]})
    assert router.route("vision", log=False).model is None


def test_alias_and_tag_installed_uses_the_tag(fake_models):
    fake_models(["qwen2.5:7b", "qwen2.5:7b-instruct"], vram_free=12,
                ram_free=12)
    assert router.route("doc_qa", need_tools=True, log=False).model == \
        "qwen2.5:7b-instruct"


# --- 3. latency: prefer a model that fits fully in VRAM ------------------------------
@pytest.fixture
def win_reserve(monkeypatch):
    monkeypatch.setattr(config, "ROUTER_RESERVE_VRAM_GB", 1.2)


def test_full_vram_model_beats_better_model_that_splits(fake_models,
                                                        win_reserve):
    # The reference laptop: 7B needs 5.4 GB, Ollama can use ~4.7 GB.
    fake_models(["qwen2.5:7b-instruct", "llama3.2:3b"], vram_free=5.9,
                ram_free=4.0)
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model == "llama3.2:3b" and d.placement == "gpu"
    assert "fit fully in VRAM" in d.reason
    assert "passed over qwen2.5:7b-instruct" in d.reason


def test_better_model_wins_when_both_fit_fully(fake_models, win_reserve):
    fake_models(["qwen2.5:7b-instruct", "llama3.2:3b"], vram_total=12,
                vram_free=11.5, ram_free=8)
    assert router.route("doc_qa", need_tools=True, log=False).model == \
        "qwen2.5:7b-instruct"


def test_split_is_used_only_when_nothing_capable_fits(fake_models,
                                                      win_reserve):
    fake_models(["qwen2.5-coder:7b", "llama3.2:3b"], vram_free=5.9,
                ram_free=4.0)
    d = router.route("code", log=False)
    assert d.model == "qwen2.5-coder:7b" and d.placement == "gpu+cpu"
    assert "none fits fully in VRAM" in d.reason


def test_resident_split_model_loses_to_one_that_fits(fake_models,
                                                     win_reserve):
    fake_models(["qwen2.5:7b-instruct", "llama3.2:3b"], vram_free=1.6,
                ram_free=4.0,
                resident=[("qwen2.5:7b-instruct", 4.25, 5.38)])
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model == "llama3.2:3b"


def test_resident_full_gpu_model_is_kept(fake_models, win_reserve):
    fake_models(["llama3.2:3b", "granite3.2-vision:2b"], vram_free=2.8,
                ram_free=4.0, resident=[("llama3.2:3b", 3.11, 3.11)])
    d = router.route("doc_qa", need_tools=True, log=False)
    assert d.model == "llama3.2:3b" and d.placement == "resident"


def test_warmup_uses_chat_options_and_keep_alive(monkeypatch):
    sent = {}
    monkeypatch.setattr(llm, "use_model", lambda m: None)
    monkeypatch.setattr(llm, "_post", lambda path, body, timeout=None,
                        stream=False: sent.update(path=path, body=body)
                        or {"load_duration": 12_300_000_000})
    r = llm.warmup("llama3.2:3b")
    assert r["ok"] and r["load_s"] == 12.3
    assert sent["path"] == "/api/generate"
    assert sent["body"]["keep_alive"] == config.KEEP_ALIVE
    assert sent["body"]["options"] == llm._options()     # no reload later


def test_launcher_warmup_routes_and_audits(fake_models, monkeypatch,
                                           audit_file):
    import launch
    fake_models(["llama3.2:3b"])
    monkeypatch.setattr(llm, "warmup", lambda m: {"ok": True, "model": m,
                                                  "load_s": 9.1,
                                                  "error": None})
    assert launch.warmup()["model"] == "llama3.2:3b"
    events = [json.loads(l) for l in audit_file.read_text().splitlines()]
    assert [e["event"] for e in events] == ["router.decision", "llm.warmup"]


def test_use_model_keeps_embedder_and_unloads_other_llms(monkeypatch):
    gone = []
    monkeypatch.setattr(llm, "health", lambda: {"resident": [
        {"name": "nomic-embed-text:latest"}, {"name": "qwen2.5-coder:7b"},
        {"name": "llama3.2:3b"}]})
    monkeypatch.setattr(llm, "unload", gone.append)
    llm.use_model("llama3.2:3b")
    assert gone == ["qwen2.5-coder:7b"]


def test_embeddings_run_on_cpu(monkeypatch):
    sent = {}

    def post(path, body, timeout=None, stream=False):
        sent.update(body)
        return {"embeddings": [[0.1, 0.2]]}
    monkeypatch.setattr(llm, "_post", post)
    llm.embed(["x"], model="nomic-embed-text")
    assert sent["options"] == {"num_gpu": 0}


# --- 2b. tool calls written as text ---------------------------------------------------
@pytest.mark.parametrize("content", [
    '{"name": "search_knowledge_base", "arguments": {"query": '
    '"INC-2026-0042", "k": 6}}',
    '```json\n{"name": "search_knowledge_base", "arguments": {"query": '
    '"INC-2026-0042"}}\n```',
    '<tool_call>\n{"name": "search_knowledge_base", "arguments": {"query": '
    '"INC-2026-0042"}}\n</tool_call>',
    '[{"name": "search_knowledge_base", "arguments": {"query": '
    '"INC-2026-0042"}}]',
    '{"function": {"name": "search_knowledge_base", "arguments": '
    '"{\\"query\\": \\"INC-2026-0042\\"}"}}',
    'I will search first. {"tool": "search_knowledge_base", "args": '
    '{"query": "INC-2026-0042"}}',
], ids=["bare", "fenced", "qwen-tags", "list", "string-args", "prose"])
def test_text_tool_calls_are_parsed(content):
    [call] = llm.normalise_tool_calls({"content": content})
    assert call["name"] == "search_knowledge_base"
    assert call["arguments"]["query"] == "INC-2026-0042"
    assert call["via"] == "text-fallback"
    assert llm.looks_like_tool_call(content)


# Pass 5 live run: llama3.2:3b wrote this (cut off mid-string, so invalid
# JSON) and it was shown to the user as the answer.
LIVE_TRUNCATED_CALL = (
    '{"name": "generate_document", "parameters": {"format": "docx", "title": '
    '"Night Shift Handover Log - P-2104B", "content_markdown": "P-2104B seal '
    'condition and high vibration. Recommend early changeover to 05:50 '
    'P-2104A.\\n\\nSECTION B - STANDBY EQUIPMENT STATUS\\nP-2104A confirmed '
    'on auto-start')


def test_truncated_call_with_parameters_key_is_never_an_answer(
        fake_models, monkeypatch):
    assert llm.looks_like_tool_call(LIVE_TRUNCATED_CALL)
    assert llm.normalise_tool_calls({"content": LIVE_TRUNCATED_CALL}) == []
    fake_models(["qwen2.5:7b-instruct"])
    replies = iter([_reply(LIVE_TRUNCATED_CALL)])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: next(
        replies, _reply("The night shift recorded high vibration on P-2104B "
                        "[SHL-2026-08-27 p.1].")))
    events = agent_mod.Agent(role="operator").ask(
        "What did the night shift handover log on 27 August 2026 record?")
    answers = [e["text"] for e in events if e["type"] == "answer"]
    assert answers and not answers[0].lstrip().startswith("{")
    assert any(e["type"] == "tool_error" and e["name"] == "malformed tool call"
               for e in events)


def test_plain_answers_are_not_tool_calls():
    for text in ["INC-2026-0042 was a seal failure on P-2104B "
                 "[INC-2026-0042 p.1].", "The limits are {7.1, 11} mm/s."]:
        assert not llm.looks_like_tool_call(text)
        assert llm.normalise_tool_calls({"content": text}) == []


def _reply(content, tool_calls=None):
    return {"content": content, "tool_calls": tool_calls or [],
            "model": "qwen2.5-coder:7b", "elapsed_s": 1.0, "load_s": 0.0,
            "eval_tokens": 10, "eval_s": 0.5,
            "raw_message": {"role": "assistant", "content": content}}


def test_agent_executes_a_tool_call_written_as_text(fake_models, monkeypatch,
                                                    audit_file):
    from core import kb
    fake_models(["qwen2.5:7b-instruct"])
    searched = []
    monkeypatch.setattr(kb, "search", lambda q, **k: searched.append(q) or [
        {"citation": "INC-2026-0042 p.1", "doc_id": "INC-2026-0042",
         "title": "t", "text": "Seal failure on P-2104B.", "score": 1}])
    replies = iter([
        _reply('{"name": "search_knowledge_base", "arguments": '
               '{"query": "INC-2026-0042"}}'),
        _reply("A seal failed on P-2104B [INC-2026-0042 p.1]."),
    ])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: next(replies))
    events = agent_mod.Agent().ask("What happened in INC-2026-0042?")
    assert searched == ["INC-2026-0042"]
    answer = [e for e in events if e["type"] == "answer"]
    assert answer and answer[0]["text"].startswith("A seal failed")
    assert not any('"arguments"' in (e.get("text") or "") for e in events)


def test_agent_never_returns_raw_tool_json_as_answer(fake_models,
                                                     monkeypatch):
    fake_models(["qwen2.5:7b-instruct"])
    junk = '{"name": "search_knowledge_base", "arguments": {"query": '
    monkeypatch.setattr(llm, "chat", lambda *a, **k: _reply(junk))  # cut off
    events = agent_mod.Agent().ask("What happened in INC-2026-0042?")
    assert not [e for e in events if e["type"] == "answer"]
    assert events[-1]["type"] == "error"
    assert "Stopped after" in events[-1]["text"]


def test_agent_timing_separates_cold_start(fake_models, monkeypatch):
    fake_models(["qwen2.5:7b-instruct"])
    replies = iter([
        {**_reply('{"name": "list_documents", "arguments": {}}'),
         "load_s": 11.5, "elapsed_s": 14.0},
        {**_reply("There are 13 documents."), "elapsed_s": 3.0},
    ])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: next(replies))
    from core import kb
    monkeypatch.setattr(kb, "documents", lambda: [])
    events = agent_mod.Agent().ask("What documents are there?")
    t = [e for e in events if e["type"] == "answer"][0]["timing"]
    assert t["steps"] == 2 and t["total_s"] == 17.0
    assert t["load_s"] == 11.5 and t["cold"] is True
    assert t["tokens_per_s"] == 20.0


# --- 4. citations -------------------------------------------------------------------
def test_uncited_document_answer_is_amber_not_fine():
    r = citecheck.verify("The seal failed because of misalignment.", [
        "INC-2026-0042 p.2"], require_citations=True)
    assert r["ok"] is False and r["level"] == "warn"
    assert r["summary"].startswith(citecheck.UNCITED)
    assert "Fine" not in r["summary"]


def test_uncited_conversational_reply_is_still_ok():
    r = citecheck.verify("Hello! Ask me about CDU-2.", [])
    assert r["ok"] and r["level"] == "ok"


def test_fabricated_citation_is_red():
    r = citecheck.verify("Per [SOP-CDU2-019 p.3].", ["SOP-CDU2-014 p.3"],
                         require_citations=True)
    assert r["level"] == "fail"


def test_app_shows_amber_uncited_warning_and_timing(app, repo_kb, fake_models,
                                                    monkeypatch, tmp_path):
    from core import answercache
    monkeypatch.setattr(answercache, "_FILE", tmp_path / "cache.json")
    fake_models(["qwen2.5:7b-instruct", "nomic-embed-text:latest"])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: {
        **_reply("The seal failed because of misalignment."),
        "load_s": 11.0, "elapsed_s": 13.2})
    sign_in(app)
    app.chat_input[0].set_value("What happened in INC-2026-0042?").run()
    from ui import theme
    amber = theme.STATE["caution"][0]
    pills = [m.value for m in app.markdown
             if "Answer not backed by a cited source" in m.value]
    assert pills and f"color:{amber}" in pills[0]        # amber, not green
    assert theme.STATE["normal"][0] not in pills[0]
    captions = " ".join(c.value for c in app.caption)
    assert "cold start (model load" in captions        # 2 calls: retry
    assert "Document Q&amp;A" in captions or "Document Q&A" in captions
    assert answercache.get("What happened in INC-2026-0042?",
                           username="admin") is None


# --- found on the second live run -----------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    ("1", None), ("0", None), (0, None), (2, None),     # too few -> default
    ("6", 6), (6.0, 6), (50, 12), ("all", None), (None, None)])
def test_k_argument_is_sanitised(raw, expected):
    assert agent_mod._clean_k(raw) == expected


def test_doc_filter_json_string_and_unknown_ids(repo_kb):
    assert agent_mod._clean_doc_filter("[]") == (None, [])
    assert agent_mod._clean_doc_filter('["VIB-CDU2-2026"]') == \
        (["VIB-CDU2-2026"], [])
    assert agent_mod._clean_doc_filter("SOP-CDU2-014") == \
        (["SOP-CDU2-014"], [])
    assert agent_mod._clean_doc_filter(["NOPE-1", "INC-2026-0042"]) == \
        (["INC-2026-0042"], ["NOPE-1"])
    assert agent_mod._clean_doc_filter(["NOPE-1"]) == (None, ["NOPE-1"])


def test_payload_fits_budget_without_cutting_json(repo_kb):
    import config as cfg
    hits = repo_kb.search("P-2104B vibration seal", k=10)
    payload = json.dumps(agent_mod._hits_payload(hits))
    assert len(payload) <= cfg.MAX_TOOL_RESULT_CHARS
    data = json.loads(payload)
    assert data["count"] == len(hits) == len(data["results"])
    assert not data["results"][0]["text"].startswith("[")   # header dropped


def test_dossier_ranks_by_the_question(repo_kb):
    q = "What did the night shift handover log on 27 August 2026 record?"
    top = repo_kb.search_by_tag("P-2104B", k=8, query=q)[0]
    assert top["doc_id"] == "SHL-2026-08-27"
    q = GOLDEN[0]["q"]           # the August reading vs the alert limit
    assert repo_kb.search_by_tag("P-2104B", k=8, query=q)[0]["doc_id"] \
        == "VIB-CDU2-2026"
    docs = [h["doc_id"] for h in repo_kb.search_by_tag("P-2104B", k=10)]
    assert max(docs.count(d) for d in docs) <= 2


def test_year_month_cells_carry_the_month_name():
    from core import extract
    assert extract._readable_cell("2026-08") == "2026-08 (August 2026)"
    assert extract._readable_cell("2026-13") == "2026-13"
    assert extract._readable_cell(9.6) == 9.6


def _hit():
    return [{"citation": "INC-2026-0042 p.1", "doc_id": "INC-2026-0042",
             "title": "t", "text": "Seal failure on P-2104B.", "score": 1}]


def test_answer_from_memory_gets_one_grounding_retry(fake_models,
                                                     monkeypatch):
    from core import kb
    fake_models(["qwen2.5:7b-instruct"])
    monkeypatch.setattr(kb, "search", lambda q, **k: _hit())
    seen = []
    replies = iter([
        _reply("It was a seal failure."),                          # memory
        _reply('{"name": "search_knowledge_base", "arguments": '
               '{"query": "INC-2026-0042"}}'),
        _reply("A seal failed [INC-2026-0042 p.1]."),
    ])

    def chat(messages, **kw):
        seen.append(messages[-1]["content"])
        return next(replies)
    monkeypatch.setattr(llm, "chat", chat)
    events = agent_mod.Agent().ask("What happened in INC-2026-0042?")
    assert any("Do not answer from memory" in m for m in seen)
    assert [e for e in events if e["type"] == "answer"][0]["text"] == \
        "A seal failed [INC-2026-0042 p.1]."


def test_uncited_answer_gets_one_citation_retry_then_stops(fake_models,
                                                           monkeypatch):
    from core import kb
    fake_models(["qwen2.5:7b-instruct"])
    monkeypatch.setattr(kb, "search", lambda q, **k: _hit())
    replies = iter([
        _reply('{"name": "search_knowledge_base", "arguments": '
               '{"query": "INC-2026-0042"}}'),
        _reply("A seal failed."),                  # no citation -> retry
        _reply("A seal failed, still no citation."),   # retry used up
    ])
    monkeypatch.setattr(llm, "chat", lambda *a, **k: next(replies))
    events = agent_mod.Agent().ask("What happened in INC-2026-0042?")
    nudges = [e for e in events if e.get("name") == "grounding check"]
    assert len(nudges) == 1
    assert "[INC-2026-0042 p.1]" in nudges[0]["result"]["error"]
    assert events[-1]["type"] == "answer"


def test_missing_requested_deliverable_gets_one_reminder(fake_models,
                                                         monkeypatch):
    fake_models(["qwen2.5:7b-instruct"])
    ag = agent_mod.Agent(role="operator")
    ag.last_question = "Create a Word report and an Excel workbook"
    ag.made_files = ["report_x.docx"]
    ag._deliverables_nudged = False
    nudge = ag._deliverables_nudge()
    assert "xlsx" in nudge and "generate_spreadsheet" in nudge
    assert ag._deliverables_nudge() is None                 # only once
    ag2 = agent_mod.Agent(role="operator")
    ag2.last_question = "Create a Word report"
    ag2.made_files = ["report_x.docx"]
    ag2._deliverables_nudged = False
    assert ag2._deliverables_nudge() is None


def test_vision_pipeline_combines_ocr_vision_and_extraction(monkeypatch,
                                                            fake_models,
                                                            tmp_path):
    from PIL import Image
    from core import vision
    fake_models(["granite3.2-vision:2b", "llama3.2:3b"])
    img = tmp_path / "scan.png"
    Image.new("RGB", (800, 1200), "white").save(img)
    monkeypatch.setattr(vision, "ocr", lambda im: "Vibration 9.4 mm/s")
    calls = []

    def chat(messages, model=None, json_mode=False, **kw):
        calls.append((model, json_mode, bool(messages[0].get("images"))))
        if messages[0].get("images"):
            return {"content": "<doc>P-2104B vibration 8 4 ton's</doc>"}
        assert "9.4 mm/s" in messages[0]["content"]          # OCR included
        return {"content": '{"vibration_reading_mm_s": "9.4"}'}
    monkeypatch.setattr(llm, "chat", chat)
    r = vision.extract_fields(img, "Return JSON with vibration_reading_mm_s")
    assert r["ok"] and r["fields"] == {"vibration_reading_mm_s": "9.4"}
    tiles = [c for c in calls if c[2]]
    assert len(tiles) == 3 and all(c[0] == "granite3.2-vision:2b"
                                   for c in tiles)      # portrait: 3 bands
    assert calls[-1] == ("llama3.2:3b", True, False)    # JSON-mode extraction
    assert r["reading"]["vision"] == "P-2104B vibration 8 4 ton's" * 1 + \
        "\nP-2104B vibration 8 4 ton's" * 2


def test_drawing_is_tiled_as_a_grid():
    from PIL import Image
    from core import vision
    assert len(vision.tiles(Image.new("RGB", (1750, 1320)))) == 4
    assert len(vision.tiles(Image.new("RGB", (900, 1260)))) == 3


def test_deliverable_request_with_nothing_made_gets_reminder(fake_models):
    fake_models(["qwen2.5:7b-instruct"])
    ag = agent_mod.Agent(role="operator")
    ag.last_question = "Create a Word report and an Excel workbook"
    ag.made_files = []
    ag._deliverables_nudged = False
    nudge = ag._deliverables_nudge()
    assert "docx" in nudge and "xlsx" in nudge


def test_drafting_without_search_is_told_to_search(fake_models, monkeypatch):
    from core import kb
    fake_models(["qwen2.5:7b-instruct"])
    monkeypatch.setattr(kb, "search", lambda q, **k: _hit())
    seen = []
    replies = iter([_reply("Here is a summary from memory."),
                    _reply("Summary of INC-2026-0042 [INC-2026-0042 p.1].")])

    def chat(messages, **kw):
        seen.append(messages[-1]["content"])
        return next(replies)
    monkeypatch.setattr(llm, "chat", chat)
    events = agent_mod.Agent().ask("Summarise the incident report")
    assert any("Do not answer from memory" in m for m in seen)
    assert events[-1]["type"] == "answer"
