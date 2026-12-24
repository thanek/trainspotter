from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..geo import Polyline, haversine_km
from .base import GpsFix, TripHint

MAX_DISTANCE_FROM_ROUTE_KM = 3
MAX_DISTANCE_FROM_ESTIMATE_KM = 25


@dataclass(frozen=True, slots=True)
class Candidate:
    train_id: str
    agency_id: str
    numbers: frozenset[str]
    origin: str
    destination: str
    lat: float
    lon: float
    route: Polyline | None


def _fits_hint(candidate: Candidate, hint: TripHint) -> bool:
    if hint.numbers:
        return not hint.numbers.isdisjoint(candidate.numbers)
    return hint.origin in (None, candidate.origin) and hint.destination in (None, candidate.destination)


def _is_plausible(candidate: Candidate, fix: GpsFix, distance_km: float) -> bool:
    if not fix.hint.numbers and distance_km > MAX_DISTANCE_FROM_ESTIMATE_KM:
        return False
    return candidate.route is None or candidate.route.distance_km(fix.lat, fix.lon) <= MAX_DISTANCE_FROM_ROUTE_KM


def match_fixes(candidates: Iterable[Candidate], fixes: Iterable[GpsFix]) -> dict[str, GpsFix]:
    candidates = list(candidates)
    pairs = []
    for fix in fixes:
        for candidate in candidates:
            if candidate.agency_id != fix.agency_id or not _fits_hint(candidate, fix.hint):
                continue
            distance_km = haversine_km(fix.lat, fix.lon, candidate.lat, candidate.lon)
            if _is_plausible(candidate, fix, distance_km):
                pairs.append((distance_km, candidate.train_id, fix))
    matched: dict[str, GpsFix] = {}
    used: set[int] = set()
    for _, train_id, fix in sorted(pairs, key=lambda pair: pair[:2]):
        if train_id not in matched and id(fix) not in used:
            matched[train_id] = fix
            used.add(id(fix))
    return matched
