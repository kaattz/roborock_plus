"""Endpoint-only and instrumented door replays share the physical clearance checks."""
import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS

from garage_verified import allow_close
import pytest

from test_garage_departure_map import ZONE, DepartureRig
from _garage_pkg.garage_door import GarageControlError


@pytest.mark.parametrize('missing', ['stop', 'contact'])
def test_feature_bit_alone_never_allows_departure_close(missing):
    rig = DepartureRig(supports_stop=missing != 'stop')
    rig.runtime.controller.close_protection = None
    if missing == 'contact':
        rig.runtime.controller.binding['close_source'] = 'timed'

    async def replay():
        await rig.tick()
        rig.publish_sample(dt_seconds=15)
        await rig.tick()

    asyncio.run(replay())
    assert rig.events == []
    assert rig.issues[-1]['reason'] == 'close_protection_unverified'


@pytest.mark.parametrize('scenario', [
    'normal', 'near', 'stale', 'return', 'approach', 'external', 'already_closed',
    'no_movement', 'lost_feedback', 'lost_stop', 'timeout', 'unknown_motion', 'no_motion_sensor',
])
def test_endpoint_only_departure(scenario):
    rig = DepartureRig()
    c = rig.runtime.controller
    c.close_protection = None
    if scenario == 'near':
        rig.y = ZONE.min_y - 1499
        rig.publish_sample()
    if scenario == 'lost_feedback':
        original = rig.hass.states.get
        rig.hass.states.get = lambda key: (
            None if rig.close_ticks and key == 'binary_sensor.closed' else original(key))
    if scenario in ('unknown_motion', 'no_motion_sensor'):
        # A cover may keep reporting its last endpoint during travel.
        original = rig.hass.states.get
        def endpoint_state(key):
            state = original(key)
            if state is not None and state.state == 'closing':
                state.state = 'open'
            return state
        rig.hass.states.get = endpoint_state

    def change(tick):
        if scenario in ('normal', 'no_motion_sensor'):
            rig.closing = tick < 2
        elif scenario in ('return', 'already_closed', 'no_movement'):
            rig.state = 'returning_home'
            rig.publish_sample()
            if scenario != 'return':
                rig.closing = False
                rig.opened = scenario == 'no_movement'
        elif scenario in ('approach', 'unknown_motion'):
            rig.y = ZONE.min_y - 799
            rig.publish_sample()
        elif scenario == 'external':
            rig.runtime._service_event(NS(data={'domain': 'cover', 'service': 'stop_cover',
                'service_data': {'entity_id': 'cover.garage'}}, context=NS(id='household')))
        elif scenario == 'lost_stop':
            rig.supports_stop = False

    rig.on_close_tick = change

    async def replay():
        await rig.tick()
        rig.publish_sample(dt_seconds=10)
        await rig.tick()
        assert not rig.events
        rig.publish_sample(dt_seconds=5, new_map=scenario != 'stale')
        await rig.tick()

    asyncio.run(replay())
    if scenario in ('near', 'stale'):
        assert not rig.events
    elif scenario in ('normal', 'no_motion_sensor'):
        assert rig.events == ['cover:close_cover']
        assert rig.close_ticks == 2 and c.phase == 'closed_outside'
    else:
        assert rig.events and rig.events[0] == 'cover:close_cover'
        assert rig.events.count('cover:stop_cover') == int(scenario in ('return', 'approach', 'timeout'))
        assert rig.events.count('robot:app_pause') == 1
        assert c.held_at_door and c.close_interrupted
        assert c.last_error == ('pause_not_confirmed' if scenario == 'external' else 'close_stop_unverified')
        assert rig.issues[-1]['active'] and rig.issues[-1]['reason'] == c.last_error
        assert not any('resume' in event or 'open_cover' in event for event in rig.events)


