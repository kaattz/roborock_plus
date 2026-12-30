"""Physical departures: short remote drive, projected waypoint and display-only cache."""
from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from dataclasses import dataclass
import logging
import math
from typing import TYPE_CHECKING, Any, NamedTuple

from . import garage_geometry
from .garage_config import resolve_exit_direction, resolve_exit_target
from .garage_types import GarageControlError
from .v1_map_access import position_content

_LOGGER = logging.getLogger(__package__ + ".garage_runtime")

# Commands that begin cleaning. ``app_goto_target`` is deliberately absent: it is
# the vehicle for the controlled exit itself, so treating it as a clean would
# recurse.
CONTROLLED_EXIT_COMMANDS = frozenset({
    'app_start', 'app_segment_clean', 'app_zoned_clean', 'app_spot',
})


if TYPE_CHECKING:
    from .garage_runtime import GarageRuntime, RobotObservation


class FixedOpening(NamedTuple):
    epoch: int
    floor: int
    revision: str
    first_end: float
    deadline: float


@dataclass
class ShortExit:
    """One a143 departure. A push or cached read can veto, never grant a clean."""

    floor: int
    revision: str
    sent: float
    last_end: float
    max_age: float
    manual: bool = False
    idle_seen: bool = False
    missing_at: float | None = None
    idle_since: float | None = None
    settled: bool = False
    fault: str | None = None

    def wait_for_floor(self, state: str, now: float) -> bool:
        """Only missing identity may wait. Never roll the motion phase back."""
        if state == 'idle' and self.manual:
            self.idle_seen = True
        elif state != 'manual_mode' or self.idle_seen:
            return False
        self.missing_at = now
        self.idle_since = None
        self.settled = False
        return True

    def reject_status(self, detail: str, robot: RobotObservation, max_age: float) -> None:
        """Record the first loss at observation time, before a good poll can hide it."""
        if self.fault:
            return
        self.fault = 'dock_status_unverified'
        start, end = robot.sample_started_utc, robot.sample_utc
        _LOGGER.warning(
            'Garage short exit status rejected: detail=%s state=%s limit=%.3fs age=%s gap=%s',
            detail, robot.state, max_age,
            round(robot.utc - start, 3) if start is not None else None,
            round(end - self.last_end, 3) if end is not None else None,
        )

    def observe(self, robot: RobotObservation, max_age: float) -> None:
        """Check timing after the runtime has checked floor, task flags and SDK."""
        start, end = robot.sample_started_utc, robot.sample_utc
        if start is None or end is None or not robot.utc - max_age <= start <= end <= robot.utc:
            self.reject_status('request_timing', robot, max_age)
            return
        if end - self.last_end > max_age:
            self.reject_status('poll_gap', robot, max_age)
            return
        if start <= self.sent or end == self.last_end:
            return
        if start < self.last_end or end < self.last_end:
            self.reject_status('overlap', robot, max_age)
            return
        self.last_end = end
        if robot.state == 'manual_mode' and not self.idle_seen:
            self.manual = True
        elif robot.state == 'idle' and self.manual and robot.task_active is False:
            self.idle_seen = True
            # A response already in flight at map loss cannot prove recovery.
            if self.missing_at is not None and start <= self.missing_at:
                return
            self.missing_at = None
            if self.idle_since is None:
                self.idle_since = end
            elif start >= self.idle_since + 1:
                self.settled = True
        elif self.manual or not robot.docked:
            self.fault = 'controlled_exit_failed'


