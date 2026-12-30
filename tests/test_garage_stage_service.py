"""A stage owns a real dispatch and must wait through its final close."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from test_garage_runtime_behaviour import build_runtime
from _garage_pkg.garage_door import GarageControlError


def stage():
    return {'command': 'app_segment_clean', 'params': [{'segments': [3]}],
            'settings': [{'command': cmd, 'params': [n]} for cmd, n in (
                ('set_custom_mode', 102), ('set_water_box_custom_mode', 202), ('set_mop_mode', 303))]}


def rig(opened=True, permission=True):
    rt, c, services, door = build_runtime(opened=opened, permission=permission)
    c.properties_api.status = NS(current_map=0)
    rt.binding['dock_settle_seconds'] = 2
    rt.binding['task_door_mode'] = 'hold_open'

    def sample(state, active=False):
        c.sample(state, docked=state.startswith('charging'), outside=not state.startswith('charging'))
        c.garage_status_sample['map_flag'] = 0
        if active:
            c.garage_status_sample['in_cleaning'] = 1
        rt.observe_status()

    sample('charging')
    return rt, services, door, sample


@pytest.mark.parametrize('fault', ['command', 'missing', 'duplicate', 'unknown', 'bool', 'repeat', 'params',
                                   'empty', 'timeout', 'extra', 'zone', 'segments'])
def test_invalid_stage_has_no_side_effects(fault):
    rt, services, _, _ = rig(False)
    value = stage()
    settings = value['settings']
    if fault == 'command':
        value['command'] = 'app_charge'
    elif fault == 'missing':
        settings.pop()
    elif fault == 'duplicate':
        settings.append(settings[0])
    elif fault == 'unknown':
        settings[0]['command'] = 'app_resume'
    elif fault == 'bool':
        settings[0]['params'] = [True]
    elif fault == 'repeat':
        value.update(command='app_start', params=None)
    elif fault == 'params':
        value['params'] = '3'
    elif fault == 'empty':
        value['params'] = []
    elif fault == 'timeout':
        value['timeout_minutes'] = float('nan')
    elif fault == 'zone':
        value.update(command='app_zoned_clean', params=[[1, 2]])
    elif fault == 'segments':
        value['params'] = [{'segments': [False]}]
    else:
        value['other'] = True
    send = AsyncMock(side_effect=AssertionError('invalid stage reached the transport'))
    with pytest.raises(GarageControlError, match='invalid_stage'):
        asyncio.run(rt.async_start_stage(value, send))
    assert not services.calls and not send.called


@pytest.mark.parametrize('case', ['close', 'closed', 'manual', 'forbidden', 'failed', 'never_started',
                                  'safety', 'held', 'settings', 'epoch', 'timeout', 'cancel'])
def test_stage_sequence(case):
    async def run():
        rt, services, door, sample = rig(False, case != 'forbidden')
        if case == 'manual':
            rt.controller.automatic_close = lambda: False
        if case == 'never_started':
            rt.START_CONFIRMATION_SECONDS = 0
        sent, gate = asyncio.Event(), asyncio.Event()
        calls = []

        async def send(name, params):
            calls.append((name, params))
            if case == 'settings':
                raise RuntimeError('setting failed')
            if case == 'epoch':
                rt.controller.cancel_return()
            if name == 'app_segment_clean':
                assert rt.controller.open_confirmed()
                sent.set()
                if case != 'never_started':
                    sample('cleaning')

        async def tick(_):
            await gate.wait()
            await asyncio.sleep(0)

        rt._sequence_sleep = tick
        task = asyncio.create_task(rt.async_start_stage(stage(), send))
        if case in ('settings', 'epoch'):
            with pytest.raises((RuntimeError, GarageControlError)):
                await task
            assert len(calls) == 1 and rt.stage_result == 'failed'
            return
        await asyncio.wait_for(sent.wait(), 1)
        assert services.calls[0][1] == 'open_cover'
        if case == 'never_started':
            with pytest.raises(GarageControlError, match='clean_command_not_started'):
                await task
            assert len(services.calls) == 1
            return
        for state, active in [('cleaning', True), ('charging', True), ('idle', False)]:
            sample(state, active)
            await asyncio.sleep(0)
            assert not task.done()
        if case == 'cancel':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not rt._sequence_task.done() and rt.stage_result == 'failed'
            return
        if case == 'timeout':
            with pytest.raises(GarageControlError, match='stage_timeout'):
                await rt._await_stage_completion(0.001, epoch=rt.controller._command_epoch, sequence=rt._sequence_task)
            assert not rt._sequence_task.done()
        for _ in range(4):
            sample('charging')
        if case == 'closed':
            door(False)
        if case == 'failed':
            rt.controller.move_door = AsyncMock(side_effect=GarageControlError('close_failed'))
        if case == 'safety':
            rt._safety.issue = 'pause_not_confirmed'
        if case == 'held':
            rt.controller.hold_at_door('resume_not_observed')
        await asyncio.sleep(0)
        assert not task.done(), 'stable charging alone must not complete a pending sequence'
        gate.set()
        if case in ('failed', 'forbidden', 'safety', 'held'):
            with pytest.raises(GarageControlError) as exc:
                await asyncio.wait_for(task, 2)
            assert rt.stage_result == 'failed'
            if case == 'forbidden':
                assert exc.value.reason == 'close_not_allowed'
            return
        result = await asyncio.wait_for(task, 2)
        assert result['result'] == 'succeeded' and result['reason'] is None
        assert rt._sequence_task.done()
        assert len(services.calls) == (1 if case in ('manual', 'closed') else 2)
    asyncio.run(run())


@pytest.mark.parametrize('case', ['app_start', 'app_zoned_clean', 'lost_open', 'binding'])
def test_stage_settings_precede_short_departure(monkeypatch, case):
    from test_garage_short_exit import short_exit

    rig = short_exit(monkeypatch, opened=False)
    rt = rig.runtime
    value = stage()
    if case == 'app_zoned_clean':
        value.update(command='app_zoned_clean', params=[[50, 60, 1000, 2000, 2]])
    else:
        value.update(command='app_start', params=None)
        value['settings'].append({'command': 'set_clean_repeat_times', 'params': {'repeat': 2}})
    calls = []

    async def send(name, params):
        if name == case:
            assert rig.samples == ['manual_mode', 'idle', 'idle']
            assert rt.controller.open_confirmed()
            assert params == value['params']
            raise RuntimeError('dispatch reached')
        assert rt.controller.open_confirmed() and 'app_rc_start' not in rig.robot.events
        calls.append((name, params))
        if len(calls) == len(value['settings']):
            if case == 'lost_open':
                rig.robot.opened = False
            elif case == 'binding':
                rt.entry.options['garage_bindings']['robot']['enabled'] = False

    if case in ('lost_open', 'binding'):
        with pytest.raises(GarageControlError):
            asyncio.run(rt.async_start_stage(value, send))
        assert 'app_rc_start' not in rig.robot.events
    else:
        with pytest.raises(RuntimeError, match='dispatch reached'):
            asyncio.run(rt.async_start_stage(value, send))
    assert calls == [(v['command'], v['params']) for v in value['settings']]
