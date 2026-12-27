"""Duffel adapter, test mode only (https://duffel.com/docs/api/overview/test-mode).

Duffel tells callers not to retry a 500, because the airline may have acted. So on a write, only a clear
rejection counts as "nothing happened"; a timeout or other server error raises UnknownOutcome.
"""
from __future__ import annotations

import gzip
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from urllib.parse import quote as q

from .base import ProviderError, UnknownOutcome

BASE = "https://api.duffel.com"
Transport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, bytes]]


def http(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw, enc = r.status, r.read(), r.headers.get("Content-Encoding")
    except urllib.error.HTTPError as e:
        status, raw, enc = e.code, e.read(), e.headers.get("Content-Encoding")
    return status, gzip.decompress(raw) if enc == "gzip" else raw


class DuffelSandbox:
    def __init__(self, token: str, transport: Transport = http, max_offers: int = 8):
        if not token.startswith("duffel_test_"):
            raise ValueError("Only duffel_test_ tokens are accepted; this harness does not book live flights")
        self.token, self.transport, self.max_offers = token, transport, max_offers

    def _call(self, method: str, path: str, data: dict | None = None, *, write: bool = False) -> Any:
        headers = {"Authorization": f"Bearer {self.token}", "Duffel-Version": "v2", "Accept": "application/json",
                   "Accept-Encoding": "gzip", "Content-Type": "application/json"}
        body = json.dumps({"data": data}).encode() if data is not None else None
        try:
            # Order creation can take up to two minutes on the airline's side.
            status, raw = self.transport(method, BASE + path, headers, body, 130 if write else 60)
        except OSError as e:
            raise (UnknownOutcome if write else ProviderError)(f"no response: {type(e).__name__}") from e
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = {}
        if 200 <= status < 300:
            if "data" not in payload:
                raise (UnknownOutcome if write else ProviderError)(f"HTTP {status} without a readable body")
            result = payload["data"]
            if isinstance(result, dict) and result.get("live_mode"):
                raise (UnknownOutcome if write else ProviderError)("unexpected live-mode response")
            return result
        error = (payload.get("errors") or [{}])[0]
        message = f"{error.get('code', 'http_error')}: {error.get('message', f'HTTP {status}')}"
        if write and status >= 500 and error.get("code") != "order_not_created":
            raise UnknownOutcome(message)
        raise ProviderError(message)

    # -- mapping
    @staticmethod
    def _slices(slices: list[dict]) -> list[dict[str, Any]]:
        out = []
        for s in slices:
            seg = s["segments"]
            carrier = seg[0].get("marketing_carrier") or {}
            out.append({"origin": s["origin"]["iata_code"], "destination": s["destination"]["iata_code"],
                        "flight": f"{carrier.get('iata_code', '')}{seg[0].get('marketing_carrier_flight_number', '')}",
                        "departs": seg[0]["departing_at"], "stops": len(seg) - 1})
        return out

    def _offer(self, o: dict) -> dict[str, Any]:
        cond = o.get("conditions") or {}
        refund, change = (cond.get(f"{k}_before_departure") or {} for k in ("refund", "change"))
        instant = (o.get("payment_requirements") or {}).get("requires_instant_payment", True)
        return {"id": o["id"], "carrier": o["owner"]["name"], "slices": self._slices(o["slices"]),
                "total": o["total_amount"], "currency": o["total_currency"],
                "refundable": refund.get("allowed"), "cancel_fee": refund.get("penalty_amount"),
                "changeable": change.get("allowed"), "change_fee": change.get("penalty_amount"),
                "hold_available": not instant, "expires_at": o["expires_at"],
                "passenger_ids": [p["id"] for p in o["passengers"]]}

    def _booking(self, o: dict) -> dict[str, Any]:
        pay = o.get("payment_status") or {}
        held = bool(pay.get("awaiting_payment"))
        return {"id": o["id"], "reference": o.get("booking_reference"), "carrier": o["owner"]["name"],
                "slices": self._slices(o["slices"]), "total": o["total_amount"], "currency": o["total_currency"],
                "status": "cancelled" if o.get("cancelled_at") else "held" if held else "confirmed",
                "paid": "0.00" if held else o["total_amount"], "hold_expires_at": pay.get("payment_required_by"),
                "slice_ids": [s["id"] for s in o["slices"]]}

    def _change(self, c: dict, order: dict) -> dict[str, Any]:
        """Only the replaced flights appear in a change offer, so show added and removed."""
        amount = Decimal(c["change_total_amount"])
        return {"id": c["id"], "booking_id": order["id"], "slices": self._slices(c["slices"]["add"]),
                "replaces": self._slices(c["slices"]["remove"]), "fee": c.get("penalty_total_amount"),
                "change_amount": str(amount), "currency": c["change_total_currency"],
                "new_total": str(Decimal(order["total"]) + amount), "expires_at": c.get("expires_at")}

    # -- reads
    def search(self, origin, destination, departure_date, return_date, cabin):
        slices = [{"origin": origin, "destination": destination, "departure_date": departure_date}]
        if return_date:
            slices.append({"origin": destination, "destination": origin, "departure_date": return_date})
        data = self._call("POST", "/air/offer_requests?return_offers=true",
                          {"slices": slices, "passengers": [{"type": "adult"}], "cabin_class": cabin})
        offers = sorted(data.get("offers", []), key=lambda o: Decimal(o["total_amount"]))
        return [self._offer(o) for o in offers[:self.max_offers]]

    def get_offer(self, offer_id):
        return self._offer(self._call("GET", f"/air/offers/{q(offer_id, safe='')}"))

    def get_booking(self, booking_id):
        return self._booking(self._call("GET", f"/air/orders/{q(booking_id, safe='')}"))

    def quote_changes(self, booking_id, slice_index, new_date):
        b = self.get_booking(booking_id)
        if slice_index >= len(b["slices"]):
            raise ProviderError("no such flight on this booking")
        old = b["slices"][slice_index]
        data = self._call("POST", "/air/order_change_requests", {"order_id": booking_id, "slices": {
            "remove": [{"slice_id": b["slice_ids"][slice_index]}],
            "add": [{"origin": old["origin"], "destination": old["destination"], "departure_date": new_date,
                     "cabin_class": "economy"}]}})
        return [self._change(c, b) for c in data.get("order_change_offers", [])[:self.max_offers]]

    def get_change_quote(self, booking_id, change_offer_id):
        b = self.get_booking(booking_id)
        c = self._call("GET", f"/air/order_change_offers/{q(change_offer_id, safe='')}")
        removed = {s["id"] for s in c["slices"]["remove"] if s.get("id")}
        if not removed or not removed <= set(b["slice_ids"]):
            raise ProviderError("cannot match that change quote to this booking")
        return self._change(c, b)

    def quote_cancellation(self, booking_id):
        b = self.get_booking(booking_id)
        c = self._call("POST", "/air/order_cancellations", {"order_id": booking_id})
        return {"id": c["id"], "booking_id": booking_id, "paid": b["paid"], "refund": c["refund_amount"] or "0.00",
                "currency": c["refund_currency"] or b["currency"], "refund_to": c["refund_to"],
                "slices": b["slices"], "expires_at": c.get("expires_at")}

    # -- writes
    def book(self, offer, traveler, hold):
        if hold and not offer["hold_available"]:
            raise ProviderError("this fare cannot be held")
        person = {k: traveler[k] for k in ("title", "given_name", "family_name", "gender", "born_on", "email",
                                           "phone_number")}
        data: dict[str, Any] = {"type": "hold" if hold else "instant", "selected_offers": [offer["id"]],
                                "passengers": [{"id": offer["passenger_ids"][0], **person}]}
        if not hold:
            data["payments"] = [{"type": "balance", "amount": offer["total"], "currency": offer["currency"]}]
        return self._booking(self._call("POST", "/air/orders", data, write=True))

    def pay(self, booking):
        self._call("POST", "/air/payments", {"order_id": booking["id"], "payment": {
            "type": "balance", "amount": booking["total"], "currency": booking["currency"]}}, write=True)
        return {**booking, "status": "confirmed", "paid": booking["total"]}

    def confirm_change(self, quote):
        pending = self._call("POST", "/air/order_changes", {"selected_order_change_offer": quote["id"]})
        if Decimal(pending["change_total_amount"]) != Decimal(quote["change_amount"]) \
                or pending["change_total_currency"] != quote["currency"]:
            raise ProviderError("the change price moved; get a new quote")
        body: dict[str, Any] = {}
        if Decimal(quote["change_amount"]) > 0:
            body["payment"] = {"type": "balance", "amount": pending["change_total_amount"],
                               "currency": pending["change_total_currency"]}
        self._call("POST", f"/air/order_changes/{q(pending['id'], safe='')}/actions/confirm", body, write=True)
        return {"id": quote["booking_id"], "status": "confirmed", "slices": quote["slices"],
                "total": quote["new_total"], "currency": quote["currency"]}

    def confirm_cancellation(self, quote):
        self._call("POST", f"/air/order_cancellations/{q(quote['id'], safe='')}/actions/confirm", write=True)
        return {"id": quote["booking_id"], "status": "cancelled", "refund": quote["refund"],
                "currency": quote["currency"]}
