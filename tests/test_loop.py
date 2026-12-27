"""Loop guarantees: explicit exits, budgets, error handling, honest results, redaction."""
import json

import pytest

from flightharness.config import Budget
from flightharness.graph import fit_context
from flightharness.model import TransientModelError, say, use
from flightharness.tracing import JsonlTracer

SEARCH = ("search_flights", {"origin": "ORD", "destination": "MSP", "departure_date": "2030-03-10"})


def load(name="search"):
    return use(("load_playbook", {"name": name}))


def end(outcome="options_presented", **kw):
    return use(("finish", {"outcome": outcome, "summary": "s", **kw}))


def test_search_needs_no_approval(env):
    v = env.make([load(), use(SEARCH), end()]).start("find")
    assert v.status == "completed" and v.result["outcome"] == "options_presented"
    assert env.tracer.kinds()[0] == "run_start" and env.tracer.kinds()[-1] == "run_end"


@pytest.mark.parametrize("call, text", [
    (("nope", {}), "Unknown tool"),
    (("search_flights", {"origin": "Chicago"}), "Invalid input"),
    (("search_flights", {**SEARCH[1], "departure_date": "2030-02-31"}), "Invalid input"),
    (("search_flights", {**SEARCH[1], "departure_date": "2020-01-01"}), "in the past"),
    (("search_flights", {**SEARCH[1], "return_date": "2030-03-01"}), "before the departure"),
    (("search_flights", {**SEARCH[1], "extra": 1}), "Invalid input"),
    (("get_offer", {"offer_id": "off_missing"}), "not found"),
    (("load_playbook", {"name": "hotel"}), "No such playbook"),
])
def test_bad_calls_go_back_to_the_model(env, call, text):
    v = env.make([load(), use(call), end()]).start("x")
    assert v.status == "completed" and text in env.last_seen()


@pytest.mark.parametrize("budget, tokens, reason", [
    (Budget(max_iterations=3), (1, 1), "max_iterations"),
    (Budget(max_tool_calls=2), (1, 1), "max_tool_calls"),
    (Budget(max_input_tokens=50), (60, 1), "max_input_tokens"),
    (Budget(max_output_tokens=50), (1, 60), "max_output_tokens"),
    (Budget(max_active_seconds=0), (1, 1), "max_active_seconds"),
])
def test_each_budget_stops_the_run(env, budget, tokens, reason):
    script = [use(("load_playbook", {"name": "search"}), tokens=tokens) for _ in range(10)]
    v = env.make(script, budget=budget).start("x")
    assert (v.status, v.reason) == ("budget_exceeded", reason)


def test_approval_request_budget(env):
    offers = [env.offer(day=f"2030-06-0{i}") for i in (1, 2)]
    calls = [use(("book_flight", {"offer_id": o["id"], "traveler_id": "trv_demo"})) for o in offers]
    v = env.make([load("book"), *calls], budget=Budget(max_approval_requests=1)).start("x")
    v = env.approve(v, approve=False)
    assert (v.status, v.reason) == ("budget_exceeded", "max_approval_requests")


def test_repeated_errors_escalate(env):
    v = env.make([use(("nope", {})) for _ in range(5)]).start("x")
    assert v.status == "escalated" and "tool errors" in v.reason


def test_transient_model_error_is_retried_then_fails(env):
    assert env.make([TransientModelError("529"), end("not_possible")]).start("x").status == "completed"
    assert env.make([TransientModelError("529")] * 3).start("x").status == "error"


def test_other_model_error_fails_at_once(env):
    v = env.make([RuntimeError("bad key"), end()]).start("x")
    assert v.status == "error" and len(env.model.calls) == 1


def test_plain_text_is_nudged_then_escalated(env):
    assert env.make([say("done!"), end("not_possible")]).start("x").status == "completed"
    assert env.make([say("done!")] * 3).start("x").status == "escalated"


def test_agent_cannot_claim_a_booking_that_did_not_happen(env):
    v = env.make([end("booked"), end("booked"), end("booked")]).start("x")
    assert v.status == "escalated" and "no such action" in v.reason
    v = env.make([end("options_presented", booking_ids=["bkg_fake"]), end("not_possible")]).start("x")
    assert v.status == "completed" and "bkg_fake" in env.last_seen()


def test_finish_must_be_called_alone(env):
    both = use(("load_playbook", {"name": "search"}), ("finish", {"outcome": "not_possible", "summary": "s"}))
    assert env.make([both, end("not_possible")]).start("x").status == "completed"
    assert "on its own" in env.last_seen()


def test_question_and_reply_continue_the_same_run(env):
    h = env.make([end("needs_input"), end("needs_input", question="Which date?"), load(), end()])
    v = h.start("fly to MSP")
    assert v.result["question"] == "Which date?"
    v = h.reply(v.run_id, "March 10")
    assert v.status == "completed" and v.loaded == ["search"]
    assert v.usage["iterations"] == 4  # the budget carries over


def test_no_playbooks_is_an_error(env):
    import shutil
    shutil.rmtree(env.dir / "playbooks")
    (env.dir / "playbooks").mkdir()
    assert env.make([]).start("x").status == "error"


def test_personal_details_stay_out_of_model_and_trace(env, tmp_path):
    offer = env.offer()
    h = env.make([load("book"), use(("list_travelers", {})),
                  use(("book_flight", {"offer_id": offer["id"], "traveler_id": "trv_demo"})), end("booked")])
    env.approve(h.start("book for me, mail me@example.com"))
    private = ("1990-01-01", "traveler@example.com", "+12025550123", "Sample Traveler")
    seen = str([c["messages"] for c in env.model.calls])
    trace = json.dumps(env.tracer.events)
    assert not any(p in seen or p in trace for p in private) and "me@example.com" not in trace
    JsonlTracer(tmp_path / "t.jsonl").event("r", "k", token="duffel_test_abc", email="a@b.co")
    assert "abc" not in (tmp_path / "t.jsonl").read_text()


def test_context_keeps_playbooks_and_denials(env):
    from langchain_core.messages import HumanMessage, ToolMessage
    big = "x" * 1000
    msgs = [HumanMessage("task"), ToolMessage(big, tool_call_id="1", name="load_playbook"),
            ToolMessage(big, tool_call_id="2", name="search_flights"),
            ToolMessage(big, tool_call_id="3", name="book_flight", status="error"),
            *[HumanMessage("later")] * 6]
    out = fit_context(msgs, 500)
    assert out[1].content == big and out[3].content == big and "removed" in out[2].content


def test_demo_runs(capsys, monkeypatch):
    from conftest import PLAYBOOKS

    from flightharness.cli import main
    monkeypatch.setenv("FLIGHTHARNESS_PLAYBOOKS", str(PLAYBOOKS))
    assert main(["demo", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "recorded: booked" in out and "recorded: cancelled" in out


def test_approval_screen_strips_control_characters():
    from flightharness.cli import clean
    assert "\x1b" not in clean("\x1b[2Jfree flight\n")
