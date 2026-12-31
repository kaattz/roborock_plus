"""Dock stability, calibrated clearance and independent post-pause map checks."""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime
import logging
import math
from typing import TYPE_CHECKING, Any, NamedTuple

from .garage_config import GarageConfigError, validate_binding
from .garage_types import ACTIVE_CLEANING_STATES, GarageControlError, cabinet_configured as has_cabinet
from .return_wall_shadow import passage_extra_uncertainty, return_passage_uncertainty
from .v1_map_access import frame_id, map_slot, position_content

_LOGGER = logging.getLogger(__package__ + ".garage_runtime")
_DOCK_RECHECK_SECONDS = 600
DOCK_POSITION_ISSUES = frozenset({'dock_map_unavailable', 'dock_position_conflict'})


if TYPE_CHECKING:
    from .garage_runtime import GarageRuntime, RobotObservation


class DockPolls(NamedTuple):
    floor: int
    cleaning: int
    first_end: float
    last_end: float


def dock_sample_age(self: GarageRuntime, age):
    if self.controller.closing:
        age = min(age, self.controller.protection_age())
    return age


def passage_bindings(self: GarageRuntime) -> tuple[dict, dict, dict]:
    """Freeze physical door identity & geometry; unrelated settings may change freely."""
    from .door_sweep_context import physical_binding_identity

    configured = self.entry.options.get('garage_bindings', {}).get(self.coordinator.duid, {})
    try:
        normalized = validate_binding(configured)
    except (GarageConfigError, TypeError, ValueError) as err:
        raise GarageControlError('geometry_confirmation_changed') from err
    expected = physical_binding_identity(normalized)
    if (normalized.get('enabled') is not True
            or expected != physical_binding_identity(self.binding)
            or expected != physical_binding_identity(self.controller.binding)):
        raise GarageControlError('geometry_confirmation_changed')
    return copy.deepcopy((expected, physical_binding_identity(self.binding),
                          physical_binding_identity(self.controller.binding)))


def passage_image_id(self: GarageRuntime) -> tuple[int, str | None]:
    """Resolve the current map floor and its image entity (used for v2 legacy confirmations)."""
    from homeassistant.helpers import entity_registry as er

    api = self.coordinator.properties_api
    current = getattr(getattr(api, 'home', None), 'current_map_data', None)
    flag = getattr(getattr(api, 'status', None), 'current_map', None)
    if current is None or flag is None or flag != current.map_flag:
        raise GarageControlError('geometry_unconfirmed')
    name = current.name or f'Map {current.map_flag}'
    image_id = er.async_get(self.hass).async_get_entity_id(
        'image', 'roborock_plus', f'{self.coordinator.duid_slug}_map_{name}')
    return flag, image_id


def confirmed_return_sweep(self: GarageRuntime, confirmation):
    from .door_sweep_context import build_confirmed_passage_sweep
    from .garage_config import DoorSweepError

    if self._upgrade_error and confirmation and confirmation.get('passage_reference_version') == 2:
        raise GarageControlError(self._upgrade_error)
    flag, image_id = self._passage_image_id()
    try:
        return build_confirmed_passage_sweep(
            binding=self.binding, confirmation=confirmation, duid=self.coordinator.duid,
            map_flag=flag, image_entity_id=image_id,
            zone=self._zone_provider() if confirmation.get('passage_reference_version') == 2 else None,
        )
    except DoorSweepError as err:
        raise GarageControlError(err.reason) from err
    except ValueError as err:
        if str(err).startswith('map_reference_'):
            raise GarageControlError(str(err)) from err
        raise


def return_map_generation(self: GarageRuntime, confirmation, expected_added_at=None) -> int:
    from .door_sweep_context import require_passage_generation, saved_map_added_at

    api = self.coordinator.properties_api
    flag = getattr(getattr(api, 'status', None), 'current_map', None)
    try:
        return require_passage_generation(confirmation.get('map_reference'), flag,
                                          saved_map_added_at(api, flag), expected_added_at)
    except ValueError as err:
        raise GarageControlError(str(err)) from err


