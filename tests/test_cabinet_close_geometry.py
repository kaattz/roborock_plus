"""The saved v3 sweep governs both automatic and requested closing."""
import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest

from garage_verified import publish_frame
from test_exit_wall_changes import CHANGED_WALLS, change_frame
from test_fixed_dock_status import charging_polls, dock, poll
from test_garage_post_pause_map import WALLS, confirm_map, response_frame
from _garage_pkg.exit_permission import frame_id
from _garage_pkg.garage_door import GarageControlError


def opened(monkeypatch):
    rig = dock(monkeypatch)
    rig.robot.opened = True
    rt = rig.runtime
    rt.controller.task_in_progress = True
    rt._zone_provider = lambda: pytest.fail('unexpected rectangle fallback')
    rt.controller.clock = rt.clock = lambda: rig.robot.now
    return rig


def position_frame(rig, index, walls, *, x=3200, charger=(0, 0), state='segment_cleaning'):
    rig.robot.now += 1
    stamp = datetime.fromtimestamp(rig.robot.now, UTC)
    raw = rig.trait.raw_api_response = response_frame((x, 0), charger, walls=walls, index=index)
    c = rig.runtime.coordinator
    c.resolve_vacuum_position = lambda: NS(x=x, y=0, trusted=True)
    c.garage_status_sample.update(state=state, in_cleaning=int(state == 'segment_cleaning'),
                                  in_returning=int(state == 'returning_home'),
                                  request_started_at=stamp, sampled_at=stamp)
    publish_frame(c, replace(c.garage_dock_reference, request_id=index, requested_at=stamp,
                              completed_at=stamp, state=state, x=x, y=0,
                              charger_x=charger[0], charger_y=charger[1], content_id=frame_id(raw)))
    rig.runtime.observe_status()


@pytest.mark.parametrize('scene', ['baseline', 'changed', 'restored'])
def test_departure_counts_fresh_cleaning_frames(monkeypatch, scene):
    rig = opened(monkeypatch)
    rt = rig.runtime

    async def run():
        for t in range(16):
            walls = WALLS if scene == 'baseline' or (scene == 'restored' and t >= 8) else CHANGED_WALLS
            position_frame(rig, t + 2, walls, x=3100 + t)
            assert rt.controller.robot_outside()
            assert rt.departure_distance_mm() == pytest.approx(1500 + t)
            assert not rig.robot.events
            await rt._sequence_step(False)
        assert rig.robot.events == ['close_cover']
        assert rt.controller.phase == 'closed_outside'

    asyncio.run(run())


@pytest.mark.parametrize('failure', ['near', 'floor', 'moved', 'stale', 'mismatch', 'duplicate'])
def test_invalid_frame_resets_close_timer(monkeypatch, failure):
    rig = opened(monkeypatch)
    rt = rig.runtime

    async def run():
        for t in range(17):
            bad = t == 14
            rt.coordinator.properties_api.status.current_map = int(bad and failure == 'floor')
            x = 3200 + t
            if bad:
                x = {'near': 3099, 'duplicate': x - 1}.get(failure, x)
            position_frame(rig, t + 2, CHANGED_WALLS, x=x,
                           charger=(100, 0) if bad and failure == 'moved' else (0, 0))
            if bad and failure == 'stale':
                rig.robot.now += 30
            if bad and failure == 'mismatch':
                rig.trait.raw_api_response = response_frame((4000, 0))
            await rt._sequence_step(False)
            if t == 13:
                assert rt.controller._window.first_end is not None
            if bad:
                assert rt.controller._window.first_end is None
        assert not rig.robot.events

    asyncio.run(run())


@pytest.mark.parametrize('state', ['charging', 'charging_complete'])
def test_dock_close_with_changed_walls(monkeypatch, state):
    rig = opened(monkeypatch)
    rt = rig.runtime
    change_frame(rig)
    charging_polls(rig, state=state)
    assert asyncio.run(rt._sequence_step(False))
    assert rig.robot.events == ['close_cover']


def request_close_reason(rt):
    try:
        asyncio.run(rt.async_request_close())
    except GarageControlError as err:
        return err.reason
    return None


