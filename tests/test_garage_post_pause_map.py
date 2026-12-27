"""Fresh-response assumption: real runtime/controller with scripted RPC only."""
import asyncio
from types import SimpleNamespace as NS

import pytest
import garage_pkg_loader  # noqa: F401
from _garage_pkg.door_sweep_context import build_preview
from _garage_pkg.door_sweep_store import STORAGE_KEY
from _garage_pkg.garage_door import GarageControlError
from test_garage_charge_command import build
from test_door_sweep_map_reference import WALLS, frame, image_block, position_block
from test_door_sweep_services import binding


def response_frame(point, charger=(0, 0), *, walls=WALLS, index=1):
    return frame(image_block(walls, left=-65, top=-65, width=131, height=131),
                 position_block(1, charger), position_block(8, point), index=index)


def confirm_map(state, raw, parsed, parked, *, map_added_at=123):
    from _garage_pkg.door_sweep_map_reference import build_wall_reference

    rt = state.runtime
    p = dict(zip(('x', 'y'), parked, strict=True))
    zone = rt._zone_provider()
    reference = dict(map_flag=0, map_added_at=map_added_at, walls=build_wall_reference(raw, p, zone))
    draft = build_preview(binding=rt.binding, duid='robot', map_flag=0, map_data=parsed,
                          image_entity_id='image.robot', calibration=parsed.calibration(),
                          image_meta=parsed.image.as_dict(), source_verified=True, zone=zone,
                          parked_position=p, placement=state.record['placement'],
                          map_reference=reference, bind_coordinates=True)
    assert draft['can_confirm'], draft
    state.record.update({key: draft[key] for key in (
        'map_reference', 'geometry_schema', 'parked_position',
        'passage_reference_version', 'reviewed_dock')})
    state.record['revision'] = draft['preview_revision']


def setup(monkeypatch, *, point=(2000, 0), parked=(0, 0), charger=(0, 0), placement=None):
    from homeassistant.helpers import entity_registry as er
    runtime, robot = build(state='returning_home')
    runtime.hass.config = NS(path=lambda name: name)

    async def run_in_executor(fn, *args):
        return fn(*args)

    runtime.hass.async_add_executor_job = run_in_executor
    options = {**runtime.binding, **binding(), 'geometry_schema': 2,
               'parked_body_to_door_gap_mm': 850}
    placement = placement or {'heading_deg': 0, 'lateral_offset_mm': 0, 'alignment_confirmed': True}
    runtime.binding.update(options)
    runtime.controller.binding.update(options)
    runtime.entry.options = {'garage_bindings': {'robot': options}}
    runtime._zone_provider = lambda: NS(min_x=-3000, max_x=3000, min_y=-3000, max_y=3000)
    registry = NS(async_get_entity_id=lambda *args: 'image.robot')
    monkeypatch.setattr(er, 'async_get', lambda hass: registry)

    from vacuum_map_parser_roborock.map_data_parser import RoborockMapDataParser
    from vacuum_map_parser_base.config.color import ColorsPalette
    from vacuum_map_parser_base.config.size import Sizes
    from vacuum_map_parser_base.config.image_config import ImageConfig
    raw = response_frame(point, charger)
    basis = RoborockMapDataParser(ColorsPalette(), Sizes(), [], ImageConfig(scale=4, rotate=0), []).parse(raw)
    def map_at(position):
        return NS(charger=NS(x=charger[0], y=charger[1]), vacuum_position=None if position is None else NS(x=position[0], y=position[1]),
                  additional_parameters={'map_index': 1}, calibration=basis.calibration, image=basis.image)

    response_map = map_at(point)
    calls = []
    before_response = None

    async def read(command):
        calls.append(command)
        assert robot.state == 'paused'
        if rig.before_response:
            await rig.before_response()
        return rig.response_bytes

    async def parse(raw):
        assert raw == rig.response_bytes
        return NS(map_data=rig.response_map)

    trait = NS(map_data=map_at(point), raw_api_response=raw,
               rpc_channel=NS(send_command=read), converter=NS(async_parse_map_content=parse))
    runtime.coordinator.properties_api.map_content = trait
    runtime.coordinator.properties_api.status = NS(current_map=0)
    runtime.coordinator.properties_api.home = NS(current_map_data=NS(map_flag=0, name='Map 0'))
    runtime.coordinator.properties_api.maps = NS(current_map_info=NS(map_flag=0, add_time=123))
    record = {'placement': placement}

    async def load():
        pass

    runtime.hass.data[STORAGE_KEY] = NS(async_load=load, get_loaded=lambda duid: dict(record))
    original_send = robot.send

    async def send(name, params=None):
        result = await original_send(name, params)
        if name == 'app_resume':
            robot.state = 'returning_home'
        return result

    runtime.coordinator.properties_api.command.send = send
    refresh = runtime.coordinator.async_refresh
    async def publish_status():
        await refresh()
        observer = getattr(runtime, 'observe_status', None)
        if observer is not None:
            observer()
    runtime.coordinator.async_refresh = publish_status
    rig = NS(runtime=runtime, robot=robot, calls=calls, response_map=response_map,
             map_at=map_at, trait=trait, record=record, before_response=before_response,
             response_bytes=raw)
    confirm_map(rig, raw, response_map, parked)
    return rig


