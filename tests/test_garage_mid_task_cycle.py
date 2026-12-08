"""Mid-task base visits: the cycle, not a single trip.

The household's model is a loop:

    dock -> clean -> return to base (charge / wash mop / empty bin)
         -> out again by itself -> clean -> ... -> final dock

Under a black-box robot the only observable is state change, so the discriminator
between "coming back to recharge" and "finished" has to come from something the
robot reports. ``task_active`` is that signal: it consults ``in_cleaning`` and
``in_returning`` before the state name, so a robot charging mid-job still counts as
busy.

These tests pin the physical consequence: while a task is still active the door
stays open, because the robot will drive out again.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401 - builds the package namespace
from _garage_pkg.garage_door import GarageControlError, GarageController


class Rig:
    def __init__(self, *, opened=True, task_active=False, state='charging',
                 docked=True, outside=False):
        self.calls = []
        self.opened = opened
        self.task_active = task_active
        self.state = state
        self.docked = docked
        self.outside = outside
        self.trusted = True
        self.fresh = True
        self.sample_id = time.time()
        self.now = 0.0
        self.departure_distance = 2000.0
        self.stopped = 0

    def door(self):
        return {
            'cover_available': True,
            'position': 100 if self.opened else 0,
            'open_contact': 'on' if self.opened else 'off',
            'close_contact': 'off' if self.opened else 'on',
        }

    def observe(self, state):
        self.state = state
        self.sample_id += 1.0

    def robot(self):
        return NS(
            state=self.state, docked=self.docked, outside_danger_zone=self.outside,
            position_trusted=self.trusted, fresh=self.fresh,
            sample_id=self.sample_id, sample_started_utc=self.sample_id,
            task_active=self.task_active,
        )

    async def move(self, direction):
        self.calls.append(direction)
        self.opened = direction == 'open'
        return {'ok': True}

    async def stop_door(self):
        self.stopped += 1
        self.calls.append('stop')

    def settle_departure(self, controller, *, pause=None):
        assert asyncio.run(controller.update_after_departure(pause=pause)) is False
        self.now += 15.0
        self.sample_id += 1.0
        return asyncio.run(controller.update_after_departure(pause=pause))

    def build(self):
        return GarageController(
            binding={
                'open_source': 'contact', 'close_source': 'contact',
                'open_contact': 'binary_sensor.open',
                'close_contact': 'binary_sensor.closed',
                'open_contact_state': 'on', 'close_contact_state': 'on',
                'contact_settle_seconds': 0,
                'operation_timeout_seconds': 5,
            },
            door_observation=self.door,
            robot_observation=self.robot,
            move_door=self.move,
            # Test-only trustworthy position source.
            passage_clearance=lambda: None,
            close_allowed=lambda: True,
            clock=lambda: self.now,
            departure_distance_mm=lambda: self.departure_distance,
            stop_door=self.stop_door,
        )


# --- the discriminator -------------------------------------------------------

@pytest.mark.parametrize("state", ['charging', 'charging_complete', 'idle'])
def test_a_docked_robot_with_an_active_task_is_still_busy(state):
    """This is the mid-task base visit: docked, but the job is not over.

    Reading the state name alone would call this "finished" and shut the door on a
    robot that is about to drive back out.
    """
    rig = Rig(task_active=True, state=state, docked=True)
    controller = rig.build()
    assert controller.task_running() is True
    assert asyncio.run(controller.sequence_finished()) is False
    assert rig.calls == [], 'the door must stay open while the job is unfinished'


@pytest.mark.parametrize("state", ['charging', 'charging_complete', 'idle'])
def test_a_docked_robot_with_no_active_task_is_finished(state):
    """The task is over, so the door this sequence opened is closed."""
    rig = Rig(opened=False, task_active=False, state=state, docked=True)
    controller = rig.build()
    assert controller.task_running() is False
    asyncio.run(controller.open_door())
    assert asyncio.run(controller.sequence_finished()) is True
    assert rig.calls == ['open', 'close']


def test_unknown_task_state_keeps_the_door_open():
    """Refusing to close is recoverable; closing on a live task is not."""
    rig = Rig(task_active=None, state='unknown', docked=True)
    controller = rig.build()
    assert controller.task_running() is True
    assert asyncio.run(controller.sequence_finished()) is False
    assert rig.calls == []


def test_a_mid_task_return_cycle_opens_once_and_closes_once_per_departure():
    """The full loop, as the household described it.

    dock -> return observed -> pause/open/resume -> docked mid-task (door stays
    open) -> out again -> past the zone -> pause/close/resume -> docked, finished.
    """
    rig = Rig(opened=True, task_active=True, state='returning_home',
              docked=False, outside=True)
    controller = rig.build()
    # This cycle is a clean this integration is running.
    controller.task_in_progress = True

    order = []

    async def pause():
        order.append('pause')
        rig.observe('paused')

    async def resume():
        order.append('resume')

    # The robot comes home while the door is already open: no pause needed.
    asyncio.run(controller.update_returning(pause=pause, resume=resume))
    assert order == []
    assert rig.calls == []

    # Docked mid-task: the door must remain open.
    rig.state, rig.docked, rig.task_active = 'charging', True, True
    assert asyncio.run(controller.sequence_finished()) is False
    assert rig.calls == [], 'a recharge visit must not shut the door'

    # It drives out again and clears 1,500 mm for 15 s: now the door closes without pausing.
    rig.state, rig.docked, rig.outside = 'cleaning', False, True
    assert rig.settle_departure(controller, pause=pause) is True
    assert order == []
    assert rig.calls == ['close']
    assert controller.task_in_progress is True

    # Finally the job ends at the dock (with the door already closed): the sequence settles cleanly.
    rig.state, rig.docked, rig.outside, rig.task_active = 'charging', True, False, False
    controller.refresh()
    assert asyncio.run(controller.sequence_finished()) is True
    assert rig.calls == ['close'], 'one close for the departure, none for the recharge visits'
    assert controller.task_in_progress is False


# --- closing safely without pausing a working robot -------------------------

def test_departure_closes_without_pausing_once_clear_and_settled():
    """Active cleaning >= 1,500 mm away for 15 s closes smoothly without pausing."""
    rig = Rig(opened=True, task_active=True, state='cleaning',
              docked=False, outside=True)
    controller = rig.build()
    order = []

    async def pause():
        order.append('pause')
        rig.observe('paused')

    assert rig.settle_departure(controller, pause=pause) is True
    assert order == []
    assert rig.calls == ['close']
    assert controller.phase == 'closed_outside'


def test_no_close_happens_when_distance_is_unreadable_or_too_close():
    """If the robot is close to the door or distance is missing, never close."""
    rig = Rig(opened=True, task_active=True, state='cleaning',
              docked=False, outside=True)
    rig.departure_distance = 500.0
    controller = rig.build()

    assert rig.settle_departure(controller) is False
    assert rig.calls == [], 'no door command while the robot is still near the door'
    assert not controller.held_at_door


def test_indeterminate_close_dispatch_holds_and_reports_fault():
    rig = Rig(opened=True, task_active=True, state='cleaning',
              docked=False, outside=True)
    controller = rig.build()

    async def broken_move(direction):
        raise RuntimeError('cover offline')

    controller.move_door = broken_move

    assert rig.settle_departure(controller) is True
    assert controller.held_at_door
    assert controller.last_error == 'door_command_failed'
