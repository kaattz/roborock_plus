"""Exercise the actual Zones services with an independent, non-authorizing draft."""
import asyncio
from types import SimpleNamespace as NS

import garage_pkg_loader  # noqa: F401
import pytest
from _garage_pkg import door_sweep_store
from test_door_sweep_candidate import prepare, rig
from test_door_sweep_fixed import PLACEMENT, parked, second_frame
from test_door_sweep_identity import door_binding
from test_door_sweep_services import editor_entity, method
from test_door_sweep_store import MemoryStorage

STRATEGY = 'parked_20_v1'


def test_runtime_absence_does_not_enable_exit_or_revert_to_legacy_geometry():
    entity, fn, _ = editor_entity(options=door_binding() | {'exit_clearance_mode': 'sweep'})
    response = asyncio.run(fn(entity, prepare_candidate=False))
    status = response['exit_clearance']
    assert status['mode'] == 'sweep' and status['reason'] == 'runtime_unavailable'
    assert status['target'] is None and not status['permitted']
    assert response['safe_zone'] is None and not response['door_sweep']['confirmed']


async def preview(monkeypatch, zone=None):
    state = rig()
    state.entity.coordinator.config_entry.options['garage_bindings']['robot'] = door_binding()
    state.context['safe_zone'] = zone
    state.response_bytes = parked()
    candidate = await prepare(state)
    state.disk = MemoryStorage()

    def backend(hass, version, key):
        assert key == door_sweep_store.FIXED_REVIEW_KEY
        return state.disk

    monkeypatch.setattr(door_sweep_store, 'Store', backend)
    state.runtime = NS(_passage_lock=asyncio.Lock(), fixed_review=None)
    state.runtime.exit_review_allowed = lambda: state.runtime._passage_lock.locked()
    state.runtime.set_fixed_review = lambda record: setattr(state.runtime, 'fixed_review', record)
    state.entity.coordinator.garage_runtime = state.runtime
    state.writes = []
    state.entity.async_write_ha_state = lambda: state.writes.append(state.runtime.fixed_review)

    async def context(*, prepare_candidate):
        assert prepare_candidate is False
        return state.context

    state.entity.get_safe_zone_editor_context = context
    state.key = candidate['id']
    result = await method('async_preview_door_sweep')(
        state.entity, state.key, strategy=STRATEGY, **PLACEMENT)
    state.preview = result['door_sweep']
    assert state.preview['parked_candidate'] == candidate
    assert state.preview['image_data_url'] == state.context['door_sweep']['image_data_url']
    assert state.preview['strategy'] == STRATEGY and state.preview['can_confirm']
    assert state.preview.get('map_reference_reason') is None
    assert state.runtime.fixed_review is None and state.disk.saves == 0
    second_frame(state)
    return state


async def save(state, **changes):
    args = {'candidate_id': state.key, 'strategy': STRATEGY,
                'preview_revision': state.preview['preview_revision'], 'physical_checked': True,
                'image_entity_id': state.preview['image_entity_id']}
    await method('async_confirm_door_sweep')(state.entity, **(args | changes))


@pytest.mark.parametrize('zone', [None, {'min_x': 5000, 'min_y': 5000, 'max_x': 5100, 'max_y': 5100}])
def test_isolated_review_served_without_using_box(monkeypatch, zone):
    async def run():
        state = await preview(monkeypatch, zone)
        await save(state)
        review = state.runtime.fixed_review
        assert state.disk.value == {'robot': review}
        assert state.writes == [review]
        assert state.calls.count('map') == 1
        assert state.candidates.pending is None
        display = {'mode': 'sweep', 'permitted': False, 'geometry_valid': True,
                       'review_revision': review['physical_revision'], 'reason': 'verification_required'}
        state.runtime.exit_clearance = lambda: display
        entity, editor, _ = editor_entity(options=door_binding() | {'exit_clearance_mode': 'sweep'})
        entity.coordinator.garage_runtime = state.runtime
        result = await editor(entity, prepare_candidate=False)
        assert result['exit_clearance'] == display
        assert result['safe_zone'] is None
        assert result['door_sweep']['confirmed']
        assert result['door_sweep']['geometry'] == state.preview['geometry']
        assert result['door_sweep']['preview_revision'] == review['physical_revision']
        from custom_components.roborock_plus.vacuum import RoborockVacuum
        vacuum = object.__new__(RoborockVacuum)
        vacuum.coordinator = entity.coordinator
        assert vacuum.extra_state_attributes['exit_clearance'] == display
        state.runtime.fixed_review = {'reference': {}}
        broken = await editor(entity, prepare_candidate=False)
        assert broken['door_sweep']['reason'] == 'fixed_reference_invalid'
        assert not broken['door_sweep']['confirmed'] and not broken['exit_clearance']['permitted']
        assert broken['exit_clearance']['geometry_valid'] is False

    asyncio.run(run())


@pytest.mark.parametrize('defect', [
    'wrong_image', 'runtime_missing', 'locked', 'busy', 'revoked', 'bad_version',
    'swapped_strategy', 'storage_error', 'other_image', 'no_alignment', 'no_evidence',
])
def test_service_refuses_unsafe_draft(monkeypatch, defect):
    async def run():
        state = await preview(monkeypatch)
        runtime = state.runtime
        args = {}
        if defect == 'wrong_image':
            args['image_entity_id'] = 'image.someone_else'
        elif defect == 'runtime_missing':
            state.entity.coordinator.garage_runtime = None
        elif defect == 'locked':
            await runtime._passage_lock.acquire()
        elif defect == 'busy':
            runtime.exit_review_allowed = lambda: False
        elif defect == 'revoked':
            async def load():
                runtime.exit_review_allowed = lambda: False
            state.disk.async_load = load
        elif defect == 'bad_version':
            args['preview_revision'] = 'unrelated'
        elif defect == 'swapped_strategy':
            args['strategy'] = 'typo'
        elif defect == 'storage_error':
            state.disk.fail = True
        elif defect == 'other_image':
            from homeassistant.helpers import entity_registry as er
            state.entity.hass.data[er.DATA_REGISTRY].async_get_entity_id = lambda *_: 'image.replaced'
        elif defect == 'no_alignment':
            with pytest.raises(ValueError, match='alignment_confirmation_required'):
                await method('async_preview_door_sweep')(
                    state.entity, state.key, 0, 0, False, strategy=STRATEGY)
        elif defect == 'no_evidence':
            state.entity.coordinator.garage_position_sample = None
        async with asyncio.timeout(1):
            with pytest.raises((ValueError, OSError)):
                await save(state, **args)
        assert runtime.fixed_review is None and state.disk.value is None
        assert not state.writes

    asyncio.run(run())


def test_only_most_recent_strategy_can_be_saved(monkeypatch):
    async def run():
        from test_door_sweep_services import TEST_ZONE

        state = await preview(monkeypatch, TEST_ZONE)
        legacy = await method('async_preview_door_sweep')(state.entity, state.key, **PLACEMENT)
        assert legacy['door_sweep']['strategy'] is None
        assert state.candidates.last_preview is not None
        with pytest.raises(ValueError, match='preview_changed'):
            await save(state)
        await method('async_preview_door_sweep')(state.entity, state.key, strategy=STRATEGY, **PLACEMENT)
        assert state.candidates.last_preview is None
        assert not state.writes and state.disk.value is None

    asyncio.run(run())
