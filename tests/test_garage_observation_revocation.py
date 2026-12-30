"""Real V1 pushes and options changes must revoke, never grant, passage."""
import ast
import asyncio
import copy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from roborock import RoborockStateCode
from roborock.devices.traits.v1.status import StatusTrait
from roborock.roborock_message import RoborockDataProtocol

from test_garage_post_pause_map import response_frame, setup
from garage_verified import GaragePositionSample, allow_close
from test_garage_status_sample import Clock, methods


def wire_live_status(rig, clock=None, *, direct_queries=False):
    coordinator = rig.runtime.coordinator
    coordinator.display_status = Mock()
    status = StatusTrait(None)
    status.map_status = 0
    status.state = RoborockStateCode.paused
    coordinator.properties_api.status = status
    coordinator.garage_runtime = rig.runtime
    unsubs = []
    coordinator.config_entry.async_on_unload = unsubs.append
    # The channel delivers the same DPS frame to the SDK and the integration.
    listeners = []
    def subscribe(callback):
        listeners.append(callback)
        return lambda: listeners.remove(callback)
    coordinator.properties_api._add_dps_listener = subscribe
    sdk_update = status.update_from_dps
    def deliver(frame):
        sdk_update(frame)
        for callback in list(listeners):
            callback(frame)
    status.update_from_dps = deliver
    cls = methods(clock or Clock())
    coordinator._dock_top_up = None
    for name in ('observe_live_status', '_setup_v1_status_observer', '_update_status', '_dock_already_sampled'):
        assert hasattr(cls, name), 'live observations must be wired to revocation'
        setattr(coordinator, name, getattr(cls, name).__get__(coordinator))
    if direct_queries:
        coordinator.async_read_garage_status = cls.async_read_garage_status.__get__(coordinator)
    coordinator._setup_v1_status_observer()
    return status, unsubs