@pytest.mark.parametrize('scene', ['baseline', 'changed'])
def test_requested_dock_close(monkeypatch, scene):
    rig = opened(monkeypatch)
    rt = rig.runtime
    rt.controller.task_in_progress = False
    if scene == 'changed':
        change_frame(rig)
    poll(rig)
    assert request_close_reason(rt) is None
    assert rig.robot.events == ['close_cover']


@pytest.mark.parametrize('scenario', ['baseline', 'changed', 'near', 'floor', 'moved', 'stale',
                                      'task', 'contact', 'lost_frame', 'cancel'])
def test_requested_idle_close(monkeypatch, scenario):
    rig = opened(monkeypatch)
    rt = rig.runtime
    rt.controller.task_in_progress = False
    rt.controller.binding['operation_timeout_seconds'] = 20
    walls = WALLS if scenario == 'baseline' else CHANGED_WALLS
    position_frame(rig, 2, walls, state='idle')
    ticks = 0

    async def advance(_delay):
        nonlocal ticks
        ticks += 1
        assert not rig.robot.events
        bad = ticks == 15
        position_frame(rig, ticks + 2, walls, x=3099 if bad and scenario == 'near' else 3099 + ticks,
                       state='segment_cleaning' if bad and scenario == 'task' else 'idle',
                       charger=(100, 0) if bad and scenario == 'moved' else (0, 0))
        if bad and scenario == 'floor':
            rt.coordinator.properties_api.status.current_map = 1
        if bad and scenario == 'stale':
            rig.robot.now += 30
        if bad and scenario == 'contact':
            rig.robot.opened = False
        if bad and scenario == 'lost_frame':
            rt.coordinator.garage_position_sample = None
        if bad and scenario == 'cancel':
            raise asyncio.CancelledError

    rt.controller.sleep = advance
    if scenario in ('baseline', 'changed'):
        assert request_close_reason(rt) is None
        assert ticks == 16
        assert rig.robot.events == ['close_cover']
    else:
        with pytest.raises(asyncio.CancelledError if scenario == 'cancel' else GarageControlError):
            asyncio.run(rt.async_request_close())
        assert ticks == 15
        assert not rig.robot.events
    assert not rt.controller.collecting_close_position
    if scenario != 'baseline':
        position_frame(rig, 50, CHANGED_WALLS, state='idle')
        assert rt.departure_distance_mm() is None


def test_requested_close_protects_against_return_during_travel(monkeypatch):
    rig = opened(monkeypatch)
    rt = rig.runtime
    ctl = rt.controller
    ctl.task_in_progress = False
    ctl.binding['operation_timeout_seconds'] = 25
    position_frame(rig, 2, CHANGED_WALLS, state='idle')
    original = ctl.door_observation
    events = rig.robot.events

    def observed():
        if not events:
            return original()
        return dict(original(), closing=True, moving=True, position=50,
                    open_contact='on', close_contact='on')

    async def move(direction):
        events.append(direction)

    async def stop():
        events.append('stop')

    async def pause():
        events.append('pause')
        index = rt.coordinator.garage_position_sample.request_id + 1
        position_frame(rig, index, CHANGED_WALLS, state='paused')

    async def advance(_delay):
        index = rt.coordinator.garage_position_sample.request_id + 1
        state = 'returning_home' if events else 'idle'
        position_frame(rig, index, CHANGED_WALLS, x=3200 + index, state=state)

    ctl.door_observation = observed
    ctl.move_door, ctl.stop_door, ctl.protective_pause = move, stop, pause
    ctl.sleep = advance
    assert request_close_reason(rt) == 'close_stop_unverified'
    assert events[0] == 'close' and sorted(events[1:]) == ['pause', 'stop']
    assert ctl.held_at_door and not ctl.collecting_close_position


