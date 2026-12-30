"""T40. Real runtime and inert HA, map and robot boundaries."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from test_garage_runtime_behaviour import build_runtime
from _garage_pkg import garage_guard_position, garage_safety


def installed(opened=False):
    rt, c, services, door = build_runtime(opened=opened)
    c.garage_runtime = rt
    c.properties_api.status = NS(current_map=0)
    rt._safety.enabled = True
    return rt, c, services, door


def poll(rt, state, *, active=False):
    c = rt.coordinator
    c.sample(state, docked=state.startswith('charging'), outside=True)
    c.garage_status_sample['map_flag'] = 0
    if active:
        c.garage_status_sample['in_cleaning'] = 1
    rt.observe_status()


async def stopped(rt, expected='protective_pause_confirmed'):
    assert rt._safety._brake is not None
    await rt._safety._brake
    assert rt.controller.held_at_door and rt.controller.last_error == expected
    assert rt._last_issue == expected and not rt.controller._pause_owned
    assert not rt.hass.services.calls


@pytest.mark.parametrize('state', ['docking', 'returning_home', 'going_to_wash_the_mop', 'starting'])
@pytest.mark.parametrize('opened', [True, False])
def test_external_trip_is_observed_without_ownership(state, opened):
    async def run():
        rt, c, services, door = installed(opened)
        ctl = rt.controller
        sentinel = (ctl._pause_epoch, ctl._pause_before, ctl.return_pause_deadline, ctl._pause_started)
        poll(rt, state)
        if opened:
            assert not rt._safety.busy and not c.robot_commands
            door(False)
        for _ in range(100):
            rt.observe_status()
        await stopped(rt)
        assert c.robot_commands == [('app_pause', None)]
        assert sentinel == (ctl._pause_epoch, ctl._pause_before, ctl.return_pause_deadline, ctl._pause_started)
        door(True)
        rt.reset()
        assert ctl.held_at_door and not services.calls
        assert len(rt.hass.bus.fired) == 2
    asyncio.run(run())


@pytest.mark.parametrize('case', ['outside', 'timeout', 'inside', 'return', 'leaving', 'later', 'unload'])
def test_startup_window_is_single_and_preemptible(monkeypatch, case):
    async def run():
        rt, c, services, door = installed()
        gate = asyncio.Event()
        async def read(_):
            if case == 'outside':
                return True
            await gate.wait()
        probe = AsyncMock(side_effect=read)
        monkeypatch.setattr(garage_guard_position, 'async_read_once', probe)
        monkeypatch.setattr(garage_guard_position, 'outside', lambda *_: False if case == 'inside' else None)
        assert garage_safety.FIRST_MAP_SECONDS == 2.5
        if case == 'timeout':
            monkeypatch.setattr(garage_safety, 'FIRST_MAP_SECONDS', 0.01)
        if case in ('leaving', 'later'):
            poll(rt, 'charging' if case == 'leaving' else 'idle')
        poll(rt, 'cleaning')
        assert rt._last_issue and not services.calls
        if case in ('inside', 'leaving', 'later'):
            probe.assert_not_called()
            assert rt._safety._window is None
        else:
            window = rt._safety._window
            for _ in range(10):
                rt.observe_status()
            await asyncio.sleep(0)
            assert probe.await_count == 1 and not c.robot_commands
            if case == 'return':
                poll(rt, 'returning_home')
                assert rt._safety._window is None
            elif case == 'unload':
                rt.shutdown()
                await asyncio.gather(window, return_exceptions=True)
                assert not c.robot_commands
                return
            else:
                await window
                if case == 'outside':
                    assert rt._last_issue == 'unmanaged_task' and not c.robot_commands
                    poll(rt, 'charging')
                    assert rt._last_issue is None
                    return
        await stopped(rt)
        assert c.robot_commands == [('app_pause', None)]
    asyncio.run(run())


@pytest.mark.parametrize('case', ['ack', 'old', 'floor', 'lost_reply', 'push', 'unload'])
def test_brake_requires_fresh_same_floor_pause(case):
    async def run():
        rt, c, services, _ = installed()
        ctl = rt.controller
        ctl.PAUSE_CONFIRM_MAX_READS = 2
        ctl.sleep = AsyncMock()
        async def send(name):
            c.robot_commands.append(name)
            if case == 'unload':
                return
            if case == 'push':
                rt.observe_live_status('paused', 0, from_push=True)
            elif case != 'ack':
                old = c.garage_status_sample['sampled_at']
                c.sample('paused', docked=False, outside=True)
                if case == 'old':
                    from datetime import timedelta
                    c.garage_status_sample['request_started_at'] = old - timedelta(seconds=1)
                if case == 'floor':
                    c.properties_api.status.current_map = 2
                if case == 'lost_reply':
                    raise TimeoutError
        c.properties_api.command.send = send
        poll(rt, 'docking')
        if case == 'unload':
            rt.shutdown()
            await asyncio.gather(rt._safety._brake, return_exceptions=True)
            assert not c.robot_commands
            return
        await stopped(rt, 'protective_pause_confirmed' if case == 'lost_reply' else 'pause_not_confirmed')
        assert c.robot_commands == ['app_pause']
    asyncio.run(run())


def test_managed_clean_has_no_external_brake():
    async def run():
        rt, c, services, _ = installed()
        rt._sequence_task = asyncio.current_task()
        poll(rt, 'cleaning')
        poll(rt, 'returning_home')
        assert not rt._safety.busy and not c.robot_commands and not rt._last_issue
    asyncio.run(run())


def test_map_callback_cannot_extend_deadline(monkeypatch):
    async def run():
        rt, c, _, _ = installed()
        monkeypatch.setattr(garage_guard_position, 'outside', lambda *_: None)
        poll(rt, 'cleaning')
        rt._safety._deadline = asyncio.get_running_loop().time()
        monkeypatch.setattr(garage_guard_position, 'outside', lambda *_: True)
        rt.observe_guard_position()
        await stopped(rt)
        assert c.robot_commands == [('app_pause', None)]
    asyncio.run(run())


def test_fresh_map_preempts_slow_read_and_one_alert_clears(monkeypatch):
    async def run():
        rt, c, _, _ = installed()
        gate = asyncio.Event()
        monkeypatch.setattr(garage_guard_position, 'async_read_once', lambda _: gate.wait())
        monkeypatch.setattr(garage_guard_position, 'outside', lambda *_: None)
        poll(rt, 'cleaning')
        task = rt._safety._window
        await asyncio.sleep(0)
        monkeypatch.setattr(garage_guard_position, 'outside', lambda *_: True)
        rt.observe_guard_position()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled() and not c.robot_commands
        poll(rt, 'charging')
        assert [event['active'] for _, event in rt.hass.bus.fired] == [True, False]
    asyncio.run(run())


@pytest.mark.parametrize('case', [
    'recover', 'startup_read', 'timeout', 'inside', 'return', 'floor', 'charging', 'open', 'read_error',
])
def test_outside_gap(monkeypatch, case):
    async def run():
        rt, c, services, door = installed()
        safety = rt._safety
        clear = None if case == 'startup_read' else True
        monkeypatch.setattr(garage_guard_position, 'outside', lambda *_: clear)
        probe = AsyncMock(return_value=True)
        monkeypatch.setattr(garage_guard_position, 'async_read_once', probe)
        poll(rt, 'cleaning')
        if case == 'startup_read':
            await safety._window
            probe.reset_mock()
        clear = None
        probe.return_value = None
        if case == 'read_error':
            probe.side_effect = OSError
        if case == 'timeout':
            monkeypatch.setattr(garage_safety, 'MAP_GAP_SECONDS', 0.05)
        loop = asyncio.get_running_loop()
        start = loop.time()
        poll(rt, 'cleaning')
        window, deadline = safety._window, safety._deadline
        assert window and start + garage_safety.MAP_GAP_SECONDS <= deadline <= loop.time() + garage_safety.MAP_GAP_SECONDS
        await asyncio.sleep(0)
        for _ in range(5):
            rt.observe_guard_position()
            rt.observe_status()
        assert safety._window is window and safety._deadline == deadline
        assert rt._last_issue == 'unmanaged_task' and not c.robot_commands and not services.calls
        probe.assert_awaited_once()
        if case == 'timeout':
            await asyncio.wait_for(window, 1)
        elif case == 'inside':
            clear = False
            rt.observe_guard_position()
        elif case == 'return':
            poll(rt, 'returning_home')
        elif case == 'floor':
            c.properties_api.status.current_map = c.garage_status_sample['map_flag'] = 1
            rt.observe_status()
        elif case in ('charging', 'open'):
            if case == 'open':
                door(True)
                rt.observe_status()
                assert safety._window is None and rt._last_issue is None
                door(False)
                rt.observe_status()
            else:
                poll(rt, 'charging')
                poll(rt, 'cleaning')
        else:
            clear = True
            rt.observe_guard_position()
            await asyncio.gather(window, return_exceptions=True)
            assert window.cancelled() and not safety.busy and not c.robot_commands
            assert rt._last_issue == 'unmanaged_task'
            return
        await stopped(rt)
        assert c.robot_commands == [('app_pause', None)]
    asyncio.run(run())


def test_busy_brake_blocks_manual_charge():
    from _garage_pkg.garage_door import GarageControlError

    async def run():
        rt, c, _, _ = installed()
        poll(rt, 'docking')
        transport = AsyncMock()
        with pytest.raises(GarageControlError, match='return_continue_required'):
            await rt.async_send('app_charge', transport)
        await stopped(rt)
        transport.assert_not_awaited()
        assert len(c.robot_commands) == 1
    asyncio.run(run())


def test_cold_start_never_replays_stale_return():
    async def run():
        rt, c, _, _ = installed()
        c.last_update_success = False
        poll(rt, 'docking')
        assert rt._last_issue == 'garage_status_unavailable' and not rt._safety.busy
        c.last_update_success = True
        poll(rt, 'charging')
        assert rt._last_issue is None and not c.robot_commands
    asyncio.run(run())
