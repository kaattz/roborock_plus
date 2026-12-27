"""The exit observer never asks a device for data or acquires a motion permit."""
import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import garage_pkg_loader  # noqa: F401
import pytest
from _garage_pkg.exit_close_shadow import ExitShadow, Model, compare
from _garage_pkg.garage_door import GarageControlError
from _garage_pkg.v1_map_position import GaragePositionSample
from test_controlled_exit_runtime import WAYPOINT, build


def observation(time, state='idle', *, start=None, distance=1800):
    stamp = datetime.fromtimestamp(time, UTC)
    frame = GaragePositionSample(int(time), datetime.fromtimestamp(start or time, UTC), stamp,
                                 f'frame-{time}', 'robot', 0, state, 0, distance, 0, 0)
    return NS(utc=time, sample_utc=time, sample_started_utc=time, position_sample=frame,
              map_flag=0, state=state, fresh=True, position_trusted=True,
              task_active=state == 'cleaning', x=0, y=distance)


def replay(change=None):
    probe = ExitShadow(duid='robot')
    probe.mark('begin', observation(1, 'charging'), target=(0, 1500))
    probe.mark('goto', observation(2, 'charging'))
    probe.mark('settling', observation(3))
    probe.mark('settled', observation(4))
    clean = observation(6, start=3 if change == 'early' else 5)
    if change == 'missing':
        clean.position_sample = None
    probe.mark('clean', clean)
    if change == 'late':
        probe.map_result(observation(7).position_sample)
    probe.mark('working', observation(8, 'cleaning'))
    probe.mark('check', observation(10, 'cleaning'))
    final = observation(25, 'cleaning', distance=1549 if change == 'close' else 1550)
    if change == 'same':
        final.position_sample = replace(final.position_sample, content_id='frame-10')
    if change == 'floor':
        final.map_flag = 1
    if change == 'gap':
        probe.mark('check', observation(18, 'cleaning', distance=800))
    if change == 'cancel':
        probe.mark('revoke', final)
    if change != 'no_close':
        probe.mark('close', final)
    return probe


def model():
    plan = NS(verdict='pass', reason='clear', candidate=(5, 1600),
              sweep=NS(distance_mm=lambda x, y: y, local_mm=lambda x, y: (x, y), radius_mm=225))
    return Model('robot', 0, plan, 20, 50, frozenset({'frame-6', 'frame-10', 'frame-25', 'frame-18'}))


@pytest.mark.parametrize(('change', 'arrival', 'close'), [
    (None, 'pass', 'pass'), ('early', 'unknown', 'unknown'),
    ('missing', 'unknown', 'unknown'), ('late', 'pass', 'pass'),
    ('close', 'pass', 'would_block'), ('same', 'pass', 'unknown'),
    ('gap', 'pass', 'would_block'), ('floor', 'pass', 'unknown'),
    ('no_close', 'pass', 'unknown'), ('cancel', 'pass', 'unknown'),
])
def test_independent_verdicts_and_deadlines(change, arrival, close):
    trip = replay(change)
    result = compare(trip, model(), assess=lambda *_: NS(verdict='pass', reason='clear'))
    assert result['arrival'][0] == arrival
    assert result['close'][0] == close
    assert result['target'] == (0, 1500)
    assert result['candidate'] == (5, 1600)
    if change == 'late':
        assert result['clean']['id'] == 6 and result['late_map']['id'] == 7


def test_unknown_inputs_cannot_pass_and_no_map_is_logged():
    report = compare(replay())
    assert report['arrival'][0] == report['close'][0] == 'unknown'
    assert report['close_dispatch']['id'] == 25
    assert 'raw' not in str(report)


def test_failed_or_delayed_map_cannot_backfill_the_dispatch_snapshot():
    trip = replay('missing')
    trip.map_result(None)
    trip.map_result(observation(30).position_sample)
    report = compare(trip, model(), assess=lambda *_: pytest.fail('no timely frame'))
    assert report['arrival'][0] == 'unknown'
    assert report['late_map']['id'] == 30
    assert report['close_dispatch']['id'] == 25
    assert report['map_failures'] == 1


async def run_trip(enabled, *, failure=None):
    runtime, co, _, services = build()
    events, reports = [], []
    runtime._exit_shadow_enabled = enabled
    runtime._exit_shadow_sink = reports.append
    if failure == 'logging':
        def broken(_):
            raise RuntimeError('log unavailable')
        runtime._exit_shadow_sink = broken

    async def goto(name, params):
        events.append((name, params))
        co.observe(state='idle', x=WAYPOINT[0], y=WAYPOINT[1])

    async def send():
        events.append('clean')
        if failure != 'restart':
            co.observe(state='cleaning')

    if failure == 'blocked':
        runtime.controller.docked_clearance = lambda: 'dock_clearance_unverified'
    runtime.async_control_command = goto
    async def stop(_):
        if failure == 'restart':
            runtime.shutdown()
        else:
            runtime.controller.cancel_return()
    runtime._sequence_sleep = stop
    try:
        await runtime.async_send('app_start', send)
        monitor = runtime._sequence_task
        try:
            await monitor
        except asyncio.CancelledError:
            assert failure == 'restart'
    except GarageControlError:
        assert failure == 'blocked'
    await asyncio.sleep(0)
    return (services.calls, events, co.samples, runtime.controller.phase), reports


