---
name: cancel
version: "1.0"
description: Cancel a booking and check the refund.
tools: [get_booking, quote_cancellation, cancel_booking]
references:
  - name: refunds
    when: The refund is zero or less than the traveler paid
---
1. You need a booking ID. If the traveler described a trip and did not give an ID, ask for it.
2. Call `quote_cancellation` to see the refund.
3. If the refund is zero and the traveler has not said they accept that, finish with `needs_input` and tell them the amount.
4. Call `cancel_booking`. It cannot be undone, and a person will be asked to approve.
5. Finish with `cancelled`. Include the refund amount and where it goes.
