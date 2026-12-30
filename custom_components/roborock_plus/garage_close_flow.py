"""Door closing, continuous supervision, protective stop and task completion.

These methods run on the same GarageController, including its original lock
owner, observation window and cancellation epoch. No flow-local state machine.
"""
from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .garage_close import (
    DEPARTURE_CLOSE_ABORT_DISTANCE_MM, DEPARTURE_CLOSE_MIN_DISTANCE_MM,
    DEPARTURE_CLOSE_MIN_SAMPLES, DEPARTURE_CLOSE_SETTLE_SECONDS, POLL_SECONDS,
    CloseProtection, valid_sample,
)
from .garage_types import ACTIVE_CLEANING_STATES, DOCK_SERVICE_STATES, GarageControlError, cabinet_configured

_LOGGER = logging.getLogger(__package__ + ".garage_door")


if TYPE_CHECKING:
    from .garage_door import GarageController


def protection_age(self: GarageController) -> float:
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


def outside_clear(self: GarageController, mode: str, age: float, *, moving: bool = False) -> bool:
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


def check_close(self: GarageController, mode, epoch, protection, *, moving=False, wait_for_dock=None) -> None:
    self.refresh()
    if self._return_during_close:
        raise GarageControlError('close_aborted_robot_approaching')
    if (self.held_at_door or epoch != self._command_epoch or self.manual_return_waiting()
            or protection is not self.close_protection):
        raise GarageControlError('return_context_lost')
    reason = self.door_blocked_reason()
    if reason or not self.close_allowed():
        raise GarageControlError(reason or 'close_not_allowed')
    age = self.protection_age()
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


async def collect_idle(self: GarageController, epoch: int, protection: CloseProtection | None) -> None:
    """Consume only future background samples. Do not bypass map rate limits."""
    started = self.utc()
    deadline = self.clock() + float(self.binding.get('operation_timeout_seconds', 90))
    previous = self.robot.position_sample
    self.reset_departure_settle()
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
        age = self.protection_age()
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


async def brake_close(self: GarageController, protection, epoch: int) -> bool:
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


async def pause_close(self: GarageController, pause, reason: str, epoch: int) -> bool:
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
                    if self.robot_state() == 'paused' and self.sample_after(before, sent):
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


async def protect_close(self: GarageController, protection, pause, reason: str, epoch: int) -> None:
    """Do not wait for a door RPC to finish before pausing an approaching robot."""
    stopped, paused = await asyncio.gather(
        self._brake_close(protection, epoch), self._pause_close(pause, reason, epoch))
    _LOGGER.warning('Garage close interrupted: cause=%s stop_verified=%s pause_safe=%s', reason, stopped, paused)
    if not paused:
        self.hold_at_door('pause_not_confirmed')
    elif not stopped:
        self.hold_at_door('close_stop_unverified')


async def close_door(self: GarageController, *, departure=False, finishing=False, pause=None, wait_for_dock=None) -> None:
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
    self.protection_age()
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
        self.reset_departure_settle()


def departure_distance(self: GarageController) -> float | None:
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
    self: GarageController, *, pause: Callable[[], Awaitable[Any]] | None = None,
) -> bool:
    """Never grant departure from a repeated status or an unbounded map age."""
    self.refresh()
    if not self.automatic_close():
        self.reset_departure_settle()
        return False
    if (self.binding.get('task_door_mode') == 'hold_open' or self.held_at_door
            or self.is_on_the_way_back() or not self.task_in_progress):
        self.reset_departure_settle()
        return False
    if self.closed_confirmed():
        self.reset_departure_settle()
        self.phase = 'closed_outside'
        return True
    if self.robot_state() not in ACTIVE_CLEANING_STATES or not self.robot_outside():
        self.reset_departure_settle()
        return False
    try:
        age = self.protection_age()
        if not self._outside_clear('departure', age):
            self.reset_departure_settle()
            return False
        if not self._window.observe(self.robot.position_sample, age,
                                    DEPARTURE_CLOSE_SETTLE_SECONDS, DEPARTURE_CLOSE_MIN_SAMPLES,
                                    reference=getattr(self.robot, 'departure_reference', None)):
            return False
        if not self.robot.departure_map_ready:
            return False
        await self.close_door(departure=True, pause=pause)
    except GarageControlError as err:
        self.reset_departure_settle()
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


async def sequence_finished(self: GarageController, *, wait_for_dock: Callable[[], bool] | None = None) -> bool:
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
