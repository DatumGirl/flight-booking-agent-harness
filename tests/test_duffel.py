"""Duffel adapter contract, against a fake transport. No network."""
import json

import pytest

from flightharness.providers import ProviderError, UnknownOutcome
from flightharness.providers.duffel import DuffelSandbox

SLICE = {"id": "sli_1", "origin": {"iata_code": "JFK"}, "destination": {"iata_code": "EWR"}, "segments": [{
    "departing_at": "2030-03-10T09:00:00", "marketing_carrier": {"iata_code": "ZZ"},
    "marketing_carrier_flight_number": "0101"}]}
OFFER = {"id": "off_1", "owner": {"name": "Duffel Airways"}, "slices": [SLICE], "total_amount": "80.00",
         "total_currency": "USD", "expires_at": "2030-01-01T00:00:00Z", "passengers": [{"id": "pas_1"}],
         "payment_requirements": {"requires_instant_payment": False},
         "conditions": {"refund_before_departure": None, "change_before_departure": {
             "allowed": True, "penalty_amount": "10.00"}}}
ORDER = {"id": "ord_1", "booking_reference": "ABC123", "owner": {"name": "Duffel Airways"}, "slices": [SLICE],
         "total_amount": "80.00", "total_currency": "USD", "live_mode": False,
         "payment_status": {"awaiting_payment": False}}
TRAVELER = dict.fromkeys(("title", "given_name", "family_name", "gender", "born_on", "email", "phone_number"), "x")


def client(*responses):
    sent, queue = [], list(responses)

    def transport(method, url, headers, body, timeout):
        sent.append((method, url.removeprefix("https://api.duffel.com"), json.loads(body)["data"] if body else None))
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item[0], json.dumps(item[1]).encode()
    return DuffelSandbox("duffel_test_x", transport), sent


def ok(data):
    return 200, {"data": data}


@pytest.mark.parametrize("token", ["", "duffel_live_x"])
def test_only_test_tokens_are_accepted(token):
    with pytest.raises(ValueError):
        DuffelSandbox(token)


def test_booking_pays_the_quoted_amount():
    d, sent = client(ok(OFFER), ok(ORDER))
    offer = d.get_offer("off_1")
    assert offer["refundable"] is None and offer["hold_available"]
    assert d.book(offer, TRAVELER, hold=False)["status"] == "confirmed"
    body = sent[1][2]
    assert body["type"] == "instant" and body["passengers"][0]["id"] == "pas_1"
    assert body["payments"] == [{"type": "balance", "amount": "80.00", "currency": "USD"}]


def test_hold_sends_no_payment():
    d, sent = client(ok(OFFER), ok({**ORDER, "payment_status": {"awaiting_payment": True}}))
    assert d.book(d.get_offer("off_1"), TRAVELER, hold=True)["status"] == "held"
    assert sent[1][2]["type"] == "hold" and "payments" not in sent[1][2]


@pytest.mark.parametrize("response, error", [
    (TimeoutError(), UnknownOutcome),
    ((500, {"errors": [{"code": "internal_server_error"}]}), UnknownOutcome),
    ((504, {}), UnknownOutcome),
    ((200, {}), UnknownOutcome),
    (ok({**ORDER, "live_mode": True}), UnknownOutcome),
    ((502, {"errors": [{"code": "order_not_created"}]}), ProviderError),
    ((422, {"errors": [{"code": "offer_no_longer_available"}]}), ProviderError),
])
def test_write_errors_separate_no_from_maybe(response, error):
    d, _ = client(ok(OFFER), response)
    with pytest.raises(error):
        d.book(d.get_offer("off_1"), TRAVELER, hold=False)


def test_read_timeout_is_a_plain_error():
    with pytest.raises(ProviderError):
        client(TimeoutError())[0].get_offer("off_1")


def test_cancellation_is_quoted_then_confirmed():
    d, sent = client(ok(ORDER), ok({"id": "ore_1", "refund_amount": "70.00", "refund_currency": "USD",
                                    "refund_to": "balance", "expires_at": None}), ok({}))
    quote = d.quote_cancellation("ord_1")
    assert quote["refund"] == "70.00"
    d.confirm_cancellation(quote)
    assert sent[2][:2] == ("POST", "/air/order_cancellations/ore_1/actions/confirm")


CHANGE = {"id": "oco_1", "change_total_amount": "15.00", "change_total_currency": "USD",
          "penalty_total_amount": "10.00", "expires_at": "2030-01-01T00:00:00Z",
          "slices": {"add": [SLICE], "remove": [SLICE]}}


def test_change_pays_only_the_approved_amount():
    pending = {"id": "oce_1", "change_total_amount": "15.00", "change_total_currency": "USD"}
    d, sent = client(ok(ORDER), ok(CHANGE), ok(pending), ok({}))
    quote = d.get_change_quote("ord_1", "oco_1")
    assert quote["new_total"] == "95.00"
    d.confirm_change(quote)
    assert sent[3][2]["payment"]["amount"] == "15.00"
    d, sent = client(ok(ORDER), ok(CHANGE), ok({**pending, "change_total_amount": "40.00"}))
    with pytest.raises(ProviderError):
        d.confirm_change(d.get_change_quote("ord_1", "oco_1"))
    assert len(sent) == 3  # never confirmed


def test_change_quote_must_match_the_booking():
    other = {**CHANGE, "slices": {"add": [SLICE], "remove": [{**SLICE, "id": "sli_other"}]}}
    with pytest.raises(ProviderError):
        client(ok(ORDER), ok(other))[0].get_change_quote("ord_1", "oco_1")
