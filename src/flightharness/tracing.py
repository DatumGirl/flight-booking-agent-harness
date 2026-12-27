"""Structured run events with redaction. Add an MLflow or OpenTelemetry sink by implementing `event`."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Protocol

REDACT_KEYS = {"given_name", "family_name", "born_on", "email", "phone_number", "title", "gender", "traveler"}
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"\+\d[\d ()-]{7,}\d")
_TOKEN = re.compile(r"\b(?:duffel_(?:test|live)_|sk-)[\w-]+")


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "[redacted]" if k in REDACT_KEYS else redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        for pattern in (_EMAIL, _PHONE, _TOKEN):
            value = pattern.sub("[redacted]", value)
    return value


class Tracer(Protocol):
    def event(self, run_id: str, kind: str, **data: Any) -> None: ...


class JsonlTracer:
    def __init__(self, path: Path):
        self.path = path

    def event(self, run_id: str, kind: str, **data: Any) -> None:
        record = {"ts": round(time.time(), 3), "run_id": run_id, "kind": kind, **redact(data)}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")


class MemoryTracer:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def event(self, run_id: str, kind: str, **data: Any) -> None:
        self.events.append({"run_id": run_id, "kind": kind, **redact(data)})

    def kinds(self) -> list[str]:
        return [e["kind"] for e in self.events]