@pytest.mark.parametrize('early_closed', [True, False])
def test_dec29_close_lost_map_and_late_pause(early_closed, caplog):
    """Replay the endpoint echo and compare with a cover still reporting travel."""
    t = json.loads((Path(__file__).parent / 'fixtures' / 'garage_close_20261229.json').read_text('utf-8'))
    rig = DepartureRig()
    c = rig.runtime.controller
    c.close_protection = None
    c.binding['operation_timeout_seconds'] = 90
    rig.state = 'segment_cleaning'
    rig.mono = rig.now = t['close_request'] - 15
    rig.publish_sample()
    lookup = rig.hass.states.get

    def observed(key):
        value = lookup(key)
        if key == 'cover.garage' and rig.closing and early_closed and rig.mono >= t['cover_closed']:
            value.state = 'closed'
            value.attributes['current_position'] = 0
        if key == 'binary_sensor.open' and rig.mono < t['left_open']:
            value.state = 'off'
        return value

    async def advance(delay):
        end = rig.mono + delay
        if rig.mono < t['expired'] <= end:
            end = t['expired']
        rig.mono = end
        rig.now = rig.mono
        if rig.mono >= t['paused']:
            rig.state = 'paused'
        rig.publish_sample(new_map=rig.mono < t['expired'])
        if rig.mono >= t['expired']:
            rig.coordinator.garage_position_sample = None
            rig.coordinator.last_map_position_update = None

    async def send(command):
        rig.events.append('robot:' + command)
        await advance(t['pause_ack_check'] - rig.mono)

    rig.hass.states.get = observed
    rig.coordinator.properties_api.command.send = send
    rig.coordinator.async_refresh = lambda: advance(0)
    c.sleep = advance
    rig.close_confirms = False

    async def replay():
        await rig.tick()
        await advance(15)
        await rig.tick()
        assert t['paused'] <= rig.mono < t['expired'] + c.PAUSE_CONFIRM_TIMEOUT_SECONDS
        assert not c.closed_confirmed()
        rig.closing = False
        await advance(t['fully_closed'] - rig.mono)
        c.refresh()
        assert c.closed_confirmed()

    asyncio.run(replay())
    assert 'cause=close_aborted_position_lost stop_verified=False pause_safe=True' in caplog.text
    expected = ['cover:close_cover'] + ([] if early_closed else ['cover:stop_cover'])
    assert rig.events == [*expected, 'robot:app_pause']
    assert c.held_at_door and c.close_interrupted and c.last_error == 'close_stop_unverified'
    assert rig.issues[-1]['active']


@pytest.mark.parametrize('case', ['immediate', 'timeout', 'old_request', 'stale', 'late', 'epoch', 'failed'])
def test_protective_pause_requires_fresh_response_in_same_window(case, caplog):
    rig = DepartureRig()
    c = rig.runtime.controller
    c.close_protection = None
    c.hold_at_door('close_aborted_position_lost')
    start = rig.mono

    async def pause():
        rig.events.append('pause')
        if case == 'failed':
            raise TimeoutError
        if case == 'epoch':
            c.cancel_return()
        if case != 'timeout':
            rig.state = 'paused'
        rig.publish_sample(dt_seconds=5.01 if case == 'late' else .08)
        if case == 'old_request':
            rig.coordinator.garage_status_sample['request_started_at'] -= timedelta(seconds=1)
        if case == 'stale':
            rig.coordinator.last_update_success = False

    asyncio.run(c._protect_close(None, pause, c.last_error, c._command_epoch))
    assert rig.events == ['pause']
    assert c.held_at_door
    assert f'pause_safe={case == "immediate"}' in caplog.text
    assert c.last_error == ('close_stop_unverified' if case == 'immediate' else 'pause_not_confirmed')
    if case == 'timeout':
        assert rig.mono - start == pytest.approx(c.PAUSE_CONFIRM_TIMEOUT_SECONDS)


def test_cancel_while_waiting_for_protective_pause_keeps_interlock(caplog):
    rig = DepartureRig(close_confirms=False)
    c = rig.runtime.controller
    c.close_protection = None

    async def replay():
        waiting, release = asyncio.Event(), asyncio.Event()

        async def acknowledge(command):
            rig.events.append('robot:' + command)

        async def advance(delay):
            if 'robot:app_pause' in rig.events:
                waiting.set()
                await release.wait()
                rig.state = 'paused'
            rig.publish_sample(dt_seconds=delay, new_map=False)
            rig.coordinator.garage_position_sample = None

        rig.coordinator.properties_api.command.send = acknowledge
        c.sleep = advance
        await rig.tick()
        rig.publish_sample(dt_seconds=15)
        task = asyncio.create_task(rig.tick())
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        assert c._closing and c.held_at_door and not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(replay())
    assert rig.events == ['cover:close_cover', 'cover:stop_cover', 'robot:app_pause']
    assert 'stop_verified=False pause_safe=True' in caplog.text
    assert c.held_at_door and c.close_interrupted and not c._closing


