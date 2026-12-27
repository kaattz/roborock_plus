"""Replay the event-loop turn between a settled departure and close dispatch."""
import asyncio

import pytest
from test_cabinet_close_geometry import CHANGED_WALLS, opened, position_frame


async def settle(rig, first, *, before_dispatch=None):
    """Feed 16 independent, one-second positions. The last completes 15 seconds."""
    for index in range(first, first + 16):
        assert not rig.robot.events
        position_frame(rig, index, CHANGED_WALLS, x=3200 + index)
        if index == first + 15 and before_dispatch is not None:
            # Already queued when close_door schedules its dispatch coroutine.
            asyncio.get_running_loop().call_soon(before_dispatch)
        assert not await rig.runtime._sequence_step(False)


@pytest.mark.parametrize('change', ['missing', 'newer'])
def test_preflight_position_change_restarts_full_observation(monkeypatch, change):
    rig = opened(monkeypatch)
    rt, ctl = rig.runtime, rig.runtime.controller
    turns = []

    def change_position():
        turns.append((ctl._closing, list(rig.robot.events)))
        if change == 'missing':
            rt.coordinator.garage_position_sample = None
        else:
            position_frame(rig, 18, CHANGED_WALLS, x=3218)

    async def run():
        await settle(rig, 2, before_dispatch=change_position)
        assert turns == [(True, [])]
        assert not rig.robot.events
        assert not ctl.held_at_door and not ctl.close_interrupted
        assert ctl.task_in_progress and not ctl.collecting_close_position
        assert ctl.phase != 'blocked' and ctl.last_error is None
        assert rt._last_issue is None
        assert ctl._window.first_end is None
        await settle(rig, 19)
        assert rig.robot.events == ['close_cover']
        assert ctl.phase == 'closed_outside'

    asyncio.run(run())


@pytest.mark.parametrize(('change', 'reason'), [
    ('contact', 'feedback_unavailable'),
    ('return', 'close_aborted_robot_approaching'),
])
def test_preflight_lost_contact_or_return_is_not_a_missing_frame(monkeypatch, change, reason):
    rig = opened(monkeypatch)
    rt, ctl = rig.runtime, rig.runtime.controller
    observe = ctl.door_observation

    def interrupt():
        if change == 'return':
            position_frame(rig, 18, CHANGED_WALLS, state='returning_home')
        else:
            ctl.door_observation = lambda: dict(observe(), open_contact=None)
            rt.coordinator.garage_position_sample = None

    asyncio.run(settle(rig, 2, before_dispatch=interrupt))
    assert not rig.robot.events and not ctl.close_interrupted
    assert ctl.phase == 'blocked'
    assert ctl.last_error == rt._last_issue == reason


def test_position_lost_after_dispatch_still_stops_and_pauses(monkeypatch):
    rig = opened(monkeypatch)
    rt, ctl = rig.runtime, rig.runtime.controller
    events = rig.robot.events
    observe = ctl.door_observation

    async def move(direction):
        events.append(direction)
        ctl.door_observation = lambda: dict(observe(), closing=True, moving=True, position=50,
                                            open_contact='on', close_contact='on')
        rt.coordinator.garage_position_sample = None

    async def stop():
        events.append('stop')

    async def pause():
        events.append('pause')
        position_frame(rig, 18, CHANGED_WALLS, state='paused')

    ctl.move_door, ctl.stop_door, rt._pause_robot = move, stop, pause
    asyncio.run(settle(rig, 2))
    assert events[0] == 'close' and sorted(events[1:]) == ['pause', 'stop']
    assert ctl.held_at_door and ctl.close_interrupted
    assert ctl.last_error == rt._last_issue == 'close_stop_unverified'