async def return_for_mop(rig, *, early_visit=False):
    """Replay the automatic passage while the door is already open."""
    rt = rig.runtime
    state = 'going_to_wash_the_mop'
    poll(rig, state=state, in_cleaning=1, in_returning=1)

    async def read_pause():
        poll(rig, state='paused', in_cleaning=1, in_returning=0)

    async def command(name, *, refresh=True):
        rig.robot.events.append(name)
        if name == 'app_resume' and early_visit:
            poll(rig, state='detaching_the_mop', in_cleaning=1, in_returning=0)

    async def read_resume():
        # As in the coordinator, publish a new snapshot after the command.
        rt.coordinator.garage_status_sample = dict(rt.coordinator.garage_status_sample)
        poll(rig, state=state, in_cleaning=1, in_returning=1)

    rt.controller.read_return_status = read_pause
    rt.async_control_command = command
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rt.controller, 'sleep', rig.robot.advance)
        patch.setattr(rt.coordinator, 'async_refresh', read_resume)
        assert await rt._handle_return()
    assert rig.robot.events[-3:] == ['app_pause', 'open_cover', 'app_resume']
    assert rt.controller.is_on_the_way_back()


@pytest.mark.parametrize('visit', ['detaching_the_mop', 'attaching_the_mop', 'washing_the_mop',
                                   'washing_the_mop_2', 'emptying_the_bin', 'charging'])
def test_mid_task_visit_then_departure(monkeypatch, visit):
    rig = opened(monkeypatch)
    rt, ctl = rig.runtime, rig.runtime.controller

    async def run():
        await return_for_mop(rig)
        poll(rig, state=visit, in_cleaning=1, in_returning=0)
        assert not await rt._sequence_step(False)
        assert ctl.task_in_progress and ctl._window.first_end is None
        if visit != 'charging':
            assert not ctl.robot_docked()
            assert rt._docked_clearance() is not None
        for t in range(16):
            position_frame(rig, t + 2, CHANGED_WALLS, x=3100 + t)
            assert 'close_cover' not in rig.robot.events
            assert not await rt._sequence_step(False)
            if t == 0:
                assert not ctl.is_on_the_way_back()
        assert rig.robot.events == ['app_pause', 'open_cover', 'app_resume', 'close_cover']
        assert ctl.phase == 'closed_outside'
        assert ctl.return_completed and ctl._return_dispatch is None

    asyncio.run(run())


@pytest.mark.parametrize('marker', [(28, 45), (26, 32), (21, 67), (46, 36), (-172, 36)])
def test_relative_close_after_mop_detachment(monkeypatch, marker):
    """Dec 27 marker offsets. Robot path and independent 1 Hz frames are simulated."""
    rig = opened(monkeypatch)
    rt, ctl = rig.runtime, rig.runtime.controller

    async def run():
        await return_for_mop(rig)
        poll(rig, state='detaching_the_mop', in_cleaning=1, in_returning=0)
        await rt._sequence_step(False)
        for t in range(16):
            position_frame(rig, t + 2, CHANGED_WALLS, x=3200+t, charger=marker)
            assert ctl.contained_position() == (3200+t, 0)
            assert ctl.robot.position_sample.charger_x == marker[0]
            assert 'close_cover' not in rig.robot.events
            await rt._sequence_step(False)
        assert rig.robot.events == ['app_pause', 'open_cover', 'app_resume', 'close_cover']
        assert ctl.phase == 'closed_outside'

    asyncio.run(run())


@pytest.mark.parametrize(('x', 'offset', 'outside', 'distance'), [
    (3080, -40, True, 1480), (3120, 40, True, 1480),
    (2380, -40, True, 780), (2420, 40, True, 780),
    (1580, -40, False, 0), (1620, 40, False, 0),
    (3153, 53, True, 1500), (2453, 53, True, 800),
])
def test_relative_and_raw_clearance_veto(monkeypatch, x, offset, outside, distance):
    rig = opened(monkeypatch)
    rt = rig.runtime
    position_frame(rig, 2, CHANGED_WALLS, x=x, charger=(offset, 0))
    assert rt.controller.robot_outside() is outside
    assert rt.departure_distance_mm() == pytest.approx(distance)
    assert rt.controller._outside_clear('departure', 2) is (distance >= 1500)
    if distance < 800:
        with pytest.raises(GarageControlError, match='close_aborted_robot_approaching'):
            rt.controller._outside_clear('departure', 2, moving=True)
    else:
        assert rt.controller._outside_clear('departure', 2, moving=True)


@pytest.mark.parametrize('change', ['jump', 'swing', 'drift', 'missing', 'floor', 'revision',
                                    'generation', 'raw', 'return'])
