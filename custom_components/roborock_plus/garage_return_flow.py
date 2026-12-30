"""Return watch, confirmed braking, passage and post-resume verification."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .garage_close import POLL_SECONDS
from .garage_types import DOCK_SERVICE_STATES, GarageControlError, PauseReplyLost, ResumeConfirmation

_LOGGER = logging.getLogger(__package__ + ".garage_door")


if TYPE_CHECKING:
    from .garage_door import GarageController


def watch_return(self: GarageController, pause, *, interrupted=False):
    """Reserve one protective pause even during an outstanding resume/charge RPC."""
    if self._protecting_return is not None and not self._protecting_return.done():
        return self._protecting_return
    if self._return_dispatch is None:
        return None
    # The coordinator publishes charging before app_resume returns. Keep
    # this dispatch alive until _finish_return checks the actual arrival.
    if ((self._manual_return_dispatch is not None or self._return_seen_at is not None)
            and self.robot_docked() and self.sample_after(*self._return_dispatch)):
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


async def brake_robot(self: GarageController, pause, epoch: int, *, released=False) -> bool:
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
                if self.robot_state() == 'paused' and self.sample_after(before, sent):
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


async def pause_and_hold(self: GarageController, pause, reason, epoch):
    """The door watcher has no passage lock and cannot own a pause."""
    confirmed = await self.brake_robot(pause, epoch, released=True)
    if epoch == self._command_epoch:
        self.hold_at_door(reason if confirmed else 'pause_not_confirmed')


async def check_return_watch(self: GarageController, pause):
    task = self.watch_return(pause)
    if task is not None:
        await asyncio.shield(task)
    if self._return_fault:
        raise GarageControlError(self.last_error or self._return_fault)


async def confirm_pause(self: GarageController, return_deadline: float | None = None) -> bool:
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
                and (self._pause_started is None or self.sample_after(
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


async def pause_for_passage(
    self: GarageController, pause: Callable[[], Awaitable[Any]], *, phase: str = 'pausing_return',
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


def require_passage_clearance(self: GarageController) -> None:
    """Recheck the owned pause and prepared geometry before each action."""
    if not self.passage_context_valid():
        reason = self._pause_loss_reason
    else:
        reason = self.passage_clearance()
    if reason is not None:
        self.hold_at_door(reason)
        raise GarageControlError(reason)


async def recheck_return_clearance(self: GarageController) -> None:
    """After map I/O or door travel, acquire new pause evidence before acting."""
    if not self._pause_owned or self._pause_epoch != self._command_epoch:
        raise GarageControlError(self._pause_loss_reason)
    if self.read_return_status is not None:
        await self.read_return_status()
    self.require_passage_clearance()


async def continue_return(self: GarageController, *, resume: Callable[[], Awaitable[Any]]) -> None:
    """An explicit retry; neither reset nor a new position can call this."""
    self.refresh()
    if not self.return_in_progress or not self._pause_owned or self._return_pause_command is None:
        raise GarageControlError('return_context_lost')
    await self._finish_return(resume)


def require_return_pause(self: GarageController) -> None:
    if not self.passage_context_valid():
        raise GarageControlError(self._pause_loss_reason)
    if self.check_return_binding is not None:
        self.check_return_binding()


def require_idle_return(self: GarageController) -> None:
    self.refresh()
    if self._pause_epoch != self._command_epoch or self._idle_return_reads != 2:
        raise GarageControlError(self.door_blocked_reason() or 'return_context_lost')
    self.check_return_binding()


async def reconfirm_idle_return(self: GarageController) -> None:
    """Repeat open only on a continuously open door. Never authorize resume."""
    self._require_idle_return()
    self.phase = 'opening'
    await self.move_door('open')
    self._require_idle_return()
    await self.read_return_status()
    self._require_idle_return()


async def wait_for_resume(self: GarageController) -> None:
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


async def open_return_passage(self: GarageController, *, automatic: bool = False) -> None:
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


def arrived_after_resume(self: GarageController, dispatch, direct: ResumeConfirmation | None) -> bool:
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
        and self.sample_after(*dispatch, resume_status=direct)
    )


async def finish_return(self: GarageController, resume: Callable[[], Awaitable[Any]]) -> None:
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
                self.reset_departure_settle()
                self.held_at_door = False
                self.last_error = None
                return
            if (self.robot_state() != 'paused' and not self.is_returning()
                    and self.sample_after(previous, sent_at, resume_status=direct)):
                raise GarageControlError('return_robot_moved')
            if (self._pause_epoch == self._command_epoch
                    and self.is_returning() and self.sample_after(previous, sent_at, resume_status=direct)):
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
    self: GarageController,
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
