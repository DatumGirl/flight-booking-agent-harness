---
name: search
version: "1.0"
description: Find and compare flights. Use for any request about options, fares or prices.
tools: [search_flights, get_offer]
references:
  - name: comparing-fares
    when: The traveler asks which option is best, or gives no preference
---
1. Check you have origin, destination and departure date. Ask whether it is a round trip only if the request is unclear. If something is missing, finish with `needs_input`.
2. Call `search_flights`. Turn city names into IATA codes. If a city has several airports, name the one you used in your summary.
3. Drop options over the booking limit and say how many you dropped.
4. Present up to three options. For each: flights and times, total price, and whether it can be changed or refunded and at what cost.
5. If the traveler only wanted options, finish with `options_presented`. If they asked you to book, load the `book` playbook.