def test_relative_close_drops_broken_window(monkeypatch, change):
    rig = opened(monkeypatch)
    rt, ctl = rig.runtime, rig.runtime.controller

    async def run():
        for t in range(15):
            last_shift = 49 if change in ('swing', 'drift') and t == 14 else 0
            position_frame(rig, t + 2, CHANGED_WALLS, x=3200 + t, charger=(28 + last_shift, 45))
            await rt._sequence_step(False)
        assert ctl._window.first_end is not None
        shift = {'jump': 50, 'swing': -49, 'drift': 60}.get(change, 0)
        position_frame(rig, 17, CHANGED_WALLS, x=3215, charger=(28 + shift, 45))
        if change == 'missing':
            rt.coordinator.garage_position_sample = None
        elif change == 'floor':
            rt.coordinator.properties_api.status.current_map = 1
        elif change == 'revision':
            rig.record['revision'] = 'invalid'
        elif change == 'generation':
            rt.coordinator.properties_api.maps.current_map_info.add_time += 1
        elif change == 'raw':
            rig.trait.raw_api_response = response_frame((3216, 0), (28, 45))
        elif change == 'return':
            rt.coordinator.garage_status_sample['in_returning'] = 1
        await ctl.update_after_departure()
        assert ctl._window.first_end is None
        assert not rig.robot.events

    asyncio.run(run())


def test_relative_close_preserves_parked_body_offset(monkeypatch):
    rig = opened(monkeypatch)
    rt = rig.runtime
    rt._zone_provider = lambda: NS(min_x=-3000, max_x=3000, min_y=-3000, max_y=3000)
    parsed = rig.map_at((0, 0))
    parsed.charger = NS(x=-100, y=0)
    confirm_map(rig, response_frame((0, 0), (-100, 0)), parsed, (0, 0))
    # The charger starts 100 mm behind the parked centre. Both points shift by 53 mm.
    position_frame(rig, 2, CHANGED_WALLS, x=3153, charger=(-47, 0))
    assert rt.controller.contained_position() == (3153, 0)
    assert rt.departure_distance_mm() == pytest.approx(1500)


@pytest.mark.parametrize('risk', ['near_relative', 'near_raw', 'jump', 'swing', 'generation', 'missing', 'return'])
def test_relative_close_protects_during_motion(monkeypatch, caplog, risk):
    rig = opened(monkeypatch)
    rt, ctl = rig.runtime, rig.runtime.controller
    original = ctl.door_observation
    events = rig.robot.events
    marker = (-53, 0) if risk == 'near_raw' else (53, 0)
    ticks = 0

    def observed():
        if not events:
            return original()
        return dict(original(), closing=True, moving=True, position=50,
                    open_contact='on', close_contact='on')

    async def move(direction):
        events.append(direction)

    async def stop():
        events.append('stop')

    async def pause():
        events.append('pause')
        position_frame(rig, 20, CHANGED_WALLS, state='paused')

    async def advance(_delay):
        nonlocal ticks
        ticks += 1
        previous = rt.coordinator.garage_position_sample.request_id
        if risk == 'swing':
            assert previous in (17, 18)
            position_frame(rig, previous + 1, CHANGED_WALLS, x=3300 + previous,
                           charger=(102 if previous == 17 else 4, 0))
            return
        assert previous == 17
        position_frame(rig, 18, CHANGED_WALLS,
                       x={'near_relative': 2452, 'near_raw': 2399}.get(risk, 3216),
                       charger=(103, 0) if risk == 'jump' else marker,
                       state='returning_home' if risk == 'return' else 'segment_cleaning')
        if risk == 'missing':
            rt.coordinator.garage_position_sample = None
        elif risk == 'generation':
            rt.coordinator.properties_api.maps.current_map_info.add_time += 1

    async def run():
        for t in range(16):
            position_frame(rig, t + 2, CHANGED_WALLS, x=3200 + t, charger=marker)
            assert not events
            await ctl.update_after_departure(pause=pause)
        assert ticks == (2 if risk == 'swing' else 1)
        cause = ('close_aborted_robot_approaching' if risk in ('near_raw', 'near_relative', 'return')
                 else 'close_aborted_position_lost')
        assert 'cause=' + cause in caplog.text
        assert events[0] == 'close' and sorted(events[1:]) == ['pause', 'stop']
        assert ctl.held_at_door and ctl.last_error == 'close_stop_unverified'

    ctl.door_observation = observed
    ctl.move_door, ctl.stop_door, ctl.sleep = move, stop, advance
    asyncio.run(run())


