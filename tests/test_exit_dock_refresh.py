"""A charging poll gap during opening invalidates the old map, not the exit target."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from live_map_harness import Harness
from test_fixed_dock_status import charging_polls, dock, poll
from test_garage_post_pause_map import response_frame

# isort: split
from _garage_pkg.exit_permission import frame_id
from _garage_pkg.garage_door import GarageControlError


def prepare(monkeypatch, *, gap=True, stable=True, during_open=False):
    rig = dock(monkeypatch)
    rt = rig.runtime
    rt.clock = rt.controller.clock = lambda: rig.robot.now
    poll(rig, map_flag=0)
    assert rt._docked_clearance() is None
    rt.async_control_command = AsyncMock()
    rt._await_controlled_exit_arrival = AsyncMock()
    move = rt.controller.move_door
    rig.open_requests = []

    async def opening(direction):
        assert direction == 'open'
        if gap:
            poll(rig, seconds=3)
            if stable:
                poll(rig)
            rig.open_requests.append(getattr(rt, 'needs_exit_dock_map', False))
            if during_open:
                publish_map(rig)
        await move(direction)

    rt.controller.move_door = opening
    rt.controller.sleep = AsyncMock(side_effect=AssertionError('unexpected wait'))
    return rig


def publish_map(rig, *, point=(0, 0), charger=(0, 0), floor=0):
    c = rig.runtime.coordinator
    raw = rig.trait.raw_api_response = response_frame(point, charger, index=2)
    stamp = c.garage_status_sample['sampled_at']
    c.garage_dock_reference = replace(
        c.garage_dock_reference, request_id=2, requested_at=stamp, completed_at=stamp,
        content_id=frame_id(raw), x=point[0], y=point[1], charger_x=charger[0],
        charger_y=charger[1], map_flag=floor)


def assert_departure(rig):
    rt = rig.runtime
    try:
        asyncio.run(rt._run_controlled_exit())
    except GarageControlError as err:
        raise AssertionError((err.reason, rig.robot.events)) from err
    assert rig.robot.events == ['open_cover']
    rt.async_control_command.assert_awaited_once_with('app_goto_target', [1700, 0])
    rt._await_controlled_exit_arrival.assert_awaited_once()
    assert not rt.needs_exit_dock_map


def test_opening_gap_waits_for_current_dock_map(monkeypatch):
    rig = prepare(monkeypatch)
    rt = rig.runtime

    async def next_sample(delay):
        assert delay > 0 and rt.controller.open_confirmed() and rt.needs_exit_dock_map
        rt.async_control_command.assert_not_awaited()
        poll(rig)
        publish_map(rig)

    rt.controller.sleep = AsyncMock(side_effect=next_sample)
    assert_departure(rig)
    assert rig.open_requests == [True]
    rt.controller.sleep.assert_awaited_once()


def test_exit_with_current_map_never_waits(monkeypatch):
    rig = prepare(monkeypatch, gap=False)
    assert_departure(rig)
    rig.runtime.controller.sleep.assert_not_awaited()


def dock_scheduler(rig, monkeypatch):
    rt = rig.runtime
    h = Harness(monkeypatch)
    scheduler = h.coordinator
    scheduler._device = NS(duid=rt.coordinator.duid)
    scheduler.is_official_cloud = False
    scheduler.hass = NS()
    scheduler.config_entry = NS(
        options={'v1_map_position_poll_interval': 1},
        async_create_background_task=lambda hass, coro, **kwargs: asyncio.create_task(coro))
    scheduler._last_map_position_attempt = h.now - timedelta(seconds=3)
    scheduler._map_position_task = None
    scheduler.garage_runtime = rt
    scheduler._dock_reference = (rt.coordinator.garage_dock_reference, rig.trait.raw_api_response)
    h.status.state = 'charging'
    h.status.in_cleaning = h.status.in_returning = 0
    scheduler._async_update_map_position = AsyncMock(side_effect=lambda: publish_map(rig))
    return scheduler, h.status


def test_charging_gap_activates_scheduler_before_task_start(monkeypatch):
    rig = prepare(monkeypatch)
    rt = rig.runtime
    scheduler, status = dock_scheduler(rig, monkeypatch)
    opening = rt.controller.move_door

    async def actuate(direction):
        await opening(direction)
        assert not rt.controller.task_in_progress
        scheduler._schedule_map_position_update(status)
        scheduler._schedule_map_position_update(status)
        assert scheduler._map_position_task is not None
        await scheduler._map_position_task

    rt.controller.move_door = actuate
    assert_departure(rig)
    scheduler._async_update_map_position.assert_awaited_once()
    rt.controller.sleep.assert_not_awaited()


def test_final_close_fetches_current_window_despite_previous_dock_map(monkeypatch):
    rig = prepare(monkeypatch, gap=False)
    rt = rig.runtime
    scheduler, status = dock_scheduler(rig, monkeypatch)
    rig.robot.opened = True
    rt.controller.task_in_progress = True
    rt.controller.move_door = lambda direction: rig.robot.async_call('cover', direction + '_cover', {})
    poll(rig, seconds=3)
    charging_polls(rig)

    async def finish():
        assert rt._current_dock_frame() is None
        assert not await rt._sequence_step(False)
        assert not rig.robot.events
        scheduler._schedule_map_position_update(status)
        scheduler._schedule_map_position_update(status)
        assert scheduler._map_position_task is not None
        await scheduler._map_position_task
        assert await rt._sequence_step(False)
        assert rig.robot.events == ['close_cover']

    asyncio.run(finish())
    scheduler._async_update_map_position.assert_awaited_once()


@pytest.mark.parametrize('change', ['ready', 'cancel', 'floor', 'moving', 'door', 'late', 'conflict'])
def test_wait_for_map_before_open_preserves_interlocks(monkeypatch, change):
    rig = prepare(monkeypatch, gap=False)
    rt = rig.runtime
    poll(rig, seconds=3)
    poll(rig)

    async def recover(_delay):
        assert rt.needs_exit_dock_map and not rig.robot.events
        rt.async_control_command.assert_not_awaited()
        if change == 'cancel':
            rt.controller.cancel_return()
        if change == 'floor':
            rt.coordinator.properties_api.status.current_map = 1
        if change == 'moving':
            poll(rig, state='returning_home')
        if change == 'door':
            rig.robot.opened = True
        if change == 'late':
            for _ in range(10):
                poll(rig)
        publish_map(rig, point=(200, 0) if change == 'conflict' else (0, 0))

    rt.controller.sleep = AsyncMock(side_effect=recover)
    if change == 'ready':
        assert_departure(rig)
    else:
        with pytest.raises(GarageControlError):
            asyncio.run(rt._run_controlled_exit())
        assert not rig.robot.events and not rt.needs_exit_dock_map
        rt.async_control_command.assert_not_awaited()
    rt.controller.sleep.assert_awaited_once()


@pytest.mark.parametrize('failure, reason', [
    ('unstable', 'dock_status_unverified'),
    ('missing', 'dock_map_unavailable'),
    ('position', 'dock_position_conflict'),
])
def test_preflight_reports_specific_dock_failure(monkeypatch, failure, reason):
    rig = prepare(monkeypatch)
    rt = rig.runtime
    if failure == 'unstable':
        poll(rig, seconds=3)
    elif failure == 'missing':
        rt.coordinator.garage_dock_reference = None
        async def missing_until_timeout(_delay):
            assert not rig.robot.events
            for _ in range(10):
                poll(rig)
        rt.controller.sleep = missing_until_timeout
    else:
        publish_map(rig, point=(100, 0))
    with pytest.raises(GarageControlError, match=reason):
        asyncio.run(rt.async_send('app_start', AsyncMock()))
    assert rt._last_issue == reason
    assert not rig.robot.events and not rt.needs_exit_dock_map
    rt.async_control_command.assert_not_awaited()


def test_before_open_feedback_loss_cannot_be_undone_by_late_map(monkeypatch):
    from homeassistant.helpers import event as ha_event

    rig = prepare(monkeypatch, gap=False)
    rt = rig.runtime
    callbacks = []
    monkeypatch.setattr(ha_event, 'async_track_state_change_event',
                        lambda hass, watched, cb: callbacks.append(cb))
    asyncio.run(rt.async_attach())
    poll(rig, seconds=3)
    poll(rig)

    async def transient(_delay):
        rig.robot.door_broken = True
        callbacks[0](None)
        rig.robot.door_broken = False
        callbacks[0](None)
        publish_map(rig)

    rt.controller.sleep = transient
    with pytest.raises(GarageControlError, match='feedback_unavailable'):
        asyncio.run(rt._run_controlled_exit())
    assert not rig.robot.events
    rt.async_control_command.assert_not_awaited()


def test_refresh_during_open_needs_no_extra_wait(monkeypatch):
    rig = prepare(monkeypatch, during_open=True)
    assert_departure(rig)
    assert rig.open_requests == [True]
    rig.runtime.controller.sleep.assert_not_awaited()


def test_map_requested_before_charging_gap_cannot_release_exit(monkeypatch):
    rig = prepare(monkeypatch)
    rt = rig.runtime
    c = rt.coordinator

    async def map_reply(_delay):
        assert rt.needs_exit_dock_map
        rt.async_control_command.assert_not_awaited()
        poll(rig)
        if rt.controller.sleep.await_count == 1:
            # A slow request from the previous sampling window has just finished.
            c.garage_dock_reference = replace(
                c.garage_dock_reference, completed_at=c.garage_status_sample['sampled_at'])
        else:
            assert rt.controller.sleep.await_count == 2
            publish_map(rig)

    rt.controller.sleep = AsyncMock(side_effect=map_reply)
    assert_departure(rig)
    assert rt.controller.sleep.await_count == 2


def test_non_exit_open_does_not_request_map(monkeypatch):
    rig = prepare(monkeypatch)
    rt = rig.runtime
    asyncio.run(rt.async_request_open())
    assert rig.open_requests == [False]
    assert not rt.needs_exit_dock_map
    rt.controller.sleep.assert_not_awaited()
    rt.async_control_command.assert_not_awaited()


def assert_blocked(rig, reason=None):
    rt = rig.runtime
    with pytest.raises(GarageControlError) as caught:
        asyncio.run(rt._run_controlled_exit())
    if reason:
        assert caught.value.reason == reason
    assert rig.robot.events == ['open_cover']
    rt.async_control_command.assert_not_awaited()
    rt._await_controlled_exit_arrival.assert_not_awaited()
    assert not rt.needs_exit_dock_map


def test_unsettled_opening_never_dispatches(monkeypatch):
    rig = prepare(monkeypatch, stable=False)
    assert_blocked(rig, 'dock_status_unverified')
    rig.runtime.controller.sleep.assert_not_awaited()


@pytest.mark.parametrize('event', ['door', 'return', 'floor'])
def test_transient_revocation_during_map_wait(monkeypatch, event):
    from homeassistant.helpers import event as ha_event

    rig = prepare(monkeypatch)
    rt = rig.runtime
    callbacks = []
    monkeypatch.setattr(ha_event, 'async_track_state_change_event',
                        lambda hass, watched, cb: callbacks.append(cb))
    asyncio.run(rt.async_attach())

    async def transient(_delay):
        if event == 'door':
            rig.robot.opened = False
            callbacks[0](None)
            rig.robot.opened = True
            callbacks[0](None)
        else:
            rt.observe_live_status('returning_home' if event == 'return' else 'charging',
                                   int(event == 'floor'), from_push=True)
            poll(rig)
            poll(rig)
        publish_map(rig)

    rt.controller.sleep = AsyncMock(side_effect=transient)
    assert_blocked(rig, 'open_not_confirmed' if event == 'door' else 'dock_status_unverified')
    rt.controller.sleep.assert_awaited_once()


@pytest.mark.parametrize('case', [
    'cancel', 'lost_contact', 'floor', 'frame_floor', 'moving', 'task', 'return',
    'stale', 'moved', 'robot', 'revision', 'target',
])
def test_dock_map_wait_rechecks_exit_gate(monkeypatch, case):
    rig = prepare(monkeypatch)
    rt = rig.runtime
    expected = {
        'moved': 'geometry_confirmation_changed',
        'robot': 'dock_position_conflict',
        'stale': 'dock_status_unverified',
    }

    async def changed(_delay):
        assert rt.needs_exit_dock_map and rt.controller.sleep.await_count == 1
        if case == 'cancel':
            rt.controller.cancel_return()
        elif case == 'lost_contact':
            rig.robot.opened = False
        elif case == 'floor':
            rt.coordinator.properties_api.status.current_map = 1
            poll(rig, map_flag=1)
        elif case == 'moving':
            poll(rig, state='moving')
        elif case == 'task':
            poll(rig, in_cleaning=1)
        elif case == 'return':
            poll(rig, in_returning=1)
        elif case == 'stale':
            rig.robot.now += 3
        elif case == 'revision':
            rig.record['revision'] = 'mismatch'
        elif case == 'target':
            rt.binding['controlled_exit_distance_mm'] += 100
        if case not in ('frame_floor', 'moved', 'robot', 'revision', 'target'):
            # Do not let the final pre-dispatch check hide a missed cancellation
            # while a map is still outstanding.
            return
        charger = (200, 0) if case == 'moved' else (0, 0)
        point = (4306, 0) if case == 'robot' else charger
        publish_map(rig, point=point, charger=charger, floor=int(case == 'frame_floor'))

    rt.controller.sleep = AsyncMock(side_effect=changed)
    assert_blocked(rig, expected.get(case))
    rt.controller.sleep.assert_awaited_once()


@pytest.mark.parametrize('limit, late', [(5, False), (30, False), (30, True)])
def test_dock_map_wait_timeout(monkeypatch, limit, late):
    rig = prepare(monkeypatch)
    rt = rig.runtime
    rt.binding['operation_timeout_seconds'] = limit
    elapsed = 0

    async def missing(delay):
        nonlocal elapsed
        assert rt.needs_exit_dock_map and 0 < delay <= 0.2
        assert elapsed < min(limit, 10)
        # Advance one status poll per turn. The charging samples stay current.
        poll(rig)
        elapsed += 1
        if late and elapsed == min(limit, 10):
            publish_map(rig)

    rt.controller.sleep = missing
    assert_blocked(rig, 'dock_map_unavailable')
    assert elapsed == min(limit, 10)


def test_cancelled_map_wait_releases_request(monkeypatch):
    rig = prepare(monkeypatch)
    rt = rig.runtime
    rt.controller.sleep = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rt._run_controlled_exit())
    rt.controller.sleep.assert_awaited_once()
    rt.async_control_command.assert_not_awaited()
    assert not rt.needs_exit_dock_map
