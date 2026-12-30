"""Ordinary cabinet, no independently measured dock error provider."""
import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest

from test_cabinet_sweep_exit import cabinet
from test_garage_post_pause_map import confirm_map, response_frame
from _garage_pkg.v1_map_access import frame_id
from _garage_pkg.garage_door import GarageControlError
from _garage_pkg.v1_map_position import GaragePositionSample


def dock(monkeypatch, *, point=(0, 0), charger=(0, 0), state='charging'):
    rig = cabinet(monkeypatch, (0, 0), state)
    rt, c = rig.runtime, rig.runtime.coordinator
    rt.controller.docked_clearance = rt._docked_clearance
    rt.controller.supports_stop = lambda: True
    rig.robot.state = state
    c.garage_position_sample = None
    stamp = c.garage_status_sample['sampled_at']
    raw = rig.trait.raw_api_response = response_frame(point, charger)
    c.garage_dock_reference = GaragePositionSample(
        1, stamp, stamp, frame_id(raw), 'robot', 0, state, *point, *charger)
    rt.observe_status()
    return rig


def poll(rig, seconds=1, **changes):
    rig.robot.now += seconds
    stamp = datetime.fromtimestamp(rig.robot.now, UTC)
    c = rig.runtime.coordinator
    c.garage_status_sample.update(request_started_at=stamp, sampled_at=stamp, **changes)
    rig.runtime.observe_status()


def charging_polls(rig, seconds=30, **changes):
    for _ in range(seconds):
        poll(rig, **changes)


def final_close_rig(monkeypatch):
    rig = dock(monkeypatch)
    rt = rig.runtime
    rt.clock = rt.controller.clock = lambda: rig.robot.now
    rt.binding.update(operation_timeout_seconds=90, dock_settle_seconds=5)
    rig.robot.opened = True
    rt.controller.task_in_progress = True
    return rig


@pytest.mark.parametrize('manual,settle,delay', [(False, 5, 30), (False, 35, 35), (True, 5, 5)])
def test_final_close_delay_only_for_cleaning(monkeypatch, manual, settle, delay):
    rig = final_close_rig(monkeypatch)
    rt = rig.runtime
    rt.binding['dock_settle_seconds'] = settle

    async def run():
        for second in range(1, delay + 1):
            poll(rig, state='charging' if second < 4 else 'charging_complete')
            if second == 5 and settle == 5:
                assert rt._docked_clearance() is None
            assert await rt._sequence_step(manual) is (second == delay)
            assert rig.robot.events == (['close_cover'] if second == delay else [])
    asyncio.run(run())


@pytest.mark.parametrize('interruption', ['maintenance', 'push', 'topup', 'gap'])
def test_final_close_restarts_charging_window(monkeypatch, interruption):
    rig = final_close_rig(monkeypatch)
    rt, c = rig.runtime, rig.runtime.coordinator

    async def run():
        # 15:07:13 first charge, 15:07:20 former close attempt, 15:07:21 emptying.
        charging_polls(rig, 7)
        assert not await rt._sequence_step(False)
        if interruption == 'maintenance':
            for state, seconds in [('emptying_the_bin', 4), ('docking', 1), ('attaching_the_mop', 12)]:
                charging_polls(rig, seconds, state=state)
                assert not rt.controller.robot_docked()
        elif interruption == 'push':
            rt.observe_live_status('emptying_the_bin', 0, from_push=True)
        elif interruption == 'topup':
            charging_polls(rig, 31, in_cleaning=1)
            assert not await rt._sequence_step(False)
        else:
            rig.robot.now += 3
        poll(rig, state='charging', in_cleaning=0)
        stamp = c.garage_status_sample['sampled_at']
        c.garage_dock_reference = replace(c.garage_dock_reference, request_id=2,
                                         requested_at=stamp, completed_at=stamp)
        charging_polls(rig, 29)
        assert not await rt._sequence_step(False)
        assert not rig.robot.events and rt.controller.last_error is None
        poll(rig)
        assert await rt._sequence_step(False)
        assert rig.robot.events == ['close_cover']
    asyncio.run(run())


