# Holds

- Only offers with `hold_available: true` can be held.
- A hold reserves a seat until `hold_expires_at`. After that the seat is released and the booking is gone.
- The price may still move before payment. The approval for `pay_hold` shows the price at that time.
- Tell the traveler the deadline. The harness does not send reminders.
