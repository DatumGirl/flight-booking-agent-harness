"""All limits and settings live here. Nothing else in the code hard-codes a limit."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class Budget:
    """Totals for one run, including follow-up replies. Time spent waiting for a human is not counted."""
    max_iterations: int = 20
    max_tool_calls: int = 40
    max_input_tokens: int = 300_000
    max_output_tokens: int = 20_000
    max_active_seconds: float = 300.0
    max_approval_requests: int = 5


@dataclass(frozen=True)
class Config:
    data_dir: Path = Path(".flightharness")
    playbook_dir: Path = Path("playbooks")
    travelers_file: Path = Path("travelers.json")
    provider: str = "mock"
    model: str = "claude-sonnet-5-6"
    max_model_tokens: int = 4096
    budget: Budget = field(default_factory=Budget)
    # Hard rule: applies even when a human approves.
    max_booking_total: Decimal = Decimal("100")
    currency: str = "USD"
    approval_timeout_s: float = 30 * 60
    max_output_repairs: int = 2
    max_consecutive_errors: int = 3
    model_retries: int = 2
    retry_backoff_s: float = 1.0
    context_chars: int = 60_000
    max_playbook_chars: int = 6_000
    max_reference_chars: int = 8_000

    @classmethod
    def from_env(cls, **overrides) -> Config:
        env = os.environ
        values: dict = {}
        if v := env.get("FLIGHTHARNESS_PROVIDER"):
            values["provider"] = v
        if v := env.get("FLIGHTHARNESS_MODEL"):
            values["model"] = v
        if v := env.get("FLIGHTHARNESS_MAX_BOOKING_TOTAL"):
            values["max_booking_total"] = Decimal(v)
        if v := env.get("FLIGHTHARNESS_CURRENCY"):
            values["currency"] = v
        if v := env.get("FLIGHTHARNESS_APPROVAL_MINUTES"):
            values["approval_timeout_s"] = float(v) * 60
        for key, name in (("data_dir", "DATA_DIR"), ("playbook_dir", "PLAYBOOKS"),
                          ("travelers_file", "TRAVELERS")):
            if v := env.get(f"FLIGHTHARNESS_{name}"):
                values[key] = Path(v)
        return cls(**(values | overrides))
