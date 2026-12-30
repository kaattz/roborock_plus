"""Home Assistant boundary for the single-owner garage workflow.

This layer only translates: Home Assistant states in, ``GarageController``
decisions out. All judgement about *when* a door may move lives in
``garage_door.py``, which is pure and testable without Home Assistant.

Door-moving entries share one lock. A held return keeps its pause ownership and
cancellation boundary so a new command cannot bypass a failed safety check.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable, Mapping
import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType, SimpleNamespace
from typing import Any, NamedTuple

from . import exit_close_shadow
from .exit_permission import ExitPermission, assess, frame_id
from .clean_command_watch import cancel_clean_watch
from .garage_close import CloseReference
from .garage_stage import validate_stage
from .garage_commands import SAFE_DIRECT_COMMANDS
from .garage_config import (
    GarageConfigError,
    INITIALIZED_KEY,
    resolve_binding,
    resolve_exit_direction,
    resolve_exit_target,
    validate_binding,
    validate_binding_ownership,
)
from .garage_door import (
    ACTIVE_CLEANING_STATES, GarageControlError, GarageController, PauseReplyLost, ResumeConfirmation, cabinet_configured,
)
from .garage_safety import GarageSafety
from .return_wall_shadow import passage_extra_uncertainty, return_passage_uncertainty
from .v1_map_access import map_slot, position_content
from .v1_task_state import is_v1_task_active

REGISTRY_KEY = 'roborock_plus_garage_owners'
EVENT_GARAGE_ISSUE = 'roborock_plus_garage_issue'
_LOGGER = logging.getLogger(__name__)

_NEW_TASK_COMMANDS = frozenset({
    'app_start', 'app_segment_clean', 'app_zoned_clean', 'app_spot', 'app_goto_target',
})
# Commands that begin cleaning. ``app_goto_target`` is deliberately absent: it is
# the vehicle for the controlled exit itself, so treating it as a clean would
# recurse.
_CONTROLLED_EXIT_COMMANDS = frozenset({
    'app_start', 'app_segment_clean', 'app_zoned_clean', 'app_spot',
})
_RESUME_COMMANDS = frozenset({'app_resume', 'app_resume_build_map'})
_DIRECT_COMMANDS = SAFE_DIRECT_COMMANDS
_POST_CLEAN_CHARGE_SECONDS = 30
_DOCK_RECHECK_SECONDS = 600
_DOCK_POSITION_ISSUES = frozenset({'dock_map_unavailable', 'dock_position_conflict'})


class _DockPolls(NamedTuple):
    floor: int
    cleaning: int
    first_end: float
    last_end: float


class _FixedOpening(NamedTuple):
    epoch: int
    floor: int
    revision: str
    first_end: float
    deadline: float


class RobotObservation(NamedTuple):
    """One coherent robot reading. Physical facts only; no task identity.

    ``x``/``y`` are the map coordinates the safety decisions are based on, and are
    present only when ``position_trusted`` is true. They are here because a caller
    asked for them and the field was missing: ``_run_controlled_exit`` read
    ``getattr(robot, 'position', None)``, which is always ``None`` on a NamedTuple
    without that name, so its arrival test could never be satisfied and every
    controlled exit died on its deadline. A missing coordinate must be an
    explicit ``None``, never an absent attribute.
    """

    now: float
    utc: float
    state: Any
    in_cleaning: Any = None
    in_returning: Any = None
    summary: Any = None
    position_trusted: bool = False
    docked: bool = False
    fresh: bool = False
    sample_id: Any = None
    sample_utc: Any = None
    outside_danger_zone: bool | None = None
    position_sample_id: Any = None
    task_active: bool | None = None
    x: float | None = None
    y: float | None = None
    sample_started_utc: float | None = None
    map_flag: Any = None
    position_sample: Any = None
    # Scoped to the GOTO arrival check. Never evidence for a door close.
    exit_clear: bool | None = None
    departure_reference: CloseReference | None = None
    departure_map_ready: bool = False
    sample_map_flag: int | None = None


@dataclass
class _ShortExit:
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


def _transport_failure(error: Exception, *, status: bool = False) -> bool:
    """Only a lost RPC reply qualifies, including one wrapped by HA UpdateFailed."""
    from roborock.exceptions import RoborockConnectionException, RoborockTimeout

    transient = (TimeoutError, ConnectionError, RoborockTimeout, RoborockConnectionException)
    if status and error.__cause__ is not None:
        from homeassistant.helpers.update_coordinator import UpdateFailed

        if isinstance(error, UpdateFailed):
            return isinstance(error.__cause__, transient)
    return isinstance(error, transient)


def _name(value: Any) -> str:
    return str(getattr(value, 'name', value))


def command_name(command: Any) -> str:
    return str(getattr(command, 'value', command)).lower()


def configured(coordinator: Any) -> bool:
    options = coordinator.config_entry.options
    bindings = options.get('garage_bindings', {})
    return isinstance(bindings, Mapping) and isinstance(bindings.get(coordinator.duid), Mapping) and bindings[coordinator.duid].get('enabled') is True


def check_legacy_ownership(hass: Any, options: Mapping[str, Any], duid: str) -> None:
    """Retired with the flat guard; native bindings settle ownership among themselves."""


class GarageRuntime:
    """Adapt Home Assistant observations to the position-driven door rules."""

    def __init__(
        self, hass: Any, coordinator: Any, binding: Mapping[str, Any], *, store: Any = None,
        zone_provider: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        utc: Callable[[], float] = time.time,
    ) -> None:
        self.hass, self.coordinator = hass, coordinator
        self.entry = coordinator.config_entry
        self.binding = dict(binding)
        self.clock, self.utc = clock, utc
        self._zone_provider = zone_provider or self._zone
        self._upgrade_error: str | None = None
        self._listeners: list[Callable[[], None]] = []
        self._diagnostic_snapshot: Mapping[str, Any] | None = None
        self._unsubscribers: list[Callable[[], None]] = []
        self._contexts: list[str] = []
        #: The task carrying the current clean's door work, if a clean is running.
        self._sequence_task: asyncio.Task | None = None
        self._start_command: str | None = None
        self._exit_shadow: exit_close_shadow.ExitShadow | None = None
        self._exit_shadow_enabled: bool | None = None
        self._exit_shadow_sink = None
        self._exit_shadow_model: exit_close_shadow.Model | None = None
        #: Sleep between sequence checks. Replaceable so tests can run a whole trip in
        #: no time while the loop keeps its real deadline logic.
        self._sequence_sleep = asyncio.sleep
        self._closed = False
        self._installed_binding = None
        self._safety = GarageSafety(self)
        self._dispatching_clean = False
        self._last_issue: str | None = None
        self.stage_result: str | None = None
        #: How far the robot stopped from the last exit waypoint, in mm. ``None``
        #: when no exit has run or the position could not be trusted.
        self.exit_arrival_offset_mm: float | None = None
        self.stage_reason: str | None = None
        self._passage_lock = asyncio.Lock()
        self._requesting_close = False
        self._manual_return_pending = False
        self._manual_return_epoch: int | None = None
        self._dock_polls: _DockPolls | None = None
        self._dock_recheck_started: float | None = None
        self._dock_issue: str | None = None
        self._exit_dock_floor: int | None = None
        self._waiting_before_open = False
        self._fixed_opening: _FixedOpening | None = None
        self._exit_dock_fault: str | None = None
        self._short_exit: _ShortExit | None = None
        self.short_exit_status_only = False
        self._dock_wait_started: float | None = None
        self._passage_snapshot: dict[str, Any] | None = None
        self._exit = ExitPermission(self)
        self.controller = GarageController(
            binding=self.binding,
            door_observation=self.door_observation,
            robot_observation=self.robot_observation,
            move_door=self.move_door,
            close_allowed=self.close_allowed,
            clock=clock,
            utc=utc,
            passage_clearance=self._passage_clearance,
            prepare_passage_clearance=self._prepare_passage_clearance,
            read_return_status=self._read_return_status,
            departure_distance_mm=self.departure_distance_mm,
            stop_door=self.stop_door,
        )
        # No validated repeatability/age bounds on the current installation.
        self.dock_bounds: Callable[[], tuple[float, float]] | None = None
        self.controller.docked_clearance = self._docked_clearance
        self.controller.sweep_docked_clearance = lambda: self._docked_clearance(use_saved_sweep=True)
        self.controller.check_fixed_exit = self._confirm_fixed_opening
        self.controller.supports_stop = self.supports_stop
        self.controller.protective_pause = self._pause_robot
        self.controller.read_protection_status = getattr(coordinator, 'async_read_garage_status', None)
        self.controller.dock_status_read_due = getattr(coordinator, 'dock_status_read_due', None)
        self.controller.phase = 'idle'
        self.fixed_review = None
        self.exit_evidence = None
        self._exit_sleep = asyncio.sleep
        self.controller.automatic_close = self._automatic_close
        self.controller.wait_return_endpoint = self._wait_for_return_endpoint
        self.controller.check_return_binding = self._check_return_binding

    def set_fixed_review(self, review):
        self._exit.revoke()
        self.fixed_review = copy.deepcopy(review)
        self.publish()

    def exit_review_allowed(self):
        return not self._exit.active and not self._exit.frozen and self._exit.idle()

    def exit_clearance(self):
        """Options review may revoke changed consent, never grant it."""
        return self._exit_clearance(revoke=True)

    def diagnostic_exit_clearance(self):
        return self._exit_clearance(revoke=False)

    def diagnostic_close_allowed(self) -> bool:
        """Mirror close_allowed without consuming or revoking permissions."""
        permission = self._exit
        if self._closed or permission.supervised or permission.frozen:
            return False
        if permission.active and permission.reason(permission.preview_assessment(), revoke=False):
            return False
        entity_id = self.binding.get('close_permission_entity')
        if not entity_id:
            return True
        state = self.hass.states.get(entity_id)
        return state is not None and state.state == 'on' and not state.attributes.get('restored')

    def _legacy_preview_target(self, assessment):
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
            if robot.docked and self._uses_parked_center:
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
                      self._uses_parked_center, self.controller.phase, self._passage_image_id())
            if record.get('passage_reference_version') != 3:
                # Older confirmations also depend on mutable rectangle and upgrade state.
                source = None
        cached = self._exit._legacy_preview
        if source is not None and cached and cached[0] is assessment and cached[1] == source:
            return dict(cached[2])
        settings = self._legacy_exit_settings()
        target = {k: settings[k] for k in ('x', 'y')}
        self._exit._legacy_preview = assessment, source, target
        return dict(target)

    def _exit_clearance(self, *, revoke):
        result = self._exit.preview_assessment()
        reason = self._exit.reason(result, revoke=revoke)
        plan = result.plan
        legacy = None
        if not self._exit.active and self.binding.get('controlled_exit_enabled'):
            try:
                legacy = self._legacy_preview_target(result)
            except (GarageControlError, AttributeError, ValueError, TypeError, KeyError):
                pass
        return {
            'mode': self._exit.mode, 'geometry_valid': result.geometry,
            'permitted': reason is None, 'reason': reason, 'revision': result.revision,
            'target': dict(zip('xy', plan.candidate, strict=True)) if plan else None,
            'legacy_target': legacy, 'cabinet_configured': self._cabinet_configured,
            'buffer_mm': plan.buffer_mm if plan else None,
            'supervision': ('none' if not self._exit.supervised else
                            'armed' if self._exit.armed_until is not None and not reason else 'locked'),
            'review_revision': (self.fixed_review or {}).get('physical_revision'),
            'auto_close': self._exit.mode == 'sweep' and self.binding.get('exit_auto_close') is True
                          and reason is None,
        }

    async def async_exit_options(self, action, revision, save):
        await self._exit.change(action, revision, save)

    def finish_exit_reload(self, old_runtime):
        self._exit.finish(old_runtime._exit)

    def legacy_exit_valid(self):
        try:
            if self.binding.get('controlled_exit_enabled'):
                self._legacy_exit_settings()
            return self._legacy_docked_clearance(self._legacy_motion_geometry) is None
        except (GarageControlError, ValueError, AttributeError, KeyError, TypeError):
            return False

    def _dock_sample_age(self, age):
        if self.controller._closing:
            age = min(age, self.controller._protection_age())
        return age

    def _fixed_dock_reason(self, result):
        from .garage_close import valid_sample

        robot = self.controller.robot
        try:
            evidence = result.evidence
            sample = robot.position_sample
            point = self.fixed_review['reference']['parked_position']
            dock = self.fixed_review['reference']['reviewed_dock']
            age = self._dock_sample_age(evidence.max_age_s)
            if (not self.controller.robot_docked() or robot.in_returning != 0
                    or robot.in_cleaning is None or not valid_sample(robot, self.utc(), age)
                    or sample.duid != self.coordinator.duid
                    or sample.content_id != frame_id(position_content(self.coordinator).raw_api_response)
                    or (sample.charger_x, sample.charger_y) != (dock['x'], dock['y'])
                    or math.hypot(sample.x - point['x'], sample.y - point['y']) > evidence.bounds.dock_mm):
                return 'dock_clearance_unverified'
            if result.plan.sweep.hits(point['x'], point['y'], uncertainty_mm=evidence.bounds.dock_mm):
                return 'robot_in_door_sweep'
        except (GarageControlError, AttributeError, KeyError, ValueError, TypeError):
            return 'dock_clearance_unverified'
        return None

    def _automatic_close(self):
        return not self._exit.supervised and (not self._exit.active or
                                              self.binding.get('exit_auto_close') is True)

    # -- observations --------------------------------------------------------

    def _shadow(self, event, *, reason=None, target=None, frame=None):
        """Copy existing readings only. Observer failure cannot change the baseline."""
        try:
            if event == 'begin':
                enabled = self._exit_shadow_enabled
                if enabled is None:
                    enabled = exit_close_shadow.LOGGER.isEnabledFor(logging.INFO)
                self._exit_shadow = exit_close_shadow.ExitShadow(
                    model=self._exit_shadow_model, duid=self.coordinator.duid) if enabled else None
            trip = self._exit_shadow
            if trip is None:
                return
            if event == 'map':
                trip.map_result(frame)
                return
            # Keep only the immutable scalars needed for comparison, not the HA summary.
            robot = self.controller.robot._replace(summary=None)
            trip.mark(event, robot, target=target, reason=reason)
            if event == 'end':
                self._exit_shadow = None
                asyncio.get_running_loop().call_soon(exit_close_shadow.emit, trip, self._exit_shadow_sink)
        except Exception:
            self._exit_shadow = None
            _LOGGER.warning('Could not capture exit observation', exc_info=True)

    PASSAGE_MAP_TIMEOUT_SECONDS = 10

    def managing_motion(self) -> bool:
        """Only a live motion owner excludes the external-task observer."""
        return (self._dispatching_clean or self._manual_return_pending
                or self._manual_return_epoch is not None
                or (self._sequence_task is not None and not self._sequence_task.done()))

    def owns_garage_work(self) -> bool:
        """Include the first command, the running monitor, and an unresolved hold."""
        controller = self.controller
        return (self._safety.busy or self._passage_lock.locked() or self._manual_return_pending or self._manual_return_epoch is not None
                or (self._sequence_task is not None and not self._sequence_task.done())
                or controller.held_at_door
                or (controller.return_in_progress and not controller.return_completed)
                or (controller.task_in_progress and controller.task_running()))

    def observe_status(self) -> None:
        """Observe every coordinator sample, including while a door RPC waits."""
        self.controller.refresh()
        if (self._exit.active and (sample := self.controller.robot.position_sample) is not None
                and sample.content_id and sample.content_id not in self._exit.frames):
            self._exit.frames.append(sample.content_id)
        self.controller.observe_status_sample()
        if (trip := self._short_exit) is not None:
            issue = self._short_exit_status_issue(trip.floor)
            if issue or not self._idle_sdk_matches(allow_missing_floor=True):
                trip.reject_status(issue or 'sdk_mismatch', self.controller.robot, self._observation_max_age())
            elif not trip.fault:
                trip.observe(self.controller.robot, self._observation_max_age())
            self._watch_short_exit_door()
        self._observe_dock_poll(self.controller.robot)
        if (opening := self._fixed_opening) is not None:
            if not self._same_charge_window(opening):
                self._exit_dock_fault = 'dock_status_unverified'
            self._watch_short_exit_door()
        self._observe_idle_dock()
        self._safety.observe()
        self._watch_return_feedback()
        if self.controller.held_at_door:
            self.notify(self.controller.last_error)
        elif (not self._manual_return_pending and self.controller._manual_return_dispatch is not None
                and not self.controller.manual_return_waiting()):
            self._sync_phase_with_door()
        self._publish_observed()

    def observe_guard_position(self) -> None:
        """A newly accepted frame can preempt the startup timer."""
        if self._safety.enabled and not self._closed and not self.managing_motion():
            self.controller.refresh()
            self._safety.observe()

    def observe_map_selection(self) -> None:
        """An explicit floor switch is never a transient gap during departure."""
        if self._short_exit is not None:
            self._short_exit.reject_status('map_selection', self.controller.robot, self._observation_max_age())
        if self._fixed_opening is not None:
            self._exit_dock_fault = 'dock_status_unverified'
        if self._uses_short_exit:
            self._dock_polls = None

    def observe_live_status(self, state: str, map_flag: Any, *, from_push: bool = False) -> None:
        """A live observation can only revoke an existing pause permission."""
        self.controller.observe_live_status(state, map_flag)
        if from_push:
            self._safety.push(state)
        if (trip := self._short_exit) is not None and not trip.fault:
            allowed = ('idle',) if trip.idle_seen else ('manual_mode', 'idle')
            status = self.coordinator.properties_api.status
            if (state not in allowed and (trip.manual or state not in ('charging', 'charging_complete'))):
                trip.fault = 'controlled_exit_failed'
            elif getattr(status, 'in_cleaning', None) != 0 or getattr(status, 'in_returning', None) != 0:
                trip.reject_status('task_flags', self.controller.robot, self._observation_max_age())
            elif not (type(map_flag) is int and map_flag == trip.floor) and not (
                    map_flag is None and trip.wait_for_floor(state, self.utc())):
                trip.reject_status('floor_mismatch', self.controller.robot, self._observation_max_age())
            elif state == 'idle' and trip.manual:
                # A push can veto re-entry into manual, never count as an idle poll.
                trip.idle_seen = True
        if self._exit_dock_floor is not None and (
                state not in ('charging', 'charging_complete') or type(map_flag) is not int
                or map_flag != self._exit_dock_floor or self.controller.task_running()):
            self._exit_dock_fault = 'dock_status_unverified'
        if self.controller._idle_return_reads is not None and not self._idle_sdk_matches():
            self.controller._idle_return_reads = None
        if (state not in ('charging', 'charging_complete') or type(map_flag) is not int
                or (self._dock_polls and self._dock_polls.floor != map_flag)):
            self._dock_polls = None
            self._dock_recheck_started = None
            self._dock_wait_started = None
        if self._exit.signature or self._exit.completed:
            reference = (self.fixed_review or {}).get('reference', {}).get('map_reference', {})
            if (type(map_flag) is not int or reference.get('map_flag') != map_flag
                    or (self._exit.armed_until is not None and state not in ('charging', 'charging_complete'))):
                self._exit.revoke()
                self.notify('exit_review_required')
        if from_push and state == 'paused':
            self.controller.observe_pause_push()
        if self.controller.held_at_door:
            self.notify(self.controller.last_error)
        self.publish()

    def _passage_bindings(self) -> tuple[dict, dict, dict]:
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

    def _passage_image_id(self) -> tuple[int, str | None]:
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

    def _confirmed_return_sweep(self, confirmation):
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

    def _return_map_generation(self, confirmation, expected_added_at=None) -> int:
        from .door_sweep_context import require_passage_generation, saved_map_added_at

        api = self.coordinator.properties_api
        flag = getattr(getattr(api, 'status', None), 'current_map', None)
        try:
            return require_passage_generation(confirmation.get('map_reference'), flag,
                                              saved_map_added_at(api, flag), expected_added_at)
        except ValueError as err:
            raise GarageControlError(str(err)) from err

    def _require_passage_map_reference(self, confirmation: dict | None, raw: Any,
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

    def _require_same_return_pause(self, epoch: int, paused_at: float) -> None:
        controller = self.controller
        # A status sample may expire during I/O without revoking this pause.
        # The controller actively reads a new status before opening the door.
        if (self._closed or not controller._pause_owned
                or epoch != controller._pause_epoch or epoch != controller._command_epoch
                or paused_at != controller._pause_started):
            raise GarageControlError(controller._pause_loss_reason)

    async def _prepare_passage_clearance(self) -> None:
        """Read position and walls from one native post-pause response."""
        from roborock.roborock_typing import RoborockCommand
        from .door_sweep_map_reference import read_return_path_tail, read_return_position
        from .door_sweep_store import get_door_sweep_store

        self._passage_snapshot = None
        controller = self.controller
        if self._closed or not controller.passage_context_valid():
            raise GarageControlError('return_context_lost')
        epoch, paused_at = controller._pause_epoch, controller._pause_started
        entry = 'manual' if self._manual_return_pending else 'automatic'
        try:
            if self._exit.active:
                permit = self._exit.require()
                start = self.clock()
                async with asyncio.timeout(min(self.PASSAGE_MAP_TIMEOUT_SECONDS, permit.evidence.max_age_s)):
                    trait = self.coordinator.properties_api.map_content
                    async with map_slot(self.coordinator, independent=True):
                        self._require_same_return_pause(epoch, paused_at)
                        previous = position_content(self.coordinator).raw_api_response
                        response = await trait.rpc_channel.send_command(RoborockCommand.GET_MAP_V1)
                self._require_same_return_pause(epoch, paused_at)
                self._exit.accept_frame(response, previous)
                self._exit.require(response)
                self._passage_snapshot = {
                    'epoch': epoch, 'paused_at': paused_at, 'position': read_return_position(response),
                    'fixed_revision': permit.revision, 'started': start,
                }
                return
            bindings = self._passage_bindings()
            async with asyncio.timeout(self.PASSAGE_MAP_TIMEOUT_SECONDS):
                store = get_door_sweep_store(self.hass)
                await store.async_load()
                trait = self.coordinator.properties_api.map_content
                confirmation = store.get_loaded(self.coordinator.duid)
                sweep = self._confirmed_return_sweep(confirmation)
                map_added_at = self._return_map_generation(confirmation)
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

    def _log_cached_passage_map_mismatch(self, snapshot: dict) -> None:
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

    def _passage_clearance(self) -> str | None:
        from .door_sweep_store import get_door_sweep_store

        snapshot = self._passage_snapshot
        if snapshot is None:
            return 'position_unverifiable'
        if (self._closed or not self.controller.passage_context_valid()
                or snapshot['epoch'] != self.controller._pause_epoch
                or snapshot['paused_at'] != self.controller._pause_started):
            return 'return_context_lost'
        try:
            if self._exit.active or 'fixed_revision' in snapshot:
                result = self._exit.require()
                if (result.revision != snapshot.get('fixed_revision')
                        or not 0 <= self.clock() - snapshot['started'] <= result.evidence.max_age_s):
                    return 'position_unverifiable'
                if result.plan.sweep.hits(*snapshot['position'], uncertainty_mm=result.evidence.bounds.travel_mm):
                    return 'robot_in_door_sweep'
                return None
            if self._passage_bindings() != snapshot['bindings']:
                return 'geometry_confirmation_changed'
            confirmation = snapshot['confirmation']
            self._return_map_generation(confirmation, snapshot['map_added_at'])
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

    def _motion_geometry(self):
        if self._exit.active:
            return self.fixed_review['reference'], self._exit.require().plan.sweep
        return self._legacy_motion_geometry()

    @property
    def _cabinet_configured(self) -> bool:
        return cabinet_configured(self.binding)

    def _legacy_motion_geometry(self):
        return self._reviewed_geometry(self.controller.robot.position_sample)

    @property
    def _uses_parked_center(self) -> bool:
        return not self._exit.active and self._cabinet_configured and self.dock_bounds is None

    def _observe_dock_poll(self, robot: RobotObservation) -> None:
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
            self._dock_polls = _DockPolls(robot.map_flag, robot.in_cleaning, end, end)
        elif end > old.last_end:
            self._dock_polls = old._replace(last_end=end)

    def _dock_settled(self, robot: RobotObservation, *, minimum_seconds: int = 0) -> bool:
        polls = self._dock_polls
        return bool(polls and self.controller.robot_docked() and robot.docked and robot.fresh
                    and (robot.map_flag, robot.in_cleaning, robot.in_returning) == (polls.floor, polls.cleaning, 0)
                    and robot.sample_utc == polls.last_end and robot.sample_started_utc is not None
                    and 0 <= self.utc() - robot.sample_started_utc <= self._observation_max_age()
                    and robot.sample_started_utc - polls.first_end >= max(
                        self.binding['dock_settle_seconds'], minimum_seconds))

    def _current_dock_frame(self):
        frame = getattr(self.coordinator, 'garage_dock_reference', None)
        if (frame is None or not self._dock_polls
                or frame.requested_at.timestamp() < self._dock_polls.first_end):
            return None
        return frame

    def _missing_dock_reason(self) -> str:
        """Only a verified raw conflict in this charging window can explain a missing frame."""
        requested = getattr(self.coordinator, 'garage_dock_conflict_at', None)
        if (isinstance(requested, datetime) and requested.utcoffset() is not None
                and self._dock_polls and self._dock_polls.first_end <= requested.timestamp() <= self.utc()):
            return 'dock_position_conflict'
        return 'dock_map_unavailable'

    def _idle_dock_ready(self) -> bool:
        c = self.controller
        return (not self._closed and self.binding.get('controlled_exit_enabled') is True
                and self._uses_parked_center and not self._exit.frozen and not self._upgrade_error
                and c.phase == 'idle' and not c.close_interrupted and not c._closing
                and not self.owns_garage_work() and not c.task_in_progress
                and not c.task_running() and c.robot.in_cleaning == 0 and c.robot.in_returning == 0
                and c.closed_confirmed() and not c._cover_moving and not c.door_blocked_reason()
                and c.last_error == self._last_issue == self._dock_issue
                and self._dock_settled(c.robot, minimum_seconds=30))

    @property
    def needs_idle_dock_map(self) -> bool:
        """Only borrow the existing map slot. Never initiate or resume an operation."""
        return (self._dock_recheck_started is not None
                and self.clock() - self._dock_recheck_started < _DOCK_RECHECK_SECONDS
                and self._idle_dock_ready())

    def _observe_idle_dock(self) -> None:
        """Re-evaluate a parked robot on status polls, even after the fast window expires."""
        c = self.controller
        if not self._idle_dock_ready():
            # A foreground retry owns the slot briefly, not a new ten-minute budget.
            if self._dock_polls is None or c.task_running():
                self._dock_recheck_started = None
            return
        try:
            self._cabinet_geometry(c.robot, use_saved_sweep=True, diagnose=True)
            if self._dock_issue and not self._uses_short_exit:
                self._controlled_exit_settings()
        except GarageControlError as err:
            reason = err.reason
        else:
            self._dock_recheck_started = None
            if self._dock_issue:
                c.last_error = None
                self.notify(None)
            return
        if reason not in _DOCK_POSITION_ISSUES:
            self._dock_recheck_started = None
            return
        now = self.clock()
        if self._dock_recheck_started is None:
            self._dock_recheck_started = now
        elif now - self._dock_recheck_started >= _DOCK_RECHECK_SECONDS and self._dock_issue is None:
            self._dock_issue = c.last_error = reason
            self.notify(reason)

    @property
    def needs_exit_dock_map(self) -> bool:
        """Borrow the active cadence only while preparing this departure."""
        return (self._fixed_opening is None and self._exit_dock_floor is not None and self._exit_dock_fault is None
                and not self._closed and not self._manual_return_pending
                and self.controller.robot_docked() and not self.controller.task_running()
                and self.controller.robot.map_flag == self._exit_dock_floor
                and self._current_dock_frame() is None)

    @property
    def needs_final_dock_map(self) -> bool:
        """An old dock frame cannot finish the current charging window."""
        c = self.controller
        return (self._uses_parked_center and not self._closed and c.task_in_progress
                and not c.held_at_door and not c.closed_confirmed() and c.robot_docked()
                and not c.task_running() and self._current_dock_frame() is None)

    def _parked_geometry(self, robot, *, use_saved_sweep=False, diagnose=False):
        """Charging establishes the fixed centre. The map may veto it, never move it."""
        from .exit_permission import frame_id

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

    def _reviewed_sweep(self, *, use_saved_sweep, require_v3=False):
        """Check the installation separately from any particular robot position."""
        from .door_sweep_store import get_door_sweep_store

        self._passage_bindings()
        confirmation = get_door_sweep_store(self.hass).for_motion(self.coordinator.duid)
        if not confirmation or (require_v3 and confirmation.get('passage_reference_version') != 3):
            raise GarageControlError('geometry_unconfirmed')
        if use_saved_sweep and not self._exit.active and confirmation.get('passage_reference_version') == 3:
            generation = self._return_map_generation(confirmation)
        else:
            raw = position_content(self.coordinator).raw_api_response
            generation = self._require_passage_map_reference(confirmation, raw)
        return confirmation, self._confirmed_return_sweep(confirmation), generation

    def _reviewed_geometry(self, sample, *, parked=False, use_saved_sweep=False, diagnose=False):
        """Controlled exit and automatic closing share the calibrated v3 boundary."""
        confirmation, sweep, _ = self._reviewed_sweep(use_saved_sweep=use_saved_sweep, require_v3=diagnose)
        if sample is None:
            raise GarageControlError('geometry_confirmation_changed')
        dock = confirmation['reviewed_dock']
        dx, dy = sample.charger_x - dock['x'], sample.charger_y - dock['y']
        if self._uses_parked_center and confirmation.get('passage_reference_version') == 3:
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

    def _cabinet_frame(self, robot):
        """Require a fresh position paired with the current native map frame."""
        from .exit_permission import frame_id
        from .garage_close import valid_sample

        frame = robot.position_sample
        raw = position_content(self.coordinator).raw_api_response
        if (not valid_sample(robot, self.utc(), self._observation_max_age())
                or frame.duid != self.coordinator.duid or frame.content_id != frame_id(raw)
                or (not robot.docked and (frame.x, frame.y) != (robot.x, robot.y))):
            raise GarageControlError('position_unverifiable')
        return frame

    def _cabinet_geometry(self, robot, *, use_saved_sweep=False, diagnose=False):
        try:
            if robot.docked and self._uses_parked_center:
                return self._parked_geometry(robot, use_saved_sweep=use_saved_sweep, diagnose=diagnose)
            frame = self._cabinet_frame(robot)
            return self._reviewed_geometry(frame, use_saved_sweep=use_saved_sweep)
        except GarageControlError:
            raise
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as err:
            raise GarageControlError('position_unverifiable') from err

    def _docked_clearance(self, *, use_saved_sweep=False) -> str | None:
        try:
            if self._exit.active:
                return self._fixed_dock_reason(self._exit.require())
            self._exit.check()
            return self._legacy_docked_clearance(use_saved_sweep=use_saved_sweep)
        except GarageControlError as err:
            return err.reason

    def _legacy_docked_clearance(self, geometry=None, *, use_saved_sweep=False) -> str | None:
        """Preserve independent error bounds where available."""
        from .garage_close import valid_sample

        robot = self.controller.robot
        try:
            if self._uses_parked_center:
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

    def _use_saved_close_sweep(self, robot: RobotObservation) -> bool:
        if self._requesting_close:
            return (robot.state == 'idle' and robot.task_active is False
                    and not self.controller.task_in_progress and robot.in_returning == 0)
        return (self.controller.task_in_progress and robot.task_active is True
                and robot.state in ACTIVE_CLEANING_STATES and robot.in_returning == 0)

    def _cabinet_clearance(self, robot: RobotObservation, *, use_saved_sweep: bool):
        """Use a same-frame dock origin for an automatic cleaning close only."""
        try:
            if (use_saved_sweep and self._uses_parked_center and not self._requesting_close
                    and self.controller.phase != 'controlled_exit' and not robot.docked
                    and self.binding.get('task_door_mode') == 'after_exit'
                    and self._use_saved_close_sweep(robot)):
                frame = self._cabinet_frame(robot)
                confirmation, sweep, generation = self._reviewed_sweep(use_saved_sweep=True)
                if confirmation.get('passage_reference_version') == 3:
                    from .garage_guard_position import relative_clearance

                    return relative_clearance(frame, confirmation, sweep, generation)
            _, sweep = self._cabinet_geometry(robot, use_saved_sweep=use_saved_sweep)
            return (sweep.past_exit(robot.x, robot.y),
                    max(0, sweep.distance_mm(robot.x, robot.y) - sweep.radius_mm), None)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as err:
            raise GarageControlError('position_unverifiable') from err

    def departure_distance_mm(self) -> float | None:
        """Measure clearance to the expanded edge for a calibrated ordinary exit."""
        position = self.controller.contained_position()
        if position is None:
            return None
        try:
            if not self._exit.active and self._cabinet_configured:
                robot = self.controller.robot
                _, distance, reference = self._cabinet_clearance(
                    robot, use_saved_sweep=self._use_saved_close_sweep(robot))
                return distance if reference == robot.departure_reference else None
            _, sweep = self._motion_geometry()
            return sweep.distance_mm(*position)
        except (GarageControlError, AttributeError, KeyError, ValueError, TypeError, OverflowError):
            return None

    def _zone(self) -> Any:
        from .safe_zone_store import get_safe_zone_store
        stored = get_safe_zone_store(self.hass).get_loaded(self.coordinator.duid)
        return None if stored is None else stored.zone

    def door_observation(self) -> dict[str, Any]:
        """Read the cover and its contacts, excluding restored provider values."""
        binding = getattr(self, 'binding', {})
        cover = self.hass.states.get(binding.get('cover_entity_id', ''))
        attrs = {} if cover is None else cover.attributes
        phase = getattr(getattr(self, 'controller', None), 'phase', None)
        own_context = getattr(getattr(cover, 'context', None), 'id', None) in self._contexts
        own_close = phase == 'closing' or (own_context and phase == 'pausing_return')
        available = (
            binding.get('handover_confirmed') is True
            and cover is not None
            and cover.state not in ('unknown', 'unavailable')
            and (cover.state != 'closing' or own_close)
        )
        values: dict[str, Any] = dict(
            cover_available=available,
            closing=cover is not None and cover.state == 'closing',
            moving=cover is not None and cover.state in ('opening', 'closing'),
            closed=cover is not None and cover.state == 'closed',
            position=attrs.get('current_position'),
            restored=attrs.get('restored') is True,
        )
        for direction in ('open', 'close'):
            contact = self.hass.states.get(binding.get(f'{direction}_contact', ''))
            values[f'{direction}_contact'] = (
                None if contact is None or contact.attributes.get('restored') else contact.state
            )
        return values

    def _observation_max_age(self):
        interval = getattr(self.coordinator, 'update_interval', timedelta(seconds=60))
        limit = max(1.0, interval.total_seconds() * 2) if isinstance(interval, timedelta) else 120.0
        # A switch to cloud polling cannot extend an in-progress departure.
        return min(limit, self._short_exit.max_age) if self._short_exit is not None else limit

    def robot_observation(self) -> RobotObservation:
        """Read the robot: state, dock presence, and whether it is past the zone.

        ``outside_danger_zone`` is only computed from a trusted position. The
        charger marker must itself lie inside the zone for a docked robot's
        substituted position to count, so a parked robot can never be mistaken
        for a departed one.

        The resolved coordinate is carried through as well. It is the same number
        ``outside_danger_zone`` was derived from, so handing it to callers costs
        nothing and stops them reading for a field this record does not define.
        """
        c = self.coordinator
        data = getattr(c, 'data', None)
        sample = getattr(c, 'garage_status_sample', None) or {}
        stamp = sample.get('sampled_at')
        sampled = stamp.timestamp() if isinstance(stamp, datetime) else None
        max_age = self._observation_max_age()
        fresh = bool(getattr(c, 'last_update_success', False) and sampled is not None
                     and 0 <= self.utc() - sampled <= max_age)
        state = str(sample.get('state', 'unknown'))
        robot = RobotObservation(
            now=self.clock(), utc=self.utc(), state=state,
            in_cleaning=sample.get('in_cleaning'), in_returning=sample.get('in_returning'),
            summary=getattr(data, 'clean_summary', None),
            docked=state in ('charging', 'charging_complete'), fresh=fresh,
            sample_id=sampled, sample_utc=sampled,
            task_active=is_v1_task_active(
                state=state, in_cleaning=sample.get('in_cleaning'), in_returning=sample.get('in_returning'),
            ),
            sample_started_utc=(sample['request_started_at'].timestamp()
                                if isinstance(sample.get('request_started_at'), datetime) else None),
            map_flag=getattr(getattr(getattr(c, 'properties_api', None), 'status', None), 'current_map', None),
            sample_map_flag=sample.get('map_flag'),
        )
        if self._short_exit is not None or self._fixed_opening is not None:
            # A charging or undocking poll conveys no live position evidence.
            return robot
        trusted = False
        outside: bool | None = None
        position_sample: float | None = None
        position_x: float | None = None
        position_y: float | None = None
        map_stamp = getattr(c, 'last_map_position_update', None)
        if isinstance(map_stamp, datetime) and map_stamp.utcoffset() is not None:
            candidate = map_stamp.timestamp()
            if math.isfinite(candidate) and 0 <= candidate <= self.utc():
                position_sample = candidate
        try:
            resolved = c.resolve_vacuum_position()
            zone = None if self._exit.active or self._cabinet_configured else self._zone_provider()
            map_data = getattr(position_content(c), 'map_data', None)
            charger = getattr(map_data, 'charger', None)
            numbers = (resolved.x, resolved.y, getattr(charger, 'x', None), getattr(charger, 'y', None))
            valid = all(isinstance(n, (int, float)) and not isinstance(n, bool)
                        and math.isfinite(n) for n in numbers)
            bounds = () if zone is None else (zone.min_x, zone.max_x, zone.min_y, zone.max_y)
            valid_zone = (len(bounds) == 4 and all(
                isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n)
                for n in bounds
            ) and zone.min_x < zone.max_x and zone.min_y < zone.max_y)
            trusted = bool(resolved.trusted and valid)
            zone_trusted = bool(valid_zone
                           and zone.min_x <= charger.x <= zone.max_x
                           and zone.min_y <= charger.y <= zone.max_y)
            if state in ('charging', 'charging_complete'):
                trusted = trusted and math.hypot(resolved.x - charger.x, resolved.y - charger.y) <= 1000
            if trusted:
                position_x, position_y = resolved.x, resolved.y
            if (trusted and self._exit.active and fresh and hasattr(self, 'controller')
                    and not state.startswith('charging')):
                try:
                    permit = self._exit.require()
                    outside = self._outside_fixed(permit, (resolved.x, resolved.y))
                except GarageControlError:
                    outside = None
            elif trusted and zone_trusted and fresh and position_sample is not None:
                outside = not (zone.min_x <= resolved.x <= zone.max_x
                               and zone.min_y <= resolved.y <= zone.max_y)
        except (AttributeError, TypeError, ValueError, OverflowError):
            trusted = False
            position_x = position_y = None
        frame = getattr(c, 'garage_position_sample', None)
        if frame is not None and (frame.duid != c.duid or frame.map_flag != sample.get('map_flag')
                                  or sample.get('in_returning') != 0 or sample.get('in_cleaning') is None):
            frame = None
        robot = robot._replace(
            position_sample=frame,
            departure_map_ready=getattr(c, 'garage_departure_map_ready', False) is True,
            position_trusted=trusted,
            outside_danger_zone=outside, position_sample_id=position_sample,
            x=position_x, y=position_y,
        )
        if (not self._exit.active and self._cabinet_configured and hasattr(self, 'controller')
                and frame is not None and not robot.docked):
            if ((self._installed_binding is not None or self._safety.enabled) and not self.managing_motion()
                    and state in ACTIVE_CLEANING_STATES and self.controller.phase != 'controlled_exit'):
                return robot
            try:
                arriving = self.controller.phase == 'controlled_exit'
                clear, _, reference = self._cabinet_clearance(
                    robot, use_saved_sweep=arriving or self._use_saved_close_sweep(robot))
                if arriving:
                    return robot._replace(exit_clear=clear)
                return robot._replace(outside_danger_zone=clear, departure_reference=reference)
            except GarageControlError:
                return robot  # Unknown clearance blocks both arrival and closing.
        return robot

    @staticmethod
    def _outside_fixed(permit, position):
        sweep = permit.plan.sweep
        uncertainty = permit.evidence.bounds.travel_mm
        return (sweep.local_mm(*position)[1] > sweep.radius_mm + uncertainty
                and not sweep.hits(*position, uncertainty_mm=uncertainty))

    def close_allowed(self) -> bool:
        if self._exit.supervised or self._exit.frozen:
            return False
        if self._exit.active and self._exit.reason(assess(self)):
            return False
        entity_id = self.binding.get('close_permission_entity')
        if not entity_id:
            return True
        state = self.hass.states.get(entity_id)
        return state is not None and state.state == 'on' and not state.attributes.get('restored')

    def supports_stop(self) -> bool:
        cover = self.hass.states.get(self.binding.get('cover_entity_id', ''))
        features = cover.attributes.get('supported_features') if cover is not None else None
        return (isinstance(features, int) and bool(features & 8)
                and cover.state not in ('unknown', 'unavailable') and not cover.attributes.get('restored'))

    # -- actions -------------------------------------------------------------

    async def move_door(self, direction: str, operation_id: int | None = None) -> None:
        """Command the cover under our own context so it is not read as external."""
        self.require_current_binding()
        self._exit.check()
        if direction == 'close' and self._exit.supervised:
            raise GarageControlError('exit_verification_locked')
        context = self._make_context()
        self._contexts.append(context.id)
        self._contexts = self._contexts[-64:]
        if direction == 'close':
            self._shadow('close')
        await self.hass.services.async_call(
            'cover', f'{direction}_cover', {'entity_id': self.binding['cover_entity_id']},
            blocking=True, context=context,
        )

    async def stop_door(self) -> None:
        """Stop the cover immediately under our own context when supported."""
        if not self.supports_stop():
            raise GarageControlError('close_protection_unverified')
        context = self._make_context()
        self._contexts.append(context.id)
        self._contexts = self._contexts[-64:]
        await self.hass.services.async_call(
            'cover', 'stop_cover', {'entity_id': self.binding['cover_entity_id']},
            blocking=True, context=context,
        )

    def _make_context(self) -> Any:
        """Build a Home Assistant context, or a stand-in when running headless.

        Keeping this in one place lets the controller be exercised without Home
        Assistant; a hard import inside ``move_door`` made every headless run fail
        with ``door_command_failed`` before the service was even called.
        """
        try:
            from homeassistant.core import Context
        except ImportError:  # headless tests
            return SimpleNamespace(id=f'ctx-{len(self._contexts)}')
        return Context()

    async def async_control_command(self, command: str, params: Any = None, *, refresh: bool = True) -> Any:
        """Send the robot commands the controller owns: pause, resume, waypoint."""
        name = command_name(command)
        if name not in ('app_pause', 'app_resume', 'app_goto_target'):
            raise GarageControlError('unsupported_guarded_command')
        if name == 'app_goto_target':
            if (not isinstance(params, (list, tuple)) or len(params) != 2
                    or any(type(value) is not int for value in params)):
                raise GarageControlError('invalid_controlled_exit_target')
        self.require_current_binding()
        if name == 'app_goto_target':
            response = await self.coordinator.properties_api.command.send(name, list(params))
        else:
            self.coordinator.last_resume_command = 'app_resume'
            resume = getattr(self.coordinator, 'async_send_garage_resume', None)
            if name == 'app_resume' and resume is not None:
                response = await resume()
            else:
                response = await self.coordinator.properties_api.command.send(name)
        if refresh:
            await self.coordinator.async_refresh()
        return response

    # -- lifecycle -----------------------------------------------------------

    async def _upgrade_door_confirmation(self) -> None:
        """Upgrade a legacy binding without moving hardware or granting a passage."""
        from .door_sweep_store import get_door_sweep_store

        if self._exit.active or not self._cabinet_configured:
            return

        def context():
            self._passage_bindings()
            flag, image_id = self._passage_image_id()
            return dict(binding=self.binding, map_flag=flag, image_entity_id=image_id,
                        zone=self._zone_provider())

        try:
            await get_door_sweep_store(self.hass).async_upgrade_v2(self.coordinator.duid, context)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError) as err:
            reason = 'garage_setup_failed' if isinstance(err, OSError) else 'door_reference_review_required'
            self._upgrade_error = self.controller.last_error = reason
            _LOGGER.warning('Door confirmation upgrade failed for %s: %s', self.coordinator.duid, err)
            self.notify(reason)

    async def async_restore(self) -> None:
        """Verify the binding is coherent; there is no saved task to recover."""
        self.entry = self.coordinator.config_entry
        refresh = getattr(self.coordinator, 'async_refresh', None)
        if refresh is not None:
            await refresh()
        self.controller.refresh()
        self._sync_phase_with_door()

    def _sync_phase_with_door(self) -> None:
        """Keep the reported phase honest when no sequence is running.

        The phase describes what the integration is doing. With no clean in flight the
        only thing it can honestly say is what the door looks like: closed, open, or
        unreadable. Without this, a phase chosen at start-up (when the contacts had not
        reported yet) would persist for hours and contradict the door it describes.
        """
        if self.controller.held_at_door:
            return
        if self._safety.issue:
            self.controller.phase = 'blocked'
            return
        if self.controller.task_in_progress:
            # A sequence owns the phase; it is authoritative about its own progress.
            return
        if self.controller.return_in_progress and not self.controller.return_completed:
            # A return is under way. Reporting 'idle' because the door happens to be
            # shut erases the fact that the robot is still outside waiting to come in,
            # and the phase is what the departure rule and the household read.
            return
        if self.controller.closed_confirmed():
            self.controller.phase = 'idle'
        elif self.controller.open_confirmed():
            if self.controller.robot_docked() and not self.controller.task_running():
                self.controller.phase = 'idle'
            else:
                self.controller.phase = 'outside'
        elif self.controller.door_blocked_reason() is not None:
            self.controller.phase = 'blocked'

    async def async_start(self) -> None:
        """Bring the binding up. Starts no loop and commands nothing.

        There used to be a one-second background loop here that re-evaluated the door
        against the robot's state. It is what shut a hand-opened door: a poll has no
        notion of a sequence, so "door open, robot docked, nothing happening" looked
        like a reason to close, once a second, all evening.

        Nothing replaces it. The only caller that moves the door is a clean sequence,
        which runs inside ``async_send`` and handles its own mid-task returns and final
        close. A door operated by the household sees no integration activity at all.
        """
        await self.async_restore()
        await self._upgrade_door_confirmation()
        await self.async_attach()
        self.publish()

    def shutdown(self) -> None:
        """Stop following any clean in progress, and give the door back.

        Releasing ownership is not tidiness. `async_setup_garages` refuses a cover
        that is already in `owners` with `duplicate_binding`, and that map is
        process-wide while a reload builds a brand-new runtime. Leaving the entry
        behind meant any reload -- including a plain `automation.reload`, which
        restarts the whole config entry -- permanently disabled the garage until
        Home Assistant itself restarted: the runtime was never attached, so every
        clean command was refused with `session_recovery_required` and the robot
        only beeped.

        Only the entry that is still *this* runtime is removed. A late second call
        to `shutdown()` must not evict the runtime that replaced us.
        """
        self._closed = True
        self._safety.shutdown()
        if (task := self.controller._protecting_return) is not None and not task.done():
            task.cancel()
        self._shadow('end', reason='shutdown')
        self.controller.cancel_return()
        if self._sequence_task is not None:
            self._sequence_task.cancel()
            self._sequence_task = None
        for unsubscribe in self._unsubscribers:
            try:
                unsubscribe()
            except Exception:
                _LOGGER.exception('Failed to unsubscribe garage listener')
        self._unsubscribers.clear()
        self._diagnostic_snapshot = None
        self._listeners.clear()
        owners = getattr(self.hass, 'data', {}).get(REGISTRY_KEY)
        if isinstance(owners, dict):
            cover = self.binding.get('cover_entity_id')
            if cover is not None and owners.get(cover) is self:
                del owners[cover]

    # -- the sequence --------------------------------------------------------

    async def _pause_robot(self) -> None:
        await self.async_control_command('app_pause')

    async def _pause_return_robot(self) -> None:
        # The return controller immediately requests status on its own.
        await self.async_control_command('app_pause', refresh=False)

    async def _pause_automatic_return(self) -> None:
        try:
            await self._pause_return_robot()
        except Exception as err:
            if isinstance(err, GarageControlError) or not _transport_failure(err):
                raise
            _LOGGER.warning('Garage app_pause reply unavailable (%s), verifying status', type(err).__name__)
            raise PauseReplyLost from err

    async def _read_return_status(self, *, resume_deadline: float | None = None) -> ResumeConfirmation | None:
        controller = self.controller
        previous = getattr(controller.robot, 'sample_id', None)
        requested = self.utc()
        deadline = resume_deadline if resume_deadline is not None else controller.return_pause_deadline
        if deadline is None:
            deadline = controller.clock() + controller.PAUSE_CONFIRM_TIMEOUT_SECONDS

        def expired() -> bool:
            # Some transports translate cancellation into a normal reply.
            return window.expired() or controller.clock() >= deadline

        try:
            async with asyncio.timeout(deadline - controller.clock()) as window:
                try:
                    sample = await self.coordinator.async_read_garage_status()
                except Exception as err:
                    if (expired() or self._closed or self._manual_return_pending or not controller.return_in_progress
                            or controller._pause_epoch != controller._command_epoch
                            or isinstance(err, GarageControlError) or not _transport_failure(err, status=True)):
                        raise
                    # Both requests share the original timeout. Never retry a
                    # reply with stale data, an invalid floor or a changed task.
                    _LOGGER.warning('Garage return status lost (%s), reading once more', type(err).__name__)
                    requested = self.utc()
                    sample = await self.coordinator.async_read_garage_status()
                if expired() and resume_deadline is None:
                    raise TimeoutError
        except Exception as err:
            if controller._pause_epoch != controller._command_epoch:
                raise GarageControlError(controller._pause_loss_reason) from err
            if controller.waiting_for_return_pause and expired():
                raise GarageControlError('pause_not_observed') from err
            raise GarageControlError('return_status_unavailable') from err
        if self._closed or controller._pause_epoch != controller._command_epoch:
            raise GarageControlError(controller._pause_loss_reason)
        controller.refresh()
        direct = None
        if resume_deadline is not None:
            # An independent get_status does not update HA's last_update_success.
            # Its sample cannot establish position, dock clearance or pause ownership.
            direct = ResumeConfirmation(controller.robot.sample_id, self._observation_max_age())
            if type(controller.robot.map_flag) is not int or controller.robot.map_flag != controller._pause_map:
                raise GarageControlError('return_map_changed')
        if (sample is not self.coordinator.garage_status_sample
                or not controller._sample_after(previous, requested, resume_status=direct)):
            raise GarageControlError('return_status_unavailable')
        if type(sample.get('map_flag')) is not int or sample['map_flag'] != controller._pause_map:
            raise GarageControlError('return_map_changed')
        if controller._pause_epoch != controller._command_epoch:
            raise GarageControlError(controller._pause_loss_reason)

        return direct

    async def _resume_robot(self) -> ResumeConfirmation | None:
        """A missing reply does not tell us whether the robot started moving."""
        dispatch = self.controller._return_dispatch
        reason = 'return_resume_send_failed'
        try:
            await self.async_control_command('app_resume', refresh=False)
            reason = 'return_resume_refresh_failed'
            previous = self.coordinator.garage_status_sample
            await self.coordinator.async_refresh()
            current = self.coordinator.garage_status_sample
            if self.coordinator.last_update_success and current is not previous and current:
                if current.get('state') != 'paused':
                    return None
                reason = 'resume_not_observed'
                detail = 'paused'
            else:
                detail = 'no_new_status' if self.coordinator.last_update_success else 'update_failed'
        except GarageControlError:
            raise
        except Exception as err:  # noqa: BLE001 - SDK and HA can both fail after the robot received the command.
            detail = type(err).__name__
            error = err.args[0] if err.args else None
            if reason == 'return_resume_send_failed' and isinstance(error, dict) and error.get('code') == -10003:
                detail = 'action_locked code=-10003'
        if reason != 'resume_not_observed':
            _LOGGER.warning('Garage app_resume %s (%s), checking status without retry', reason, detail)
        return await self._recheck_resume(dispatch, reason)

    async def _recheck_resume(self, dispatch, reason: str) -> ResumeConfirmation:
        """Only observe this dispatch. Never renew the consumed pause permission."""
        controller = self.controller
        deadline = controller.clock() + controller.PAUSE_CONFIRM_TIMEOUT_SECONDS
        for _ in range(controller.PAUSE_CONFIRM_MAX_READS):
            controller.refresh()
            await controller.check_return_watch(self._pause_return_robot)
            if (self._closed or dispatch is None or controller._return_dispatch is not dispatch
                    or controller._pause_epoch != controller._command_epoch or not controller.return_in_progress):
                raise GarageControlError('return_context_lost')
            self._check_return_binding()
            remaining = deadline - controller.clock()
            if remaining <= 0:
                break
            try:
                direct = await self._read_return_status(resume_deadline=deadline)
            except TimeoutError as err:
                raise GarageControlError('return_status_unavailable') from err
            finally:
                controller.refresh()
                await controller.check_return_watch(self._pause_return_robot)
            self._check_return_binding()
            if controller._return_dispatch is not dispatch or not controller.return_in_progress:
                raise GarageControlError('return_context_lost')
            remaining = deadline - controller.clock()
            if remaining <= 0:
                break
            if direct is not None and (controller.is_returning() or controller.arrived_after_resume(dispatch, direct)):
                # _finish_return still checks the post-command sample before accepting it.
                return direct
            if controller.robot_state() != 'paused':
                raise GarageControlError('return_robot_moved')
            await controller.sleep(min(controller.PAUSE_CONFIRM_POLL_SECONDS, remaining))
        raise GarageControlError(reason)

    async def _handle_return(self) -> bool:
        async with self._passage_lock:
            return await self._handle_return_locked()

    async def _handle_return_locked(self) -> bool:
        """Pause, open, resume while the robot is driving home."""
        self.controller.refresh()
        if not self.controller.is_returning():
            return False

        try:
            await self.controller.update_returning(pause=self._pause_automatic_return, resume=self._resume_robot)
        except GarageControlError as err:
            # A hold can happen after dispatch. Report the failure without
            # claiming that the command was withheld or the robot has stopped.
            _LOGGER.warning(
                'Garage held on return for %s: %s (waiting for a human)', self.coordinator.duid, err.reason)
            self.notify(err.reason)
        self.publish()
        return True

    # -- command entry -------------------------------------------------------

    async def async_send(self, command: Any, send: Callable, *, _stage_owner: object | None = None,
                         prepare: Callable | None = None) -> Any:
        name = command_name(command)
        if name in _DIRECT_COMMANDS:
            if name in ('app_stop', 'app_pause'):
                if self._exit.supervised:
                    self._exit.revoke()
                self._shadow('revoke')
                self._shadow('end', reason='cancelled')
                self.controller.cancel_return()
            return await send()
        if name == 'app_charge':
            if self._exit.supervised or self._exit.frozen:
                self.notify('exit_verification_locked')
                raise GarageControlError('exit_verification_locked')
            return await self._request_manual_return(send)
        epoch = self.controller._command_epoch
        loss = self._new_clean_loss() if name in _CONTROLLED_EXIT_COMMANDS and _stage_owner is None else None
        async with self._passage_lock:
            try:
                self._require_command_epoch(epoch)
                self.controller.refresh()
                if self._manual_return_blocks_commands():
                    raise GarageControlError('return_continue_required')
                self._recheck_dock_close(loss)
                if (name in _RESUME_COMMANDS and self.controller.robot_state() == 'paused'
                        and not self.controller._pause_owned):
                    self.controller.hold_at_door('return_context_lost')
                    raise GarageControlError('return_context_lost')
                if self.controller.held_at_door:
                    if name != 'app_resume':
                        raise GarageControlError('return_continue_required')
                    await self.controller.continue_return(resume=self._resume_robot)
                    return None
                return await self._async_send_locked(command, send, prepare=prepare)
            except GarageControlError as err:
                self.notify(err.reason)
                raise
            finally:
                self.publish()

    def _new_clean_loss(self):
        """A request queued before the interruption cannot claim a later recovery."""
        if self._passage_lock.locked() or self.controller._closing:
            return None
        return self.controller.dock_close_loss

    def _recheck_dock_close(self, loss) -> None:
        """Only a new clean can consume the same completed dock-close failure."""
        controller = self.controller
        if loss is None or loss is not controller.dock_close_loss:
            return
        floor, binding, interrupted, reported_fault = loss
        robot = controller.robot
        sample = self.coordinator.garage_status_sample or {}
        if (not controller.held_at_door or not controller.close_interrupted
                or controller.last_error != reported_fault or controller.phase != 'blocked'
                or controller._closing or controller.task_in_progress
                or (controller.return_in_progress and not controller.return_completed)
                or self._manual_return_blocks_commands()
                or (self._sequence_task is not None and not self._sequence_task.done())
                or not self._uses_parked_center or binding != controller.binding):
            raise GarageControlError('return_continue_required')
        if (robot.task_active is not False or robot.in_cleaning != 0 or robot.in_returning != 0
                or not self._idle_sdk_matches() or type(sample.get('map_flag')) is not int
                or sample['map_flag'] != floor or robot.map_flag != floor
                or not self._dock_settled(robot) or self._dock_polls.first_end <= interrupted):
            raise GarageControlError('dock_clearance_unverified')
        if (controller.state.open.source != 'contact' or controller.state.close.source != 'contact'
                or binding.get('open_contact') == binding.get('close_contact')
                or controller.door_blocked_reason() or controller._cover_moving or not controller._cover_closed
                or controller.state.open_confirmed is not False or not controller.closed_confirmed()):
            raise GarageControlError(controller.door_blocked_reason() or 'close_not_confirmed')
        controller.require_docked_clearance(use_saved_sweep=True)
        controller.dock_close_loss = None
        controller.close_interrupted = controller.held_at_door = False
        controller.phase, controller.last_error = 'idle', None
        self.notify(None)
        _LOGGER.info('New clean verified charging and closed contacts after interrupted dock close')

    async def _async_send_locked(self, command: Any, send: Callable, *, prepare: Callable | None = None) -> Any:
        """Run one cleaning sequence: open, release the robot, wait, close.

        This is the whole ordered process, not a wrapper around a command:

        1. open the door and confirm it is open, so the robot has a way out;
        2. send the clean command, which releases the robot;
        3. wait for the robot to come home, reopening the door for any mid-task
           recharge visit the robot makes on its own;
        4. close the door behind it and finish.

        Step 1 must precede step 2. Waiting to observe the robot moving would be too
        late: by then it has left the dock, and a pause mid-manoeuvre strands it in the
        cabinet opening.

        Steps 3 and 4 are what give the door its beginning and end. Without them the
        only remaining close rule would be a background poll of the door's position,
        which is what closed a hand-opened door seconds after the household opened it.
        """
        name = command_name(command)
        if name not in _NEW_TASK_COMMANDS | _RESUME_COMMANDS | _DIRECT_COMMANDS:
            raise GarageControlError('unsupported_guarded_command')
        if name in _DIRECT_COMMANDS:
            return await send()
        if self._closed:
            raise GarageControlError('control_unloaded')

        return await self._dispatch_clean_locked(name, send, prepare=prepare)

    def _require_open_dispatch(self, epoch: int, *, goto: bool = False, resuming: bool = False) -> None:
        """Recheck actual endpoints and current ownership immediately before movement."""
        controller = self.controller
        controller.refresh()
        self._require_command_epoch(epoch)
        if controller.held_at_door or self._manual_return_blocks_commands():
            raise GarageControlError('return_continue_required')
        reason = controller.door_blocked_reason()
        if reason or not controller.open_confirmed():
            raise GarageControlError(reason or 'open_not_confirmed')
        if not controller.robot.fresh or controller.robot_state() in ('unknown', 'unavailable'):
            raise GarageControlError('position_unverifiable')
        if not resuming and controller.task_running():
            raise GarageControlError('garage_task_active')
        if goto or controller.robot_docked():
            controller.require_docked_clearance(use_saved_sweep=goto and self._cabinet_configured)
        elif controller.robot.docked:
            raise GarageControlError('position_unverifiable')

    async def _dispatch_clean_locked(self, name: str, send: Callable, *, prepare: Callable | None = None) -> Any:
        """Send a single command and assign one monitor, including server-side routines."""
        controller = self.controller
        epoch = controller._command_epoch
        monitoring = self._sequence_task is not None and not self._sequence_task.done()
        resuming = name in _RESUME_COMMANDS
        if controller.held_at_door or self._manual_return_blocks_commands():
            raise GarageControlError('return_continue_required')
        if not resuming and (monitoring or controller.task_running()):
            raise GarageControlError('garage_task_active')
        previous_owner = controller.task_in_progress
        controlled = self._should_controlled_exit(name)
        short = name in _CONTROLLED_EXIT_COMMANDS and self._uses_short_exit
        self._exit.begin(controlled)
        self._dispatching_clean = True
        try:
            if short:
                # Select by installation, not by current location. A second request
                # after a failed departure must not fall through to an idle clean.
                self.short_exit_status_only = True
                await self._run_short_exit(epoch, prepare=prepare)
            elif name in _CONTROLLED_EXIT_COMMANDS and self._should_controlled_exit(name):
                self._shadow('begin')
                await self._run_controlled_exit()
            elif not controller.open_confirmed():
                await controller.open_door()
            if self._exit.active and not controlled:
                self._require_open_dispatch(epoch, resuming=resuming)
                if controller.robot_docked():
                    await self._read_exit_frame(epoch)
                else:
                    _, position = await self._read_exit_frame(epoch, departure=False)
                    if not controller.robot_outside() or not self._outside_fixed(self._exit.require(), position):
                        raise GarageControlError('position_unverifiable')
            if not short and prepare is not None:
                await prepare(lambda: self._require_open_dispatch(epoch))
            # The door may have moved during an RPC or the trip to the waypoint.
            # Do not reopen it on a lost endpoint and then blindly continue.
            if not short:
                self.publish()
                self._require_open_dispatch(epoch, resuming=resuming)
            dispatch = (controller.robot.sample_id, self.utc())
            if not resuming:
                self._shadow('clean')
            try:
                self.require_current_binding()
                result = await send()
            except (Exception, asyncio.CancelledError):
                self.notify('clean_command_failed')
                raise
            self._require_command_epoch(epoch)
        except BaseException as err:
            self._exit.end(False)
            # A failed or cancelled dispatch does not own a later close.
            if not resuming:
                self._shadow('end', reason=getattr(err, 'reason', None) or 'dispatch_failed')
            controller.task_in_progress = previous_owner
            self._dispatching_clean = False
            if self._safety.enabled and not self._closed:
                controller.refresh()
                self._safety.observe()
            raise
        finally:
            self._dispatching_clean = False
            if short:
                self.short_exit_status_only = False
        controller.task_in_progress = True
        if not monitoring:
            self._sequence_task = asyncio.create_task(
                self._finish_sequence(clean_epoch=epoch, dispatch=dispatch))
            self._start_command = name
            # All start paths, including blocking stages, transfer ownership here.
            cancel_clean_watch(self.hass, self.coordinator)
        return result

    def monitors_clean_start(self, command: str) -> bool:
        """A binding or manual-return monitor alone never covers a start."""
        task = self._sequence_task
        return (not self._closed and self.binding.get("enabled") is True
                and self._start_command == command and task is not None
                and not task.done() and not task.cancelling())

    def require_current_binding(self) -> None:
        """Revoke stale wiring even before HA's options listener has run."""
        if self._closed:
            raise GarageControlError('control_unloaded')
        if self._installed_binding is not None:
            bindings = self.entry.options.get('garage_bindings')
            if not isinstance(bindings, Mapping) or bindings.get(self.coordinator.duid) != self._installed_binding:
                raise GarageControlError('garage_reload_blocked')
            if self._safety.issue == 'garage_status_unavailable':
                raise GarageControlError(self._safety.issue)

    def _require_command_epoch(self, epoch: int) -> None:
        self.require_current_binding()
        if epoch != self.controller._command_epoch:
            raise GarageControlError('return_context_lost')
        self._exit.check()

    def _manual_return_blocks_commands(self) -> bool:
        """Keep the passage reserved through final close, including after docking."""
        return (self._manual_return_pending or self._manual_return_epoch is not None
                or self.controller.manual_return_waiting())

    def _idle_sdk_matches(self, *, allow_missing_floor: bool = False) -> bool:
        """A mutable SDK update can veto a frozen observation, never confirm one."""
        status = self.coordinator.properties_api.status
        state = getattr(status, 'state', None)
        state = getattr(state, 'name', state)
        floor = getattr(status, 'current_map', None)
        # The idle push may precede the first immutable status response.
        entering_idle = (self.controller._idle_return_reads == 0
                         and self.controller.robot_state() == 'charger_disconnected' and state == 'idle')
        return (
            (type(floor) is int or (allow_missing_floor and floor is None))
            and floor == self.controller.robot.map_flag
            and (entering_idle or state == self.controller.robot_state())
            and getattr(status, 'in_cleaning', None) == 0
            and getattr(status, 'in_returning', None) == 0
        )

    def _idle_return_floor(self) -> int | None:
        """Capture eligibility before cancelling the old sequence or awaiting the lock."""
        controller = self.controller
        if (self._passage_lock.locked() or self._manual_return_epoch is not None
                or (self._sequence_task is not None and not self._sequence_task.done())
                or not controller.idle_return_ready() or not self._idle_sdk_matches()):
            return None
        sample = self.coordinator.garage_status_sample or {}
        floor = sample.get('map_flag')
        if (type(floor) is int and controller.robot.map_flag == floor
                and controller._sample_after(None, self.utc() - self._observation_max_age())):
            return floor
        return None

    async def _request_manual_return(self, send: Callable) -> Any:
        """Revoke old actions immediately, then take the shared action lock."""
        controller = self.controller
        protection = controller._protecting_return
        # Only a fresh press after close protection finished may take over.
        recovering = controller.close_interrupted
        if (self._manual_return_pending or self._safety.busy
                or (recovering and (controller._closing or not controller.held_at_door))
                or (protection is not None and not protection.done())):
            raise GarageControlError('return_continue_required')
        controller.refresh()
        if controller.robot_docked() and (not self._passage_lock.locked() or controller.task_running()):
            _LOGGER.info('Manual return skipped: robot is already docked')
            return None
        idle_floor = self._idle_return_floor()
        self._manual_return_pending = True
        self._shadow('revoke')
        self._shadow('end', reason='manual_return')
        sequence = self._sequence_task
        controller.cancel_return()
        epoch = controller._command_epoch
        try:
            async with self._passage_lock:
                self._require_command_epoch(epoch)
                controller.refresh()
                if controller.close_interrupted and not recovering:
                    raise GarageControlError('return_continue_required')
                if controller.robot_docked():
                    _LOGGER.info('Manual return skipped: robot is already docked')
                    return None
                if sequence is not None:
                    sequence.cancel()
                    self._sequence_task = None
                if idle_floor is not None and controller.robot.map_flag == idle_floor:
                    controller._idle_return_reads = 0
                response = await self._send_charge(send, epoch)
                if epoch == controller._command_epoch:
                    controller.close_interrupted = False
                    controller.task_in_progress = True
                    controller.held_at_door = False
                    controller.last_error = None
                    controller.phase = 'resuming_return'
                    self._safety.manual_return_accepted()
                    self.notify(None)
                    self._manual_return_epoch = epoch
                    self._start_command = None
                    self._sequence_task = asyncio.create_task(self._finish_sequence(manual_return_epoch=epoch))
                return response
        except (Exception, asyncio.CancelledError) as err:
            reason = getattr(err, 'reason', None) or 'return_command_failed'
            controller.hold_at_door(reason)
            self._manual_return_pending = False
            self.notify(reason)
            if isinstance(err, asyncio.CancelledError):
                raise
            raise GarageControlError(reason) from err
        finally:
            controller._idle_return_reads = None
            self._manual_return_pending = False
            self.publish()

    def _check_return_binding(self):
        if self.controller._idle_return_reads is not None and not self._idle_sdk_matches():
            raise GarageControlError('return_context_lost')
        if self._closed or not self._exit.matches():
            raise GarageControlError('geometry_confirmation_changed')
        self._exit.check()

    def _return_door_open(self) -> bool | None:
        """Return the physical endpoint, or None while it is still unconfirmed."""
        controller = self.controller
        controller.refresh()
        cover = self.hass.states.get(self.binding.get('cover_entity_id', ''))
        cover_state = getattr(cover, 'state', None)
        if cover_state == 'closing':
            # General passage treats an external close as unavailable. The manual
            # request can wait for it to settle without granting passage.
            return None
        reason = controller.door_blocked_reason()
        if reason is not None:
            raise GarageControlError(reason)
        if cover_state == 'opening':
            return None
        if controller.open_confirmed():
            return True
        if controller.closed_confirmed() or controller.timed_return:
            return False
        return None

    async def _wait_for_return_endpoint(
        self, *, recheck: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        controller = self.controller
        deadline = self.clock() + float(self.binding.get('operation_timeout_seconds', 90))
        while True:
            controller.refresh()
            if (self._closed or not controller._pause_owned
                    or controller._pause_epoch != controller._command_epoch):
                raise GarageControlError(controller._pause_loss_reason)
            endpoint = self._return_door_open()
            if endpoint is not None:
                if recheck is not None:
                    await recheck()
                elif not controller.passage_context_valid():
                    await self._read_return_status()
                if not controller.passage_context_valid():
                    raise GarageControlError(controller._pause_loss_reason)
                # The door can start moving while the active status query runs.
                endpoint = self._return_door_open()
                if self.clock() >= deadline:
                    raise GarageControlError('open_not_confirmed')
                if endpoint is not None:
                    return endpoint
            if self.clock() >= deadline:
                raise GarageControlError('open_not_confirmed')
            await asyncio.sleep(0.2)

    async def _send_charge(self, send: Callable, epoch: int) -> Any:
        controller = self.controller
        await controller.pause_for_passage(self._pause_return_robot)
        if controller._idle_return_reads is not None:
            await controller.reconfirm_idle_return()
            controller._idle_return_reads = None
        else:
            await controller.open_return_passage()
        self._require_command_epoch(epoch)
        controller.begin_manual_return()
        response = await send()
        controller.refresh()
        await controller.check_return_watch(self._pause_return_robot)
        return response

    #: How long a clean gets to prove it started before the sequence gives up on it.
    #: Long enough for a command to reach the robot and for the robot to leave its dock;
    #: short enough that a stale sequence cannot survive into the next hour.
    START_CONFIRMATION_SECONDS = 180

    async def _finish_sequence(
        self, *, manual_return_epoch: int | None = None, clean_epoch: int | None = None,
        dispatch: tuple[Any, float] | None = None,
    ) -> bool | None:
        """Follow an accepted clean or manual return through its final close.

        A manual return skips clean-start observation and only checks the
        conditions for the final close. The dispatch sample gates its docking proof.

        It first waits for proof that the clean actually began. A command can be accepted
        and still never move the robot -- a dropped cloud call, a robot that was busy, a
        segment list the device rejected. Without that proof the sequence would find a
        docked robot with no task, call it "finished", and close a door nobody asked it
        to close. That is the one way this code could move a door uninvited, so it does
        not proceed until the robot has been seen working.
        """
        timeout = float(self.binding.get('sequence_timeout_minutes', 480)) * 60
        deadline = self.clock() + max(1.0, timeout)
        manual_only = manual_return_epoch is not None
        epoch = manual_return_epoch if manual_only else clean_epoch
        try:
            if not manual_only and not await self._await_clean_started(dispatch, epoch):
                self._shadow('end', reason='clean_command_not_started' if epoch == self.controller._command_epoch
                             else 'cancelled')
                return
            if not manual_only:
                self._shadow('working')
            while True:
                if self._closed or (manual_only and self.controller.held_at_door):
                    return
                async with self._passage_lock:
                    if epoch is not None and epoch != self.controller._command_epoch:
                        return
                    if not self._manual_return_pending and await self._sequence_step(manual_only):
                        c = self.controller
                        success = (not c.last_error and not c.held_at_door and not self._safety.issue
                                   and c.robot_docked() and not c.task_running()
                                   and (c.closed_confirmed() or not c.automatic_close()))
                        self._exit.end(success)
                        return success
                    # A failed return can leave this monitor alive indefinitely.
                    # Retire it after manual docking, without releasing the hold.
                    c = self.controller
                    if c.held_at_door and c.robot_docked() and not c.task_running():
                        return False
                if self.clock() >= deadline:
                    _LOGGER.warning(
                        'Garage sequence for %s did not finish within %.0f minutes; '
                        'leaving the door as it is', self.coordinator.duid, timeout / 60)
                    self.notify(self.controller.last_error or 'sequence_timeout')
                    return
                await self._sequence_sleep(1.0)
        except asyncio.CancelledError:
            if self.controller.close_interrupted:
                self.notify(self.controller.last_error)
            raise
        except GarageControlError as err:
            _LOGGER.info('Garage sequence for %s stopped: %s', self.coordinator.duid, err.reason)
            # A sequence that dies must say so. Measured 2026-11-12: the return
            # pause was confirmed, the door would not open, the robot was left
            # paused in front of a closed door, and the only record anywhere was
            # this log line -- no event, so `garage_problem` stayed "off" and the
            # household found the robot by accident 81 minutes later.
            #
            # The blueprint's own completion notice could not help either: it
            # waits for the task to end, and the task never ended because the
            # robot was still paused.
            self.notify(err.reason)
            self.publish()
        except Exception:  # noqa: BLE001 - one bad sequence must not escape silently
            _LOGGER.exception('Garage sequence for %s failed', self.coordinator.duid)
            self.notify('sequence_failed')
            self.publish()
        finally:
            if manual_only and self._manual_return_epoch == manual_return_epoch:
                self._manual_return_epoch = None
            if self._sequence_task is asyncio.current_task():
                self._start_command = None
                self._exit.end(False)
                self._shadow('end', reason=self.controller.last_error or 'no_departure_close')
                self.controller.task_in_progress = False
                if self._safety.enabled and not self._closed:
                    self._sequence_task = None
                    self.controller.refresh()
                    self._safety.observe()
            self.publish()

    async def _sequence_step(self, manual_only: bool) -> bool:
        controller = self.controller
        epoch = controller._command_epoch
        controller.refresh()
        self._safety.observe()
        await controller.check_return_watch(self._pause_return_robot)
        if controller.robot_docked() or controller.is_returning():
            self._shadow('end', reason='returned_before_close')
        if manual_only:
            if controller.task_running():
                return False
        elif (not await self._handle_return_locked() and not self._manual_return_pending
              and epoch == controller._command_epoch):
            self._shadow('check')
            await controller.update_after_departure(pause=self._pause_robot)
            if controller.held_at_door or controller.phase == 'blocked':
                self._shadow('end', reason=controller.last_error or 'blocked')
            elif controller.phase == 'closed_outside':
                self._shadow('end', reason='closed_outside')
            elif controller.binding.get('task_door_mode') == 'hold_open':
                self._shadow('end', reason='hold_open')
            if controller.held_at_door or controller.phase == 'blocked':
                self.notify(controller.last_error)
        self._publish_observed()
        if self._manual_return_pending or epoch != controller._command_epoch:
            return False
        # A brief charge before bin emptying or mop service can look like the end of a clean.
        finished = await controller.sequence_finished(
            wait_for_dock=lambda: self._waiting_for_dock(after_clean=not manual_only))
        if finished or not controller.robot_docked() or controller.task_running():
            self._dock_wait_started = None
        if finished:
            if controller.dock_close_loss is not None:
                # The next request must rely on a new settling window and matching map.
                self._dock_polls = None
            self.notify(controller.last_error)
        return finished

    def _waiting_for_dock(self, *, after_clean: bool) -> bool:
        """Share a single deadline across observation and the last pre-dispatch check."""
        controller = self.controller
        if (self._uses_parked_center and controller.task_in_progress and controller.robot_docked()
                and not controller.task_running() and not controller.closed_confirmed()
                and not controller.held_at_door and not controller.door_blocked_reason()):
            now = self.clock()
            if (self._dock_wait_started is not None
                    and now - self._dock_wait_started >= self.binding['operation_timeout_seconds']):
                raise GarageControlError('dock_clearance_unverified')
            minimum = _POST_CLEAN_CHARGE_SECONDS if after_clean else 0
            if (self._dock_settled(controller.robot, minimum_seconds=minimum)
                    and self._current_dock_frame() is not None):
                return False
            if self._dock_wait_started is None:
                self._dock_wait_started = now
            return True
        return False

    async def _await_clean_started(
        self, dispatch: tuple[Any, float] | None = None, epoch: int | None = None,
    ) -> bool:
        """Wait until the robot is actually working, or give up on this clean.

        Returns whether the clean is confirmed running. False means it never started, so
        the caller must not treat anything that follows as part of a task -- in
        particular it must not close the door on the strength of it.

        "Working" means an active task while away from the dock. Both halves are needed: a
        docked robot mid-task is recharging and will come back out, while a robot away
        from its dock with no task is returning from something else and is not this clean.
        """
        deadline = self.clock() + self.START_CONFIRMATION_SECONDS
        while True:
            if self._closed or (epoch is not None and epoch != self.controller._command_epoch):
                return False
            self.controller.refresh()
            if (self.controller.task_running() and not self.controller.robot_docked()
                    and (not self._exit.supervised or self.controller.robot_state() in ACTIVE_CLEANING_STATES)
                    and (dispatch is None or self.controller._sample_after(*dispatch))):
                return True
            if (self._exit.supervised and dispatch is not None and self.controller.is_returning()
                    and self.controller._sample_after(*dispatch)):
                await self.controller.pause_and_hold(
                    self._pause_return_robot, 'clean_command_not_started', self.controller._command_epoch)
                self.notify(self.controller.last_error)
                return False
            if self.clock() >= deadline:
                _LOGGER.warning(
                    'Garage sequence for %s: the clean never started within %d s; '
                    'leaving the door as it is', self.coordinator.duid,
                    self.START_CONFIRMATION_SECONDS)
                self.controller.task_in_progress = False
                self.notify('clean_command_not_started')
                return False
            await self._sequence_sleep(1.0)

    def _exit_geometry(self) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]] | None:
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

    def _controlled_exit_distance(self) -> int | None:
        """Return the configured distance to drive past the zone edge."""
        value = self.binding.get('controlled_exit_distance_mm')
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
            return int(value)
        return None

    def _controlled_exit_settings(self) -> dict[str, Any]:
        if self._exit.active:
            result = self._exit.require()
            x, y = result.plan.candidate
            return {'x': x, 'y': y, 'revision': result.revision,
                    'timeout': float(self.binding['controlled_exit_timeout_seconds'])}
        return self._legacy_exit_settings()

    def _legacy_exit_settings(self) -> dict[str, Any]:
        """Resolve the waypoint from direction and distance.

        Raises when it cannot be resolved: driving to an invented point is worse
        than not driving at all, and a clean must not start with the door shut
        because the exit silently did nothing.
        """
        distance = self._controlled_exit_distance()
        if self._cabinet_configured:
            from .exit_sweep import project_exit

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
    def _uses_short_exit(self) -> bool:
        """Only this model and the ordinary reviewed cabinet have this departure."""
        product = getattr(getattr(self.coordinator, '_device', None), 'product', None)
        return (self.binding.get('controlled_exit_enabled') is True and self._uses_parked_center
                and getattr(product, 'model', None) == 'roborock.vacuum.a143')

    @property
    def observing_short_exit(self) -> bool:
        """Limit remote-mode status parsing to the single RC attempt."""
        return self._short_exit is not None

    def observe_status_failure(self) -> None:
        """A cached success must not bridge a failed poll, even before a request."""
        self._safety.unavailable()
        if self._short_exit is not None:
            self._short_exit.reject_status('read_failed', self.robot_observation(), self._observation_max_age())
        if self._fixed_opening is not None:
            self._exit_dock_fault = 'dock_status_unverified'
        if (self.controller.held_at_door or self._fixed_opening is not None
                or (self._uses_short_exit and self.controller.closed_confirmed())):
            self._dock_polls = None

    def _watch_short_exit_door(self, event: Any = None) -> None:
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

    def _short_exit_closed(self) -> bool:
        c = self.controller
        return (c.closed_confirmed() and c.state.open_confirmed is False
                and c.state.open.source == c.state.close.source == 'contact'
                and self.binding.get('open_contact') != self.binding.get('close_contact')
                and not c._closing and not c._cover_moving and not c.door_blocked_reason())

    def _short_exit_open(self) -> bool:
        c = self.controller
        return (c.state.open.source == c.state.close.source == 'contact'
                and self.binding.get('open_contact') != self.binding.get('close_contact')
                and c.state.closed_confirmed is False and c.open_confirmed()
                and c.return_open() and not c._closing)

    def _short_exit_status_issue(self, floor: int, *, cached: bool = False) -> str | None:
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

    def _require_short_exit(self, epoch: int, floor: int, *, opening: bool = False) -> None:
        c = self.controller
        c.refresh()
        self._require_command_epoch(epoch)
        if (c.held_at_door or self._manual_return_blocks_commands() or c.close_interrupted
                or (c.return_in_progress and not c.return_completed)):
            raise GarageControlError('return_continue_required')
        if not self._uses_short_exit or not self._exit.matches():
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

    def _same_charge_window(self, opening: _FixedOpening) -> bool:
        c, polls = self.controller, self._dock_polls
        start = c.robot.sample_started_utc
        return bool(polls and polls.first_end == opening.first_end and polls.floor == opening.floor
                    and polls.last_end == c.robot.sample_utc and start is not None
                    and self.utc() - self._observation_max_age() <= start <= polls.last_end
                    and c.robot_docked() and not c.task_running()
                    and self._short_exit_status_issue(opening.floor) is None and self._idle_sdk_matches())

    def _fixed_open_ready(self) -> bool:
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

    def _confirm_fixed_opening(self) -> None:
        """Consume this attempt at the controller's final check, before the door moves."""
        if not self._fixed_open_ready():
            raise GarageControlError('dock_status_unverified')
        self._waiting_before_open = False

    async def _open_fixed_dock(self, epoch: int, floor: int, revision: str) -> None:
        if self._dock_polls is None:
            raise GarageControlError('dock_status_unverified')
        timeout = min(self.binding['operation_timeout_seconds'],
                      self.binding['dock_settle_seconds'] + 2 * self._observation_max_age())
        self._fixed_opening = _FixedOpening(epoch, floor, revision, self._dock_polls.first_end, self.clock() + timeout)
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

    async def _run_short_exit(self, epoch: int, *, prepare: Callable | None = None) -> None:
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
            trip = self._short_exit = _ShortExit(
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
            if epoch == c._command_epoch:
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

    def _should_controlled_exit(self, name: str) -> bool:
        """Whether this clean should be preceded by a straight run out.

        Only a brand-new clean: an active robot is already outside, and a resume
        belongs to a task whose door handling has finished.
        """
        if not self.binding.get('controlled_exit_enabled'):
            return False
        if name not in _CONTROLLED_EXIT_COMMANDS:
            return False
        if self.controller.task_running():
            return False
        if not self.controller.robot_docked():
            return False
        return True

    async def _read_exit_frame(self, epoch, *, before=None, departure=True):
        """Issue a separate native request, bounded from request start, never reuse a poll."""
        from roborock.roborock_typing import RoborockCommand
        from .door_sweep_map_reference import read_departure_positions

        self._require_command_epoch(epoch)
        permit = self._exit.require()
        started = self.clock()
        try:
            trait = self.coordinator.properties_api.map_content
            async with asyncio.timeout(min(self.PASSAGE_MAP_TIMEOUT_SECONDS, permit.evidence.max_age_s)):
                async with map_slot(self.coordinator, independent=True):
                    self._require_command_epoch(epoch)
                    previous = position_content(self.coordinator).raw_api_response
                    raw = await trait.rpc_channel.send_command(RoborockCommand.GET_MAP_V1)
            self._require_command_epoch(epoch)
            self._exit.accept_frame(raw, previous)
            result = self._exit.require(raw)
            position, _ = read_departure_positions(raw)
            if (raw == before or result.revision != permit.revision
                    or not 0 <= self.clock() - started <= permit.evidence.max_age_s):
                raise GarageControlError('position_unverifiable')
            point = self.fixed_review['reference']['parked_position']
            if departure and before is None and math.dist(position, (point['x'], point['y'])) > permit.evidence.bounds.dock_mm:
                raise GarageControlError('dock_clearance_unverified')
            return raw, position
        except GarageControlError:
            raise
        except TimeoutError as err:
            raise GarageControlError('position_timeout') from err
        except Exception as err:
            raise GarageControlError('position_unverifiable') from err

    async def _settle_exit(self, epoch, sent, initial, before, timeout):
        """Require travel, then two distinct idle polls, then a new position."""
        from .exit_sweep import assess_arrival

        controller = self.controller
        deadline = self.clock() + timeout
        previous, driving, settled = initial, False, 0
        while self.clock() < deadline:
            self._require_command_epoch(epoch)
            controller.refresh()
            robot = controller.robot
            if (not robot.fresh or not robot.position_trusted or not controller.open_confirmed()
                    or controller.door_blocked_reason() or controller.held_at_door):
                raise GarageControlError('position_unverifiable')
            if controller._sample_after(previous, sent):
                previous = robot.sample_id
                sent = robot.sample_utc
                if controller.robot_state() == 'going_to_target':
                    driving, settled = True, 0
                elif controller.trip_finished() and robot.task_active is False:
                    if driving:
                        settled += 1
                else:
                    raise GarageControlError('controlled_exit_failed')
                if settled >= self.CONTROLLED_EXIT_SETTLE_SAMPLES:
                    _, position = await self._read_exit_frame(epoch, before=before)
                    controller.refresh()
                    result = self._exit.require()
                    if (self.clock() >= deadline or not controller.trip_finished()
                            or not controller.robot.fresh or not controller.robot.position_trusted
                            or controller.robot.task_active is not False):
                        raise GarageControlError('position_unverifiable')
                    arrival = assess_arrival(result.plan, position)
                    if arrival.verdict != 'pass':
                        raise GarageControlError(arrival.reason or 'controlled_exit_failed')
                    self.exit_arrival_offset_mm = math.dist(position, result.plan.candidate)
                    return
            await self._exit_sleep(0.2)
        raise GarageControlError('controlled_exit_failed')

    async def _wait_for_exit_dock_map(self, epoch: int, *, before_open: bool = False) -> None:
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
            if reason or not endpoint or controller._cover_moving:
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

    async def _prepare_controlled_exit(self, epoch: int) -> dict[str, Any]:
        """Scope accelerated map collection to opening and the final pre-GOTO check."""
        controller = self.controller
        controller.refresh()
        if self._uses_parked_center:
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
            self._shadow('target', target=(settings['x'], settings['y']))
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

    async def _run_controlled_exit(self) -> None:
        """Drive straight out of the cabinet, keeping the door open for the clean.

        The door stays open after arrival so the subsequent clean command can
        still return to the dock immediately (for example, to detach or wash the
        mop) without hitting a closed door. Closing behind the robot belongs to
        ``update_after_departure`` once active cleaning has moved well clear.

        Failure is terminal for this attempt: a clean must not start inside the
        cabinet with the door shut, and an unconfirmed trip leaves the door open
        and reports the failure.
        """
        epoch = self.controller._command_epoch
        try:
            settings = await self._prepare_controlled_exit(epoch)
            target = (settings['x'], settings['y'])
            if self._controlled_exit_settings() != settings:
                raise GarageControlError('invalid_controlled_exit_target')
            if self._exit.active:
                before, _ = await self._read_exit_frame(epoch)
                self._require_open_dispatch(epoch, goto=True)
                if self._controlled_exit_settings() != settings:
                    raise GarageControlError('invalid_controlled_exit_target')
                sent, initial = self.utc(), self.controller.robot.sample_id
            self._shadow('goto')
            dispatched = self.utc() if 'revision' in settings and not self._exit.active else None
            await self.async_control_command('app_goto_target', list(target))
            if self._exit.active:
                await self._settle_exit(epoch, sent, initial, before, settings['timeout'])
            else:
                await self._await_controlled_exit_arrival(
                    target, settings['timeout'], epoch, dispatched=dispatched, settings=settings)
        except BaseException as err:  # noqa: BLE001 - every exit path must settle
            if epoch == self.controller._command_epoch:
                self._record_controlled_exit_failure(err)
            raise
        self._require_command_epoch(epoch)
        self.controller.phase = 'outside'
        self.publish()

    #: Distinct status samples that must agree before the robot is considered settled.
    #:
    #: Counted by sample identity, not by loop iteration and not by elapsed time.
    #: ``refresh()`` re-reads the last *cached* sample, and this loop wakes several
    #: times per poll, so an iteration counter would count one reading several
    #: times. A wall-clock settle has the same hole whenever the loop runs faster
    #: than the poll -- which it does. Two *different* polls is the claim worth
    #: making: the robot said "arrived" twice.
    CONTROLLED_EXIT_SETTLE_SAMPLES = 2

    async def _await_controlled_exit_arrival(
        self, target: tuple[float, float], timeout: float, epoch: int,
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
                if len(agreeing) == 1:
                    self._shadow('settling')
                if len(agreeing) >= self.CONTROLLED_EXIT_SETTLE_SAMPLES:
                    self._shadow('settled')
                    self._report_arrival_offset(target)
                    return
            else:
                agreeing.clear()
            if self.clock() >= deadline:
                raise GarageControlError('controlled_exit_failed')
            await asyncio.sleep(0.2)

    def _report_arrival_offset(self, target: tuple[float, float]) -> None:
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

    def _record_controlled_exit_failure(self, err: BaseException) -> None:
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
        if (reason in _DOCK_POSITION_ISSUES and self._uses_parked_center
                and self.controller.phase == 'idle' and self.controller.closed_confirmed()):
            self._dock_issue = reason
        self.notify(reason)
        self.publish()


    # -- explicit entries ----------------------------------------------------

    async def async_request_open(self) -> None:
        epoch = self.controller._command_epoch
        async with self._passage_lock:
            previous_owner = self.controller.task_in_progress
            try:
                self._require_command_epoch(epoch)
                self.controller.refresh()
                if self._manual_return_blocks_commands():
                    raise GarageControlError('return_continue_required')
                await self.controller.open_door()
                self._require_command_epoch(epoch)
            except GarageControlError as err:
                self.notify(err.reason)
                raise
            finally:
                # Opening for a household request must not start a cleaning session.
                self.controller.task_in_progress = previous_owner
                if not previous_owner and not self.controller.last_error:
                    self._sync_phase_with_door()
                self.publish()

    async def async_request_close(self) -> None:
        controller = self.controller
        epoch = controller._command_epoch
        async with self._passage_lock:
            self._requesting_close = True
            try:
                self._require_command_epoch(epoch)
                controller.refresh()
                if (self._manual_return_blocks_commands() or controller.held_at_door
                        or controller.is_on_the_way_back()):
                    raise GarageControlError('return_continue_required')
                if self._sequence_task is not None and not self._sequence_task.done():
                    raise GarageControlError('garage_task_active')
                if (not controller.robot_docked() and controller.robot.fresh
                        and controller.robot.position_trusted and controller.robot.outside_danger_zone is False):
                    raise GarageControlError('robot_in_the_way')
                await controller.close_door()
                self.notify(None)
            except asyncio.CancelledError:
                if controller.close_interrupted:
                    self.notify(controller.last_error)
                raise
            except GarageControlError as err:
                if not controller.held_at_door:
                    controller.last_error = err.reason
                self.notify(err.reason)
                raise
            finally:
                self._requesting_close = False
                self.publish()

    async def async_routine(self, send: Callable) -> Any:
        epoch = self.controller._command_epoch
        loss = self._new_clean_loss()
        async with self._passage_lock:
            try:
                self._require_command_epoch(epoch)
                self.controller.refresh()
                self._recheck_dock_close(loss)
                return await self._dispatch_clean_locked('execute_scene', send)
            except GarageControlError as err:
                self.notify(err.reason)
                raise
            finally:
                self.publish()

    def _verify_reset(self) -> None:
        """No awaits between checking the locks, sampling and revoking old permissions."""
        c = self.controller
        self.require_current_binding()
        if (self._passage_lock.locked() or self.managing_motion() or self._safety.busy
                or self._requesting_close or c.task_in_progress or c._closing or c._pause_pending
                or (c._protecting_return is not None and not c._protecting_return.done())):
            raise GarageControlError('garage_busy')
        self._check_return_binding()
        c.observe_reset_endpoint()
        robot = c.robot
        if (robot.task_active is not False or robot.in_cleaning != 0 or robot.in_returning != 0
                or not self._idle_sdk_matches()):
            raise GarageControlError('garage_task_active')
        sample = self.coordinator.garage_status_sample or {}
        if (type(sample.get('map_flag')) is not int or sample['map_flag'] != robot.map_flag
                or not self._dock_settled(robot) or c.fault_utc is None
                or robot.sample_started_utc - max(self._dock_polls.first_end, c.fault_utc)
                < self.binding['dock_settle_seconds']):
            raise GarageControlError('garage_dock_unverified')
        if self._uses_short_exit:
            # Carrying this model home need not refresh raw coordinates. No
            # motion is authorized here. Actual departure/close recheck separately.
            self._reviewed_sweep(use_saved_sweep=True, require_v3=True)
        else:
            phase, error = c.phase, c.last_error
            try:
                c.require_docked_clearance(use_saved_sweep=self._uses_parked_center)
            finally:
                c.phase, c.last_error = phase, error

    def reset(self, *, recover: bool = False) -> None:
        """Only the explicit service can consume a verified stationary hold."""
        c = self.controller
        if recover and (c.held_at_door or c.close_interrupted):
            self._verify_reset()
            c.cancel_return()
            c.note_return_completed()
            c.fault_utc = c.dock_close_loss = c.last_error = None
            c.held_at_door = c.close_interrupted = False
            self._safety.reset_at_dock()
            self._sync_phase_with_door()
            self.notify(None, recovered=True)
        else:
            c.refresh()
            self._sync_phase_with_door()
        self.publish()

    # -- stages (kept for the multi-stage scripts) ---------------------------

    async def async_start_stage(self, stage: dict, send: Callable, *, previous_receipt: dict | None = None) -> dict:
        """Dispatch under the normal passage lock and follow only this monitor."""
        epoch = self.controller._command_epoch
        try:
            command, params, settings, timeout = validate_stage(
                stage, self.binding.get('stage_timeout_minutes', 180))

            async def prepare(check):
                for setting in settings:
                    check()
                    await send(setting['command'], setting['params'])

            async def start():
                self._require_command_epoch(epoch)
                c = self.controller
                if not c.open_confirmed() or not c.return_open() or c.held_at_door:
                    raise GarageControlError('open_not_confirmed')
                return await send(command, params)

            await self.async_send(command, start, _stage_owner=previous_receipt, prepare=prepare)
            await self._await_stage_completion(timeout, epoch=epoch, sequence=self._sequence_task)
            self.stage_result, self.stage_reason = 'succeeded', None
        except (Exception, asyncio.CancelledError) as err:
            self.stage_result = 'failed'
            self.stage_reason = getattr(err, 'reason', None) or 'stage_failed'
            raise
        finally:
            self.publish()
        return {'runtime_id': 'position-driven', 'session_id': None,
                'interruption_revision': 0,
                'result': self.stage_result, 'reason': self.stage_reason}

    async def _await_stage_completion(self, timeout_seconds: float, *, epoch: int, sequence) -> None:
        """Timeout or caller cancellation must leave the safety monitor running."""
        if sequence is None:
            raise GarageControlError('stage_failed')
        deadline = self.clock() + timeout_seconds
        while True:
            self._require_command_epoch(epoch)
            if self._sequence_task is not None and self._sequence_task is not sequence:
                raise GarageControlError('return_context_lost')
            c = self.controller
            c.refresh()
            if c.held_at_door or self._safety.issue:
                raise GarageControlError(self._safety.issue or c.last_error or 'return_continue_required')
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise GarageControlError('stage_timeout')
            if not sequence.done():
                await asyncio.wait({sequence}, timeout=min(1.0, remaining))
                continue
            if sequence.cancelled() or sequence.result() is not True or c.last_error:
                raise GarageControlError(c.last_error or self._last_issue or 'stage_failed')
            robot = c.robot
            if (robot.task_active is False and robot.in_cleaning == robot.in_returning == 0
                    and self._dock_settled(robot)):
                return
            await asyncio.sleep(min(1.0, remaining))

    def stage_attributes(self) -> dict[str, Any]:
        return {'stage_result': self.stage_result, 'stage_reason': self.stage_reason}

    def exit_target_attributes(self) -> dict[str, Any]:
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
        if self._exit.active:
            info = self.diagnostic_exit_clearance()
            attributes['exit_clearance'] = info
            if info['permitted'] and info['target']:
                attributes['controlled_exit_target'] = [info['target'][k] for k in ('x', 'y')]
            else:
                attributes['controlled_exit_target_unavailable'] = info['reason']
            if self.exit_arrival_offset_mm is not None:
                attributes['controlled_exit_arrival_offset_mm'] = self.exit_arrival_offset_mm
            return attributes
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

    # -- events and listeners ------------------------------------------------

    def notify(self, reason: str | None, *, recovered: bool = False) -> None:
        """Publish a state-change hint. Never used to demand operator action."""
        if self._manual_return_pending and reason == 'return_context_lost':
            return  # Taking over revokes the previous attempt by design.
        if self._safety.issue and not self._closed:
            reason = self._safety.issue
        if reason == self._last_issue and not recovered:
            return
        if reason != self._dock_issue:
            self._dock_issue = None
        self._last_issue = reason
        self.hass.bus.async_fire(EVENT_GARAGE_ISSUE, {
            'reason': reason,
            'phase': self.controller.phase,
            'previous_phase': None,
            'cover_entity_id': self.binding.get('cover_entity_id'),
            'vacuum_entity_id': getattr(self.coordinator, 'garage_vacuum_entity_id', None),
            'active': reason is not None,
        })

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback) if callback in self._listeners else None

    @property
    def diagnostic_snapshot(self) -> Mapping[str, Any] | None:
        """Readers never observe mutable controller state or another reader's edits."""
        return self._diagnostic_snapshot

    def _capture_diagnostics(self) -> Mapping[str, Any]:
        """Copy the facts of one observation without granting or revoking permission."""
        c = self.controller
        state = c.state
        issue = self._safety.issue
        phase = 'blocked' if issue and c.phase != 'held_at_door' else c.phase
        attributes = {
            'operation_id': getattr(state, 'operation_id', None),
            'phase': phase,
            'reason': issue or c.last_error,
            'cover_entity_id': self.binding.get('cover_entity_id'),
            'task_door_mode': self.binding.get('task_door_mode', 'hold_open'),
            'close_allowed': self.diagnostic_close_allowed(),
            'held_at_door': c.held_at_door,
            'task_in_progress': c.task_in_progress,
            **self.stage_attributes(),
            **self.exit_target_attributes(),
        }
        for direction in ('open', 'close'):
            endpoint = getattr(state, direction, None)
            attributes[f'{direction}_quality'] = getattr(endpoint, 'quality', 'unknown')
            attributes[f'{direction}_source'] = getattr(endpoint, 'source', self.binding.get(f'{direction}_source'))
            attributes[f'{direction}_reason'] = getattr(endpoint, 'reason', None)
        if timing := c.return_pause_timing:
            attributes['return_pause_timing'] = {
                name: datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None
                for name, value in timing.items()
            }
        return MappingProxyType({
            'phase': phase,
            'attributes': MappingProxyType(attributes),
            'binary': MappingProxyType({
                'garage_open_confirmed': getattr(state, 'open_confirmed', None),
                'garage_closed_confirmed': getattr(state, 'closed_confirmed', None),
                'garage_passage_allowed': c.passage_allowed if state is not None else None,
                'garage_problem': bool(issue or c.last_error or c.phase == 'blocked'),
            }),
        })

    def publish(self) -> None:
        """Refresh once for all listeners, never from an entity property."""
        if not self._closed and not getattr(self.coordinator, 'garage_setup_error', None):
            self.controller.refresh()
        self._publish_observed()

    def _publish_observed(self) -> None:
        self._diagnostic_snapshot = (
            None if self._closed or getattr(self.coordinator, 'garage_setup_error', None)
            else self._capture_diagnostics()
        )
        for listener in tuple(self._listeners):
            listener()

    def _watch_return_feedback(self, *, interrupted=False):
        """A door event can revoke an active passage, never initiate one."""
        if self._closed or self.controller._return_dispatch is None:
            return
        task = self.controller.watch_return(self._pause_return_robot, interrupted=interrupted)
        if task is not None:
            def report(_):
                self.notify(self.controller.last_error)
                self.publish()
            task.add_done_callback(report)

    def _service_event(self, event: Any) -> None:
        """A household command takes priority over an outstanding authorization."""
        data = event.data
        if data.get('domain') != 'cover' or getattr(event.context, 'id', None) in self._contexts:
            return
        target = data.get('service_data', {}).get('entity_id', [])
        if isinstance(target, str):
            target = [target]
        if target and self.binding.get('cover_entity_id') not in target and 'all' not in target:
            return
        if self._exit.active:
            self._exit.revoke()
            self.notify('exit_review_required')
        if self._safety.enabled and data.get('service') in ('close_cover', 'set_cover_position', 'toggle'):
            self.controller.refresh()
            self._safety.observe(closing=True)
        # The safety stop has already revoked passage. An external open or
        # stop cannot invalidate the pending confirmation of that same pause.
        if self._safety.busy and self.controller.held_at_door:
            return
        if self.controller._return_dispatch is not None:
            self.controller.refresh()
            self._watch_return_feedback(interrupted=True)
            return
        if (self.controller._closing or self._passage_lock.locked()
                or self.controller.phase in ('opening', 'controlled_exit', 'pausing_return', 'resuming_return')):
            self._shadow('revoke')
            self.controller.cancel_return()
        else:
            self.controller._reset_departure_settle()
        _LOGGER.info('Garage observed an external cover command: %s', data.get('service'))

    # -- wiring --------------------------------------------------------------

    async def async_attach(self) -> None:
        """Publish door changes and pause a released return if its clearance is lost."""
        from homeassistant.core import callback
        from homeassistant.helpers.event import async_track_state_change_event

        @callback
        def on_service(event: Any) -> None:
            if not self._closed:
                self._service_event(event)

        @callback
        def on_door_change(event: Any) -> None:
            if self._closed:
                return
            self.controller.refresh()
            self._watch_short_exit_door(event)
            if self._waiting_before_open and (not self.controller.closed_confirmed()
                    or self.controller._cover_moving or self.controller.door_blocked_reason()):
                self._exit_dock_fault = self.controller.door_blocked_reason() or 'close_not_confirmed'
            if (self._exit_dock_floor is not None and self.controller.phase == 'controlled_exit'
                    and (not self.controller.open_confirmed() or self.controller._cover_moving
                         or self.controller.door_blocked_reason())):
                self._exit_dock_fault = 'open_not_confirmed'
            self._safety.observe()
            self._watch_return_feedback()
            self._sync_phase_with_door()
            self._publish_observed()

        watched = [entity for entity in (
            self.binding.get('cover_entity_id'),
            self.binding.get('open_contact'),
            self.binding.get('close_contact'),
            self.binding.get('close_permission_entity'),
        ) if entity]

        if watched:
            self._unsubscribers.append(
                async_track_state_change_event(self.hass, watched, on_door_change))
        self._unsubscribers.append(self.hass.bus.async_listen('call_service', on_service))

async def async_setup_garages(hass: Any, entry: Any) -> None:
    """Activate only explicitly enabled, validated per-robot bindings."""
    from .safe_zone_store import get_safe_zone_store
    from .door_sweep_store import get_door_sweep_store
    await get_safe_zone_store(hass).async_load()
    await get_door_sweep_store(hass).async_load()
    owners = hass.data.setdefault(REGISTRY_KEY, {})
    entries = []
    for candidate in hass.config_entries.async_entries('roborock_plus'):
        runtime = getattr(candidate, 'runtime_data', None)
        duids = [c.duid for c in getattr(runtime, 'v1', [])] if runtime is not None else ()
        entries.append((candidate.entry_id, candidate.options, duids))

    for coordinator in entry.runtime_data.v1:
        coordinator.garage_runtime = None
        coordinator.garage_setup_error = None
        if not configured(coordinator):
            continue
        runtime = None
        committed = False
        coordinator.garage_setup_error = 'session_recovery_required'
        try:
            binding = resolve_binding(entry.options, coordinator.duid)
            if binding is None:
                raise GarageControlError('missing_safety_configuration')
            validate_binding_ownership(
                binding, duid=coordinator.duid, entry_id=entry.entry_id, entries=entries)
            if binding['cover_entity_id'] in owners:
                raise GarageControlError('duplicate_binding')
            runtime = GarageRuntime(hass, coordinator, binding)
            from .door_sweep_store import FixedReviewStore
            runtime._installed_binding = copy.deepcopy(entry.options['garage_bindings'][coordinator.duid])
            # Reserve synchronously, but publish only a fully wired instance.
            owners[binding['cover_entity_id']] = runtime
            runtime.fixed_review = await FixedReviewStore(hass).async_get(coordinator.duid)
            await runtime.async_start()
            runtime.require_current_binding()
            entry.async_on_unload(runtime.shutdown)
            coordinator.garage_runtime = runtime
            coordinator.garage_setup_error = None
            runtime._safety.enabled = True
            runtime.controller.refresh()
            runtime._safety.observe()
            runtime._publish_observed()
            committed = True
        except Exception as err:  # noqa: BLE001 - surfaced on the entity, not fatal
            reason = getattr(err, 'reason', None) or 'garage_setup_failed'
            coordinator.garage_setup_error = reason
            _LOGGER.exception('Garage binding rejected for %s: %s', coordinator.duid, reason)
            hass.bus.async_fire(EVENT_GARAGE_ISSUE, {
                'reason': reason, 'phase': 'blocked', 'previous_phase': None, 'active': True,
                'cover_entity_id': runtime.binding.get('cover_entity_id') if runtime else None,
                'vacuum_entity_id': getattr(coordinator, 'garage_vacuum_entity_id', None),
            })
        finally:
            if runtime is not None and not committed:
                coordinator.garage_runtime = None
                runtime.shutdown()