def legacy_preview_target(self: GarageRuntime):
    """Cache the display point, never the settings used to drive out."""
    if not self._cabinet_configured:
        source = self._exit_geometry()
    else:
        from .door_sweep_store import STORAGE_KEY
        from .garage_close import valid_sample

        store = self.hass.data.get(STORAGE_KEY)
        if store is None:
            return None
        record = store.for_motion(self.coordinator.duid)
        robot = self.controller.robot
        if robot.docked and self.uses_parked_center:
            if not self._dock_settled(robot):
                return None
            frame = self._current_dock_frame()
        else:
            if not valid_sample(robot, self.utc(), self._observation_max_age()):
                return None
            frame = robot.position_sample
        if frame is None or not record:
            return None
        source = (record, frame, robot.docked, robot.map_flag, robot.x, robot.y,
                  self.uses_parked_center, self.controller.phase, self._passage_image_id())
        if record.get('passage_reference_version') != 3:
            # Older confirmations also depend on mutable rectangle and upgrade state.
            source = None
    from .door_sweep_context import saved_map_added_at

    api = self.coordinator.properties_api
    raw = getattr(position_content(self.coordinator), 'raw_api_response', None)
    flag = getattr(getattr(api, 'status', None), 'current_map', None)
    floor = getattr(getattr(api, 'home', None), 'current_map_data', None)
    # Only cache immutable map bytes. Recheck freshness and the effective
    # installation above on every read, even if the raw frame is unchanged.
    key = (source, flag, getattr(floor, 'map_flag', None), saved_map_added_at(api, flag),
           self.controller.command_epoch, self.controller.held_at_door, self.binding,
           self.controller.binding, self.entry.options.get('garage_bindings', {}).get(self.coordinator.duid))
    cached = self._legacy_preview
    if source is not None and cached and cached[0] is raw and cached[1] == key:
        return cached[2]
    settings = self._legacy_exit_settings()
    result = settings['x'], settings['y'], settings.get('revision')
    if source is not None and isinstance(raw, bytes):
        self._legacy_preview = raw, copy.deepcopy(key), result
    else:
        self._legacy_preview = None
    return result


def diagnostic_exit_clearance(self: GarageRuntime) -> dict:
    """Display only. Dispatch always evaluates the live geometry independently."""
    info = {'legacy_target': None, 'revision': None, 'reason': None,
            'cabinet_configured': self._cabinet_configured, 'controlled_exit_method': None}
    if self._closed:
        info['reason'] = 'runtime_unavailable'
    elif self._uses_short_exit:
        info['controlled_exit_method'] = 'app_rc_start'
    elif self.binding.get('controlled_exit_enabled'):
        try:
            result = self._legacy_preview_target()
            if result is None:
                self._legacy_preview = None
                info['reason'] = 'exit_target_unavailable'
            else:
                x, y, info['revision'] = result
                info['legacy_target'] = {'x': x, 'y': y}
        except (AttributeError, ValueError, TypeError, KeyError, OverflowError) as err:
            self._legacy_preview = None
            info['reason'] = getattr(err, 'reason', 'exit_target_unavailable')
    return info


def exit_geometry(self: GarageRuntime) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]] | None:
    """Return (dock, zone_min, zone_max), or None when either is unreadable."""
    zone = self._zone_provider()
    if zone is None:
        return None
    try:
        map_data = position_content(self.coordinator).map_data
        charger = getattr(map_data, 'charger', None)
    except (AttributeError, TypeError):
        return None
    if charger is None:
        return None
    dock_x, dock_y = getattr(charger, 'x', None), getattr(charger, 'y', None)
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
               for v in (dock_x, dock_y)):
        return None
    return (
        (float(dock_x), float(dock_y)),
        (float(zone.min_x), float(zone.min_y)),
        (float(zone.max_x), float(zone.max_y)),
    )


def controlled_exit_distance(self: GarageRuntime) -> int | None:
    """Return the configured distance to drive past the zone edge."""
    value = self.binding.get('controlled_exit_distance_mm')
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return int(value)
    return None


def controlled_exit_settings(self: GarageRuntime) -> dict[str, Any]:
    return self._legacy_exit_settings()


def legacy_exit_settings(self: GarageRuntime) -> dict[str, Any]:
    """Resolve the waypoint from direction and distance.

    Raises when it cannot be resolved: driving to an invented point is worse
    than not driving at all, and a clean must not start with the door shut
    because the exit silently did nothing.
    """
    distance = self._controlled_exit_distance()
    if self._cabinet_configured:
        from .door_sweep import project_exit

        if not distance:
            raise GarageControlError('exit_target_unavailable')
        robot = self.controller.robot
        confirmation, sweep = self._cabinet_geometry(
            robot, use_saved_sweep=robot.docked or self.controller.phase == 'controlled_exit')
        (x, y), _ = project_exit(sweep, distance)
        if not sweep.past_exit(x, y):
            raise GarageControlError('exit_target_unavailable')
        return {
            'x': x, 'y': y, 'revision': confirmation['revision'],
            'direction': 'door_sweep', 'distance_mm': distance,
            'timeout': float(self.binding['controlled_exit_timeout_seconds']),
        }
    geometry = self._exit_geometry()
    if distance is None or geometry is None:
        raise GarageControlError('exit_target_unavailable')
    target = resolve_exit_target(
        dock=geometry[0], zone_min=geometry[1], zone_max=geometry[2],
        direction=self.binding.get('controlled_exit_direction', 'auto'),
        distance_mm=distance,
    )
    if target is None:
        raise GarageControlError('exit_target_unavailable')
    return {
        'x': target[0],
        'y': target[1],
        'direction': self.binding.get('controlled_exit_direction', 'auto'),
        'distance_mm': distance,
        'timeout': float(self.binding['controlled_exit_timeout_seconds']),
    }


