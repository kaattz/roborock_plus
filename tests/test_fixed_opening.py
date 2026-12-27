"""T32 charging evidence while a closed cabinet is waiting to open."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_garage_short_exit import GarageControlError, observe, request, short_exit


def waiting(monkeypatch, *, opened=False, timeout=90, settle=5):
    rig = short_exit(monkeypatch, opened=opened, stable=False)
    rt = rig.runtime
    for binding in (rt.binding, rt.controller.binding, rt.entry.options['garage_bindings']['robot']):
        binding.update(dock_settle_seconds=settle, operation_timeout_seconds=timeout)
    rt.coordinator.update_interval = timedelta(seconds=1)
    rig.waits = 0
    rig.tick = lambda: observe(rig, 'charging')
    after_open = rt.controller.sleep

    async def sleep(delay):
        if rig.robot.events:
            await after_open(delay)
            return
        rig.waits += 1
        assert rig.waits <= 10, 'waiting for charge evidence exceeded its deadline'
        rig.tick()

    rt.controller.sleep = sleep
    return rig


@pytest.mark.parametrize(('prior', 'settle', 'expected'), [
    ('first', 1, 1), ('first', 5, 5), ('partial', 5, 2), ('gap', 5, 5),
])
def test_only_the_remaining_charge_window_is_needed(monkeypatch, prior, settle, expected):
    rig = waiting(monkeypatch, settle=settle)
    if prior != 'first':
        for _ in range(3):
            observe(rig, 'charging')
        if prior == 'gap':
            observe(rig, 'charging', seconds=2.001)
    assert asyncio.run(request(rig)) == 'accepted'
    assert rig.waits == expected
    assert rig.robot.events == ['open_cover', 'app_rc_start', 'app_segment_clean']


def test_latest_request_must_start_after_the_settle_interval(monkeypatch):
    rig = waiting(monkeypatch)

    def delayed_reply():
        rig.robot.now += 1
        end = datetime.fromtimestamp(rig.robot.now, UTC)
        rig.runtime.coordinator.garage_status_sample.update(
            request_started_at=end - timedelta(milliseconds=60), sampled_at=end)
        rig.runtime.observe_status()

    rig.tick = delayed_reply
    assert asyncio.run(request(rig)) == 'accepted'
    assert rig.waits == 6
    assert rig.robot.events == ['open_cover', 'app_rc_start', 'app_segment_clean']


@pytest.mark.parametrize('fault', [
    'disconnect', 'charge_lost', 'floor', 'task', 'return', 'missing_flag',
    'stale', 'gap', 'contact', 'read_failed', 'cancel', 'revision',
])
def test_wait_interruption_cannot_be_repaired_by_later_polls(monkeypatch, fault):
    rig = waiting(monkeypatch)
    rt = rig.runtime

    def interrupted():
        rig.tick = lambda: observe(rig, 'charging')
        if fault == 'disconnect':
            rt.coordinator.last_update_success = False
        elif fault == 'charge_lost':
            rt.observe_live_status('charger_disconnected', 0, from_push=True)
        elif fault in ('floor', 'task', 'return', 'missing_flag'):
            # The next good sample arrives before the wait coroutine runs again.
            change = {'floor': {'map_flag': 1}, 'task': {'in_cleaning': 1},
                      'return': {'in_returning': 1}, 'missing_flag': {'in_returning': None}}
            observe(rig, 'charging', seconds=0.2, **change[fault])
            observe(rig, 'charging', seconds=0.8, map_flag=0, in_cleaning=0, in_returning=0)
            return
        elif fault == 'stale':
            rig.robot.now += 2.001
            return
        elif fault == 'gap':
            observe(rig, 'charging', seconds=2.001)
            return
        elif fault == 'contact':
            entity = rt.binding['close_contact']
            rt._watch_short_exit_door(NS(data={
                'entity_id': entity, 'old_state': rt.hass.states.get(entity),
                'new_state': NS(state='unavailable', attributes={}),
            }))
        elif fault == 'read_failed':
            rt.observe_status_failure()
        elif fault == 'cancel':
            rt.controller.cancel_return()
        elif fault == 'revision':
            rig.record['revision'] = '0' * 64
        observe(rig, 'charging')

    rig.tick = interrupted
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.waits == 1
    assert not rig.robot.events and not rt.controller.task_in_progress


@pytest.mark.parametrize(('timeout', 'late'), [(3, False), (90, True)])
def test_opening_deadline_does_not_slide(monkeypatch, timeout, late):
    rig = waiting(monkeypatch, timeout=timeout)
    started = rig.robot.now
    limit = min(timeout, 5 + 2 * 2)
    if late:
        # A delayed wakeup sees a complete, fresh charging window at expiry.
        def wake_at_deadline():
            for _ in range(limit):
                observe(rig, 'charging')

        rig.tick = wake_at_deadline
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.now - started == limit
    assert not rig.robot.events and not rig.runtime.controller.task_in_progress


@pytest.mark.parametrize('fault', ['already_open', 'old_sample', 'task_flag_missing'])
def test_only_a_valid_closed_entry_may_wait(monkeypatch, fault):
    rig = waiting(monkeypatch, opened=fault == 'already_open')
    if fault == 'old_sample':
        rig.robot.now += 2.001
    elif fault == 'task_flag_missing':
        observe(rig, 'charging', in_cleaning=None)
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.waits == 0
    assert not rig.robot.events


@pytest.mark.parametrize('fault', ['revision', 'task', 'push', 'cancel', 'door'])
def test_recheck_at_open_dispatch(monkeypatch, fault):
    rig = short_exit(monkeypatch, opened=False)
    rt = rig.runtime
    original = rt.controller.open_door

    async def change_at_dispatch(**kwargs):
        if fault == 'revision':
            rig.record['revision'] = '0' * 64
        elif fault == 'task':
            rt.coordinator.properties_api.status.in_cleaning = 1
        elif fault == 'push':
            rt.observe_live_status('charger_disconnected', 0, from_push=True)
        elif fault == 'cancel':
            rt.controller.cancel_return()
        else:
            rig.robot.opened = True
        await original(**kwargs)

    rt.controller.open_door = change_at_dispatch
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert not rig.robot.events
    assert not rt.controller.task_in_progress
    assert rt._fixed_opening is None


@pytest.mark.parametrize('fault', ['read_failed', 'task', 'contact', 'revision'])
def test_opening_does_not_grant_permission_to_undock(monkeypatch, fault):
    rig = short_exit(monkeypatch, opened=False)
    rt = rig.runtime
    move = rt.controller.move_door

    async def interrupt(*args, **kwargs):
        await move(*args, **kwargs)
        if fault == 'read_failed':
            rt.observe_status_failure()
        elif fault == 'task':
            observe(rig, 'charging', in_cleaning=1)
            observe(rig, 'charging', in_cleaning=0)
        elif fault == 'contact':
            rig.robot.door_broken = True
        else:
            rig.record['revision'] = '0' * 64

    rt.controller.move_door = interrupt
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.events == ['open_cover']
    assert rt._fixed_opening is None
    assert not rt.controller.task_in_progress


def test_fixed_opening_is_not_a_standalone_permission(monkeypatch):
    rig = short_exit(monkeypatch, opened=False)
    with pytest.raises(GarageControlError):
        asyncio.run(rig.runtime.controller.open_door(for_exit=True, fixed_start=True))
    assert not rig.robot.events


def test_failed_read_before_request_invalidates_recent_charge(monkeypatch):
    rig = short_exit(monkeypatch, opened=False)
    rig.runtime.observe_status_failure()
    with pytest.raises(GarageControlError, match='dock_status_unverified'):
        asyncio.run(request(rig))
    assert not rig.robot.events