def test_safe_response_automatically_resumes_even_when_cached_bytes_are_equal(monkeypatch):
    rig = setup(monkeypatch)
    # The shared parsed map can lag behind its byte cache.
    rig.trait.map_data = rig.map_at((1100, 0))
    assert rig.trait.raw_api_response == rig.response_bytes
    asyncio.run(rig.runtime._handle_return())
    assert len(rig.calls) == 1
    assert rig.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']
    assert not rig.runtime.controller.held_at_door


def test_inflight_background_overwrite_cannot_replace_response_position(monkeypatch):
    rig = setup(monkeypatch, point=(1100, 0))
    async def overwrite():
        rig.trait.map_data = rig.map_at((2000, 0))
    rig.before_response = overwrite
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.last_error == 'robot_in_door_sweep'


@pytest.mark.parametrize('position_blocks', [
    (),
    (position_block(8, (3300, 0)),),
    (position_block(8, (2000, 0)), position_block(8, (1100, 0))),
])
def test_invalid_raw_response_position_never_moves_door(monkeypatch, position_blocks):
    rig = setup(monkeypatch)
    rig.response_bytes = frame(image_block(WALLS, left=-65, top=-65, width=131, height=131),
                               position_block(1, (0, 0)), *position_blocks)
    asyncio.run(rig.runtime._handle_return())
    assert len(rig.calls) == 1
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.last_error == 'position_unverifiable'


@pytest.mark.parametrize('manual', [False, True])
def test_valid_response_needs_neither_cached_frame_nor_image_renderer(monkeypatch, manual):
    rig = setup(monkeypatch)
    rig.trait.raw_api_response = rig.trait.map_data = None

    async def render(_raw):
        pytest.fail('return must consume the native reply directly')

    rig.trait.converter.async_parse_map_content = render
    if manual:
        asyncio.run(rig.runtime.async_send('app_charge', lambda: rig.robot.send('app_charge')))
    else:
        asyncio.run(rig.runtime._handle_return())
    assert len(rig.calls) == 1
    assert rig.robot.events == [
        'robot:app_pause', 'open_cover', 'robot:app_charge' if manual else 'robot:app_resume',
    ]


def test_tangent_response_is_unsafe(monkeypatch):
    rig = setup(monkeypatch, point=(1600, 0))
    asyncio.run(rig.runtime._handle_return())
    assert rig.runtime.controller.last_error == 'robot_in_door_sweep'
    assert rig.robot.events == ['robot:app_pause']


def test_read_timeout_stops_and_reports(monkeypatch):
    rig = setup(monkeypatch)
    async def timeout():
        raise TimeoutError()
    rig.before_response = timeout
    asyncio.run(rig.runtime._handle_return())
    assert rig.runtime.controller.last_error == 'position_timeout'
    assert rig.robot.events == ['robot:app_pause']


def test_failed_pause_performs_zero_map_reads(monkeypatch):
    rig = setup(monkeypatch)
    async def ignore(name, params=None):
        rig.robot.events.append('robot:' + name)
    rig.runtime.coordinator.properties_api.command.send = ignore
    asyncio.run(rig.runtime._handle_return())
    assert rig.calls == [] and rig.robot.events == ['robot:app_pause']


@pytest.mark.parametrize('change', ['cancel', 'resume', 'configuration', 'map', 'confirmation', 'close'])
def test_change_during_map_read_revokes_permission(monkeypatch, change):
    rig = setup(monkeypatch)
    async def mutate():
        runtime = rig.runtime
        if change == 'cancel':
            runtime.controller.cancel_return()
        elif change == 'resume':
            rig.robot.state = 'returning_home'
            await runtime.coordinator.async_refresh()
        elif change == 'configuration':
            runtime.entry.options['garage_bindings']['robot']['parked_body_to_door_gap_mm'] = 1100
        elif change == 'map':
            runtime.coordinator.properties_api.status.current_map = 1
        elif change == 'confirmation':
            rig.record['revision'] = 'different'
        else:
            runtime._closed = True
    rig.before_response = mutate
    asyncio.run(rig.runtime._handle_return())
    assert len(rig.calls) == 1
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.held_at_door


def test_manual_retry_reads_one_new_response_and_ticks_do_not(monkeypatch):
    rig = setup(monkeypatch, point=(1100, 0))
    async def exercise():
        await rig.runtime._handle_return()
        await rig.runtime._handle_return()
        assert len(rig.calls) == 1
        rig.response_map = rig.map_at((2000, 0))
        rig.response_bytes = response_frame((2000, 0))
        await rig.runtime.async_send('app_resume', lambda: rig.robot.send('app_resume'))
    asyncio.run(exercise())
    assert len(rig.calls) == 2
    assert rig.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']


def test_explicit_charge_uses_post_pause_response(monkeypatch):
    rig = setup(monkeypatch)
    asyncio.run(rig.runtime.async_send('app_charge', lambda: rig.robot.send('app_charge')))
    assert len(rig.calls) == 1
    assert rig.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_charge']


