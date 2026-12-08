"""The saved physical cabinet survives display zoom and dock drift."""
import asyncio
from copy import deepcopy
from struct import pack

import pytest
from roborock.map.map_parser import MapParser, MapParserConfig

from test_door_sweep_candidate import prepare, preview_service, rig
from test_door_sweep_map_reference import frame, image_block
from test_door_sweep_reference_flow import map_info
from test_door_sweep_services import context_module, method, preview, wall_reference
from test_door_sweep_store import MemoryStorage, module


def test_saved_cabinet_survives_zoom_and_reports_physical_changes(monkeypatch):
    state = rig()
    raw = frame(image_block(left=-65, top=-65, width=131, height=131),
                pack('<HHIiii', 1, 8, 12, 0, 0, 0), pack('<HHIiii', 8, 8, 12, 100, 20, 0))
    map_info(state.entity.coordinator.properties_api)
    state.response_bytes = state.trait.raw_api_response = raw
    state.entity._home_trait.home_map_content[0].raw_api_response = raw
    backend = MemoryStorage()
    monkeypatch.setattr(module(), 'Store', lambda *a: backend)
    store = module().DoorSweepStore(state.entity.hass)

    def render(scale):
        parsed = MapParser(MapParserConfig(map_scale=scale, drawables=[])).parse(raw)
        state.trait.map_data = state.data = parsed.map_data
        state.image_content = parsed.image_content
        return dict(map_data=state.data, calibration=state.data.calibration(),
                    image_meta=state.data.image.as_dict())

    async def exercise():
        original = render(2)
        state.context['door_sweep'] = preview(**original)
        candidate = await prepare(state)
        draft = await preview_service(state, candidate)
        confirm = method('async_confirm_door_sweep', validate_confirmation=context_module().validate_confirmation,
                         get_door_sweep_store=lambda _: store)

        await confirm(state.entity, draft['preview_revision'], draft['image_entity_id'],
                      candidate['id'], True)
        reread = module().DoorSweepStore(state.entity.hass)
        await reread.async_load()
        record = reread.get_loaded('robot')
        changed = render(3)
        ready = preview(**changed, confirmation=record)
        assert ready['status'] == 'ready', ready['reason']
        assert ready['preview_revision'] == draft['preview_revision']
        assert record['passage_reference_version'] == 3
        assert record['reviewed_dock'] == {'x': 0, 'y': 0}

        state.data.charger.x += 1
        state.data.charger.y -= 11
        state.data.additional_parameters['map_index'] += 7
        current = preview(**changed, confirmation=record)
        assert current['confirmed'] and current['configuration_confirmed']
        assert current['geometry'] == ready['geometry']
        assert current['reviewed_dock'] == record['reviewed_dock']
        assert current['dock_position'] == {'x': 1, 'y': -11}

        old = {key: value for key, value in record.items()
               if key not in ('passage_reference_version', 'reviewed_dock')}
        assert preview(**original, confirmation=old)['reason'] == 'door_reference_review_required'

        altered = deepcopy(record)
        altered['reviewed_dock']['x'] += 1
        assert preview(**changed, confirmation=altered)['reason'] == 'geometry_confirmation_changed'

        modified = {**draft['parameters'], 'safety_margin_mm': 49}
        assert not preview(**changed, binding=modified, confirmation=record)['configuration_confirmed']

        with pytest.raises(ValueError, match='map_reference_invalid'):
            await reread.async_confirm('robot', 'legacy', record['parked_position'], geometry_schema=2,
                                       map_reference=record.get('map_reference'))
        assert reread.get_loaded('robot') == record

    asyncio.run(exercise())


@pytest.mark.parametrize(('inputs', 'reason'), [
    ({'map_reference': None}, 'map_reference_required'),
    ({'map_reference': {**wall_reference(), 'map_added_at': None}}, 'map_reference_generation_unverified'),
    ({'calibration': []}, 'map_calibration_unverified'),
])
def test_new_draft_requires_verifiable_projection_and_walls(inputs, reason):
    draft = preview(**inputs)
    assert not draft['can_confirm']
    assert draft['reason'] == reason