def require_passage_map_reference(self: GarageRuntime, confirmation: dict | None, raw: Any,
                                   *, expected_added_at: int | None = None) -> int:
    """Require the reviewed floor and wall cells before using its coordinates."""
    from .door_sweep_context import (
        PASSAGE_REFERENCE_VERSION,
        require_passage_map_reference,
        saved_map_added_at,
    )

    if not confirmation:
        raise GarageControlError('geometry_unconfirmed')
    reference = confirmation.get('map_reference')
    if type(confirmation.get('geometry_schema')) is not int or confirmation['geometry_schema'] != 2:
        raise GarageControlError('geometry_calibration_update_required')
    prv = confirmation.get('passage_reference_version')
    if type(prv) is not int or prv not in (2, PASSAGE_REFERENCE_VERSION):
        raise GarageControlError('door_reference_review_required')
    if reference is None:
        raise GarageControlError('map_reference_required')
    api = self.coordinator.properties_api
    flag = getattr(getattr(api, 'status', None), 'current_map', None)
    try:
        return require_passage_map_reference(reference, raw, flag, saved_map_added_at(api, flag), expected_added_at)
    except ValueError as err:
        raise GarageControlError(str(err)) from err


def require_same_return_pause(self: GarageRuntime, epoch: int, paused_at: float) -> None:
    controller = self.controller
    # A status sample may expire during I/O without revoking this pause.
    # The controller actively reads a new status before opening the door.
    if (self._closed or not controller.pause_owned
            or epoch != controller.pause_epoch or epoch != controller.command_epoch
            or paused_at != controller.pause_started):
        raise GarageControlError(controller.pause_loss_reason)


async def prepare_passage_clearance(self: GarageRuntime) -> None:
    """Read position and walls from one native post-pause response."""
    from roborock.roborock_typing import RoborockCommand
    from .door_sweep_map_reference import read_return_path_tail, read_return_position
    from .door_sweep_store import get_door_sweep_store

    self._passage_snapshot = None
    controller = self.controller
    if self._closed or not controller.passage_context_valid():
        raise GarageControlError('return_context_lost')
    epoch, paused_at = controller.pause_epoch, controller.pause_started
    entry = 'manual' if self._manual_return_pending else 'automatic'
    try:
        bindings = self.passage_bindings()
        async with asyncio.timeout(self.PASSAGE_MAP_TIMEOUT_SECONDS):
            store = get_door_sweep_store(self.hass)
            await store.async_load()
            trait = self.coordinator.properties_api.map_content
            confirmation = store.get_loaded(self.coordinator.duid)
            sweep = self._confirmed_return_sweep(confirmation)
            map_added_at = self.return_map_generation(confirmation)
            async with map_slot(self.coordinator, independent=True):
                self._require_same_return_pause(epoch, paused_at)
                response = await trait.rpc_channel.send_command(RoborockCommand.GET_MAP_V1)
            position = read_return_position(response)
            v3 = confirmation['passage_reference_version'] == 3
            try:
                self._require_passage_map_reference(confirmation, response, expected_added_at=map_added_at)
                strict_result = 'matched'
            except GarageControlError as err:
                if err.reason != 'map_reference_walls_changed' and not (
                    v3 and err.reason == 'map_reference_wall_pattern_unverified'
                ):
                    raise
                strict_result = err.reason
            self._require_same_return_pause(epoch, paused_at)
            try:
                padding = await self.hass.async_add_executor_job(
                    return_passage_uncertainty, entry, confirmation, response, strict_result,
                )
            except ValueError as err:
                raise GarageControlError(str(err)) from err
            if padding is None:
                if not v3 and strict_result != 'matched':
                    raise GarageControlError(strict_result)
                frame_padding = 0.0
            else:
                try:
                    path_tail = read_return_path_tail(response)
                    frame_padding = passage_extra_uncertainty(sweep, position, path_tail, padding)
                except ValueError as err:
                    _LOGGER.warning('Post-pause path check failed for %s: %s', self.coordinator.duid, err)
                    raise GarageControlError('position_unverifiable') from err
            self._require_same_return_pause(epoch, paused_at)
            self._passage_snapshot = {
                'epoch': epoch, 'paused_at': paused_at, 'position': position,
                'frame_padding_mm': frame_padding,
                'confirmation': confirmation, 'map_added_at': map_added_at,
                'bindings': bindings, 'checked_cached_frame': response,
                'cached_map_mismatch_logged': False,
            }
    except TimeoutError as err:
        raise GarageControlError('position_timeout') from err
    except GarageControlError:
        raise
    except Exception as err:
        _LOGGER.warning('Post-pause map read failed for %s: %s', self.coordinator.duid, err)
        raise GarageControlError('position_unverifiable') from err