@pytest.mark.parametrize('failure', [None, 'blocked', 'restart', 'logging'])
def test_runtime_baseline_has_identical_commands_and_polls(failure):
    baseline, empty = asyncio.run(run_trip(False, failure=failure))
    observed, reports = asyncio.run(run_trip(True, failure=failure))
    assert baseline == observed and not empty
    if failure == 'logging':
        return
    assert len(reports) == 1
    assert reports[0]['close_dispatch'] is None
    assert reports[0]['reason'] == {
        None: 'close_protection_unverified', 'blocked': 'dock_clearance_unverified',
        'restart': 'shutdown'}[failure]
    if failure == 'blocked':
        assert observed[0] == observed[1] == []
    else:
        assert observed[1] == [('app_goto_target', list(WAYPOINT)), 'clean']


def test_only_independent_settled_polls_can_be_compared():
    trip = replay()
    trip.stages['settling'] = trip.stages['settled']
    assert compare(trip, model(), assess=lambda *_: NS(verdict='pass', reason='clear'))['arrival'][0] == 'unknown'


def test_observation_uses_a_real_door_plan_and_cannot_read_a_later_position():
    from test_exit_sweep import P, proposal

    plan = proposal()
    trial = replay()
    sample = trial.stages['clean']
    sample.x, sample.y = plan.candidate
    sample.position_sample = replace(sample.position_sample, x=sample.x, y=sample.y)
    verified = replace(model(), plan=plan)
    assert compare(trial, verified)['arrival'][0] == 'pass'
    sample.x, sample.y = P
    sample.position_sample = replace(sample.position_sample, x=P[0], y=P[1])
    assert compare(trial, verified)['arrival'][0] == 'would_block'
    assert compare(trial, replace(verified, reviewed_frames=frozenset()))['arrival'][0] == 'unknown'


@pytest.mark.parametrize('issue', ['device', 'changed_floor', 'no_goto', 'plan', 'inside'])
def test_no_cross_trip_or_cabinet_side_clearance(issue):
    trip, evidence = replay(), model()
    if issue == 'device':
        trip.duid = 'other'
    if issue == 'changed_floor':
        trip.stages['goto'].map_flag = 1
    if issue == 'no_goto':
        del trip.stages['goto']
    if issue == 'plan':
        evidence.plan.verdict = 'unknown'
    if issue == 'inside':
        evidence.plan.sweep.local_mm = lambda x, y: (x, -3000)
    result = compare(trip, evidence, assess=lambda *_: NS(verdict='pass', reason='clear'))
    assert result['close'][0] != 'pass'
    if issue == 'device':
        assert result['arrival'][0] == 'unknown'


def test_observing_a_successful_close_adds_no_device_calls_or_waits(monkeypatch):
    from test_garage_departure_map import DepartureRig

    real_sleep = asyncio.sleep

    async def exercise(enabled):
        rig = DepartureRig()
        runtime = rig.runtime
        runtime.controller.task_in_progress = False
        runtime.binding.update(controlled_exit_enabled=True, controlled_exit_direction='north',
                               controlled_exit_distance_mm=623, controlled_exit_timeout_seconds=10)
        runtime.controller.docked_clearance = lambda: None
        runtime._exit_shadow_enabled = enabled
        waits, reports = [], []
        runtime._exit_shadow_sink = reports.append
        rig.state, rig.y = 'charging', 28439
        rig.publish_sample()

        async def goto(command, params):
            rig.events.append((command, params))
            rig.state, rig.y = 'idle', params[1]
            rig.publish_sample(dt_seconds=1)

        async def clean():
            rig.events.append('clean')
            rig.state, rig.y = 'cleaning', 25500
            rig.publish_sample(dt_seconds=1)

        async def poll(delay):
            waits.append(delay)
            if delay > 0:
                rig.publish_sample(dt_seconds=delay)
            await real_sleep(0)

        async def next_step(delay):
            waits.append(delay)
            if 'cover:close_cover' in rig.events:
                runtime.controller.cancel_return()
            else:
                rig.publish_sample(dt_seconds=5)
            await real_sleep(0)

        runtime._sequence_sleep = next_step
        runtime.async_control_command = goto
        monkeypatch.setattr(asyncio, 'sleep', poll)
        await runtime.async_send('app_start', clean)
        await asyncio.wait_for(runtime._sequence_task, timeout=2)
        await real_sleep(0)
        return rig.events, waits, reports

    off, on = (asyncio.run(exercise(enabled)) for enabled in (False, True))
    assert off[:2] == on[:2]
    assert not off[2] and len(on[2]) == 1
    assert on[0] == [('app_goto_target', list(WAYPOINT)), 'clean', 'cover:close_cover']
    report = on[2][0]
    assert report['reason'] == 'closed_outside'
    assert report['working']['id'] < report['close_dispatch']['id']
    assert report['settled']['at'] < report['close_dispatch']['requested']
    assert report['arrival'][0] == report['close'][0] == 'unknown'

