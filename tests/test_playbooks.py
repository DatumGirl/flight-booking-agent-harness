"""Progressive ingestion: what is visible when, what unlocks what, and version pinning."""
import pytest

from flightharness.model import use
from flightharness.playbooks import ingest
from flightharness.tools import build_tools

DONE = use(("finish", {"outcome": "not_possible", "summary": "done"}))
CONTROL = {"load_playbook", "load_reference", "finish"}


def finish():
    return DONE.model_copy(update={"tool_calls": [{**DONE.tool_calls[0], "id": "f1"}]})


def test_run_starts_with_the_index_only(env):
    env.make([finish()]).start("hi")
    call = env.model.calls[0]
    assert set(call["tools"]) == CONTROL
    assert "- cancel: Cancel a booking" in call["system"]
    assert "quote_cancellation" not in call["system"]


def test_loading_a_playbook_unlocks_only_its_tools(env):
    env.make([use(("load_playbook", {"name": "search"})), finish()]).start("find a flight")
    assert set(env.model.calls[1]["tools"]) == CONTROL | {"search_flights", "get_offer"}
    text = env.last_seen()
    assert "Call `search_flights`" in text and "comparing-fares:" in text
    assert "never the price of one direction" not in text  # level 3 is not loaded yet


def test_reference_is_loaded_on_request_and_needs_its_playbook(env):
    ref = ("load_reference", {"playbook": "search", "name": "comparing-fares"})
    env.make([use(ref), use(("load_playbook", {"name": "search"})), use(ref), finish()]).start("x")
    assert "Load that playbook first" in env.model.calls[1]["messages"][-1].content
    assert "never the price of one direction" in env.last_seen()


def test_locked_tool_is_refused_without_asking_a_human(env):
    b = env.booking()
    v = env.make([use(("cancel_booking", {"booking_id": b["id"]})), finish()]).start("cancel")
    assert v.status == "completed"
    assert "locked" in env.last_seen() and "['cancel']" in env.last_seen()
    assert "approval_requested" not in env.tracer.kinds()


def test_new_playbook_is_picked_up_on_next_run_and_old_run_stays_pinned(env):
    h = env.make([finish(), use(("load_playbook", {"name": "search"})), finish(), finish()])
    first = h.start("one")
    folder = env.dir / "playbooks" / "disruption"
    folder.mkdir()
    (folder / "PLAYBOOK.md").write_text(
        "---\nname: disruption\ndescription: Help after an airline cancels.\ntools: [get_booking]\n---\nSteps.")
    search = env.dir / "playbooks" / "search" / "PLAYBOOK.md"
    search.write_text(search.read_text() + "\nEDITED")
    h.reply(first.run_id, "two")
    assert "EDITED" not in env.last_seen()
    assert "disruption" not in env.model.calls[-1]["system"]
    h.start("three")
    assert "disruption" in env.model.calls[-1]["system"]


@pytest.mark.parametrize("front, reason", [
    ("name: bad\ndescription: x\ntools: [wire_money]", "unknown tools"),
    ("name: bad\ndescription: x\napproval: none", "not allowed"),
    ("name: other\ndescription: x", "match the folder"),
    ("name: bad\ndescription: x\nreferences: [{name: gone, when: y}]", "missing reference"),
    ("name: bad\ndescription: x\nreferences: [{name: ../../secret, when: y}]", "bad reference name"),
    ("name: [", "invalid frontmatter"),
])
def test_bad_playbook_is_rejected_and_others_still_load(env, front, reason):
    folder = env.dir / "playbooks" / "bad"
    folder.mkdir()
    (folder / "PLAYBOOK.md").write_text(f"---\n{front}\n---\nbody")
    good, bad = ingest(env.dir / "playbooks", set(build_tools(env.air, {})))
    assert reason in bad["bad"]
    assert set(good) == {"search", "book", "change", "cancel"}


def test_symlink_out_of_the_folder_is_rejected(env):
    secret = env.dir / "secret.md"
    secret.write_text("private")
    folder = env.dir / "playbooks" / "bad"
    (folder / "references").mkdir(parents=True)
    (folder / "references" / "leak.md").symlink_to(secret)
    (folder / "PLAYBOOK.md").write_text(
        "---\nname: bad\ndescription: x\nreferences: [{name: leak, when: y}]\n---\nbody")
    _, bad = ingest(env.dir / "playbooks", set())
    assert "leaves the playbook folder" in bad["bad"]