def test_request_open_does_not_fetch_or_bypass_pause(monkeypatch):
    rig = setup(monkeypatch)
    with pytest.raises(GarageControlError):
        asyncio.run(rig.runtime.async_request_open())
    assert rig.calls == [] and rig.robot.events == []


@pytest.mark.parametrize('change', ['cancel', 'resume', 'configuration', 'confirmation'])
def test_change_while_door_opens_never_resumes(monkeypatch, change):
    rig = setup(monkeypatch)
    original = rig.runtime.controller.move_door
    async def move(direction):
        await original(direction)
        if change == 'cancel':
            rig.runtime.controller.cancel_return()
        elif change == 'resume':
            rig.robot.state = 'returning_home'
            await rig.runtime.coordinator.async_refresh()
        elif change == 'configuration':
            rig.runtime.entry.options['garage_bindings']['robot']['door_width_mm'] = 600
        else:
            rig.record['revision'] = 'changed'
    rig.runtime.controller.move_door = move
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause', 'open_cover']
    assert len(rig.calls) == 1 and rig.runtime.controller.held_at_door


def test_actual_timeout_cancels_waiting_rpc(monkeypatch):
    rig = setup(monkeypatch)
    rig.runtime.PASSAGE_MAP_TIMEOUT_SECONDS = 0.01
    cancelled = []
    async def wait_forever():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    rig.before_response = wait_forever
    asyncio.run(rig.runtime._handle_return())
    assert cancelled == [True]
    assert rig.runtime.controller.last_error == 'position_timeout'
    assert rig.robot.events == ['robot:app_pause']


def test_observed_motion_then_pause_cannot_revive_position_permission(monkeypatch):
    rig = setup(monkeypatch)
    original = rig.runtime.controller.move_door
    async def move(direction):
        await original(direction)
        for state in ('returning_home', 'paused'):
            rig.robot.state = state
            await rig.runtime.coordinator.async_refresh()
    rig.runtime.controller.move_door = move
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause', 'open_cover']
    assert rig.runtime.controller.held_at_door
    assert not rig.runtime.controller._pause_owned


@pytest.mark.parametrize('target', ['options', 'runtime', 'controller', 'all'])
@pytest.mark.parametrize('key,value', [('enabled', False), ('cover_entity_id', 'cover.other'),
                                     ('open_contact', 'binary_sensor.other')])
@pytest.mark.parametrize('when', ['reading', 'opening'])
def test_complete_binding_change_revokes_permission(monkeypatch, target, key, value, when):
    rig = setup(monkeypatch)
    async def change():
        bindings = {'options': rig.runtime.entry.options['garage_bindings']['robot'],
                    'runtime': rig.runtime.binding, 'controller': rig.runtime.controller.binding}
        # All current views can agree on a new door while the snapshot is for the old one.
        for current in bindings.values() if target == 'all' else [bindings[target]]:
            current[key] = value
    if when == 'reading':
        rig.before_response = change
    else:
        original = rig.runtime.controller.move_door
        async def move(direction):
            await original(direction)
            await change()
        rig.runtime.controller.move_door = move
    asyncio.run(rig.runtime._handle_return())
    assert 'robot:app_resume' not in rig.robot.events
    if when == 'reading':
        assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.held_at_door


@pytest.mark.parametrize('failure', ['response_type', 'truncated_frame', 'rpc'])
def test_failed_map_response_cannot_move_door(monkeypatch, failure):
    rig = setup(monkeypatch)
    if failure == 'response_type':
        async def bad_response(command):
            return {'cached': True}
        rig.trait.rpc_channel.send_command = bad_response
    elif failure == 'truncated_frame':
        rig.response_bytes = rig.response_bytes[:-1]
    else:
        async def rpc_failure():
            raise ConnectionError('map RPC failed')
        rig.before_response = rpc_failure
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.last_error == 'position_unverifiable'


def test_failed_retry_cannot_reuse_prior_safe_snapshot(monkeypatch):
    rig = setup(monkeypatch)
    async def failed_open(direction):
        raise GarageControlError('open_not_confirmed')
    rig.runtime.controller.move_door = failed_open
    async def exercise():
        await rig.runtime._handle_return()
        assert rig.runtime._passage_snapshot is not None
        async def failed_read():
            raise ConnectionError('new read failed')
        rig.before_response = failed_read
        with pytest.raises(GarageControlError, match='position_unverifiable'):
            await rig.runtime.async_send('app_resume', lambda: rig.robot.send('app_resume'))
    asyncio.run(exercise())
    assert len(rig.calls) == 2
    assert rig.runtime._passage_snapshot is None
    assert rig.robot.events == ['robot:app_pause']


def test_explicit_charge_consumes_pause_before_observing_motion(monkeypatch):
    rig = setup(monkeypatch)
    async def charge():
        await rig.robot.send('app_charge')
        rig.robot.state = 'returning_home'
        await rig.runtime.coordinator.async_refresh()
    asyncio.run(rig.runtime.async_send('app_charge', charge))
    assert not rig.runtime.controller.held_at_door
    assert not rig.runtime.controller._pause_owned
    assert rig.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_charge']
