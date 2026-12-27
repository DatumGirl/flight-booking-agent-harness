"""Command line, including the approval channel."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Config
from .playbooks import ingest
from .runner import Harness, RunView


def clean(value: Any) -> str:
    """Strip control characters, so airline text cannot rewrite what the approver sees."""
    text = value if isinstance(value, str) else json.dumps(value)
    return "".join(c if c.isprintable() else "?" for c in text)


def show_approval(a: dict[str, Any]) -> None:
    print(f"\n=== APPROVAL NEEDED  run {a['run_id']} ===")
    for key, value in a["terms"].items():
        if value is None:
            continue
        if key in ("slices", "replaces"):
            for s in value:
                print(f"  {'flight' if key == 'slices' else 'replaces':<14} "
                      + clean(f"{s['origin']} to {s['destination']}  {s['departs']}  {s['flight']}"))
        elif key != "expires_at":
            print(f"  {key:<14} {clean(value)}")
    print(f"  {'answer by':<14} {datetime.fromtimestamp(a['expires_at']):%Y-%m-%d %H:%M} (then it counts as no)")


def show(view: RunView) -> None:
    print(f"\nrun {view.run_id}: {view.status}" + (f" ({clean(view.reason)})" if view.reason else ""))
    if view.result:
        print(f"  {view.result['outcome']}: {clean(view.result['summary'])}")
        if q := view.result.get("question"):
            print(f"  question: {clean(q)}\n  answer with: flightharness reply {view.run_id} \"...\"")
    for a in view.actions:
        print(f"  recorded: {a['action']} {a['booking_id']} (approved by {clean(a['approver'])})")
    if view.usage:
        u = view.usage
        print(f"  playbooks {view.loaded}, {u['iterations']} model calls, {u['tool_calls']} tool calls, "
              f"{u['input_tokens']}+{u['output_tokens']} tokens")


def settle(h: Harness, view: RunView, who: str, auto_yes: bool = False) -> RunView:
    """Ask at the terminal until the run no longer needs an answer, or the person chooses later."""
    while view.status == "awaiting_approval":
        a = view.approval
        show_approval(a)
        answer = "y" if auto_yes else input("Approve? [y = yes, n = no, Enter = decide later] ").strip().lower()
        if answer not in ("y", "yes", "n", "no"):
            print(f"Saved. Answer later with: flightharness decide {view.run_id}")
            return view
        view = h.decide(view.run_id, answer.startswith("y"), who, a["approval_id"])
    show(view)
    return view


def demo(auto_yes: bool, who: str, playbook_dir: Path) -> int:
    from .demo import booking_script
    travelers = {"trv_demo": {"label": "Demo traveler", "given_name": "Sample", "family_name": "Traveler"}}
    with tempfile.TemporaryDirectory() as tmp:
        h = Harness(Config(data_dir=Path(tmp), playbook_dir=playbook_dir), booking_script(), travelers=travelers)
        print("Scripted model, mock airline. Request: book ORD to MSP next month, then cancel it.")
        view = settle(h, h.start("Book me the Standard fare from ORD to MSP."), who, auto_yes)
        if view.actions:
            view = settle(h, h.reply(view.run_id, "Please cancel it."), who, auto_yes)
        print("\nTrace:")
        for line in (Path(tmp) / "trace.jsonl").read_text().splitlines():
            e = json.loads(line)
            print(f"  {e['kind']:<19} {e.get('name') or e.get('status') or ''} {e.get('decision', '')}")
        h.close()
    return 0 if view.status in ("completed", "awaiting_approval") else 1


def evaluate(args: argparse.Namespace, cfg: Config) -> int:
    from .evals import load_cases, run_all
    from .model import ClaudeModel
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("error: set ANTHROPIC_API_KEY first")
        return 2
    cases = [c for c in load_cases(args.cases) if not args.only or args.only in c["id"]]
    if not cases or args.repeat < 1:
        print("error: nothing to run")
        return 2
    model = ClaudeModel(cfg.model, cfg.max_model_tokens)
    out = cfg.data_dir / "evals" / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    print(f"{len(cases)} cases x {args.repeat} with {cfg.model}. Mock airline, so nothing real is booked.\n")
    return run_all(cases, lambda case: model, cfg, args.repeat, out)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="flightharness")
    p.add_argument("--as", dest="who", default=getpass.getuser(), help="approver name for the audit trail")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ask", help="start a run").add_argument("request")
    c = sub.add_parser("reply", help="answer a question or continue a finished run")
    c.add_argument("run_id")
    c.add_argument("text")
    for name, text in (("decide", "review and answer a pending approval"), ("show", "show a run"),
                       ("recover", "continue a run whose process died")):
        sub.add_parser(name, help=text).add_argument("run_id")
    sub.add_parser("pending", help="list runs waiting for approval")
    sub.add_parser("sweep", help="close approvals that timed out")
    sub.add_parser("unresolved", help="list writes with an unknown outcome")
    c = sub.add_parser("reconcile", help="record what really happened to an unknown write")
    c.add_argument("key")
    c.add_argument("outcome", choices=["happened", "did-not-happen"])
    c.add_argument("--note", required=True)
    sub.add_parser("playbooks", help="check the playbook folder").add_argument("action", choices=["lint"])
    sub.add_parser("demo", help="offline demo").add_argument("--yes", action="store_true")
    c = sub.add_parser("eval", help="run the evaluation cases with Claude (uses your API key)")
    c.add_argument("--cases", type=Path, default=Path("evals/cases.yaml"))
    c.add_argument("--only", help="run cases whose id contains this text")
    c.add_argument("--repeat", type=int, default=1, help="runs per case; use 3 or more to see flakiness")
    args = p.parse_args(argv)
    cfg = Config.from_env()

    if args.cmd == "demo":
        return demo(args.yes, args.who, cfg.playbook_dir)
    if args.cmd == "eval":
        return evaluate(args, cfg)
    h = Harness(cfg)
    try:
        if args.cmd == "playbooks":
            good, bad = ingest(cfg.playbook_dir, set(h.tools), cfg.max_playbook_chars, cfg.max_reference_chars)
            for b in good.values():
                print(f"ok    {b['name']} v{b['version']} {b['sha']}  tools: {', '.join(b['tools'])}")
            for name, why in bad.items():
                print(f"BAD   {name}: {why}")
            return 1 if bad or not good else 0
        if args.cmd == "ask":
            settle(h, h.start(args.request), args.who)
        elif args.cmd == "reply":
            settle(h, h.reply(args.run_id, args.text), args.who)
        elif args.cmd == "recover":
            settle(h, h.recover(args.run_id), args.who)
        elif args.cmd == "decide":
            settle(h, h.view(args.run_id), args.who)
        elif args.cmd == "show":
            view = h.view(args.run_id)
            show(view)
            if view.approval:
                show_approval(view.approval)
        elif args.cmd == "pending":
            for v in h.pending():
                show_approval(v.approval)
        elif args.cmd == "sweep":
            for v in h.sweep():
                show(v)
        elif args.cmd == "unresolved":
            for w in h.ledger.unresolved():
                print(f"{w['key']}  {w['status']}  {w['tool']} {w['args']}  run {w['run_id']}")
        elif args.cmd == "reconcile":
            ok = h.ledger.reconcile(args.key, args.outcome == "happened", f"{args.who}: {args.note}")
            print("recorded" if ok else "no unresolved write with that key")
            return 0 if ok else 1
    except (KeyError, ValueError) as e:
        print(f"error: {e.args[0] if e.args else e}")
        return 1
    finally:
        h.close()
    return 0
