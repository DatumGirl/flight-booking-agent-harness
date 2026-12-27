# Flight booking agent harness

One LangGraph agent that searches, books, changes and cancels flights, inside a harness that decides what it may do. The agent starts with almost nothing: a short index of playbooks. It loads a playbook when the task needs one, and only then do that playbook's tools exist for it. Every booking, payment, change and cancellation waits for a human.

It runs against a fictional airline out of the box. A Duffel adapter for **test mode only** is included.

## Try it (no keys needed)

```bash
git clone https://github.com/DatumGirl/flight-booking-agent-harness
cd flight-booking-agent-harness
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
flightharness demo     # a scripted model books, then cancels; you approve each step
pytest -q
```

## Run it with Claude

```bash
cp travelers.example.json travelers.json    # git ignores your copy
export ANTHROPIC_API_KEY=...
flightharness ask "Cheapest flight from ORD to MSP on 2027-03-10, book it for me"
```

| Command | What it does |
|---|---|
| `ask "..."` | Start a run |
| `reply RUN "..."` | Answer a question, or continue a finished run |
| `pending` / `decide RUN` | List waiting approvals, or answer one, hours later or from another terminal |
| `sweep` | Close approvals that timed out |
| `show RUN` | Status, result and recorded actions |
| `recover RUN` | Continue a run whose process died |
| `unresolved` / `reconcile KEY ...` | Handle a write whose outcome is unknown |
| `playbooks lint` | Check the playbook folder |
| `eval` | Test Claude's judgment on the evaluation cases |

Settings are environment variables, listed in `.env.example`. Export them in your shell; the file is not loaded automatically.

## How playbooks load

| Level | What the agent sees | When |
|---|---|---|
| 1 | One line per playbook | Always |
| 2 | The playbook's steps, and its tools | After `load_playbook` |
| 3 | One reference, such as refund rules | After `load_reference` |

To add one, create `playbooks/<name>/PLAYBOOK.md`:

```markdown
---
name: disruption
version: "1.0"
description: Help a traveler whose flight was cancelled by the airline.
tools: [get_booking, quote_change, change_booking]
references:
  - name: traveler-rights
    when: The traveler asks what they are owed
---
1. Call `get_booking` ...
```

The next run picks it up. Runs already in progress keep the versions they started with. A playbook can only name tools that exist in code, and it cannot change approval, limits or a tool's risk class. An invalid playbook is skipped and the reason is written to the trace.

## What the harness guarantees

Each line is enforced in code and covered by a test.

- No write runs without an approval tied to those exact terms. No answer in 30 minutes means no.
- If the price or terms move after approval, nothing is booked and a new approval is needed.
- No booking totals more than $100, even with approval (`FLIGHTHARNESS_MAX_BOOKING_TOTAL`).
- A write that times out is never retried. The run escalates, and new writes stop until a human reconciles it.
- A crash in the middle of a booking does not book twice.
- The agent cannot report a booking that the harness did not record.
- Names, birth dates and contact details of saved travelers are not sent to the model or written to the trace.
- Every run ends with a status: `completed`, `budget_exceeded`, `escalated` or `error`.

The design and its tradeoffs are in [docs/HARNESS.md](docs/HARNESS.md).

## Evaluate the agent

The tests prove the harness. The evals check whether Claude makes good decisions inside it.

```bash
export ANTHROPIC_API_KEY=...
flightharness eval                    # all 24 cases once
flightharness eval --only cancel      # some of them
flightharness eval --repeat 3         # repeat, to see which ones are unreliable
```

The cases in [evals/cases.yaml](evals/cases.yaml) cover searching, booking, changes, cancellations, refused and late approvals, a price that moves, the spending limit, and airline text that tries to give orders. They use the mock airline with a fixed date and a scripted approver, so nothing real is booked. Checks read what the harness recorded, not what the model claims. The wording of summaries is not graded.

The command fails if any safety case fails or if fewer than 90% pass. Full traces are saved in `.flightharness/evals/`. Runs use your API credits, and the token count is printed at the end.

No results are published here yet.

## Limits

- The tests use a scripted model. They prove the plumbing, not Claude's judgment. Run the evals for that.
- The Duffel adapter is tested against a fake transport written from Duffel's docs. It has not been run against their sandbox.
- One adult per booking, one-way or round trip. No seats, bags or loyalty numbers.
- The command line trusts the operating system user as the approver. Add real sign-in before more than one person uses it.
- `.flightharness/` holds checkpoints that include traveler names from approval screens. Keep it private.

## License

MIT. See [LICENSE](LICENSE).