def test_final_close_rechecks_new_charging_window_at_dispatch(monkeypatch):
    rig = final_close_rig(monkeypatch)
    rt, c = rig.runtime, rig.runtime.coordinator
    charging_polls(rig)

    def restart_charge():
        rt.observe_live_status('emptying_the_bin', 0, from_push=True)
        poll(rig)
        stamp = c.garage_status_sample['sampled_at']
        c.garage_dock_reference = replace(c.garage_dock_reference, request_id=2,
                                         requested_at=stamp, completed_at=stamp)
        charging_polls(rig, 5)
        assert rt._docked_clearance() is None

    async def run():
        asyncio.get_running_loop().call_soon(restart_charge)
        assert not await rt._sequence_step(False)
        assert not rig.robot.events and rt.controller.task_in_progress
        charging_polls(rig, 25)
        assert await rt._sequence_step(False)
        assert rig.robot.events == ['close_cover']
    asyncio.run(run())


def test_short_operation_timeout_still_blocks_final_close(monkeypatch):
    rig = final_close_rig(monkeypatch)
    rt = rig.runtime
    rt.binding['operation_timeout_seconds'] = 10

    async def run():
        assert not await rt._sequence_step(False)
        charging_polls(rig, 10)
        assert await rt._sequence_step(False)
        assert not rig.robot.events and rt.controller.last_error == 'dock_clearance_unverified'
    asyncio.run(run())


@pytest.mark.parametrize('state', ['charging', 'charging_complete'])
def test_stable_charging_uses_reviewed_center_and_keeps_waypoint(monkeypatch, state):
    rig = dock(monkeypatch, point=(16, 31), charger=(14, 30), state=state)
    rt = rig.runtime
    assert rt._docked_clearance() == 'dock_clearance_unverified'
    rig.robot.now += 1
    rt.observe_status()  # cached poll
    assert rt._docked_clearance() == 'dock_clearance_unverified'
    poll(rig)
    assert rt._docked_clearance() is None
    assert rt.exit_target_attributes()['controlled_exit_target'] == [1700, 0]
    asyncio.run(rt.async_request_open())
    assert rig.robot.events == ['open_cover']


@pytest.mark.parametrize('change', [
    'docking', 'washing_the_mop', 'docked', 'return', 'push', 'lost', 'stale',
    'floor', 'device', 'changed', 'moved', 'old_point', 'touch', 'unknown_task',
])
def test_fixed_point_never_overrides_a_conflict(monkeypatch, change):
    point, charger = {
        'moved': ((200, 0), (200, 0)), 'old_point': ((4306, 0), (0, 0)),
        'touch': ((800, 0), (0, 0)),
    }.get(change, ((0, 0), (0, 0)))
    rig = dock(monkeypatch, point=point, charger=charger)
    rt, c = rig.runtime, rig.runtime.coordinator
    poll(rig)
    if change in ('docking', 'washing_the_mop', 'docked'):
        poll(rig, state=change)
    elif change == 'return':
        poll(rig, in_returning=1)
    elif change == 'unknown_task':
        poll(rig, in_cleaning=None)
    elif change == 'push':
        rt.observe_live_status('cleaning', 0, from_push=True)
    elif change == 'lost':
        c.garage_dock_reference = None
    elif change == 'stale':
        rig.robot.now += 10
        rt.controller.refresh()
    elif change == 'floor':
        c.properties_api.status.current_map = 1
    elif change == 'device':
        c.duid = 'another'
    elif change == 'changed':
        rig.record['revision'] = 'mismatch'
    assert rt._docked_clearance() is not None
    with pytest.raises(GarageControlError):
        rt._controlled_exit_settings()
    assert not rig.robot.events