@pytest.mark.parametrize('reader', ['coordinator', 'editor'])
@pytest.mark.parametrize(('after', 'point', 'expected'), [
    ('paused', (2000, 0), ['robot:app_pause', 'open_cover', 'robot:app_resume']),
    ('paused', (1100, 0), ['robot:app_pause']),
    ('moving_poll', (2000, 0), ['robot:app_pause']),
    ('moving_push', (2000, 0), ['robot:app_pause']),
    ('floor_changed', (2000, 0), ['robot:app_pause']),
    ('failed_recheck', (2000, 0), ['robot:app_pause']),
    ('transient_recheck', (2000, 0), ['robot:app_pause', 'open_cover', 'robot:app_resume']),
])
def test_return_with_status_request_crossing_pause(monkeypatch, reader, after, point, expected):
    from _garage_pkg.door_sweep_candidate import async_read_entity_status
    from _garage_pkg.door_sweep_store import STORAGE_KEY
    from _garage_pkg.exit_permission import frame_id

    rig = setup(monkeypatch, point=point)
    rig.runtime.controller.docked_clearance = rig.runtime._docked_clearance
    rig.runtime.hass.data[STORAGE_KEY].for_motion = lambda duid: dict(rig.record)
    allow_close(rig.runtime.controller)
    coordinator = rig.runtime.coordinator

    class RobotClock:
        @property
        def now(self):
            return datetime.fromtimestamp(rig.robot.now, timezone.utc)

    status, _ = wire_live_status(rig, RobotClock(), direct_queries=True)
    # The SDK cache at request start may even predate the robot's return.
    status.state = RoborockStateCode.segment_cleaning
    coordinator.properties_api.maps.current_map_info.add_time = 1795314624
    requests = []
    dock_task_active = False
    async def exercise():
        nonlocal dock_task_active
        # Enter through the same sequence step that monitors a managed clean.
        rt = rig.runtime
        rt.controller.task_in_progress = True
        rt.controller.phase = 'closed_outside'
        rig.robot.state = 'segment_cleaning'
        await coordinator.async_refresh()
        assert not await rt._sequence_step(manual_only=False)
        assert rig.robot.events == []
        rig.robot.state = 'returning_home'
        await coordinator.async_refresh()
        started, reply = asyncio.Event(), asyncio.Event()
        async def rpc(_command):
            requests.append(rig.robot.now)
            if len(requests) == 1:
                started.set()
                await reply.wait()
                state = 'returning_home'
            else:
                if after == 'failed_recheck' or (after == 'transient_recheck' and len(requests) == 2):
                    assert 'open_cover' not in rig.robot.events and not rig.calls
                    raise TimeoutError('status unavailable')
                if len(requests) == 2:
                    assert 'open_cover' not in rig.robot.events
                    assert not rig.calls
                    status.update_from_dps({RoborockDataProtocol.BATTERY: 87})
                    if after == 'moving_push':
                        push(status, 'returning_home')
                        push(status, 'paused')
                state = 'returning_home' if after == 'moving_poll' else rig.robot.state
            rig.robot.now += 0.125  # Exact in both the float clock and datetime microseconds.
            floor = 1 if after == 'floor_changed' and len(requests) == 1 else 0
            return [{'state': int(getattr(RoborockStateCode, state)), 'map_status': floor << 2,
                     'in_cleaning': int(dock_task_active), 'in_returning': int(state == 'returning_home')}]

        status._rpc_channel = NS(send_command=rpc)
        coordinator.async_refresh = coordinator._update_status
        entity = NS(coordinator=coordinator, _status_trait=status)
        first_read = coordinator._update_status() if reader == 'coordinator' else async_read_entity_status(entity)
        pending = asyncio.create_task(first_read)
        await asyncio.wait_for(started.wait(), timeout=2)
        send = coordinator.properties_api.command.send
        async def command(name, params=None):
            result = await send(name, params)
            if name == 'app_pause':
                rig.robot.now += 0.125
                push(status, 'paused')
                reply.set()
                await pending
            return result
        coordinator.properties_api.command.send = command
        assert not await rt._sequence_step(manual_only=False)
        assert rig.robot.events == expected
        if after == 'failed_recheck':
            assert len(requests) == 4 and rt.controller.last_error == 'return_status_unavailable'
        if after == 'transient_recheck':
            # The crossing response and the push cannot confirm a pause.
            assert rt.controller.return_pause_timing['ack_at'] is None
            assert rt.controller.return_pause_timing['confirmed_at'] > requests[2]
        if len(expected) == 1:
            assert rt.controller.held_at_door
            assert not await rt._sequence_step(manual_only=False)
            assert rig.robot.events == expected
            return
        assert not rt.controller.held_at_door and rt.controller.is_returning()
        # Use the installed door's timeout for the final charge, not the
        # five-second operation budget of the pause/return fixture.
        rt.binding['operation_timeout_seconds'] = 90
        for state, dock_task_active in [('docking', False), ('charging', True), ('charging', False)]:
            rig.robot.state = state
            await coordinator.async_refresh()
            finished = await rt._sequence_step(manual_only=False)
            if state == 'charging' and not dock_task_active:
                assert not finished and rig.robot.events == expected
                stamp = coordinator.garage_status_sample['sampled_at']
                raw = rig.trait.raw_api_response = response_frame((0, 0))
                coordinator.garage_dock_reference = GaragePositionSample(
                    1, stamp, stamp, frame_id(raw), 'robot', 0, state, 0, 0, 0, 0)
                # Each RPC above takes 125 ms. Start the last request 30 s after
                # the first task-free charging sample, with fresh polls throughout.
                for second in range(1, 31):
                    rig.robot.now = stamp.timestamp() + second
                    await coordinator.async_refresh()
                    finished = await rt._sequence_step(manual_only=False)
                    if second < 30:
                        assert not finished and rig.robot.events == expected
                assert finished
                assert rig.robot.events == [*expected, 'close_cover']
                assert rt.controller.closed_confirmed() and rt.controller.phase == 'idle'
                assert rt.controller.return_completed and not rt.controller.task_in_progress
            else:
                assert not finished and rig.robot.events == expected
    asyncio.run(exercise())
    assert len(rig.calls) == int(after in ('paused', 'transient_recheck'))
    if after.startswith('moving'):
        assert rig.runtime.controller.last_error == 'return_robot_moved'
    if len(expected) == 1:
        assert rig.runtime.controller.held_at_door


def push(status, state):
    status.update_from_dps({RoborockDataProtocol.STATE: int(getattr(RoborockStateCode, state))})


@pytest.mark.parametrize('returns_to_pause', [False, True])
def test_real_push_motion_revokes_before_open(monkeypatch, returns_to_pause):
    rig = setup(monkeypatch)
    status, _ = wire_live_status(rig)
    async def moved():
        push(status, 'returning_home')
        if returns_to_pause:
            push(status, 'paused')
    rig.before_response = moved
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.held_at_door


