"""Start, resume and inspect runs. A run waiting for approval lives on disk, so any later process can answer."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from .config import Config
from .graph import build_graph
from .ledger import Ledger
from .model import ClaudeModel, ModelClient
from .providers import FlightProvider
from .tools import build_tools
from .tracing import JsonlTracer, Tracer


@dataclass
class RunView:
    run_id: str
    status: str  # completed | awaiting_approval | budget_exceeded | escalated | error | interrupted
    reason: str = ""
    result: dict[str, Any] | None = None
    approval: dict[str, Any] | None = None
    actions: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, float] = field(default_factory=dict)
    loaded: list[str] = field(default_factory=list)


def make_provider(cfg: Config, now: Callable[[], float]) -> FlightProvider:
    if cfg.provider == "mock":
        from .providers.mock import MockAirline
        return MockAirline(cfg.data_dir / "mock_airline.db", now)
    if cfg.provider == "duffel":
        from .providers.duffel import DuffelSandbox
        return DuffelSandbox(os.environ.get("DUFFEL_ACCESS_TOKEN", ""))
    raise ValueError(f"unknown provider {cfg.provider!r}")


class Harness:
    def __init__(self, cfg: Config, model: ModelClient | None = None, provider: FlightProvider | None = None,
                 tracer: Tracer | None = None, travelers: dict[str, Any] | None = None,
                 now: Callable[[], float] = time.time):
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        if travelers is None:
            travelers = json.loads(cfg.travelers_file.read_text()) if cfg.travelers_file.exists() else {}
        self.cfg, self.now = cfg, now
        self.ledger = Ledger(cfg.data_dir / "ledger.db")
        self.provider = provider or make_provider(cfg, now)
        self.tools = build_tools(self.provider, travelers)
        self.tracer = tracer or JsonlTracer(cfg.data_dir / "trace.jsonl")
        self._conn = sqlite3.connect(cfg.data_dir / "checkpoints.db", check_same_thread=False)
        self.graph = build_graph(cfg, model or _LazyClaude(cfg), self.tools, self.ledger, self.tracer,
                                 SqliteSaver(self._conn), now)

    def _config(self, run_id: str) -> dict[str, Any]:
        # Budgets stop the loop with a clear status; the recursion limit is only a backstop.
        return {"configurable": {"thread_id": run_id}, "recursion_limit": 500}

    def _invoke(self, run_id: str, value: Any) -> RunView:
        self.ledger.record_run(run_id, "running")
        # "sync" writes each checkpoint before the next step starts.
        self.graph.invoke(value, self._config(run_id), durability="sync")
        view = self.view(run_id)
        self.ledger.record_run(run_id, view.status)
        return view

    def start(self, request: str) -> RunView:
        run_id = uuid.uuid4().hex[:12]
        return self._invoke(run_id, {"run_id": run_id, "messages": [HumanMessage(request)]})

    def reply(self, run_id: str, text: str) -> RunView:
        view = self.view(run_id)
        if view.status != "completed":
            raise ValueError(f"run is {view.status}; only a completed run can take a reply")
        return self._invoke(run_id, {"messages": [HumanMessage(text)]})

    def decide(self, run_id: str, approve: bool, approver: str, approval_id: str, reason: str = "") -> RunView:
        """Answer the pending request. The ID ties the answer to the exact terms the person saw."""
        if self.view(run_id).status != "awaiting_approval":
            raise ValueError("run is not waiting for approval")
        return self._invoke(run_id, Command(resume={
            "decision": "approve" if approve else "deny", "approver": approver, "approval_id": approval_id,
            "reason": reason}))

    def recover(self, run_id: str) -> RunView:
        """Continue a run whose process died. Writes that already happened are not repeated."""
        if self.view(run_id).status != "interrupted":
            raise ValueError("run is not interrupted")
        return self._invoke(run_id, None)

    def pending(self) -> list[RunView]:
        views = [self.view(run_id) for run_id, _ in self.ledger.runs()]
        return [v for v in views if v.status == "awaiting_approval"]

    def sweep(self) -> list[RunView]:
        """Close approvals that have timed out."""
        return [self.decide(v.run_id, False, "policy:timeout", v.approval["approval_id"], "timed out")
                for v in self.pending() if self.now() >= v.approval["expires_at"]]

    def view(self, run_id: str) -> RunView:
        snap = self.graph.get_state(self._config(run_id))
        s = snap.values
        if not s:
            raise KeyError(f"no run {run_id}")
        base = {"actions": s.get("actions", []), "usage": s.get("usage", {}), "loaded": s.get("loaded", [])}
        if snap.interrupts:
            return RunView(run_id, "awaiting_approval", approval=snap.interrupts[0].value, **base)
        if snap.next:
            return RunView(run_id, "interrupted", "the process stopped before the run ended", **base)
        return RunView(run_id, s["status"], s.get("reason", ""), s.get("result"), None, **base)

    def close(self) -> None:
        self._conn.close()
        self.ledger.close()


class _LazyClaude:
    """Creates the client on first use, so commands that never call the model need no API key."""

    def __init__(self, cfg: Config):
        self.cfg, self.model = cfg, None

    def invoke(self, system, messages, tools):
        self.model = self.model or ClaudeModel(self.cfg.model, self.cfg.max_model_tokens)
        return self.model.invoke(system, messages, tools)