def log_cached_passage_map_mismatch(self: GarageRuntime, snapshot: dict) -> None:
    """Report background map differences once per attempt."""
    if snapshot['cached_map_mismatch_logged']:
        return
    trait = position_content(self.coordinator)
    cached_frame = getattr(trait, 'raw_api_response', None)
    if cached_frame is None or cached_frame is snapshot['checked_cached_frame']:
        return
    snapshot['checked_cached_frame'] = cached_frame
    try:
        self._require_passage_map_reference(snapshot['confirmation'], cached_frame,
                                            expected_added_at=snapshot['map_added_at'])
    except GarageControlError as err:
        snapshot['cached_map_mismatch_logged'] = True
        _LOGGER.warning('Ignoring cached return map for %s: %s', self.coordinator.duid, err.reason)


def passage_clearance(self: GarageRuntime) -> str | None:
    from .door_sweep_store import get_door_sweep_store

    snapshot = self._passage_snapshot
    if snapshot is None:
        return 'position_unverifiable'
    if (self._closed or not self.controller.passage_context_valid()
            or snapshot['epoch'] != self.controller.pause_epoch
            or snapshot['paused_at'] != self.controller.pause_started):
        return 'return_context_lost'
    try:
        if self.passage_bindings() != snapshot['bindings']:
            return 'geometry_confirmation_changed'
        confirmation = snapshot['confirmation']
        self.return_map_generation(confirmation, snapshot['map_added_at'])
        store = get_door_sweep_store(self.hass)
        if store.get_loaded(self.coordinator.duid) != confirmation:
            return 'geometry_confirmation_changed'
        sweep = self._confirmed_return_sweep(confirmation)
        self._log_cached_passage_map_mismatch(snapshot)
        if sweep.hits(*snapshot['position'], uncertainty_mm=snapshot['frame_padding_mm']):
            return 'robot_in_door_sweep'
        return None
    except GarageControlError as err:
        return err.reason
    except (ValueError, TypeError, AttributeError, OverflowError):
        return 'geometry_unconfirmed'


def motion_geometry(self: GarageRuntime):
    return self._legacy_motion_geometry()


@property
def cabinet_configured(self: GarageRuntime) -> bool:
    return has_cabinet(self.binding)


def legacy_motion_geometry(self: GarageRuntime):
    return self._reviewed_geometry(self.controller.robot.position_sample)


@property
def uses_parked_center(self: GarageRuntime) -> bool:
    return self._cabinet_configured and self.dock_bounds is None


def observe_dock_poll(self: GarageRuntime, robot: RobotObservation) -> None:
    """Only completed status requests count. Reading a cached snapshot never adds time."""
    start, end = robot.sample_started_utc, robot.sample_utc
    now = self.utc()
    if self.controller.held_at_door and (
            robot.task_active is not False or not self._idle_sdk_matches()
            or type(robot.sample_map_flag) is not int or robot.sample_map_flag != robot.map_flag):
        self._dock_polls = None
        return
    if (not robot.docked or not robot.fresh or type(robot.map_flag) is not int
            or robot.in_returning != 0 or not isinstance(robot.in_cleaning, int)
            or start is None or end is None or not now - self._observation_max_age() <= start <= end <= now):
        self._dock_polls = None
        return
    old = self._dock_polls
    if (old is None or (old.floor, old.cleaning) != (robot.map_flag, robot.in_cleaning)
            or start < old.last_end or end - old.last_end > self._observation_max_age()):
        self._dock_recheck_started = None
        self._dock_polls = DockPolls(robot.map_flag, robot.in_cleaning, end, end)
    elif end > old.last_end:
        self._dock_polls = old._replace(last_end=end)