@property
def uses_short_exit(self: GarageRuntime) -> bool:
    """Only this model and the ordinary reviewed cabinet have this departure."""
    product = getattr(getattr(self.coordinator, '_device', None), 'product', None)
    return (self.binding.get('controlled_exit_enabled') is True and self.uses_parked_center
            and getattr(product, 'model', None) == 'roborock.vacuum.a143')


@property
def observing_short_exit(self: GarageRuntime) -> bool:
    """Limit remote-mode status parsing to the single RC attempt."""
    return self._short_exit is not None


def observe_status_failure(self: GarageRuntime) -> None:
    """A cached success must not bridge a failed poll, even before a request."""
    self._safety.unavailable()
    if self._short_exit is not None:
        self._short_exit.reject_status('read_failed', self.robot_observation(), self._observation_max_age())
    if self._fixed_opening is not None:
        self._exit_dock_fault = 'dock_status_unverified'
    if (self.controller.held_at_door or self._fixed_opening is not None
            or (self._uses_short_exit and self.controller.closed_confirmed())):
        self._dock_polls = None


def watch_short_exit_door(self: GarageRuntime, event: Any = None) -> None:
    trip = self._short_exit
    waiting = self._fixed_opening is not None and self._waiting_before_open
    if waiting and not self._short_exit_closed():
        self._exit_dock_fault = self.controller.door_blocked_reason() or 'close_not_confirmed'
    if trip is None and not waiting:
        return
    if trip is not None and not self._short_exit_open():
        trip.fault = self.controller.door_blocked_reason() or 'open_not_confirmed'
    if event is None:
        return
    # A queued HA event can describe a loss that the current snapshot hides.
    entity = event.data.get('entity_id')
    if entity not in (self.binding.get('open_contact'), self.binding.get('close_contact'),
                      self.binding.get('cover_entity_id')):
        return
    before, after = event.data.get('old_state'), event.data.get('new_state')
    if (before is None or after is None or after.attributes.get('restored')
            or before.state != after.state or after.state in ('unknown', 'unavailable')
            or (entity == self.binding.get('cover_entity_id')
                and (after.state != ('closed' if waiting else 'open')
                     or (not waiting and after.attributes.get('current_position') == 0)))):
        if waiting:
            self._exit_dock_fault = 'close_not_confirmed'
        elif trip is not None:
            trip.fault = 'open_not_confirmed'


def short_exit_closed(self: GarageRuntime) -> bool:
    c = self.controller
    return (c.closed_confirmed() and c.state.open_confirmed is False
            and c.state.open.source == c.state.close.source == 'contact'
            and self.binding.get('open_contact') != self.binding.get('close_contact')
            and not c.closing and not c.cover_moving and not c.door_blocked_reason())


def short_exit_open(self: GarageRuntime) -> bool:
    c = self.controller
    return (c.state.open.source == c.state.close.source == 'contact'
            and self.binding.get('open_contact') != self.binding.get('close_contact')
            and c.state.closed_confirmed is False and c.open_confirmed()
            and c.return_open() and not c.closing)


