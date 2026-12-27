"""Ordinary controlled departure uses the calibrated sweep without exact live wall cells."""
import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from test_fixed_dock_status import dock, poll
from test_cabinet_sweep_exit import cabinet
from test_door_sweep_map_reference import WALLS
from test_garage_post_pause_map import response_frame
from _garage_pkg.garage_door import GarageControlError
from _garage_pkg.exit_permission import frame_id


CHANGED_WALLS = (WALLS - {(-12, y) for y in range(4)}) | {(-11, 1), (-11, 2)}


def change_frame(rig, point=(16, 31), charger=(14, 30)):
    # Four wall cells disappear and two appear, with common map drift.
    raw = rig.trait.raw_api_response = response_frame(point, charger, walls=CHANGED_WALLS)
    c = rig.runtime.coordinator
    c.garage_dock_reference = replace(c.garage_dock_reference, content_id=frame_id(raw),
                                       x=point[0], y=point[1], charger_x=charger[0], charger_y=charger[1])


def prepare(monkeypatch):
    rig = dock(monkeypatch, point=(16, 31), charger=(14, 30))
    poll(rig)
    rt = rig.runtime
    rt.async_control_command = AsyncMock()
    rt._await_controlled_exit_arrival = AsyncMock()
    return rig


@pytest.mark.parametrize('when', ['before', 'already_open', 'after_open'])
def test_ordinary_exit_opens_and_sends_same_target_despite_changed_walls(monkeypatch, when):
    rig = prepare(monkeypatch)
    rt = rig.runtime
    expected = rt._controlled_exit_settings()
    if when == 'after_open':
        rt.publish = lambda: change_frame(rig)
    else:
        change_frame(rig)
        assert rt._docked_clearance() == 'map_reference_walls_changed'
        target = rt.exit_target_attributes().get('controlled_exit_target')
        assert target == [expected['x'], expected['y']]
    rig.robot.opened = when == 'already_open'
    asyncio.run(rt._run_controlled_exit())
    assert rig.robot.events == ([] if when == 'already_open' else ['open_cover'])
    rt.async_control_command.assert_awaited_once_with('app_goto_target', [expected['x'], expected['y']])
    rt._await_controlled_exit_arrival.assert_awaited_once()
    assert rt._docked_clearance() == 'map_reference_walls_changed'


@pytest.mark.parametrize('failure', ['floor', 'generation', 'missing_map', 'charger', 'robot',
                                    'revision', 'lost_contact', 'stale_frame'])
def test_opening_does_not_authorize_goto_if_other_evidence_changes(monkeypatch, failure):
    rig = prepare(monkeypatch)
    rt = rig.runtime
    api = rt.coordinator.properties_api

    def after_open():
        if rt.controller.phase != 'controlled_exit':
            return
        change_frame(rig)
        if failure == 'floor':
            api.status.current_map = 1
        elif failure == 'generation':
            api.maps.current_map_info.add_time = 100
        elif failure == 'missing_map':
            api.maps.current_map_info = None
        elif failure == 'charger':
            change_frame(rig, (100, 0), (100, 0))
        elif failure == 'robot':
            change_frame(rig, (4306, 0))
        elif failure == 'revision':
            rig.record['revision'] = 'mismatch'
        elif failure == 'lost_contact':
            rig.robot.opened = False
        else:
            rt.coordinator.garage_dock_reference = None

    rt.publish = after_open
    with pytest.raises(GarageControlError):
        asyncio.run(rt._run_controlled_exit())
    assert rig.robot.events == ['open_cover']
    rt.async_control_command.assert_not_awaited()


def test_non_exit_still_requires_exact_wall_match(monkeypatch):
    rig = prepare(monkeypatch)
    change_frame(rig)
    rt = rig.runtime
    with pytest.raises(GarageControlError, match='map_reference_walls_changed'):
        asyncio.run(rt.async_request_open())
    rig.robot.opened = True
    rt.controller.refresh()
    with pytest.raises(GarageControlError, match='map_reference_walls_changed'):
        rt._require_open_dispatch(rt.controller._command_epoch)
    assert not rig.robot.events


