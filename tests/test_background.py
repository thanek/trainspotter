import asyncio
import time

import pytest

from app import static_db
from app.background import refresh_due
from app.caching import AsyncCache
from app.config import settings
from app.realtime import LiveFeed, LiveSnapshot
from app.static_db import StaticData


class StubFeed(LiveFeed):
    def __init__(self, delay_s=0.0, error=None):
        super().__init__("stub", "http://stub", lambda raw: None)
        self.delay_s, self.error, self.downloads = delay_s, error, 0

    async def _download(self):
        self.downloads += 1
        await asyncio.sleep(self.delay_s)
        if self.error:
            raise self.error
        self.snapshot = LiveSnapshot(time.time(), {}, {})


def age(feed, seconds):
    feed._last_attempt_at -= seconds


def test_first_request_waits_for_the_first_snapshot():
    feed = StubFeed(delay_s=0.01)
    assert asyncio.run(feed.get()) is feed.snapshot is not None


def test_expired_snapshot_is_served_at_once_and_refreshed_in_background():
    async def scenario():
        feed = StubFeed()
        first = await feed.get()
        age(feed, settings.live_feed_cache_ttl_s)
        feed.delay_s = 0.01
        assert await feed.get() is first
        await feed._refreshing
        assert await feed.get() is not first
        assert feed.downloads == 2

    asyncio.run(scenario())


def test_concurrent_requests_share_one_download():
    async def scenario():
        feed = StubFeed(delay_s=0.01)
        await asyncio.gather(feed.get(), feed.get(), feed.keep_fresh())
        assert feed.downloads == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("used_ago_s, age_s, downloads", [
    (0, settings.live_feed_cache_ttl_s, 2),
    (3600, settings.live_feed_cache_ttl_s, 1),
    (3600, settings.live_feed_idle_refresh_s, 2),
])
def test_background_refresh_is_slower_when_nobody_uses_the_app(used_ago_s, age_s, downloads):
    async def scenario():
        feed = StubFeed()
        await feed.get()
        feed._last_used_at -= used_ago_s
        age(feed, age_s)
        await feed.keep_fresh()
        assert feed.downloads == downloads

    asyncio.run(scenario())


def test_failed_refresh_keeps_the_last_snapshot():
    async def scenario():
        feed = StubFeed()
        first = await feed.get()
        age(feed, settings.live_feed_idle_refresh_s)
        feed.error = OSError("down")
        await feed.keep_fresh()
        assert feed.snapshot is first
        assert feed.last_error == "OSError: down"

    asyncio.run(scenario())


def test_slow_cache_returns_the_previous_value_as_pending():
    async def scenario():
        values = iter(["old", "new"])
        release = asyncio.Event()
        release.set()

        async def load():
            await release.wait()
            return next(values)

        cache = AsyncCache(load, ttl_s=0, retry_s=0)
        assert await cache.get_within(1) == ("old", False)
        release.clear()
        assert await cache.get_within(0.01) == ("old", True)
        release.set()
        assert await cache.get_within(1) == ("new", False)

    asyncio.run(scenario())


class StubStatic:
    def __init__(self, usable):
        self.usable = usable

    def ensure_fresh(self):
        pass


class BrokenSource:
    async def prepare(self):
        raise OSError("down")


def test_background_tick_waits_for_the_timetable_and_survives_source_errors():
    async def scenario():
        feed = StubFeed()
        await refresh_due(StubStatic(usable=False), [feed], [BrokenSource()])
        assert feed.downloads == 0
        await refresh_due(StubStatic(usable=True), [feed], [BrokenSource()])
        assert feed.downloads == 1

    asyncio.run(scenario())


def run_import_with(tmp_path, monkeypatch, script):
    interpreter = tmp_path / "python"
    interpreter.write_text(f"#!/bin/sh\n{script}\n")
    interpreter.chmod(0o755)
    monkeypatch.setattr(static_db.sys, "executable", str(interpreter))
    static = StaticData(tmp_path / "gtfs.sqlite")
    static.ensure_fresh()
    return static


def wait_until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_failed_import_is_reported_and_not_retried_at_once(tmp_path, monkeypatch):
    static = run_import_with(tmp_path, monkeypatch, "echo 'ConnectError: down'; exit 1")
    wait_until(lambda: not static.importing)
    assert static.last_error == "ConnectError: down"
    static.ensure_fresh()
    assert not static.importing


def test_closing_stops_a_running_import(tmp_path, monkeypatch):
    static = run_import_with(tmp_path, monkeypatch, "exec sleep 30")
    wait_until(lambda: static._import_process is not None)
    static.close()
    wait_until(lambda: not static.importing)
    assert static._import_process.returncode != 0