def dock_settled(self: GarageRuntime, robot: RobotObservation, *, minimum_seconds: int = 0) -> bool:
    polls = self._dock_polls
    return bool(polls and self.controller.robot_docked() and robot.docked and robot.fresh
                and (robot.map_flag, robot.in_cleaning, robot.in_returning) == (polls.floor, polls.cleaning, 0)
                and robot.sample_utc == polls.last_end and robot.sample_started_utc is not None
                and 0 <= self.utc() - robot.sample_started_utc <= self._observation_max_age()
                and robot.sample_started_utc - polls.first_end >= max(
                    self.binding['dock_settle_seconds'], minimum_seconds))


def current_dock_frame(self: GarageRuntime):
    frame = getattr(self.coordinator, 'garage_dock_reference', None)
    if (frame is None or not self._dock_polls
            or frame.requested_at.timestamp() < self._dock_polls.first_end):
        return None
    return frame


def missing_dock_reason(self: GarageRuntime) -> str:
    """Only a verified raw conflict in this charging window can explain a missing frame."""
    requested = getattr(self.coordinator, 'garage_dock_conflict_at', None)
    if (isinstance(requested, datetime) and requested.utcoffset() is not None
            and self._dock_polls and self._dock_polls.first_end <= requested.timestamp() <= self.utc()):
        return 'dock_position_conflict'
    return 'dock_map_unavailable'


def idle_dock_ready(self: GarageRuntime) -> bool:
    """Short exits use the reviewed dock, not a live pose. Final closing still needs a map."""
    c = self.controller
    return (not self._closed and self.binding.get('controlled_exit_enabled') is True
            and self.uses_parked_center and not self._uses_short_exit and not self._upgrade_error
            and c.phase == 'idle' and not c.close_interrupted and not c.closing
            and not self.owns_garage_work() and not c.task_in_progress
            and not c.task_running() and c.robot.in_cleaning == 0 and c.robot.in_returning == 0
            and c.closed_confirmed() and not c.cover_moving and not c.door_blocked_reason()
            and c.last_error == self._last_issue == self._dock_issue
            and self._dock_settled(c.robot, minimum_seconds=30))


@property
def needs_idle_dock_map(self: GarageRuntime) -> bool:
    """Only borrow the existing map slot. Never initiate or resume an operation."""
    return (self._dock_recheck_started is not None
            and self.clock() - self._dock_recheck_started < _DOCK_RECHECK_SECONDS
            and self._idle_dock_ready())


def observe_idle_dock(self: GarageRuntime) -> None:
    """Re-evaluate a parked robot on status polls, even after the fast window expires."""
    c = self.controller
    if not self._idle_dock_ready():
        # A foreground retry owns the slot briefly, not a new ten-minute budget.
        if self._dock_polls is None or c.task_running():
            self._dock_recheck_started = None
        return
    try:
        self._cabinet_geometry(c.robot, use_saved_sweep=True, diagnose=True)
        if self._dock_issue:
            self._controlled_exit_settings()
    except GarageControlError as err:
        reason = err.reason
    else:
        self._dock_recheck_started = None
        if self._dock_issue:
            c.last_error = None
            self.notify(None)
        return
    if reason not in DOCK_POSITION_ISSUES:
        self._dock_recheck_started = None
        return
    now = self.clock()
    if self._dock_recheck_started is None:
        self._dock_recheck_started = now
    elif now - self._dock_recheck_started >= _DOCK_RECHECK_SECONDS and self._dock_issue is None:
        self._dock_issue = c.last_error = reason
        self.notify(reason)


@property
def needs_exit_dock_map(self: GarageRuntime) -> bool:
    """Borrow the active cadence only while preparing this departure."""
    return (self._fixed_opening is None and self._exit_dock_floor is not None and self._exit_dock_fault is None
            and not self._closed and not self._manual_return_pending
            and self.controller.robot_docked() and not self.controller.task_running()
            and self.controller.robot.map_flag == self._exit_dock_floor
            and self._current_dock_frame() is None)


@property
def needs_final_dock_map(self: GarageRuntime) -> bool:
    """An old dock frame cannot finish the current charging window."""
    c = self.controller
    return (self.uses_parked_center and not self._closed and c.task_in_progress
            and not c.held_at_door and not c.closed_confirmed() and c.robot_docked()
            and not c.task_running() and self._current_dock_frame() is None)