def test_final_close_waits_for_second_poll_and_does_not_close_mid_task(monkeypatch):
    rig = dock(monkeypatch)
    rt = rig.runtime
    rig.robot.opened = True
    rt.controller.task_in_progress = True
    async def finish():
        assert not await rt._sequence_step(False)
        poll(rig, in_cleaning=1)
        assert not await rt._sequence_step(False)
        assert not rig.robot.events
        poll(rig, in_cleaning=0)
        assert not await rt._sequence_step(False)
        charging_polls(rig)
        assert not await rt._sequence_step(False)  # map from the mid-task visit
        assert not rig.robot.events
        c = rt.coordinator
        stamp = c.garage_status_sample['sampled_at']
        c.garage_dock_reference = replace(c.garage_dock_reference, request_id=2,
                                           requested_at=stamp, completed_at=stamp)
        assert await rt._sequence_step(False)
    asyncio.run(finish())
    assert rig.robot.events == ['close_cover']


@pytest.mark.parametrize('point,remaining', [((29, 0), True), ((30, 0), False),
                                             ((31, 0), False), ((0, 30), False)])
def test_eighty_mm_gap_and_fifty_mm_margin(monkeypatch, point, remaining):
    rig = dock(monkeypatch, point=point)
    rt = rig.runtime
    for binding in (rt.binding, rt.controller.binding, rt.entry.options['garage_bindings']['robot']):
        binding.update(door_type='swing_single', door_width_mm=600, door_leaf_width_mm=600,
                       door_hinge_side='left', robot_diameter_mm=350, safety_margin_mm=50,
                       parked_body_to_door_gap_mm=80)
    rt._zone_provider = lambda: NS(min_x=-3000, max_x=3000, min_y=-3000, max_y=3000)
    confirm_map(rig, rig.response_bytes, rig.response_map, (0, 0))
    rt._zone_provider = lambda: pytest.fail('ordinary v3 read the rectangle')
    poll(rig)
    assert (rt._docked_clearance() is None) == remaining


def test_missing_map_timeout_leaves_open_and_reports(monkeypatch):
    rig = dock(monkeypatch)
    rt = rig.runtime
    rig.robot.opened = True
    rt.controller.task_in_progress = True
    rt.coordinator.garage_dock_reference = None
    poll(rig)
    assert not asyncio.run(rt._sequence_step(False))
    rt._dock_wait_started -= rt.binding['operation_timeout_seconds']
    assert asyncio.run(rt._sequence_step(False))
    assert rt.controller.last_error == 'dock_clearance_unverified'
    assert not rig.robot.events


@pytest.mark.parametrize('late', ['frame', 'dispatch'])
def test_final_close_never_dispatches_after_dock_wait_deadline(monkeypatch, late):
    rig = dock(monkeypatch)
    rt = rig.runtime
    rt.clock = rt.controller.clock = lambda: rig.robot.now
    rig.robot.opened = True
    rt.controller.task_in_progress = True
    charging_polls(rig)
    frame = rt.coordinator.garage_dock_reference
    rt.coordinator.garage_dock_reference = None

    async def run():
        assert not await rt._sequence_step(False)
        deadline = rt.clock() + rt.binding['operation_timeout_seconds']
        # Keep charging samples fresh so that only the wait deadline can veto closing.
        while rt.clock() < deadline - 1:
            poll(rig)
            assert not await rt._sequence_step(False)
        if late == 'frame':
            poll(rig)
        stamp = rt.coordinator.garage_status_sample['sampled_at']
        rt.coordinator.garage_dock_reference = replace(
            frame, request_id=2, requested_at=stamp, completed_at=stamp)
        assert rt._docked_clearance() is None
        if late == 'dispatch':
            # The map is ready, but the queued close will run just past the limit.
            asyncio.get_running_loop().call_soon(setattr, rig.robot, 'now', deadline + 0.01)
        assert await rt._sequence_step(False)
        assert not rig.robot.events and rig.robot.opened
        assert rt.controller.last_error == rt._last_issue == 'dock_clearance_unverified'
        assert not rt.controller.task_in_progress and not rt.controller.close_interrupted

    asyncio.run(run())