def test_push_paused_does_not_create_command_confirmation(monkeypatch):
    rig = setup(monkeypatch)
    status, _ = wire_live_status(rig)
    old_sample = rig.runtime.coordinator.garage_status_sample
    push(status, 'returning_home')
    push(status, 'paused')
    assert rig.runtime.coordinator.garage_status_sample is old_sample
    assert not rig.runtime.controller._pause_owned


def test_only_explicit_paused_dps_signals_return_waiter(monkeypatch):
    rig = setup(monkeypatch)
    status, unsubs = wire_live_status(rig)
    coordinator = rig.runtime.coordinator
    seen = []
    monkeypatch.setattr(rig.runtime.controller, 'observe_pause_push',
                        lambda: seen.append(status.state), raising=False)

    # Normal poll/refresh notifications may carry exactly the same cached state.
    coordinator.observe_live_status()
    status.update_from_dps({})
    push(status, 'returning_home')
    assert not seen
    push(status, 'paused')
    coordinator.observe_live_status()
    unsubs[0]()
    push(status, 'paused')
    assert seen == [RoborockStateCode.paused]
    assert not rig.runtime.controller._pause_owned


@pytest.mark.parametrize('during_map', ['first_push', 'other_floor', 'held', 'cancelled', 'after_resume'])
def test_late_first_pause_push_belongs_only_to_current_owned_return(monkeypatch, during_map):
    rig = setup(monkeypatch)
    rt, robot = rig.runtime, rig.robot
    c = rt.controller
    status, _ = wire_live_status(rig)
    snapshots = []
    samples = []
    original_publish = rt.publish

    def publish():
        if c.return_pause_timing is not None:
            snapshots.append(c.return_pause_timing['push_at'])
        original_publish()

    rt.publish = publish

    async def during_map_read():
        samples.append((c._pause_owned, c._pause_pending, c.return_pause_timing.copy()))
        if during_map == 'after_resume':
            return
        if during_map == 'other_floor':
            status.map_status = 4
        elif during_map == 'held':
            c.hold_at_door('position_unverifiable')
        elif during_map == 'cancelled':
            c.cancel_return()
        push(status, 'paused')
        samples.append((robot.now, snapshots[-1], c.return_pause_timing['push_at']))

    rig.before_response = during_map_read
    asyncio.run(rt._handle_return())
    owned, pending, timing = samples[0]
    assert owned and not pending
    assert timing['confirmed_at'] is not None and timing['push_at'] is None
    if during_map != 'after_resume':
        at, published, recorded = samples[1]
        expected = at if during_map == 'first_push' else None
        assert published == recorded == expected
    before = c.return_pause_timing['push_at']
    push(status, 'paused')
    assert c.return_pause_timing['push_at'] == before
    if during_map == 'first_push':
        assert before is not None
    else:
        assert before is None


def test_live_observer_unregisters_and_revokes_parked_candidate(monkeypatch):
    from _garage_pkg.door_sweep_candidate import get_candidates
    rig = setup(monkeypatch)
    status, unsubs = wire_live_status(rig)
    candidates = get_candidates(rig.runtime.coordinator)
    candidates.map_flag = 0
    candidates.pending = {'candidate': {'id': 'candidate'}, 'created': candidates.clock()}
    push(status, 'returning_home')
    push(status, 'charging')
    with pytest.raises(ValueError, match='parked_candidate_changed'):
        candidates.require('candidate')
    assert len(unsubs) == 1
    unsubs[0]()
    candidates.pending = {'candidate': {'id': 'candidate'}, 'created': candidates.clock()}
    push(status, 'returning_home')
    assert candidates.require('candidate')


@pytest.mark.parametrize('when', ['pause_wait', 'map_wait', 'opening'])
def test_map_aba_permanently_revokes_owned_or_pending_pause(monkeypatch, when):
    rig = setup(monkeypatch)
    status, _ = wire_live_status(rig)
    async def change_map():
        for value in (1, 0):
            status.map_status = value << 2
            rig.runtime.coordinator.observe_live_status()
    if when == 'pause_wait':
        original = rig.runtime.coordinator.properties_api.command.send
        async def send(name, params=None):
            result = await original(name, params)
            if name == 'app_pause':
                await change_map()
            return result
        rig.runtime.coordinator.properties_api.command.send = send
    elif when == 'map_wait':
        rig.before_response = change_map
    else:
        original = rig.runtime.controller.move_door
        async def move(direction):
            await original(direction)
            await change_map()
        rig.runtime.controller.move_door = move
    asyncio.run(rig.runtime._handle_return())
    assert 'robot:app_resume' not in rig.robot.events
    if when != 'opening':
        assert rig.robot.events == ['robot:app_pause']


