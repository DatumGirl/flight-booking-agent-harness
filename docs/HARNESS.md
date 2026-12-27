# Harness design

## One run

```mermaid
flowchart TD
    A[Request] --> B[intake: read and pin playbooks]
    B --> C[model]
    C -->|tool calls| D[gate: unlocked? valid? within hard rules?]
    D -->|refused| C
    D -->|load playbook or reference| C
    D -->|read| F[execute]
    D -->|write| E[approval: pause for a human]
    E -->|no, or timed out| C
    E -->|yes| F
    F -->|result, or terms changed| C
    F -->|unknown outcome| H[escalated]
    D -->|finish matches the record| G[completed]
    C -->|limit reached| I[budget_exceeded]
```

Calls in one model turn are handled one at a time, so two writes always get two approvals.

## 1. Loop and control flow

One agent in one tool loop. Playbooks give it the structure that separate agents would otherwise provide. `approval` is its own node with nothing but the interrupt, because LangGraph re-runs a node from its first line on resume.

## 2. Model

Claude through `langchain-anthropic`, set by `FLIGHTHARNESS_MODEL`. Transient errors get two retries with backoff. There is no fallback model: for bookings, stopping is better than a quiet quality drop.

## 3. Tools

| Tool | Class | Unlocked by |
|---|---|---|
| `load_playbook`, `load_reference`, `finish` | control | always |
| `search_flights`, `get_offer` | read | search, book |
| `list_travelers` | read | book |
| `get_booking` | read | book, change, cancel |
| `quote_change` | read | change |
| `quote_cancellation` | read | cancel |
| `hold_flight`, `book_flight`, `pay_hold` | write | book |
| `change_booking` | write | change |
| `cancel_booking` | destructive | cancel |

All flight tool output is treated as untrusted and capped at 8,000 characters. Inputs are checked against a JSON schema. Duffel calls time out after 60 seconds, or 130 for writes, because an airline can take up to two minutes to create an order.

A write tool must define a `preview`. It fetches the current terms from the provider, and those are what the approver sees and what is paid. The model never supplies a price.

## 4. Approval

- **Who:** the person at the command line, now or later. Another channel, such as Slack, can call `Harness.decide` with the same approval ID.
- **Timeout:** 30 minutes, or when the quote expires if that is sooner. Then it is a no.
- **Binding:** a yes counts only for the approval ID it was given for. Just before execution the terms are fetched again and must match.
- **After a no:** the same action cannot be requested again in that turn. If the traveler replies with a new message, it can.
- **Audit:** the trace and the ledger record who approved what.

**Hard rules no approver can override** (`policy.py`): $100 maximum per booking, counted on the new total after a change; USD only; no new write while an earlier one is unresolved.

## 5. Budgets

| Limit | Value |
|---|---|
| Model calls | 20 |
| Tool calls | 40 |
| Input / output tokens | 300,000 / 20,000 |
| Active time | 300 s, not counting time waiting for a human |
| Approval requests | 5, so a confused agent cannot wear the approver down |

Limits cover the whole run including replies. They are checked between steps, so one model call can go slightly past a token or time limit.

## 6. Context

The three playbook levels keep the prompt small. Above 60,000 characters, the oldest tool results are replaced with a short note. Requests, playbooks, errors and denials are never dropped.

## 7. State

| File in `.flightharness/` | Holds |
|---|---|
| `checkpoints.db` | Run state after every step, including pinned playbooks |
| `ledger.db` | Every write, with its status and approver |
| `trace.jsonl` | Redacted events |
| `mock_airline.db` | The fictional airline |

There is no memory across runs. Traveler details live in `travelers.json` and are joined in only when a booking is sent. Nothing is deleted automatically.

## 8. Output

Runs end through `finish` with an outcome, a summary and booking IDs. The harness rejects an outcome such as `booked` unless it recorded that action in this turn. Two repairs are allowed, then the run escalates. The summary text itself is not fact-checked, so programs should read `actions`, which the harness writes.

## 9. Failures

| Failure | Result |
|---|---|
| Invalid input, unknown or locked tool, read error | Returned to the model; three in a row escalates |
| Airline clearly rejects a write | Returned to the model; may be tried again with a new approval |
| Timeout, server error or surprise during a write | `escalated`, never retried |
| Process dies | `recover` continues; a write left in progress escalates |
| Model unavailable | `error` |

**Safe failure mode:** stop, take no further action, and leave a human the ledger key to check.

Duffel's docs say not to retry a 500, because the airline may have acted. That is why the adapter separates "no" from "maybe".

## 10. Observability

JSONL events: run start and end, model calls, playbooks and references loaded with version and hash, approvals, blocked calls and tool results. Implement `Tracer.event` to send them to MLflow or OpenTelemetry.

Saved traveler fields, email addresses, phone numbers and API tokens are redacted. A name typed into a request is not.

## 11. Security

- **Airline text** could carry instructions. It is delimited, but the real control is that no write runs without approval of terms fetched from the provider.
- **The approval screen** removes control characters, so airline text cannot rewrite it.
- **Playbooks** are trusted instructions. Review changes to them like code.
- **Live bookings** are not possible: the Duffel adapter refuses any token that is not a test token.

## 12. Open questions

- Is $100 right? It blocks many real fares.
- Which approval channel should follow the command line?
- How long should checkpoints and traces be kept?
- Which real requests should form the first eval set?
