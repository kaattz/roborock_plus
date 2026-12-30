"""Recheck an interrupted final dock close only for a new cleaning request."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from test_cabinet_close_geometry import opened
from test_exit_wall_changes import change_frame
from test_fixed_dock_status import charging_polls, poll

# The fixtures above initialise the isolated HA package.
# isort: split
from _garage_pkg.garage_door import GarageControlError


async def interrupt_close(rig, *, fault='lost'):
    rt = rig.runtime
    ctl, c = rt.controller, rt.coordinator
    charging_polls(rig, map_flag=0)
    move, observe = ctl.move_door, ctl.door_observation
    hold, reasons = ctl.hold_at_door, []

    def record_hold(reason):
        reasons.append(reason)
        hold(reason)

    async def close(*args, **kwargs):
        await move(*args, **kwargs)
        if fault == 'lost':
            c.last_update_success = False
        elif fault == 'return':
            rt.observe_live_status('returning_home', 0, from_push=True)

    def in_transit():
        # The cover already reports closed while the end contact has not arrived.
        result = observe()
        if not rig.robot.opened:
            contact = 'off' if fault == 'conflict' else 'on'
            result.update(close_contact=contact, open_contact=contact)
        return result

    sleep = ctl.sleep
    async def advance(delay):
        # This rig uses robot.now for both clocks. Advance the full confirmation
        # window without a real five-second timeout for each replay.
        rig.robot.now += delay
        await asyncio.sleep(0)

    ctl.sleep = advance
    ctl.move_door, ctl.door_observation, ctl.hold_at_door = close, in_transit, record_hold
    try:
        assert await rt._sequence_step(False)
    finally:
        ctl.sleep = sleep
        ctl.move_door, ctl.door_observation, ctl.hold_at_door = move, observe, hold
    assert rig.robot.events[0] == 'close_cover'
    assert ctl.held_at_door and ctl.close_interrupted
    expected = 'pause_not_confirmed' if fault == 'lost' else 'close_stop_unverified'
    assert ctl.last_error == expected
    if fault == 'lost':
        assert reasons[0] == 'close_aborted_position_lost'
    else:
        assert reasons[0] != 'close_aborted_position_lost'
    rig.robot.events.clear()


def settled(rig, *, second_poll=True, new_frame=True):
    c = rig.runtime.coordinator
    c.last_update_success = True
    rig.robot.state = 'charging'
    c.properties_api.status.state = 'charging'
    c.properties_api.status.in_cleaning = c.properties_api.status.in_returning = 0
    poll(rig, seconds=20, state='charging', map_flag=0, in_cleaning=0, in_returning=0)
    if new_frame:
        stamp = c.garage_status_sample['sampled_at']
        c.garage_dock_reference = replace(c.garage_dock_reference, request_id=2,
                                           requested_at=stamp, completed_at=stamp)
    if second_poll:
        poll(rig)


async def request(rig, name='app_start'):
    rt = rig.runtime

    async def send():
        rig.robot.events.append(name)
        return 'sent'

    async def goto(command, params):
        assert params == [1700, 0]
        rig.robot.events.append(command)

    rt.async_control_command = goto
    rt._await_controlled_exit_arrival = AsyncMock()
    if name == 'routine':
        return await rt.async_routine(send)
    return await rt.async_send(name, send)


@pytest.mark.parametrize('name', ['app_start', 'app_segment_clean', 'routine'])
def test_new_clean_after_interrupted_dock_close(monkeypatch, name):
    rig = opened(monkeypatch)
    rt = rig.runtime

    async def run():
        await interrupt_close(rig)
        settled(rig)
        assert rt._docked_clearance() is None
        try:
            assert await request(rig, name) == 'sent'
            expected = [] if name == 'routine' else ['app_goto_target']
            assert rig.robot.events == ['open_cover', *expected, name]
            assert not rt.controller.held_at_door and not rt.controller.close_interrupted
            assert rt._last_issue is None
        except GarageControlError as err:
            raise AssertionError((name, err.reason, rig.robot.events)) from err
        finally:
            rt.shutdown()

    asyncio.run(run())


async def rejected(rig, name='app_start'):
    with pytest.raises(GarageControlError):
        await request(rig, name)
    assert rig.runtime.controller.held_at_door
    assert not rig.robot.events


@pytest.mark.parametrize('case', [
    'floor', 'moved', 'config', 'revision', 'stale', 'missing', 'open', 'moving',
    'contact', 'conflict', 'restored', 'task', 'returning', 'not_docked', 'unstable',
    'old_frame', 'old_task', 'pending_return', 'missing_open', 'travel', 'lost',
    'sdk_task', 'sample_floor', 'cancelled', 'superseded',
])
def test_dock_close_recovery_rejects_uncertain_state(monkeypatch, case):
    rig = opened(monkeypatch)
    rt = rig.runtime
    ctl, c = rt.controller, rt.coordinator

    async def run():
        await interrupt_close(rig)
        settled(rig, second_poll=case != 'unstable', new_frame=case != 'old_frame')
        if case == 'floor':
            c.properties_api.status.current_map = 1
            poll(rig, map_flag=1)
        elif case == 'moved':
            change_frame(rig, point=(200, 0), charger=(200, 0))
        elif case == 'config':
            rt.entry.options['garage_bindings']['robot']['open_contact'] = 'binary_sensor.other'
        elif case == 'revision':
            rig.record['revision'] = 'mismatch'
        elif case == 'stale':
            rig.robot.now += 180
        elif case == 'missing':
            c.garage_dock_reference = None
        elif case == 'open':
            rig.robot.opened = True
        elif case in ('moving', 'contact', 'conflict', 'restored', 'missing_open', 'travel'):
            changes = {
                'moving': {'moving': True},
                'contact': {'close_contact': None},
                'missing_open': {'open_contact': None},
                'travel': {'close_contact': 'on'},
                'conflict': {'open_contact': 'off'},
                'restored': {'restored': True},
            }[case]
            observe = ctl.door_observation
            ctl.door_observation = lambda: dict(observe(), **changes)
        elif case == 'task':
            poll(rig, in_cleaning=1)
        elif case == 'returning':
            poll(rig, in_returning=1)
        elif case == 'not_docked':
            poll(rig, state='idle')
        elif case == 'old_task':
            ctl.task_in_progress = True
        elif case == 'pending_return':
            rt._manual_return_pending = True
        elif case == 'lost':
            c.last_update_success = False
        elif case == 'sdk_task':
            c.properties_api.status.in_cleaning = 1
        elif case == 'sample_floor':
            c.garage_status_sample['map_flag'] = 1
        elif case == 'cancelled':
            ctl.cancel_return()
        elif case == 'superseded':
            ctl.hold_at_door('close_stop_unverified')
            ctl.phase = 'blocked'
        await rejected(rig)

    asyncio.run(run())


def test_dock_close_recovery_is_not_automatic(monkeypatch):
    rig = opened(monkeypatch)
    rt = rig.runtime

    async def run():
        await interrupt_close(rig)
        settled(rig)
        rt.controller.refresh()
        await rt._sequence_step(False)
        rt.reset()
        assert rt.controller.held_at_door and rt.controller.close_interrupted
        assert not rig.robot.events

    asyncio.run(run())


def test_old_stage_cannot_claim_dock_recovery(monkeypatch):
    rig = opened(monkeypatch)
    rt = rig.runtime

    async def run():
        await interrupt_close(rig)
        settled(rig)
        rt.controller.move_door = AsyncMock(side_effect=AssertionError('old stage opened the door'))
        with pytest.raises(GarageControlError):
            from test_garage_stage_service import stage
            await rt.async_start_stage(stage(), AsyncMock(), previous_receipt={})
        assert rt.controller.held_at_door and not rig.robot.events

    asyncio.run(run())


@pytest.mark.parametrize('name', ['app_resume', 'app_goto_target', 'app_resume_build_map',
                                  'app_charge', 'manual_open'])
def test_non_clean_cannot_claim_dock_recovery(monkeypatch, name):
    rig = opened(monkeypatch)

    async def run():
        await interrupt_close(rig)
        settled(rig)
        if name == 'app_charge':
            # Already charging, so manual return is a no-op.
            await request(rig, name)
        elif name == 'manual_open':
            with pytest.raises(GarageControlError):
                await rig.runtime.async_request_open()
        else:
            await rejected(rig, name)
        assert rig.runtime.controller.held_at_door and rig.runtime.controller.close_interrupted
        assert not rig.robot.events

    asyncio.run(run())


@pytest.mark.parametrize('fault', ['conflict', 'return'])
def test_other_hold_cannot_authorize_clean(monkeypatch, fault):
    rig = opened(monkeypatch)

    async def run():
        await interrupt_close(rig, fault=fault)
        settled(rig)
        await rejected(rig)

    asyncio.run(run())


@pytest.mark.parametrize('name', ['app_start', 'routine'])
def test_queued_clean_cannot_claim_dock_recovery(monkeypatch, name):
    rig = opened(monkeypatch)

    async def run():
        async with rig.runtime._passage_lock:
            queued = asyncio.create_task(request(rig, name))
            await asyncio.sleep(0)
            await interrupt_close(rig)
            settled(rig)
        with pytest.raises(GarageControlError):
            await queued
        assert rig.runtime.controller.held_at_door
        assert not rig.robot.events

    asyncio.run(run())
