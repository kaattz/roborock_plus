"""Evidence for one close. No HA cover attribute certifies these physical bounds."""
from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


#: Minimum confirmed distance from the door sweep (or danger zone) before closing behind a departing robot.
DEPARTURE_CLOSE_MIN_DISTANCE_MM = 1500.0

#: Continuous stable duration beyond the safe distance before closing.
DEPARTURE_CLOSE_SETTLE_SECONDS = 15.0

#: Distinct position/status samples required during the departure settle window.
DEPARTURE_CLOSE_MIN_SAMPLES = 2

#: Distance below which an in-flight departure close must abort (stop door + pause robot).
DEPARTURE_CLOSE_ABORT_DISTANCE_MM = 800.0


@dataclass(frozen=True)
class CloseProtection:
    """Independent, installation-specific evidence. No provider on endpoint-only doors.

    Reserve is the remaining travel before impact at the abort threshold, after
    body and geometry allowances. Reaction includes monitoring, dispatch, and
    braking to a verified hold. Sensor lag precedes the RPC request.
    """
    reserve_mm: float
    max_speed_mm_s: float
    sensor_lag_s: float
    reaction_s: float
    uncertainty_mm: float
    verified: Callable[[], bool]
    moving: Callable[[], bool]
    held: Callable[[], bool]

    def max_age(self, threshold: float) -> float:
        bounds = (self.reserve_mm, self.max_speed_mm_s, self.sensor_lag_s,
                  self.reaction_s, self.uncertainty_mm)
        if not all(type(n) in (float, int) and math.isfinite(n) and n > 0 for n in bounds):
            return 0
        if self.reserve_mm > threshold or self.reaction_s <= POLL_SECONDS or self.verified() is not True:
            return 0
        age = self.reserve_mm / self.max_speed_mm_s - self.sensor_lag_s - self.reaction_s
        return age if math.isfinite(age) and age > 0 else 0


POLL_SECONDS = 0.2


def valid_sample(robot: Any, now: float, age: float) -> bool:
    """A successful response is an upper bound on observation time only."""
    sample = getattr(robot, 'position_sample', None)
    if sample is None or not robot.fresh or not robot.position_trusted:
        return False
    if (sample.state != robot.state or sample.map_flag != robot.map_flag
            or not sample.content_id or sample.request_id <= 0
            or sample.requested_at.utcoffset() is None or sample.completed_at.utcoffset() is None):
        return False
    start, end = sample.requested_at.timestamp(), sample.completed_at.timestamp()
    status = robot.sample_started_utc
    return (status is not None and now - age <= status <= robot.sample_utc <= now
            and now - age <= start <= end <= now)


@dataclass(frozen=True)
class CloseReference:
    revision: str
    generation: int
    marker: tuple[float, float]


@dataclass
class PositionWindow:
    """Independent frames in a continuous interval, scoped to one operation."""
    first_end: float | None = None
    last: Any = None
    seen: set[str] = field(default_factory=set)
    reference: CloseReference | None = None
    last_marker: tuple[float, float] | None = None

    def accept_reference(self, reference: CloseReference | None) -> bool:
        """Keep the same calibration and a stable marker throughout one close."""
        from .door_sweep_map_reference import _CELL_MM

        if self.first_end is None:
            return True
        if reference is None or self.reference is None:
            return reference is self.reference
        if (reference.revision != self.reference.revision
                or reference.generation != self.reference.generation
                or self.last_marker is None
                or math.dist(reference.marker, self.reference.marker) >= _CELL_MM
                or math.dist(reference.marker, self.last_marker) >= _CELL_MM):
            return False
        # Dispatch and travel checks do not append frames to the settle window.
        self.last_marker = reference.marker
        return True

    def observe(self, sample: Any, gap: float, duration: float, count: int, *,
                reference: CloseReference | None = None) -> bool:
        start = sample.requested_at.timestamp()
        end = sample.completed_at.timestamp()
        if self.last is not None and sample != self.last:
            if (sample.request_id <= self.last.request_id or sample.content_id in self.seen
                    or start < self.last.completed_at.timestamp()
                    or (sample.duid, sample.map_flag, sample.state) !=
                    (self.last.duid, self.last.map_flag, self.last.state)):
                self.first_end = self.last = None
                self.seen.clear()
                return False
            if end - self.last.requested_at.timestamp() > gap:
                self.first_end = None
                self.seen.clear()
        if self.first_end is None:
            self.first_end = end
            self.reference = reference
            self.last_marker = reference.marker if reference is not None else None
        self.last = sample
        self.seen.add(sample.content_id)
        return len(self.seen) >= count and start - self.first_end >= duration