def short_exit_status_issue(self: GarageRuntime, floor: int, *, cached: bool = False) -> str | None:
    robot = self.controller.robot
    observed = (self.coordinator.garage_status_sample or {}).get('map_flag')
    if not robot.fresh:
        return 'sample_expired' if robot.sample_utc is not None and (
            robot.utc - robot.sample_utc > self._observation_max_age()) else 'sample_unavailable'
    if robot.in_cleaning != 0 or robot.in_returning != 0:
        return 'task_flags'
    if getattr(self.coordinator, '_map_selection', None) is not None:
        return 'map_selection'
    flags = (observed, robot.map_flag)
    if (type(floor) is not int or floor < 0
            or any(flag is not None and (type(flag) is not int or flag != floor) for flag in flags)):
        return 'floor_mismatch'
    if observed is None or robot.map_flag is None:
        trip = self._short_exit
        if trip is None or self.controller.phase != 'controlled_exit':
            return 'floor_mismatch'
        # A cached check can revoke permission, but must not move the loss
        # timestamp forward while the first recovery request is in flight.
        if (not cached or trip.missing_at is None) and not trip.wait_for_floor(robot.state, robot.utc):
            return 'floor_mismatch'
    return None


def require_short_exit(self: GarageRuntime, epoch: int, floor: int, *, opening: bool = False) -> None:
    c = self.controller
    c.refresh()
    self._require_command_epoch(epoch)
    if (c.held_at_door or self._manual_return_blocks_commands() or c.close_interrupted
            or (c.return_in_progress and not c.return_completed)):
        raise GarageControlError('return_continue_required')
    if not self._uses_short_exit or not self.binding_matches():
        raise GarageControlError('geometry_confirmation_changed')
    if self._short_exit is not None and self._short_exit.fault:
        raise GarageControlError(self._short_exit.fault)
    if not (self._short_exit_closed() if opening else self._short_exit_open()):
        raise GarageControlError(c.door_blocked_reason() or 'open_not_confirmed')
    if issue := self._short_exit_status_issue(floor, cached=True):
        if self._short_exit is not None:
            self._short_exit.reject_status(issue, c.robot, self._observation_max_age())
        raise GarageControlError('dock_status_unverified')
    if self._short_exit is None and (not c.robot_docked() or c.task_running() or not self._idle_sdk_matches()
                                    or (not opening and not self._dock_settled(c.robot))):
        raise GarageControlError('dock_status_unverified')


def same_charge_window(self: GarageRuntime, opening: FixedOpening) -> bool:
    c, polls = self.controller, self._dock_polls
    start = c.robot.sample_started_utc
    return bool(polls and polls.first_end == opening.first_end and polls.floor == opening.floor
                and polls.last_end == c.robot.sample_utc and start is not None
                and self.utc() - self._observation_max_age() <= start <= polls.last_end
                and c.robot_docked() and not c.task_running()
                and self._short_exit_status_issue(opening.floor) is None and self._idle_sdk_matches())


def fixed_open_ready(self: GarageRuntime) -> bool:
    """Only the remaining duration of an uninterrupted charge may be awaited."""
    opening = self._fixed_opening
    if opening is None or not self._waiting_before_open or self._exit_dock_fault:
        raise GarageControlError(self._exit_dock_fault or 'dock_status_unverified')
    self._require_short_exit(opening.epoch, opening.floor, opening=True)
    if not self._same_charge_window(opening) or self.clock() >= opening.deadline:
        raise GarageControlError('dock_status_unverified')
    # Rebuild the signed sweep against the measured parked centre, never a live map point.
    if self._reviewed_sweep(use_saved_sweep=True, require_v3=True)[0]['revision'] != opening.revision:
        raise GarageControlError('geometry_confirmation_changed')
    return self._dock_settled(self.controller.robot, minimum_seconds=1)


def confirm_fixed_opening(self: GarageRuntime) -> None:
    """Consume this attempt at the controller's final check, before the door moves."""
    if not self._fixed_open_ready():
        raise GarageControlError('dock_status_unverified')
    self._waiting_before_open = False


async def open_fixed_dock(self: GarageRuntime, epoch: int, floor: int, revision: str) -> None:
    if self._dock_polls is None:
        raise GarageControlError('dock_status_unverified')
    timeout = min(self.binding['operation_timeout_seconds'],
                  self.binding['dock_settle_seconds'] + 2 * self._observation_max_age())
    self._fixed_opening = FixedOpening(epoch, floor, revision, self._dock_polls.first_end, self.clock() + timeout)
    self._exit_dock_floor = floor
    self._waiting_before_open = True
    try:
        while not self._fixed_open_ready():
            await self.controller.sleep(0.2)
        await self.controller.open_door(for_exit=True, fixed_start=True)
        if self._exit_dock_fault:
            raise GarageControlError(self._exit_dock_fault)
    finally:
        self._waiting_before_open = False
        self._fixed_opening = None
        self._exit_dock_floor = self._exit_dock_fault = None


