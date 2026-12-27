"""Exercise production mode changes with simulated evidence and command transport."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace as NS

import garage_pkg_loader  # noqa: F401 - initialize the isolated package before importing it
import pytest
from _garage_pkg.garage_config import GarageConfigError
from _garage_pkg.garage_door import GarageControlError
from test_controlled_exit_runtime import build
from test_exit_sweep import BOUNDS, CORRIDOR, FLOOR, REVISION, P, door, proposal


def rig(monkeypatch, **settings):
    from _garage_pkg import exit_permission as ep
    rt, c, gate, services = build(timeout=120)
    rt.binding.update(settings)
    rt.controller.binding.update(settings)
    c.config_entry.options['garage_bindings'] = {'robot': dict(rt.binding)}
    rt.fixed_review = {'physical_revision': REVISION,
                       'reference': {'map_reference': {'map_flag': 0},
                                     'parked_position': dict(zip('xy', P, strict=True)),
                                     'reviewed_dock': {'x': 0, 'y': 0}}}
    c.properties_api.map_content.raw_api_response = FLOOR
    c.properties_api.status = NS(current_map=0)
    rt.exit_evidence = lambda: ep.ExitEvidence(BOUNDS, CORRIDOR, 201, 20, 'checked', True)
    rt._fixed_dock_reason = lambda result: None
    monkeypatch.setattr(ep, 'fixed_geometry', lambda *args: door())
    gate.move('open_cover')
    rt.controller.refresh()
    return rt, c, gate, services


async def change(monkeypatch, rt, action):
    data = []
    await rt.async_exit_options(action, rt.exit_clearance()['revision'], data.append)
    assert data and rt.exit_clearance()['permitted'] is False
    new, c, gate, services = rig(monkeypatch, **data[0])
    new.hass.data = rt.hass.data
    assert new.exit_clearance()['permitted'] is False
    new.finish_exit_reload(rt)
    return new, c, gate, services


def test_missing_measurements_remain_blocked(monkeypatch):
    rt, c, _, services = rig(monkeypatch)
    rt.exit_evidence = None
    info = rt.exit_clearance()
    assert info['geometry_valid'] and not info['permitted'] and info['target'] is None
    assert info['reason'] == 'exit_bounds_unverified'
    with pytest.raises(GarageConfigError):
        asyncio.run(rt.async_exit_options('arm', info['revision'], pytest.fail))
    assert not c.commands and not services.calls


@pytest.mark.parametrize('loss', ['stale', 'busy', 'moving', 'active', 'door', 'conflict', 'premature', 'save'])
def test_options_recheck(monkeypatch, loss):
    rt, c, gate, services = rig(monkeypatch)
    info = rt.exit_clearance()
    writes = []
    action = 'arm'
    if loss == 'stale':
        rt.binding['operation_timeout_seconds'] += 1
    elif loss == 'busy':
        asyncio.run(rt._passage_lock.acquire())
    elif loss == 'moving':
        c.observe(state='idle')
    elif loss == 'active':
        rt.controller.task_in_progress = True
    elif loss == 'door':
        gate.states.set('binary_sensor.open', 'unknown')
    elif loss == 'conflict':
        evidence = rt.exit_evidence()
        rt.exit_evidence = lambda: replace(evidence, external_clear=False)
        info = rt.exit_clearance()
    elif loss == 'premature':
        action = 'sweep'

    def save(binding):
        if loss == 'save':
            raise OSError
        writes.append(binding)

    with pytest.raises(GarageConfigError):
        asyncio.run(rt.async_exit_options(action, info['revision'], save))
    assert not writes and not services.calls and not c.commands
    assert rt.exit_clearance()['supervision'] == 'none'


@pytest.mark.parametrize('mode,pending', [('sweep', False), ('legacy', True)])
def test_restart_never_grants_permission(monkeypatch, mode, pending):
    rt, c, _, services = rig(monkeypatch, exit_clearance_mode=mode, exit_verification_pending=pending)
    for call in [rt.async_request_close(), rt.async_send('app_start', pytest.fail), rt.async_routine(pytest.fail)]:
        with pytest.raises(GarageControlError):
            asyncio.run(call)
    assert not services.calls and not c.commands
    assert not rt.exit_clearance()['permitted']


def test_armed_revocation_and_no_revival(monkeypatch):
    rt, *_ = rig(monkeypatch)
    rt, c, _, services = asyncio.run(change(monkeypatch, rt, 'arm'))
    assert rt.exit_clearance()['supervision'] == 'armed'
    assert rt.exit_clearance()['target'] == dict(zip('xy', proposal().candidate, strict=True))
    original = rt.binding['open_contact']
    rt.binding['open_contact'] = 'binary_sensor.changed'
    assert rt.exit_clearance()['geometry_valid'] and not rt.exit_clearance()['permitted']
    rt.binding['open_contact'] = original
    assert not rt.exit_clearance()['permitted']
    with pytest.raises(GarageControlError):
        asyncio.run(rt.async_send('app_start', pytest.fail))
    assert not c.commands and not services.calls


def raw(point):
    from test_door_sweep_map_reference import frame, position_block
    return frame(FLOOR[20:], position_block(1, P), position_block(8, point))


@pytest.mark.parametrize('loss', ['none', 'short', 'side', 'timeout', 'cancel', 'door', 'repeat',
                                   'signature', 'no_start', 'untrusted', 'origin', 'replay', 'cached'])
def test_supervised_trip(monkeypatch, loss):
    async def run():
        original, *_ = rig(monkeypatch)
        rt, c, gate, services = await change(monkeypatch, original, 'arm')
        rt._zone_provider = lambda: pytest.fail('no red box query during supervised trip')
        from _garage_pkg.exit_permission import frame_id
        target = proposal().candidate
        trace = []
        clock = [0]
        rt.clock = lambda: clock[0]
        api = c.properties_api
        c.observe(state='charging', x=P[0], y=P[1])
        async def get_map(*args):
            trace.append('read')
            if len(trace) == 1:
                return raw(target if loss == 'origin' else P)
            if loss == 'timeout':
                raise TimeoutError
            if loss == 'cancel':
                rt.controller.cancel_return()
            if loss == 'door':
                gate.move('close_cover')
            if loss == 'signature':
                rt.binding['open_contact_state'] = 'on'
            if loss == 'repeat':
                return raw(P)
            if loss == 'short':
                return raw((target[0]-600, target[1]))
            if loss == 'side':
                return raw((target[0], target[1]+400))
            if loss == 'replay':
                rt._exit.frames.append(frame_id(raw(target)))
            if loss == 'cached':
                api.map_content.raw_api_response = raw(target)[:16] + bytes(4) + raw(target)[20:]
            return raw(target)
        api.map_content.rpc_channel = NS(send_command=get_map)
        async def goto(command, params):
            assert (command, params) == ('app_goto_target', list(target))
            trace.append('goto')
            c.observe(state='idle' if loss == 'no_start' else 'going_to_target')
        api.command.send = goto
        async def advance(delta):
            clock[0] += 5
            c.observe(state='idle', x=target[0], y=target[1], trusted=loss != 'untrusted')
        rt._exit_sleep = advance
        async def clean():
            trace.append('clean')
            c.observe(state='cleaning')
        async def dock(delay):
            c.observe(state='charging', x=P[0], y=P[1])
        rt._sequence_sleep = dock
        if loss == 'none':
            await rt.async_send('app_start', clean)
            await rt._sequence_task
            assert trace == ['read', 'goto', 'read', 'clean']
            assert rt._exit.completed
            assert rt.exit_clearance()['supervision'] == 'locked'
            with pytest.raises(GarageControlError):
                await rt.async_send('app_start', clean)
            released, *_ = await change(monkeypatch, rt, 'release')
            live, *_ = await change(monkeypatch, released, 'sweep')
            live._zone_provider = lambda: pytest.fail('sweep read the box')
            assert live.exit_clearance()['permitted']
            assert live.exit_target_attributes()['controlled_exit_target'] == list(target)
            assert not live._automatic_close()
            with pytest.raises(GarageConfigError, match='close_protection_unverified'):
                await change(monkeypatch, live, 'enable_close')
        else:
            with pytest.raises(GarageControlError):
                await rt.async_send('app_start', clean)
            assert 'clean' not in trace and not rt._exit.completed
            assert trace.count('goto') == (0 if loss == 'origin' else 1)
            assert rt.exit_clearance()['supervision'] == 'locked'
        assert not services.calls
        assert not rt.close_allowed()
    asyncio.run(run())


def test_expired_or_cancelled_cannot_arm_again(monkeypatch):
    for cancelled in (True, False):
        rt, *_ = rig(monkeypatch)
        rt, c, _, services = asyncio.run(change(monkeypatch, rt, 'arm'))
        if cancelled:
            asyncio.run(rt.async_send('app_stop', lambda: asyncio.sleep(0)))
        else:
            rt.clock = lambda: 99999
        with pytest.raises(GarageControlError):
            asyncio.run(rt.async_send('app_start', pytest.fail))
        assert not services.calls and not c.commands


@pytest.mark.parametrize('loss', ['none', 'intersect', 'changed', 'age', 'pause'])
def test_return_uses_fixed_review(monkeypatch, loss):
    rt, c, _, services = rig(monkeypatch, exit_clearance_mode='sweep')
    rt._exit.signature = rt.exit_clearance()['revision']
    rt._zone_provider = lambda: pytest.fail('red zone used for fixed return')
    c.observe(state='paused')
    ctl = rt.controller
    ctl._pause_owned = True
    ctl._pause_epoch = ctl._command_epoch
    ctl._pause_started = c.now
    ctl._pause_map = 0
    async def get_map(*args):
        return raw((P[0]+300, P[1]) if loss == 'intersect' else proposal().candidate)
    c.properties_api.map_content.rpc_channel = NS(send_command=get_map)
    asyncio.run(rt._prepare_passage_clearance())
    if loss == 'changed':
        rt.binding['open_contact_state'] = 'on'
    if loss == 'age':
        rt.clock = lambda: 999
    if loss == 'pause':
        ctl._pause_owned = False
    assert (rt._passage_clearance() is None) == (loss == 'none')
    assert not services.calls and not c.commands


def test_actual_review_survives_feedback_change_without_becoming_permission():
    from test_door_sweep_fixed import draft, parked
    from test_door_sweep_identity import door_binding

    state = asyncio.run(draft())
    rt, c, *_ = build()
    rt.binding.update(door_binding())
    rt.controller.binding.update(rt.binding)
    c.config_entry.options['garage_bindings'] = {'robot': dict(rt.binding)}
    c.properties_api = state.entity.coordinator.properties_api
    c.properties_api.home = state.entity._home_trait
    c.properties_api.status = state.entity._status_trait
    c.properties_api.map_content.raw_api_response = parked()
    rt.set_fixed_review(state.candidates.pending['fixed_preview'][1])
    first = rt.exit_clearance()
    assert first['geometry_valid'] and first['reason'] == 'exit_bounds_unverified'
    rt.binding['open_contact'] = 'binary_sensor.replacement'
    changed = rt.exit_clearance()
    assert changed['geometry_valid'] and not changed['permitted']
    assert changed['revision'] != first['revision']


def test_entry_reload_freezes_sibling_and_failed_handoff(monkeypatch):
    rt, *_ = rig(monkeypatch)
    sibling, *_ = rig(monkeypatch)
    sibling._exit.key = (rt.entry.entry_id, 'sibling')
    sibling.hass = rt.hass
    asyncio.run(rt.async_exit_options('arm', rt.exit_clearance()['revision'], lambda _: None))
    assert sibling._exit.frozen
    with pytest.raises(GarageControlError):
        asyncio.run(sibling.async_send('app_start', pytest.fail))
    with pytest.raises(GarageConfigError):
        sibling.finish_exit_reload(rt)
    assert rt._exit.frozen


def test_parked_idle_does_not_mean_departed(monkeypatch):
    rt, c, *_ = rig(monkeypatch, exit_clearance_mode='sweep')
    rt._exit.signature = rt.exit_clearance()['revision']
    c.observe(state='idle', x=P[0], y=P[1])
    rt.controller.refresh()
    assert not rt.controller.robot_outside()
    c.observe(state='idle', x=proposal().candidate[0], y=P[1])
    rt.controller.refresh()
    assert rt.controller.robot_outside()


def test_supervision_not_proven_by_return_status(monkeypatch):
    rt, *_ = rig(monkeypatch)
    rt, c, *_ = asyncio.run(change(monkeypatch, rt, 'arm'))
    rt._exit.begin(True)
    stamp = c.now
    rt.START_CONFIRMATION_SECONDS = 0
    c.observe(state='returning_home')
    assert not asyncio.run(rt._await_clean_started((stamp, stamp), rt.controller._command_epoch))
    assert c.commands == [('app_pause', None)]
    assert rt.controller.held_at_door


def test_stale_revision_alone_rejects_commit(monkeypatch):
    rt, *_ = rig(monkeypatch)
    writes = []
    with pytest.raises(GarageConfigError, match='exit_preview_expired'):
        asyncio.run(rt.async_exit_options('arm', 'other-revision', writes.append))
    assert not writes


def test_arm_deadline_blocks_before_dispatch(monkeypatch):
    rt, *_ = rig(monkeypatch)
    rt, *_ = asyncio.run(change(monkeypatch, rt, 'arm'))
    rt.clock = lambda: 99999
    assert not rt.exit_clearance()['permitted']


def test_supervision_excludes_final_close(monkeypatch):
    rt, *_ = rig(monkeypatch)
    rt, *_ = asyncio.run(change(monkeypatch, rt, 'arm'))
    rt._exit.begin(True)
    calls = []
    async def record():
        calls.append('close')
    rt.controller.close_door = record
    rt.controller.task_in_progress = True
    assert asyncio.run(rt.controller.sequence_finished())
    assert calls == []


@pytest.mark.parametrize('change', ['none', 'different_frame', 'replaced', 'outside', 'late'])
def test_fixed_dock_requires_current_raw_pair(monkeypatch, change):
    from _garage_pkg.exit_permission import assess, frame_id
    from _garage_pkg.v1_map_position import GaragePositionSample
    from garage_verified import publish_frame

    rt, c, *_ = rig(monkeypatch, exit_clearance_mode='sweep')
    del rt._fixed_dock_reason
    rt.fixed_review['reference']['reviewed_dock'] = {'x': P[0], 'y': P[1]}
    c.properties_api.map_content.map_data.charger = NS(x=P[0], y=P[1])
    c.polling = False
    point = (P[0]+(13 if change == 'outside' else 0), P[1])
    c.observe(state='charging', x=point[0], y=point[1])
    stamp = c.garage_status_sample['sampled_at']
    payload = raw(point)
    c.properties_api.map_content.raw_api_response = payload
    publish_frame(c, GaragePositionSample(1, stamp, stamp, frame_id(payload), c.duid, 0, 'charging', *point, *P))
    if change == 'different_frame':
        c.properties_api.map_content.raw_api_response = raw(proposal().candidate)
    if change == 'replaced':
        c.garage_position_sample = replace(c.garage_position_sample, charger_x=0)
    if change == 'late':
        c.now += 25
    rt.controller.refresh()
    assert (rt._fixed_dock_reason(assess(rt)) is None) == (change == 'none')


def test_no_spontaneous_reauthorization_after_live_floor_change(monkeypatch):
    rt, *_ = rig(monkeypatch)
    rt, *_ = asyncio.run(change(monkeypatch, rt, 'arm'))
    rt.observe_live_status('charging', 1)
    rt.observe_live_status('charging', 0)
    assert not rt.exit_clearance()['permitted']





