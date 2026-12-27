"""A carried robot may still report its last room. Recovery never dispatches motion."""
import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from test_exit_dock_refresh import prepare, publish_map
from test_fixed_dock_status import charging_polls, poll

# isort: split
from _garage_pkg.door_sweep_store import STORAGE_KEY
from _garage_pkg.garage_door import GarageControlError


def parked(monkeypatch):
    rig = prepare(monkeypatch, gap=False)
    rt = rig.runtime
    rig.issues = []
    rt.hass.bus.async_fire = lambda event, data: rig.issues.append((data['reason'], data['active']))
    assert rt.controller.closed_confirmed() and rt.controller.phase == 'idle'
    # prepare() has already completed one second of continuous charging.
    assert rig.robot.now - rt._dock_polls.first_end == 1
    rig.original = rt.coordinator.garage_dock_reference
    rt.coordinator.garage_dock_reference = None
    return rig


def restore(rig, **kwargs):
    rig.runtime.coordinator.garage_dock_reference = rig.original
    publish_map(rig, **kwargs)


def no_actions(rig):
    assert rig.robot.events == []
    rig.runtime.async_control_command.assert_not_awaited()
    rig.runtime._await_controlled_exit_arrival.assert_not_awaited()


@pytest.mark.parametrize('failure', ['missing', 'far', 'near'])
def test_idle_recheck_deadline_then_late_recovery(monkeypatch, failure):
    rig = parked(monkeypatch)
    rt = rig.runtime
    if failure == 'far':
        rt.coordinator.garage_dock_conflict_at = rt.coordinator.garage_status_sample['sampled_at']
    elif failure == 'near':
        restore(rig, point=(100, 0))
    charging_polls(rig, 28)
    assert not rt.needs_idle_dock_map
    poll(rig)
    assert rt.needs_idle_dock_map
    charging_polls(rig, 599, state='charging_complete')
    assert rt.needs_idle_dock_map and not rig.issues
    poll(rig)
    assert not rt.needs_idle_dock_map
    reason = 'dock_map_unavailable' if failure == 'missing' else 'dock_position_conflict'
    assert rt.controller.last_error == reason
    assert rig.issues == [(reason, True)]
    charging_polls(rig, 4)
    assert not rt.needs_idle_dock_map and len(rig.issues) == 1
    # A well-formed but shifted base is not recovery.
    restore(rig, charger=(60, 0))
    poll(rig)
    assert rt.controller.last_error == reason
    restore(rig)
    poll(rig)
    assert not rt.needs_idle_dock_map and rt.controller.last_error is None
    assert rig.issues == [(reason, True), (None, False)]
    no_actions(rig)


def test_far_dock_rejected_before_open_and_only_own_issue_clears(monkeypatch):
    rig = parked(monkeypatch)
    rt = rig.runtime
    rt.coordinator.garage_dock_conflict_at = rt.coordinator.garage_status_sample['sampled_at']
    with pytest.raises(GarageControlError, match='dock_position_conflict'):
        asyncio.run(rt._run_controlled_exit())
    assert rig.issues == [('dock_position_conflict', True)]
    charging_polls(rig, 27)
    restore(rig)
    poll(rig)
    assert rt.controller.last_error == 'dock_position_conflict'
    poll(rig)
    assert rt.controller.last_error is None and rig.issues[-1] == (None, False)
    no_actions(rig)


@pytest.mark.parametrize('block', ['new_error', 'event', 'held', 'blocked', 'interrupted',
                                   'task', 'motion', 'open', 'lost', 'fault', 'charging_gap',
                                   'floor', 'cleaning', 'returning', 'shutdown'])