def test_wall_change_allows_arrival_but_not_closing(monkeypatch):
    rig = cabinet(monkeypatch)
    rt, c = rig.runtime, rig.runtime.coordinator
    rt.controller.phase = 'controlled_exit'
    assert rt.controller.controlled_exit_arrived((1700, 0))
    raw = rig.trait.raw_api_response = response_frame((1700, 0), walls=CHANGED_WALLS)
    c.garage_position_sample = replace(c.garage_position_sample, content_id=frame_id(raw))
    rt.controller.refresh()
    assert rt.controller.controlled_exit_arrived((1700, 0))
    assert not rt.controller.robot_outside()
    assert rt.departure_distance_mm() is None
    rt.controller.phase = 'outside'
    rt.controller.refresh()
    assert not rt.controller.robot_outside()


@pytest.mark.parametrize('failure', [None, 'in_motion', 'edge', 'floor', 'charger', 'old_frame',
                                      'lost_contact', 'one_sample', 'target_changed'])
def test_changed_walls_through_clean_dispatch(monkeypatch, failure):
    rig = dock(monkeypatch, point=(16, 31), charger=(14, 30))
    poll(rig)
    change_frame(rig)
    rt, c = rig.runtime, rig.runtime.coordinator
    rt._finish_sequence = AsyncMock()
    rt.clock = lambda: rig.robot.now
    samples = []

    async def goto(name, params):
        assert rig.robot.opened and name == 'app_goto_target' and params == [1700, 0]
        rig.robot.events.append('goto')

    async def next_poll(_delay):
        if not samples:
            state, point = 'going_to_target', (1700, 0)
        else:
            state = 'going_to_target' if failure == 'in_motion' else 'idle'
            point = (1600, 0) if failure == 'edge' else (1700, 0)
        rig.robot.now += 1
        if len(samples) == 3:
            rig.robot.now += 121  # deterministic timeout for rejected positions
            return
        if failure == 'one_sample' and len(samples) == 2:
            samples.append('cached')
            return
        samples.append(state)
        charger = (150, 0) if failure == 'charger' else (14, 30)
        raw = rig.trait.raw_api_response = response_frame(point, charger, walls=CHANGED_WALLS)
        stamp = datetime.fromtimestamp(rig.robot.now, UTC)
        c.garage_status_sample.update(state=state, sampled_at=stamp, request_started_at=stamp, map_flag=0)
        c.last_map_position_update = stamp
        c.resolve_vacuum_position = lambda: NS(x=point[0], y=point[1], trusted=True)
        c.garage_position_sample = replace(
            c.garage_dock_reference, state=state, x=point[0], y=point[1], content_id=frame_id(raw),
            charger_x=charger[0], charger_y=charger[1], request_id=1 + len(samples),
            requested_at=c.garage_dock_reference.requested_at if failure == 'old_frame' else stamp,
            completed_at=stamp)
        if failure == 'floor':
            c.properties_api.status.current_map = 1
        if failure == 'lost_contact':
            rig.robot.opened = False
        if failure == 'target_changed':
            rt.binding['controlled_exit_distance_mm'] = 150

    async def clean():
        assert samples == ['going_to_target', 'idle', 'idle']
        rig.robot.events.append('clean')

    rt.async_control_command = goto
    monkeypatch.setattr(asyncio, 'sleep', next_poll)
    run = rt._dispatch_clean_locked('app_segment_clean', clean)
    if failure:
        with pytest.raises(GarageControlError):
            asyncio.run(run)
        assert rig.robot.events == ['open_cover', 'goto']
    else:
        asyncio.run(run)
        assert rig.robot.events == ['open_cover', 'goto', 'clean']
        assert not rt.controller.robot_outside()
