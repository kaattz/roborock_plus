"""Exercise raw-map parked candidates without operating any device."""
import asyncio
import importlib
import io
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
import garage_pkg_loader  # noqa: F401
from test_door_sweep_services import CALIBRATION, META, parked_frame, binding, preview, method, live_environment


def png(width=20, height=10, color='red'):
    from PIL import Image
    output = io.BytesIO()
    Image.new('RGB', (width, height), color).save(output, format='PNG')
    return output.getvalue()


def candidate_module():
    assert (Path(__file__).resolve().parents[1] / 'custom_components/roborock_plus/door_sweep_candidate.py').exists(), 'raw parked candidates not implemented'
    return importlib.import_module('_garage_pkg.door_sweep_candidate')


def rig(point=(100, 20)):
    module = candidate_module()
    calls = []
    options = binding()
    data = NS(charger=NS(x=0, y=0), vacuum_position=None if point is None else NS(x=point[0], y=point[1]),
              additional_parameters={'map_index': 1}, calibration=lambda: CALIBRATION,
              image=NS(as_dict=lambda: META))
    class Status:
        state = NS(name='charging')
        current_map = 0
        async def refresh(self):
            calls.append('status')
    status = Status()
    async def read(command):
        calls.append('map')
        if state.before_response:
            await state.before_response()
        return state.response_bytes
    async def parse(response):
        assert response == state.response_bytes
        return NS(map_data=state.data, image_content=state.image_content)
    trait = NS(rpc_channel=NS(send_command=read), converter=NS(async_parse_map_content=parse))
    coordinator = NS(duid='robot', config_entry=NS(options={'garage_bindings': {'robot': options}}),
                     properties_api=NS(map_content=trait))
    entity = NS(coordinator=coordinator, _status_trait=status)
    live_environment(entity, data)
    context = {'door_sweep': preview(), 'current_map': {'flag': 0},
               'safe_zone': {'min_x': -1000, 'max_x': 3000, 'min_y': -1000, 'max_y': 1000}}
    candidates = module.get_candidates(coordinator)
    state = NS(module=module, entity=entity, context=context, data=data, candidates=candidates,
               before_response=None, calls=calls, trait=trait, image_content=png(), response_bytes=parked_frame(point if point and all(type(n) is int for n in point) else (100, 20)))
    return state


async def prepare(state):
    generation = state.candidates.begin()
    await state.module.async_prepare_candidate(state.entity, state.context, generation)
    return state.context['door_sweep']['parked_candidate']


async def preview_service(state, candidate, *, heading_deg=0, lateral_offset_mm=0, alignment_confirmed=True):
    async def context(*, prepare_candidate=False):
        return state.context
    state.entity.get_safe_zone_editor_context = context
    fn = method('async_preview_door_sweep')
    result = await fn(state.entity, candidate['id'], heading_deg, lateral_offset_mm, alignment_confirmed)
    return result['door_sweep']


def test_new_raw_position_not_charger_is_returned():
    state = rig()
    candidate = asyncio.run(prepare(state))
    assert candidate is not None
    assert candidate['source'] == 'robot_position'
    assert (candidate['x'], candidate['y']) == (100, 20)
    assert candidate['id']
    assert state.calls.count('map') == 1


@pytest.mark.parametrize('positions', [
    [(8, (100, 20)), (1, (0, 0)), (1, (1, 0))],
    [(8, (100, 20)), (8, (99, 20)), (1, (0, 0))],
    [(8, (100, 20)), (1, (1, 0))],
    [(8, (101, 20)), (1, (0, 0))],
])
def test_parked_frame_requires_single_positions_agreeing_with_parser(positions):
    from test_door_sweep_map_reference import frame, image_block, position_block
    state = rig()
    state.response_bytes = frame(image_block(left=-65, top=-65, width=131, height=131),
                                 *(position_block(kind, point) for kind, point in positions))
    assert asyncio.run(prepare(state)) is None
    assert state.context['door_sweep']['parked_candidate_reason'] == 'position_unverifiable'


@pytest.mark.parametrize('point', [None, (float('nan'), 0), (True, 0), (float('inf'), 0)])
def test_invalid_raw_position_never_falls_back_to_charger(point):
    state = rig(point)
    assert asyncio.run(prepare(state)) is None
    assert state.context['door_sweep']['parked_candidate_reason'] == 'position_unverifiable'


