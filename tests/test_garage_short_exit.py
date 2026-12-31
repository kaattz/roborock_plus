"""T31 short undocking on the real ordinary-cabinet runtime, with virtual time."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import garage_pkg_loader  # noqa: F401 - register the headless package before importing it
import pytest
from _garage_pkg.garage_door import GarageControlError
from test_fixed_dock_status import charging_polls, dock, poll


def short_exit(monkeypatch, *, opened=True, point=(0, 0), charger=(0, 0), stable=True):
    rig = dock(monkeypatch, point=point, charger=charger)
    rt, robot = rig.runtime, rig.robot
    c = rt.coordinator
    rt.clock = rt.controller.clock = lambda: robot.now
    robot.opened = opened
    c._device = NS(product=NS(model='roborock.vacuum.a143'))
    c.properties_api.status = NS(current_map=0, state='charging', in_cleaning=0, in_returning=0)
    c.garage_status_sample['map_flag'] = 0
    rt.controller.refresh()
    assert rt.binding_matches()
    if stable:
        charging_polls(rig)
    rig.steps = iter(['manual_mode', 'idle', 'idle'])
    rig.samples = []

    async def start():
        rig.rc_started = robot.now
        robot.events.append('app_rc_start')
        return ['ok']

    async def sleep(delay):
        if 'app_rc_start' not in robot.events:
            await robot.advance(delay)
            return
        step = next(rig.steps, None)
        if callable(step):
            step(rig)
        elif step is None:
            await robot.advance(delay)
        else:
            observe(rig, step)
        assert robot.now - rig.rc_started < 200, 'short exit never timed out'

    c.async_send_garage_rc_start = start
    rt.controller.sleep = sleep
    return rig


def observe(rig, state, seconds=1, **changes):
    c = rig.runtime.coordinator
    rig.robot.state = c.properties_api.status.state = state
    for field in ('in_cleaning', 'in_returning'):
        if field in changes:
            setattr(c.properties_api.status, field, changes[field])
    if 'map_flag' in changes:
        c.properties_api.status.current_map = changes['map_flag']
    rig.samples.append(state)
    poll(rig, seconds, state=state, **changes)


async def request(rig, name='app_segment_clean'):
    async def clean():
        rig.robot.events.append(name)
        return 'accepted'

    return await rig.runtime.async_send(name, clean)


def test_open_no_dock_map_starts_original_clean_after_manual_then_two_idles(monkeypatch):
    rig = short_exit(monkeypatch)
    rig.runtime.coordinator.garage_dock_reference = None
    assert asyncio.run(request(rig)) == 'accepted'
    assert rig.samples == ['manual_mode', 'idle', 'idle']
    assert rig.robot.events == ['app_rc_start', 'app_segment_clean']
    assert not rig.calls


def floor_sample(state, flag, seconds=1):
    """One status response goes through both observers in the coordinator."""
    def sample(rig):
        observe(rig, state, seconds=seconds, map_flag=flag)
        rig.runtime.observe_live_status(state, flag)

    return sample


def test_short_exit_recovers_original_map_1504(monkeypatch):
    rig = short_exit(monkeypatch)
    rig.runtime.coordinator.update_interval = timedelta(seconds=1)
    # Relative to 15:04:45.391. Interpolate healthy 1 Hz polls between known edges.
    steps = [
        floor_sample('manual_mode', 0, 1.4),
        floor_sample('manual_mode', None, 1.174),
        *[floor_sample('manual_mode', None)] * 4,
        floor_sample('manual_mode', 0, 0.828),
        *['manual_mode'] * 23,
        floor_sample('idle', 0, 1.028),
        floor_sample('idle', 0),
    ]
    rig.steps = iter(steps)
    assert asyncio.run(request(rig)) == 'accepted'
    assert len(rig.samples) == len(steps)
    assert rig.robot.events == ['app_rc_start', 'app_segment_clean']


@pytest.mark.parametrize('loss', ['first_manual', 'first_idle', 'second_idle', 'push', 'after_pair'])
def test_original_map_needs_two_new_idles(monkeypatch, loss):
    rig = short_exit(monkeypatch)

    def push(r):
        r.runtime.observe_live_status('idle', None, from_push=True)
        r.runtime.observe_live_status('idle', 0, from_push=True)
        r.runtime.observe_status()  # Same cached response cannot restore permission.

    steps = [floor_sample('manual_mode', None if loss == 'first_manual' else 0)]
    if loss in ('second_idle', 'push', 'after_pair'):
        steps.append('idle')
    if loss == 'after_pair':
        def last(r):
            observe(r, 'idle')
            push(r)
        steps.append(last)
    elif loss == 'push':
        steps.append(push)
    elif loss in ('first_idle', 'second_idle'):
        steps.extend([floor_sample('idle', None)] * 2)
    steps.extend([floor_sample('idle', 0), floor_sample('idle', 0)])
    rig.steps = iter(steps)
    assert asyncio.run(request(rig)) == 'accepted'
    assert next(rig.steps, None) is None, 'clean sent before the second restored idle'
    assert rig.robot.events == ['app_rc_start', 'app_segment_clean']


def test_inflight_idle_before_map_loss_cannot_restore_it(monkeypatch):
    rig = short_exit(monkeypatch)

    def inflight(r):
        r.robot.now += 0.5
        r.runtime.observe_live_status('idle', None, from_push=True)
        old_request(r, 'idle')  # Began after the first idle but before the push.

    rig.steps = iter(['manual_mode', 'idle', inflight, 'idle', 'idle'])
    assert asyncio.run(request(rig)) == 'accepted'
    assert next(rig.steps, None) is None


@pytest.mark.parametrize('flag', [None, 0])
def test_idle_push_revokes_manual_reentry_even_across_map_loss(monkeypatch, flag):
    rig = short_exit(monkeypatch)

    def resume_manual(r):
        r.runtime.observe_live_status('idle', flag, from_push=True)
        floor_sample('manual_mode', None)(r)

    rig.steps = iter(['manual_mode', resume_manual, floor_sample('idle', 0), 'idle'])
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.samples == ['manual_mode', 'manual_mode']
    assert rig.robot.events == ['app_rc_start']


@pytest.mark.parametrize('flag', [None, 0])
def test_idle_only_push_after_missing_map_is_not_an_idle_poll(monkeypatch, flag):
    rig = short_exit(monkeypatch)

    def push_and_first_idle(r):
        r.runtime.observe_live_status('idle', flag, from_push=True)
        floor_sample('idle', 0)(r)

    rig.steps = iter([floor_sample('manual_mode', None), push_and_first_idle, 'idle'])
    assert asyncio.run(request(rig)) == 'accepted'
    assert rig.samples == ['manual_mode', 'idle', 'idle']


@pytest.mark.parametrize('fault', [
    'wrong_map', 'wrong_push', 'invalid', 'bool', 'negative', 'task', 'returning', 'failed',
    'contact', 'takeover', 'late', 'manual_again', 'sdk', 'frozen',
])
def test_missing_floor_never_masks_revocation(monkeypatch, fault):
    rig = short_exit(monkeypatch)
    rt = rig.runtime
    rt.coordinator.update_interval = timedelta(seconds=1)

    def interrupt(r):
        if fault == 'wrong_push':
            rt.observe_live_status('idle', 1, from_push=True)
        elif fault == 'task':
            observe(r, 'idle', map_flag=None, in_cleaning=1)
        elif fault == 'returning':
            observe(r, 'idle', map_flag=None, in_returning=None)
        elif fault == 'failed':
            rt.observe_status_failure()
        elif fault == 'contact':
            r.robot.opened = False
            rt.observe_status()
            r.robot.opened = True
        elif fault == 'takeover':
            rt.controller.cancel_return()
        elif fault == 'late':
            observe(r, 'idle', seconds=2.01, map_flag=None)
        elif fault == 'manual_again':
            floor_sample('manual_mode', 0)(r)
        elif fault == 'sdk':
            rt.coordinator.properties_api.status.current_map = 1
            poll(r, map_flag=None)
        elif fault == 'frozen':
            poll(r, map_flag=1)
        else:
            flag = {'wrong_map': 1, 'invalid': '0', 'bool': False, 'negative': -1}[fault]
            floor_sample('idle', flag)(r)
        # Recovery before the next guard tick cannot hide any of these failures.
        observe(r, 'idle', map_flag=0, in_cleaning=0, in_returning=0)

    rig.steps = iter(['manual_mode', floor_sample('idle', None), interrupt, 'idle'])
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert next(rig.steps) == 'idle'
    assert rig.robot.events == ['app_rc_start']


def test_missing_floor_has_original_deadline(monkeypatch):
    rig = short_exit(monkeypatch)
    timeout = rig.runtime.binding['controlled_exit_timeout_seconds']
    rig.steps = iter(['manual_mode'] + [floor_sample('idle', None)] * timeout)
    started = rig.robot.now
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.now - started == timeout
    assert rig.robot.events == ['app_rc_start']
    assert rig.runtime._last_issue and not rig.runtime.controller.task_in_progress


@pytest.mark.parametrize('opened', [True, False])
def test_missing_floor_before_rc_is_still_rejected(monkeypatch, opened):
    rig = short_exit(monkeypatch, opened=opened)
    observe(rig, 'charging', map_flag=None)
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert not rig.robot.events


def test_pending_map_selection_blocks_rc(monkeypatch):
    rig = short_exit(monkeypatch)
    rig.runtime.coordinator._map_selection = NS(target=0)
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert not rig.robot.events


def test_map_wait_cannot_extend_status_age_when_switching_to_cloud(monkeypatch):
    rig = short_exit(monkeypatch)
    rig.runtime.coordinator.update_interval = timedelta(seconds=1)

    def slow_poll(r):
        r.runtime.coordinator.update_interval = timedelta(seconds=60)
        observe(r, 'idle', seconds=2.1, map_flag=0)

    rig.steps = iter(['manual_mode', floor_sample('idle', None), slow_poll, 'idle'])
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert next(rig.steps) == 'idle'
    assert rig.robot.events == ['app_rc_start']


def test_final_idle_request_must_still_be_fresh_at_dispatch(monkeypatch):
    rig = short_exit(monkeypatch)
    rig.runtime.coordinator.update_interval = timedelta(seconds=1)

    def late_dispatch(r):
        r.robot.now += 1.5
        stamp = datetime.fromtimestamp(r.robot.now - 0.4, UTC)
        r.runtime.coordinator.garage_status_sample.update(
            request_started_at=stamp, sampled_at=datetime.fromtimestamp(r.robot.now, UTC))
        r.runtime.observe_status()
        r.robot.now += 1.7  # Response age 1.7s, request age 2.1s.

    rig.steps = iter(['manual_mode', 'idle', late_dispatch])
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.events == ['app_rc_start']


@pytest.mark.parametrize('detail', [
    'sample_expired', 'poll_gap', 'read_failed', 'task_flags', 'floor_mismatch', 'sdk_mismatch', 'overlap',
])
def test_short_exit_status_diagnostic(monkeypatch, caplog, detail):
    rig = short_exit(monkeypatch)
    rt = rig.runtime
    rt.coordinator.update_interval = timedelta(seconds=1)

    def break_poll(r):
        if detail == 'sample_expired':
            r.robot.now += 2.101
        elif detail == 'poll_gap':
            observe(r, 'manual_mode', seconds=2.101)
        elif detail == 'read_failed':
            rt.observe_status_failure()
            observe(r, 'manual_mode')
        elif detail == 'task_flags':
            observe(r, 'manual_mode', in_returning=None)
        elif detail == 'floor_mismatch':
            observe(r, 'manual_mode', map_flag=1)
        elif detail == 'sdk_mismatch':
            rt.coordinator.properties_api.status.in_cleaning = 1
            poll(r, 1)
        else:
            old_request(r, 'manual_mode')

    rig.steps = iter(['manual_mode', break_poll, 'idle', 'idle'])
    with pytest.raises(GarageControlError, match='dock_status_unverified'):
        asyncio.run(request(rig))
    assert rig.robot.events == ['app_rc_start']
    assert caplog.text.count('detail=' + detail) == 1
    assert 'limit=2.000s' in caplog.text
    if detail in ('sample_expired', 'poll_gap'):
        assert '2.101' in caplog.text


@pytest.mark.parametrize('name', ['app_start', 'app_segment_clean', 'app_zoned_clean', 'app_spot'])
def test_open_with_conflicting_position_does_not_move_door_or_send_goto(monkeypatch, name):
    rig = short_exit(monkeypatch, point=(4306, 0))
    assert asyncio.run(request(rig, name)) == 'accepted'
    assert rig.samples == ['manual_mode', 'idle', 'idle']
    assert rig.robot.events == ['app_rc_start', name]


def test_closed_requires_original_clearance_then_opens_only_once(monkeypatch):
    rig = short_exit(monkeypatch, opened=False)
    assert asyncio.run(request(rig)) == 'accepted'
    assert rig.robot.events == ['open_cover', 'app_rc_start', 'app_segment_clean']


@pytest.mark.parametrize('scene', ['shift', 'missing', 'outside', 'conflict'])
def test_fixed_start_uses_reviewed_parked_center(monkeypatch, scene):
    # Replay 13:54 relative to the reviewed parked centre (25669, 28169).
    # The real charger moved on the map from (25670,28350) to (25498,28386).
    from test_garage_post_pause_map import confirm_map

    point = (4306, 0) if scene == 'outside' else (25496 - 25669, 28206 - 28169)
    charger = (25498 - 25669, 28386 - 28169)
    rig = short_exit(monkeypatch, opened=False, point=point, charger=charger)
    rt = rig.runtime
    for binding in (rt.binding, rt.controller.binding, rt.entry.options['garage_bindings']['robot']):
        binding.update(door_type='swing_single', door_width_mm=600, door_leaf_width_mm=600,
                       door_hinge_side='left', parked_body_to_door_gap_mm=80,
                       safety_margin_mm=50, robot_diameter_mm=350)
    reviewed = rig.map_at((0, 0))
    reviewed.charger = NS(x=1, y=181)
    rt._zone_provider = lambda: NS(min_x=-3000, max_x=3000, min_y=-3000, max_y=3000)
    confirm_map(rig, rig.response_bytes, reviewed, (0, 0))
    rt._zone_provider = lambda: pytest.fail('a fixed opening must not use the old rectangle')
    if scene in ('missing', 'conflict'):
        rt.coordinator.garage_dock_reference = None
        if scene == 'conflict':
            rt.coordinator.garage_dock_conflict_at = rt.coordinator.garage_status_sample['sampled_at']
        rig.trait.raw_api_response = None
        rig.trait.map_data = None
    assert asyncio.run(request(rig)) == 'accepted'
    assert rig.robot.events == ['open_cover', 'app_rc_start', 'app_segment_clean']
    assert not rig.calls
    assert not rt.needs_exit_dock_map


@pytest.mark.parametrize('entry', ['standalone', 'routine', 'other_model'])
@pytest.mark.parametrize('scene', ['missing', 'outside', 'shift'])
def test_fixed_start_never_authorizes_other_entries(monkeypatch, entry, scene):
    rig = short_exit(monkeypatch, opened=False,
                     point=(4306, 0) if scene == 'outside' else (-172, 36), charger=(-172, 36))
    rt = rig.runtime
    if scene == 'missing':
        rt.coordinator.garage_dock_reference = None
    if entry == 'other_model':
        rt.coordinator._device.product.model = 'roborock.vacuum.other'
    with pytest.raises(GarageControlError):
        if entry == 'standalone':
            asyncio.run(rt.async_request_open())
        elif entry == 'routine':
            asyncio.run(rt.async_routine(lambda: pytest.fail('routine should not start')))
        else:
            asyncio.run(request(rig))
    assert not rig.robot.events


@pytest.mark.parametrize('fault', ['missing', 'tampered', 'floor', 'generation', 'clearance', 'door'])
def test_fixed_start_never_waives_physical_review(monkeypatch, fault):
    rig = short_exit(monkeypatch, opened=False)
    rt = rig.runtime
    if fault == 'missing':
        rig.record.clear()
    elif fault == 'tampered':
        rig.record['revision'] = '0' * 64
    elif fault == 'floor':
        rig.record['map_reference']['map_flag'] = 2
    elif fault == 'generation':
        rt.coordinator.properties_api.maps.current_map_info.add_time = 100
    elif fault == 'clearance':
        for binding in (rt.binding, rt.controller.binding, rt.entry.options['garage_bindings']['robot']):
            binding.update(parked_body_to_door_gap_mm=50, safety_margin_mm=50)
    elif fault == 'door':
        rt.entry.options['garage_bindings']['robot']['cover_entity_id'] = 'cover.other'
    with pytest.raises(GarageControlError) as error:
        asyncio.run(request(rig))
    if fault == 'clearance':
        assert error.value.reason == 'dock_inside_sweep'
    assert not rig.robot.events


@pytest.mark.parametrize('fault', ['first_poll', 'charge_lost', 'stale', 'task', 'floor', 'cover'])
def test_open_alone_never_authorizes_short_exit(monkeypatch, fault):
    rig = short_exit(monkeypatch, stable=fault != 'first_poll')
    rt = rig.runtime
    if fault == 'charge_lost':
        rt.observe_live_status('charger_disconnected', 0, from_push=True)
    elif fault == 'stale':
        rig.robot.now += 10
    elif fault == 'task':
        observe(rig, 'charging', in_cleaning=1)
    elif fault == 'floor':
        rt.coordinator.properties_api.status.current_map = 1
    elif fault == 'cover':
        rig.robot.door_broken = True
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert not rig.robot.events


def old_request(rig, state):
    """A new response to a poll begun before the preceding observation."""
    robot, rt = rig.robot, rig.runtime
    stamp = datetime.fromtimestamp(robot.now - 0.1, UTC)
    robot.now += 1
    robot.state = rt.coordinator.properties_api.status.state = state
    rt.coordinator.garage_status_sample.update(
        state=state, request_started_at=stamp, sampled_at=datetime.fromtimestamp(robot.now, UTC))
    rt.observe_status()


@pytest.mark.parametrize('steps', [
    [],
    ['manual_mode'],
    ['idle', 'idle'],
    ['manual_mode', 'idle'],
    ['manual_mode', 'idle', lambda r: observe(r, 'idle', 0.9)],
    ['manual_mode', 'idle', lambda r: old_request(r, 'idle')],
    [lambda r: old_request(r, 'manual_mode'), 'idle', 'idle'],
    ['manual_mode', 'idle', lambda r: observe(r, 'idle', in_cleaning=None)],
    ['manual_mode', 'idle', lambda r: observe(r, 'idle', in_returning=1)],
    ['manual_mode', 'idle', lambda r: observe(r, 'idle', in_cleaning=1)],
    ['manual_mode', 'idle', lambda r: observe(r, 'idle', map_flag=1)],
    ['manual_mode', 'idle', 'charging', 'idle', 'idle'],
    ['manual_mode', 'idle', 'unavailable', 'idle', 'idle'],
], ids=['lost_status', 'manual_stale', 'no_manual', 'cached_idle', 'too_short', 'overlap',
        'pre_dispatch', 'incomplete', 'returning', 'cleaning', 'wrong_floor', 'redocked', 'lost'])
def test_incomplete_or_interrupted_evidence_never_dispatches_clean(monkeypatch, steps):
    rig = short_exit(monkeypatch)
    # Leave room for a request begun after the dock poll but before dispatch.
    rig.robot.now += 0.25
    rig.steps = iter(steps)
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.events == ['app_rc_start']
    assert not rig.runtime.controller.task_in_progress
    assert rig.runtime._last_issue


@pytest.mark.parametrize('fault', ['door', 'takeover', 'floor', 'device'])
def test_lost_permission_after_first_idle_blocks_clean(monkeypatch, fault):
    rig = short_exit(monkeypatch)

    def change(rig):
        rt = rig.runtime
        if fault == 'door':
            rig.robot.opened = False
        elif fault == 'takeover':
            rt.controller.cancel_return()
        elif fault == 'floor':
            rt.coordinator.properties_api.status.current_map = 1
        else:
            rt.coordinator.duid = 'other'
        observe(rig, 'idle')

    rig.steps = iter(['manual_mode', 'idle', change])
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.events == ['app_rc_start']


@pytest.mark.parametrize('reply', [None, ['error'], TimeoutError()])
def test_rc_failure_is_terminal_even_if_manual_and_idle_follow(monkeypatch, reply):
    rig = short_exit(monkeypatch)

    async def failed():
        rig.robot.events.append('app_rc_start')
        if isinstance(reply, Exception):
            raise reply
        return reply

    rig.runtime.coordinator.async_send_garage_rc_start = failed
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.events == ['app_rc_start']
    assert rig.runtime._last_issue and not rig.runtime.controller.task_in_progress


def test_short_exit_does_not_grant_departure_close(monkeypatch):
    rig = short_exit(monkeypatch)
    rt = rig.runtime

    async def run():
        await request(rig)
        assert rt.controller.task_in_progress
        for _ in range(20):
            observe(rig, 'segment_cleaning', in_cleaning=1)
            assert not await rt._sequence_step(False)

    asyncio.run(run())
    assert rig.robot.events == ['app_rc_start', 'app_segment_clean']


def test_retry_after_incomplete_idle_cannot_bypass_short_exit(monkeypatch):
    rig = short_exit(monkeypatch)
    rig.steps = iter(['manual_mode', 'idle'])

    async def run():
        with pytest.raises(GarageControlError):
            await request(rig)
        observe(rig, 'idle')
        observe(rig, 'idle')
        with pytest.raises(GarageControlError):
            await request(rig)

    asyncio.run(run())
    assert rig.robot.events == ['app_rc_start']


def test_other_model_keeps_ordinary_goto_map_requirement(monkeypatch):
    rig = short_exit(monkeypatch)
    c = rig.runtime.coordinator
    c._device.product.model = 'roborock.vacuum.other'
    c.garage_dock_reference = None
    with pytest.raises(GarageControlError, match='dock_map_unavailable'):
        asyncio.run(request(rig))
    assert not rig.robot.events


def test_fresh_manual_polls_cannot_extend_exit_deadline(monkeypatch):
    rig = short_exit(monkeypatch)
    timeout = rig.runtime.binding['controlled_exit_timeout_seconds']
    rig.steps = iter(['manual_mode'] * (timeout + 1) + ['idle', 'idle'])
    started = rig.robot.now
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.now - started == timeout
    assert rig.robot.events == ['app_rc_start']


@pytest.mark.parametrize('fault', ['contact', 'push', 'sdk'])
def test_last_idle_cannot_erase_a_revocation(monkeypatch, fault):
    rig = short_exit(monkeypatch)

    def last_poll(rig):
        rt = rig.runtime
        if fault == 'contact':
            rig.robot.opened = False
            rt.observe_status()
            rig.robot.opened = True
        elif fault == 'push':
            rt.observe_live_status('returning_home', 0, from_push=True)
        observe(rig, 'idle')
        if fault == 'sdk':
            rt.coordinator.properties_api.status.in_cleaning = 1

    rig.steps = iter(['manual_mode', 'idle', last_poll])
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.events == ['app_rc_start']


@pytest.mark.parametrize('fault', ['frozen_floor', 'sdk'])
def test_intermediate_bad_poll_before_next_sleep_is_latched(monkeypatch, fault):
    rig = short_exit(monkeypatch)

    def burst(rig):
        status = rig.runtime.coordinator.properties_api.status
        if fault == 'frozen_floor':
            poll(rig, 0.2, map_flag=1)
        else:
            status.in_returning = 1
            poll(rig, 0.2)
            status.in_returning = 0
        observe(rig, 'idle', map_flag=0)

    rig.steps = iter(['manual_mode', 'idle', burst])
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.events == ['app_rc_start']


def test_stop_during_rc_suppresses_the_original_clean(monkeypatch):
    rig = short_exit(monkeypatch)
    rt = rig.runtime

    async def stop(delay):
        await rt.async_send('app_stop', lambda: rig.robot.send('app_stop'))
        observe(rig, 'manual_mode')

    rt.controller.sleep = stop
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert rig.robot.events == ['app_rc_start', 'robot:app_stop']
    assert rt.controller.phase == 'outside'
    assert not rt.controller.task_in_progress


def test_map_loss_after_open_does_not_block_short_exit(monkeypatch):
    rig = short_exit(monkeypatch, opened=False)
    move = rig.runtime.controller.move_door

    async def drop_map(*args, **kwargs):
        await move(*args, **kwargs)
        rig.runtime.coordinator.garage_dock_reference = None

    rig.runtime.controller.move_door = drop_map
    assert asyncio.run(request(rig)) == 'accepted'
    assert rig.robot.events == ['open_cover', 'app_rc_start', 'app_segment_clean']


def test_unavailable_contact_never_opens(monkeypatch):
    rig = short_exit(monkeypatch, opened=False)
    states = rig.runtime.hass.states
    get = states.get
    states.get = lambda entity: (NS(state='unavailable', attributes={})
                                 if entity == 'binary_sensor.open' else get(entity))
    with pytest.raises(GarageControlError):
        asyncio.run(request(rig))
    assert not rig.robot.events


def test_raw_rc_command_stays_private(monkeypatch):
    rig = short_exit(monkeypatch)
    with pytest.raises(GarageControlError, match='unsupported_guarded_command'):
        asyncio.run(request(rig, 'app_rc_start'))
    assert not rig.robot.events


@pytest.mark.parametrize('lost', ['poll', 'contact', 'cover'])
def test_fast_recovery_cannot_hide_missing_evidence(monkeypatch, lost):
    rig = short_exit(monkeypatch)
    rt = rig.runtime

    def recovered(rig):
        if lost == 'poll':
            rt.observe_status_failure()
        else:
            entity = rt.binding['open_contact' if lost == 'contact' else 'cover_entity_id']
            rt._watch_short_exit_door(NS(data={
                'entity_id': entity, 'old_state': rt.hass.states.get(entity),
                'new_state': NS(state='unavailable' if lost == 'contact' else 'closing', attributes={}),
            }))
        observe(rig, 'idle')

    rig.steps = iter(['manual_mode', 'idle', recovered])
    started = rig.robot.now
    with pytest.raises(GarageControlError) as error:
        asyncio.run(request(rig))
    # A later timeout is not an acceptable substitute for immediate revocation.
    assert error.value.reason == ('dock_status_unverified' if lost == 'poll' else 'open_not_confirmed')
    assert rig.robot.now - started == 3
    assert rig.robot.events == ['app_rc_start']


@pytest.mark.parametrize(('charger', 'reason'), [
    ((0, 0), 'dock_clearance_unverified'),
    ((51, 0), 'geometry_confirmation_changed'),
])
def test_short_exit_never_waives_final_dock_position_limit(monkeypatch, charger, reason):
    rig = short_exit(monkeypatch, point=(51, 0), charger=charger, stable=False)
    rt = rig.runtime
    rt.controller.task_in_progress = True

    async def finish():
        charging_polls(rig, 29)
        assert not await rt._sequence_step(False)
        assert not rig.robot.events
        poll(rig)
        assert await rt._sequence_step(False)

    asyncio.run(finish())
    assert not rig.robot.events
    assert rt.controller.phase == 'blocked'
    assert rt.controller.last_error == reason


@pytest.mark.parametrize('opened', [False, True])
@pytest.mark.parametrize('failure', ['missing', 'conflict'])
def test_short_exit_idle_after_carried_home(monkeypatch, failure, opened):
    rig = short_exit(monkeypatch, opened=False, stable=False)
    rt, robot = rig.runtime, rig.robot
    c = rt.coordinator
    events = []
    rt.hass.bus.async_fire = lambda name, data: events.append((name, data))
    c.garage_dock_reference = None
    assert rt._uses_short_exit
    for cycle in range(2):
        if cycle:
            # A reconnect breaks both the contact feedback and the status window.
            robot.door_broken = True
            poll(rig, seconds=180)
            assert not rt.controller.closed_confirmed() and not rt.needs_idle_dock_map
            robot.door_broken = False
        if failure == 'conflict':
            c.garage_dock_conflict_at = c.garage_status_sample['sampled_at']
        for _ in range(635):
            poll(rig)
            assert not rt.needs_idle_dock_map
            assert rt._dock_issue is rt.controller.last_error is None
            assert not rt.diagnostic_snapshot['binary']['garage_problem']
        assert rt._dock_settled(rt.controller.robot, minimum_seconds=30)
        assert rt._dock_recheck_started is None
        assert not events and not robot.events

    robot.opened = opened
    poll(rig)
    assert asyncio.run(request(rig)) == 'accepted'
    assert robot.events == ([] if opened else ['open_cover']) + ['app_rc_start', 'app_segment_clean']
    assert rt.controller.last_error is None and not events


@pytest.mark.parametrize('fault', ['revision', 'floor', 'missing', 'v2', 'unloaded', 'binding'])
def test_short_exit_idle_never_authorizes_invalid_calibration(monkeypatch, fault):
    from _garage_pkg.door_sweep_store import STORAGE_KEY

    rig = short_exit(monkeypatch, opened=False, stable=False)
    rt = rig.runtime
    rt.coordinator.garage_dock_reference = None
    if fault == 'revision':
        rig.record['revision'] = '0' * 64
    elif fault == 'floor':
        rig.record['map_reference']['map_flag'] = 2
    elif fault == 'missing':
        rig.record.clear()
    elif fault == 'v2':
        rig.record['passage_reference_version'] = 2
    elif fault == 'unloaded':
        rt.hass.data.pop(STORAGE_KEY)
    else:
        rt.entry.options['garage_bindings']['robot']['cover_entity_id'] = 'cover.other'
    charging_polls(rig, 31)
    assert not rt.needs_idle_dock_map and rt.controller.last_error is None
    with pytest.raises(GarageControlError) as error:
        asyncio.run(request(rig))
    assert error.value.reason not in ('dock_position_conflict', 'dock_map_unavailable')
    assert not rig.robot.events and not rig.calls


def test_short_exit_reload_with_stale_dock_position(monkeypatch):
    rig = short_exit(monkeypatch, opened=False)
    previous = rig.runtime
    c = previous.coordinator
    c.garage_dock_reference = None
    events = []
    previous.hass.bus.async_fire = lambda name, data: events.append((name, data))
    for _ in range(2):
        previous.shutdown()
        rt = type(previous)(previous.hass, c, previous.binding, clock=previous.clock, utc=previous.utc)
        rig.runtime = c.garage_runtime = rt
        poll(rig)
        c.garage_dock_conflict_at = c.garage_status_sample['sampled_at']
        charging_polls(rig, 635)
        assert rt.controller.closed_confirmed() and rt._dock_settled(rt.controller.robot)
        assert rt._dock_issue is rt.controller.last_error is None
        assert not events and not rt.diagnostic_snapshot['binary']['garage_problem']
        previous = rt


def test_short_exit_final_close_still_waits_for_map(monkeypatch):
    rig = short_exit(monkeypatch, opened=True)
    rt = rig.runtime
    rt.controller.task_in_progress = True
    rt.coordinator.garage_dock_reference = None
    poll(rig)
    assert rt.needs_final_dock_map and not rt.needs_idle_dock_map
    assert not asyncio.run(rt._sequence_step(False))
    assert not rig.robot.events
    charging_polls(rig, rt.binding['operation_timeout_seconds'])
    assert asyncio.run(rt._sequence_step(False))
    assert rt.controller.last_error == 'dock_clearance_unverified'
    assert not rig.robot.events and not rig.calls
