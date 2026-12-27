---
name: change
version: "1.0"
description: Move a flight on an existing booking to another date.
tools: [get_booking, quote_change, change_booking]
references:
  - name: change-costs
    when: The change costs more than the traveler expects, or the fare cannot be changed
---
1. You need a booking ID, which flight to move, and the new date. Ask if one is missing.
2. Call `get_booking`. Stop if the booking is not confirmed.
3. Call `quote_change`. `slice_index` 0 is the first flight and 1 is the return.
4. If there are several quotes, take the cheapest unless the traveler gave a preference.
5. Call `change_booking`. A person will be asked to approve the cost.
6. Finish with `changed`. Include the new flight, what was charged and the new total.
