"""The position-driven door rules, tested without Home Assistant.

Two properties matter more than any other here:

1. opening is proactive and confirmed before the robot is released;
2. docked opening failures can recover when feedback becomes usable; return
   passage failures instead stay held until an explicit safe continuation.

The second is the reason this module exists: the previous design required a
human to "release" a controller that had latched on a stale task record, and the
release itself was blocked by that same record.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401 - builds the package namespace
from _garage_pkg.garage_door import GarageControlError, GarageController
from garage_verified import allow_close, replay_departure


class Rig:
    """A door and a robot, both scriptable."""

    def __init__(self, *, open_source='contact', close_source='contact',
                 usable=True, opened=False):
        self.calls = []
        self.open_source = open_source
        self.close_source = close_source
        self.usable = usable
        self.opened = opened
        self.contradictory = False
        self.outside = False
        self.docked = True
        self.state = 'charging'
        self.trusted = True
        self.fresh = True
        self.sample_id = time.time()
        self.permit_close = True
        self.departure_distance = 2000.0
        self.now = 0.0
        self.auto_tick = True

    def door(self):
        if not self.usable:
            return {'cover_available': False, 'position': None,
                    'open_contact': None, 'close_contact': None}
        if self.contradictory:
            return {'cover_available': True, 'position': None,
                    'open_contact': 'on', 'close_contact': 'on'}
        return {
            'cover_available': True,
            'position': 100 if self.opened else 0,
            'open_contact': 'on' if self.opened else 'off',
            'close_contact': 'off' if self.opened else 'on',
        }

    def observe(self, state):
        self.state = state
        self.sample_id = time.time()

    def robot(self):
        return NS(
            state=self.state, docked=self.docked, outside_danger_zone=self.outside,
            position_trusted=self.trusted, fresh=self.fresh,
            task_active=True if self.state == 'cleaning' else None,
            sample_id=self.sample_id, sample_started_utc=self.sample_id,
        )

    async def move(self, direction):
        self.calls.append(direction)
        self.opened = direction == 'open'
        return {'ok': True}

    def build(self):
        # A clock that advances on every read unless stepped explicitly.
        def clock():
            if self.auto_tick:
                self.now += 0.5
            return self.now

        async def instant(_delay):
            return None

        controller = GarageController(
            binding={
                'open_source': self.open_source,
                'close_source': self.close_source,
                'open_contact': 'binary_sensor.door_open',
                'close_contact': 'binary_sensor.door_closed',
                'open_contact_state': 'on',
                'close_contact_state': 'on',
                'contact_settle_seconds': 0,
                'open_position': 95,
                'close_position': 5,
                'operation_timeout_seconds': 5,
            },
            door_observation=self.door,
            robot_observation=self.robot,
            move_door=self.move,
            # Test-only trustworthy position source.
            passage_clearance=lambda: None,
            close_allowed=lambda: self.permit_close,
            clock=clock,
            sleep=instant,
            departure_distance_mm=lambda: self.departure_distance,
        )
        controller.docked_clearance = lambda: None
        allow_close(controller)
        return controller


# --- proactive opening -------------------------------------------------------

def test_opening_is_confirmed_before_the_caller_may_release_the_robot():
    rig = Rig(opened=False)
    controller = rig.build()
    asyncio.run(controller.open_door())
    assert rig.calls == ['open']
    assert controller.open_confirmed() is True
    assert controller.phase == 'outside'


def test_an_already_open_door_costs_no_command():
    rig = Rig(opened=True)
    controller = rig.build()
    asyncio.run(controller.open_door())
    assert rig.calls == []
    assert controller.phase == 'outside'


def test_opening_with_unusable_feedback_never_moves_the_door():
    rig = Rig(usable=False)
    controller = rig.build()
    with pytest.raises(GarageControlError) as err:
        asyncio.run(controller.open_door())
    assert err.value.reason == 'feedback_unavailable'
    assert rig.calls == []
    assert controller.phase == 'blocked'


# --- the no-latch property ---------------------------------------------------

def test_a_blocked_controller_recovers_by_itself():
    """The whole point: no operator step between "blocked" and normal work."""
    rig = Rig(usable=False)
    controller = rig.build()
    with pytest.raises(GarageControlError):
        asyncio.run(controller.open_door())
    assert controller.phase == 'blocked'

    rig.usable = True
    asyncio.run(controller.open_door())
    assert controller.phase == 'outside'
    assert controller.last_error is None
    assert rig.calls == ['open']


def test_repeated_blocked_attempts_never_accumulate_state():
    rig = Rig(usable=False)
    controller = rig.build()
    for _ in range(5):
        with pytest.raises(GarageControlError):
            asyncio.run(controller.open_door())
    assert controller.phase == 'blocked'
    rig.usable = True
    asyncio.run(controller.open_door())
    assert rig.calls == ['open']


def test_there_is_no_reset_entry_at_all():
    """If the module offers a way to "release" something, the latch is back."""
    rig = Rig()
    controller = rig.build()
    for attr in ('reset', 'clear_fault', 'release', 'acknowledge'):
        assert not hasattr(controller, attr), (
            f'{attr}() would be a manual latch release; the design has no latches')


# --- reactive closing --------------------------------------------------------

def test_closing_happens_only_after_the_robot_is_confirmed_outside():
    rig = Rig(opened=True)
    controller = rig.build()
    replay_departure(controller, lambda: rig.now)
    rig.state = 'cleaning'
    rig.outside = False
    assert asyncio.run(controller.update_after_departure()) is False
    assert rig.calls == [], 'a robot still inside must not have the door shut on it'


def test_outside_alone_cannot_close_without_distance_and_settle():
    rig = Rig(opened=True)
    rig.departure_distance = None
    controller = rig.build()
    replay_departure(controller, lambda: rig.now)
    rig.state = 'cleaning'
    rig.outside = True
    rig.docked = False
    assert asyncio.run(controller.update_after_departure()) is False
    rig.now += 20.0
    rig.sample_id += 1.0
    assert asyncio.run(controller.update_after_departure()) is False
    assert rig.calls == []
    assert not controller.held_at_door


def test_an_untrusted_position_does_not_authorise_closing():
    rig = Rig(opened=True)
    controller = rig.build()
    replay_departure(controller, lambda: rig.now)
    rig.state = 'cleaning'
    rig.outside = True
    rig.docked = False
    rig.trusted = False
    assert asyncio.run(controller.update_after_departure()) is False
    assert rig.calls == []


def test_a_docked_robot_never_counts_as_outside_even_if_the_flag_says_so():
    """``docked`` and ``outside`` contradict; the safe reading is "still in".

    A coordinate that claims the robot is past the zone while the dock reports it
    parked is a contradiction, not a departure. Closing on it would shut the door
    on a robot that is physically on its charger inside the cabinet.
    """
    rig = Rig(opened=True)
    controller = rig.build()
    replay_departure(controller, lambda: rig.now)
    rig.state = 'cleaning'
    rig.outside = True      # flag says outside
    rig.docked = True       # but the robot is on its dock
    assert controller.robot_outside() is False
    assert asyncio.run(controller.update_after_departure()) is False
    assert rig.calls == []


def test_the_family_permission_blocks_closing():
    """A household that asked to close manually must be obeyed.

    The refusal is reported as a blocked phase rather than raised, because this
    runs inside the tick: an exception there would abort the whole update instead
    of simply leaving the door as it is.
    """
    rig = Rig(opened=True)
    rig.permit_close = False
    controller = rig.build()
    replay_departure(controller, lambda: rig.now)
    rig.state = 'cleaning'
    rig.outside = True
    rig.docked = False
    assert asyncio.run(controller.update_after_departure()) is False
    rig.now += 15.0
    rig.sample_id += 1.0
    assert asyncio.run(controller.update_after_departure()) is True
    assert rig.calls == [], 'the door must not be commanded'
    assert controller.phase == 'blocked'
    assert controller.last_error == 'close_not_allowed'


# --- returning: pause, open, resume ------------------------------------------

def test_returning_pauses_before_opening_and_resumes_only_after():
    rig = Rig(opened=False)
    controller = rig.build()
    rig.state, rig.docked = 'returning_home', False
    order = []

    async def pause():
        order.append('pause')
        rig.observe('paused')

    async def resume():
        order.append('resume')
        rig.observe('returning_home')

    asyncio.run(controller.update_returning(pause=pause, resume=resume))
    assert order == ['pause', 'resume']
    assert rig.calls == ['open'], 'the door must open between pause and resume'


def test_resuming_without_an_observed_pause_is_refused():
    """An unconfirmed pause leaves everything where it is.

    No door movement and no resume. The robot may still be driving, so a resume
    would send it at a door that never opened -- the collision the pause exists to
    prevent. It waits for a human instead.

    Measured 2026-11-08 15:19:49: the pause command went out and the robot really
    stopped, but the sample in hand was the one taken before it. Reading that once
    and giving up is why the wait in `_confirm_pause` exists; this test pins what
    happens when the wait also times out.
    """
    rig = Rig(opened=False)
    controller = rig.build()
    rig.state, rig.docked = 'returning_home', False
    order = []

    async def pause():
        order.append('pause')

    async def resume():
        order.append('resume')

    with pytest.raises(GarageControlError) as err:
        asyncio.run(controller.update_returning(pause=pause, resume=resume))
    assert err.value.reason == 'pause_not_observed'
    assert rig.calls == [], 'must not open before the pause is real'
    assert order == ['pause'], (
        'must not resume: the robot may still be moving and the door never opened')


def test_an_already_open_door_still_requires_pause_open_and_resume():
    rig = Rig(opened=True)
    controller = rig.build()
    rig.state, rig.docked = 'returning_home', False
    order = []

    async def pause():
        order.append('pause')
        rig.observe('paused')

    async def resume():
        assert rig.calls == ['open']
        order.append('resume')
        rig.observe('returning_home')

    asyncio.run(controller.update_returning(pause=pause, resume=resume))
    assert order == ['pause', 'resume']
    assert rig.calls == ['open']


# --- final close -------------------------------------------------------------

def test_the_door_is_shut_once_the_robot_is_docked_and_idle():
    """A sequence that started closes its door when it finishes."""
    rig = Rig(opened=False)
    controller = rig.build()
    asyncio.run(controller.open_door())
    rig.state, rig.docked = 'charging', True
    assert asyncio.run(controller.sequence_finished()) is True
    assert rig.calls == ['open', 'close']
    assert controller.phase == 'idle'


def test_a_running_task_keeps_the_door_alone():
    rig = Rig(opened=True)
    controller = rig.build()
    rig.state, rig.docked = 'cleaning', False
    assert asyncio.run(controller.sequence_finished()) is False
    assert rig.calls == []


@pytest.mark.parametrize("state", [
    'cleaning', 'segment_cleaning', 'zoned_cleaning', 'spot_cleaning',
    'returning_home', 'going_to_wash_the_mop', 'paused', 'starting',
])
def test_no_running_or_moving_state_ends_the_sequence(state):
    """The final close is only for a task that is over.

    Enumerated rather than sampled: one forgotten state is a robot trapped outside with
    the door shut behind it.
    """
    rig = Rig(opened=True)
    controller = rig.build()
    rig.state = state
    rig.docked = state in ('paused',)   # paused can be docked mid-task
    assert asyncio.run(controller.sequence_finished()) is False
    assert rig.calls == [], f'{state} is still part of a task; the door must stay open'


# --- evidence sources --------------------------------------------------------

def test_a_timed_source_never_claims_confirmation():
    """``timed`` has no endpoint, so it must never report "confirmed".

    Claiming a timed door is open would release the robot at a door only a
    stopwatch believes in.
    """
    rig = Rig(open_source='timed')
    controller = rig.build()
    assert controller.open_confirmed() is False


def test_a_position_source_uses_the_threshold():
    """A position endpoint is confirmed only past its configured threshold."""
    rig = Rig(open_source='position')
    rig.opened = True
    controller = GarageController(
        binding={
            'open_source': 'position',
            'close_source': 'contact',
            'open_contact': 'binary_sensor.door_open',
            'close_contact': 'binary_sensor.door_closed',
            'open_contact_state': 'on',
            'close_contact_state': 'on',
            'contact_settle_seconds': 0,
            'position_kind': 'measured',
            'position_settle_seconds': 0,
            'open_position': 95,
            'close_position': 5,
            'operation_timeout_seconds': 5,
        },
        door_observation=rig.door,
        robot_observation=rig.robot,
        move_door=rig.move,
        close_allowed=lambda: rig.permit_close,
        clock=lambda: 0.0,
    )
    assert controller.open_confirmed() is True
    rig.opened = False
    controller.refresh()
    assert controller.open_confirmed() is False


def test_contradictory_contacts_are_not_usable():
    """Both sensors claiming the same endpoint means the evidence is broken.

    A door reported as simultaneously fully open and fully closed cannot be read;
    acting on it would release the robot on a contradiction.
    """
    rig = Rig()
    controller = rig.build()
    rig.contradictory = True
    controller.refresh()
    assert controller.door_blocked_reason() == 'endpoint_conflict'