def parked_geometry(self: GarageRuntime, robot, *, use_saved_sweep=False, diagnose=False):
    """Charging establishes the fixed centre. The map may veto it, never move it."""
    frame = self._current_dock_frame()
    if not self._dock_settled(robot):
        if self._exit_dock_floor is not None:
            raise GarageControlError('dock_status_unverified')
        raise GarageControlError('dock_clearance_unverified')
    if frame is None and diagnose:
        # A missing frame says nothing about whether this floor was calibrated.
        self._reviewed_sweep(use_saved_sweep=True, require_v3=True)
    if (frame is None
            or frame.duid != self.coordinator.duid or frame.map_flag != robot.map_flag
            or frame.state not in ('charging', 'charging_complete')
            or frame.content_id != frame_id(position_content(self.coordinator).raw_api_response)):
        if self._exit_dock_floor is not None or diagnose:
            raise GarageControlError(self._missing_dock_reason())
        raise GarageControlError('dock_clearance_unverified')
    return self._reviewed_geometry(frame, parked=True, use_saved_sweep=use_saved_sweep, diagnose=diagnose)


def reviewed_sweep(self: GarageRuntime, *, use_saved_sweep, require_v3=False):
    """Check the installation separately from any particular robot position."""
    from .door_sweep_store import STORAGE_KEY

    self.passage_bindings()
    # Startup owns storage creation. A diagnostic read must never populate hass.data.
    store = self.hass.data.get(STORAGE_KEY)
    if store is None:
        raise GarageControlError('geometry_store_unloaded')
    try:
        confirmation = store.for_motion(self.coordinator.duid)
    except ValueError as err:
        raise GarageControlError(str(err)) from err
    if not confirmation or (require_v3 and confirmation.get('passage_reference_version') != 3):
        raise GarageControlError('geometry_unconfirmed')
    if use_saved_sweep and confirmation.get('passage_reference_version') == 3:
        generation = self.return_map_generation(confirmation)
    else:
        raw = position_content(self.coordinator).raw_api_response
        generation = self._require_passage_map_reference(confirmation, raw)
    return confirmation, self._confirmed_return_sweep(confirmation), generation


def reviewed_geometry(self: GarageRuntime, sample, *, parked=False, use_saved_sweep=False, diagnose=False):
    """Controlled exit and automatic closing share the calibrated v3 boundary."""
    confirmation, sweep, _ = self._reviewed_sweep(use_saved_sweep=use_saved_sweep, require_v3=diagnose)
    if sample is None:
        raise GarageControlError('geometry_confirmation_changed')
    dock = confirmation['reviewed_dock']
    dx, dy = sample.charger_x - dock['x'], sample.charger_y - dock['y']
    if self.uses_parked_center and confirmation.get('passage_reference_version') == 3:
        from .door_sweep_map_reference import _CELL_MM

        x, y = sweep.parked_position
        shifted = (x + dx, y + dy)
        if math.hypot(dx, dy) >= _CELL_MM or sweep.hits(*shifted):
            raise GarageControlError('geometry_confirmation_changed')
        if parked:
            point = sample.x, sample.y
            deviation = math.dist(point, shifted)
            if (deviation >= _CELL_MM or sweep.hits(*point)
                    or sweep.hits(x, y, uncertainty_mm=deviation)):
                if self._exit_dock_floor is not None or diagnose:
                    raise GarageControlError('dock_position_conflict')
                raise GarageControlError('dock_clearance_unverified')
    elif parked or dx or dy:
        raise GarageControlError('geometry_confirmation_changed')
    return confirmation, sweep


def cabinet_frame(self: GarageRuntime, robot):
    """Require a fresh position paired with the current native map frame."""
    from .garage_close import valid_sample

    frame = robot.position_sample
    raw = position_content(self.coordinator).raw_api_response
    if (not valid_sample(robot, self.utc(), self._observation_max_age())
            or frame.duid != self.coordinator.duid or frame.content_id != frame_id(raw)
            or (not robot.docked and (frame.x, frame.y) != (robot.x, robot.y))):
        raise GarageControlError('position_unverifiable')
    return frame


def cabinet_geometry(self: GarageRuntime, robot, *, use_saved_sweep=False, diagnose=False):
    try:
        if robot.docked and self.uses_parked_center:
            return self._parked_geometry(robot, use_saved_sweep=use_saved_sweep, diagnose=diagnose)
        frame = self.cabinet_frame(robot)
        return self._reviewed_geometry(frame, use_saved_sweep=use_saved_sweep)
    except GarageControlError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as err:
        raise GarageControlError('position_unverifiable') from err


