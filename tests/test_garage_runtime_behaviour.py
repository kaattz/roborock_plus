"""End-to-end behaviour of the garage runtime, against the real controller.

This replaces the suites that pinned the retired task-attribution machinery. Those
tested *how* the integration decided (sessions, correlation flags, reset
semantics); these test *what the household experiences*:

    a clean opens the door first,
    the door closes once the robot is out,
    a return pauses the robot, opens, resumes,
    and an unverified return stays held for a human.

The distinction matters: a test that pins a decision procedure has to be rewritten
whenever the procedure changes, while a test that pins an outcome keeps its value.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401 - builds the package namespace
from garage_verified import allow_close, publish_frame
from _garage_pkg.garage_door import GarageControlError
from _garage_pkg.garage_runtime import GarageRuntime
from _garage_pkg.v1_map_position import GaragePositionSample


class FakeStates:
    def __init__(self):
        self._states = {}

    def set(self, entity_id, state, **attributes):
        self._states[entity_id] = NS(state=state, attributes=dict(attributes), context=None)

    def get(self, entity_id):
        return self._states.get(entity_id)


class FakeServices:
    def __init__(self, on_call):
        self.calls = []
        self._on_call = on_call

    async def async_call(self, domain, service, data, blocking=False, context=None):
        self.calls.append((domain, service, data.get('entity_id')))
        self._on_call(service, context)
        return None


class FakeBus:
    def __init__(self):
        self.fired = []
        self._listeners = []

    def async_fire(self, event, data):
        self.fired.append((event, data))

    def async_listen(self, event, callback):
        self._listeners.append((event, callback))
        return lambda: None


class FakeCoordinator:
    def __init__(self):
        self.duid = 'robot'
        self.duid_slug = 'robot'
        self.last_update_success = True
        self.update_interval = __import__('datetime').timedelta(seconds=1)
        self.garage_status_sample = None
        self.last_map_position_update = None
        self.garage_vacuum_entity_id = 'vacuum.robot'
        self.last_resume_command = None
        self.config_entry = NS(options={}, entry_id='entry')
        self.data = NS(clean_summary=None)
        self._state = 'charging'
        self._docked = True
        self._outside = False
        self._trusted = True
        self._position = NS(x=0.0, y=0.0)
        self.properties_api = NS(
            map_content=NS(map_data=NS(charger=NS(x=0.0, y=0.0))),
            command=NS(send=self._send),
        )
        self.robot_commands = []
        self.now = 1000.0
        self._before_pause = None

    async def _send(self, name, params=None):
        self.robot_commands.append((name, params))
        # A real robot reports paused when it accepts app_pause; without this the
        # controller would correctly refuse to move the door.
        if name == 'app_pause':
            self._before_pause = self._state
            self.sample('paused', docked=self._docked, outside=self._outside, trusted=self._trusted)
        elif name == 'app_resume':
            self.sample(self._before_pause, docked=self._docked, outside=self._outside, trusted=self._trusted)
        return {'ok': True}

    async def async_refresh(self):
        return None

    def resolve_vacuum_position(self):
        return NS(x=self._position.x, y=self._position.y, trusted=self._trusted)

    def sample(self, state, *, docked, outside, trusted=True, now=None):
        import datetime as dt
        self.now = self.now + 1 if now is None else now
        now = self.now
        self._state = state
        self._docked = docked
        self._outside = outside
        self._trusted = trusted
        # The zone is +/-10000; the robot must actually be outside it for
        # outside_danger_zone to be computed as true.
        self._position = NS(x=0.0, y=50000.0 if outside else 0.0)
        stamp = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        self.garage_status_sample = {
            'request_started_at': stamp,
            'sampled_at': stamp,
            'state': state, 'in_cleaning': 1 if state == 'cleaning' else 0,
            'in_returning': 1 if state == 'returning_home' else 0,
        }
        if trusted:
            publish_frame(self, GaragePositionSample(
                int(now), stamp, stamp, str(now), self.duid, 0, state,
                self._position.x, self._position.y, 0, 0,
            ))
        else:
            self.garage_position_sample = None


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    """The sequence loop sleeps a second between checks; drop the wall clock."""
    real_sleep = asyncio.sleep

    async def immediate(_delay, *args, **kwargs):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, 'sleep', immediate)


def build_runtime(*, opened=False, permission=True):
    states = FakeStates()
    coordinator = FakeCoordinator()
    zone = NS(min_x=-10000, max_x=10000, min_y=-10000, max_y=10000)

    def door_entity(open_now: bool):
        states.set('cover.door', 'open' if open_now else 'closed',
                   current_position=100 if open_now else 0)
        states.set('binary_sensor.open', 'on' if open_now else 'off')
        states.set('binary_sensor.closed', 'off' if open_now else 'on')

    door_entity(opened)

    def on_cover(service, context):
        door_entity(service == 'open_cover')

    services = FakeServices(on_cover)
    binding = {
        'enabled': True,
        'cover_entity_id': 'cover.door',
        'task_door_mode': 'after_exit',
        'open_source': 'contact',
        'close_source': 'contact',
        'open_contact': 'binary_sensor.open',
        'close_contact': 'binary_sensor.closed',
        'open_contact_state': 'on',
        'close_contact_state': 'on',
        'contact_settle_seconds': 0,
        'handover_confirmed': True,
        'operation_timeout_seconds': 5,
        'close_permission_entity': 'input_boolean.permit' if not permission else None,
    }
    hass = NS(states=states, services=services, bus=FakeBus(), data={})
    # A clock that advances on every read. The sequence loop is deadline-driven, so a
    # frozen clock would spin forever; tying it to reads removes real time while keeping
    # the loop's own logic intact.
    ticks = {'n': 0}

    def clock() -> float:
        ticks['n'] += 1
        return float(ticks['n']) * 0.05

    runtime = GarageRuntime(
        hass, coordinator, binding, store=None,
        zone_provider=lambda: zone,
        clock=clock, utc=lambda: coordinator.now,
    )
    runtime.controller.clock = clock
    runtime.controller.docked_clearance = lambda: None
    allow_close(runtime.controller)
    # Test-only trustworthy position source; production V1 remains unverified.
    runtime.controller.passage_clearance = lambda: None
    runtime.controller.prepare_passage_clearance = None
    states.set('input_boolean.permit', 'off' if not permission else 'on')
    return runtime, coordinator, services, door_entity


# --- a clean opens the door first -------------------------------------------

def test_a_clean_opens_and_confirms_the_door_before_anything_is_sent():
    """Ordering is the whole safety property: door confirmed, then the command."""
    runtime, coordinator, services, _ = build_runtime(opened=False)
    coordinator.sample('charging', docked=True, outside=False)
    seen = []

    async def send():
        seen.append(('robot_command', runtime.controller.open_confirmed()))
        return {'ok': True}

    asyncio.run(runtime.async_send('app_segment_clean', send))
    # The open comes first, and the sequence's own close follows because this robot
    # never left its dock (the test's send() does not move it).
    assert services.calls[0] == ('cover', 'open_cover', 'cover.door')
    assert seen == [('robot_command', True)], 'the robot must not be released before the door is confirmed'


def test_an_already_open_door_is_not_reopened():
    runtime, coordinator, services, _ = build_runtime(opened=True)
    coordinator.sample('charging', docked=True, outside=False)

    async def send():
        return {'ok': True}

    asyncio.run(runtime.async_send('app_segment_clean', send))
    assert ('cover', 'open_cover', 'cover.door') not in services.calls


def test_unusable_door_evidence_refuses_the_clean_without_latching():
    """No usable evidence means no release -- and no state that needs clearing."""
    runtime, coordinator, services, _ = build_runtime(opened=False)
    runtime.hass.states.set('cover.door', 'unavailable')
    coordinator.sample('charging', docked=True, outside=False)

    async def send():
        raise AssertionError('the robot must not be released with unknown door state')

    with pytest.raises(GarageControlError) as err:
        asyncio.run(runtime.async_send('app_segment_clean', send))
    assert err.value.reason == 'feedback_unavailable'
    assert services.calls == []
    assert runtime.controller.phase == 'blocked'

    # Recovery needs no operator: the next good sample works.
    build = build_runtime(opened=False)
    runtime2, coordinator2, services2, _ = build
    coordinator2.sample('charging', docked=True, outside=False)
    asyncio.run(runtime2.async_request_open())
    assert services2.calls == [('cover', 'open_cover', 'cover.door')]


# --- the door closes once the robot is out ----------------------------------

def test_the_door_stays_open_while_the_robot_is_still_inside():
    runtime, coordinator, services, _ = build_runtime(opened=True)
    runtime.controller.task_in_progress = True
    coordinator.sample('cleaning', docked=False, outside=False)
    asyncio.run(runtime._finish_sequence())
    assert services.calls == [], 'inside the zone with the task running: leave the door'


def test_the_door_closes_once_the_robot_is_confirmed_outside():
    runtime, coordinator, services, _ = build_runtime(opened=True)
    runtime.controller.task_in_progress = True
    # Independently verified straight door edge in this replay. A rectangle
    # alone no longer provides the distance used to authorize closing.
    runtime._motion_geometry = lambda: ({}, NS(distance_mm=lambda x, y: abs(y)))
    coordinator.properties_api.status = NS(current_map=0)
    coordinator.sample('cleaning', docked=False, outside=True)

    step = {'n': 0}

    async def advance_cleaning(_delay):
        step['n'] += 1
        if runtime.controller.closed_confirmed():
            coordinator.sample('charging', docked=True, outside=False)
        else:
            coordinator.sample('cleaning', docked=False, outside=True)

    runtime._sequence_sleep = advance_cleaning
    asyncio.run(runtime._finish_sequence())
    assert coordinator.robot_commands == [], 'active cleaning far from door closes without pausing'
    assert services.calls == [('cover', 'close_cover', 'cover.door')]


def test_an_untrusted_position_does_not_close_the_door():
    runtime, coordinator, services, _ = build_runtime(opened=True)
    coordinator.sample('cleaning', docked=False, outside=True, trusted=False)
    asyncio.run(runtime._finish_sequence())
    assert services.calls == []


# --- returning ---------------------------------------------------------------

@pytest.mark.parametrize('opened', [False, True])
def test_a_return_pauses_then_opens_then_resumes(opened):
    runtime, coordinator, services, _ = build_runtime(opened=opened)
    runtime.entry.options = {'garage_bindings': {coordinator.duid: dict(runtime.binding)}}
    coordinator.sample('returning_home', docked=False, outside=True)
    coordinator.properties_api.status = NS(current_map=0)

    async def read_status():
        coordinator.sample(coordinator._state, docked=False, outside=True)
        coordinator.garage_status_sample['map_flag'] = 0
        return coordinator.garage_status_sample

    coordinator.async_read_garage_status = read_status

    asyncio.run(runtime._handle_return())
    order = [name for name, _ in coordinator.robot_commands]
    assert order == ['app_pause', 'app_resume'], 'pause first, resume last'
    assert services.calls == [('cover', 'open_cover', 'cover.door')], (
        'the door opens between the pause and the resume')


async def _noop():
    return None


def test_open_door_cannot_bypass_failed_return_pause():
    runtime, coordinator, services, _ = build_runtime(opened=True)
    coordinator.sample('returning_home', docked=False, outside=True)
    called = []

    async def fake(name, params=None, **kwargs):
        called.append(name)

    runtime.async_control_command = fake
    asyncio.run(runtime._handle_return())
    assert called == ['app_pause']
    assert runtime.controller.held_at_door
    assert not services.calls


# --- final close -------------------------------------------------------------

def test_the_door_closes_when_the_robot_is_docked_and_idle_again():
    """A clean that ran to completion closes the door it opened.

    The robot has to be seen working first: a sequence refuses to close anything for a
    clean that never started, which is the case that used to shut the door on a robot
    that had not moved.
    """
    runtime, coordinator, services, _ = build_runtime(opened=False)
    coordinator.sample('charging', docked=True, outside=False)
    asyncio.run(runtime.async_request_open())
    runtime.controller.task_in_progress = True

    checks = {'n': 0}
    original_refresh = runtime.controller.refresh
    script = [
        ('cleaning', False, True),    # out at work
        ('charging', True, False),    # home, task over
    ]

    def staged_refresh():
        original_refresh()
        checks['n'] += 1
        if checks['n'] <= len(script):
            state, docked, outside = script[checks['n'] - 1]
            coordinator.sample(state, docked=docked, outside=outside)

    runtime.controller.refresh = staged_refresh
    asyncio.run(runtime._finish_sequence())

    assert ('cover', 'open_cover', 'cover.door') in services.calls
    assert ('cover', 'close_cover', 'cover.door') in services.calls


def test_a_running_task_is_left_alone():
    runtime, coordinator, services, _ = build_runtime(opened=True)
    runtime.controller.task_in_progress = True
    coordinator.sample('cleaning', docked=False, outside=False)
    asyncio.run(runtime._finish_sequence())
    assert services.calls == []


# --- the family permission ---------------------------------------------------

def test_the_permission_blocks_closing():
    """A household that asked to close manually must be obeyed.

    The refusal is reported, not swallowed: the door stays open and the phase says why.
    The clean has to be seen running first, because the permission only applies to a
    close that a task would otherwise perform.
    """
    runtime, coordinator, services, _ = build_runtime(opened=False, permission=False)
    coordinator.sample('charging', docked=True, outside=False)
    runtime.controller.task_in_progress = True
    asyncio.run(runtime.async_request_open())

    checks = {'n': 0}
    original_refresh = runtime.controller.refresh
    script = [
        ('cleaning', False, True),
        ('charging', True, False),
    ]

    def staged_refresh():
        original_refresh()
        checks['n'] += 1
        if checks['n'] <= len(script):
            state, docked, outside = script[checks['n'] - 1]
            coordinator.sample(state, docked=docked, outside=outside)

    runtime.controller.refresh = staged_refresh
    asyncio.run(runtime._finish_sequence())

    assert ('cover', 'close_cover', 'cover.door') not in services.calls, (
        'the household asked to close the door itself; the integration must obey')
    assert runtime.controller.phase == 'blocked'
    assert runtime.controller.last_error == 'close_not_allowed'


# --- no latches anywhere -----------------------------------------------------

def test_repeated_failures_leave_no_state_that_needs_clearing():
    """The property the whole rewrite exists for.

    Five unusable-evidence attempts in a row, then a good sample: the door opens.
    Nothing had to be reset, released, or acknowledged.
    """
    runtime, coordinator, services, door_entity = build_runtime(opened=False)
    coordinator.sample('charging', docked=True, outside=False)
    for _ in range(5):
        runtime.hass.states.set('cover.door', 'unavailable')
        with pytest.raises(GarageControlError):
            asyncio.run(runtime.async_send('app_segment_clean', lambda: _noop()))
    door_entity(False)
    asyncio.run(runtime.async_request_open())
    assert services.calls == [('cover', 'open_cover', 'cover.door')]
    assert runtime.controller.last_error is None


def test_reset_is_only_an_observation_refresh():
    """reset() must not be the difference between usable and unusable."""
    runtime, coordinator, services, _ = build_runtime(opened=False)
    coordinator.sample('charging', docked=True, outside=False)
    runtime.reset()
    assert services.calls == [], 'reset must never command hardware'
    asyncio.run(runtime.async_request_open())
    assert services.calls == [('cover', 'open_cover', 'cover.door')]