def test_maintenance_before_observed_resume_keeps_door_watch(monkeypatch):
    rig = opened(monkeypatch)
    asyncio.run(return_for_mop(rig, early_visit=True))
    assert rig.runtime.controller._return_dispatch is not None
    assert not rig.runtime.controller.return_completed


def test_mop_visit_cannot_erase_a_door_fault(monkeypatch):
    rig = opened(monkeypatch)
    rt = rig.runtime

    async def run():
        await return_for_mop(rig)
        rig.robot.opened = False
        rt.controller.refresh()
        rig.robot.opened = True
        poll(rig, state='detaching_the_mop', in_returning=0, in_cleaning=1)
        assert not rt.controller.return_completed
        assert rt.controller.held_at_door
        await rt.controller._protecting_return
        assert rt.controller.held_at_door
        assert rig.robot.events[-1] == 'app_pause'

    asyncio.run(run())


def test_new_return_after_mop_visit_requires_another_pause(monkeypatch):
    rig = opened(monkeypatch)

    async def run():
        await return_for_mop(rig)
        poll(rig, state='detaching_the_mop', in_returning=0, in_cleaning=1)
        position_frame(rig, 2, CHANGED_WALLS, x=3100)
        await rig.runtime._sequence_step(False)
        await return_for_mop(rig)
        assert rig.robot.events == ['app_pause', 'open_cover', 'app_resume'] * 2

    asyncio.run(run())


@pytest.mark.parametrize('case', ['missing', 'push', 'old', 'floor', 'manual', 'approaching',
                                  'in_returning', 'unknown', 'idle'])
def test_unverified_visit_never_releases_return(monkeypatch, case):
    rig = opened(monkeypatch)
    rt, ctl = rig.runtime, rig.runtime.controller

    async def run():
        if case == 'manual':
            ctl.begin_manual_return()
        else:
            await return_for_mop(rig)
        if case == 'push':
            rt.observe_live_status('detaching_the_mop', 0, from_push=True)
        elif case == 'old':
            rt.coordinator.garage_status_sample.update(
                state='detaching_the_mop', in_returning=0,
                request_started_at=datetime.fromtimestamp(ctl._return_dispatch[1] - 1, UTC))
            rt.observe_status()
        elif case != 'missing':
            if case == 'floor':
                rt.coordinator.properties_api.status.current_map = 1
            state = {'approaching': 'going_to_wash_the_mop', 'unknown': 'unknown',
                     'idle': 'idle'}.get(case, 'detaching_the_mop')
            poll(rig, state=state, in_cleaning=1, in_returning=int(case == 'in_returning'))
            rt.coordinator.properties_api.status.current_map = 0
        for t in range(17):
            position_frame(rig, t + 2, CHANGED_WALLS, x=3200 + t)
            await rt._sequence_step(False)
        assert ctl.is_on_the_way_back() and ctl._window.first_end is None
        assert 'close_cover' not in rig.robot.events

    asyncio.run(run())


@pytest.mark.parametrize('requested', [False, True])
@pytest.mark.parametrize('failure', ['moved', 'wrong_floor', 'conflict', 'mid_task', 'missing'])
def test_changed_walls_cannot_override_dock_conflicts(monkeypatch, failure, requested):
    rig = opened(monkeypatch)
    rt = rig.runtime
    change_frame(rig, point=(800, 0) if failure == 'conflict' else (0, 0),
                 charger=(100, 0) if failure == 'moved' else (0, 0))
    if failure == 'wrong_floor':
        rt.coordinator.properties_api.status.current_map = 1
    if failure == 'missing':
        rt.coordinator.garage_dock_reference = None
    poll(rig, in_cleaning=int(failure == 'mid_task'))
    if requested:
        rt.controller.task_in_progress = False
        with pytest.raises(GarageControlError):
            asyncio.run(rt.async_request_close())
    else:
        asyncio.run(rt._sequence_step(False))
    assert not rig.robot.events
