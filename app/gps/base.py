from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

from ..geo import BBox


@dataclass(frozen=True, slots=True)
class TripHint:
    numbers: frozenset[str] = frozenset()
    origin: str | None = None
    destination: str | None = None

    @property
    def is_empty(self) -> bool:
        return not (self.numbers or self.origin or self.destination)


@dataclass(frozen=True, slots=True)
class GpsFix:
    source: str
    agency_id: str
    lat: float
    lon: float
    observed_at: float
    hint: TripHint
    status: Literal["moving", "at_stop", "unknown"] = "unknown"
    bearing: float | None = None
    speed_kmh: float | None = None


class GpsSource(ABC):
    source_id: str
    agency_id: str
    coverage: BBox

    @abstractmethod
    async def fetch_within(self, wait_s: float) -> tuple[list[GpsFix], bool]: ...

    async def prepare(self) -> None:
        return None

    async def aclose(self) -> None:
        return None