def test_push_pause_then_motion_during_command_wait_cannot_be_revived(monkeypatch):
    rig = setup(monkeypatch)
    status, _ = wire_live_status(rig)
    status.state = RoborockStateCode.returning_home
    original = rig.runtime.coordinator.properties_api.command.send
    async def send(name, params=None):
        result = await original(name, params)
        if name == 'app_pause':
            push(status, 'paused')
            push(status, 'returning_home')
            push(status, 'paused')
        return result
    rig.runtime.coordinator.properties_api.command.send = send
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']


def test_normal_pause_push_can_wait_for_new_poll_confirmation(monkeypatch):
    rig = setup(monkeypatch)
    status, _ = wire_live_status(rig)
    status.state = RoborockStateCode.returning_home
    original = rig.runtime.coordinator.properties_api.command.send
    async def send(name, params=None):
        result = await original(name, params)
        if name == 'app_pause':
            push(status, 'paused')
            # A diagnostic read of the earlier returning snapshot is not a
            # newly observed movement after this push.
            rig.runtime.controller.refresh()
        return result
    rig.runtime.coordinator.properties_api.command.send = send
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']


@pytest.mark.parametrize('field', ['cover_entity_id', 'open_contact', 'open_source', 'handover_confirmed'])
def test_missing_binding_field_cannot_reuse_old_runtime_value(monkeypatch, field):
    from _garage_pkg.garage_door import GarageControlError
    rig = setup(monkeypatch)
    del rig.runtime.entry.options['garage_bindings']['robot'][field]
    # Check the configuration boundary separately from the source hash, which
    # independently rejects the changed binding later in the complete flow.
    with pytest.raises(GarageControlError, match='geometry_confirmation_changed'):
        rig.runtime._passage_bindings()
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.held_at_door


def options_listener(name='_async_options_updated'):
    from _garage_pkg.garage_binding_guard import binding_changes_control
    path = Path(__file__).resolve().parents[1] / 'custom_components/roborock_plus/__init__.py'
    nodes = [n for n in ast.parse(path.read_text(encoding='utf-8')).body
             if getattr(n, 'name', '') in ('_async_options_updated', '_watch_deferred_options')]
    scope = {'HomeAssistant': object, 'RoborockConfigEntry': object, 'INITIALIZED_KEY': 'garage_initialized_duids',
             'binding_changes_control': binding_changes_control,
             'CONF_GARAGE_BINDINGS': 'garage_bindings'}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), scope)
    return scope[name]


def test_options_aba_revokes_before_awaiting_reload(monkeypatch):
    from _garage_pkg.door_sweep_candidate import get_candidates
    rig = setup(monkeypatch)
    coordinator = rig.runtime.coordinator
    coordinator.garage_runtime = rig.runtime
    entry = rig.runtime.entry
    entry.runtime_data = NS(v1=[coordinator])
    previous = copy.deepcopy(entry.options)
    candidates = get_candidates(coordinator)
    candidates.pending = {'candidate': {'id': 'candidate'}, 'created': candidates.clock()}
    async def reload(_):
        assert rig.runtime._closed, 'revocation must precede reload await'
        assert candidates.pending is None
        entry.options = copy.deepcopy(previous)
    rig.runtime.hass.config_entries = NS(async_reload=reload)
    async def changed():
        entry.options = copy.deepcopy(previous)
        entry.options['garage_bindings']['robot']['cover_entity_id'] = 'cover.other'
        await options_listener()(rig.runtime.hass, entry)
    rig.before_response = changed
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime._closed


def test_saving_display_options_during_pause_preserves_return_monitor(monkeypatch):
    rig = setup(monkeypatch)
    runtime, entry = rig.runtime, rig.runtime.entry
    runtime.coordinator.garage_runtime = runtime
    entry.runtime_data = NS(v1=[runtime.coordinator])
    runtime.hass.data['roborock_plus_options_snapshot'] = {entry.entry_id: copy.deepcopy(entry.options)}
    reloads = []

    async def reload(entry_id):
        reloads.append(entry_id)

    async def edit():
        entry.options = {**entry.options, 'show_rooms': False}
        await options_listener()(runtime.hass, entry)

    runtime.hass.config_entries = NS(async_reload=reload)
    rig.before_response = edit
    asyncio.run(runtime._handle_return())
    assert reloads == []
    assert rig.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']
    assert not runtime._closed


