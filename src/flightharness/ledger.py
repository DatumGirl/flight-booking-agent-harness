"""Write ledger. Records every write before it is sent, so a crash or timeout never causes a second one."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any


def action_key(tool: str, args: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps([tool, args], sort_keys=True).encode()).hexdigest()[:24]


class Ledger:
    """States: in_flight -> done | failed | unknown. Only `failed` may be attempted again."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.execute("CREATE TABLE IF NOT EXISTS writes (key TEXT PRIMARY KEY, run_id TEXT, tool TEXT,"
                        " args TEXT, approver TEXT, approval_id TEXT, status TEXT, result TEXT, updated REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, status TEXT, updated REAL)")

    def lookup(self, key: str) -> tuple[str | None, str | None, Any]:
        row = self.db.execute("SELECT status, approval_id, result FROM writes WHERE key=?", (key,)).fetchone()
        return (row[0], row[1], json.loads(row[2]) if row[2] else None) if row else (None, None, None)

    def begin(self, key: str, run_id: str, tool: str, args: dict, approver: str, approval_id: str) -> bool:
        """Atomically claim the write. False means another process has it, or it already happened."""
        row = (key, run_id, tool, json.dumps(args, sort_keys=True), approver, approval_id, "in_flight", None,
               time.time())
        if self.db.execute("INSERT OR IGNORE INTO writes VALUES (?,?,?,?,?,?,?,?,?)", row).rowcount:
            return True
        return bool(self.db.execute(
            "UPDATE writes SET status='in_flight', run_id=?, approver=?, approval_id=?, updated=?"
            " WHERE key=? AND status='failed'", (run_id, approver, approval_id, time.time(), key)).rowcount)

    def finish(self, key: str, status: str, result: Any = None) -> None:
        self.db.execute("UPDATE writes SET status=?, result=?, updated=? WHERE key=?",
                        (status, json.dumps(result), time.time(), key))

    def unresolved(self) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT key, run_id, tool, args, status FROM writes"
                               " WHERE status IN ('unknown','in_flight')").fetchall()
        return [dict(zip(("key", "run_id", "tool", "args", "status"), r, strict=True)) for r in rows]

    def reconcile(self, key: str, happened: bool, note: str) -> bool:
        """A human checked with the airline and records what really happened."""
        return bool(self.db.execute(
            "UPDATE writes SET status=?, result=?, updated=? WHERE key=? AND status IN ('unknown','in_flight')",
            ("done" if happened else "failed", json.dumps({"reconciled": note}), time.time(), key)).rowcount)

    def record_run(self, run_id: str, status: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?)", (run_id, status, time.time()))

    def runs(self, status: str | None = None) -> list[tuple[str, str]]:
        sql = "SELECT run_id, status FROM runs"
        if status:
            return self.db.execute(sql + " WHERE status=? ORDER BY updated", (status,)).fetchall()
        return self.db.execute(sql + " ORDER BY updated").fetchall()

    def close(self) -> None:
        self.db.close()
