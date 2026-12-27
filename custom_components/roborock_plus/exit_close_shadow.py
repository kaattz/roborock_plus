"""Read-only GOTO comparison. Only scalar observations and immutable position samples survive."""
from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .garage_close import PositionWindow, valid_sample
from .garage_door import (
    ACTIVE_CLEANING_STATES,
    DEPARTURE_CLOSE_MIN_DISTANCE_MM,
    DEPARTURE_CLOSE_MIN_SAMPLES,
    DEPARTURE_CLOSE_SETTLE_SECONDS,
)

if TYPE_CHECKING:
    from .exit_sweep import ExitPlan

LOGGER = logging.getLogger(__package__ + '.garage_runtime.exit_shadow')
UNKNOWN = ('unknown', 'evidence_missing')


@dataclass(frozen=True)
class Model:
    """Only for replay with independently checked same-trip geometry and timing."""
    duid: str
    floor: int
    plan: ExitPlan
    age_s: float
    close_error_mm: float
    reviewed_frames: frozenset[str]


@dataclass
class ExitShadow:
    """One attempt. The first clean and close snapshots are never overwritten."""
    target: tuple | None = None
    stages: dict = field(default_factory=dict)
    checks: deque = field(default_factory=lambda: deque(maxlen=64))
    reason: str | None = None
    map_failures: int = 0
    late_map: Any = None
    revoked: bool = False
    model: Model | None = None
    duid: str | None = None

    def mark(self, event, robot, *, target=None, reason=None):
        if event == 'check':
            if 'close' not in self.stages:
                self.checks.append(robot)
        elif event == 'revoke':
            self.revoked = True
        elif event == 'settling':
            self.stages[event] = robot
        else:
            self.stages.setdefault(event, robot)
        if target is not None and self.target is None:
            self.target = target
        if reason:
            self.reason = reason

    def map_result(self, frame):
        if frame is None:
            self.map_failures += 1
        elif ('clean' in self.stages and self.late_map is None
              and frame.completed_at.timestamp() > self.stages['clean'].utc):
            self.late_map = frame


def _usable(robot, model):
    if robot is None or not math.isfinite(model.age_s) or model.age_s <= 0:
        return False
    frame = robot.position_sample
    return (valid_sample(robot, robot.utc, model.age_s) and frame.duid == model.duid
            and frame.map_flag == model.floor and frame.content_id in model.reviewed_frames
            and (frame.x, frame.y) == (robot.x, robot.y))


def _arrival(trip, model, assess):
    stages = trip.stages
    if model is None or trip.duid != model.duid or trip.target is None:
        return UNKNOWN
    if model.plan.verdict != 'pass':
        return model.plan.verdict, model.plan.reason
    goto, first, settled, clean = (stages.get(k) for k in ('goto', 'settling', 'settled', 'clean'))
    if not goto or not first or not settled or not _usable(clean, model):
        return UNKNOWN
    if (goto.map_flag != model.floor or settled.map_flag != model.floor
            or first.map_flag != model.floor or not first.fresh or not settled.fresh
            or any(o.state != 'idle' or o.task_active is not False for o in (first, settled, clean))
            or first.sample_started_utc is None or settled.sample_started_utc is None
            or not goto.utc <= first.sample_started_utc <= first.sample_utc <= first.utc <= settled.utc
            or not first.sample_utc <= settled.sample_started_utc <= settled.sample_utc <= settled.utc
            or first.sample_utc == settled.sample_utc
            or clean.position_sample.requested_at.timestamp() < settled.utc):
        return 'unknown', 'no_post_settle_position'
    if assess is None:
        from .exit_sweep import assess_arrival
        assess = assess_arrival
    result = assess(model.plan, (clean.x, clean.y))
    return result.verdict, result.reason


def _close(trip, model, arrival):
    if 'close' not in trip.stages:
        return 'unknown', 'no_departure_close'
    if (trip.revoked or model is None or arrival[0] != 'pass' or 'working' not in trip.stages
            or not math.isfinite(model.close_error_mm) or model.close_error_mm <= 0):
        return UNKNOWN
    working = trip.stages['working']
    sent = trip.stages['clean'].utc
    if (working.state not in ACTIVE_CLEANING_STATES or working.task_active is not True
            or working.map_flag != model.floor or not working.fresh
            or working.sample_started_utc is None or working.sample_started_utc < sent):
        return UNKNOWN
    window = PositionWindow()
    verdict = UNKNOWN
    previous = working.utc
    for obs in (*trip.checks, trip.stages['close']):
        if obs.utc < previous:
            return UNKNOWN
        previous = obs.utc
        if not _usable(obs, model) or obs.position_sample.requested_at.timestamp() < sent:
            window = PositionWindow()
            verdict = UNKNOWN
            continue
        if obs.state not in ACTIVE_CLEANING_STATES or obs.task_active is not True:
            return 'would_block', 'not_cleaning'
        sweep = model.plan.sweep
        distance = sweep.distance_mm(obs.x, obs.y) - model.close_error_mm
        _, forward = sweep.local_mm(obs.x, obs.y)
        if not math.isfinite(distance) or not math.isfinite(forward):
            return UNKNOWN
        if forward <= sweep.radius_mm + model.close_error_mm:
            window = PositionWindow()
            verdict = ('unknown', 'outside_unverified')
        elif distance < DEPARTURE_CLOSE_MIN_DISTANCE_MM:
            window = PositionWindow()
            verdict = ('would_block', 'clearance_too_small')
        elif window.observe(obs.position_sample, model.age_s, DEPARTURE_CLOSE_SETTLE_SECONDS,
                            DEPARTURE_CLOSE_MIN_SAMPLES):
            verdict = ('pass', 'stable_clearance')
        elif verdict[0] == 'pass':
            verdict = UNKNOWN
    return verdict


def _frame(frame):
    if frame is None:
        return {}
    return {
        'id': frame.request_id, 'content': frame.content_id[:16],
        'requested': frame.requested_at.timestamp(), 'completed': frame.completed_at.timestamp(),
        'floor': frame.map_flag, 'position': (frame.x, frame.y),
    }


def _snapshot(obs):
    if obs is None:
        return None
    return dict(at=obs.utc, status=obs.state, status_start=obs.sample_started_utc,
                status_end=obs.sample_utc, **_frame(obs.position_sample))


def compare(trip, model=None, *, assess=None):
    """Separate geometric arrival from close timing. Neither result can authorize a command."""
    stages = trip.stages
    arrival = _arrival(trip, model, assess)
    return {
        'device': trip.duid, 'target': trip.target, 'candidate': model.plan.candidate if model else None,
        'arrival': arrival, 'close': _close(trip, model, arrival),
        'reason': trip.reason, 'revoked': trip.revoked, 'map_failures': trip.map_failures,
        'late_map': _frame(trip.late_map), 'close_dispatch': _snapshot(stages.get('close')),
        'last_check': _snapshot(trip.checks[-1]) if trip.checks else None,
        **{name: _snapshot(stages.get(name)) for name in
           ('begin', 'goto', 'settling', 'settled', 'clean', 'working', 'end')},
    }


def emit(trip, sink=None):
    """Invoked after the controlling coroutine has yielded. Never retry a failed observer."""
    try:
        report = compare(trip, trip.model)
        if sink is None:
            LOGGER.info('GOTO exit shadow %s', report)
        else:
            sink(report)
    except Exception:
        LOGGER.warning('GOTO exit observation unavailable', exc_info=True)
