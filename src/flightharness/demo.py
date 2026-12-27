"""Offline demo: a scripted model drives the real harness and the mock airline. No keys needed."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from .model import ScriptedModel, use


def last_json(messages, tool: str):
    text = next(m.content for m in reversed(messages) if getattr(m, "name", None) == tool)
    return json.loads(re.search(r"^[\[{].*$", text, re.M)[0])


def booking_script(day: str | None = None) -> ScriptedModel:
    day = day or (date.today() + timedelta(days=30)).isoformat()

    def pick(messages):
        return next(o for o in last_json(messages, "search_flights") if o["fare"] == "Standard")["id"]

    return ScriptedModel([
        use(("load_playbook", {"name": "search"})),
        use(("search_flights", {"origin": "ORD", "destination": "MSP", "departure_date": day})),
        use(("load_playbook", {"name": "book"})),
        use(("load_reference", {"playbook": "book", "name": "fare-conditions"}), ("list_travelers", {})),
        lambda m: use(("book_flight", {"offer_id": pick(m), "traveler_id": "trv_demo"})),
        finish_booking,
        use(("load_playbook", {"name": "cancel"})),
        lambda m: use(("quote_cancellation", {"booking_id": last_json(m, "book_flight")["id"]})),
        lambda m: use(("cancel_booking", {"booking_id": last_json(m, "book_flight")["id"]})),
        finish_cancel,
    ])


def finish_booking(messages):
    last = messages[-1]
    if last.status == "error":
        return use(("finish", {"outcome": "not_possible", "summary": "The booking was not approved."}))
    b = last_json(messages, "book_flight")
    return use(("finish", {"outcome": "booked", "booking_ids": [b["id"]],
                           "summary": f"Booked {b['fare']} fare, {b['total']} {b['currency']}, "
                                      f"reference {b['reference']}."}))


def finish_cancel(messages):
    if messages[-1].status == "error":
        return use(("finish", {"outcome": "not_possible", "summary": "The cancellation was not approved."}))
    b = last_json(messages, "cancel_booking")
    return use(("finish", {"outcome": "cancelled", "booking_ids": [b["id"]],
                           "summary": f"Cancelled. Refund {b['refund']} {b['currency']}."}))