def test_far_raw_position_is_not_a_parked_candidate():
    state = rig((2000, 0))
    assert asyncio.run(prepare(state)) is None
    assert state.context['door_sweep']['parked_candidate_reason'] == 'parked_candidate_too_far'


def test_failed_new_read_revokes_previous_candidate():
    state = rig()
    async def exercise():
        old = await prepare(state)
        async def fail():
            raise ConnectionError('failed read')
        state.before_response = fail
        assert await prepare(state) is None
        with pytest.raises(ValueError, match='parked_candidate_changed'):
            state.candidates.require(old['id'])
    asyncio.run(exercise())


@pytest.mark.parametrize('change', ['depart_return', 'floor', 'binding'])
def test_context_changes_during_read_revoke_candidate(change):
    state = rig()
    async def change_context():
        if change == 'depart_return':
            state.candidates.observe_status('cleaning', 0)
            state.candidates.observe_status('charging', 0)
        elif change == 'floor':
            state.entity._status_trait.current_map = 1
        else:
            state.entity.coordinator.config_entry.options['garage_bindings']['robot']['door_width_mm'] = 600
    state.before_response = change_context
    assert asyncio.run(prepare(state)) is None


def test_late_older_response_cannot_replace_newer_candidate():
    state = rig()
    async def exercise():
        waiting, release = asyncio.Event(), asyncio.Event()
        # RPCs are serialized. A previous response may still finish rendering
        # after a newer preview has been issued.
        parse = state.trait.converter.async_parse_map_content
        async def block(raw):
            state.trait.converter.async_parse_map_content = parse
            waiting.set()
            await release.wait()
            return await parse(raw)
        state.trait.converter.async_parse_map_content = block
        old_context = {**state.context, 'door_sweep': dict(state.context['door_sweep'])}
        old_generation = state.candidates.begin()
        task = asyncio.create_task(state.module.async_prepare_candidate(state.entity, old_context, old_generation))
        await waiting.wait()
        newest = await prepare(state)
        release.set()
        await task
        assert old_context['door_sweep']['parked_candidate'] is None
        assert state.candidates.require(newest['id'])['candidate']['id'] == newest['id']
    asyncio.run(exercise())


def test_candidate_expiration_uses_server_clock():
    state = rig()
    now = [100.0]
    state.candidates.clock = lambda: now[0]
    candidate = asyncio.run(prepare(state))
    now[0] += 301
    with pytest.raises(ValueError, match='parked_candidate_expired'):
        state.candidates.require(candidate['id'])


def confirmation_service(state, *, save_error=False, refresh_change=None):
    saved = []
    record = state.candidates.pending
    draft = state.module.prepare_preview(
        state.entity, record['candidate']['id'], state.context,
        heading_deg=0, lateral_offset_mm=0, alignment_confirmed=True)
    class Store:
        async def async_confirm(self, duid, revision, position, *, validate, **metadata):
            validate()
            if save_error:
                raise OSError('disk failed')
            saved.append((duid, revision, position))
    async def context(*, prepare_candidate=True):
        assert prepare_candidate is False, 'confirm must not read a new candidate'
        if refresh_change:
            refresh_change()
        return state.context
    state.entity.get_safe_zone_editor_context = context
    from _garage_pkg.door_sweep import build_door_sweep
    from _garage_pkg.door_sweep_context import validate_confirmation
    fn = method('async_confirm_door_sweep', __package__='_garage_pkg',
                validate_confirmation=validate_confirmation, build_door_sweep=build_door_sweep,
                get_door_sweep_store=lambda hass: Store())
    async def confirm(candidate_id, **overrides):
        kwargs = dict(preview_revision=draft['preview_revision'],
                      image_entity_id='image.robot', candidate_id=candidate_id, physical_checked=True)
        await fn(state.entity, **{**kwargs, **overrides})
    return confirm, saved


def test_confirm_saves_only_server_candidate_and_does_not_replace_it():
    state = rig()
    async def exercise():
        candidate = await prepare(state)
        confirm, saved = confirmation_service(state, refresh_change=lambda: setattr(state.data, 'vacuum_position', NS(x=250, y=50)))
        await confirm(candidate['id'])
        assert saved[0][0] == 'robot'
        assert saved[0][2] == {'x': 100.0, 'y': 20.0}
        assert state.calls.count('map') == 1
        with pytest.raises(ValueError, match='parked_candidate_changed'):
            state.candidates.require(candidate['id'])
    asyncio.run(exercise())


