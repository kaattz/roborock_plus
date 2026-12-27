"""Offline replays for button routines and other clean dispatch paths."""

import asyncio
from datetime import timedelta

import pytest

from test_garage_runtime_behaviour import GarageControlError, build_runtime


def parked(*, opened=True):
    runtime, coordinator, services, door = build_runtime(opened=opened)
    coordinator.sample('charging', docked=True, outside=False)
    runtime.controller.docked_clearance = lambda: None
    runtime.binding['controlled_exit_enabled'] = False
    return runtime, coordinator, services, door


@pytest.mark.parametrize('routine', [True, False])
def test_already_open_does_not_bypass_docked_check(routine):
    runtime, _, services, _ = parked()
    runtime.controller.docked_clearance = lambda: 'geometry_unconfirmed'

    async def send():
        pytest.fail('must not dispatch')

    action = runtime.async_routine(send) if routine else runtime.async_send('app_start', send)
    with pytest.raises(GarageControlError, match='geometry_unconfirmed'):
        asyncio.run(action)
    assert not services.calls and not runtime.controller.task_in_progress


@pytest.mark.parametrize('routine', [True, False])
def test_lost_open_confirmation_before_dispatch(routine):
    runtime, _, services, door = parked(opened=False)
    open_door = runtime.controller.open_door

    async def lost_contact():
        await open_door()
        door(False)

    runtime.controller.open_door = lost_contact

    async def send():
        pytest.fail('door no longer open')

    action = runtime.async_routine(send) if routine else runtime.async_send('app_start', send)
    with pytest.raises(GarageControlError, match='open_not_confirmed'):
        asyncio.run(action)
    assert [call[1] for call in services.calls] == ['open_cover']
    assert not runtime.controller.task_in_progress
    assert runtime._sequence_task is None


def test_routine_tracks_one_actual_clean_and_finishes_without_a_goto():
    runtime, coordinator, services, door = parked()
    runtime.binding['controlled_exit_enabled'] = True
    sent = []

    async def send():
        sent.append('routine')
        coordinator.sample('cleaning', docked=False, outside=True)
        return 'receipt'

    async def finish(_):
        coordinator.sample('charging', docked=True, outside=False)
        # A door already closed must not be operated again.
        door(False)
        await asyncio.sleep(0)

    async def run():
        runtime._sequence_sleep = finish
        assert await runtime.async_routine(send) == 'receipt'
        monitor = runtime._sequence_task
        assert monitor and runtime.controller.task_in_progress
        for action in (runtime.async_routine(send), runtime.async_send('app_start', send)):
            with pytest.raises(GarageControlError):
                await action
            assert runtime._sequence_task is monitor
            assert runtime.controller.task_in_progress
        await monitor
        assert not runtime.controller.task_in_progress
        assert not runtime.owns_garage_work()

    asyncio.run(run())
    assert sent == ['routine']
    assert not services.calls and not coordinator.robot_commands


def test_an_existing_robot_task_cannot_be_adopted_by_a_routine():
    runtime, coordinator, services, _ = parked()
    coordinator.sample('cleaning', docked=False, outside=True)
    with pytest.raises(GarageControlError):
        asyncio.run(runtime.async_routine(lambda: pytest.fail('already active')))
    assert not services.calls and not runtime.controller.task_in_progress


def test_routine_send_failure_releases_only_its_own_marker():
    runtime, _, services, _ = parked()

    async def send():
        raise RuntimeError('transport failed')

    with pytest.raises(RuntimeError, match='transport failed'):
        asyncio.run(runtime.async_routine(send))
    assert not runtime.controller.task_in_progress
    assert not services.calls and runtime._sequence_task is None
    assert runtime.hass.bus.fired[-1][1]['active']


def test_inflight_pre_dispatch_sample_cannot_confirm_routine_start():
    runtime, coordinator, services, _ = parked()
    runtime.START_CONFIRMATION_SECONDS = 4

    async def send():
        started = coordinator.garage_status_sample['request_started_at']
        coordinator.sample('cleaning', docked=False, outside=True)
        coordinator.garage_status_sample['request_started_at'] = started - timedelta(seconds=1)

    async def tick(_):
        await asyncio.sleep(0)

    async def run():
        runtime._sequence_sleep = tick
        await runtime.async_routine(send)
        assert runtime._sequence_task
        await runtime._sequence_task
        assert not runtime.controller.task_in_progress
        assert runtime.hass.bus.fired[-1][1]['reason'] == 'clean_command_not_started'

    asyncio.run(run())
    assert not services.calls


@pytest.mark.parametrize('owned', [False, True])
def test_manual_open_does_not_acquire_or_release_clean_ownership(owned):
    runtime, _, _, _ = parked(opened=False)
    runtime.controller.task_in_progress = owned
    asyncio.run(runtime.async_request_open())
    assert runtime.controller.task_in_progress is owned
    assert runtime._sequence_task is None


def test_manual_open_cancelled_during_door_travel_cannot_claim_success():
    runtime, _, services, _ = parked(opened=False)
    move = runtime.controller.move_door

    async def cancelled(direction):
        await move(direction)
        runtime.controller.cancel_return()

    runtime.controller.move_door = cancelled
    with pytest.raises(GarageControlError, match='return_context_lost'):
        asyncio.run(runtime.async_request_open())
    assert [call[1] for call in services.calls] == ['open_cover']
    assert not runtime.controller.task_in_progress
    assert runtime.controller.held_at_door


@pytest.mark.parametrize('command', ['app_stop', 'app_pause'])
def test_cancelled_routine_cannot_use_a_later_clean_to_close(command):
    runtime, coordinator, services, _ = parked()
    ticks = []

    async def send():
        return 'receipt'

    async def another_clean(_):
        ticks.append(True)
        coordinator.sample('cleaning', docked=False, outside=True)

    async def run():
        runtime._sequence_sleep = another_clean
        runtime.binding['sequence_timeout_minutes'] = 0.1
        await runtime.async_routine(send)
        await runtime.async_send(command, send)
        await runtime._sequence_task
        assert not runtime.controller.task_in_progress

    asyncio.run(run())
    assert not services.calls and not ticks
    assert not runtime.hass.bus.fired


def test_final_close_failure_is_announced_once_for_a_routine():
    runtime, coordinator, services, _ = parked()
    runtime.controller.close_allowed = lambda: False

    async def send():
        coordinator.sample('cleaning', docked=False, outside=True)

    async def dock(_):
        coordinator.sample('charging', docked=True, outside=False)

    async def run():
        runtime._sequence_sleep = dock
        await runtime.async_routine(send)
        await runtime._sequence_task
        assert not runtime.controller.task_in_progress

    asyncio.run(run())
    assert not services.calls
    assert runtime.controller.last_error
    assert [event['reason'] for _, event in runtime.hass.bus.fired] == [runtime.controller.last_error]