async def run_short_exit(self: GarageRuntime, epoch: int, *, prepare: Callable | None = None) -> None:
    """Open under the existing interlock, then use only status for undocking."""
    c = self.controller
    floor = c.robot.map_flag
    try:
        self._require_short_exit(epoch, floor, opening=not c.open_confirmed())
        confirmation, _, _ = self._reviewed_sweep(use_saved_sweep=True, require_v3=True)
        revision = confirmation['revision']
        if not c.open_confirmed():
            await self._open_fixed_dock(epoch, floor, revision)
        if prepare is not None:
            # Leave the final RC checks adjacent to the actual clean.
            await prepare(lambda: self._require_short_exit(epoch, floor))
        c.task_in_progress = True
        c.phase = 'controlled_exit'
        self.publish()
        self._require_short_exit(epoch, floor)
        if self._reviewed_sweep(use_saved_sweep=True, require_v3=True)[0]['revision'] != revision:
            raise GarageControlError('geometry_confirmation_changed')
        timeout = float(self.binding['controlled_exit_timeout_seconds'])
        deadline = self.clock() + timeout
        trip = self._short_exit = ShortExit(
            floor, revision, self.utc(), c.robot.sample_utc, self._observation_max_age())
        async with asyncio.timeout(timeout):
            reply = await self.coordinator.async_send_garage_rc_start()
            if reply not in ('ok', ['ok']):
                raise GarageControlError('controlled_exit_failed')
            while not trip.settled:
                self._require_short_exit(epoch, floor)
                if self.clock() >= deadline:
                    raise GarageControlError('controlled_exit_failed')
                await c.sleep(0.2)
        c.phase = 'outside'
        self.publish()
        self._require_short_exit(epoch, floor)
        if (not trip.settled or self.clock() >= deadline or c.robot_state() != 'idle' or c.task_running()
                or c.robot.sample_started_utc is None
                or not 0 <= self.utc() - c.robot.sample_started_utc <= self._observation_max_age()
                or not self._idle_sdk_matches() or c.robot.sample_utc != trip.last_end):
            raise GarageControlError('controlled_exit_failed')
        if self._reviewed_sweep(use_saved_sweep=True, require_v3=True)[0]['revision'] != trip.revision:
            raise GarageControlError('geometry_confirmation_changed')
    except BaseException as err:
        if epoch == c.command_epoch:
            self._record_controlled_exit_failure(err)
        elif c.phase == 'controlled_exit' and not c.held_at_door:
            # An external stop owns the new epoch. Release only our old phase.
            c.task_in_progress = False
            c.phase = 'blocked'
            self._sync_phase_with_door()
        if isinstance(err, (asyncio.CancelledError, GarageControlError)) or not isinstance(err, Exception):
            raise
        raise GarageControlError('controlled_exit_failed') from err
    finally:
        self._short_exit = None


def should_controlled_exit(self: GarageRuntime, name: str) -> bool:
    """Whether this clean should be preceded by a straight run out.

    Only a brand-new clean: an active robot is already outside, and a resume
    belongs to a task whose door handling has finished.
    """
    if not self.binding.get('controlled_exit_enabled'):
        return False
    if name not in CONTROLLED_EXIT_COMMANDS:
        return False
    if self.controller.task_running():
        return False
    if not self.controller.robot_docked():
        return False
    return True


