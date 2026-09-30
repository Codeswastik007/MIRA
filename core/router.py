"""
core/router.py — pick the right local model for each task.

    classify(text)  -> Classification   what kind of task is this?
    route(task)     -> Decision         which installed model should do it?

Routing, in order:
  1. Requirements. Each task type needs capabilities (TASKS below); the agent
     loop additionally needs native tool calling. A model without them is
     never chosen - not as a fallback, not silently.
  2. Eligibility. Of the registry models (config/models.yaml) that are capable:
     installed in Ollama? fits the memory free right now (RAM / VRAM, minus a
     reserve, plus what sequential loading will reclaim from models Ollama
     already holds)?
  3. Score. quality on the task's dimension + speed x placement, weighted by
     the hardware profile, + small bonuses for the configured preference
     order and for a model already loaded.
  4. Fallback. No eligible model -> the smallest capable INSTALLED model that
     at least fits RAM+VRAM combined ("degraded", said so) -> otherwise no
     model ("unavailable", with what to pull). Installed models that are not
     in the registry are listed but never used: their capabilities are
     unknown.

Every decision (unless it is a status probe) is written to the audit chain
with the task, every candidate and why it was or was not chosen, the chosen
model, the reason and the hardware headroom.
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

import config
from core import hardware, registry

TASKS: dict[str, dict[str, Any]] = {
    "doc_qa": {"label": "Document Q&A", "requires": ("chat",),
               "dim": "reasoning", "pref": "chat"},
    "summarize": {"label": "Summarisation / drafting", "requires": ("chat",),
                  "dim": "chat", "pref": "chat"},
    "code": {"label": "Code generation", "requires": ("code",),
             "dim": "code", "pref": "code"},
    "calculation": {"label": "Calculation", "requires": ("code",),
                    "dim": "code", "pref": "code"},
    "extraction": {"label": "Extraction", "requires": ("chat",),
                   "dim": "reasoning", "pref": "chat"},
    "vision": {"label": "Vision (scan / drawing / photo)",
               "requires": ("vision",), "dim": "vision", "pref": "vision"},
    "embed": {"label": "Embeddings", "requires": ("embed",), "dim": "embed",
              "pref": "embed"},
    # Comparing two revisions of a drawing is deterministic (core/revdiff.py)
    # and run by a tool. The model only has to call it and relay the result,
    # so this needs a tool-calling chat model - never a vision model.
    "drawing_diff": {"label": "Drawing revision comparison",
                     "requires": ("chat",), "dim": "reasoning",
                     "pref": "chat"},
}
# Other names callers use for a task type.
TASK_ALIASES = {"drafting": "summarize"}
# When two task types score the same, the more specific one wins.
_TIE_ORDER = ["drawing_diff", "vision", "code", "calculation", "extraction",
              "summarize", "doc_qa"]
_PLACEMENT_SPEED = {"resident": 1.0, "gpu": 1.0, "resident-split": 0.6,
                    "gpu+cpu": 0.6, "cpu": 0.45}
# Placements where every layer is on the GPU. The router prefers these over
# anything that splits across GPU+RAM (a 7B model split on a 6 GB laptop GPU
# answered in 95 s) unless no capable model fits fully.
_FULL_GPU = {"resident", "gpu"}

# What Ollama's /api/tags "capabilities" mean in registry terms.
_OLLAMA_CAPS = {"completion": {"chat", "reasoning", "code"},
                "tools": {"tools"}, "vision": {"vision"},
                "embedding": {"embed"}}


def effective_capabilities(spec: registry.ModelSpec,
                           ollama_caps: list[str] | None
                           ) -> tuple[frozenset[str], list[str]]:
    """The registry's capabilities, corrected by what Ollama reports for the
    installed model. Ollama is authoritative on tool calling: a model whose
    template has no tool support cannot be driven by the agent however the
    registry describes it, and one that has it gains the capability.
    Returns (capabilities, notes about any disagreement)."""
    if not ollama_caps:
        return spec.capabilities, []
    supported: set[str] = set()
    for c in ollama_caps:
        supported |= _OLLAMA_CAPS.get(c, set())
    eff = (set(spec.capabilities) & supported) | \
        ({"tools"} if "tools" in ollama_caps else set())
    notes = [f"registry lists {c} but Ollama does not report it"
             for c in sorted(set(spec.capabilities) - eff)]
    notes += [f"Ollama reports {c}; registry does not list it"
              for c in sorted(eff - set(spec.capabilities))]
    return frozenset(eff), notes


# ---------------------------------------------------------------------------
# Classification (deterministic rules first)
# ---------------------------------------------------------------------------
_RULES: dict[str, list[tuple[str, float]]] = {
    # "Compare these drawing revisions", "what changed between Rev A and Rev
    # B of PID-CDU2-007", "diff the two P&IDs". Weighted to beat the vision
    # words these requests also contain, even with an image attached.
    "drawing_diff": [
        (r"\b(compare|comparison|diff|difference|differences|what changed|"
         r"changes? between|redline)\b[^.?!]{0,60}\b(revisions?|revs?|"
         r"drawings?|p&ids?|pids?|sheets?)\b", 12),
        (r"\brev(ision)?\.?\s*[a-z0-9]{1,2}\b[^.?!]{0,30}\b(to|and|vs\.?|"
         r"versus|against)\s+rev(ision)?\.?\s*[a-z0-9]{1,2}\b", 6),
        (r"\b(draft|raise|prepare|write)\b[^.?!]{0,30}\bmoc\b[^.?!]{0,60}"
         r"\b(revision|drawing|p&id|diff|change ?list)\b", 12),
    ],
    "code": [
        # An explicit request for code outranks the maths words it contains
        # ("write a function to compute the average" is code generation).
        (r"\b(write|generate|give me|create|implement)\b[^.?!]{0,40}\b(python|"
         r"code|function|script|regex|class|snippet)\b", 8),
        (r"\b(python|javascript|sql)\b", 2), (r"```", 3),
        (r"\bdef \w+\(", 3), (r"\b(unit test|bug in|refactor)\b", 2),
    ],
    # Calculation is scored on a copy of the text with document IDs,
    # equipment tags and dates masked out, and only counts when there is
    # calculation INTENT (_CALC_INTENT). "INC-2026-0042" is not 2026 - 0042.
    "calculation": [
        (r"\b(calculate|compute|work out|estimate|size|sizing|"
         r"determine the (rate|flow|size|value))\b", 4),
        (r"\b(average|mean|median|std|standard deviation|slope|trend line|"
         r"regression|percent(age)?|ratio|sum of|total of|rate of change)\b", 3),
        (r"\bhow many (days|hours|weeks|months|minutes)\b", 3),
        (r"\bconvert\b[^?!]{0,40}\b(to|into|in)\b", 3),   # "7.1 mm/s to"
        (r"\bhow much\b", 2),
        (r"\b(formula|equation)\b", 2),
        # Arithmetic between standalone numbers; a minus needs spaces around
        # it so a range or ID is never read as a subtraction.
        (r"(?<![\w.-])\d+(\.\d+)?\s*(?:[+*/x×]|\s-\s)\s*\d+(\.\d+)?"
         r"(?![\w-])", 2),
        (r"\b\d+(\.\d+)?\s*(mm/s|kw|mw|bar|psi|m3/h|m³/h|kg|tonnes?|"
         r"litres?|l/min|degc|°c|rpm|%)", 1),
    ],
    "summarize": [
        (r"\bsummari[sz]e|\bsummary\b|\boverview\b|\btl;?dr\b", 4),
        (r"\b(draft|write|prepare|create|make|produce|generate)\b[^.?!]{0,40}"
         r"\b(report|memo|e-?mail|briefing|note|letter|deck|presentation|"
         r"slides?|word|docx|excel|xlsx|workbook|spreadsheet|pptx|pdf|"
         r"chart)\b", 4),
        (r"\b(rewrite|rephrase|condense)\b", 3),
    ],
    "extraction": [
        (r"\b(extract|pull out|tabulate|fill in)\b", 4),
        (r"\b(list|give me) (all|every)\b", 3),
        (r"\bevery (document|work order|tag|action)\b", 3),
        (r"\b(as|in|into) (json|a table|csv)\b", 3),
        (r"\b(which|what) (fields|values)\b", 2),
    ],
    "vision": [
        (r"\b(this|the attached|attached|uploaded) (image|photo|picture|"
         r"scan|drawing)\b", 4),
        (r"\b(photo|picture|image|p&id|drawing|diagram|schematic|"
         r"handwrit\w*|scanned)\b", 2),
    ],
    "doc_qa": [
        (r"^(what|which|who|when|where|why|how|is|are|was|were|does|do|did|"
         r"can|should|has|have)\b", 2),
        (r"\b[A-Z]{1,6}-[A-Z0-9]{2,8}(-\d{2,4})?[A-Z]?\b", 1),
        (r"\b(sop|procedure|incident|work order|hazop|moc|circular|"
         r"permit|limit|according to)\b", 1),
    ],
}
_COMPILED = {t: [(re.compile(p, re.I), w) for p, w in rules]
             for t, rules in _RULES.items()}

# Words that mean "please calculate something". Without one of these, digits,
# units and arithmetic-looking strings never make a request a Calculation.
_CALC_INTENT = re.compile(
    r"\b(calculate|compute|work out|estimate|size|sizing|determine the "
    r"(rate|flow|size|value)|average|mean|median|std|standard deviation|"
    r"slope|trend line|regression|percent(age)?|ratio|sum of|total of|"
    r"rate of change|how many (days|hours|weeks|months|minutes)|how much|"
    r"convert|formula|equation)\b", re.I)

# Document IDs (INC-2026-0042, MOC-2026-0087, SOP-CDU2-014, WO-26-15118),
# equipment tags (P-2104B, PSV-2141) and dates, masked before the
# calculation rules run.
_IDENTIFIER_RE = re.compile(
    r"\b[A-Z][A-Z0-9]{0,9}(?:-[A-Z0-9]+)+\b"            # IDs and tags
    r"|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b"  # dates
    r"|\b(19|20)\d{2}\b",                              # years
    re.I)


def _mask_identifiers(text: str) -> str:
    return _IDENTIFIER_RE.sub(" ID ", text or "")


@dataclass
class Classification:
    task: str
    scores: dict[str, float]
    matched: dict[str, list[str]]
    method: str                 # "rules" | "rules+llm-tiebreak" | "given"
    reason: str

    def as_dict(self) -> dict:
        return asdict(self)


def classify(text: str, *, has_image: bool = False,
             tiebreak=None) -> Classification:
    """Rule-based task classification. `tiebreak(text, tied_tasks)` is an
    optional callable (a small local model) consulted ONLY when the top
    rule scores tie; it may only choose among the tied tasks."""
    text = text or ""
    scores: dict[str, float] = {t: 0.0 for t in _TIE_ORDER}
    matched: dict[str, list[str]] = {t: [] for t in _TIE_ORDER}
    masked = _mask_identifiers(text)
    for task, rules in _COMPILED.items():
        subject = masked if task == "calculation" else text
        for rx, w in rules:
            m = rx.search(subject)
            if m:
                scores[task] += w
                matched[task].append(m.group(0)[:40])
    if scores["calculation"] and not _CALC_INTENT.search(masked):
        # Numbers, units or a formula alone are not a request to calculate.
        matched["doc_qa"] += [f"numbers without calculation intent: "
                              f"{m}" for m in matched["calculation"][:1]]
        scores["calculation"] = 0.0
        matched["calculation"] = []
    if scores["drawing_diff"]:
        # A revision comparison is done by core/revdiff.py, not by reading
        # the drawings with a vision model - attached or not.
        scores["vision"] = 0
        matched["vision"] = []
    elif has_image:
        scores["vision"] += 10
        matched["vision"].append("<image attached>")
    else:
        # Without an actual image, a question ABOUT a drawing or scan is
        # answered from its indexed (OCR'd) text: that is document Q&A, and
        # it needs a tool-calling chat model, not a vision model.
        if scores["vision"]:
            scores["doc_qa"] += scores["vision"]
            matched["doc_qa"] += [f"about a {m}" for m in matched["vision"]]
            scores["vision"] = 0
    if not any(scores.values()):
        scores["doc_qa"] = 1.0
        matched["doc_qa"].append("<default>")

    top = max(scores.values())
    tied = [t for t in _TIE_ORDER if scores[t] == top]
    method = "rules"
    if len(tied) > 1 and tiebreak is not None:
        pick = tiebreak(text, tied)
        if pick in tied:
            tied = [pick]
            method = "rules+llm-tiebreak"
    task = tied[0]
    reason = (f"{TASKS[task]['label']}: matched "
              + (", ".join(repr(m) for m in matched[task][:3]) or "defaults")
              + (f" (tie with {', '.join(t for t in tied[1:])} broken by "
                 f"priority)" if len(tied) > 1 else ""))
    return Classification(task=task, scores=scores, matched=matched,
                          method=method, reason=reason)


def llm_tiebreak(text: str, tied: list[str]) -> str | None:
    """Ask the small tiebreak model to choose among tied task types. Only
    used when config.ROUTER_LLM_TIEBREAK is on and the model is installed."""
    from core import llm
    reg = registry.load()
    state = _ollama_state()
    spec = reg.get(config.ROUTER_TIEBREAK_MODEL)
    installed = _installed_names(reg, state["models"]).get(spec.tag) \
        if spec else None
    if not installed:
        return None
    opts = ", ".join(tied)
    try:
        r = llm.chat([{"role": "user", "content":
                       f"Classify this request as exactly one of: {opts}.\n"
                       f"Request: {text}\nAnswer with the single word only."}],
                     model=installed, num_predict=8, temperature=0.0,
                     manage_vram=False)
    except Exception:  # noqa: BLE001
        return None
    word = (r.get("content") or "").strip().lower()
    return next((t for t in tied if t in word), None)


# ---------------------------------------------------------------------------
# Ollama state (cached briefly: several routing calls per agent step)
# ---------------------------------------------------------------------------
_STATE_CACHE: dict[str, Any] = {"t": 0.0, "v": None}
STATE_TTL_S = 3.0


def _ollama_state(health: dict | None = None) -> dict:
    if health is not None:
        return {"reachable": bool(health.get("reachable")),
                "models": list(health.get("models") or []),
                "resident": list(health.get("resident") or []),
                "details": health.get("model_details") or []}
    now = time.time()
    if _STATE_CACHE["v"] is not None and now - _STATE_CACHE["t"] < STATE_TTL_S:
        return _STATE_CACHE["v"]
    from core import llm
    h = llm.health()
    v = _ollama_state(h)
    _STATE_CACHE.update(t=now, v=v)
    return v


def invalidate_cache() -> None:
    _STATE_CACHE.update(t=0.0, v=None)


def _installed_names(reg: registry.Registry, installed: list[str]
                     ) -> dict[str, str]:
    """registry tag -> the installed Ollama name for it. When a model is
    installed under both its tag and an alias (qwen2.5:7b-instruct and
    qwen2.5:7b are the same weights), the tag wins, so one name is used
    everywhere and Ollama never loads the same weights twice."""
    out: dict[str, str] = {}
    for name in sorted(installed, key=lambda n: (
            not (reg.match_installed(n) and reg.match_installed(n).tag == n),
            n)):
        spec = reg.match_installed(name)
        if spec and spec.tag not in out:
            out[spec.tag] = name
    return out


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------
@dataclass
class Decision:
    task: str
    task_label: str
    model: str | None               # installed Ollama name to call, or None
    spec_tag: str | None
    status: str                     # "ok" | "degraded" | "unavailable"
    placement: str | None
    why: str                        # one line for the UI
    reason: str                     # full sentence for the audit trail
    candidates: list[dict]
    headroom: dict
    profile: str
    requires: list[str]
    classification: dict | None = None
    forced: str | None = None
    unregistered_installed: list[str] = field(default_factory=list)
    suggestion: str | None = None

    def brief(self) -> dict:
        return {"task": self.task, "task_label": self.task_label,
                "model": self.model, "status": self.status, "why": self.why,
                "placement": self.placement}

    def as_dict(self) -> dict:
        return asdict(self)


def _preference_order(reg: registry.Registry, pref_key: str) -> list[str]:
    pins = {"chat": [config.CHAT_MODEL, *config.CHAT_MODEL_FALLBACKS],
            "vision": [config.VISION_MODEL, *config.VISION_MODEL_FALLBACKS],
            "embed": [config.EMBED_MODEL]}.get(pref_key, [])
    order: list[str] = []
    for name in [*pins, *reg.preferences.get(pref_key, [])]:
        spec = reg.get(name)
        if spec and spec.tag not in order:
            order.append(spec.tag)
    return order


def _placement(spec: registry.ModelSpec, head: dict,
               resident: dict[str, bool], has_gpu: bool
               ) -> tuple[str | None, str]:
    """resident: registry tag -> True if that loaded model is fully on GPU."""
    if spec.tag in resident:
        return (("resident", "already loaded, fully on GPU")
                if resident[spec.tag] else
                ("resident-split", "already loaded, split across GPU+RAM"))
    reclaim_ram = head["ollama_held_ram_gb"] if head["sequential_loading"] \
        else 0.0
    reclaim_vram = head["ollama_held_vram_gb"] if head["sequential_loading"] \
        else 0.0
    ram = head["ram_available_gb"] + reclaim_ram - head["reserve_ram_gb"]
    vram = (head["vram_free_gb"] + reclaim_vram - head["reserve_vram_gb"]
            if has_gpu else 0.0)
    if has_gpu and spec.vram_gb <= vram:
        return "gpu", f"fits on GPU ({spec.vram_gb:g} of {vram:.1f} GB free)"
    if spec.ram_gb <= ram:
        return "cpu", f"fits in RAM ({spec.ram_gb:g} of {ram:.1f} GB free)"
    if has_gpu and spec.ram_gb <= ram + max(vram, 0):
        return "gpu+cpu", (f"fits split across GPU+RAM ({spec.ram_gb:g} of "
                           f"{ram + max(vram, 0):.1f} GB free)")
    return None, (f"needs {spec.ram_gb:g} GB, only {max(ram, 0):.1f} GB RAM"
                  + (f" + {max(vram, 0):.1f} GB VRAM" if has_gpu else "")
                  + " free")


def route(task: str, *, need_tools: bool = False,
          classification: Classification | None = None,
          force: str | None = None, health: dict | None = None,
          log: bool = True, actor: str = "router") -> Decision:
    """Choose the model for `task`. Never raises for a routing outcome:
    'unavailable' is a Decision too."""
    task = TASK_ALIASES.get(task, task)
    if task not in TASKS:
        raise ValueError(f"Unknown task type '{task}'")
    t = TASKS[task]
    requires = list(t["requires"]) + (["tools"] if need_tools else [])
    reg = registry.load()
    hw = hardware.detect()
    state = _ollama_state(health)
    resident_names = [m.get("name") for m in state["resident"]]
    head = hardware.headroom(state["resident"])
    installed = _installed_names(reg, state["models"]) \
        if state["reachable"] else {}
    resident: dict[str, bool] = {}
    for m in state["resident"]:
        spec_r = reg.match_installed(m.get("name") or "")
        if spec_r:
            size, vram = m.get("size_gb") or 0, m.get("vram_gb") or 0
            resident[spec_r.tag] = vram > 0 and vram >= size - 0.05
    ollama_caps = {d.get("name"): d.get("capabilities")
                   for d in state.get("details") or []}
    unregistered = sorted(n for n in state["models"]
                          if not reg.match_installed(n))
    weights = hardware.PROFILE_WEIGHTS[hw.profile]
    prefs = _preference_order(reg, t["pref"])
    has_gpu = hw.gpu_name is not None

    candidates: list[dict] = []
    for spec in reg.models:
        inst = installed.get(spec.tag)
        caps, cap_notes = effective_capabilities(
            spec, ollama_caps.get(inst) if inst else None)
        missing = [c for c in requires if c not in caps]
        placement, fit_note = _placement(spec, head, resident, has_gpu)
        c = {"tag": spec.tag, "installed_as": inst,
             "capable": not missing, "missing": missing,
             "capabilities": sorted(caps), "capability_notes": cap_notes,
             "full_gpu": placement in _FULL_GPU,
             "fits": placement is not None, "placement": placement,
             "fit_note": fit_note, "quality": spec.score_for(t["dim"]),
             "speed": spec.speed, "score": None, "rejected_because": None}
        if missing:
            c["rejected_because"] = f"cannot do {'/'.join(missing)}"
        elif not c["installed_as"]:
            c["rejected_because"] = "not installed"
        elif force and spec.tag != (reg.get(force).tag if reg.get(force)
                                    else force):
            c["rejected_because"] = "not the forced model"
        elif placement is None:
            c["rejected_because"] = f"does not fit memory now: {fit_note}"
        if c["capable"] and c["installed_as"]:
            bonus = 0.0
            if spec.tag in prefs:
                bonus += 0.6 * (1 - prefs.index(spec.tag) / max(len(prefs), 1))
            if placement in ("resident", "resident-split"):
                bonus += 0.3
            c["score"] = round(
                weights["quality"] * c["quality"]
                + weights["speed"] * spec.speed
                * _PLACEMENT_SPEED.get(placement or "cpu", 0.3) + bonus, 3)
        candidates.append(c)

    def pick(pool):
        return max(pool, key=lambda c: (c["score"],
                                        -prefs.index(c["tag"])
                                        if c["tag"] in prefs else -99))

    eligible = [c for c in candidates if c["rejected_because"] is None]
    status, chosen = "ok", None
    if force:
        fspec = reg.get(force)
        forced_c = next((c for c in candidates
                         if fspec and c["tag"] == fspec.tag), None)
        if forced_c is None:
            status, reason = "unavailable", (
                f"forced model '{force}' is not in the registry")
        elif not forced_c["capable"]:
            status, reason = "unavailable", (
                f"forced model {forced_c['tag']} cannot do "
                f"{t['label']} (missing {', '.join(forced_c['missing'])})")
        elif not forced_c["installed_as"]:
            status, reason = "unavailable", (
                f"forced model {forced_c['tag']} is not installed")
        else:
            chosen = forced_c
            status = "ok" if forced_c["fits"] else "degraded"
            reason = (f"forced to {forced_c['tag']} for evaluation; "
                      f"{forced_c['fit_note']}")
    elif eligible:
        full = [c for c in eligible if c["full_gpu"]]
        pool = full or eligible
        chosen = pick(pool)
        others = len(pool) - 1
        where = ("that fit fully in VRAM" if full else
                 "that fit memory (none fits fully in VRAM, so this one "
                 "splits across GPU+RAM and will be slower)"
                 if has_gpu else "that fit in RAM")
        reason = (f"best {t['dim']} score ({chosen['quality']:g}/10) for "
                  f"{t['label']} among {others + 1} installed capable model"
                  f"{'s' if others else ''} {where}; {chosen['fit_note']}"
                  f"; profile {hw.profile}")
        skipped = [c["tag"] for c in eligible
                   if full and not c["full_gpu"]]
        if skipped:
            reason += (f"; passed over {', '.join(skipped)} because it would "
                       f"split across GPU+RAM")
    else:
        tight = [c for c in candidates if c["capable"] and c["installed_as"]]
        if tight:
            # Smallest first; among equal sizes, the better one for the task.
            chosen = min(tight, key=lambda c: (reg.get(c["tag"]).ram_gb,
                                               -(c["score"] or 0)))
            status = "degraded"
            reason = (f"no installed {t['label']}-capable model fits free "
                      f"memory; using the smallest capable one "
                      f"({chosen['fit_note']}) - expect it to be slow or to "
                      f"push other models out")
        else:
            status = "unavailable"
            reason = (f"no installed model can do {t['label']}"
                      + ("" if state["reachable"] else
                         " (Ollama is not reachable)"))

    suggestion = None
    if chosen is None:
        best = recommend(task, need_tools=need_tools, hw=hw, reg=reg)
        if best:
            suggestion = f"ollama pull {best.tag}  ({best.download_gb:g} GB)"
            reason += f"; suggest: {suggestion}"

    model = chosen["installed_as"] if chosen else None
    why = (f"{chosen['tag']} — {reason}" if chosen else reason)
    if len(why) > 180:
        why = why[:177] + "..."
    decision = Decision(
        task=task, task_label=t["label"], model=model,
        spec_tag=chosen["tag"] if chosen else None, status=status,
        placement=chosen["placement"] if chosen else None,
        why=why, reason=reason, candidates=candidates, headroom=head,
        profile=hw.profile, requires=requires,
        classification=classification.as_dict() if classification else None,
        forced=force, unregistered_installed=unregistered,
        suggestion=suggestion)
    if log:
        from core import audit
        audit.log("router.decision", {
            "task": task, "model": model, "status": status,
            "reason": reason, "requires": requires, "forced": force,
            "profile": hw.profile, "headroom": head,
            "classification": ({"task": classification.task,
                                "method": classification.method,
                                "reason": classification.reason,
                                "scores": classification.scores}
                               if classification else None),
            "candidates": [{k: c[k] for k in ("tag", "installed_as",
                                              "capable", "fits", "score",
                                              "rejected_because")}
                           for c in candidates],
            "unregistered_installed": unregistered,
        }, actor=actor)
    return decision


def hardware_fit(spec: registry.ModelSpec, hw: hardware.Hardware) -> str:
    """How a model would run on this machine's TOTAL memory (not what is
    free right now): 'gpu' (entirely in VRAM - fast), 'cpu' (in RAM, leaving
    room for the OS and app - usable but slow; 'gpu+cpu' when a GPU exists
    but the model has to split across it and RAM), or 'too big'."""
    if hw.gpu_name and spec.vram_gb <= hw.vram_total_gb - \
            config.ROUTER_RESERVE_VRAM_GB:
        return "gpu"
    if spec.ram_gb <= hw.ram_total_gb * 0.6:
        return "gpu+cpu" if hw.gpu_name else "cpu"
    return "too big"


def recommend(task: str, *, need_tools: bool = False,
              hw: hardware.Hardware | None = None,
              reg: registry.Registry | None = None
              ) -> registry.ModelSpec | None:
    """The registry model to pull for `task` on this hardware: the best one
    that runs fully on the GPU; if none does, the best that fits in RAM."""
    hw = hw or hardware.detect()
    reg = reg or registry.load()
    t = TASKS[task]
    requires = list(t["requires"]) + (["tools"] if need_tools else [])
    capable = [s for s in reg.models if s.can(*requires)]
    for tier in ("gpu", "gpu+cpu", "cpu"):
        pool = [s for s in capable if hardware_fit(s, hw) == tier]
        if pool:
            return max(pool, key=lambda s: (s.score_for(t["dim"]), s.speed,
                                            -s.download_gb))
    return None


def route_request(text: str, *, need_tools: bool = False,
                  has_image: bool = False, log: bool = True,
                  actor: str = "router") -> Decision:
    """classify() then route(), with the optional small-model tiebreak."""
    tb = llm_tiebreak if config.ROUTER_LLM_TIEBREAK else None
    cls = classify(text, has_image=has_image, tiebreak=tb)
    return route(cls.task, need_tools=need_tools, classification=cls,
                 log=log, actor=actor)
