"""
core/llm.py — the only place that talks to Ollama.

Three things here matter more than the rest:

1. VRAM discipline. On a 8-12 GB laptop shared by four people you cannot hold a
   chat model, a vision model and an embedding model at once. use_model()
   unloads everything else before loading what you asked for. This is the single
   most common cause of "it worked yesterday" failures in local-LLM demos.

2. Tool calling that degrades instead of breaking. Ollama's native tools API is
   tried first. If the model ignores it (open models are inconsistent), we fall
   back to asking for a JSON block and parsing it. The agent loop above does not
   need to know which path was used.

3. Everything is loopback. requests goes to 127.0.0.1 only, and core.netguard
   enforces that at the socket layer.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Iterable

import requests

import config

_SESSION = requests.Session()
_LOADED: set[str] = set()          # what we believe is resident in VRAM
_LAST_ERROR: str | None = None


class LLMError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Low-level HTTP
# ---------------------------------------------------------------------------
def _url(path: str) -> str:
    return config.OLLAMA_HOST.rstrip("/") + path


def _post(path: str, body: dict, timeout: int | None = None,
          stream: bool = False) -> Any:
    global _LAST_ERROR
    try:
        r = _SESSION.post(_url(path), json=body,
                          timeout=timeout or config.OLLAMA_TIMEOUT,
                          stream=stream)
    except requests.exceptions.ConnectionError as exc:
        _LAST_ERROR = str(exc)
        raise LLMError(
            "Cannot reach Ollama at " + config.OLLAMA_HOST + ".\n"
            "Fix: open a terminal and run  ollama serve\n"
            "Then check it is up by visiting " + config.OLLAMA_HOST +
            " in a browser - it should say 'Ollama is running'."
        ) from exc
    except requests.exceptions.ReadTimeout as exc:
        _LAST_ERROR = str(exc)
        raise LLMError(
            f"Ollama did not reply within {timeout or config.OLLAMA_TIMEOUT}s. "
            f"The first request after starting up loads the model into memory "
            f"and can be slow. Try again, or use a smaller model "
            f"(set SIH_CHAT_MODEL=qwen2.5:3b-instruct)."
        ) from exc
    if r.status_code == 404:
        raise LLMError(
            f"Ollama replied 404 for {path}. The model named in config.py is "
            f"probably not pulled yet. Run:  ollama pull {body.get('model','')}"
        )
    if r.status_code >= 400:
        raise LLMError(f"Ollama error {r.status_code}: {r.text[:500]}")
    return r if stream else r.json()


def _get(path: str, timeout: int = 10) -> dict:
    try:
        r = _SESSION.get(_url(path), timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception as exc:  # noqa: BLE001
        raise LLMError(f"Ollama GET {path} failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Health and model inventory
# ---------------------------------------------------------------------------
def health() -> dict:
    """Everything the UI and the setup checker need, in one call."""
    out: dict[str, Any] = {"host": config.OLLAMA_HOST, "reachable": False,
                          "models": [], "error": None}
    try:
        tags = _get("/api/tags")
        out["reachable"] = True
        out["models"] = sorted(m["name"] for m in tags.get("models", []))
        out["model_details"] = [
            {"name": m.get("name"),
             "size_gb": round(m.get("size", 0) / 1e9, 2),
             "family": (m.get("details") or {}).get("family"),
             "params": (m.get("details") or {}).get("parameter_size"),
             "quant": (m.get("details") or {}).get("quantization_level"),
             "digest": m.get("digest"),
             # What Ollama says this model supports, e.g. ["completion",
             # "tools"]; the router trusts this over the registry.
             "capabilities": m.get("capabilities")}
            for m in tags.get("models", [])
        ]
    except LLMError as exc:
        out["error"] = str(exc)
        return out
    try:
        out["version"] = _get("/api/version").get("version")
    except LLMError:
        out["version"] = "unknown"
    try:
        ps = _get("/api/ps")
        out["resident"] = [
            {"name": m.get("name"),
             "vram_gb": round(m.get("size_vram", 0) / 1e9, 2),
             "size_gb": round(m.get("size", 0) / 1e9, 2),
             "until": m.get("expires_at")}
            for m in ps.get("models", [])
        ]
        out["vram_in_use_gb"] = round(
            sum(m.get("size_vram", 0) for m in ps.get("models", [])) / 1e9, 2)
    except LLMError:
        out["resident"] = []
        out["vram_in_use_gb"] = 0.0
    return out


def available_models() -> list[str]:
    try:
        return health().get("models", [])
    except Exception:  # noqa: BLE001
        return []


def resolve_model(preferred: str, fallbacks: Iterable[str]) -> str | None:
    """Return the first of preferred/fallbacks that is actually pulled.

    Matching is prefix-tolerant so 'qwen2.5:7b-instruct' also matches a locally
    tagged 'qwen2.5:7b-instruct-q4_K_M'.
    """
    return pick_model(preferred, fallbacks, available_models())


def pick_model(preferred: str, fallbacks: Iterable[str],
               have: Iterable[str]) -> str | None:
    """resolve_model() without the network call: choose from `have`."""
    have = list(have or [])
    for want in [preferred, *fallbacks]:
        for h in have:
            if h == want or h.startswith(want) or h.split(":")[0] == want:
                return h
    return None


_PING_CACHE: dict[str, tuple[float, bool, str]] = {}
PING_TTL_S = 30.0


def ping_model(model: str) -> dict:
    """Does Ollama answer for this model right now? Uses /api/show, which
    reads the model's manifest without loading weights into memory - cheap
    enough to run on every page render (cached PING_TTL_S seconds). It
    proves the server is up and the model is installed and readable; it
    does not prove a generation would succeed within any time bound."""
    now = time.time()
    hit = _PING_CACHE.get(model)
    if hit and now - hit[0] < PING_TTL_S:
        return {"ok": hit[1], "detail": hit[2], "cached": True}
    try:
        r = _SESSION.post(_url("/api/show"), json={"model": model}, timeout=5)
        ok = r.status_code == 200
        detail = "ok" if ok else f"HTTP {r.status_code}"
    except requests.exceptions.RequestException as exc:
        ok, detail = False, type(exc).__name__
    _PING_CACHE[model] = (now, ok, detail)
    return {"ok": ok, "detail": detail, "cached": False}


# The three helpers below used to resolve fixed roles from config fallback
# lists. They now ask the router (core/router.py), which chooses from the
# model registry by capability, installation and free memory. They are
# status probes (not audited); callers that act on a model route with
# logging themselves (agent.py, globalfetch.py, describe_image, kb).
def chat_model(task: str = "doc_qa", need_tools: bool = True) -> str:
    from core import router
    d = router.route(task, need_tools=need_tools, log=False)
    if not d.model:
        raise LLMError(d.why)
    return d.model


def vision_model() -> str | None:
    from core import router
    return router.route("vision", log=False).model


def embed_model() -> str | None:
    from core import router
    return router.route("embed", log=False).model


def pull_model(name: str, progress=None) -> bool:
    """Pull a model, reporting progress. Needs the internet, so this is a setup
    step and is never called during a demo."""
    r = _post("/api/pull", {"model": name, "stream": True},
              timeout=3600, stream=True)
    for line in r.iter_lines():
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if progress:
            done, total = msg.get("completed", 0), msg.get("total", 0)
            pct = (done / total * 100) if total else 0
            progress(msg.get("status", ""), pct)
        if msg.get("error"):
            raise LLMError(f"Pull failed: {msg['error']}")
    return True


# ---------------------------------------------------------------------------
# VRAM discipline
# ---------------------------------------------------------------------------
def unload(model: str) -> None:
    """Ask Ollama to drop a model from memory now."""
    try:
        _post("/api/generate",
              {"model": model, "prompt": "", "keep_alive":
               config.KEEP_ALIVE_RELEASE}, timeout=30)
    except LLMError:
        pass
    _LOADED.discard(model)


def unload_all() -> list[str]:
    """Free all VRAM. Call this before the vision model, and after it."""
    freed = []
    try:
        for m in health().get("resident", []):
            name = m.get("name")
            if name:
                unload(name)
                freed.append(name)
    except Exception:  # noqa: BLE001
        pass
    _LOADED.clear()
    return freed


def _is_embedder(name: str) -> bool:
    try:
        from core import registry
        spec = registry.load().match_installed(name or "")
    except Exception:  # noqa: BLE001
        return False
    return bool(spec and spec.capabilities == frozenset({"embed"}))


def use_model(model: str) -> None:
    """Make `model` the only LARGE model resident, if sequential loading is
    on. Two 7B models cannot share a 6 GB GPU, so any other chat / code /
    vision model is unloaded first. The embedding model is left alone: it
    runs on the CPU (config.EMBED_ON_CPU), takes no VRAM, and reloading it
    for every search was pure churn."""
    if not config.SEQUENTIAL_MODEL_LOADING:
        return
    try:
        resident = [m.get("name") for m in health().get("resident", [])]
    except Exception:  # noqa: BLE001
        return
    for other in resident:
        if other and other != model and not (
                config.EMBED_ON_CPU and _is_embedder(other)):
            unload(other)
    _LOADED.add(model)


def warmup(model: str) -> dict:
    """Load `model` now, with exactly the options chat() uses (a different
    num_ctx would make Ollama reload it), and keep it resident for
    config.KEEP_ALIVE. Returns {ok, load_s, error}."""
    use_model(model)
    t0 = time.time()
    try:
        data = _post("/api/generate", {"model": model, "prompt": "",
                                       "keep_alive": config.KEEP_ALIVE,
                                       "options": _options()},
                     timeout=config.OLLAMA_TIMEOUT)
    except LLMError as exc:
        return {"ok": False, "model": model, "load_s": 0.0,
                "error": str(exc)}
    return {"ok": True, "model": model, "error": None,
            "load_s": round((data.get("load_duration") or 0) / 1e9, 2),
            "wall_s": round(time.time() - t0, 2)}


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------
def _options(**over) -> dict:
    opts = {
        "temperature": config.TEMPERATURE,
        "num_ctx": config.NUM_CTX,
        "num_predict": config.NUM_PREDICT,
    }
    opts.update({k: v for k, v in over.items() if v is not None})
    return opts


def chat(messages: list[dict], *, model: str | None = None,
         tools: list[dict] | None = None, temperature: float | None = None,
         num_predict: int | None = None, manage_vram: bool = True,
         json_mode: bool = False, extra_options: dict | None = None) -> dict:
    """One non-streaming chat turn. Messages may carry "images" (base64).

    json_mode: ask Ollama to constrain the reply to valid JSON.
    extra_options: e.g. {"repeat_penalty": 1.2}.

    Returns {"content": str, "tool_calls": [...], "model": str,
             "elapsed_s": float, "eval_tokens": int, "tokens_per_s": float}
    """
    model = model or chat_model()
    if manage_vram:
        use_model(model)
    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "keep_alive": config.KEEP_ALIVE,
        "options": {**_options(temperature=temperature,
                               num_predict=num_predict),
                    **(extra_options or {})},
    }
    if tools:
        body["tools"] = tools
    if json_mode:
        body["format"] = "json"
    t0 = time.time()
    data = _post("/api/chat", body)
    elapsed = time.time() - t0
    msg = data.get("message", {}) or {}
    eval_count = data.get("eval_count", 0) or 0
    eval_dur = data.get("eval_duration", 0) or 0
    return {
        "content": (msg.get("content") or "").strip(),
        "tool_calls": msg.get("tool_calls") or [],
        "raw_message": msg,
        "model": model,
        "elapsed_s": round(elapsed, 2),
        "eval_tokens": eval_count,
        "prompt_tokens": data.get("prompt_eval_count", 0) or 0,
        "tokens_per_s": round(eval_count / (eval_dur / 1e9), 1)
        if eval_dur else 0.0,
        "eval_s": round(eval_dur / 1e9, 2),
        # Time Ollama spent loading the model for this call: > ~1 s means a
        # cold start (the model was not resident).
        "load_s": round((data.get("load_duration") or 0) / 1e9, 2),
        "done_reason": data.get("done_reason"),
    }


def chat_stream(messages: list[dict], *, model: str | None = None,
                temperature: float | None = None, manage_vram: bool = True):
    """Yield content pieces as they arrive. Used for the typing effect in chat."""
    model = model or chat_model()
    if manage_vram:
        use_model(model)
    body = {
        "model": model, "messages": messages, "stream": True,
        "keep_alive": config.KEEP_ALIVE,
        "options": _options(temperature=temperature),
    }
    r = _post("/api/chat", body, stream=True)
    for line in r.iter_lines():
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        piece = (msg.get("message") or {}).get("content")
        if piece:
            yield piece
        if msg.get("done"):
            break


# ---------------------------------------------------------------------------
# Tool calling, with a fallback for models that ignore the tools API
# ---------------------------------------------------------------------------
def _json_objects(text: str) -> list:
    """Every JSON value that starts at a '{' or '[' in the text, parsed with
    json.JSONDecoder.raw_decode so nested braces are handled (the old regex
    stopped at the first '}' - inside "arguments" - and the call was lost)."""
    dec = json.JSONDecoder()
    out, i = [], 0
    while True:
        starts = [k for k in (text.find("{", i), text.find("[", i)) if k != -1]
        if not starts:
            return out
        k = min(starts)
        try:
            obj, end = dec.raw_decode(text, k)
        except json.JSONDecodeError:
            i = k + 1
            continue
        out.append(obj)
        i = end


def _as_tool_call(obj) -> dict | None:
    """Normalise the shapes models emit: {"name", "arguments"},
    {"tool"/"tool_name", "args"/"parameters"}, {"function": {...}},
    OpenAI-style arguments given as a JSON string."""
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("function"), dict):
        obj = obj["function"]
    name = obj.get("name") or obj.get("tool") or obj.get("tool_name")
    args = obj.get("arguments", obj.get("args", obj.get("parameters", {})))
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return None
    if not isinstance(name, str) or not name or not isinstance(args, dict):
        return None
    return {"function": {"name": name, "arguments": args}}


def _parse_text_tool_call(text: str) -> list[dict]:
    """Recover tool calls a model wrote into its reply text instead of using
    the native tools API: bare JSON, ```json fences, <tool_call> tags
    (Qwen's template), or a list of calls."""
    if not text:
        return []
    out = []
    for obj in _json_objects(text):
        for item in (obj if isinstance(obj, list) else [obj]):
            call = _as_tool_call(item)
            if call:
                out.append(call)
    return out


def looks_like_tool_call(text: str) -> bool:
    """True if a reply is (or is mostly) a tool call written as text. Such a
    reply must never be shown to the user as an answer."""
    t = (text or "").strip()
    if not t:
        return False
    if "<tool_call>" in t:
        return True
    # Any key models use for a call's arguments. llama3.2:3b wrote a
    # generate_document call with "parameters", cut off mid-string (invalid
    # JSON, so unparseable) - it must still never be shown as an answer.
    if '"name"' in t and any(k in t for k in ('"arguments"', '"parameters"',
                                              '"args"')):
        return True
    calls = _parse_text_tool_call(t)
    return bool(calls) and len(t) < 600


def normalise_tool_calls(reply: dict) -> list[dict]:
    """Return [{'name':..., 'arguments': {...}}] regardless of how it arrived."""
    calls = []
    for tc in reply.get("tool_calls") or []:
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {"_raw": args}
        calls.append({"name": fn.get("name"), "arguments": args or {},
                      "via": "native"})
    if not calls:
        for tc in _parse_text_tool_call(reply.get("content", "")):
            fn = tc["function"]
            calls.append({"name": fn["name"], "arguments": fn["arguments"],
                          "via": "text-fallback"})
    return [c for c in calls if c.get("name")]


def supports_native_tools(model: str | None = None) -> dict:
    """Day-1/Day-2 smoke test: does this model really do tool calling?

    Returns a verdict you can show in the UI, so nobody has to guess.
    """
    model = model or chat_model()
    tools = [{
        "type": "function",
        "function": {
            "name": "get_equipment_status",
            "description": "Get the live running status of a tagged item of "
                           "plant equipment.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tag": {"type": "string",
                            "description": "Equipment tag, e.g. P-2104B"},
                },
                "required": ["tag"],
            },
        },
    }]
    msgs = [
        {"role": "system", "content": "You are a plant assistant. When a tool "
                                      "can answer the question, call it."},
        {"role": "user", "content": "Is pump P-2104B running right now?"},
    ]
    try:
        reply = chat(msgs, model=model, tools=tools)
    except LLMError as exc:
        return {"model": model, "native": False, "fallback": False,
                "ok": False, "detail": str(exc)}
    calls = normalise_tool_calls(reply)
    native = any(c["via"] == "native" for c in calls)
    fallback = bool(calls) and not native
    got_tag = any(str(c["arguments"].get("tag", "")).upper().replace(" ", "")
                  == "P-2104B" for c in calls)
    return {
        "model": model,
        "native": native,
        "fallback": fallback,
        "ok": bool(calls),
        "correct_arguments": got_tag,
        "calls": calls,
        "tokens_per_s": reply["tokens_per_s"],
        "elapsed_s": reply["elapsed_s"],
        "detail": ("Native tool calling works." if native else
                   "No native tool call; the text fallback recovered one."
                   if fallback else
                   "Model did not call the tool. Try a different model."),
        "raw_content": reply["content"][:400],
    }


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------
def embed(texts: list[str], *, model: str | None = None,
          batch: int = 16) -> list[list[float]]:
    """Embed a list of strings. Runs on whatever device Ollama chooses; the
    model is small enough for CPU, which keeps VRAM free for the chat model."""
    model = model or embed_model()
    if not model:
        raise LLMError(
            f"Embedding model not found. Run:  ollama pull {config.EMBED_MODEL}"
        )
    out: list[list[float]] = []
    for i in range(0, len(texts), batch):
        chunk = [t if t.strip() else " " for t in texts[i:i + batch]]
        body: dict[str, Any] = {"model": model, "input": chunk,
                                "keep_alive": config.KEEP_ALIVE}
        if config.EMBED_ON_CPU:
            body["options"] = {"num_gpu": 0}      # keep VRAM for the LLM
        data = _post("/api/embed", body, timeout=config.OLLAMA_TIMEOUT)
        vecs = data.get("embeddings")
        if vecs is None and "embedding" in data:
            vecs = [data["embedding"]]
        if not vecs or len(vecs) != len(chunk):
            raise LLMError(
                f"Embedding call returned {0 if not vecs else len(vecs)} "
                f"vectors for {len(chunk)} inputs."
            )
        out.extend(vecs)
    return out


def embed_one(text: str, *, model: str | None = None) -> list[float]:
    return embed([text], model=model)[0]


# ---------------------------------------------------------------------------
# Vision
# ---------------------------------------------------------------------------
def describe_image(image_path: str | Path, prompt: str | None = None,
                   *, model: str | None = None,
                   free_vram_after: bool = True) -> dict:
    """Send one image to a vision model.

    Loads the vision model alone, then unloads it, so the chat model can come
    back into VRAM afterwards. Slower, but it does not OOM mid-demo.
    """
    import base64

    route = None
    if not model:
        from core import router
        d = router.route("vision", actor="vision")      # audited decision
        model, route = d.model, d.brief()
        if not model:
            return {"ok": False, "text": "", "route": route,
                    "error": d.why}
    p = Path(image_path)
    if not p.exists():
        return {"ok": False, "text": "", "error": f"No such image: {p}"}

    prompt = prompt or (
        "This is an engineering document or drawing from an oil refinery. "
        "Transcribe every piece of text, equipment tag, number and label you "
        "can see, exactly as written. Then describe in two sentences what the "
        "drawing shows. Do not guess at anything you cannot read - write "
        "[unclear] instead."
    )
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    unload_all()
    try:
        data = _post("/api/chat", {
            "model": model,
            "messages": [{"role": "user", "content": prompt, "images": [b64]}],
            "stream": False,
            "keep_alive": config.KEEP_ALIVE,
            "options": _options(temperature=0.05, num_predict=900),
        })
        text = ((data.get("message") or {}).get("content") or "").strip()
        return {"ok": True, "text": text, "model": model,
                "error": None, "route": route}
    except LLMError as exc:
        return {"ok": False, "text": "", "model": model, "error": str(exc),
                "route": route}
    finally:
        if free_vram_after:
            unload(model)


# ---------------------------------------------------------------------------
# Benchmark (Person A's deliverable)
# ---------------------------------------------------------------------------
def benchmark(model: str | None = None, runs: int = 3) -> dict:
    """Measure cold and warm latency plus throughput, for the pitch deck."""
    model = model or chat_model()
    prompt = ("In exactly three sentences, explain why a refinery would run a "
              "language model on its own hardware instead of in the cloud.")
    msgs = [{"role": "user", "content": prompt}]
    unload_all()
    samples = []
    for i in range(runs):
        t0 = time.time()
        r = chat(msgs, model=model, manage_vram=(i == 0))
        samples.append({
            "run": i + 1,
            "kind": "cold" if i == 0 else "warm",
            "wall_s": round(time.time() - t0, 2),
            "tokens": r["eval_tokens"],
            "tokens_per_s": r["tokens_per_s"],
        })
    warm = [s for s in samples if s["kind"] == "warm"]
    h = health()
    return {
        "model": model,
        "samples": samples,
        "cold_start_s": samples[0]["wall_s"],
        "warm_mean_s": round(sum(s["wall_s"] for s in warm) / len(warm), 2)
        if warm else None,
        "warm_mean_tps": round(sum(s["tokens_per_s"] for s in warm) / len(warm), 1)
        if warm else None,
        "vram_gb": h.get("vram_in_use_gb"),
        "resident": h.get("resident"),
    }