async def wait_for_exit_dock_map(self: GarageRuntime, epoch: int, *, before_open: bool = False) -> None:
    """Only a missing map may wait. A confirmed endpoint or status can be revoked."""
    controller = self.controller
    deadline = self.clock() + min(10.0, float(self.binding['operation_timeout_seconds']))
    while True:
        self._require_command_epoch(epoch)
        controller.refresh()
        if controller.held_at_door or self._manual_return_blocks_commands():
            raise GarageControlError('return_continue_required')
        if self._exit_dock_fault:
            raise GarageControlError(self._exit_dock_fault)
        reason = controller.door_blocked_reason()
        endpoint = controller.closed_confirmed() if before_open else controller.open_confirmed()
        if reason or not endpoint or controller.cover_moving:
            raise GarageControlError(reason or ('close_not_confirmed' if before_open else 'open_not_confirmed'))
        robot = controller.robot
        if (robot.map_flag != self._exit_dock_floor or not self._dock_settled(robot)
                or robot.in_cleaning != 0 or robot.in_returning != 0 or controller.task_running()):
            raise GarageControlError('dock_status_unverified')
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise GarageControlError('dock_map_unavailable')
        if self._current_dock_frame() is not None:
            return
        if self._missing_dock_reason() == 'dock_position_conflict':
            raise GarageControlError('dock_position_conflict')
        await controller.sleep(min(0.2, remaining))


async def prepare_controlled_exit(self: GarageRuntime, epoch: int) -> dict[str, Any]:
    """Scope accelerated map collection to opening and the final pre-GOTO check."""
    controller = self.controller
    controller.refresh()
    if self.uses_parked_center:
        self._exit_dock_floor = controller.robot.map_flag
    try:
        if (self.needs_exit_dock_map and controller.closed_confirmed()
                and self._dock_settled(controller.robot)):
            self._waiting_before_open = True
            try:
                await self._wait_for_exit_dock_map(epoch, before_open=True)
            finally:
                self._waiting_before_open = False
        settings = self._controlled_exit_settings()
        await controller.open_door(for_exit=self._cabinet_configured)
        self._require_command_epoch(epoch)
        controller.phase = 'controlled_exit'
        self.publish()
        if self._exit_dock_floor is not None:
            await self._wait_for_exit_dock_map(epoch)
        self._require_open_dispatch(epoch, goto=True)
        return settings
    finally:
        self._exit_dock_floor = None
        self._exit_dock_fault = None


async def run_controlled_exit(self: GarageRuntime) -> None:
    """Drive straight out of the cabinet, keeping the door open for the clean.

    The door stays open after arrival so the subsequent clean command can
    still return to the dock immediately (for example, to detach or wash the
    mop) without hitting a closed door. Closing behind the robot belongs to
    ``update_after_departure`` once active cleaning has moved well clear.

    Failure is terminal for this attempt: a clean must not start inside the
    cabinet with the door shut, and an unconfirmed trip leaves the door open
    and reports the failure.
    """
    epoch = self.controller.command_epoch
    try:
        settings = await self._prepare_controlled_exit(epoch)
        target = (settings['x'], settings['y'])
        if self._controlled_exit_settings() != settings:
            raise GarageControlError('invalid_controlled_exit_target')
        dispatched = self.utc() if 'revision' in settings else None
        await self.async_control_command('app_goto_target', list(target))
        await self._await_controlled_exit_arrival(
            target, settings['timeout'], epoch, dispatched=dispatched, settings=settings)
    except BaseException as err:  # noqa: BLE001 - every exit path must settle
        if epoch == self.controller.command_epoch:
            self._record_controlled_exit_failure(err)
        raise
    self._require_command_epoch(epoch)
    self.controller.phase = 'outside'
    self.publish()


async def await_controlled_exit_arrival(
    self: GarageRuntime, target: tuple[float, float], timeout: float, epoch: int,
    *, dispatched: float | None = None, settings: dict | None = None,
) -> None:
    """Wait until the trip is over and the robot is clear of the zone.

    The distance the operator configured is honoured by the robot's own
    ``app_goto_target``; this loop only decides when to stop waiting and lets
    the caller report where the robot actually ended up. Waiting for the
    coordinate to fall inside a tolerance instead would make a short distance
    meaningless: a 100mm waypoint with a 200mm tolerance counted as arrived the
    moment the robot cleared the zone edge.
    """
    deadline = self.clock() + float(timeout)
    agreeing: set[Any] = set()
    while True:
        self._require_command_epoch(epoch)
        self.controller.refresh()
        robot = self.controller.robot
        after_dispatch = (dispatched is None or (
            robot.position_sample is not None and robot.sample_started_utc is not None
            and min(robot.position_sample.requested_at.timestamp(), robot.sample_started_utc) > dispatched))
        if after_dispatch and self.controller.controlled_exit_arrived(target):
            if dispatched is not None and self._controlled_exit_settings() != settings:
                raise GarageControlError('invalid_controlled_exit_target')
            agreeing.add(self.controller.robot.sample_id)
            if len(agreeing) >= self.CONTROLLED_EXIT_SETTLE_SAMPLES:
                self._report_arrival_offset(target)
                return
        else:
            agreeing.clear()
        if self.clock() >= deadline:
            raise GarageControlError('controlled_exit_failed')
        await asyncio.sleep(0.2)