def test_recheck_cannot_clear_other_fault_or_skip_checks(monkeypatch, block):
    rig = parked(monkeypatch)
    rt, c = rig.runtime, rig.runtime.controller
    charging_polls(rig, 30)
    rt._record_controlled_exit_failure(GarageControlError('dock_map_unavailable'))
    restore(rig)
    changes = {}
    if block == 'new_error':
        c.last_error = 'close_stop_unverified'
    elif block == 'event':
        rt.notify('return_context_lost')
    elif block == 'held':
        c.held_at_door = True
    elif block == 'blocked':
        c.phase = 'blocked'
    elif block == 'interrupted':
        c.close_interrupted = True
    elif block == 'task':
        c.task_in_progress = True
    elif block == 'motion':
        monkeypatch.setattr(c, 'closed_confirmed', lambda: False)
    elif block == 'open':
        rig.robot.opened = True
    elif block == 'lost':
        rig.robot.door_broken = True
    elif block == 'fault':
        rt._upgrade_error = 'geometry_confirmation_changed'
    elif block == 'charging_gap':
        rt.observe_live_status('emptying_the_bin', 0, from_push=True)
    elif block == 'floor':
        rt.coordinator.properties_api.status.current_map = 1
    elif block == 'cleaning':
        changes['in_cleaning'] = 1
    elif block == 'returning':
        changes['in_returning'] = 1
    else:
        rt._closed = True
    error = c.last_error
    poll(rig, **changes)
    assert c.last_error == error and (None, False) not in rig.issues
    assert not rt.needs_idle_dock_map
    no_actions(rig)


def test_idle_recheck_stale_request_and_status_gap(monkeypatch):
    rig = parked(monkeypatch)
    rt = rig.runtime
    charging_polls(rig, 30)
    assert rt.needs_idle_dock_map
    poll(rig, seconds=3)
    rt.coordinator.garage_dock_conflict_at = rt.coordinator.garage_status_sample['sampled_at'] - timedelta(seconds=1)
    charging_polls(rig, 29)
    assert not rt.needs_idle_dock_map
    rt.coordinator.garage_dock_reference = replace(rig.original, completed_at=rt.coordinator.garage_status_sample['sampled_at'])
    poll(rig)
    assert rt.needs_idle_dock_map
    assert rt._missing_dock_reason() == 'dock_map_unavailable'
    restore(rig)
    poll(rig)
    assert not rt.needs_idle_dock_map and not rig.issues
    no_actions(rig)


def test_retry_cannot_restart_idle_map_budget(monkeypatch):
    rig = parked(monkeypatch)
    rt = rig.runtime
    charging_polls(rig, 29)
    assert rt.needs_idle_dock_map

    async def retry():
        async with rt._passage_lock:
            charging_polls(rig, 10)
            assert not rt.needs_idle_dock_map
            rt._record_controlled_exit_failure(GarageControlError('dock_map_unavailable'))

    asyncio.run(retry())
    charging_polls(rig, 589)
    assert rt.needs_idle_dock_map
    poll(rig)
    assert not rt.needs_idle_dock_map
    assert rig.issues == [('dock_map_unavailable', True)]
    no_actions(rig)


def test_recovery_rejects_both_moved_dock_and_unverified_parked_body(monkeypatch):
    rig = parked(monkeypatch)
    rt = rig.runtime
    rt._record_controlled_exit_failure(GarageControlError('dock_map_unavailable'))
    charging_polls(rig, 30)
    for point, dock in [((50, 0), (0, 0)), ((50, 0), (50, 0)), ((0, 0), (0, 0))]:
        restore(rig, point=point, charger=dock)
        if point == (0, 0):
            rt.hass.data[STORAGE_KEY].for_motion = lambda _duid: None
        poll(rig)
        assert rt.controller.last_error == 'dock_map_unavailable'
        assert rig.issues == [('dock_map_unavailable', True)]
    no_actions(rig)


@pytest.mark.parametrize('case', ['no_record', 'old_record', 'unloaded', 'other_floor'])
def test_missing_map_never_masks_missing_calibration(monkeypatch, case):
    rig = parked(monkeypatch)
    rt = rig.runtime
    store = rt.hass.data[STORAGE_KEY]
    if case == 'no_record':
        store.for_motion = lambda _duid: None
    elif case == 'old_record':
        rig.record['passage_reference_version'] = 2
    elif case == 'unloaded':
        def not_loaded(_duid):
            raise ValueError('geometry_store_unloaded')
        store.for_motion = not_loaded
    else:
        rt.coordinator.properties_api.status.current_map = 1
    charging_polls(rig, 31)
    assert not rt.needs_idle_dock_map
    charging_polls(rig, 600)
    assert not rig.issues and rt.controller.last_error is None
    no_actions(rig)
