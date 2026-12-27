"""Hard rules. They run before a human is asked and again just before execution. Approval cannot override them."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from .config import Config
from .ledger import Ledger
from .tools import Tool


def check_read(args: dict[str, Any], today: date) -> str | None:
    dates = {k: date.fromisoformat(args[k]) for k in ("departure_date", "return_date", "new_date") if args.get(k)}
    if any(d < today for d in dates.values()):
        return "travel dates cannot be in the past"
    if "return_date" in dates and dates["return_date"] < dates["departure_date"]:
        return "the return date is before the departure date"
    if args.get("origin") and args.get("origin") == args.get("destination"):
        return "origin and destination are the same"
    return None


def check_write(tool: Tool, preview: dict[str, Any], cfg: Config, ledger: Ledger) -> str | None:
    if stuck := ledger.unresolved():
        return (f"an earlier {stuck[0]['tool']} has an unknown outcome; a human must reconcile "
                f"{stuck[0]['key']} before any new write")
    if tool.side_effect == "destructive":
        return None  # cancelling never spends money
    if preview.get("currency") != cfg.currency:
        return f"only {cfg.currency} bookings are allowed, this one is in {preview.get('currency')}"
    try:
        total = Decimal(preview["booking_total"])
        charge = Decimal(preview["charge_now"])
    except (KeyError, InvalidOperation, TypeError):
        return "the total price could not be read"
    if not (total.is_finite() and charge.is_finite()):
        return "the total price could not be read"
    if max(total, charge) > cfg.max_booking_total:
        return f"total {total} {cfg.currency} is over the hard limit of {cfg.max_booking_total} per booking"
    return None
