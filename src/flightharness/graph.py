"""The agent graph.

    intake -> model -> gate -> execute -> (gate | model)
                         |-> approval -> execute
    any node may set a status, which leads to finalize

`approval` holds the only interrupt and does nothing else, because LangGraph re-runs a node from its first
line when it resumes. The approval's ID, terms and expiry are fixed earlier, in `gate`.
"""
from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from importlib.resources import files
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from . import playbooks as pb
from .config import Config
from .ledger import Ledger, action_key
from .model import ModelClient, TransientModelError
from .policy import check_read, check_write
from .providers import ProviderError
from .tools import Tool, fingerprint, input_error, public, render
from .tracing import Tracer

OUTCOMES = ["held", "booked", "changed", "cancelled", "options_presented", "needs_input", "not_possible"]
ACTIONS = {"held", "booked", "changed", "cancelled"}
KEEP = {"load_playbook", "load_reference"}  # never dropped from context

LOAD_PLAYBOOK = {
    "name": "load_playbook", "description": "Load a playbook from the index. Unlocks its tools.",
    "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"],
                     "additionalProperties": False}}
LOAD_REFERENCE = {
    "name": "load_reference", "description": "Load one reference file of a playbook you have already loaded.",
    "input_schema": {"type": "object", "properties": {"playbook": {"type": "string"}, "name": {"type": "string"}},
                     "required": ["playbook", "name"], "additionalProperties": False}}
FINISH = {
    "name": "finish", "description": "End the run with a structured result. Call it alone.",
    "input_schema": {"type": "object", "properties": {
        "outcome": {"type": "string", "enum": OUTCOMES},
        "summary": {"type": "string", "minLength": 1, "maxLength": 2000,
                    "description": "What the traveler should know, including prices and conditions"},
        "booking_ids": {"type": "array", "items": {"type": "string"}},
        "question": {"type": "string", "description": "Required when outcome is needs_input"}},
        "required": ["outcome", "summary"], "additionalProperties": False}}
CONTROL = {t["name"]: t for t in (LOAD_PLAYBOOK, LOAD_REFERENCE, FINISH)}


