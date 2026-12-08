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
from typing import Any

from .door_evidence import DoorEvidence, DoorState

_LOGGER = logging.getLogger(__name__)

#: Robot states in which it is driving home and needs the door open.
RETURNING_STATES = frozenset({'returning_home', 'docking', 'going_to_wash_the_mop'})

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
        self.clock = clock
        self.sleep = sleep
        self.utc = utc
        self.passage_clearance = passage_clearance or (lambda: 'position_unverifiable')
        self.prepare_passage_clearance = prepare_passage_clearance
        self.read_return_status = read_return_status
        self.departure_distance_mm = departure_distance_mm
        self.stop_door = stop_door
        self._departure_clear_since: float | None = None
        self._departure_clear_samples: set[Any] = set()
        self._return_pause = False
        self._pause_loss_reason = 'return_context_lost'
        self.held_at_door = False
        self._pause_owned = False
        self._pause_pending = False
        self._pause_seen = False
        self.return_pause_observation = 0
        self._pause_map: Any = None
        self._dock_revoked_at: float | None = None
        self._pause_started: float | None = None
        self.return_pause_timing: dict[str, float | None] | None = None
        self._return_pause_push: asyncio.Event | None = None
        self._pause_before: Any = None
        self._command_epoch = 0
        self._pause_epoch = -1
        self._manual_return_dispatch: tuple[Any, float] | None = None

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

    def observe_live_status(self, state: str, map_flag: Any) -> None:
        """Revoke on movement or map changes; never grant pause ownership."""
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
        self.return_in_progress = True
        self.return_completed = False

    def note_return_completed(self) -> None:
        """Mark that the robot is home again, so the door is no longer its way in."""
        self.return_completed = True

    def begin_manual_return(self) -> None:
        """Latch before dispatch, with a new dock observation required."""
        self._pause_owned = False
        self._manual_return_dispatch = (getattr(self.robot, 'sample_id', None), self.utc())
        self.note_return_latched()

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

        ``robot_outside()`` is still the gate, and it is checked against the
        robot's **current** position: a robot inside the danger zone is never
        "arrived", whatever state it reports. That is the check that decides
        whether a door may be closed, and it cannot be satisfied by a waypoint.

        ``target`` is accepted for call-site compatibility and for
        ``controlled_exit_arrival_offset``; it does not decide arrival.
        """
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

    async def open_door(self, *, continuing_return: bool = False) -> None:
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
        if self.open_confirmed():
            self.task_in_progress = True
            self.phase = 'outside'
            self.last_error = None
            return
        if not self.robot_docked():
            self.require_passage_clearance()
        self.phase = 'opening'
        try:
            self.evidence.invalidate('opening')
            await self.move_door('open')
            await self._wait_for('open')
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

    async def close_door(
        self,
        *,
        on_tick: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Close, but only when the evidence and the household allow it."""
        self.refresh()
        if self.held_at_door or self.manual_return_waiting():
            raise GarageControlError('return_continue_required')
        reason = self.door_blocked_reason()
        if reason is not None:
            self.phase = 'blocked'
            self.last_error = reason
            raise GarageControlError(reason)
        if not self.close_allowed():
            raise GarageControlError('close_not_allowed')
        if self.closed_confirmed():
            self.phase = 'idle'
            self.last_error = None
            return
        self.phase = 'closing'
        try:
            self.evidence.invalidate('closing')
            await self.move_door('close')
            await self._wait_for('close', on_tick=on_tick)
            self.last_error = None
        except GarageControlError:
            raise
        except Exception as err:  # noqa: BLE001
            self.phase = 'blocked'
            self.last_error = getattr(err, 'reason', None) or 'door_command_failed'
            raise GarageControlError(self.last_error) from err

    async def _wait_for(
        self,
        direction: str,
        *,
        on_tick: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Wait until the endpoint is confirmed, bounded by the operation timeout."""
        timeout = float(self.binding.get('operation_timeout_seconds', 90))
        deadline = self.clock() + timeout
        confirm = self.open_confirmed if direction == 'open' else self.closed_confirmed
        while True:
            self.refresh()
            if confirm():
                return
            if on_tick is not None:
                await on_tick()
                if confirm():
                    return
            if self.clock() >= deadline:
                raise GarageControlError(f'{direction}_not_confirmed')
            await self.sleep(0.2)

    # -- the reactive rules --------------------------------------------------

    def _reset_departure_settle(self) -> None:
        self._departure_clear_since = None
        self._departure_clear_samples.clear()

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

    def _departure_sample_key(self) -> Any:
        pos_id = getattr(self.robot, 'position_sample_id', None)
        if pos_id is not None:
            return pos_id
        return getattr(self.robot, 'sample_id', None)

    async def update_after_departure(
        self,
        *,
        pause: Callable[[], Awaitable[Any]] | None = None,
    ) -> bool:
        """Close behind a robot once it is actively cleaning well clear of the door.

        Never pauses a working robot just to close the door. Instead, waits until
        the robot is actively cleaning at least 1,500 mm clear of the door sweep
        (or danger zone) for 15 continuous seconds across distinct position
        samples, then closes while watching for any sudden approach or return.
        """
        self.refresh()
        if self.binding.get('task_door_mode') == 'hold_open':
            self._reset_departure_settle()
            return False
        if self.held_at_door or self.is_on_the_way_back():
            self._reset_departure_settle()
            return False
        if self.closed_confirmed():
            self._reset_departure_settle()
            self.phase = 'closed_outside'
            return True

        distance = self._departure_distance()
        sample_key = self._departure_sample_key()
        if (not self.robot_outside()
                or self.robot_state() not in ACTIVE_CLEANING_STATES
                or distance is None
                or distance < DEPARTURE_CLOSE_MIN_DISTANCE_MM
                or sample_key is None):
            self._reset_departure_settle()
            return False

        now = self.clock()
        if self._departure_clear_since is None or now < self._departure_clear_since:
            self._departure_clear_since = now
            self._departure_clear_samples = {sample_key}
            return False
        self._departure_clear_samples.add(sample_key)
        if (now - self._departure_clear_since < DEPARTURE_CLOSE_SETTLE_SECONDS
                or len(self._departure_clear_samples) < DEPARTURE_CLOSE_MIN_SAMPLES):
            return False

        blocked = self.door_blocked_reason()
        if blocked is not None or not self.close_allowed():
            self.last_error = blocked or 'close_not_allowed'
            self.phase = 'blocked'
            return True

        epoch = self._command_epoch

        async def abort_close(reason: str, *, pause_robot: bool) -> None:
            if self.stop_door is not None:
                try:
                    await self.stop_door()
                except Exception as err:  # noqa: BLE001 - still pause and hold
                    _LOGGER.warning('Could not stop closing door after %s: %s', reason, err)
            if pause_robot and pause is not None:
                try:
                    await pause()
                except Exception as err:  # noqa: BLE001 - still hold and alert
                    _LOGGER.warning('Could not pause robot after %s: %s', reason, err)
            self.hold_at_door(reason)
            raise GarageControlError(reason)

        async def watch_closing() -> None:
            if epoch != self._command_epoch:
                await abort_close('return_context_lost', pause_robot=False)
            if self.held_at_door:
                await abort_close(self.last_error or 'return_context_lost', pause_robot=False)
            current_distance = self._departure_distance()
            approaching = (
                self.is_returning()
                or self.is_on_the_way_back()
                or getattr(self.robot, 'outside_danger_zone', None) is False
                or (current_distance is not None and current_distance < DEPARTURE_CLOSE_ABORT_DISTANCE_MM)
            )
            if approaching:
                await abort_close('close_aborted_robot_approaching', pause_robot=True)

        self._reset_departure_settle()
        try:
            await self.close_door(on_tick=watch_closing)
        except GarageControlError as err:
            reason = 'return_context_lost' if epoch != self._command_epoch else err.reason
            if not self.held_at_door:
                if epoch != self._command_epoch and self.stop_door is not None:
                    try:
                        await self.stop_door()
                    except Exception as stop_err:  # noqa: BLE001
                        _LOGGER.warning('Could not stop closing door after %s: %s', reason, stop_err)
                self.hold_at_door(reason)
            return True

        if epoch != self._command_epoch:
            self.hold_at_door('return_context_lost')
            return True
        if not self.closed_confirmed():
            self.hold_at_door('close_not_confirmed')
            return True
        self.phase = 'closed_outside'
        return True

    #: Departure pause, later status rechecks and return resume keep their own window.
    PAUSE_CONFIRM_TIMEOUT_SECONDS = 5.0
    PAUSE_CONFIRM_POLL_SECONDS = 0.2
    # From dispatch of app_pause through the first verified return status.
    RETURN_PAUSE_TIMEOUT_SECONDS = 15.0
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

    def _sample_after(self, previous: Any, sent_at: float) -> bool:
        """A status request begun after the command, not an old in-flight poll."""
        sample = getattr(self.robot, 'sample_id', None)
        started = getattr(self.robot, 'sample_started_utc', None)
        return bool(
            getattr(self.robot, 'fresh', False) is True
            and isinstance(sample, (int, float)) and not isinstance(sample, bool)
            and math.isfinite(sample) and sample != previous
            and isinstance(started, (int, float)) and not isinstance(started, bool)
            and math.isfinite(started) and sent_at <= started <= sample <= self.utc()
        )

    def hold_at_door(self, reason: str) -> None:
        self.held_at_door = True
        self.phase = 'held_at_door'
        self.last_error = reason

    def cancel_return(self) -> None:
        """Revoke an in-flight permit before a user stop can race with resume."""
        return_unfinished = self.return_in_progress and not self.return_completed
        self._command_epoch += 1
        self._pause_owned = False
        self._pause_pending = False
        self._manual_return_dispatch = None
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
            deadline = self.clock() + self.RETURN_PAUSE_TIMEOUT_SECONDS
            self._return_pause_push = asyncio.Event()
            self.return_pause_timing = timing = {
                'sent_at': self._pause_started, 'ack_at': None, 'push_at': None, 'confirmed_at': None,
            }
        timeout = asyncio.timeout(self.RETURN_PAUSE_TIMEOUT_SECONDS if self._return_pause else None)
        try:
            async with timeout:
                await pause()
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
            self._pause_owned = True
            if timing is not None and self.read_return_status is not None:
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
        if not self.return_in_progress or not self._pause_owned:
            raise GarageControlError('return_context_lost')
        await self._finish_return(resume)

    async def _finish_return(self, resume: Callable[[], Awaitable[Any]]) -> None:
        try:
            if self.prepare_passage_clearance is not None:
                await self.prepare_passage_clearance()
            await self.recheck_return_clearance()
            await self.open_door(continuing_return=True)
            await self.recheck_return_clearance()
            if not self.open_confirmed():
                raise GarageControlError('open_not_confirmed')
            previous = getattr(self.robot, 'sample_id', None)
            sent_at = self.utc()
            self.phase = 'resuming_return'
            self._pause_owned = False  # the permission is consumed even if resume fails
            await resume()
            deadline = self.clock() + self.PAUSE_CONFIRM_TIMEOUT_SECONDS
            for _ in range(self.PAUSE_CONFIRM_MAX_READS):
                self.refresh()
                if (self._pause_epoch == self._command_epoch
                        and self.is_returning() and self._sample_after(previous, sent_at)):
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
        self.note_return_latched()
        if self.open_confirmed():
            return
        try:
            await self.pause_for_passage(pause)
            await self._finish_return(resume)
        except Exception as err:
            reason = getattr(err, 'reason', None) or 'return_command_failed'
            self.hold_at_door(reason)
            raise GarageControlError(reason) from err

    async def sequence_finished(self) -> bool:
        """Advance one running clean. Returns whether the sequence is over.

        The rules, in order. Only the states that matter are listed; anything else does
        nothing at all.

        1. A task is running and the robot is on its dock while the door is *not* open:
           open it. The door is the robot's only way out, and it leaves again on its own
           after charging, washing or emptying. A closed door in its path is a collision.
           This also covers a household member closing the door mid-task: the clean is
           still running, so the door is reopened.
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

        if self.task_running():
            if self.robot_docked() and not self.open_confirmed():
                # Rule 1: the robot is home mid-task and must be able to get out again.
                if self.door_blocked_reason() is not None:
                    self.phase = 'blocked'
                    return False
                try:
                    await self.open_door()
                except GarageControlError as err:
                    self.last_error = err.reason
                    self.phase = 'blocked'
                return False
            # Rule 2: working elsewhere; the departure rule owns the door.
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
        try:
            await self.close_door()
        except GarageControlError as err:
            self.last_error = err.reason
            self.phase = 'blocked'
            self.task_in_progress = False
            return True
        self.task_in_progress = False
        self.phase = 'idle'
        return True
