from __future__ import annotations

from dataclasses import dataclass

from .config import settings


@dataclass(frozen=True, slots=True)
class StaticFeed:
    name: str
    url: str
    required: bool = True
    id_prefix: str = ""
    agency_id: str | None = None

    @property
    def archive_name(self) -> str:
        return f"{self.name}.zip"

    def scoped_id(self, raw: str | None) -> str | None:
        return f"{self.id_prefix}{raw}" if raw else None

    def scoped_agency_id(self, raw: str | None) -> str | None:
        return self.agency_id or raw


POLISH_TRAINS = StaticFeed("polish_trains", settings.gtfs_url)
WKD = StaticFeed("wkd", settings.wkd_gtfs_url, required=False, id_prefix="WKD_", agency_id="WKD")
STATIC_FEEDS = (POLISH_TRAINS, WKD)