@pytest.mark.parametrize('finish', ['coalesce', 'revert', 'unload', 'binding_changed'])
def test_pending_options_follow_the_latest_save_and_every_garage(monkeypatch, finish):
    first, second = (setup(monkeypatch).runtime for _ in range(2))
    entry, hass = first.entry, first.hass
    for rt in (first, second):
        rt.coordinator.garage_runtime = rt
    entry.runtime_data = NS(v1=[first.coordinator, second.coordinator], options_reload_pending=False)
    original = copy.deepcopy(entry.options)
    hass.data['roborock_plus_options_snapshot'] = {entry.entry_id: copy.deepcopy(original)}
    unload_callbacks = []
    entry.async_on_unload = unload_callbacks.append
    reloads = []

    async def reload(_):
        assert first._closed and second._closed
        reloads.append(copy.deepcopy(entry.options))

    async def exercise():
        hass.config_entries = NS(async_reload=reload)
        hass.loop = asyncio.get_running_loop()
        hass.async_create_task = asyncio.create_task
        options_listener('_watch_deferred_options')(hass, entry)
        listener = options_listener()
        async with first._passage_lock:  # GOTO/start has yet to create a sequence task.
            entry.options = dict(original, show_rooms=False)
            await listener(hass, entry)
            first.publish()
            assert not first._closed and entry.runtime_data.options_reload_pending
            second.controller.held_at_door = True  # Sibling robot still owns a pause.
        first.publish()
        await asyncio.sleep(0)
        assert not reloads
        entry.options = dict(original, show_walls=False, show_rooms=False)
        if finish == 'revert':
            entry.options = original
        elif finish == 'binding_changed':
            entry.options = copy.deepcopy(entry.options)
            entry.options['garage_bindings']['robot']['cover_entity_id'] = 'cover.changed'
        await listener(hass, entry)
        if finish == 'binding_changed':
            assert reloads == [entry.options]
        else:
            assert not reloads
        second.controller.held_at_door = False
        second.publish()
        if finish == 'unload':
            for remove in reversed(unload_callbacks):
                remove()
        elif finish == 'coalesce':
            # A new manual return wins the gap between publish and the idle check.
            second._manual_return_pending = True
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not reloads
            second._manual_return_pending = False
            second.publish()
            second.publish()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert reloads == ([entry.options] if finish in ('coalesce', 'binding_changed') else [])

    asyncio.run(exercise())


@pytest.mark.parametrize('returns_to_dock', [False, True])
def test_departure_push_revokes_old_docked_open_exemption(monkeypatch, returns_to_dock):
    from _garage_pkg.garage_door import GarageControlError
    rig = setup(monkeypatch, point=(1100, 0))
    status, _ = wire_live_status(rig)
    rig.runtime.coordinator.garage_status_sample['state'] = 'charging'
    push(status, 'returning_home')
    if returns_to_dock:
        push(status, 'charging')
    with pytest.raises(GarageControlError):
        asyncio.run(rig.runtime.controller.open_door())
    assert rig.robot.events == []


@pytest.mark.parametrize('new_request', [False, True])
def test_only_post_departure_poll_can_restore_docked_exemption(monkeypatch, new_request):
    from datetime import datetime, timezone
    rig = setup(monkeypatch)
    rig.runtime.controller.docked_clearance = lambda: None
    status, _ = wire_live_status(rig)
    coordinator = rig.runtime.coordinator
    coordinator.garage_status_sample['state'] = 'charging'
    departure_time = rig.runtime.utc()
    push(status, 'returning_home')
    push(status, 'charging')
    rig.runtime.controller.refresh()
    assert not rig.runtime.controller.robot_docked()
    rig.robot.now += 2
    coordinator.garage_status_sample = {
        **coordinator.garage_status_sample,
        'request_started_at': datetime.fromtimestamp(
            departure_time + 1 if new_request else departure_time - 1, timezone.utc),
        'sampled_at': datetime.fromtimestamp(rig.robot.now, timezone.utc),
    }
    rig.runtime.observe_status()
    assert rig.runtime.controller.robot_docked() is new_request
    if new_request:
        asyncio.run(rig.runtime.controller.open_door())
        assert rig.robot.events == ['open_cover']