def report_arrival_offset(self: GarageRuntime, target: tuple[float, float]) -> None:
    """Record how far the robot stopped from the waypoint it was given.

    Not a failure: the trip ended and the robot is outside, so the clean can
    begin. But if it stopped well short -- blocked, or the waypoint was
    unreachable -- saying nothing would let the household believe the
    configured distance was honoured.
    """
    from .garage_config import CONTROLLED_EXIT_TOLERANCE_MM

    offset = self.controller.controlled_exit_arrival_offset(target)
    self.exit_arrival_offset_mm = None if offset is None else round(offset, 1)
    if offset is None:
        _LOGGER.info(
            'Garage exit for %s finished; position unavailable, so the '
            'waypoint could not be verified', self.coordinator.duid)
        return
    if offset > CONTROLLED_EXIT_TOLERANCE_MM:
        _LOGGER.warning(
            'Garage exit for %s finished %.0f mm from the waypoint (tolerance '
            '%.0f mm); the robot is confirmed outside the danger zone, '
            'continuing to start the clean',
            self.coordinator.duid, offset, CONTROLLED_EXIT_TOLERANCE_MM)


def record_controlled_exit_failure(self: GarageRuntime, err: BaseException) -> None:
    """Release ownership and report the failure without authorizing a close."""
    reason = getattr(err, 'reason', None) or 'controlled_exit_failed'
    if not isinstance(err, GarageControlError):
        _LOGGER.exception('Garage controlled exit for %s failed', self.coordinator.duid)
    else:
        _LOGGER.warning(
            'Garage controlled exit for %s stopped: %s (state=%s, outside=%s)',
            self.coordinator.duid, reason, self.controller.robot_state(),
            getattr(self.controller.robot, 'outside_danger_zone', None),
        )
    self.controller.task_in_progress = False
    self.controller.last_error = reason
    self._sync_phase_with_door()
    if (reason in garage_geometry.DOCK_POSITION_ISSUES and self.uses_parked_center
            and self.controller.phase == 'idle' and self.controller.closed_confirmed()):
        self._dock_issue = reason
    self.notify(reason)
    self.publish()


def exit_target_attributes(self: GarageRuntime) -> dict[str, Any]:
    """Expose the resolved waypoint so a surprise trip can be explained.

    The waypoint is now derived rather than stored, so "where will it go?"
    cannot be answered by reading the config. These four values answer it
    without guessing, and the legacy pair stays visible for a binding that was
    migrated: it is what the old behaviour was, and is no longer read.
    """
    if not self.binding.get('controlled_exit_enabled'):
        return {}
    if self._uses_short_exit:
        return {'controlled_exit_method': 'app_rc_start'}
    attributes: dict[str, Any] = {}
    geometry = None if self._cabinet_configured else self._exit_geometry()
    requested = ('door_sweep' if self._cabinet_configured else
                 self.binding.get('controlled_exit_direction', 'auto'))
    if geometry is not None:
        axis = resolve_exit_direction(
            dock=geometry[0], zone_min=geometry[1], zone_max=geometry[2],
            requested=requested,
        )
        attributes['controlled_exit_direction'] = axis or requested
    else:
        attributes['controlled_exit_direction'] = requested
    try:
        settings = self._controlled_exit_settings()
    except GarageControlError as err:
        attributes['controlled_exit_target_unavailable'] = err.reason
    else:
        attributes['controlled_exit_distance_mm'] = settings['distance_mm']
        attributes['controlled_exit_target'] = [settings['x'], settings['y']]
    if self.exit_arrival_offset_mm is not None:
        attributes['controlled_exit_arrival_offset_mm'] = self.exit_arrival_offset_mm
    return attributes