@pytest.mark.parametrize('change', ['wrong_token', 'different_preview', 'depart_return', 'binding'])
def test_confirm_rejects_changed_or_unseen_candidate(change):
    state = rig()
    async def exercise():
        candidate = await prepare(state)
        def changed():
            if change == 'depart_return':
                state.candidates.observe_status('cleaning', 0)
                state.candidates.observe_status('charging', 0)
            if change == 'binding':
                state.entity.coordinator.config_entry.options['garage_bindings']['robot']['door_width_mm'] = 600
        confirm, saved = confirmation_service(state, refresh_change=changed)
        kwargs = {'preview_revision': 'wrong'} if change == 'different_preview' else {}
        with pytest.raises(ValueError):
            await confirm('wrong' if change == 'wrong_token' else candidate['id'], **kwargs)
        assert saved == []
    asyncio.run(exercise())


def test_unseen_candidate_cannot_be_used_to_start_a_preview():
    state = rig()
    candidate = asyncio.run(prepare(state))
    with pytest.raises(ValueError, match='parked_candidate_changed'):
        state.module.prepare_preview(state.entity, 'unseen', state.context,
                                     heading_deg=0, lateral_offset_mm=0, alignment_confirmed=True)
    assert state.candidates.require(candidate['id'])


def test_unconfirmed_alignment_cannot_produce_preview():
    state = rig()
    candidate = asyncio.run(prepare(state))
    with pytest.raises(ValueError, match='alignment_confirmation_required'):
        state.module.prepare_preview(state.entity, candidate['id'], state.context,
                                     heading_deg=0, lateral_offset_mm=0, alignment_confirmed=False)
    assert state.candidates.last_preview is None


def test_failed_persistence_does_not_report_success_or_consume_candidate():
    state = rig()
    async def exercise():
        candidate = await prepare(state)
        confirm, saved = confirmation_service(state, save_error=True)
        with pytest.raises(OSError, match='disk failed'):
            await confirm(candidate['id'])
        assert saved == []
        assert state.candidates.require(candidate['id'])
    asyncio.run(exercise())


@pytest.mark.parametrize('failure', ['decode', 'response_type', 'timeout'])
def test_parser_and_transport_failures_never_produce_candidate(failure):
    state = rig()
    if failure == 'decode':
        async def parse(_):
            raise ValueError('invalid binary')
        state.trait.converter.async_parse_map_content = parse
    elif failure == 'response_type':
        async def read(_):
            return {'cached': True}
        state.trait.rpc_channel.send_command = read
    else:
        async def timeout():
            raise TimeoutError()
        state.before_response = timeout
    assert asyncio.run(prepare(state)) is None
    assert state.candidates.pending is None


def test_actual_editor_and_confirmation_use_raw_candidate_without_new_candidate_on_confirm():
    from test_door_sweep_services import editor_entity, context_module
    from _garage_pkg.door_sweep import build_door_sweep
    entity, editor, calls = editor_entity()
    trait = entity.coordinator.properties_api.map_content
    trait.map_data.vacuum_position = NS(x=100, y=20)
    async def read(command):
        calls.append('raw_map')
        return parked_frame()
    async def parse(response):
        return NS(map_data=trait.map_data, image_content=png())
    trait.rpc_channel = NS(send_command=read)
    trait.converter = NS(async_parse_map_content=parse)
    async def get_context(**kwargs):
        return await editor(entity, **kwargs)
    entity.get_safe_zone_editor_context = get_context
    original_home = entity._home_trait
    live_environment(entity, trait.map_data, image_id='image.robot_home')
    entity._home_trait = original_home
    saved = []
    class Store:
        async def async_confirm(self, duid, revision, position, *, validate, **metadata):
            validate()
            saved.append(position)
    confirm = method('async_confirm_door_sweep', validate_confirmation=context_module().validate_confirmation,
                     build_door_sweep=build_door_sweep, get_door_sweep_store=lambda _: Store())
    async def exercise():
        result = await editor(entity)
        candidate = result['door_sweep']['parked_candidate']
        assert candidate['x'] == 100 and candidate['y'] == 20
        assert result['current_position'] == {'x': 0, 'y': 0}, 'legacy resolver remains unchanged'
        draft = (await method('async_preview_door_sweep')(
            entity, candidate['id'], 0, 0, True))['door_sweep']
        await confirm(entity, draft['preview_revision'],
                      draft['image_entity_id'], candidate['id'], True)
        assert saved == [{'x': 100.0, 'y': 20.0}]
        assert calls.count('raw_map') == 1
    asyncio.run(exercise())