@pytest.mark.parametrize('fault', ['gap', 'expired', 'conflict'])
def test_final_close_dispatch_gap_preserves_original_deadline(monkeypatch, fault):
    rig = dock(monkeypatch)
    rt = rig.runtime
    rig.robot.opened = True
    rt.controller.task_in_progress = True
    charging_polls(rig)
    frame = rt.coordinator.garage_dock_reference

    async def run():
        rt.coordinator.garage_dock_reference = None
        assert not await rt._sequence_step(False)
        start = rt._dock_wait_started
        rt.coordinator.garage_dock_reference = frame
        replacement = replace(frame, x=800) if fault == 'conflict' else None
        asyncio.get_running_loop().call_soon(setattr, rt.coordinator, 'garage_dock_reference', replacement)
        finished = await rt._sequence_step(False)
        assert not rig.robot.events
        if fault == 'conflict':
            assert finished and rt.controller.last_error == 'dock_clearance_unverified'
            return
        assert not finished and rt.controller.last_error is None
        assert rt.controller.task_in_progress and rt._dock_wait_started == start
        if fault == 'expired':
            rt._dock_wait_started -= rt.binding['operation_timeout_seconds']
            assert await rt._sequence_step(False)
            assert not rig.robot.events and rt.controller.last_error == 'dock_clearance_unverified'
        else:
            rt.coordinator.garage_dock_reference = frame
            assert await rt._sequence_step(False)
            assert rig.robot.events == ['close_cover']

    asyncio.run(run())


def test_full_charge_does_not_revoke_stationary_position(monkeypatch):
    rig = dock(monkeypatch)
    poll(rig, state='charging_complete')
    assert rig.runtime._docked_clearance() is None


def test_open_door_does_not_bypass_new_task_interlock(monkeypatch):
    rig = dock(monkeypatch)
    rt = rig.runtime
    rig.robot.opened = True
    rt.binding['controlled_exit_enabled'] = False
    with pytest.raises(GarageControlError, match='dock_clearance_unverified'):
        asyncio.run(rt._dispatch_clean_locked('app_start', lambda: pytest.fail('premature clean')))
    poll(rig, in_cleaning=1)
    with pytest.raises(GarageControlError, match='garage_task_active'):
        asyncio.run(rt._dispatch_clean_locked('app_start', lambda: pytest.fail('clean during top-up')))


@pytest.mark.parametrize('loss', ['raw', 'dock', 'generation', 'revision', 'version'])
def test_dock_evidence_cannot_replace_a_reviewed_v3_record(monkeypatch, loss):
    from copy import deepcopy

    rig = dock(monkeypatch)
    poll(rig)
    rt = rig.runtime
    before = deepcopy(rig.record)
    rt._reviewed_sweep(use_saved_sweep=True, require_v3=True)
    assert before == rig.record
    if loss == 'raw':
        rig.trait.raw_api_response = response_frame((3, 4))
    elif loss == 'dock':
        rt.coordinator.garage_dock_reference = None
    elif loss == 'generation':
        info = rt.coordinator.properties_api.maps.current_map_info
        info.add_time += 1
        rt._parked_geometry(rt.controller.robot, use_saved_sweep=True, diagnose=True)
        with pytest.raises(GarageControlError, match='map_reference_generation_changed'):
            rt.return_map_generation(rig.record, info.add_time - 1)
        info.add_time -= 2
    elif loss == 'revision':
        rig.record['revision'] = 'obsolete'
    else:
        rig.record['passage_reference_version'] = 2
    with pytest.raises(GarageControlError):
        rt._parked_geometry(rt.controller.robot, use_saved_sweep=True, diagnose=True)
