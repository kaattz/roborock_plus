"""B1–B6. The only command permitted on lost clearance is a protective pause."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from test_garage_unmanaged import installed, poll, stopped
from _garage_pkg.garage_door import DOCK_SERVICE_STATES, GarageControlError


VISITS = sorted(DOCK_SERVICE_STATES) + ['charging', 'charging_complete']


@pytest.mark.parametrize('state', VISITS)
@pytest.mark.parametrize('loss', ['before', 'after', 'unavailable', 'conflict', 'moving'])
def test_live_visit_never_grants_close_or_reopens(state, loss):
    async def run():
        rt, c, services, door = installed(loss != 'before')
        ctl = rt.controller
        rt._sequence_task = asyncio.current_task()
        ctl.task_in_progress = True
        poll(rt, state, active=state.startswith('charging'))
        assert ctl.robot.task_active and ctl.task_running()
        if state in DOCK_SERVICE_STATES:
            assert not ctl.robot_docked()
        if loss != 'before':
            assert not rt._safety.busy
            assert not await ctl.sequence_finished()
            assert not c.robot_commands and not services.calls
            with pytest.raises(GarageControlError):
                await rt.async_request_close()
            if loss == 'after':
                door(False)
            elif loss == 'moving':
                rt.hass.states.set('cover.door', 'closing')
            elif loss == 'conflict':
                rt.hass.states.set('binary_sensor.closed', 'on')
            else:
                rt.hass.states.set('binary_sensor.open', 'unavailable')
            rt.observe_status()
        assert rt._last_issue == 'dock_service_open_lost'
        await stopped(rt)
        assert c.robot_commands == [('app_pause', None)]
        assert not await ctl.sequence_finished() and not services.calls
    asyncio.run(run())


@pytest.mark.parametrize('state', VISITS)
@pytest.mark.parametrize('pending', [True, False])
def test_departure_after_unconfirmed_stop_brakes_only_once_more(state, pending):
    async def run():
        rt, c, services, _ = installed()
        rt.controller.PAUSE_CONFIRM_MAX_READS = 1
        rt.controller.sleep = AsyncMock()
        async def ignore(name):
            c.robot_commands.append(name)
            if len(c.robot_commands) == 1 and pending:
                await asyncio.Event().wait()
        c.properties_api.command.send = ignore
        poll(rt, state, active=state.startswith('charging'))
        if pending:
            await asyncio.sleep(0)
        else:
            await stopped(rt, 'pause_not_confirmed')
        assert c.robot_commands == ['app_pause']
        for _ in range(100):
            poll(rt, 'segment_cleaning')
            await asyncio.sleep(0)
        await stopped(rt, 'pause_not_confirmed')
        rt.observe_status()
        await asyncio.sleep(0)
        assert c.robot_commands == ['app_pause', 'app_pause']
        assert not services.calls
    asyncio.run(run())


def test_final_charging_is_not_a_service_visit():
    async def run():
        rt, c, services, _ = installed()
        for state in ('charging', 'charging_complete'):
            poll(rt, state)
            assert not rt._safety.busy and not rt.controller.task_running()
        assert not rt._last_issue and not c.robot_commands and not services.calls
    asyncio.run(run())


def test_open_departure_does_not_consume_protection_against_later_door_loss():
    async def run():
        rt, c, _, door = installed()
        poll(rt, 'charging', active=True)
        await stopped(rt)
        door(True)
        poll(rt, 'cleaning')
        assert len(c.robot_commands) == 1
        door(False)
        rt.observe_status()
        await stopped(rt)
        assert c.robot_commands == [('app_pause', None)] * 2
    asyncio.run(run())
