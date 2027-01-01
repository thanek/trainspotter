from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Callable, Iterable, Mapping, Sequence

from google.transit import gtfs_realtime_pb2

from .feeds import WKD
from .realtime import LiveSnapshot, LiveStop, LiveTrip
from .service_day import TZ, gtfs_service_day_start
from .static_db import StaticStop

SOURCE_ID = "wkd-mkuran"

ScheduleLookup = Callable[[Iterable[str]], Mapping[str, Sequence[StaticStop]]]
StopTimeUpdate = gtfs_realtime_pb2.TripUpdate.StopTimeUpdate
TripDescriptor = gtfs_realtime_pb2.TripDescriptor


def _event_time(update: StopTimeUpdate, event: str) -> float | None:
    return float(getattr(update, event).time) if update.HasField(event) and getattr(update, event).time else None


def _live_stop(seq: int, update: StopTimeUpdate) -> LiveStop:
    return LiveStop(
        seq=seq, arr=_event_time(update, "arrival"), dep=_event_time(update, "departure"), confirmed=False,
        cancelled=update.schedule_relationship == StopTimeUpdate.SKIPPED, stop_id=WKD.scoped_id(update.stop_id),
    )


def _service_date(scheduled_s: float, actual: float) -> date:
    nearby = datetime.fromtimestamp(actual, TZ).date()
    return min((nearby + timedelta(days=offset) for offset in (-1, 0, 1)),
               key=lambda d: abs(gtfs_service_day_start(d) + scheduled_s - actual))


def _passed_stops(schedule: Sequence[StaticStop], next_stop: LiveStop, day_start: float,
                  feed_ts: float) -> list[LiveStop]:
    if day_start + schedule[0].dep_s > feed_ts:
        return []
    scheduled = next(s for s in schedule if s.seq == next_stop.seq)
    if next_stop.dep is not None:
        delay = next_stop.dep - day_start - scheduled.dep_s
    else:
        delay = next_stop.arr - day_start - scheduled.arr_s
    delay = max(0.0, delay)
    return [
        LiveStop(seq=s.seq, arr=min(day_start + s.arr_s + delay, feed_ts),
                 dep=min(day_start + s.dep_s + delay, feed_ts), confirmed=False, cancelled=False, stop_id=s.stop_id)
        for s in schedule if s.seq < next_stop.seq
    ]


def _live_trip(update: gtfs_realtime_pb2.TripUpdate, trip_id: str, schedule: Sequence[StaticStop],
               feed_ts: float) -> LiveTrip:
    seq_by_stop = {s.stop_id: s.seq for s in schedule}
    stops = sorted(
        (_live_stop(seq_by_stop[WKD.scoped_id(u.stop_id)], u) for u in update.stop_time_update
         if WKD.scoped_id(u.stop_id) in seq_by_stop),
        key=lambda s: s.seq,
    )
    next_stop = next((s for s in stops if not s.cancelled and (s.arr is not None or s.dep is not None)), None)
    if update.trip.start_date:
        service_day = datetime.strptime(update.trip.start_date, "%Y%m%d").date()
    elif next_stop:
        scheduled = next(s for s in schedule if s.seq == next_stop.seq)
        service_day = _service_date(scheduled.dep_s, next_stop.dep if next_stop.dep is not None else next_stop.arr)
    else:
        service_day = _service_date(schedule[0].dep_s, feed_ts)
    by_seq = {s.seq: s for s in stops}
    if next_stop:
        for passed in _passed_stops(schedule, next_stop, gtfs_service_day_start(service_day), feed_ts):
            by_seq.setdefault(passed.seq, passed)
    return LiveTrip(
        trip_id=trip_id, service_date=service_day.strftime("%Y%m%d"), agency_id=WKD.agency_id, numbers=[],
        cancelled=update.trip.schedule_relationship == TripDescriptor.CANCELED, detour=False,
        stops=[by_seq[seq] for seq in sorted(by_seq)], by_seq=by_seq,
        source_id=SOURCE_ID, confirms_passages=False,
    )


def parse_trip_updates(raw: bytes, schedule_of: ScheduleLookup) -> LiveSnapshot:
    feed = gtfs_realtime_pb2.FeedMessage.FromString(raw)
    feed_ts = float(feed.header.timestamp)
    updates = {WKD.scoped_id(e.trip_update.trip.trip_id): e.trip_update
               for e in feed.entity if e.HasField("trip_update") and e.trip_update.trip.trip_id}
    schedules = schedule_of(updates)
    trips = [_live_trip(update, trip_id, schedules[trip_id], feed_ts)
             for trip_id, update in updates.items() if schedules.get(trip_id)]
    return LiveSnapshot(feed_ts or None, {(t.trip_id, t.service_date): t for t in trips}, {})
