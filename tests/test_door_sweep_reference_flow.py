"""Bind the wall reference to the reviewed response and keep old gate strict."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401
from _garage_pkg.garage_door import GarageControlError
from test_door_sweep_candidate import prepare, preview_service, rig
from test_door_sweep_map_reference import WALLS
from test_door_sweep_services import context_module, method, preview
from test_door_sweep_store import MemoryStorage, module
from test_garage_post_pause_map import response_frame, setup


def raw_map(walls=WALLS, *, index=1, point=(2000, 0)):
    return response_frame(point, walls=walls, index=index)


def map_info(api):
    api.maps = NS(current_map_info=NS(map_flag=0, add_time=123))
    return api.maps.current_map_info


@pytest.mark.parametrize('change', [None, 'before_preview', 'background_walls', 'same_slot_recreated', 'multi_wall'])
def test_confirmation_persists_the_candidate_wall_reference(monkeypatch, change):
    from _garage_pkg.door_sweep_map_reference import build_fixed_wall_reference

    state = rig()
    info = map_info(state.entity.coordinator.properties_api)
    raw = raw_map(point=(100, 20))
    if change == 'multi_wall':
        from test_door_sweep_map_reference import frame, image_block, position_block
        from test_return_wall_shadow import anchors

        raw = frame(image_block(anchors(), left=-160, top=-160, width=321, height=321),
                    position_block(1, (0, 0)), position_block(8, (100, 20)))
    state.response_bytes = raw
    state.trait.raw_api_response = raw
    state.entity._home_trait.home_map_content[0].raw_api_response = raw
    store_module = module()
    backend = MemoryStorage()
    monkeypatch.setattr(store_module, 'Store', lambda *a: backend)
    store = store_module.DoorSweepStore(state.entity.hass)
    confirm = method('async_confirm_door_sweep',
                     validate_confirmation=context_module().validate_confirmation,
                     get_door_sweep_store=lambda _: store)

    async def context(*, prepare_candidate=False):
        return state.context

    async def exercise():
        candidate = await prepare(state)
        if change == 'before_preview':
            shifted = raw_map({(x + 1, y) for x, y in WALLS}, point=(100, 20))
            state.trait.raw_api_response = shifted
            state.entity._home_trait.home_map_content[0].raw_api_response = shifted
            with pytest.raises(ValueError, match='parked_candidate_changed'):
                await preview_service(state, candidate)
            assert state.candidates.last_preview is None
            return
        draft = await preview_service(state, candidate)
        expected = {'map_flag': 0, 'map_added_at': 123,
                    'walls': build_fixed_wall_reference(raw, candidate)}
        assert draft['map_reference'] == expected
        if change == 'background_walls':
            other = raw_map({(x + 1, y) for x, y in WALLS}, point=(100, 20))
            state.trait.raw_api_response = other
            state.entity._home_trait.home_map_content[0].raw_api_response = other
        elif change == 'same_slot_recreated':
            info.add_time += 1
        state.entity.get_safe_zone_editor_context = context

        async def save():
            await confirm(state.entity, draft['preview_revision'], draft['image_entity_id'],
                          candidate['id'], True)

        if change in ('background_walls', 'same_slot_recreated'):
            with pytest.raises(ValueError, match='parked_candidate_changed'):
                await save()
            assert backend.value is None
            return
        await save()
        reread = store_module.DoorSweepStore(state.entity.hass)
        await reread.async_load()
        record = reread.get_loaded('robot')
        assert record['map_reference'] == expected
        assert 'raw_api_response' not in record
        if change == 'multi_wall':
            from _garage_pkg.return_wall_shadow import build_reference

            assert record['return_wall_reference'] == build_reference(raw, record)
        else:
            assert 'return_wall_reference' not in record

    asyncio.run(exercise())


def test_changing_saved_reference_breaks_confirmation_revision():
    from _garage_pkg.door_sweep_map_reference import build_wall_reference
    zone = dict(min_x=-1000, max_x=3000, min_y=-1000, max_y=1000)
    reference = {'map_flag': 0, 'map_added_at': 123,
                 'walls': build_wall_reference(raw_map(), {'x': 0, 'y': 0}, zone)}
    draft = preview(map_reference=reference)
    record = {key: deepcopy(draft[key]) for key in (
        'geometry_schema', 'parked_position', 'placement', 'map_reference',
        'passage_reference_version', 'reviewed_dock')}
    record['revision'] = draft['preview_revision']
    assert preview(confirmation=record)['status'] == 'ready'
    record['map_reference']['walls']['digest'] = 'b' * 64
    assert preview(confirmation=record)['reason'] == 'geometry_confirmation_changed'


@pytest.mark.parametrize('change', [
    None, 'cached_index', 'cached_walls', 'response_walls', 'both_walls', 'inflight_cache',
    'opening_cache', 'fresh_position_in_sweep', 'recreated', 'configuration',
])
@pytest.mark.parametrize('manual', [False, True], ids=['automatic', 'manual'])
def test_return_uses_walls_from_post_pause_response(monkeypatch, caplog, change, manual):
    caplog.set_level('INFO', logger='_garage_pkg.return_wall_shadow')
    state = setup(monkeypatch)
    runtime = state.runtime
    api = runtime.coordinator.properties_api
    info = map_info(api)
    if change == 'cached_index':
        state.trait.map_data.additional_parameters['map_index'] = 2
        state.response_map.additional_parameters['map_index'] = 2
        state.response_bytes = raw_map(index=2)
    elif change in ('cached_walls', 'response_walls', 'both_walls', 'inflight_cache',
                    'opening_cache', 'fresh_position_in_sweep', 'recreated'):
        shifted_walls = {(x + 1, y) for x, y in WALLS}
        if change in ('response_walls', 'both_walls', 'recreated'):
            state.response_bytes = raw_map(shifted_walls)
        if change in ('cached_walls', 'both_walls', 'fresh_position_in_sweep'):
            state.trait.raw_api_response = raw_map(shifted_walls)
        if change == 'inflight_cache':
            async def update_cache():
                state.trait.raw_api_response = raw_map(shifted_walls, point=(1100, 0))

            state.before_response = update_cache
        elif change == 'opening_cache':
            move_door = runtime.controller.move_door

            async def move_then_change(direction):
                await move_door(direction)
                state.trait.raw_api_response = raw_map(shifted_walls, point=(1100, 0))

            runtime.controller.move_door = move_then_change
        elif change == 'fresh_position_in_sweep':
            state.response_bytes = raw_map(point=(1100, 0))
        elif change == 'recreated':
            info.add_time += 1
    elif change == 'configuration':
        runtime.entry.options['garage_bindings']['robot']['cover_entity_id'] = 'cover.other'
    allowed = change not in ('fresh_position_in_sweep', 'configuration')
    reason = {
        'fresh_position_in_sweep': 'robot_in_door_sweep',
        'configuration': 'geometry_confirmation_changed',
    }.get(change)
    if manual:
        command = runtime.async_send('app_charge', lambda: state.robot.send('app_charge'))
        if allowed:
            asyncio.run(command)
        else:
            with pytest.raises(GarageControlError, match=reason):
                asyncio.run(command)
    else:
        asyncio.run(runtime._handle_return())
    assert len(state.calls) == (0 if change == 'configuration' else 1)
    if allowed:
        assert state.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_charge' if manual else 'robot:app_resume']
        assert not runtime.controller.held_at_door
        cache_logs = [record for record in caplog.records if 'Ignoring cached return map' in record.getMessage()]
        if change in ('response_walls', 'both_walls', 'recreated'):
            assert 'strict=map_reference_walls_changed result=diagnostic' in caplog.text
        if change in ('cached_walls', 'both_walls', 'inflight_cache', 'opening_cache'):
            assert len(cache_logs) == 1
            assert 'map_reference_walls_changed' in cache_logs[0].getMessage()
        else:
            assert not cache_logs
        return
    assert state.robot.events == ['robot:app_pause']
    assert runtime.controller.held_at_door
    assert runtime.controller.last_error == reason


def test_far_robot_resumes_after_only_dock_marker_moves_while_opening(monkeypatch):
    state = setup(monkeypatch, point=(2000, 0))
    rt = state.runtime
    move = rt.controller.move_door

    async def opening(direction):
        await move(direction)
        state.trait.raw_api_response = response_frame((2000, 0), charger=(0, 101))
        state.trait.map_data.charger = NS(x=0, y=101)

    rt.controller.move_door = opening
    asyncio.run(rt._handle_return())
    assert state.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']
    assert not rt.controller.held_at_door
