"""A fictional airline stored in SQLite, so bookings survive between commands. Fares are deterministic."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .base import ProviderError

CENTS = Decimal("0.01")
#        name        price  refundable cancel_fee changeable change_fee hold
FARES = [("Saver", "1.00", False, "0", False, "0", False),
         ("Standard", "1.15", True, "25", True, "15", True),
         ("Flex", "1.70", True, "0", True, "0", True)]


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


class MockAirline:
    def __init__(self, path: Path | str, now: Callable[[], float] = time.time, offer_ttl_s: float = 3600):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.execute("CREATE TABLE IF NOT EXISTS items (id TEXT PRIMARY KEY, kind TEXT, body TEXT)")
        self.now, self.ttl = now, offer_ttl_s
        self.fare_note = "Mock fare. Carry-on included."

    # -- storage
    def _new_id(self, kind: str) -> str:
        n = self.db.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        return f"{kind}_{n + 1:05d}"

    def _put(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        self.db.execute("INSERT OR REPLACE INTO items VALUES (?,?,?)", (body["id"], kind, json.dumps(body)))
        return body

    def _get(self, kind: str, item_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT body FROM items WHERE id=? AND kind=?", (item_id, kind)).fetchone()
        if not row:
            raise ProviderError(f"{kind} {item_id} not found")
        return json.loads(row[0])

    def _live(self, kind: str, item_id: str) -> dict[str, Any]:
        item = self._get(kind, item_id)
        if item["expires_ts"] <= self.now():
            raise ProviderError(f"{item_id} has expired; get a new quote")
        return item

    # -- reads
    def _leg(self, origin: str, destination: str, date: str) -> tuple[dict[str, Any], Decimal]:
        h = int(hashlib.sha256(f"{origin}{destination}{date}".encode()).hexdigest(), 16)
        leg = {"origin": origin, "destination": destination, "flight": f"XM{100 + h % 800}",
               "departs": f"{date}T{6 + h % 14:02d}:{(h // 7) % 6}0"}
        return leg, Decimal(40 + (h // 11) % 35)

    def search(self, origin, destination, departure_date, return_date, cabin):
        legs = [self._leg(origin, destination, departure_date)]
        if return_date:
            legs.append(self._leg(destination, origin, return_date))
        base = sum((price for _, price in legs), Decimal(0)) * (3 if cabin == "business" else 1)
        offers = []
        for name, mult, refundable, cancel_fee, changeable, change_fee, hold in FARES:
            offers.append(self._put("offer", {
                "id": self._new_id("off"), "carrier": "Mock Air", "fare": name, "cabin": cabin,
                "slices": [leg for leg, _ in legs], "total": str((base * Decimal(mult)).quantize(CENTS)),
                "currency": "USD", "refundable": refundable, "cancel_fee": cancel_fee,
                "changeable": changeable, "change_fee": change_fee, "hold_available": hold,
                "note": self.fare_note, "expires_ts": self.now() + self.ttl,
                "expires_at": iso(self.now() + self.ttl)}))
        return offers

    def get_offer(self, offer_id):
        return self._live("offer", offer_id)

    def get_booking(self, booking_id):
        b = self._get("booking", booking_id)
        if b["status"] == "held" and b["hold_expires_ts"] <= self.now():
            b["status"] = "expired"
        return b

    def quote_changes(self, booking_id, slice_index, new_date):
        b = self.get_booking(booking_id)
        if b["status"] != "confirmed":
            raise ProviderError(f"a {b['status']} booking cannot be changed")
        if not b["changeable"]:
            raise ProviderError(f"{b['fare']} fares cannot be changed")
        if slice_index >= len(b["slices"]):
            raise ProviderError("no such flight on this booking")
        old = b["slices"][slice_index]
        new, price = self._leg(old["origin"], old["destination"], new_date)
        _, old_price = self._leg(old["origin"], old["destination"], old["departs"][:10])
        diff = max(price - old_price, Decimal(0)).quantize(CENTS)
        amount = diff + Decimal(b["change_fee"])
        slices = list(b["slices"])
        slices[slice_index] = new
        return [self._put("change", {
            "id": self._new_id("chg"), "booking_id": booking_id, "slices": slices, "fee": b["change_fee"],
            "change_amount": str(amount.quantize(CENTS)), "currency": b["currency"],
            "new_total": str((Decimal(b["total"]) + amount).quantize(CENTS)),
            "expires_ts": self.now() + self.ttl, "expires_at": iso(self.now() + self.ttl)})]

    def get_change_quote(self, booking_id, change_offer_id):
        quote = self._live("change", change_offer_id)
        if quote["booking_id"] != booking_id:
            raise ProviderError("that change quote belongs to another booking")
        return quote

    def quote_cancellation(self, booking_id):
        b = self.get_booking(booking_id)
        if b["status"] not in ("confirmed", "held"):
            raise ProviderError(f"booking is already {b['status']}")
        refund = Decimal(0)
        if b["status"] == "confirmed" and b["refundable"]:
            refund = max(Decimal(b["total"]) - Decimal(b["cancel_fee"]), Decimal(0))
        return {"id": f"cxl_{booking_id}", "booking_id": booking_id, "paid": b["paid"],
                "refund": str(refund.quantize(CENTS)), "currency": b["currency"], "refund_to": "original payment",
                "slices": b["slices"], "expires_at": iso(self.now() + self.ttl)}

    # -- writes
    def book(self, offer, traveler, hold):
        offer = self._live("offer", offer["id"])
        if hold and not offer["hold_available"]:
            raise ProviderError(f"{offer['fare']} fares cannot be held")
        who = hashlib.sha256(json.dumps(traveler, sort_keys=True).encode()).hexdigest()[:16]
        for (body,) in self.db.execute("SELECT body FROM items WHERE kind='booking'"):
            other = json.loads(body)
            if other["who"] == who and other["slices"] == offer["slices"] \
                    and self.get_booking(other["id"])["status"] in ("confirmed", "held"):
                raise ProviderError(f"duplicate_booking: already booked as {other['id']}")
        ident = self._new_id("bkg")
        return self._put("booking", {
            **{k: offer[k] for k in ("carrier", "fare", "slices", "total", "currency", "refundable",
                                     "cancel_fee", "changeable", "change_fee")},
            "id": ident, "reference": hashlib.sha256(ident.encode()).hexdigest()[:6].upper(), "who": who,
            "status": "held" if hold else "confirmed", "paid": "0.00" if hold else offer["total"],
            "hold_expires_ts": self.now() + 86400, "hold_expires_at": iso(self.now() + 86400)})

    def pay(self, booking):
        b = self.get_booking(booking["id"])
        if b["status"] != "held":
            raise ProviderError(f"a {b['status']} booking cannot be paid")
        return self._put("booking", {**b, "status": "confirmed", "paid": b["total"]})

    def confirm_change(self, quote):
        b = self.get_booking(quote["booking_id"])
        return self._put("booking", {**b, "slices": quote["slices"], "total": quote["new_total"],
                                     "paid": quote["new_total"]})

    def confirm_cancellation(self, quote):
        b = self.get_booking(quote["booking_id"])
        return self._put("booking", {**b, "status": "cancelled", "refund": quote["refund"]})