def docked_clearance(self: GarageRuntime, *, use_saved_sweep=False) -> str | None:
    try:
        return self._legacy_docked_clearance(use_saved_sweep=use_saved_sweep)
    except GarageControlError as err:
        return err.reason


def legacy_docked_clearance(self: GarageRuntime, geometry=None, *, use_saved_sweep=False) -> str | None:
    """Preserve independent error bounds where available."""
    from .garage_close import valid_sample

    robot = self.controller.robot
    try:
        if self.uses_parked_center:
            self._parked_geometry(robot, use_saved_sweep=use_saved_sweep)
            return None
        if self.dock_bounds is None:
            return 'dock_clearance_unverified'
        age, uncertainty = self.dock_bounds()
        age = self._dock_sample_age(age)
        if (not all(type(v) in (int, float) and math.isfinite(v) and v > 0 for v in (age, uncertainty))
                or robot.state not in ('charging', 'charging_complete')
                or robot.in_returning != 0 or robot.in_cleaning is None
                or not valid_sample(robot, self.utc(), age)):
            return 'dock_clearance_unverified'
        if use_saved_sweep:
            confirmation, sweep = self._cabinet_geometry(robot, use_saved_sweep=True)
        else:
            confirmation, sweep = (geometry or self._motion_geometry)()
        parked = confirmation['parked_position']
        sample = robot.position_sample
        if math.hypot(sample.x - parked['x'], sample.y - parked['y']) > uncertainty:
            return 'dock_clearance_unverified'
        if sweep.hits(parked['x'], parked['y'], uncertainty_mm=uncertainty):
            return 'robot_in_door_sweep'
        return None
    except GarageControlError as err:
        return err.reason
    except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
        return 'dock_clearance_unverified'


def use_saved_close_sweep(self: GarageRuntime, robot: RobotObservation) -> bool:
    if self._requesting_close:
        return (robot.state == 'idle' and robot.task_active is False
                and not self.controller.task_in_progress and robot.in_returning == 0)
    return (self.controller.task_in_progress and robot.task_active is True
            and robot.state in ACTIVE_CLEANING_STATES and robot.in_returning == 0)


def cabinet_clearance(self: GarageRuntime, robot: RobotObservation, *, use_saved_sweep: bool):
    """Use a same-frame dock origin for an automatic cleaning close only."""
    try:
        if (use_saved_sweep and self.uses_parked_center and not self._requesting_close
                and self.controller.phase != 'controlled_exit' and not robot.docked
                and self.binding.get('task_door_mode') == 'after_exit'
                and self._use_saved_close_sweep(robot)):
            frame = self.cabinet_frame(robot)
            confirmation, sweep, generation = self._reviewed_sweep(use_saved_sweep=True)
            if confirmation.get('passage_reference_version') == 3:
                from .garage_guard_position import relative_clearance

                return relative_clearance(frame, confirmation, sweep, generation)
        _, sweep = self._cabinet_geometry(robot, use_saved_sweep=use_saved_sweep)
        return (sweep.past_exit(robot.x, robot.y),
                max(0, sweep.distance_mm(robot.x, robot.y) - sweep.radius_mm), None)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as err:
        raise GarageControlError('position_unverifiable') from err


def departure_distance_mm(self: GarageRuntime) -> float | None:
    """Measure clearance to the expanded edge for a calibrated ordinary exit."""
    position = self.controller.contained_position()
    if position is None:
        return None
    try:
        if self._cabinet_configured:
            robot = self.controller.robot
            _, distance, reference = self._cabinet_clearance(
                robot, use_saved_sweep=self._use_saved_close_sweep(robot))
            return distance if reference == robot.departure_reference else None
        _, sweep = self._motion_geometry()
        return sweep.distance_mm(*position)
    except (GarageControlError, AttributeError, KeyError, ValueError, TypeError, OverflowError):
        return None


def zone(self: GarageRuntime) -> Any:
    from .safe_zone_store import STORAGE_KEY
    store = self.hass.data.get(STORAGE_KEY)
    stored = store.get_loaded(self.coordinator.duid) if store is not None else None
    return None if stored is None else stored.zone
