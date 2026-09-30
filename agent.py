"""
agent.py — the reasoning loop: LLM + tools + a human approval gate + an audit
trail. This sits one level above core/ and is what app.py talks to.

The loop itself is deliberately small. Each turn:

  1. Send the conversation + tool schemas to llm.chat().
  2. llm.normalise_tool_calls() tells us if the model wants to call a tool,
     whether it used Ollama's native tools API or we had to recover a JSON
     block from plain text - the agent does not need to care which.
  3. If no tool call: that is the final answer, we stop.
  4. If there IS a tool call: if the tool is marked requires_approval (writing
     a file, running code), we STOP and hand control back to app.py, which
     shows the person an Approve/Reject button. Nothing runs until they click.
     This pause is not a UI nicety - it is the second demo differentiator
     alongside the air-gap guard, and it is real: no code executes and no file
     is written between "the model asked" and "a human said yes".
  5. Otherwise (a read-only search tool) we just run it and loop again.

MAX_AGENT_STEPS (config.py) bounds how many turns this can take, so a model
that gets stuck calling tools in a loop cannot spin forever - it stops and
says so instead.

Because Streamlit reruns the whole script on every interaction, an Agent
instance is meant to be created once per session and kept in
st.session_state. Calling ask() / approve() / reject() mutates it in place
and returns a list of "events" describing what just happened, which app.py
renders. Nothing here imports streamlit - this file has no idea what the UI
looks like, on purpose.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import config
from core import (audit, chatstore, drawings, kb, llm, outputs, rbac,
                  sandbox)

# ---------------------------------------------------------------------------
# Tool schemas (the JSON-schema shape Ollama's /api/chat tools field expects)
# ---------------------------------------------------------------------------
_SCHEMA_SEARCH = {
    "type": "function",
    "function": {
        "name": "search_knowledge_base",
        "description": (
            "Search the MRPL document corpus (SOPs, maintenance logs, "
            "inspection checklists, incident reports) for passages relevant "
            "to a question. Always use this before answering a factual "
            "question about plant documents, equipment or procedures."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What to search for - plain language, an "
                                   "equipment tag, or a document id.",
                },
                "k": {
                    "type": "integer",
                    "description": "How many passages to return. Omit for "
                                   "the default; raise it for a broad "
                                   "question spanning several documents.",
                },
                "doc_filter": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Restrict the search to these document "
                                   "ids, if the person named one.",
                },
            },
            "required": ["query"],
        },
    },
}

_SCHEMA_DOSSIER = {
    "type": "function",
    "function": {
        "name": "get_equipment_dossier",
        "description": (
            "Get everything the corpus says about one tagged item of "
            "equipment (e.g. P-2104B, PSV-2141), pulled from every document "
            "that mentions it. Use this instead of search_knowledge_base "
            "when the question is clearly about a specific tag."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tag": {"type": "string", "description": "The equipment tag."},
            },
            "required": ["tag"],
        },
    },
}

_SCHEMA_LIST_DOCS = {
    "type": "function",
    "function": {
        "name": "list_documents",
        "description": "List every document currently in the knowledge "
                       "base, with its id, title and type. Use this when the "
                       "person asks what documents exist or seems unsure "
                       "what to ask about.",
        "parameters": {"type": "object", "properties": {}},
    },
}

_SCHEMA_LIST_TAGS = {
    "type": "function",
    "function": {
        "name": "list_equipment_tags",
        "description": "List equipment tags known to the corpus and how "
                       "often each is mentioned. Use this when the person "
                       "is not sure of the exact tag they mean.",
        "parameters": {"type": "object", "properties": {}},
    },
}

_SCHEMA_SANDBOX = {
    "type": "function",
    "function": {
        "name": "run_python_calculation",
        "description": (
            "Run a short, sandboxed Python calculation - arithmetic, "
            "statistics, unit conversion, trend fitting. Use this instead of "
            "computing the answer yourself: a number you cannot audit is a "
            "number a plant engineer should not trust, and language models "
            "get arithmetic wrong more often than they let on. Assign your "
            "final answer to a variable named result. Pauses for a human's "
            "approval before it runs."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Python source. Assign the answer to "
                                   "`result`. Only a safe subset of the "
                                   "standard library plus numpy, pandas and "
                                   "matplotlib is available - no files, "
                                   "network or subprocesses.",
                },
                "data": {
                    "type": "object",
                    "description": "Optional JSON-serialisable data made "
                                   "available to the code as a variable "
                                   "named DATA.",
                },
            },
            "required": ["code"],
        },
    },
}

_SCHEMA_DOCUMENT = {
    "type": "function",
    "function": {
        "name": "generate_document",
        "description": (
            "Generate a Word, PDF or PowerPoint file from an answer, stamped "
            "with a provenance block (question, model, sources cited, audit "
            "chain hash). Only call this when the person clearly asks for a "
            "document, report, file, or something to save or share - not "
            "for an ordinary chat answer. Pauses for a human's approval "
            "before it writes to disk."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "format": {"type": "string", "enum": ["docx", "pdf", "pptx"]},
                "title": {"type": "string"},
                "content_markdown": {
                    "type": "string",
                    "description": "The document body in simple markdown: "
                                   "'#'/'##' headings, '**bold**', '-' "
                                   "bullets. Keep citations in square "
                                   "brackets exactly as given to you.",
                },
                "question": {
                    "type": "string",
                    "description": "Optional. Defaults to the question the "
                                   "person just asked.",
                },
            },
            "required": ["format", "title", "content_markdown"],
        },
    },
}

_SCHEMA_XLSX = {
    "type": "function",
    "function": {
        "name": "generate_spreadsheet",
        "description": (
            "Generate an Excel file from a table of data, with an optional "
            "line chart and a Provenance sheet. Pauses for a human's "
            "approval before it writes to disk."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "table": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "A list of row objects (column name -> "
                                   "value), or a list of lists with the "
                                   "header as the first row.",
                },
                "chart": {
                    "type": "object",
                    "description": "Optional: {\"x\": \"Column name\", "
                                   "\"y\": [\"Col A\", \"Col B\"], "
                                   "\"title\": \"...\"}",
                },
                "notes": {"type": "string"},
            },
            "required": ["title", "table"],
        },
    },
}

_SCHEMA_CHART = {
    "type": "function",
    "function": {
        "name": "generate_chart",
        "description": (
            "Generate a publication-quality PNG chart (line or bar), "
            "optionally with horizontal limit lines (e.g. alert / trip "
            "thresholds) - this is what makes a vibration or throughput "
            "chart mean something rather than just plotting numbers. "
            "Pauses for a human's approval before it writes to disk."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "x": {
                    "type": "array", "items": {},
                    "description": "Category or x-axis values.",
                },
                "series": {
                    "type": "object",
                    "description": "Map of series name -> list of numbers, "
                                   "the same length as x.",
                },
                "y_label": {"type": "string"},
                "x_label": {"type": "string"},
                "kind": {"type": "string", "enum": ["line", "bar"]},
                "hlines": {
                    "type": "array", "items": {"type": "object"},
                    "description": "Optional limit lines, e.g. "
                                   "[{\"y\": 7.1, \"label\": \"Alert\", "
                                   "\"color\": \"#B3261E\"}]",
                },
            },
            "required": ["title", "x", "series"],
        },
    },
}


_SCHEMA_COMPARE = {
    "type": "function",
    "function": {
        "name": "compare_drawing_revisions",
        "description": (
            "Compare two revisions of the same drawing (e.g. a P&ID Rev A and "
            "Rev B) and list what changed: added, removed and modified items "
            "with their tags, plus a redlined overlay. The comparison is "
            "deterministic (image alignment and pixel difference, text layer "
            "or OCR for tags); use it for ANY request to compare drawing "
            "revisions - never describe drawing changes yourself. If it "
            "refuses (poor alignment, different drawing numbers), report the "
            "reason exactly as given. Pauses for a human's approval before "
            "it writes the overlay files."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "rev_a": {"type": "string",
                          "description": "File name of the older revision, "
                                         "e.g. PID-CDU2-007_RevA.pdf"},
                "rev_b": {"type": "string",
                          "description": "File name of the newer revision, "
                                         "e.g. PID-CDU2-007_RevB.pdf"},
            },
            "required": ["rev_a", "rev_b"],
        },
    },
}

_SCHEMA_MOC = {
    "type": "function",
    "function": {
        "name": "draft_moc_from_revision_diff",
        "description": (
            "Write a DRAFT Management of Change request (Word) from a "
            "drawing comparison: every change with a redline thumbnail, the "
            "affected tags, HAZOP screening prompts, documents to update, "
            "required reviews and cited procedure clauses. Pass the "
            "changelist file name returned by compare_drawing_revisions. "
            "Pauses for a human's approval before it writes the file."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "changelist": {"type": "string",
                               "description": "The 'changelist' value from "
                                              "compare_drawing_revisions."},
            },
            "required": ["changelist"],
        },
    },
}


# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------
def _system_prompt(role: str = "operator") -> str:
    restricted = [what for p, what in (
        ("tool.run_code", "run calculations"),
        ("tool.generate_files", "create files (Word, PDF, PowerPoint, "
                                "Excel, charts)"),
        ("tool.drawings", "compare drawing revisions or draft MOC requests")
    ) if not rbac.can(role, p)]
    limits = ""
    if restricted:
        limits = ("\n\nThe person you are helping has the " + role + " role, "
                  "which is not permitted to: " + "; ".join(restricted) + ". "
                  "Those tools are not available to you. If they ask for a "
                  "calculation or a file, say that an operator or "
                  "administrator can produce it, and do not work out new "
                  "numbers yourself - quote only values from the sources.")
    return textwrap.dedent(f"""
        You are the {config.APP_NAME}, an on-premise assistant for
        {config.ORG}. You run entirely on this machine - nothing you say or
        do reaches the internet.

        Ground every factual claim in the knowledge base. Before answering a
        question about plant documents, equipment, SOPs, incidents or
        inspections, call search_knowledge_base or get_equipment_dossier.
        Never invent a document number, work order, tag or figure - if you
        cannot find it, say plainly that you could not find it.

        When you state a fact from a source, cite it in square brackets
        exactly as it was given to you by the tool, e.g. [SOP-CDU2-014 p.3].
        Only cite sources a tool actually returned to you in this
        conversation.

        Be specific. Give the exact values the passages contain - readings
        with their units and dates, document, work-order and equipment IDs,
        people's names, costs and durations - copied as written, rather than
        summarising them away. If the passages give several different
        values (e.g. a monthly logged reading and a handheld spot reading),
        say which is which.

        For arithmetic, statistics, unit conversions or trend calculations,
        call run_python_calculation rather than computing it yourself.

        To compare two revisions of a drawing, call
        compare_drawing_revisions with the two file names; to turn its result
        into a draft MOC request, call draft_moc_from_revision_diff with the
        changelist it returned. Report their results as given - in
        particular, a refusal reason word for word.

        Only call generate_document, generate_spreadsheet or generate_chart
        when the person clearly asks for a file, a report, a chart, or
        something to save or share. A plain chat answer is preferred
        otherwise.

        Tools that run code or write a file pause for a human's approval
        before they execute. That is expected behaviour, not a failure -
        wait for the tool result before continuing.
    """).strip() + limits


def _clean_k(k) -> int | None:
    """Models send k as 1, "1", "0", 50 or "all". Fewer than 3 passages
    starves the answer (llama3.2:3b asked for k="1" and k="0" on its first
    live run), and more than 12 floods the context, so clamp."""
    try:
        k = int(float(k))
    except (TypeError, ValueError):
        return None
    if k < 3:
        return None                       # use the default (RETRIEVE_K)
    return min(k, 12)


def _clean_doc_filter(raw) -> tuple[list[str] | None, list[str]]:
    """Returns (filter to apply or None, ids that were dropped). Accepts a
    list, a single id, or a JSON-encoded list as a string ("[]" arrived
    live and filtered out EVERY document). Unknown ids are dropped rather
    than silently returning nothing; an empty filter means no filter."""
    if raw is None or raw == "":
        return None, []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = [raw]
    if not isinstance(raw, list):
        raw = [raw]
    wanted = [str(x).strip() for x in raw if str(x).strip()]
    if not wanted:
        return None, []
    known = {d["doc_id"].upper() for d in kb.documents()}
    keep = [w for w in wanted if w.upper() in known]
    dropped = [w for w in wanted if w.upper() not in known]
    return (keep or None), dropped


def _passage_text(h: dict) -> str:
    text = h.get("text") or ""
    if text.startswith("[") and "\n" in text:      # the chunk header repeats
        text = text.split("\n", 1)[1]              # doc/title/page: drop it
    return text.strip()


def _hits_payload(hits: list[dict], budget: int | None = None) -> dict:
    """Shape kb.search()/kb.search_by_tag() results for the model, and pull
    out the citation strings so the agent can stamp them onto any document it
    later generates.

    Every passage is shortened to fit the tool-result budget. The result used
    to be cut off at MAX_TOOL_RESULT_CHARS as one string, which chopped the
    last passages - often the relevant ones - and left broken JSON."""
    budget = budget or (config.MAX_TOOL_RESULT_CHARS - 600)
    per = max(350, budget // max(len(hits), 1) - 120)
    citations = sorted({h.get("citation") for h in hits if h.get("citation")})
    results = []
    for h in hits:
        text = _passage_text(h)
        if len(text) > per:
            text = text[:per - 1].rstrip() + "…"
        results.append({"citation": h.get("citation"),
                        "doc_id": h.get("doc_id"), "text": text})
    return {
        "results": results,
        "count": len(hits),
        "cite_as": "Cite each fact with its passage's citation in square "
                   "brackets, e.g. [" + (hits[0].get("citation") if hits
                                         else "DOC-ID p.1") + "].",
        "_citations": citations,   # stripped out before the model sees it
    }


# Tools that execute code or write files. Every one of these must be
# approval-gated; core.status.approval_badge() checks that it is.
SIDE_EFFECT_TOOLS = ("run_python_calculation", "generate_document",
                     "generate_spreadsheet", "generate_chart",
                     "compare_drawing_revisions",
                     "draft_moc_from_revision_diff")


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------
class Agent:
    """One conversation. Create one per Streamlit session and keep it in
    st.session_state - do not build a new one per message, or history and
    the approval gate both break."""

    def __init__(self, *, force_model: str | None = None,
                 actor: str = "agent", role: str = "employee",
                 chat_id: str = "", display_name: str = "") -> None:
        # The role decides which tools this conversation may use
        # (core/rbac.py). It defaults to the least privileged one; the app
        # passes the signed-in user's role, scripts pass theirs explicitly.
        self.role = role
        self.chat_id = chat_id
        self.messages: list[dict] = [
            {"role": "system", "content": _system_prompt(role)}
        ]
        self.last_citations: list[str] = []
        self.last_question: str = ""
        self.pending: dict | None = None   # a tool call awaiting a human click
        self.step_count = 0
        # The router's decision for the current question (core/router.py).
        # force_model pins one registry model (used by scripts/eval_router.py);
        # the router still refuses it if it cannot do the task.
        self.decision = None
        self._nudged = False
        self._deliverables_nudged = False
        self.made_files: list[str] = []
        self.tools_called: set[str] = set()
        self.timing: dict = {"steps": 0, "total_s": 0.0, "load_s": 0.0,
                             "eval_tokens": 0, "eval_s": 0.0, "cold": False,
                             "tokens_per_s": 0.0}
        self.force_model = force_model
        self.actor = actor
        # The signed-in user's name as it goes on a form (MOC originator).
        self.display_name = display_name
        self.last_changelist: str | None = None

        # Bound per-instance so each tool can reach self.last_citations /
        # self.last_question without any module-level global state.
        self.tools: dict[str, dict] = {
            "search_knowledge_base": {
                "schema": _SCHEMA_SEARCH, "requires_approval": False,
                "fn": self._tool_search_kb,
            },
            "get_equipment_dossier": {
                "schema": _SCHEMA_DOSSIER, "requires_approval": False,
                "fn": self._tool_dossier,
            },
            "list_documents": {
                "schema": _SCHEMA_LIST_DOCS, "requires_approval": False,
                "fn": self._tool_list_documents,
            },
            "list_equipment_tags": {
                "schema": _SCHEMA_LIST_TAGS, "requires_approval": False,
                "fn": self._tool_list_tags,
            },
            "run_python_calculation": {
                "schema": _SCHEMA_SANDBOX, "requires_approval": True,
                "fn": self._tool_sandbox,
            },
            "generate_document": {
                "schema": _SCHEMA_DOCUMENT, "requires_approval": True,
                "fn": self._tool_document,
            },
            "generate_spreadsheet": {
                "schema": _SCHEMA_XLSX, "requires_approval": True,
                "fn": self._tool_xlsx,
            },
            "generate_chart": {
                "schema": _SCHEMA_CHART, "requires_approval": True,
                "fn": self._tool_chart,
            },
            "compare_drawing_revisions": {
                "schema": _SCHEMA_COMPARE, "requires_approval": True,
                "fn": self._tool_compare_drawings,
            },
            "draft_moc_from_revision_diff": {
                "schema": _SCHEMA_MOC, "requires_approval": True,
                "fn": self._tool_draft_moc,
            },
        }

    def tool_schemas(self) -> list[dict]:
        """The tools offered to the model: only those this role may use.
        Not offering a tool is a convenience; the refusal is _denied()."""
        return [t["schema"] for name, t in self.tools.items()
                if self._permitted(name)]

    def set_role(self, role: str) -> None:
        """The signed-in user's role changed (e.g. an admin demoted them):
        takes effect on the next step."""
        if role != self.role:
            self.role = role
            if self.messages and self.messages[0].get("role") == "system":
                self.messages[0] = {"role": "system",
                                    "content": _system_prompt(role)}

    def _permitted(self, name: str, role: str | None = None) -> bool:
        perm = rbac.TOOL_PERMISSIONS.get(name)
        return perm is None or rbac.can(role or self.role, perm)

    def _denied(self, name: str, arguments: dict, *, stage: str,
                actor: str | None = None, role: str | None = None
                ) -> dict | None:
        """None if `role` may use this tool; otherwise audit the refusal and
        return the error the model is shown."""
        role = role or self.role
        perm = rbac.TOOL_PERMISSIONS.get(name)
        if perm is None or rbac.check(role, perm, actor=actor or self.actor,
                                      detail={"tool": name, "stage": stage,
                                              "chat_id": self.chat_id}):
            return None
        return {"error": f"Not permitted: the {role} role may not "
                         f"{rbac.phrase(perm)}. Do not call {name} "
                         f"again. Answer in text, and say that an operator "
                         f"or administrator can produce this.",
                "denied": True}

    # -- conversation entry points -------------------------------------
    def ask(self, question: str) -> list[dict]:
        """Start answering a new question. Returns a list of events; see
        _advance() for the shapes."""
        from core import router
        self.last_question = question
        self.messages.append({"role": "user", "content": question})
        self.step_count = 0
        self.timing = {"steps": 0, "total_s": 0.0, "load_s": 0.0,
                       "eval_tokens": 0, "eval_s": 0.0, "cold": False,
                       "tokens_per_s": 0.0}
        # Sources are per question: citations retrieved for an earlier
        # question must not verify (or be stamped onto) a later answer.
        self.last_citations = []
        self._nudged = False
        self._deliverables_nudged = False
        self.made_files: list[str] = []
        self.tools_called = set()
        # Route once per question: classify the task, pick the model. Every
        # step of this question uses it, and every event carries it.
        cls = router.classify(
            question, tiebreak=router.llm_tiebreak
            if config.ROUTER_LLM_TIEBREAK else None)
        self.decision = router.route(cls.task, need_tools=True,
                                     classification=cls,
                                     force=self.force_model, actor=self.actor)
        route = self.decision.brief()
        events: list[dict] = [{"type": "route", **route}]
        if not self.decision.model:
            events.append({"type": "error", "text": self.decision.why,
                           "llm_unavailable": True, "route": route})
            return events
        return events + self._advance()

    def _model(self) -> str:
        if self.decision is None or not self.decision.model:
            from core import router
            self.decision = router.route("doc_qa", need_tools=True,
                                         force=self.force_model,
                                         actor=self.actor)
            if not self.decision.model:
                raise llm.LLMError(self.decision.why)
        return self.decision.model

    def _route(self) -> dict | None:
        return self.decision.brief() if self.decision else None

    def approve(self, actor: str, role: str | None = None,
                resume: bool | None = None) -> list[dict]:
        """`actor` (the signed-in username) clicked Approve on the pending
        tool call. Recorded by name: an approval is a person's decision.
        The approver's role (default: this conversation's) must allow both
        approving and the tool itself, or nothing runs."""
        if not self.pending:
            return []
        name, tool, arguments = (self.pending["name"], self.pending["tool"],
                                 self.pending["arguments"])
        if resume is None:           # a page's request has no model to resume
            resume = not self.pending.get("direct")
        role = role or self.role
        if not rbac.check(role, "tool.approve", actor=actor,
                          detail={"tool": name, "chat_id": self.chat_id}):
            refusal = {"error": f"Not permitted: the {role} role may not "
                                f"approve {name}.", "denied": True}
        else:
            refusal = self._denied(name, arguments, stage="approve",
                                   actor=actor, role=role)
        if refusal:
            self.pending = None
            self.messages.append({"role": "tool",
                                  "content": json.dumps(refusal)})
            events = [{"type": "tool_error", "name": name,
                       "result": refusal}]
            if resume:
                events.extend(self._advance())
            return events
        self.pending = None
        audit.log("agent.tool_approved",
                  {"tool": name, "arguments": arguments}, actor=actor)
        result = self._invoke(name, tool, arguments)
        events = [{"type": "tool_result", "name": name,
                  "arguments": arguments, "result": result,
                  "was_approved": True}]
        if resume:
            events.extend(self._advance())
        return events

    def reject(self, actor: str, reason: str = "",
               resume: bool | None = None) -> list[dict]:
        """`actor` clicked Reject on the pending tool call. Nothing runs;
        the model is told it was declined and gets a chance to respond."""
        if not self.pending:
            return []
        name, arguments = self.pending["name"], self.pending["arguments"]
        if resume is None:
            resume = not self.pending.get("direct")
        self.pending = None
        audit.log("agent.tool_declined",
                  {"tool": name, "arguments": arguments, "reason": reason},
                  actor=actor)
        result = {"declined": True,
                  "reason": reason or "Declined by the operator."}
        self.messages.append({"role": "tool", "content": json.dumps(result)})
        events = [{"type": "tool_declined", "name": name, "result": result}]
        if resume:
            events.extend(self._advance())
        return events

    def reset(self) -> None:
        self.__init__(force_model=self.force_model, actor=self.actor,
                      role=self.role, chat_id=self.chat_id,
                      display_name=self.display_name)

    def request_tool(self, name: str, arguments: dict) -> list[dict]:
        """A page (not the model) asks for a gated tool, e.g. the Drawings
        page's Compare and Draft MOC buttons. Same checks as a model's
        request: the role is checked (refusal audited) and the call then
        waits at the approval gate. approve(..., resume=False) runs it
        without asking a model to continue."""
        tool = self.tools.get(name)
        if tool is None:
            return [{"type": "tool_error", "name": name,
                     "result": {"error": f"Unknown tool '{name}'"}}]
        refusal = self._denied(name, arguments, stage="request")
        if refusal:
            return [{"type": "tool_error", "name": name, "result": refusal}]
        self.pending = {"name": name, "tool": tool, "arguments": arguments,
                        "direct": True}
        audit.log("agent.approval_requested",
                  {"tool": name, "arguments": arguments, "via": "page"},
                  actor=self.actor)
        return [{"type": "approval_required", "name": name,
                 "arguments": arguments}]

    # -- the loop --------------------------------------------------------
    def _advance(self) -> list[dict]:
        """Run turns until we get a final answer, hit an approval gate, or
        exhaust config.MAX_AGENT_STEPS. Returns the events from this call
        only (not the whole conversation)."""
        events: list[dict] = []
        while self.step_count < config.MAX_AGENT_STEPS:
            self.step_count += 1
            try:
                reply = llm.chat(self.messages, model=self._model(),
                                 tools=self.tool_schemas())
                self._add_timing(reply)
            except llm.LLMError as exc:
                events.append({"type": "error", "text": str(exc),
                               "llm_unavailable": True,
                               "route": self._route()})
                return events

            calls = llm.normalise_tool_calls(reply)
            # Record exactly what the model produced, tool_calls and all, so
            # the next turn's history is faithful to what actually happened -
            # this matters whether the call came via Ollama's native tools
            # API or was recovered from a JSON block in plain text.
            self.messages.append(reply.get("raw_message")
                                 or {"role": "assistant",
                                     "content": reply["content"]})

            if not calls and llm.looks_like_tool_call(reply["content"]):
                # A tool call written as text that could not be parsed into
                # a runnable call. Never show it to the user as an answer:
                # tell the model and let it try again.
                self.messages.append({"role": "user", "content": (
                    "Your last reply was a tool call written as text, and it "
                    "could not be run. Either call a tool through the tools "
                    "interface, or answer in plain prose, citing sources in "
                    "square brackets.")})
                events.append({"type": "tool_error", "name": "malformed "
                               "tool call", "result": {"error": "The model "
                               "wrote a tool call as text that could not be "
                               "parsed; asked it to retry."}})
                continue

            if not calls:
                nudge = (self._grounding_nudge(reply["content"])
                         or self._deliverables_nudge())
                if nudge:
                    self.messages.append({"role": "user", "content": nudge})
                    events.append({"type": "tool_error",
                                   "name": "grounding check",
                                   "result": {"error": nudge}})
                    continue
                events.append({
                    "type": "answer", "text": reply["content"],
                    "model": reply["model"], "elapsed_s": reply["elapsed_s"],
                    "route": self._route(), "timing": dict(self.timing),
                })
                return events

            call = calls[0]   # one tool per turn keeps the approval gate simple
            name, arguments = call["name"], call["arguments"]
            tool = self.tools.get(name)

            if tool is None:
                result = {"error": f"Unknown tool '{name}'. Available: "
                                   f"{', '.join(self.tools)}"}
                self.messages.append(
                    {"role": "tool", "content": json.dumps(result)})
                events.append({"type": "tool_error", "name": name,
                              "result": result})
                continue

            refusal = self._denied(name, arguments, stage="request")
            if refusal:
                self.messages.append(
                    {"role": "tool", "content": json.dumps(refusal)})
                events.append({"type": "tool_error", "name": name,
                               "result": refusal})
                continue

            if tool["requires_approval"] and config.REQUIRE_APPROVAL:
                self.pending = {"name": name, "tool": tool,
                                "arguments": arguments}
                audit.log("agent.approval_requested",
                          {"tool": name, "arguments": arguments},
                          actor="agent")
                events.append({"type": "approval_required", "name": name,
                              "arguments": arguments})
                return events

            result = self._invoke(name, tool, arguments)
            events.append({"type": "tool_result", "name": name,
                          "arguments": arguments, "result": result,
                          "route": self._route()})

        events.append({
            "type": "error",
            "text": f"Stopped after {config.MAX_AGENT_STEPS} steps without a "
                    f"final answer. Try a narrower question.",
            "route": self._route(), "timing": dict(self.timing),
        })
        return events

    _FORMAT_WORDS = {
        "docx": (r"\b(word|docx)\b", "generate_document", "format docx"),
        "pdf": (r"\bpdf\b", "generate_document", "format pdf"),
        "pptx": (r"\b(pptx|powerpoint|slides?|deck)\b", "generate_document",
                 "format pptx"),
        "xlsx": (r"\b(excel|xlsx|workbook|spreadsheet)\b",
                 "generate_spreadsheet", ""),
        "png": (r"\b(chart|graph|plot)\b", "generate_chart", ""),
    }

    def _requested_formats(self) -> list[str]:
        import re
        q = self.last_question or ""
        return [f for f, (rx, _, _) in self._FORMAT_WORDS.items()
                if re.search(rx, q, re.I)]

    def _deliverables_nudge(self) -> str | None:
        """The person asked for several files (e.g. a Word report AND an
        Excel workbook) and the model stopped after one. Remind it once of
        what is still missing. Every file still waits at the approval gate."""
        if self._deliverables_nudged:
            return None
        made = {f.rsplit(".", 1)[-1] for f in self.made_files}
        missing = [f for f in self._requested_formats() if f not in made
                   and self._permitted(self._FORMAT_WORDS[f][1])]
        if not missing:
            return None
        self._deliverables_nudged = True
        asks = [f"{self._FORMAT_WORDS[f][1]}"
                + (f" ({self._FORMAT_WORDS[f][2]})"
                   if self._FORMAT_WORDS[f][2] else "") for f in missing]
        return ("You were also asked for: " + ", ".join(missing)
                + ". Call " + " and ".join(asks) + " now, using the same "
                "sources, then give your final answer.")

    def _grounding_nudge(self, answer: str) -> str | None:
        """For a question about the documents, one chance to fix an answer
        that is not grounded: no search at all, or no citations. Small
        models (llama3.2:3b on the first live run) often answer from memory
        or drop the [citations]. The retry never invents a citation - it
        asks the model to cite what it actually retrieved - and if it still
        does not, the answer is shown with the amber uncited warning."""
        from core import citecheck
        task = self.decision.task if self.decision else None
        if task not in ("doc_qa", "extraction", "summarize") or self._nudged:
            return None
        if not self.last_citations and not (self.tools_called & {
                "list_documents", "list_equipment_tags",
                "search_knowledge_base", "get_equipment_dossier"}):
            self._nudged = True
            return ("Do not answer from memory. First call "
                    "search_knowledge_base (or get_equipment_dossier for an "
                    "equipment tag) to find the relevant passages, then "
                    "answer only from them.")
        if task != "summarize" and self.last_citations and \
                not citecheck.extract_citations(answer):
            self._nudged = True
            sources = "; ".join(self.last_citations[:8])
            return ("Rewrite your answer so that every fact is followed by "
                    "its source in square brackets, copied exactly from the "
                    f"passages you retrieved, for example [{self.last_citations[0]}]. "
                    f"Sources available: {sources}. Keep the same facts; do "
                    "not add anything you did not find.")
        return None

    def _add_timing(self, reply: dict) -> None:
        """Wall time, model-load (cold start) time and generation speed,
        summed over every step of the current question."""
        t = self.timing
        t["steps"] += 1
        t["total_s"] = round(t["total_s"] + (reply.get("elapsed_s") or 0), 2)
        t["load_s"] = round(t["load_s"] + (reply.get("load_s") or 0), 2)
        t["eval_tokens"] += reply.get("eval_tokens") or 0
        t["eval_s"] = round(t["eval_s"] + (reply.get("eval_s") or 0), 2)
        t["cold"] = t["load_s"] >= 1.0
        t["tokens_per_s"] = round(t["eval_tokens"] / t["eval_s"], 1)             if t["eval_s"] else 0.0

    def _invoke(self, name: str, tool: dict, arguments: dict) -> dict:
        """Actually call a tool function, capture citations, append the tool
        result to history, and audit-log it. Never raises - a tool that
        blows up becomes an {"error": ...} the model can react to.
        The role is checked once more here, whatever path led to the call."""
        result = self._denied(name, arguments, stage="run")
        if result is None:
            try:
                result = tool["fn"](arguments or {})
            except Exception as exc:  # noqa: BLE001
                result = {"error": f"{type(exc).__name__}: {exc}"}

        self.tools_called.add(name)
        if isinstance(result, dict) and result.get("ok") and \
                result.get("filename"):
            self.made_files.append(result["filename"])
            # The file belongs to this user and chat; nobody else is shown it.
            chatstore.record_file(
                filename=result["filename"], path=str(result.get("path", "")),
                username=self.actor, chat_id=self.chat_id,
                kind=result["filename"].rsplit(".", 1)[-1],
                size_kb=result.get("size_kb") or 0)
        citations = (result.pop("_citations", None)
                    if isinstance(result, dict) else None)
        if citations:
            for c in citations:
                if c and c not in self.last_citations:
                    self.last_citations.append(c)

        payload = json.dumps({k: v for k, v in result.items()
                              if not str(k).startswith("_")}
                             if isinstance(result, dict) else result,
                             default=str)
        if len(payload) > config.MAX_TOOL_RESULT_CHARS:
            payload = payload[:config.MAX_TOOL_RESULT_CHARS] + "...[truncated]"
        self.messages.append({"role": "tool", "content": payload})

        audit.log("agent.tool_used",
                  {"tool": name, "arguments": arguments,
                   "ok": isinstance(result, dict) and "error" not in result},
                  actor="agent")
        return result

    # -- tool implementations ---------------------------------------------
    def _tool_search_kb(self, args: dict) -> dict:
        query = str(args.get("query", "")).strip()
        if not query:
            return {"error": "query is required"}
        k = _clean_k(args.get("k"))
        doc_filter, dropped = _clean_doc_filter(args.get("doc_filter"))
        hits = kb.search(query, k=k, doc_filter=doc_filter)
        out = _hits_payload(hits)
        if dropped:
            out["note"] = (f"Ignored unknown document id(s) {dropped} in "
                           f"doc_filter; searched all documents instead.")
        return out

    def _tool_dossier(self, args: dict) -> dict:
        tag = str(args.get("tag", "")).strip()
        if not tag:
            return {"error": "tag is required"}
        # Rank the tag's passages by the question actually asked.
        hits = kb.search_by_tag(tag, k=8, query=self.last_question)
        out = _hits_payload(hits)
        out["tag"] = tag
        return out

    def _tool_list_documents(self, _args: dict) -> dict:
        return {"documents": kb.documents()}

    def _tool_list_tags(self, _args: dict) -> dict:
        tags = kb.all_tags()
        return {"tags": tags[:80], "total": len(tags)}

    def _tool_sandbox(self, args: dict) -> dict:
        code = str(args.get("code", ""))
        if not code.strip():
            return {"error": "code is required"}
        report = sandbox.run(code, args.get("data"))
        return {k: report[k] for k in
                ("ok", "result", "stdout", "error", "rejected_because",
                 "elapsed_s", "artifacts") if k in report}

    def _tool_document(self, args: dict) -> dict:
        fmt = str(args.get("format", "docx")).lower()
        maker = {"docx": outputs.make_docx, "pdf": outputs.make_pdf,
                "pptx": outputs.make_pptx}.get(fmt)
        if maker is None:
            return {"error": "format must be one of: docx, pdf, pptx"}
        title = str(args.get("title") or config.APP_NAME)
        content = str(args.get("content_markdown") or "")
        if not content.strip():
            return {"error": "content_markdown is required"}
        kwargs: dict[str, Any] = {}
        if fmt in ("pdf", "pptx") and args.get("image_paths"):
            kwargs["image_paths"] = args["image_paths"]
        rec = maker(title, content,
                   question=args.get("question") or self.last_question,
                   citations=self.last_citations, model=self._model(),
                   **kwargs)
        return {"ok": rec["ok"], "path": rec["path"],
                "filename": rec["filename"], "size_kb": rec["size_kb"]}

    def _tool_xlsx(self, args: dict) -> dict:
        title = str(args.get("title") or config.APP_NAME)
        table = args.get("table")
        if not table:
            return {"error": "table is required (a list of row objects, or "
                             "a list of lists with the header first)"}
        rec = outputs.make_xlsx(
            title, table, question=self.last_question,
            citations=self.last_citations, model=self._model(),
            chart=args.get("chart"), notes=str(args.get("notes") or ""))
        return {"ok": rec["ok"], "path": rec["path"],
                "filename": rec["filename"], "size_kb": rec["size_kb"]}

    def _tool_compare_drawings(self, args: dict) -> dict:
        """core/revdiff.py on two revisions named by file name
        (core/drawings.py resolves names inside this user's uploads and the
        samples only). A refusal is returned with its reason as-is."""
        from core import revdiff
        try:
            a = drawings.resolve(args.get("rev_a"), username=self.actor,
                                 chat_id=self.chat_id)
            b = drawings.resolve(args.get("rev_b"), username=self.actor,
                                 chat_id=self.chat_id)
        except FileNotFoundError as exc:
            return {"error": str(exc)}
        res = revdiff.compare(a, b, out_dir=drawings.out_dir(self.actor),
                              actor=self.actor)
        al = res.get("alignment") or {}
        align = {k: al.get(k) for k in (
            "method", "quality", "ink_overlap", "min_ink_overlap", "inliers",
            "inlier_ratio", "reproj_rmse_px", "rotation_deg", "scale")
            if al.get(k) is not None}
        if not res.get("ok"):
            return {"ok": False, "refused": True, "reason": res.get("reason"),
                    "alignment": align, "rev_a": a.name, "rev_b": b.name,
                    "_revdiff": res}
        outs = res["outputs"]
        for key in ("overlay_pdf", "overlay_png"):
            f = Path(outs[key])
            chatstore.record_file(filename=f.name, path=str(f),
                                  username=self.actor, chat_id=self.chat_id,
                                  kind=f.suffix.lstrip("."),
                                  size_kb=round(f.stat().st_size / 1024, 1))
        self.last_changelist = outs["json"]
        return {
            "ok": True, "drawing_no": res["rev_a"].get("drawing_no"),
            "revisions": [res["rev_a"].get("revision"),
                          res["rev_b"].get("revision")],
            "rev_a": a.name, "rev_b": b.name, "alignment": align,
            "changes": [{"id": c["id"], "type": c["type"],
                         "summary": c["summary"]} for c in res["changes"]],
            "tag_diff": {k: v for k, v in res["tag_diff"].items()
                         if k != "text_layer_check"},
            "warnings": res.get("warnings", []),
            "changelist": Path(outs["json"]).name,
            "overlay_pdf": Path(outs["overlay_pdf"]).name,
            "elapsed_s": res.get("elapsed_s"),
            "_revdiff": res,
        }

    def _tool_draft_moc(self, args: dict) -> dict:
        """core/moc_draft.py on a change list from compare_drawing_revisions.
        The category hook asks the router's drafting model; the clause hook
        searches the corpus. The originator is the signed-in user."""
        from core import moc_draft, revdiff
        name = str(args.get("changelist") or "").strip()
        try:
            path = (drawings.resolve_changelist(name, username=self.actor)
                    if name and name.lower() != "latest"
                    else self.last_changelist)
        except FileNotFoundError as exc:
            return {"error": str(exc)}
        if not path:
            return {"error": "No drawing comparison yet: call "
                             "compare_drawing_revisions first."}
        cl = revdiff.load_changelist(path)
        if not cl.get("ok"):
            return {"ok": False, "refused": True, "reason": cl.get("reason")}
        classify, search, model = moc_draft.routed_hooks(actor=self.actor)
        rec = moc_draft.make_moc_draft(
            cl, originator=self.display_name or None,
            question=self.last_question or "", classify_llm=classify,
            clause_search=search, model=model)
        refs = sorted({c for c in rec["provenance"]["sources"]
                       if not c.startswith(tuple(
                           (cl["rev_a"]["file"], cl["rev_b"]["file"])))})
        return {"ok": rec["ok"], "path": rec["path"],
                "filename": rec["filename"], "size_kb": rec["size_kb"],
                "category": rec["moc"]["category"],
                "references": rec["moc"]["references_method"],
                "cited_clauses": refs, "changes": rec["moc"]["changes"]}

    def _tool_chart(self, args: dict) -> dict:
        title = str(args.get("title") or config.APP_NAME)
        x, series = args.get("x"), args.get("series")
        if not x or not series:
            return {"error": "x and series are required"}
        rec = outputs.make_chart(
            title, x, series, y_label=str(args.get("y_label") or ""),
            x_label=str(args.get("x_label") or ""), hlines=args.get("hlines"),
            question=self.last_question, kind=str(args.get("kind") or "line"))
        return {"ok": rec["ok"], "path": rec["path"],
                "filename": rec["filename"], "size_kb": rec["size_kb"]}


# ---------------------------------------------------------------------------
# Search-only fallback: no model, still useful, never pretends
# ---------------------------------------------------------------------------
SEARCH_ONLY_LABEL = "Search-only mode: AI answer unavailable"


def _snippet(hit: dict, limit: int = 320) -> str:
    text = hit.get("body") or hit.get("text") or ""
    if text.startswith("[") and "\n" in text:      # drop the chunk header
        text = text.split("\n", 1)[1]
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def search_only_answer(question: str, reason: str, k: int | None = None
                       ) -> dict:
    """What to show when no chat model can answer: the retrieved passages
    themselves, with their citations, clearly labelled as NOT an AI answer.
    Returns {"text", "citations", "count"}."""
    hits = kb.search(question, k=k or config.RETRIEVE_K)
    parts = [ln.strip() for ln in (reason or "no chat model is available")
             .strip().splitlines() if ln.strip()]
    why = parts[0]
    if why.endswith(":") and len(parts) > 1:      # "... Run:\n ollama pull x"
        why = f"{why} {parts[1]}"
    lines = [f"**{SEARCH_ONLY_LABEL}.** {why}",
             "",
             "Nothing below was written by a model. These are the most "
             "relevant passages from the documents - open a citation to "
             "read it in the source."]
    if not hits:
        lines += ["", "No matching passages were found in the indexed "
                      "documents."]
    for n, h in enumerate(hits, 1):
        lines += ["", f"{n}. **[{h['citation']}]**",
                  "   > " + _snippet(h).replace("\n", " ")]
    citations = list(dict.fromkeys(h["citation"] for h in hits))
    return {"text": "\n".join(lines), "citations": citations,
            "count": len(hits)}


# ---------------------------------------------------------------------------
# Whole-system status, for the app's sidebar / setup screen
# ---------------------------------------------------------------------------
def system_status() -> dict:
    """Everything the setup screen needs in one call, so app.py does not have
    to know which core module owns which fact."""
    from core import netguard
    return {
        "config": config.describe(),
        "llm": llm.health(),
        "kb": kb.info(),
        "airgap": netguard.status(),
        "audit": audit.stats(),
    }
