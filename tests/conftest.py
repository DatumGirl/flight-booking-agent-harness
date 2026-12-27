import shutil
from pathlib import Path

import pytest

from flightharness import Config, Harness
from flightharness.model import ScriptedModel
from flightharness.providers.mock import MockAirline
from flightharness.tracing import MemoryTracer

PLAYBOOKS = Path(__file__).parent.parent / "playbooks"
TRAVELERS = {"trv_demo": {
    "label": "Demo traveler", "title": "ms", "given_name": "Sample", "family_name": "Traveler", "gender": "f",
    "born_on": "1990-01-01", "email": "traveler@example.com", "phone_number": "+12025550123"}}
DAY = "2030-03-10"


class Clock:
    t = 1_893_500_000.0  # 1 January 2030

    def __call__(self):
        return self.t


class Env:
    """A harness with a scripted model, mock airline and controllable clock."""

    def __init__(self, tmp: Path):
        self.dir, self.clock, self.tracer = tmp, Clock(), MemoryTracer()
        shutil.copytree(PLAYBOOKS, tmp / "playbooks")
        self.air = MockAirline(tmp / "air.db", self.clock)
        self.h = self.model = None

    def make(self, script, provider=None, **cfg):
        self.model = ScriptedModel(script)
        config = Config(data_dir=self.dir / "data", playbook_dir=self.dir / "playbooks",
                        **({"retry_backoff_s": 0} | cfg))
        self.h = Harness(config, self.model, provider or self.air, self.tracer, TRAVELERS, self.clock)
        return self.h

    def offer(self, fare="Standard", day=DAY):
        return next(o for o in self.air.search("ORD", "MSP", day, None, "economy") if o["fare"] == fare)

    def booking(self, fare="Standard", hold=False):
        return self.air.book(self.offer(fare), TRAVELERS["trv_demo"], hold)

    def approve(self, view, who="anjali", approve=True):
        return self.h.decide(view.run_id, approve, who, view.approval["approval_id"])

    def bookings(self):
        return self.air.db.execute("SELECT COUNT(*) FROM items WHERE kind='booking'").fetchone()[0]

    def last_seen(self):
        """What the model saw as the most recent message."""
        return self.model.calls[-1]["messages"][-1].content


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    if e.h:
        e.h.close()