def test_untrusted_idle_cannot_close_explicitly():
    rig = DepartureRig()
    rig.state = 'idle'
    rig.trusted = False
    rig.publish_sample(dt_seconds=10800, new_map=False)
    with pytest.raises(GarageControlError, match='position_unverifiable'):
        asyncio.run(rig.runtime.async_request_close())
    assert rig.events == []


def test_docked_without_verified_parked_clearance_cannot_open():
    rig = DepartureRig()
    rig.state = 'charging'
    rig.opened = False
    rig.publish_sample()
    with pytest.raises(GarageControlError, match='dock_clearance_unverified'):
        asyncio.run(rig.runtime.controller.open_door())
    assert rig.events == []


@pytest.mark.parametrize('gap', [15, 15.001, 30, 60])
def test_endpoint_window_does_not_bridge_missing_observations(gap):
    rig = DepartureRig()
    rig.runtime.controller.close_protection = None

    async def replay():
        await rig.tick()
        rig.publish_sample(dt_seconds=gap)
        await rig.tick()

    asyncio.run(replay())
    assert rig.events == (['cover:close_cover'] if gap == 15 else [])


@pytest.mark.parametrize('gap,expected', [(10, True), (10.001, False), (12, False), (54, False)])
def test_sampling_gap_includes_the_rpc(gap, expected):
    rig = DepartureRig()
    allow_close(rig.runtime.controller, age=10)

    async def replay():
        await rig.tick()
        rig.publish_sample(dt_seconds=gap)
        await rig.tick()
        rig.publish_sample(dt_seconds=5)
        await rig.tick()

    asyncio.run(replay())
    assert rig.events == (['cover:close_cover'] if expected else [])


@pytest.mark.parametrize('change', ['same_content', 'early_request', 'late_response', 'wrong_device',
                                   'wrong_floor', 'stale_status', 'unbounded', 'no_motion_proof'])
def test_status_or_elapsed_time_never_substitutes_for_a_position(change):
    rig = DepartureRig()

    async def replay():
        await rig.tick()
        old = rig.coordinator.garage_position_sample
        rig.publish_sample(dt_seconds=15)
        frame = rig.coordinator.garage_position_sample
        changes = {
            'same_content': {'content_id': old.content_id},
            'early_request': {'requested_at': frame.requested_at - timedelta(milliseconds=1)},
            'late_response': {'requested_at': frame.requested_at - timedelta(seconds=54)},
            'wrong_device': {'duid': 'other'},
            'wrong_floor': {'map_flag': 2},
        }
        rig.coordinator.garage_position_sample = replace(frame, **changes.get(change, {}))
        if change == 'stale_status':
            rig.coordinator.garage_status_sample['request_started_at'] -= timedelta(seconds=21)
        if change == 'unbounded':
            allow_close(rig.runtime.controller, age=-1)
        if change == 'no_motion_proof':
            allow_close(rig.runtime.controller, moving=lambda: None)
        await rig.tick()

    asyncio.run(replay())
    assert not rig.events


@pytest.mark.parametrize('instrumented', [True, False])
@pytest.mark.parametrize('scenario', ['success', 'cancel', 'timeout', 'old', 'task_started'])
def test_idle_only_uses_post_request_frames(scenario, instrumented):
    rig = DepartureRig()
    rig.state = 'idle'
    rig.publish_sample()
    c = rig.runtime.controller
    if not instrumented:
        c.close_protection = None
    c.task_in_progress = False
    c.binding['operation_timeout_seconds'] = 18
    ticks = 0

    async def advance(delay):
        nonlocal ticks
        ticks += 1
        if scenario == 'cancel' and ticks == 2:
            c.cancel_return()
        if scenario == 'task_started' and ticks == 2:
            rig.state = 'cleaning'
        rig.publish_sample(dt_seconds=1, new_map=scenario != 'old' and
                           (scenario != 'timeout' or ticks == 1))

    c.sleep = advance
    if scenario == 'success':
        asyncio.run(rig.runtime.async_request_close())
        assert rig.events == ['cover:close_cover']
        assert ticks == 16
        assert c.phase == 'idle'
    else:
        with pytest.raises(GarageControlError):
            asyncio.run(rig.runtime.async_request_close())
        assert not rig.events and ticks <= 18


