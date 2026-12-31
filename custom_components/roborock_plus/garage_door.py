"""Garage door control based on observed robot and door state.

Departure opens the door before releasing the robot. Return opening additionally
requires an observed pause and verified clearance. A failed return stays held;
new observations alone cannot retry it. Closing retains the existing departure
and dock-completion rules, with no door movement while a return is held.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from . import garage_return_flow
from . import garage_close_flow
from .garage_close import (
    DEPARTURE_CLOSE_ABORT_DISTANCE_MM, DEPARTURE_CLOSE_MIN_DISTANCE_MM,
    DEPARTURE_CLOSE_MIN_SAMPLES, DEPARTURE_CLOSE_SETTLE_SECONDS,
    POLL_SECONDS, CloseProtection, PositionWindow,
)
from .garage_types import (
    ACTIVE_CLEANING_STATES, DOCK_SERVICE_STATES, PARKED_STATES, RETURNING_STATES,
    GarageControlError, PauseReplyLost, ResumeConfirmation, cabinet_configured,
)
from .door_evidence import DoorEvidence, DoorState


class GarageController:
    """One door, one robot's position and state, and a small phase machine.

    Injected dependencies keep this testable without Home Assistant:

    ``door_observation()``   -> dict: cover_available, position, open_contact,
                                close_contact, restored
    ``robot_observation()``  -> object: state, docked, outside_danger_zone,
                                position_trusted, fresh
    ``move_door(direction)`` -> awaitable that commands the cover
    ``close_allowed()``      -> family permission for closing
    """

    def __init__(
        self,
        *,
        binding: Mapping[str, Any],
        door_observation: Callable[[], dict[str, Any]],
        robot_observation: Callable[[], Any],
        move_door: Callable[[str], Awaitable[Any]],
        close_allowed: Callable[[], bool],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        utc: Callable[[], float] = time.time,
        passage_clearance: Callable[[], str | None] | None = None,
        prepare_passage_clearance: Callable[[], Awaitable[None]] | None = None,
        read_return_status: Callable[[], Awaitable[None]] | None = None,
        departure_distance_mm: Callable[[], float | None] | None = None,
        stop_door: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self.binding = dict(binding)
        self.door_observation = door_observation
        self.robot_observation = robot_observation
        self.move_door = move_door
        self.close_allowed = close_allowed
        self.automatic_close: Callable[[], bool] = lambda: True
        self.clock = clock
        self.sleep = sleep
        self.utc = utc
        self.passage_clearance = passage_clearance or (lambda: 'position_unverifiable')
        self.prepare_passage_clearance = prepare_passage_clearance
        self.read_return_status = read_return_status
        self.departure_distance_mm = departure_distance_mm
        self.stop_door = stop_door
        self.docked_clearance: Callable[[], str | None] | None = None
        self.sweep_docked_clearance: Callable[[], str | None] | None = None
        self.check_fixed_exit: Callable[[], None] | None = None
        self.close_protection: CloseProtection | None = None
        self.supports_stop: Callable[[], bool] = lambda: False
        self.protective_pause: Callable[[], Awaitable[Any]] | None = None
        self.dock_status_read_due: Callable[[], Callable[[], Awaitable[Any]] | None] | None = None
        self._closing = False
        self.collecting_close_position = False
        self.close_interrupted = False
        self.dock_close_loss: tuple[int, dict, float, str] | None = None
        self._window = PositionWindow()
        self._return_pause = False
        self._pause_loss_reason = 'return_context_lost'
        self.held_at_door = False
        self.fault_utc: float | None = None
        self._fault_generation = 0
        self._initial_reason: str | None = None
        self._reason_history: tuple[str, ...] = ()
        self._pause_owned = False
        self._pause_pending = False
        self._pause_seen = False
        # Armed only by a new manual request at an already open door.
        # Idle observations never grant the ordinary paused passage permission.
        self._idle_return_reads: int | None = None
        self.return_pause_observation = 0
        self._pause_map: Any = None
        self._dock_revoked_at: float | None = None
        self._pause_started: float | None = None
        self._auto_resume_after: float | None = None
        self._watch_open_before_resume = False
        self.return_pause_timing: dict[str, float | None] | None = None
        self._return_pause_push: asyncio.Event | None = None
        self.return_pause_deadline: float | None = None
        self._pause_before: Any = None
        self._command_epoch = 0
        self._pause_epoch = -1
        self._manual_return_dispatch: tuple[Any, float] | None = None
        self._return_dispatch: tuple[Any, float] | None = None
        self._return_seen_at: float | None = None
        self._unexpected_resume_sample = False
        self._return_fault: str | None = None
        self._protecting_return: asyncio.Task | None = None
        self._return_during_close = False
        self._return_open_id = 0
        self._return_pause_command: Callable[[], Awaitable[Any]] | None = None
        self._cover_moving = False
        self._cover_closed = False
        self.wait_return_endpoint: Callable[..., Awaitable[bool]] | None = None
        self.check_return_binding: Callable[[], None] | None = None

        self.evidence = DoorEvidence(self.binding)
        self.phase = 'idle'
        self.last_error: str | None = None
        #: Whether a return through the door is still in progress.
        #:
        #: The robot's own state cannot answer this. A return goes
        #: ``returning_home -> paused -> returning_home -> docking -> charging``, and
        #: ``paused`` is not a returning state, so a snapshot test says "not
        #: returning" for most of the trip. Measured 2026-11-08 16:16: the pause was
        #: confirmed, the door opened, and the departure rule -- seeing "outside" and
        #: no return -- shut the door again 1.4 seconds later, then repeated the whole
        #: cycle. The latch is what makes ``is_on_the_way_back`` true for the whole
        #: trip instead of only its first second.
        self.return_in_progress = False
        #: Set once the robot is confirmed on its dock again; only then is the return
        #: over. Cleared when a new return starts.
        self.return_completed = False
        #: Whether a clean task started by this integration is in progress. The door
        #: is shared with the household, so the integration has permission to move it
        #: only while it is running a task: outside that scope the door is not the
        #: integration's to touch at all.
        self.task_in_progress = False
        self.robot = robot_observation()
        self.state: DoorState = self._observe_door()

    @property
    def command_epoch(self) -> int:
        return self._command_epoch

    @property
    def closing(self) -> bool:
        return self._closing

    @property
    def cover_moving(self) -> bool:
        return self._cover_moving

    @property
    def cover_closed(self) -> bool:
        return self._cover_closed

    @property
    def pause_owned(self) -> bool:
        return self._pause_owned

    @property
    def pause_pending(self) -> bool:
        return self._pause_pending

    @property
    def pause_epoch(self) -> int:
        return self._pause_epoch

    @property
    def pause_started(self) -> float | None:
        return self._pause_started

    @property
    def pause_loss_reason(self) -> str:
        return self._pause_loss_reason

    @property
    def pause_map(self) -> Any:
        return self._pause_map

    @property
    def return_dispatch(self) -> tuple[Any, float] | None:
        return self._return_dispatch

    @property
    def idle_return_reads(self) -> int | None:
        return self._idle_return_reads

    @property
    def manual_return_dispatched(self) -> bool:
        return self._manual_return_dispatch is not None

    @property
    def departure_settling(self) -> bool:
        return self._window.first_end is not None

    @property
    def return_protection_busy(self) -> bool:
        return self._protecting_return is not None and not self._protecting_return.done()

    def cancel_return_protection(self) -> None:
        if self.return_protection_busy:
            self._protecting_return.cancel()

    def begin_idle_return_observation(self) -> None:
        self._idle_return_reads = 0

    def clear_idle_return_observation(self) -> None:
        self._idle_return_reads = None

    # -- observation ---------------------------------------------------------

    def _observe_door(self) -> DoorState:
        observed = self.door_observation()
        self._cover_moving = observed.get('moving') is True
        self._cover_closed = observed.get('closed') is True or observed.get('position') == 0
        return self.evidence.observe(
            self.clock(),
            cover_available=observed.get('cover_available') is True,
            position=observed.get('position'),
            open_contact=observed.get('open_contact'),
            close_contact=observed.get('close_contact'),
            restored=observed.get('restored') is True,
        )

    def refresh(self) -> None:
        """Re-read both sides. Never commands anything."""
        self.robot = self.robot_observation()
        map_flag = getattr(self.robot, 'map_flag', None)
        # While pause is pending, the scalar snapshot may predate a paused push.
        if self._pause_owned or (self._pause_pending and map_flag != self._pause_map):
            self.observe_live_status(self.robot_state(), map_flag)
        self.state = self._observe_door()
        if self._idle_return_reads is not None and (
                not self.idle_return_ready()
                or (self._pause_epoch == self._command_epoch and map_flag != self._pause_map)):
            self._idle_return_reads = None
        if self._return_dispatch is not None and not self.return_open():
            self._return_fault = self.door_blocked_reason() or 'open_not_confirmed'
        if self._watch_open_before_resume and self._pause_owned and not self.return_open():
            # Even a contact that recovers before the final poll revoked this trip.
            self._pause_loss_reason = self.door_blocked_reason() or 'open_not_confirmed'
            self.cancel_return()
            self.hold_at_door(self._pause_loss_reason)

    def observe_live_status(self, state: str, map_flag: Any) -> None:
        """Revoke on movement or map changes; never grant pause ownership."""
        if self._idle_return_reads is not None and (
                map_flag != self._pause_map or type(map_flag) is not int
                or (state != 'idle' and not (state == 'charger_disconnected' and self._idle_return_reads == 0))):
            self._idle_return_reads = None
        if self._closing and state in RETURNING_STATES:
            self._return_during_close = True
        if state not in ('charging', 'charging_complete'):
            self._dock_revoked_at = self.utc()
        if not (self._pause_pending or self._pause_owned):
            return
        if (map_flag != self._pause_map
                or (state != 'paused' and (self._pause_seen or self._pause_owned))):
            if self._return_pause:
                if map_flag != self._pause_map:
                    self._pause_loss_reason = 'return_map_changed'
                elif state == 'unknown':
                    self._pause_loss_reason = 'return_status_unavailable'
                else:
                    self._pause_loss_reason = 'return_robot_moved'
            self.cancel_return()
            self.hold_at_door(self._pause_loss_reason)
        elif state == 'paused' and not self._pause_seen:
            self._pause_seen = True
            if self.phase == 'pausing_return':
                self.return_pause_observation += 1

    def observe_status_sample(self) -> None:
        """Only a poll started after departure can restore docked permission."""
        self.observe_live_status(self.robot_state(), getattr(self.robot, 'map_flag', None))
        # Finish only the automatic trip. A later departure must earn its own
        # clearance from fresh cleaning positions, even if no charging state occurs.
        seen = self._return_seen_at
        # A second coordinator update can replace the first one before the
        # resume RPC yields. A later charging frame cannot repair a wrong trip.
        if (seen is None and self._return_dispatch is not None and self._manual_return_dispatch is None
                and self.robot_state() != 'paused' and not self.is_returning()
                and self.sample_after(*self._return_dispatch)
                and not self.arrived_after_resume(self._return_dispatch, None)):
            self._unexpected_resume_sample = True
        if (seen is not None and self._return_dispatch is not None and self._manual_return_dispatch is None
                and self.task_in_progress and self.return_in_progress and not self.return_completed
                and self._pause_epoch == self._command_epoch and not self.held_at_door
                and self._return_fault is None and self.return_open()
                and self.robot_state() in DOCK_SERVICE_STATES and self.robot.in_returning == 0
                and type(self._pause_map) is int and type(self.robot.map_flag) is int
                and self.robot.map_flag == self._pause_map and self.sample_after(seen, seen)):
            self.note_return_completed()
            self.reset_departure_settle()
        if (self._dock_revoked_at is not None
                and self.robot_state() in ('charging', 'charging_complete')
                and getattr(self.robot, 'docked', False) is True
                and self.sample_after(None, self._dock_revoked_at)):
            self._dock_revoked_at = None

    def observe_pause_push(self) -> None:
        """Record the first push while this return awaits or owns the pause."""
        timing = self.return_pause_timing
        if (self._return_pause and (self._pause_pending or (self._pause_owned and not self.held_at_door))
                and self._pause_epoch == self._command_epoch
                and timing is not None and timing['push_at'] is None):
            timing['push_at'] = self.utc()
            if self._return_pause_push is not None:
                self._return_pause_push.set()

    @property
    def waiting_for_return_pause(self) -> bool:
        """The outer 15 s deadline already bounds this attempt's status reads."""
        return self._return_pause_push is not None

    @property
    def passage_allowed(self) -> bool | None:
        """Whether a person or robot could pass right now.

        Kept for the diagnostic entity: it is a rendering of the door facts, not
        an input to any decision here.
        """
        if not self.state.cover_available:
            return None
        if self.closed_confirmed():
            return False
        return True if self.open_confirmed() else None

    def door_blocked_reason(self) -> str | None:
        """Return why the door cannot be acted on right now, if it cannot."""
        if not self.state.cover_available:
            return 'feedback_unavailable'
        reasons = {self.state.open.reason, self.state.close.reason}
        for reason in ('endpoint_conflict', 'feedback_unavailable',
                       'restored_snapshot', 'invalid_configuration', 'invalid_clock'):
            if reason in reasons:
                return reason
        return None

    def open_confirmed(self) -> bool:
        """Return whether the door is known to be fully open."""
        return self.state.open_confirmed is True

    def closed_confirmed(self) -> bool:
        """Return whether the door is known to be fully closed."""
        return self.state.closed_confirmed is True

    def robot_outside(self) -> bool:
        """Return whether the robot is confirmed past the danger zone."""
        return bool(
            getattr(self.robot, 'fresh', False)
            and getattr(self.robot, 'position_trusted', False) is True
            and getattr(self.robot, 'outside_danger_zone', None) is True
            and not getattr(self.robot, 'docked', False)
        )

    def robot_docked(self) -> bool:
        return (self._dock_revoked_at is None
                and getattr(self.robot, 'fresh', False) is True
                and getattr(self.robot, 'docked', False) is True)

    def robot_state(self) -> str:
        state = getattr(self.robot, 'state', '')
        return str(getattr(state, 'name', state))

    def is_returning(self) -> bool:
        return self.robot_state() in RETURNING_STATES

    def is_on_the_way_back(self) -> bool:
        """Whether the robot is heading in, or already home with work unfinished.

        Three shapes, one meaning: the door is the robot's way *in*, so closing it
        now would shut the robot out.

        * a return is latched in progress -- it stays latched across the pause this
          integration itself commands, which is the case a snapshot cannot see;
        * driving home -- ``returning_home`` / ``docking`` /
          ``going_to_wash_the_mop``;
        * back on the dock while the clean is still running -- charging, emptying
          the bin, washing the mop. ``task_active`` stays on for these, so the
          robot will drive out again by itself.

        Measured 2026-11-08 14:33:16: a returning robot reports
        ``outside_danger_zone = on`` for the whole trip through the doorway, so a
        rule that only asks "is it outside" shut the door on it mid-approach.

        Measured again at 16:16 the same day: the pause is commanded by this
        integration, so the robot reads ``paused`` -- not a returning state -- for
        the seconds between the pause and the resume. That gap is exactly when the
        door was reopened for it, and the departure rule closed it again. Hence the
        latch.
        """
        if self.manual_return_waiting():
            return True
        if self.return_in_progress and not self.return_completed:
            # The latch outranks the snapshot, but not reality: a robot confirmed on
            # its dock is home, so the return it was in cannot still be in progress.
            if self.robot_docked():
                self.note_return_completed()
            else:
                return True
        if self.is_returning():
            return True
        return bool(self.robot_docked() and self.task_running())

    def note_return_latched(self) -> None:
        """Mark that a return has started and must not be closed out."""
        self._return_seen_at = None
        self.return_in_progress = True
        self.return_completed = False

    def note_return_completed(self) -> None:
        """Mark that the robot is home again, so the door is no longer its way in."""
        self._return_seen_at = None
        self.return_completed = True
        self._return_dispatch = None
        self._return_fault = None

    def begin_manual_return(self) -> None:
        """Latch before dispatch, with a new dock observation required."""
        self._pause_owned = False
        self._manual_return_dispatch = (getattr(self.robot, 'sample_id', None), self.utc())
        self._return_dispatch = self._manual_return_dispatch
        self.note_return_latched()

    watch_return = garage_return_flow.watch_return
    brake_robot = garage_return_flow.brake_robot
    pause_and_hold = garage_return_flow.pause_and_hold
    check_return_watch = garage_return_flow.check_return_watch

    def manual_return_waiting(self) -> bool:
        """Hold the passage until a poll begun after dispatch proves docking."""
        if self._manual_return_dispatch is None:
            return False
        previous, sent_at = self._manual_return_dispatch
        if self.robot_docked() and self.sample_after(previous, sent_at):
            self._manual_return_dispatch = None
            self.note_return_completed()
            return False
        return True

    def contained_position(self) -> tuple[float, float] | None:
        """Return the trusted map coordinate, or None when it cannot be used.

        Untrusted is a refusal, not a zero: a coordinate that did not pass the
        charger cross-check tells us nothing about where the robot stands.
        """
        if getattr(self.robot, 'fresh', False) is not True:
            return None
        if getattr(self.robot, 'position_trusted', False) is not True:
            return None
        x = getattr(self.robot, 'x', None)
        y = getattr(self.robot, 'y', None)
        if x is None or y is None:
            return None
        return float(x), float(y)

    def trip_finished(self) -> bool:
        """Whether the robot reports the waypoint trip is over.

        ``going_to_target`` is an active task in ``v1_task_state``, so this stays
        false for the whole drive *including* a mid-trip relocalisation, and turns
        true only when the robot announces it has stopped.
        """
        if self.task_running():
            return False
        return self.robot_state() == 'idle'

    def controlled_exit_arrived(self, target: tuple[float, float]) -> bool:
        """Whether the robot has finished its run to the waypoint.

        The trip ending is the answer, because that is what the robot's own
        command does: ``app_goto_target(x, y)`` drives to that point, and the
        robot reports the trip over when it gets there.

        Judging arrival by distance instead made the configured distance
        meaningless whenever the tolerance exceeded it. With a 100mm waypoint and
        a 200mm tolerance, a robot that had merely stepped outside the zone edge
        was 77mm from the waypoint -- inside the tolerance -- so it counted as
        arrived and the door shut before it had travelled the distance it was
        asked for. Keeping that branch "as a shortcut" reproduces the exact bug,
        so it is gone rather than reordered.

        A calibrated cabinet uses an arrival-only result from the current
        position. It cannot grant clearance for a subsequent door close.

        ``target`` is accepted for call-site compatibility and for
        ``controlled_exit_arrival_offset``; it does not decide arrival.
        """
        if self.phase == 'controlled_exit' and getattr(self.robot, 'exit_clear', None) is not None:
            return self.robot.exit_clear is True and self.trip_finished()
        if not self.robot_outside():
            return False
        return self.trip_finished()

    def controlled_exit_arrival_offset(self, target: tuple[float, float]) -> float | None:
        """Return how far the robot actually stopped from the waypoint, in mm.

        ``None`` when the position cannot be trusted, which is a different
        statement from "zero".
        """
        position = self.contained_position()
        if position is None:
            return None
        return math.hypot(position[0] - target[0], position[1] - target[1])

    def task_running(self) -> bool:
        """Whether a clean/dock task is still in progress.

        Uses the robot's own ``task_active`` reading rather than the bare state
        name, because a mid-task visit to the dock reports ``charging`` -- which
        looks exactly like "finished" if you only read the state. ``task_active``
        consults ``in_cleaning``/``in_returning`` first, so a robot charging in the
        middle of a job still counts as busy (see ``v1_task_state``).

        This matters physically: a robot that went back to recharge will drive out
        again by itself. Shutting the door on it because "it is docked" would put a
        closed door in its path minutes later.

        Unknown is treated as still running: refusing to close is recoverable,
        closing on a live task is not.
        """
        active = getattr(self.robot, 'task_active', None)
        if active is None:
            state = self.robot_state()
            if state in ('', 'unknown', 'unavailable'):
                return True
            return state not in PARKED_STATES
        return bool(active)

    # -- door actions --------------------------------------------------------

    def docked_clearance_issue(self, *, use_saved_sweep: bool = False) -> str | None:
        """Inspect the observed dock without writing a failure to the controller."""
        check = self.sweep_docked_clearance if use_saved_sweep else self.docked_clearance
        if self.robot_docked() and check is not None:
            return check()
        return 'dock_clearance_unverified'

    def require_docked_clearance(self, *, use_saved_sweep: bool = False) -> None:
        reason = self.docked_clearance_issue(use_saved_sweep=use_saved_sweep)
        if reason is not None:
            self.phase = 'blocked'
            self.last_error = reason
            raise GarageControlError(reason)

    async def open_door(self, *, continuing_return: bool = False, for_exit: bool = False,
                        fixed_start: bool = False) -> None:
        """Open and confirm only after the applicable safety checks.

        Called *before* a clean command. The confirmation requirement is what
        makes "proactive" safe: the robot is not released until the door is known
        to be open.

        Everything here happens inside a task this integration is starting, so it is
        the moment the door becomes ours to move. The flag is set even when the door
        is already open: the household opening it first does not take the task away.

        It always reports `outside` when it finishes. That is correct for the exit
        it was written for, and a *return* must not inherit it: `update_returning`
        overrides the phase straight after this returns, because `outside` is the
        value the departure rule closes the door on (measured 2026-11-08 14:33:16).
        """
        self.refresh()
        if self.held_at_door and not continuing_return:
            raise GarageControlError('return_continue_required')
        reason = self.door_blocked_reason()
        if reason is not None:
            self.phase = 'blocked'
            self.last_error = reason
            raise GarageControlError(reason)
        if fixed_start:
            # Never fall through to a different opening rule if the dock was lost.
            if (not for_exit or continuing_return or self.check_fixed_exit is None
                    or not self.robot_docked() or not self.closed_confirmed()):
                raise GarageControlError('dock_status_unverified')
            self.check_fixed_exit()
        elif self.open_confirmed() and not continuing_return:
            self.task_in_progress = True
            self.phase = 'outside'
            self.last_error = None
            return
        reconfirming = continuing_return and self.open_confirmed()
        if not reconfirming and not fixed_start:
            if self.robot_docked():
                self.require_docked_clearance(use_saved_sweep=for_exit and not continuing_return)
            else:
                self.require_passage_clearance()
        if continuing_return:
            self._require_return_pause()
            if self._cover_moving or (reconfirming and not self.open_confirmed()):
                raise GarageControlError('open_not_confirmed')
        self.phase = 'opening'
        try:
            self.evidence.invalidate('opening')
            epoch = self._command_epoch
            await self.move_door('open')
            if continuing_return and epoch == self._command_epoch and self.timed_return:
                self._return_open_id += 1
                self.evidence.note_command('open', self.clock(), self._return_open_id)
            await self._wait_for_open(epoch, returning=continuing_return)
            if not continuing_return:
                self.task_in_progress = True
            self.phase = 'outside'
            self.last_error = None
        except GarageControlError as err:
            # Keep the reason. Measured 2026-11-12: `_wait_for` raised
            # `open_not_confirmed`, this branch re-raised it untouched, and the
            # result was `phase='opening'`, `last_error=None` and
            # `garage_problem='off'` -- an open failure that looked like nothing
            # was wrong, while the robot sat paused in front of a closed door for
            # 81 minutes.
            #
            # The robot is deliberately NOT resumed: the door is not confirmed
            # open, and driving at it is the one failure this project will not
            # accept. Stopping is inconvenient; a collision is damage. What it
            # must do instead is say so, which is what a set `last_error` (and
            # the event raised by the caller) is for.
            self.last_error = err.reason
            raise
        except Exception as err:  # noqa: BLE001 - reported, never latched
            self.phase = 'blocked'
            self.last_error = getattr(err, 'reason', None) or 'door_command_failed'
            raise GarageControlError(self.last_error) from err

    protection_age = garage_close_flow.protection_age
    _outside_clear = garage_close_flow.outside_clear
    _check_close = garage_close_flow.check_close
    _collect_idle = garage_close_flow.collect_idle
    _brake_close = garage_close_flow.brake_close
    _pause_close = garage_close_flow.pause_close
    _protect_close = garage_close_flow.protect_close
    close_door = garage_close_flow.close_door

    @property
    def timed_return(self) -> bool:
        return (self.binding.get('open_source') == 'timed'
                and self.binding.get('allow_estimated') is True)

    def return_open(self) -> bool:
        """A time estimate only applies to the return that sent this command."""
        if self._cover_moving or self._cover_closed or self.door_blocked_reason() or self.closed_confirmed():
            return False
        return self.open_confirmed() or (
            self.timed_return and self._return_open_id > 0
            and self.state.operation_id == self._return_open_id
            and self.state.direction == 'open' and self.state.passage_allowed is True)

    def idle_return_ready(self) -> bool:
        """Require independent physical contacts and an inactive robot throughout."""
        robot = self.robot
        return (
            self.state.open.source == self.state.close.source == 'contact'
            and self.binding.get('open_contact') != self.binding.get('close_contact')
            and self.state.closed_confirmed is False and self.return_open()
            and not self._closing and not self.task_in_progress and not self.return_in_progress
            and robot.fresh is True and robot.task_active is False and not robot.docked
            and robot.in_cleaning == 0 and robot.in_returning == 0
            and type(robot.map_flag) is int and robot.map_flag >= 0
            and (self.robot_state() == 'idle' or (
                not self._idle_return_reads and self.robot_state() == 'charger_disconnected'))
        )

    async def _wait_for_open(self, epoch: int, *, returning: bool = False) -> None:
        """Wait for a confirmed open endpoint without reviving revoked permission."""
        deadline = self.clock() + float(self.binding.get('operation_timeout_seconds', 90))
        while True:
            self.refresh()
            reason = self.door_blocked_reason()
            if epoch != self._command_epoch or reason:
                raise GarageControlError(reason or 'return_context_lost')
            if self.clock() >= deadline:
                raise GarageControlError('open_not_confirmed')
            ready = self.return_open() if returning else self.open_confirmed()
            if ready:
                return
            await self.sleep(POLL_SECONDS)

    # -- the reactive rules --------------------------------------------------

    def reset_departure_settle(self) -> None:
        self._window = PositionWindow()

    _departure_distance = garage_close_flow.departure_distance
    update_after_departure = garage_close_flow.update_after_departure

    #: Departure pause, later status rechecks and return resume keep their own window.
    PAUSE_CONFIRM_TIMEOUT_SECONDS = 5.0
    PAUSE_CONFIRM_POLL_SECONDS = 0.2
    # From dispatch of app_pause through the first verified return status.
    RETURN_PAUSE_TIMEOUT_SECONDS = 15.0
    RETURN_RESUME_SETTLE_SECONDS = 2.0
    RETURN_PAUSE_MAX_READS = math.ceil(RETURN_PAUSE_TIMEOUT_SECONDS / PAUSE_CONFIRM_POLL_SECONDS) + 2

    #: How many times the pause confirmation may re-read the status before giving
    #: up, independent of the clock.
    #:
    #: The clock bound alone is not enough. `self.clock` is injected, and a caller
    #: (or a test double) that returns a constant would make the loop spin forever
    #: -- hanging the sequence while a robot sits paused. The iteration cap makes
    #: the loop terminate on its own terms, which is what a safety wait must do.
    PAUSE_CONFIRM_MAX_READS = 60

    _confirm_pause = garage_return_flow.confirm_pause

    def sample_after(self, previous: Any, sent_at: float, *, resume_status: ResumeConfirmation | None = None) -> bool:
        """A status request begun after the command, not an old in-flight poll."""
        sample = getattr(self.robot, 'sample_id', None)
        started = getattr(self.robot, 'sample_started_utc', None)
        return bool(
            isinstance(sample, (int, float)) and not isinstance(sample, bool)
            and math.isfinite(sample) and sample != previous
            and isinstance(started, (int, float)) and not isinstance(started, bool)
            and math.isfinite(started) and sent_at <= started <= sample <= self.utc()
            and (getattr(self.robot, 'fresh', False) is True or (
                resume_status is not None and sample == resume_status.sample_id
                and self.utc() - sample <= resume_status.max_age))
        )

    @property
    def fault_generation(self) -> int:
        return self._fault_generation

    @property
    def initial_reason(self) -> str | None:
        return self._initial_reason

    def end_fault_cycle(self) -> None:
        """An accepted return command alone does not complete the trip."""
        self._initial_reason = None
        self._reason_history = ()

    @property
    def reason_history(self) -> tuple[str, ...]:
        return self._reason_history

    def record_fault_reason(self, reason: str) -> None:
        """Keep the original cause independently of the last five transitions."""
        if self._initial_reason is None:
            self._fault_generation += 1
            self._initial_reason = reason
        if not self._reason_history or self._reason_history[-1] != reason:
            self._reason_history = (*self._reason_history, reason)[-5:]

    def hold_at_door(self, reason: str) -> None:
        self.record_fault_reason(reason)
        self._set_hold(reason)

    def _set_hold(self, reason: str) -> None:
        self.dock_close_loss = None
        self.fault_utc = self.utc()
        self.held_at_door = True
        self.phase = 'held_at_door'
        self.last_error = reason

    def observe_reset_endpoint(self) -> None:
        """Observe without treating a stale pause permit as a new incident."""
        self.robot = self.robot_observation()
        self.state = self._observe_door()

    def require_reset_endpoint(self) -> None:
        """Validate both observed contacts without advancing DoorEvidence."""
        reason = self.door_blocked_reason()
        if reason:
            raise GarageControlError(reason)
        if (self._cover_moving or self.state.open.source != 'contact' or self.state.close.source != 'contact'
                or self.binding.get('open_contact') == self.binding.get('close_contact')):
            raise GarageControlError('garage_motion_unverified')
        closed = self.closed_confirmed() and self.state.open_confirmed is False and self._cover_closed
        opened = self.open_confirmed() and self.state.closed_confirmed is False and not self._cover_closed
        if not (closed or opened):
            raise GarageControlError('garage_motion_unverified')

    def cancel_return(self, *, replacing: bool = False) -> None:
        """Revoke an in-flight permit before a user stop can race with resume."""
        return_unfinished = self.return_in_progress and not self.return_completed
        self._command_epoch += 1
        self._idle_return_reads = None
        self._pause_owned = False
        self._pause_pending = False
        self._manual_return_dispatch = None
        self._return_dispatch = None
        self._return_fault = None
        if self.timed_return:
            self.evidence.invalidate('cancelled')
        self.return_in_progress = False
        self.reset_departure_settle()
        if (return_unfinished or self.held_at_door
                or self.phase in ('pausing_return', 'opening', 'resuming_return')):
            if replacing:
                # Internal handoff still revokes all permits and preserves the hold.
                # Only an actual interruption belongs in the incident history.
                self._set_hold('return_context_lost')
            else:
                self.hold_at_door('return_context_lost')

    pause_for_passage = garage_return_flow.pause_for_passage

    def passage_context_valid(self) -> bool:
        """A read or door action belongs only to our still-observed pause."""
        self.refresh()
        return (self._pause_owned and self._pause_epoch == self._command_epoch
                and self.robot_state() == 'paused'
                and getattr(self.robot, 'fresh', False) is True)

    require_passage_clearance = garage_return_flow.require_passage_clearance
    recheck_return_clearance = garage_return_flow.recheck_return_clearance
    continue_return = garage_return_flow.continue_return
    _require_return_pause = garage_return_flow.require_return_pause
    _require_idle_return = garage_return_flow.require_idle_return
    reconfirm_idle_return = garage_return_flow.reconfirm_idle_return
    _wait_for_resume = garage_return_flow.wait_for_resume
    open_return_passage = garage_return_flow.open_return_passage
    arrived_after_resume = garage_return_flow.arrived_after_resume
    _finish_return = garage_return_flow.finish_return
    update_returning = garage_return_flow.update_returning
    sequence_finished = garage_close_flow.sequence_finished