class State(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    run_id: str
    today: str
    playbooks: dict[str, Any]      # the pinned snapshot
    loaded: list[str]
    queue: list[dict[str, Any]]    # tool calls of the current turn still to handle
    current: dict[str, Any] | None  # the call being executed, with its approval if it is a write
    next: str
    usage: dict[str, float]
    errors: int
    repairs: int
    denied: list[str]
    actions: list[dict[str, Any]]  # writes that really happened, recorded by the harness
    turn_start: int
    status: str | None
    reason: str
    result: dict[str, Any] | None


def fit_context(messages: list[AnyMessage], limit: int) -> list[AnyMessage]:
    """Shorten the oldest tool results first. Requests, playbooks and errors (such as denials) always stay."""
    total = sum(len(str(m.content)) for m in messages)
    out = list(messages)
    for i, m in enumerate(messages[:-6]):
        if total <= limit:
            break
        if isinstance(m, ToolMessage) and m.name not in KEEP and m.status != "error" and len(m.content) > 400:
            short = f"[Old {m.name} result removed to save space. Call the tool again if you need it.]"
            total -= len(m.content) - len(short)
            out[i] = m.model_copy(update={"content": short})
    return out


def parse_time(value: str | None) -> float | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


def build_graph(cfg: Config, model: ModelClient, tools: dict[str, Tool], ledger: Ledger, tracer: Tracer,
                checkpointer, now: Callable[[], float] = time.time):
    template = files("flightharness").joinpath("prompts/system.md").read_text(encoding="utf-8")

    def unlocked(state: State) -> set[str]:
        return {t for name in state["loaded"] for t in state["playbooks"][name]["tools"] if t in tools}

    def reply(state: State, call: dict, text: str, error: bool = False, **extra) -> dict[str, Any]:
        """Answer one tool call, drop it from the queue, and move on."""
        queue = state["queue"][1:]
        return {"messages": [ToolMessage(text, tool_call_id=call["id"], name=call["name"],
                                         status="error" if error else "success")],
                "queue": queue, "current": None, "errors": state["errors"] + 1 if error else 0,
                "next": "gate" if queue else "model", **extra}

    def stop(status: str, reason: str, **extra) -> dict[str, Any]:
        return {"status": status, "reason": reason, "next": "finalize", **extra}

    def timed(fn):
        def node(state: State) -> dict[str, Any]:
            start = time.monotonic()
            update = fn(state)
            usage = dict(update.get("usage") or state.get("usage") or {})
            usage["active_seconds"] = usage.get("active_seconds", 0) + time.monotonic() - start
            return {**update, "usage": usage}
        return node

    def intake(state: State) -> dict[str, Any]:
        turn = {"status": None, "reason": "", "result": None, "queue": [], "current": None, "errors": 0,
                "repairs": 0, "denied": [], "next": "model"}
        if state.get("playbooks"):  # a follow-up reply keeps its pinned playbooks and its spent budget
            return {**turn, "turn_start": len(state["actions"])}
        books, rejected = pb.ingest(cfg.playbook_dir, set(tools), cfg.max_playbook_chars, cfg.max_reference_chars)
        tracer.event(state["run_id"], "run_start", request=state["messages"][-1].content,
                     playbooks={n: f"{b['version']}@{b['sha']}" for n, b in books.items()}, rejected=rejected)
        if not books:
            return {**turn, "playbooks": {}, "loaded": [], "actions": [], "turn_start": 0,
                    **stop("error", "no valid playbooks found")}
        return {**turn, "playbooks": books, "loaded": [], "actions": [], "turn_start": 0,
                "today": datetime.fromtimestamp(now()).date().isoformat(),
                "usage": dict.fromkeys(("iterations", "tool_calls", "input_tokens", "output_tokens",
                                        "active_seconds", "approval_requests"), 0)}

    def over_budget(usage: dict[str, float]) -> str | None:
        b = cfg.budget
        for key in ("iterations", "tool_calls", "input_tokens", "output_tokens", "active_seconds"):
            if usage[key] >= getattr(b, f"max_{key}"):
                return f"max_{key}"
        return None

    def call_model(state: State) -> dict[str, Any]:
        rid, usage = state["run_id"], dict(state["usage"])
        if limit := over_budget(usage):
            return stop("budget_exceeded", limit)
        if state["errors"] >= cfg.max_consecutive_errors:
            return stop("escalated", "repeated tool errors")
        system = template.format(today=state["today"], index=pb.index_text(state["playbooks"]),
                                 cap=cfg.max_booking_total, currency=cfg.currency)
        specs = [*CONTROL.values(), *(tools[n].spec() for n in sorted(unlocked(state)))]
        for attempt in range(cfg.model_retries + 1):
            try:
                msg = model.invoke(system, fit_context(state["messages"], cfg.context_chars), specs)
                break
            except TransientModelError as e:
                tracer.event(rid, "model_retry", attempt=attempt, error=str(e))
                if attempt == cfg.model_retries:
                    return stop("error", "the model is unavailable")
                time.sleep(cfg.retry_backoff_s * 2 ** attempt)
            except Exception as e:
                tracer.event(rid, "model_error", error=repr(e)[:500])
                return stop("error", f"model call failed: {type(e).__name__}")
        meta = msg.usage_metadata or {}
        usage["iterations"] += 1
        usage["input_tokens"] += meta.get("input_tokens", 0)
        usage["output_tokens"] += meta.get("output_tokens", 0)
        calls = [{"id": c["id"], "name": c["name"], "args": c["args"]} for c in msg.tool_calls]
        tracer.event(rid, "model_response", iteration=usage["iterations"], tools_visible=[s["name"] for s in specs],
                     tool_calls=[{"name": c["name"], "args": c["args"]} for c in calls],
                     input_tokens=meta.get("input_tokens", 0), output_tokens=meta.get("output_tokens", 0))
        if msg.invalid_tool_calls:
            return stop("escalated", "the model sent an unreadable tool call", usage=usage)
        if calls:
            return {"messages": [msg], "queue": calls, "usage": usage, "next": "gate"}
        if state["repairs"] >= cfg.max_output_repairs:
            return stop("escalated", "no valid final result", usage=usage)
        nudge = HumanMessage("[harness] End the run by calling `finish`, or keep going with a tool call.")
        return {"messages": [msg, nudge] if msg.content else [nudge], "usage": usage,
                "repairs": state["repairs"] + 1, "next": "model"}

    def finish_error(state: State, args: dict) -> str | None:
        """A result must match what the harness recorded, not what the model believes."""
        if err := input_error(FINISH["input_schema"], args):
            return err
        done = state["actions"][state["turn_start"]:]
        if args["outcome"] in ACTIONS and args["outcome"] not in {a["action"] for a in done}:
            return f"outcome is '{args['outcome']}' but no such action was completed in this turn"
        if extra := set(args.get("booking_ids", [])) - {a["booking_id"] for a in state["actions"]}:
            return f"booking_ids not created or modified in this run: {sorted(extra)}"
        if args["outcome"] == "needs_input" and not args.get("question"):
            return "needs_input requires a question"
        return None

    def control(state: State, call: dict, usage: dict) -> dict[str, Any]:
        rid, name, args = state["run_id"], call["name"], call["args"]
        if name == "finish":
            err = ("call finish on its own" if len(state["queue"]) > 1 or state["messages"][-1].type == "tool"
                   else finish_error(state, args))
            if not err:
                return reply(state, call, "ok", usage=usage) | {"result": args} | stop("completed", "")
            tracer.event(rid, "output_invalid", error=err)
            if state["repairs"] >= cfg.max_output_repairs:
                return stop("escalated", f"final result invalid: {err}", usage=usage)
            return reply(state, call, f"Result rejected: {err}", True, usage=usage, repairs=state["repairs"] + 1)
        if err := input_error(CONTROL[name]["input_schema"], args):
            return reply(state, call, f"Invalid input: {err}", True, usage=usage)
        if name == "load_playbook":
            book = state["playbooks"].get(args["name"])
            if not book:
                return reply(state, call, f"No such playbook. Available: {sorted(state['playbooks'])}", True,
                             usage=usage)
            tracer.event(rid, "playbook_loaded", name=book["name"], version=book["version"], sha=book["sha"],
                         already_loaded=book["name"] in state["loaded"])
            return reply(state, call, pb.playbook_text(book), usage=usage,
                         loaded=[*(n for n in state["loaded"] if n != book["name"]), book["name"]])
        if args["playbook"] not in state["loaded"]:
            return reply(state, call, "Load that playbook first.", True, usage=usage)
        refs = state["playbooks"][args["playbook"]]["references"]
        if args["name"] not in refs:
            return reply(state, call, f"No such reference. Available: {sorted(refs)}", True, usage=usage)
        tracer.event(rid, "reference_loaded", playbook=args["playbook"], name=args["name"])
        return reply(state, call, refs[args["name"]]["text"], usage=usage)

    def gate(state: State) -> dict[str, Any]:
        """Decide what happens to one call: answer it, run it, or ask a human."""
        rid, call, usage = state["run_id"], state["queue"][0], dict(state["usage"])
        if usage["tool_calls"] >= cfg.budget.max_tool_calls:
            return stop("budget_exceeded", "max_tool_calls")
        usage["tool_calls"] += 1
        if call["name"] in CONTROL:
            return control(state, call, usage)

        def refuse(kind: str, text: str) -> dict[str, Any]:
            tracer.event(rid, kind, name=call["name"], args=call["args"], reason=text)
            return reply(state, call, text, True, usage=usage)

        tool = tools.get(call["name"])
        if not tool:
            return refuse("tool_unknown", f"Unknown tool. Available: {sorted(unlocked(state) | set(CONTROL))}")
        if tool.name not in unlocked(state):
            owners = sorted(n for n, b in state["playbooks"].items() if tool.name in b["tools"])
            return refuse("tool_locked", f"{tool.name} is locked. Load one of these playbooks first: {owners}")
        if err := input_error(tool.schema, call["args"]):
            return refuse("tool_invalid", f"Invalid input: {err}")
        if tool.side_effect == "read":
            today = datetime.fromtimestamp(now()).date()
            if err := check_read(call["args"], today):
                return refuse("tool_blocked", f"Blocked by policy: {err}")
            return {"usage": usage, "current": {"call": call}, "next": "execute"}

        key = action_key(tool.name, call["args"])
        if key in state["denied"]:
            return refuse("tool_blocked", "A person already declined this action. Do not ask again.")
        if ledger.lookup(key)[0] == "done":
            return refuse("tool_blocked", "This exact action was already completed. Search again for a new offer.")
        try:
            preview = tool.preview(**call["args"])
        except ProviderError as e:
            return refuse("preview_failed", render(tool, f"Cannot do this: {e}"))
        except Exception as e:
            return refuse("preview_failed", f"Cannot do this: {type(e).__name__}")
        if err := check_write(tool, preview, cfg, ledger):
            return refuse("tool_blocked", f"Blocked by policy: {err}")
        if usage["approval_requests"] >= cfg.budget.max_approval_requests:
            return stop("budget_exceeded", "max_approval_requests", usage=usage)
        usage["approval_requests"] += 1
        # An approval never outlives the quote it is for.
        expires = min(now() + cfg.approval_timeout_s, parse_time(preview.get("expires_at")) or float("inf"))
        request = {"approval_id": uuid.uuid4().hex, "run_id": rid, "tool": tool.name, "args": call["args"],
                   "side_effect": tool.side_effect, "terms": {k: v for k, v in preview.items() if k != "raw"},
                   "requested_at": now(), "expires_at": expires}
        tracer.event(rid, "approval_requested", **{k: v for k, v in request.items() if k != "run_id"})
        return {"usage": usage, "next": "approval", "current": {
            "call": call, "request": request, "fingerprint": fingerprint(tool.name, call["args"], preview)}}

    def approval(state: State) -> dict[str, Any]:
        request = state["current"]["request"]
        answer = interrupt(request)
        answer = answer if isinstance(answer, dict) else {}
        approver = str(answer.get("approver") or "unknown")
        decision, reason = "deny", str(answer.get("reason") or "declined")
        if answer.get("approval_id") != request["approval_id"]:
            reason = "the answer was for a different request"
        elif now() >= request["expires_at"]:
            reason, approver = "the approval timed out", "policy:timeout"
        elif answer.get("decision") == "approve" and approver != "unknown":
            decision = "approve"
        tracer.event(state["run_id"], "approval", name=request["tool"], decision=decision, approver=approver,
                     reason=reason if decision == "deny" else "")
        if decision == "approve":
            return {"current": {**state["current"], "approver": approver}, "next": "execute"}
        call = state["current"]["call"]
        text = f"Not approved: {reason}. Do not retry this action. Finish and tell the traveler."
        # A human decision is not a tool failure, so it does not count toward the error limit.
        return reply(state, call, text, True, errors=0,
                     denied=[*state["denied"], action_key(call["name"], call["args"])])

    def execute(state: State) -> dict[str, Any]:
        rid, current = state["run_id"], state["current"]
        call = current["call"]
        tool, args = tools[call["name"]], call["args"]
        start = time.monotonic()

        def trace(kind: str, **data) -> None:
            tracer.event(rid, kind, name=tool.name, args=args, side_effect=tool.side_effect,
                         seconds=round(time.monotonic() - start, 3), **data)

        if tool.side_effect == "read":
            try:
                value = public(tool.run(**args))
            except ProviderError as e:
                trace("tool_error", error=str(e))
                return reply(state, call, render(tool, f"Tool error: {e}"), True)
            except Exception as e:
                trace("tool_error", error=repr(e)[:300])
                return reply(state, call, f"Tool error: {type(e).__name__}", True)
            trace("tool_result")
            return reply(state, call, render(tool, value))

        assert current.get("approver"), "a write reached execute without an approval"
        key = action_key(tool.name, args)
        approval_id = current["request"]["approval_id"]
        status, stored_approval, value = ledger.lookup(key)
        if status == "done" and stored_approval == approval_id:
            pass  # this very approval already ran, then the process died: reuse the recorded result
        elif status in ("done", "in_flight", "unknown"):
            trace("write_unknown", key=key)
            return stop("escalated", f"{tool.name} may already have happened; check with the airline, key {key}")
        else:
            try:
                # Things may have moved while the human was deciding, so check it all again.
                preview = tool.preview(**args)
            except Exception as e:
                trace("tool_error", error=repr(e)[:300])
                return reply(state, call, render(tool, f"Not done: {type(e).__name__}: {e}"), True)
            err = check_write(tool, preview, cfg, ledger)
            if not err and fingerprint(tool.name, args, preview) != current["fingerprint"]:
                err = "the price or terms changed after approval. Get a new quote; a new approval is needed"
            if err:
                trace("tool_blocked", reason=err)
                return reply(state, call, f"Not done: {err}", True)
            if not ledger.begin(key, rid, tool.name, args, current["approver"], approval_id):
                return stop("escalated", f"{tool.name} is already being run elsewhere, key {key}")
            try:
                value = public(tool.run(preview, **args))
            except ProviderError as e:
                ledger.finish(key, "failed", {"error": str(e)})
                trace("tool_error", error=str(e))
                return reply(state, call, render(tool, f"Not done: {e}"), True)
            except Exception as e:
                # UnknownOutcome or any surprise after sending is treated as "may have happened".
                ledger.finish(key, "unknown", {"error": repr(e)[:300]})
                trace("write_unknown", key=key, error=repr(e)[:300])
                return stop("escalated", f"{tool.name} has an unknown outcome; check with the airline, key {key}")
            ledger.finish(key, "done", value)
        trace("tool_result", key=key, approver=current["approver"])
        action = {"action": tool.action, "tool": tool.name, "key": key, "approver": current["approver"],
                  "booking_id": value.get("id") or args.get("booking_id")}
        return reply(state, call, render(tool, value), actions=[*state["actions"], action])

    def finalize(state: State) -> dict[str, Any]:
        tracer.event(state["run_id"], "run_end", status=state["status"], reason=state["reason"],
                     usage=state.get("usage"), actions=state["actions"], result=state.get("result"))
        return {}

    g = StateGraph(State)
    for name, fn in (("intake", timed(intake)), ("model", timed(call_model)), ("gate", timed(gate)),
                     ("approval", approval), ("execute", timed(execute)), ("finalize", finalize)):
        g.add_node(name, fn)
    g.add_edge(START, "intake")
    for name, targets in (("intake", ["model", "finalize"]), ("model", ["model", "gate", "finalize"]),
                          ("gate", ["gate", "model", "approval", "execute", "finalize"]),
                          ("approval", ["gate", "model", "execute"]), ("execute", ["gate", "model", "finalize"])):
        g.add_conditional_edges(name, lambda s: s["next"], targets)
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer)
