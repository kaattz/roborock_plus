"""Observe a bound robot without taking ownership of an external clean."""
from __future__ import annotations

import asyncio
import logging

from . import garage_guard_position
from .garage_door import ACTIVE_CLEANING_STATES, DOCK_SERVICE_STATES, RETURNING_STATES, GarageControlError

_LOGGER = logging.getLogger(__name__)
FIRST_MAP_SECONDS = 2.5
MAP_GAP_SECONDS = 6.0  # One default status interval plus scheduling jitter.
_CHARGING = {'charging', 'charging_complete'}
_MOVING = ACTIVE_CLEANING_STATES | RETURNING_STATES | {
    'starting', 'going_to_target', 'manual_mode', 'remote_control_active',
}


class GarageSafety:
    """One observer per installed binding. No door or resume capability."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.enabled = False
        self.first = True
        self.previous = None
        self.issue = None
        self._window = None
        self._deadline = 0.0
        self._outside_floor = None
        self._brake = None
        self._poll = None
        self._attempted = False
        self._dock_retry = False
        self._saw_pause = False

    @property
    def busy(self):
        return any(t and not t.done() for t in (self._window, self._brake, self._poll))

    def shutdown(self):
        self.enabled = False
        for task in (self._window, self._brake, self._poll):
            if task and not task.done():
                task.cancel()

    def reset_at_dock(self):
        """Called synchronously only after all reset interlocks have passed."""
        self._cancel_window()
        self._attempted = self._dock_retry = self._saw_pause = False
        self.previous = self.runtime.controller.robot_state()
        self.first = False
        self.issue = None

    def manual_return_accepted(self):
        """A newly verified manual return owns subsequent door monitoring."""
        self._attempted = self._dock_retry = self._saw_pause = False
        self._report(None)

    def _cancel_window(self):
        self._outside_floor = None
        if self._window is not None:
            self._window.cancel()
            self._window = None

    def _report(self, reason):
        controller = self.runtime.controller
        if controller.held_at_door and reason in ('protective_pause_confirmed', 'pause_not_confirmed'):
            controller.record_fault_reason(reason)
        if self.issue == reason:
            return
        rt = self.runtime
        previous, self.issue = self.issue, reason
        if reason or rt.last_issue == previous:
            rt.notify(reason or rt.controller.last_error)
        rt.publish()

    def unavailable(self):
        if (self.enabled and not self._attempted and not self.runtime.controller.held_at_door
                and not self.runtime.managing_motion()):
            self._report('garage_status_unavailable')

    def push(self, state):
        """A push prompts an immediate real status query, never a permit."""
        if (not self.enabled or state not in _MOVING | DOCK_SERVICE_STATES
                or (self.runtime.managing_motion() and not self._dock_retry and state not in DOCK_SERVICE_STATES)
                or (self._poll is not None and not self._poll.done())):
            return
        self._poll = asyncio.create_task(self._recheck())

    async def _recheck(self):
        try:
            await self.runtime.coordinator.async_read_garage_status()
        except Exception:
            _LOGGER.warning('Cannot verify garage movement', exc_info=True)
            self.unavailable()

    def observe(self, *, closing=False):
        rt = self.runtime
        if not self.enabled or rt.closed:
            return
        c = rt.controller
        robot = c.robot
        state = c.robot_state()
        if not robot.fresh or state in ('unknown', 'unavailable'):
            self.unavailable()
            return
        first, self.first = self.first, False
        previous, self.previous = self.previous, state
        if self.issue == 'garage_status_unavailable':
            self._report(None)
        opened = (not closing and c.open_confirmed() and not c.cover_moving and not c.cover_closed
                  and not c.door_blocked_reason() and c.state.open.source in ('contact', 'position'))
        if (state not in ACTIVE_CLEANING_STATES or opened or rt.managing_motion()
                or self._outside_floor != robot.map_flag and self._outside_floor is not None):
            self._cancel_window()
        if self._attempted:
            if state == 'paused':
                self._saw_pause = True
            if state in _MOVING and not opened and (self._dock_retry or self._saw_pause):
                self._dock_retry = self._saw_pause = False
                # First unsafe departure is a new hazard even if the dock RPC is pending.
                if self._brake and not self._brake.done():
                    self._brake.cancel()
                self._stop('unmanaged_departure')
            return
        if (c.closing or c.pause_pending
                or c.return_protection_busy):
            return
        if state in DOCK_SERVICE_STATES or (state in _CHARGING and c.task_running()):
            if not opened:
                self._dock_retry = True
                self._stop('dock_service_open_lost')
            else:
                self._report(None)
            return
        if c.return_dispatch is not None:
            return
        if c.held_at_door:
            if previous == 'paused' and state in _MOVING and not opened:
                self._stop('unmanaged_departure')
            return
        if previous in DOCK_SERVICE_STATES and state in _MOVING and not opened:
            self._stop('unmanaged_departure')
            return
        if rt.managing_motion():
            return
        if state not in _MOVING or opened:
            self._cancel_window()
            self._report(None)
            return
        if state in RETURNING_STATES:
            self._stop('unmanaged_return')
            return
        if previous in _CHARGING or state not in ACTIVE_CLEANING_STATES:
            self._stop('unmanaged_departure')
            return
        self._report('unmanaged_task')
        loop = asyncio.get_running_loop()
        if self._window is not None and loop.time() >= self._deadline:
            self._stop('unmanaged_departure')
            return
        clear = garage_guard_position.outside(rt, robot)
        if clear is True:
            self._cancel_window()
            self._outside_floor = robot.map_flag
        elif clear is False:
            self._stop('unmanaged_departure')
        elif first:
            self._deadline = loop.time() + FIRST_MAP_SECONDS
            self._window = asyncio.create_task(self._read_once())
        elif self._outside_floor is not None and self._window is None:
            self._deadline = loop.time() + MAP_GAP_SECONDS
            self._window = asyncio.create_task(self._read_once())
        elif self._window is None:
            self._stop('unmanaged_departure')

    async def _read_once(self):
        rt = self.runtime
        try:
            async with asyncio.timeout_at(self._deadline) as window:
                try:
                    result = await garage_guard_position.async_read_once(rt)
                except Exception:
                    _LOGGER.warning('Cannot verify cleaning clearance', exc_info=True)
                    if self._outside_floor is None:
                        result = False
                    else:
                        result = None
                if result is None:
                    # An in-flight producer may publish before the original deadline.
                    await asyncio.Event().wait()
            if window.expired():
                result = None
        except TimeoutError:
            result = None
        if self._window is not asyncio.current_task() or not self.enabled:
            return
        self._window = None
        rt.controller.refresh()
        if not rt.controller.robot.fresh or asyncio.get_running_loop().time() >= self._deadline:
            # The last live cleaning observation started this deadline. A missed
            # poll cannot extend the window or prove the robot has stopped.
            self._stop('unmanaged_departure')
        elif result is True:
            self._outside_floor = rt.controller.robot.map_flag
        else:
            self._stop('unmanaged_departure')

    def _stop(self, reason):
        rt = self.runtime
        c = rt.controller
        self._cancel_window()
        self._attempted = True
        c.cancel_return(replacing=True)
        c.hold_at_door(reason)
        self._brake = asyncio.create_task(self._pause(c.command_epoch))
        self._report(reason)

    async def _pause(self, epoch):
        rt = self.runtime
        c = rt.controller
        try:
            rt.require_current_binding()
        except GarageControlError:
            self._report('garage_reload_blocked')
            return
        c.refresh()
        confirmed = await c.brake_robot(rt.pause_return_robot, epoch)
        if self.enabled and epoch == c.command_epoch:
            if confirmed:
                self._saw_pause = True
                self._dock_retry = False
            reason = 'protective_pause_confirmed' if confirmed else 'pause_not_confirmed'
            c.hold_at_door(reason)
            self._report(reason)
