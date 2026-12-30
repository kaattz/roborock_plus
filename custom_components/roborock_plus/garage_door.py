"""Garage door control based on observed robot and door state.

Departure opens the door before releasing the robot. Return opening additionally
requires an observed pause and verified clearance. A failed return stays held;
new observations alone cannot retry it. Closing retains the existing departure
and dock-completion rules, with no door movement while a return is held.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, NamedTuple

from .garage_close import POLL_SECONDS, CloseProtection, PositionWindow, valid_sample
from .door_evidence import DoorEvidence, DoorState

_LOGGER = logging.getLogger(__name__)

#: Robot states in which it is driving home and needs the door open.
RETURNING_STATES = frozenset({'returning_home', 'docking', 'going_to_wash_the_mop'})

# A visit can finish without a charging poll. These states never grant dock clearance.
DOCK_SERVICE_STATES = frozenset({
    'detaching_the_mop', 'attaching_the_mop', 'washing_the_mop', 'washing_the_mop_2', 'emptying_the_bin',
})

#: Robot states in which it is provably not moving and not cleaning.
PARKED_STATES = frozenset({'charging', 'charging_complete', 'idle'})

#: Robot states in which it is actively cleaning away from the dock.
ACTIVE_CLEANING_STATES = frozenset({'cleaning', 'segment_cleaning', 'zoned_cleaning', 'spot_cleaning'})

#: Minimum confirmed distance from the door sweep (or danger zone) before closing behind a departing robot.
DEPARTURE_CLOSE_MIN_DISTANCE_MM = 1500.0

#: Continuous stable duration beyond the safe distance before closing.
DEPARTURE_CLOSE_SETTLE_SECONDS = 15.0

#: Distinct position/status samples required during the departure settle window.
DEPARTURE_CLOSE_MIN_SAMPLES = 2

#: Distance below which an in-flight departure close must abort (stop door + pause robot).
DEPARTURE_CLOSE_ABORT_DISTANCE_MM = 800.0


def cabinet_configured(binding: Mapping[str, Any]) -> bool:
    return (binding.get('door_type', 'unconfigured') != 'unconfigured'
            or 'parked_body_to_door_gap_mm' in binding)


class ResumeConfirmation(NamedTuple):
    """One direct status response, valid only for confirming this resume."""

    sample_id: float
    max_age: float


class PauseReplyLost(Exception):
    """Automatic return only. The pause still needs a new status confirmation."""


class GarageControlError(ValueError):
    """A refusal the caller can act on, with a stable reason code."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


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
                and self._sample_after(*self._return_dispatch)
                and not self.arrived_after_resume(self._return_dispatch, None)):
            self._unexpected_resume_sample = True
        if (seen is not None and self._return_dispatch is not None and self._manual_return_dispatch is None
                and self.task_in_progress and self.return_in_progress and not self.return_completed
                and self._pause_epoch == self._command_epoch and not self.held_at_door
                and self._return_fault is None and self.return_open()
                and self.robot_state() in DOCK_SERVICE_STATES and self.robot.in_returning == 0
                and type(self._pause_map) is int and type(self.robot.map_flag) is int
                and self.robot.map_flag == self._pause_map and self._sample_after(seen, seen)):
            self.note_return_completed()
            self._reset_departure_settle()
        if (self._dock_revoked_at is not None
                and self.robot_state() in ('charging', 'charging_complete')
                and getattr(self.robot, 'docked', False) is True
                and self._sample_after(None, self._dock_revoked_at)):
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

    def watch_return(self, pause, *, interrupted=False):
        """Reserve one protective pause even during an outstanding resume/charge RPC."""
        if self._protecting_return is not None and not self._protecting_return.done():
            return self._protecting_return
        if self._return_dispatch is None:
            return None
        # The coordinator publishes charging before app_resume returns. Keep
        # this dispatch alive until _finish_return checks the actual arrival.
        if ((self._manual_return_dispatch is not None or self._return_seen_at is not None)
                and self.robot_docked() and self._sample_after(*self._return_dispatch)):
            self.note_return_completed()
            return None
        if interrupted:
            self._return_fault = 'return_context_lost'
        if self._return_fault is None:
            return None
        reason = self._return_fault
        self._return_dispatch = None
        self.hold_at_door(reason)
        self._protecting_return = asyncio.create_task(self.pause_and_hold(pause, reason, self._command_epoch))
        return self._protecting_return

    async def brake_robot(self, pause, epoch: int, *, released=False) -> bool:
        """One emergency stop. Never borrow the main trip's pause or resume state."""
        if epoch != self._command_epoch:
            return False
        before = getattr(self.robot, 'sample_id', None)
        floor = getattr(self.robot, 'map_flag', None)
        # A resume can be in flight while the last poll still says paused.
        if not released and self.robot_state() == 'paused' and self.robot.fresh:
            return True
        sent, deadline = self.utc(), self.clock() + self.PAUSE_CONFIRM_TIMEOUT_SECONDS
        read = getattr(self, 'read_protection_status', None)
        try:
            async with asyncio.timeout(self.PAUSE_CONFIRM_TIMEOUT_SECONDS) as window:
                def check_sample() -> bool | None:
                    """Only None permits waiting for another status sample."""
                    self.refresh()
                    if epoch != self._command_epoch or self.clock() >= deadline or window.expired():
                        return False
                    if self.robot_state() == 'paused' and self._sample_after(before, sent):
                        return (type(floor) is int and self.robot.map_flag == floor
                                and type(self.robot.map_flag) is int and epoch == self._command_epoch)
                    return None

                try:
                    await pause()
                except Exception:
                    _LOGGER.warning('Protective pause reply lost, checking status', exc_info=True)
                for attempt in range(self.PAUSE_CONFIRM_MAX_READS):
                    if (confirmed := check_sample()) is not None:
                        return confirmed
                    if read is not None:
                        await read()
                        if (confirmed := check_sample()) is not None:
                            return confirmed
                    if attempt + 1 < self.PAUSE_CONFIRM_MAX_READS:
                        await self.sleep(self.PAUSE_CONFIRM_POLL_SECONDS)
        except Exception:
            _LOGGER.warning('Protective pause unconfirmed', exc_info=True)
        return False

    async def pause_and_hold(self, pause, reason, epoch):
        """The door watcher has no passage lock and cannot own a pause."""
        confirmed = await self.brake_robot(pause, epoch, released=True)
        if epoch == self._command_epoch:
            self.hold_at_door(reason if confirmed else 'pause_not_confirmed')

    async def check_return_watch(self, pause):
        task = self.watch_return(pause)
        if task is not None:
            await asyncio.shield(task)
        if self._return_fault:
            raise GarageControlError(self.last_error or self._return_fault)

    def manual_return_waiting(self) -> bool:
        """Hold the passage until a poll begun after dispatch proves docking."""
        if self._manual_return_dispatch is None:
            return False
        previous, sent_at = self._manual_return_dispatch
        if self.robot_docked() and self._sample_after(previous, sent_at):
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

    def require_docked_clearance(self, *, use_saved_sweep: bool = False) -> None:
        reason = 'dock_clearance_unverified'
        check = self.sweep_docked_clearance if use_saved_sweep else self.docked_clearance
        if self.robot_docked() and check is not None:
            reason = check()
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

    def _protection_age(self) -> float:
        protection = self.close_protection
        if (protection is None and self.stop_door is not None and self.supports_stop()
                and self.binding.get('open_source') == self.binding.get('close_source') == 'contact'
                and self.binding.get('open_contact') != self.binding.get('close_contact')):
            # The coordinator also enforces its own map expiry. Never bridge a
            # gap longer than the entire observation window on endpoint contacts.
            return DEPARTURE_CLOSE_SETTLE_SECONDS
        if protection is not None and self.stop_door is not None:
            try:
                age = protection.max_age(DEPARTURE_CLOSE_ABORT_DISTANCE_MM)
                if age > 0:
                    return age
            except Exception:
                _LOGGER.exception('Garage braking evidence unavailable')
        raise GarageControlError('close_protection_unverified')

    def _outside_clear(self, mode: str, age: float, *, moving: bool = False) -> bool:
        sample = getattr(self.robot, 'position_sample', None)
        distance = self._departure_distance()
        if distance is not None and self.close_protection is not None:
            distance -= self.close_protection.uncertainty_mm
        if moving and (self.is_on_the_way_back()
                       or getattr(self.robot, 'outside_danger_zone', None) is False
                       or (distance is not None and distance < DEPARTURE_CLOSE_ABORT_DISTANCE_MM)):
            raise GarageControlError('close_aborted_robot_approaching')
        active = mode == 'departure'
        if (not self.robot_outside() or self.is_on_the_way_back()
                or not valid_sample(self.robot, self.utc(), age)
                or (sample.x, sample.y) != self.contained_position()
                or self.robot.task_active is not active
                or (active and (not self.task_in_progress
                                or self.binding.get('task_door_mode') == 'hold_open'
                                or self.robot_state() not in ACTIVE_CLEANING_STATES))
                or (not active and (self.robot_state() != 'idle' or self.task_in_progress))
                or distance is None):
            return False
        if active and not self._window.accept_reference(getattr(self.robot, 'departure_reference', None)):
            return False
        return moving or distance >= DEPARTURE_CLOSE_MIN_DISTANCE_MM

    def _check_close(self, mode, epoch, protection, *, moving=False, wait_for_dock=None) -> None:
        self.refresh()
        if self._return_during_close:
            raise GarageControlError('close_aborted_robot_approaching')
        if (self.held_at_door or epoch != self._command_epoch or self.manual_return_waiting()
                or protection is not self.close_protection):
            raise GarageControlError('return_context_lost')
        reason = self.door_blocked_reason()
        if reason or not self.close_allowed():
            raise GarageControlError(reason or 'close_not_allowed')
        age = self._protection_age()
        if mode == 'dock':
            if not self.robot_docked() or self.task_running():
                sampled = getattr(self.robot, 'sample_utc', None)
                _LOGGER.warning(
                    'Garage dock close lost confirmation: moving=%s state=%s fresh=%s '
                    'sample_age_s=%s revoked=%s task=%s',
                    moving, self.robot_state(), self.robot.fresh,
                    None if sampled is None else round(self.utc() - sampled, 3),
                    self._dock_revoked_at is not None, self.task_running())
                raise GarageControlError('close_aborted_position_lost' if moving else 'dock_clearance_unverified')
            if wait_for_dock is not None and wait_for_dock():
                raise GarageControlError('dock_sample_pending')
            self.require_docked_clearance(use_saved_sweep=cabinet_configured(self.binding))
        elif not self._outside_clear(mode, age, moving=moving):
            if moving:
                sample = getattr(self.robot, 'position_sample', None)
                _LOGGER.warning(
                    'Garage close lost position: mode=%s state=%s fresh=%s trusted=%s '
                    'outside=%s task=%s requested_at=%s valid=%s',
                    mode, self.robot_state(), self.robot.fresh, self.robot.position_trusted,
                    self.robot.outside_danger_zone, self.robot.task_active,
                    getattr(sample, 'requested_at', None), valid_sample(self.robot, self.utc(), age))
            raise GarageControlError('close_aborted_position_lost' if moving else 'position_unverifiable')
        elif not moving and (self.robot.position_sample != self._window.last
                             or (mode == 'departure' and not self.robot.departure_map_ready)):
            raise GarageControlError('position_unverifiable')

    async def _collect_idle(self, epoch: int, protection: CloseProtection | None) -> None:
        """Consume only future background samples. Do not bypass map rate limits."""
        started = self.utc()
        deadline = self.clock() + float(self.binding.get('operation_timeout_seconds', 90))
        previous = self.robot.position_sample
        self._reset_departure_settle()
        while self.clock() < deadline:
            await self.sleep(POLL_SECONDS)
            self.refresh()
            if epoch != self._command_epoch or protection is not self.close_protection:
                raise GarageControlError('return_context_lost')
            if (self.held_at_door or self.is_on_the_way_back() or self.task_in_progress
                    or self.robot_state() != 'idle' or self.task_running()
                    or self.door_blocked_reason() or not self.close_allowed()
                    or not self.open_confirmed() or self.clock() >= deadline):
                break
            age = self._protection_age()
            sample = self.robot.position_sample
            if sample is None or sample == previous or sample.requested_at.timestamp() < started:
                if self._window.last is not None:
                    break
                continue
            if not self._outside_clear('idle', age):
                break
            if self._window.observe(sample, age, DEPARTURE_CLOSE_SETTLE_SECONDS, DEPARTURE_CLOSE_MIN_SAMPLES):
                return
        raise GarageControlError('position_unverifiable')

    async def _brake_close(self, protection, epoch: int) -> bool:
        stopped = False
        try:
            if protection is None:
                # STOP on this door releases the clutch at rest. Neither an
                # acknowledged close nor two inactive contacts proves motion.
                observed = self.door_observation()
                if (epoch == self._command_epoch and self.close_protection is None
                        and self.supports_stop() and observed.get('closing') is True
                        and not observed.get('restored')
                        and all(observed.get(f'{side}_contact') in ('on', 'off')
                                and observed[f'{side}_contact'] != self.binding[f'{side}_contact_state']
                                for side in ('open', 'close'))):
                    async with asyncio.timeout(self.PAUSE_CONFIRM_TIMEOUT_SECONDS):
                        await self.stop_door()
                return False  # A service acknowledgement cannot certify a hold.
            if (protection is self.close_protection and protection.verified() is True
                    and protection.moving() is True and protection.held() is False):
                async with asyncio.timeout(protection.reaction_s):
                    await self.stop_door()
                    stopped = protection.held() is True and protection.moving() is False
        except Exception:
            _LOGGER.exception('Protective stop could not be verified')
        return stopped

    async def _pause_close(self, pause, reason: str, epoch: int) -> bool:
        if pause is not None and not self.robot_docked() and self.robot_state() != 'paused':
            before, sent = getattr(self.robot, 'sample_id', None), self.utc()
            deadline = self.clock() + self.PAUSE_CONFIRM_TIMEOUT_SECONDS
            try:
                async with asyncio.timeout(self.PAUSE_CONFIRM_TIMEOUT_SECONDS) as window:
                    await pause()
                    # The first status read can lag the command. Reuse the
                    # rate-limited local status slot without resending pause.
                    for _ in range(self.PAUSE_CONFIRM_MAX_READS):
                        self.refresh()
                        remaining = deadline - self.clock()
                        if epoch != self._command_epoch or window.expired() or remaining <= 0:
                            break
                        if self.robot_state() == 'paused' and self._sample_after(before, sent):
                            return True
                        if self.dock_status_read_due and (read := self.dock_status_read_due()):
                            await read()
                            continue
                        await self.sleep(min(self.PAUSE_CONFIRM_POLL_SECONDS, remaining))
            except Exception:
                _LOGGER.exception('Protective pause could not be verified')
            _LOGGER.error('Robot pause unconfirmed after %s', reason)
            return False
        return True

    async def _protect_close(self, protection, pause, reason: str, epoch: int) -> None:
        """Do not wait for a door RPC to finish before pausing an approaching robot."""
        stopped, paused = await asyncio.gather(
            self._brake_close(protection, epoch), self._pause_close(pause, reason, epoch))
        _LOGGER.warning('Garage close interrupted: cause=%s stop_verified=%s pause_safe=%s', reason, stopped, paused)
        if not paused:
            self.hold_at_door('pause_not_confirmed')
        elif not stopped:
            self.hold_at_door('close_stop_unverified')

    async def close_door(self, *, departure=False, finishing=False, pause=None, wait_for_dock=None) -> None:
        """Manual and automatic closes share dispatch and continuous monitoring."""
        self.refresh()
        if self.held_at_door or self.manual_return_waiting() or self._closing:
            raise GarageControlError('return_continue_required')
        reason = self.door_blocked_reason()
        if reason or not self.close_allowed():
            raise GarageControlError(reason or 'close_not_allowed')
        if self.closed_confirmed():
            self.phase = 'idle'
            self.last_error = None
            return
        epoch, protection = self._command_epoch, self.close_protection
        if departure:
            mode = 'departure'
        else:
            # A lost dock during task completion must never fall through to idle closing.
            mode = 'dock' if finishing or self.robot_docked() else 'idle'
        if mode == 'idle' and (self.robot_state() != 'idle' or self.task_running()
                               or self.task_in_progress or not self.robot_outside()):
            raise GarageControlError('position_unverifiable')
        self._protection_age()
        self._return_during_close = False
        self._closing = True
        self.collecting_close_position = True
        sent = False
        dock_context = None

        async def dispatch():
            nonlocal sent, dock_context
            self._check_close(mode, epoch, protection, wait_for_dock=wait_for_dock)
            if (not self.open_confirmed() or self._cover_moving
                    or (protection is not None and protection.moving() is not False)):
                raise GarageControlError('open_not_confirmed')
            self.phase = 'closing'
            self.evidence.invalidate('closing')
            if finishing and mode == 'dock' and cabinet_configured(self.binding):
                dock_context = (self.robot.map_flag, self.binding.copy())
            sent = True
            await self.move_door('close')

        command = dock_read = None
        try:
            if mode == 'idle':
                await self._collect_idle(epoch, protection)
            if mode == 'dock' and self.dock_status_read_due and (read := self.dock_status_read_due()):
                # Before dispatch, a late read must pass all the normal checks again.
                try:
                    async with asyncio.timeout(self.PAUSE_CONFIRM_TIMEOUT_SECONDS):
                        await read()
                except Exception as err:
                    raise GarageControlError('dock_clearance_unverified') from err
            deadline = self.clock() + float(self.binding.get('operation_timeout_seconds', 90))
            command = asyncio.create_task(dispatch())
            await asyncio.sleep(0)
            while True:
                if command.done():
                    command.result()
                self._check_close(mode, epoch, protection, moving=True)
                if mode == 'dock' and self.dock_status_read_due:
                    if dock_read is not None and dock_read.done():
                        try:
                            dock_read.result()
                        except Exception as err:
                            raise GarageControlError('close_aborted_position_lost') from err
                        dock_read = None
                    if dock_read is None and not self.closed_confirmed() and (read := self.dock_status_read_due()):
                        # Never block the independent 200 ms protection loop on an RPC.
                        dock_read = asyncio.create_task(read())
                if self.closed_confirmed():
                    if command.done():
                        self.last_error = None
                        self.phase = 'idle'
                        return
                elif protection is not None and protection.moving() is not True:
                    raise GarageControlError('close_stop_unverified')
                if self.clock() >= deadline:
                    raise GarageControlError('close_not_confirmed')
                await self.sleep(POLL_SECONDS)
                if not command.done():
                    await asyncio.sleep(0)
        except (Exception, asyncio.CancelledError) as err:
            reason = getattr(err, 'reason', None) or 'door_command_failed'
            if sent:
                if epoch != self._command_epoch:
                    reason = 'return_context_lost'
                # Register before yielding. A repeated cancellation must not let a
                # new operator use the lock while the brake is still in flight.
                self.close_interrupted = True
                self.hold_at_door(reason)
                brake = asyncio.create_task(self._protect_close(
                    protection, pause or self.protective_pause, reason, epoch))
                cancelled = False
                while not brake.done():
                    try:
                        await asyncio.shield(brake)
                    except asyncio.CancelledError:
                        cancelled = True
                brake.result()
                if cancelled:
                    raise asyncio.CancelledError
                # The final brake error alone cannot identify the original fault.
                if (dock_context is not None and reason == 'close_aborted_position_lost'
                        and epoch == self._command_epoch and not self._return_during_close
                        and self.last_error in ('close_stop_unverified', 'pause_not_confirmed')):
                    # Keep the incident identity independent of which brake failed.
                    self.dock_close_loss = (*dock_context, self.utc(), self.last_error)
                reason = self.last_error
            if isinstance(err, asyncio.CancelledError):
                raise
            raise GarageControlError(reason) from err
        finally:
            if dock_read is not None:
                dock_read.cancel()
                await asyncio.gather(dock_read, return_exceptions=True)
            if command is not None and not command.done():
                command.cancel()
                await asyncio.gather(command, return_exceptions=True)
            self._closing = False
            self.collecting_close_position = False
            self._reset_departure_settle()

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

    def _reset_departure_settle(self) -> None:
        self._window = PositionWindow()

    def _departure_distance(self) -> float | None:
        if self.departure_distance_mm is None:
            return None
        try:
            value = self.departure_distance_mm()
        except Exception:  # noqa: BLE001 - unreadable distance must refuse closing
            return None
        if type(value) not in (int, float) or not math.isfinite(value):
            return None
        return float(value)

    async def update_after_departure(
        self, *, pause: Callable[[], Awaitable[Any]] | None = None,
    ) -> bool:
        """Never grant departure from a repeated status or an unbounded map age."""
        self.refresh()
        if not self.automatic_close():
            self._reset_departure_settle()
            return False
        if (self.binding.get('task_door_mode') == 'hold_open' or self.held_at_door
                or self.is_on_the_way_back() or not self.task_in_progress):
            self._reset_departure_settle()
            return False
        if self.closed_confirmed():
            self._reset_departure_settle()
            self.phase = 'closed_outside'
            return True
        if self.robot_state() not in ACTIVE_CLEANING_STATES or not self.robot_outside():
            self._reset_departure_settle()
            return False
        try:
            age = self._protection_age()
            if not self._outside_clear('departure', age):
                self._reset_departure_settle()
                return False
            if not self._window.observe(self.robot.position_sample, age,
                                        DEPARTURE_CLOSE_SETTLE_SECONDS, DEPARTURE_CLOSE_MIN_SAMPLES,
                                        reference=getattr(self.robot, 'departure_reference', None)):
                return False
            if not self.robot.departure_map_ready:
                return False
            await self.close_door(departure=True, pause=pause)
        except GarageControlError as err:
            self._reset_departure_settle()
            if (err.reason == 'position_unverifiable' and not self.close_interrupted
                    and not self.held_at_door and self.open_confirmed() and not self._cover_moving
                    and self.robot_state() in ACTIVE_CLEANING_STATES and not self.is_on_the_way_back()):
                # No close was dispatched. Observe another complete interval.
                return False
            if not self.held_at_door:
                self.last_error = err.reason
                self.phase = 'blocked'
            return True
        self.phase = 'closed_outside'
        return True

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

    async def _confirm_pause(self, return_deadline: float | None = None) -> bool:
        """Wait until the robot's own status says it is paused.

        Returns whether the pause was observed. The caller must not move the door
        on a ``False``, and must not resume the robot either: a robot whose stop
        cannot be seen may still be driving, and a resume would send it at a door
        that was never opened. Stopping is inconvenient; driving into a door is
        damage, and those are not exchangeable.

        Waiting at all is the fix for 2026-11-08 15:19:49, where a single lagging
        sample was read as "the pause failed" while the robot had in fact stopped.
        """
        deadline = (self.clock() + self.PAUSE_CONFIRM_TIMEOUT_SECONDS
                    if return_deadline is None else return_deadline)
        max_reads = self.PAUSE_CONFIRM_MAX_READS if return_deadline is None else self.RETURN_PAUSE_MAX_READS
        for _ in range(max_reads):
            if return_deadline is not None and self.clock() >= deadline:
                return False
            push = self._return_pause_push
            if push is not None:
                push.clear()
            if self.phase == 'pausing_return' and self.read_return_status is not None:
                await self.read_return_status()
            if self._pause_epoch != self._command_epoch:
                raise GarageControlError(self._pause_loss_reason)
            self.refresh()
            if return_deadline is not None and self.clock() >= deadline:
                return False
            if push is not None and push.is_set():
                # The coordinator can queue or retry GET_STATUS internally. Use
                # its actual request start, not the time this coroutine entered.
                started = getattr(self.robot, 'sample_started_utc', None)
                push_at = self.return_pause_timing['push_at']
                if push_at is None or not isinstance(started, (int, float)) or not started > push_at:
                    continue
            if (self.robot_state() == 'paused'
                    and (self._pause_started is None or self._sample_after(
                        self._pause_before, self._pause_started))):
                return True
            # Only count active reads after the pause acknowledgment. The runtime
            # verifies each request's start, sample identity and floor.
            if (self._idle_return_reads is not None and self.read_return_status is not None
                    and self.phase == 'pausing_return' and self.robot_state() == 'idle'):
                self._idle_return_reads += 1
                if self._idle_return_reads == 2:
                    return True
            remaining = deadline - self.clock()
            if remaining <= 0:
                return False
            delay = min(self.PAUSE_CONFIRM_POLL_SECONDS, remaining)
            if push is None or self.read_return_status is None:
                await self.sleep(delay)
            else:
                try:
                    async with asyncio.timeout(delay):
                        await push.wait()
                except TimeoutError:
                    pass  # The regular status poll is due.
        return False

    def _sample_after(self, previous: Any, sent_at: float, *, resume_status: ResumeConfirmation | None = None) -> bool:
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

    def hold_at_door(self, reason: str) -> None:
        self.dock_close_loss = None
        self.fault_utc = self.utc()
        self.held_at_door = True
        self.phase = 'held_at_door'
        self.last_error = reason

    def observe_reset_endpoint(self) -> None:
        """Observe without treating a stale pause permit as a new incident."""
        self.robot = self.robot_observation()
        self.state = self._observe_door()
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

    def cancel_return(self) -> None:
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
        self._reset_departure_settle()
        if (return_unfinished or self.held_at_door
                or self.phase in ('pausing_return', 'opening', 'resuming_return')):
            self.hold_at_door('return_context_lost')

    async def pause_for_passage(
        self, pause: Callable[[], Awaitable[Any]], *, phase: str = 'pausing_return',
    ) -> None:
        self.refresh()
        self._pause_before = getattr(self.robot, 'sample_id', None)
        self._pause_started = self.utc()
        self._pause_epoch = self._command_epoch
        self._return_pause = phase == 'pausing_return'
        self._pause_loss_reason = 'return_context_lost'
        self._pause_owned = False
        self._pause_pending = True
        self._pause_seen = False
        self._pause_map = getattr(self.robot, 'map_flag', None)
        self.phase = phase
        deadline = None
        timing: dict[str, float | None] | None = None
        if self._return_pause:
            self._return_pause_command = pause
            deadline = self.clock() + self.RETURN_PAUSE_TIMEOUT_SECONDS
            self.return_pause_deadline = deadline
            self._return_pause_push = asyncio.Event()
            self.return_pause_timing = timing = {
                'sent_at': self._pause_started, 'ack_at': None, 'push_at': None, 'confirmed_at': None,
            }
        timeout = asyncio.timeout(self.RETURN_PAUSE_TIMEOUT_SECONDS if self._return_pause else None)
        try:
            async with timeout:
                try:
                    await pause()
                except PauseReplyLost:
                    if timing is None or self.read_return_status is None or self._idle_return_reads is not None:
                        raise
                else:
                    if timing is not None:
                        timing['ack_at'] = self.utc()
                if self._pause_epoch != self._command_epoch:
                    raise GarageControlError(self._pause_loss_reason)
                confirmed = await self._confirm_pause(deadline)
            if self._pause_epoch != self._command_epoch:
                raise GarageControlError(self._pause_loss_reason)
            if not confirmed:
                self.hold_at_door('pause_not_observed')
                raise GarageControlError('pause_not_observed')
            self._pause_owned = self.robot_state() == 'paused'
            if self._pause_owned and timing is not None and self.read_return_status is not None:
                timing['confirmed_at'] = self.utc()
        except GarageControlError:
            raise
        except Exception as err:
            if timeout.expired():
                self.hold_at_door('pause_not_observed')
                raise GarageControlError('pause_not_observed') from err
            # The pause RPC may have reached the robot even when its reply is lost.
            raise GarageControlError('return_command_failed') from err
        finally:
            self._pause_pending = False
            self._return_pause_push = None
            self.return_pause_deadline = None

    def passage_context_valid(self) -> bool:
        """A read or door action belongs only to our still-observed pause."""
        self.refresh()
        return (self._pause_owned and self._pause_epoch == self._command_epoch
                and self.robot_state() == 'paused'
                and getattr(self.robot, 'fresh', False) is True)

    def require_passage_clearance(self) -> None:
        """Recheck the owned pause and prepared geometry before each action."""
        if not self.passage_context_valid():
            reason = self._pause_loss_reason
        else:
            reason = self.passage_clearance()
        if reason is not None:
            self.hold_at_door(reason)
            raise GarageControlError(reason)

    async def recheck_return_clearance(self) -> None:
        """After map I/O or door travel, acquire new pause evidence before acting."""
        if not self._pause_owned or self._pause_epoch != self._command_epoch:
            raise GarageControlError(self._pause_loss_reason)
        if self.read_return_status is not None:
            await self.read_return_status()
        self.require_passage_clearance()

    async def continue_return(self, *, resume: Callable[[], Awaitable[Any]]) -> None:
        """An explicit retry; neither reset nor a new position can call this."""
        self.refresh()
        if not self.return_in_progress or not self._pause_owned or self._return_pause_command is None:
            raise GarageControlError('return_context_lost')
        await self._finish_return(resume)

    def _require_return_pause(self) -> None:
        if not self.passage_context_valid():
            raise GarageControlError(self._pause_loss_reason)
        if self.check_return_binding is not None:
            self.check_return_binding()

    def _require_idle_return(self) -> None:
        self.refresh()
        if self._pause_epoch != self._command_epoch or self._idle_return_reads != 2:
            raise GarageControlError(self.door_blocked_reason() or 'return_context_lost')
        self.check_return_binding()

    async def reconfirm_idle_return(self) -> None:
        """Repeat open only on a continuously open door. Never authorize resume."""
        self._require_idle_return()
        self.phase = 'opening'
        await self.move_door('open')
        self._require_idle_return()
        await self.read_return_status()
        self._require_idle_return()

    async def _wait_for_resume(self) -> None:
        """Count door travel towards the minimum time since confirmed pause."""
        deadline = self._auto_resume_after
        if deadline is None:
            raise GarageControlError('return_context_lost')
        for _ in range(self.PAUSE_CONFIRM_MAX_READS):
            self.refresh()
            if not self._pause_owned or self._pause_epoch != self._command_epoch:
                raise GarageControlError(self._pause_loss_reason)
            remaining = deadline - self.clock()
            if remaining <= 0:
                return
            await self.sleep(min(POLL_SECONDS, remaining))
        raise GarageControlError('pause_not_observed')

    async def open_return_passage(self, *, automatic: bool = False) -> None:
        """Both return commands require one new open and a post-open check."""
        if self.timed_return:
            self.evidence.invalidate('new_return')
        self.refresh()
        already_open = self.open_confirmed()
        if self.wait_return_endpoint is not None:
            already_open = await self.wait_return_endpoint()
        if not already_open:
            if self.prepare_passage_clearance is not None:
                await self.prepare_passage_clearance()
            if self.wait_return_endpoint is not None:
                await self.wait_return_endpoint(recheck=self.recheck_return_clearance)
            else:
                await self.recheck_return_clearance()
        self._require_return_pause()
        if already_open and not self.open_confirmed():
            raise GarageControlError('open_not_confirmed')
        await self.open_door(continuing_return=True)
        self._watch_open_before_resume = automatic
        try:
            if automatic:
                await self._wait_for_resume()
            if not already_open:
                await self.recheck_return_clearance()
            elif self.read_return_status is not None:
                await self.read_return_status()
            self._require_return_pause()
            if not self.return_open():
                raise GarageControlError(self.door_blocked_reason() or 'open_not_confirmed')
        finally:
            self._watch_open_before_resume = False

    def arrived_after_resume(self, dispatch, direct: ResumeConfirmation | None) -> bool:
        """A fast dock visit can skip the first returning poll after app_resume."""
        robot = self.robot
        return (
            dispatch is not None and self._return_dispatch is dispatch
            and self._manual_return_dispatch is None and self._return_seen_at is None
            and self.task_in_progress and self.return_in_progress and not self.return_completed
            and self._pause_epoch == self._command_epoch and self._return_fault is None
            and self.return_open() and self.open_confirmed() and self.state.open.source in ('contact', 'position')
            and (self.robot_state() in ('charging', 'charging_complete') or self.robot_state() in DOCK_SERVICE_STATES)
            and getattr(robot, 'in_returning', None) == 0
            and type(self._pause_map) is int and type(robot.map_flag) is int
            and type(getattr(robot, 'sample_map_flag', None)) is int
            and robot.sample_map_flag == robot.map_flag == self._pause_map
            and self._sample_after(*dispatch, resume_status=direct)
        )

    async def _finish_return(self, resume: Callable[[], Awaitable[Any]]) -> None:
        try:
            await self.open_return_passage(automatic=True)
            previous = getattr(self.robot, 'sample_id', None)
            sent_at = self.utc()
            self.phase = 'resuming_return'
            self._pause_owned = False  # the permission is consumed even if resume fails
            self._unexpected_resume_sample = False
            self._return_dispatch = (previous, sent_at)
            dispatch = self._return_dispatch
            result = await resume()
            direct = result if isinstance(result, ResumeConfirmation) else None
            deadline = self.clock() + self.PAUSE_CONFIRM_TIMEOUT_SECONDS
            for _ in range(self.PAUSE_CONFIRM_MAX_READS):
                self.refresh()
                await self.check_return_watch(self._return_pause_command)
                if self._unexpected_resume_sample:
                    raise GarageControlError('return_robot_moved')
                if self.arrived_after_resume(dispatch, direct):
                    if self.check_return_binding is not None:
                        self.check_return_binding()
                    self.note_return_completed()
                    self._reset_departure_settle()
                    self.held_at_door = False
                    self.last_error = None
                    return
                if (self.robot_state() != 'paused' and not self.is_returning()
                        and self._sample_after(previous, sent_at, resume_status=direct)):
                    raise GarageControlError('return_robot_moved')
                if (self._pause_epoch == self._command_epoch
                        and self.is_returning() and self._sample_after(previous, sent_at, resume_status=direct)):
                    self._return_seen_at = self.robot.sample_id
                    self.held_at_door = False
                    self.last_error = None
                    return
                if self.clock() >= deadline:
                    break
                await self.sleep(self.PAUSE_CONFIRM_POLL_SECONDS)
            raise GarageControlError('resume_not_observed')
        except Exception as err:
            reason = getattr(err, 'reason', None) or 'return_command_failed'
            self.hold_at_door(reason)
            raise GarageControlError(reason) from err

    async def update_returning(
        self,
        *,
        pause: Callable[[], Awaitable[Any]],
        resume: Callable[[], Awaitable[Any]],
    ) -> None:
        """Pause, open, resume -- in that order, each step observed.

        The order is not stylistic. The robot may be sitting close to the dock
        when it decides to go home, and the door swings toward the opening; a
        door told to move while the robot is still driving is a collision. So the
        stop is confirmed first, the door is opened and confirmed second, and only
        then is the robot released to drive through.

        Every step waits for its own evidence. Reading the status once and calling
        that "the pause failed" is how 2026-11-08 15:19:49 went wrong: the sample
        in hand was the one taken before the command, the robot was in fact
        stopped, and the sequence gave up with the door shut and the robot paused.
        """
        self.refresh()
        if self.held_at_door or not self.is_returning():
            return
        if self._return_dispatch is not None:
            await self.check_return_watch(pause)
            return
        self.note_return_latched()
        try:
            await self.pause_for_passage(pause)
            self._auto_resume_after = self.clock() + self.RETURN_RESUME_SETTLE_SECONDS
            await self._finish_return(resume)
        except Exception as err:
            reason = getattr(err, 'reason', None) or 'return_command_failed'
            self.hold_at_door(reason)
            raise GarageControlError(reason) from err

    async def sequence_finished(self, *, wait_for_dock: Callable[[], bool] | None = None) -> bool:
        """Advance one running clean. Returns whether the sequence is over.

        The rules, in order. Only the states that matter are listed; anything else does
        nothing at all.

        1. A dock visit with work pending requires a continuously open door.
           Lost clearance is handled by the independent safety brake.
        2. A task is running but the robot is elsewhere: do nothing. It is working, and
           closing behind it belongs to ``update_after_departure``.
        3. No task, robot docked, door open: the clean is over; close the door.
        4. No task, robot docked, door closed: already finished.
        5. No task, robot away from the dock: not over yet; it is still driving home.
        """
        # Read reality before deciding. Every other entry point refreshes first; without
        # it this answered from whatever the last caller happened to leave in the
        # snapshot, which is how a robot reported as cleaning was once mistaken for one
        # that had finished.
        self.refresh()
        if self.held_at_door or self.manual_return_waiting():
            return False
        if not self.task_in_progress:
            # No clean of ours is running, so this table does not apply at all: the door
            # belongs to the household, whatever position it is in.
            return False

        if self.robot_docked():
            # The robot is home. Whatever happened before, it is no longer on its way
            # in, so the latch is released and the door is the clean's to close.
            self.note_return_completed()

        if self.task_running() or self.robot_state() in DOCK_SERVICE_STATES:
            if ((self.robot_docked() or self.robot_state() in DOCK_SERVICE_STATES)
                    and not self.open_confirmed()):
                # Standalone controller fallback. Never reopen on a lost endpoint.
                self.hold_at_door('dock_service_open_lost')
            return False

        if not self.robot_docked():
            # Rule 5: still on its way home.
            return False

        if self.closed_confirmed():
            # Rule 4: finished, and the door is already shut.
            self.task_in_progress = False
            self.phase = 'idle'
            return True
        reason = self.door_blocked_reason()
        if reason is not None:
            # Cannot read the door. Do not act on a guess; the sequence ends anyway so
            # a stuck sensor cannot keep a caller blocked for hours.
            self.last_error = reason
            self.phase = 'blocked'
            self.task_in_progress = False
            return True
        # Rule 3: the clean is over and the door it used is still open.
        if not self.automatic_close():
            self.task_in_progress = False
            self.phase = 'idle'
            return True
        try:
            if wait_for_dock is not None and wait_for_dock():
                return False
            await self.close_door(finishing=True, wait_for_dock=wait_for_dock)
        except GarageControlError as err:
            if err.reason == 'dock_sample_pending' and not self.close_interrupted:
                return False
            self.last_error = err.reason
            self.phase = 'blocked'
            self.task_in_progress = False
            return True
        self.task_in_progress = False
        self.phase = 'idle'
        return True
