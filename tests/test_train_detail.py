import asyncio
import threading
import time

from app import service
from app.compute import compute
from app.geo import BBox

POLAND = BBox(14.0, 49.0, 24.5, 55.0)


class StubSource:
    def __init__(self, agency_id):
        self.source_id, self.agency_id, self.coverage, self.asked = f"gps-{agency_id}", agency_id, POLAND, 0

    async def fetch_within(self, wait_s):
        self.asked += 1
        return [], False


def asked_sources(monkeypatch, agency_id):
    sources = [StubSource("KD"), StubSource("LKA")]
    monkeypatch.setattr(service, "SOURCES", sources)
    asyncio.run(service.gps_by_train(time.time(), None, agency_id))
    return {s.agency_id for s in sources if s.asked}


def test_gps_is_read_only_from_the_carrier_of_the_train(monkeypatch):
    assert asked_sources(monkeypatch, "KD") == {"KD"}
    assert asked_sources(monkeypatch, "PR") == set()
    assert asked_sources(monkeypatch, None) == {"KD", "LKA"}


def test_computations_never_run_side_by_side():
    running = threading.Semaphore(1)

    def work():
        assert running.acquire(blocking=False)
        time.sleep(0.005)
        running.release()

    async def scenario():
        await asyncio.gather(*(compute(work) for _ in range(5)))

    asyncio.run(scenario())
