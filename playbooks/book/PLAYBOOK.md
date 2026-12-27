---
name: book
version: "1.0"
description: Hold or book a flight and pay for a held booking. Use once the traveler wants a specific flight.
tools: [search_flights, get_offer, list_travelers, get_booking, hold_flight, book_flight, pay_hold]
references:
  - name: fare-conditions
    when: Before booking a fare that is not refundable or not changeable, or if asked about conditions
  - name: holds
    when: The traveler wants to reserve now and pay later
---
1. Be sure which flight the traveler means. If two offers fit, finish with `needs_input` and ask.
2. Call `list_travelers` and pick the traveler. If there is more than one and the request does not say who, ask.
3. Call `get_offer` to confirm the price and conditions are current.
4. Call `book_flight` to book and pay, or `hold_flight` to reserve. A person will be asked to approve.
5. If the result says the price or terms changed, call `get_offer` again and request a new approval once.
6. Finish with `booked` or `held`. Include the reference, total, and change and refund conditions.