def setup_dock(rig, *, offset=0, hit=False):
    rig.state = 'charging'
    rig.y = 28439 + offset
    rig.publish_sample()
    rig.runtime.dock_bounds = lambda: (10, 40)
    def hits(x, y, uncertainty_mm):
        assert (x, y, uncertainty_mm) == (25696, 28439, 40)
        return hit
    rig.runtime._motion_geometry = lambda: (
        {'parked_position': {'x': 25696, 'y': 28439}}, NS(hits=hits))


@pytest.mark.parametrize('offset', [0, 40, 41, 4306, 4928])
def test_dock_center_requires_raw_agreement_and_uncertainty(offset):
    rig = DepartureRig()
    setup_dock(rig, offset=offset)
    asyncio.run(rig.tick())
    assert rig.events == (['cover:close_cover'] if offset <= 40 else [])
    if offset > 40:
        assert rig.issues[-1]['reason'] == 'dock_clearance_unverified'


@pytest.mark.parametrize('scenario', ['hit', 'mid_clean', 'stale', 'no_brake', 'lost_dock'])
def test_final_close_rechecks_actual_dock_and_task(scenario):
    rig = DepartureRig()
    setup_dock(rig, hit=scenario == 'hit')
    if scenario == 'mid_clean':
        rig.coordinator.garage_status_sample['in_cleaning'] = 1
    if scenario == 'stale':
        rig.publish_sample(dt_seconds=11, new_map=False)
    if scenario == 'no_brake':
        rig.runtime.controller.close_protection = None
        rig.supports_stop = False
    if scenario == 'lost_dock':
        def leave(_):
            rig.state = 'cleaning'
            rig.publish_sample()
        rig.on_close_tick = leave
    asyncio.run(rig.tick())
    if scenario == 'lost_dock':
        assert rig.events == ['cover:close_cover', 'cover:stop_cover', 'robot:app_pause']
        assert rig.runtime.controller.held_at_door
    else:
        assert rig.events == []
        if scenario != 'mid_clean':
            assert rig.issues[-1]['active']


@pytest.mark.parametrize('offset', [0, 41])
def test_endpoint_only_close_keeps_dock_error_gate(offset):
    rig = DepartureRig()
    setup_dock(rig, offset=offset)
    rig.runtime.controller.close_protection = None
    asyncio.run(rig.tick())
    assert rig.events == ([] if offset else ['cover:close_cover'])
    if offset:
        assert rig.issues[-1]['reason'] == 'dock_clearance_unverified'


@pytest.mark.parametrize('scenario', ['lost', 'unknown_motion', 'failed_brake', 'failed_pause',
                                      'external', 'exact_800', 'disconnected', 'timeout_35'])
def test_close_protection_rechecks_without_a_second_stop(scenario):
    rig = DepartureRig()
    c = rig.runtime.controller
    c.binding['operation_timeout_seconds'] = 40
    async def ignore():
        return None

    def change(n):
        if scenario == 'exact_800':
            rig.y = ZONE.min_y - 801
            rig.publish_sample()
            if n == 2:
                rig.closing = False
        elif scenario == 'timeout_35':
            rig.publish_sample(dt_seconds=35, new_map=False)
        elif scenario == 'external':
            for _ in range(2):
                rig.runtime._service_event(NS(data={'domain': 'cover', 'service': 'open_cover',
                    'service_data': {'entity_id': 'cover.garage'}}, context=NS(id='household')))
        elif scenario == 'disconnected':
            rig.coordinator.last_update_success = False
        else:
            rig.coordinator.garage_position_sample = None

    if scenario == 'unknown_motion':
        allow_close(c, moving=lambda: None if rig.close_ticks else rig.closing)
    if scenario == 'failed_brake':
        allow_close(c, moving=lambda: rig.closing, held=lambda: False)
    if scenario == 'failed_pause':
        rig.runtime._pause_robot = ignore
    rig.on_close_tick = change

    async def replay():
        await rig.tick()
        rig.publish_sample(dt_seconds=15)
        await rig.tick()

    asyncio.run(replay())
    if scenario == 'exact_800':
        assert rig.events == ['cover:close_cover']
        assert c.phase == 'closed_outside'
        return
    assert c.held_at_door
    assert rig.events.count('cover:stop_cover') == (0 if scenario == 'unknown_motion' else 1)
    assert not any('resume' in e or 'open_cover' in e for e in rig.events)
    if scenario in ('unknown_motion', 'failed_brake'):
        assert c.last_error == 'close_stop_unverified'
    if scenario == 'failed_pause':
        assert c.last_error == 'pause_not_confirmed'


