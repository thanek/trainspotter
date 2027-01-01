from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from .config import settings

TZ = ZoneInfo(settings.timezone)


def gtfs_service_day_start(d: date) -> float:
    # GTFS: noon minus 12h, not midnight (matters on DST days).
    return datetime(d.year, d.month, d.day, 12, tzinfo=TZ).timestamp() - 12 * 3600