def test_aged_or_invalid_storage_cannot_become_rectangle(monkeypatch):
    from _garage_pkg import door_sweep_store
    rig = DepartureRig()
    del rig.runtime._motion_geometry
    rig.runtime._passage_bindings = lambda: ()
    def unreadable(_):
        raise ValueError('invalid_geometry_confirmation_store')
    for read in (unreadable, lambda _: None, lambda _: {}):
        monkeypatch.setattr(door_sweep_store, 'get_door_sweep_store', lambda hass: NS(for_motion=read))
        assert rig.runtime.departure_distance_mm() is None


def test_coordinate_trust_does_not_require_a_red_box():
    rig = DepartureRig()
    rig.runtime._zone_provider = lambda: None
    observation = rig.runtime.robot_observation()
    assert observation.position_trusted
    assert observation.outside_danger_zone is None


def test_pending_clean_owns_the_dock_even_before_first_movement():
    rig = DepartureRig()
    setup_dock(rig)

    async def replay():
        rig.runtime._sequence_task = asyncio.current_task()
        with pytest.raises(GarageControlError, match='garage_task_active'):
            await rig.runtime.async_request_close()

    asyncio.run(replay())
    assert not rig.events


def test_dock_requires_stricter_brake_age():
    rig = DepartureRig()
    setup_dock(rig)
    allow_close(rig.runtime.controller, age=2)
    rig.publish_sample(dt_seconds=3, new_map=False)
    asyncio.run(rig.tick())
    assert not rig.events


def test_external_close_revokes_inflight_departure():
    rig = DepartureRig()
    c = rig.runtime.controller
    c.phase = 'controlled_exit'
    epoch = c._command_epoch
    rig.runtime._service_event(NS(data={'domain': 'cover', 'service': 'close_cover',
        'service_data': {'entity_id': 'cover.garage'}}, context=NS(id='external')))
    assert c._command_epoch != epoch


def test_double_cancel_does_not_release_lock_or_retry_brake():
    rig = DepartureRig(close_confirms=False)
    c = rig.runtime.controller
    setup_dock(rig)
    c.task_in_progress = False

    async def replay():
        moving, braking, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def wait_motion(delay):
            moving.set()
            await asyncio.Event().wait()
        async def brake():
            braking.set()
            await release.wait()
            await rig.runtime.stop_door()
        c.sleep, c.stop_door = wait_motion, brake
        task = asyncio.create_task(rig.runtime.async_request_close())
        await asyncio.wait_for(moving.wait(), 1)
        task.cancel()
        await asyncio.wait_for(braking.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        try:
            assert c._closing and rig.runtime._passage_lock.locked()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(replay())
    assert rig.events == ['cover:close_cover', 'cover:stop_cover']
    assert c.held_at_door and rig.issues[-1]['active']


def test_startup_preloads_both_stores_before_any_zones_visit(monkeypatch):
    from _garage_pkg import door_sweep_store, safe_zone_store, garage_runtime
    from test_door_sweep_store import MemoryStorage
    disk = MemoryStorage()
    disk.value = {'format': 2, 'committed': {'robot': {'revision': 'loaded'}}}
    monkeypatch.setattr(door_sweep_store, 'Store', lambda *_: disk)
    zones = MemoryStorage()
    monkeypatch.setattr(safe_zone_store, 'get_safe_zone_store', lambda hass: zones)
    hass = NS(data={}, config_entries=NS(async_entries=lambda _: []))
    store = door_sweep_store.get_door_sweep_store(hass)
    with pytest.raises(ValueError, match='unloaded'):
        store.for_motion('robot')
    asyncio.run(garage_runtime.async_setup_garages(hass, NS(runtime_data=NS(v1=[]))))
    assert zones.loads == disk.loads == 1
    assert store.for_motion('robot')['revision'] == 'loaded'
    assert store.for_motion('absent') is None


def test_fresh_dock_response_cannot_hide_aged_position_request():
    rig = DepartureRig()
    setup_dock(rig)
    sample = rig.coordinator.garage_position_sample
    rig.coordinator.garage_position_sample = replace(
        sample, requested_at=sample.requested_at - timedelta(seconds=12))
    asyncio.run(rig.tick())
    assert rig.events == []
    assert rig.issues[-1]['reason'] == 'dock_clearance_unverified'


