"""Exercise shipped service methods and pure preview/confirmation contracts."""
from __future__ import annotations

import ast
import asyncio
import importlib
import logging
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
import garage_pkg_loader  # noqa: F401

ROOT = Path(__file__).resolve().parents[1] / 'custom_components' / 'roborock_plus'


def context_module():
    assert (ROOT / 'door_sweep_context.py').exists(), 'door preview context not implemented'
    return importlib.import_module('_garage_pkg.door_sweep_context')


def method(name, **extra):
    """Compile the actual V1 method, avoiding unrelated HA platform imports."""
    tree = ast.parse((ROOT / 'vacuum.py').read_text(encoding='utf-8'))
    node = next((n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name), None)
    assert node is not None, f'{name} service not implemented'
    ns = {'Any': object, 'ServiceResponse': dict, 'HomeAssistantError': ValueError,
          'ServiceValidationError': ValueError, 'DOMAIN': 'roborock_plus',
          'DEFAULT_DOCK_X': 25500, 'DEFAULT_DOCK_Y': 25500,
          '_LOGGER': logging.getLogger(__name__), '__package__': '_garage_pkg', **extra}
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'vacuum.py', 'exec'), ns)
    return ns[name]


def test_dock_service_uses_real_map_marker():
    entity = NS(coordinator=NS(properties_api=NS(map_content=NS(map_data=NS(charger=NS(x=123, y=456))))))
    extra = {}
    if (ROOT / 'door_sweep_context.py').exists():
        extra['read_dock_position'] = context_module().read_dock_position
    assert asyncio.run(method('get_dock_position', **extra)(entity)) == {'x': 123.0, 'y': 456.0}


@pytest.mark.parametrize('charger', [None, NS(x=float('nan'), y=2), NS(x=True, y=2), NS(x=1, y=float('inf'))])
def test_dock_missing_or_invalid_is_not_default(charger):
    ctx = context_module()
    assert ctx.read_dock_position(NS(charger=charger)) is None


# A 50 mm native grid with a valid crop and projection, plus real V1 wall cells.
from test_door_sweep_map_reference import frame, image_block, position_block
from _garage_pkg.door_sweep_map_reference import build_wall_reference

META = dict(size=131*131, offset_x=-65, offset_y=-65, width=131, height=131, scale=1, rotation=0)
CALIBRATION = [
    {'vacuum': {'x': 0, 'y': 0}, 'map': {'x': 65, 'y': 65}},
    {'vacuum': {'x': 100, 'y': 0}, 'map': {'x': 67, 'y': 65}},
    {'vacuum': {'x': 0, 'y': 100}, 'map': {'x': 65, 'y': 63}},
]
TEST_ZONE = dict(min_x=-1000, max_x=3000, min_y=-1000, max_y=1000)


def parked_frame(point=(100, 20)):
    return frame(image_block(left=-65, top=-65, width=131, height=131),
                 position_block(1, (0, 0)), position_block(8, point), index=1)


def wall_reference():
    return {'map_flag': 0, 'map_added_at': 123,
            'walls': build_wall_reference(parked_frame(), {'x': 0, 'y': 0}, TEST_ZONE)}


def test_preview_revision_rejects_wrong_floor_device_or_geometry():
    ctx = context_module()
    source = dict(duid='robot', map_flag=0, map_index=1, dock={'x': 1, 'y': 2},
                  image_entity_id='image.robot_map', calibration=CALIBRATION,
                  image_meta={'rotation': 0}, parameters={'door_type': 'lift_up'})
    original = ctx.preview_revision(**source)
    for key, value in [('duid', 'other'), ('map_flag', 2), ('map_index', 2),
                       ('dock', {'x': 2, 'y': 2}), ('parameters', {'door_type': 'swing_single'})]:
        assert ctx.preview_revision(**{**source, key: value}) != original
    assert ctx.preview_revision(**source) == original


@pytest.mark.parametrize('points,valid', [(CALIBRATION, True), ([], False),
    ([{'vacuum': p['vacuum'], 'map': {'x': p['map']['x'], 'y': -p['map']['y']}} for p in CALIBRATION], False)])
def test_calibration_rejects_unknown_mirror(points, valid):
    assert context_module().calibration_is_supported(points) is valid


def test_confirmation_cannot_accept_wrong_preview_or_image():
    ctx = context_module()
    preview = {'can_confirm': True, 'preview_revision': 'new', 'image_entity_id': 'image.robot',
               'geometry': {}, 'available': True}
    for revision, image in [('old', 'image.robot'), ('new', 'image.other')]:
        with pytest.raises(ValueError, match='preview_changed'):
            ctx.validate_confirmation(preview, revision=revision, image_entity_id=image,
                                      parked_x=0, parked_y=0, physical_checked=True)
    with pytest.raises(ValueError, match='physical_check_required'):
        ctx.validate_confirmation(preview, revision='new', image_entity_id='image.robot',
                                  parked_x=0, parked_y=0, physical_checked=False)


def test_unverified_source_cannot_be_confirmed():
    ctx = context_module()
    with pytest.raises(ValueError, match='map_source_unverified'):
        ctx.validate_confirmation({'can_confirm': False, 'reason': 'map_source_unverified'},
                                  revision='x', image_entity_id='image.robot',
                                  parked_x=0, parked_y=0, physical_checked=True)


def binding():
    return dict(geometry_schema=2, parked_body_to_door_gap_mm=850,
                door_type='lift_up', door_heading_deg=0, dock_to_door_mm=1000,
                door_lateral_offset_mm=0, door_width_mm=500, door_panel_height_mm=400,
                door_sweep_side='outside', robot_diameter_mm=300, safety_margin_mm=50)


def preview(**overrides):
    ctx = context_module()
    values = dict(binding=binding(), duid='robot', map_flag=0,
                  map_data=NS(charger=NS(x=0, y=0), additional_parameters={'map_index': 1}),
                  image_entity_id='image.robot', calibration=CALIBRATION, image_meta=META,
                  bind_coordinates=True, map_reference=wall_reference(),
                  source_verified=True, zone=NS(min_x=-1000, max_x=3000, min_y=-1000, max_y=1000),
                  parked_position={'x': 0, 'y': 0}, image_snapshot_id='a' * 64,
                  placement={'heading_deg': 0, 'lateral_offset_mm': 0, 'alignment_confirmed': True})
    return ctx.build_preview(**{**values, **overrides})


def seed_candidate(entity, result, *, x=0, y=0):
    from _garage_pkg.door_sweep_candidate import get_candidates, prepare_preview
    from _garage_pkg.door_sweep_context import physical_binding_identity
    candidates = get_candidates(entity.coordinator)
    candidates.map_flag = 0
    b = binding()
    candidates.pending = {
        'candidate': {'id': 'candidate', 'x': x, 'y': y, 'source': 'robot_position'},
        'created': candidates.clock(), 'binding': b, 'binding_identity': physical_binding_identity(b),
        'duid': 'robot', 'map_flag': 0, 'image_entity_id': 'image.robot',
        'image_data_url': 'data:image/png;base64,fixture',
        'preview_inputs': dict(binding=b, duid='robot', map_flag=0,
            map_data=NS(charger=NS(x=0, y=0), additional_parameters={'map_index': 1}),
            image_entity_id='image.robot', calibration=CALIBRATION, image_meta=META, map_reference=wall_reference(),
            source_verified=True, zone=NS(min_x=-1000, max_x=3000, min_y=-1000, max_y=1000)),
    }
    live_environment(entity, candidates.pending['preview_inputs']['map_data'])
    return prepare_preview(entity, 'candidate', {'door_sweep': result},
                           heading_deg=0, lateral_offset_mm=0, alignment_confirmed=True)


def live_environment(entity, data, *, image_id='image.robot'):
    from homeassistant.helpers import entity_registry as er
    from _garage_pkg.safe_zone_store import STORAGE_KEY
    from _garage_pkg.safe_zone import SafeZone
    class Hass:
        def __init__(self):
            self.data = {}
    entity.hass = Hass()
    registry = NS(async_get_entity_id=lambda *args: image_id)
    zone = NS(value=NS(zone=SafeZone(min_x=-1000, max_x=3000, min_y=-1000, max_y=1000)))
    zone.get_loaded = lambda duid: zone.value
    entity.hass.data[er.DATA_REGISTRY] = registry
    entity.hass.data[STORAGE_KEY] = zone
    entity.hass.states = NS(get=lambda eid: NS(attributes={'entity_picture': '/image/current'}))
    entity._home_trait = NS(current_map_data=NS(map_flag=0, name='Home'),
        home_map_content={0: NS(raw_api_response=parked_frame())})
    entity.coordinator.duid_slug = 'robot'
    if not hasattr(entity.coordinator, 'properties_api'):
        entity.coordinator.properties_api = NS(map_content=NS())
    entity.coordinator.properties_api.maps = NS(current_map_info=NS(map_flag=0, add_time=123))
    entity.coordinator.properties_api.map_content.map_data = data
    entity.coordinator.properties_api.map_content.raw_api_response = parked_frame()
    data.calibration = lambda: CALIBRATION
    data.image = NS(as_dict=lambda: META)
    return zone, registry


def confirmation(result, *, point=None):
    return {**{key: result[key] for key in ('map_reference', 'passage_reference_version', 'reviewed_dock')},
            'revision': result['preview_revision'], 'geometry_schema': 2,
            'placement': {'heading_deg': 0, 'lateral_offset_mm': 0, 'alignment_confirmed': True},
            'parked_position': point or {'x': 0, 'y': 0}}


def test_preview_and_confirmation_keep_position_unverifiable():
    draft = preview()
    assert draft['can_confirm'] is True
    assert draft['status'] == 'draft'
    ready = preview(confirmation=confirmation(draft))
    assert ready['status'] == 'ready'
    assert ready['position_verifiable'] is False
    assert ready['geometry']['radius_mm'] == 200


def test_zone_check_includes_robot_radius_and_margin():
    result = preview(zone=NS(min_x=1000, max_x=1400, min_y=-250, max_y=250))
    assert result['can_confirm'] is False
    assert result['reason'] == 'zone_does_not_cover_sweep'


def test_cache_or_changed_configuration_does_not_stay_ready():
    draft = preview()
    record = confirmation(draft)
    cached = preview(source_verified=False, confirmation=record)
    assert cached['status'] != 'ready'
    assert cached['can_confirm'] is False
    changed = preview(binding={**binding(), 'parked_body_to_door_gap_mm': 1100}, confirmation=record)
    assert changed['status'] == 'invalid'
    assert changed['reason'] == 'geometry_confirmation_changed'


def test_confirmation_service_rejects_parked_machine_inside_sweep():
    ctx = context_module()
    bad_binding = {**binding(), 'parked_body_to_door_gap_mm': 0}
    result = preview(binding=bad_binding)
    assert result['reason'] == 'dock_inside_sweep'
    class Entity:
        coordinator = NS(duid='robot', config_entry=NS(options={'garage_bindings': {'robot': bad_binding}}))
        _status_trait = NS(state=NS(name='charging'), current_map=0)
        async def get_safe_zone_editor_context(self, *, prepare_candidate=True):
            return {'door_sweep': result}
    entity = Entity()
    from _garage_pkg.door_sweep_candidate import get_candidates, prepare_preview
    from _garage_pkg.door_sweep_context import physical_binding_identity
    candidates = get_candidates(entity.coordinator)
    candidates.map_flag = 0
    candidates.pending = {
        'candidate': {'id': 'candidate', 'x': 0, 'y': 0, 'source': 'robot_position'},
        'created': candidates.clock(), 'binding': bad_binding,
        'binding_identity': physical_binding_identity(bad_binding),
        'duid': 'robot', 'map_flag': 0, 'image_entity_id': 'image.robot',
        'image_data_url': 'data:image/png;base64,fixture',
        'preview_inputs': dict(binding=bad_binding, duid='robot', map_flag=0,
            map_data=NS(charger=NS(x=0, y=0), additional_parameters={'map_index': 1}),
            image_entity_id='image.robot', calibration=CALIBRATION, image_meta=META, map_reference=wall_reference(),
            source_verified=True, zone=NS(min_x=-1000, max_x=3000, min_y=-1000, max_y=1000)),
    }
    live_environment(entity, candidates.pending['preview_inputs']['map_data'])
    draft = prepare_preview(entity, 'candidate', {'door_sweep': result},
                            heading_deg=0, lateral_offset_mm=0, alignment_confirmed=True)
    assert draft['can_confirm'] is False and draft['reason'] == 'dock_inside_sweep'
    assert candidates.last_preview is None
    async def confirm():
        with pytest.raises(ValueError, match='preview_changed'):
            await method('async_confirm_door_sweep', validate_confirmation=ctx.validate_confirmation,
                         build_door_sweep=importlib.import_module('_garage_pkg.door_sweep').build_door_sweep)(
                entity, result['preview_revision'], 'image.robot', 'candidate', True)
    asyncio.run(confirm())


def editor_entity(*, discovered=True, map_read=True, raw_match=True, map_after=0,
                  confirmation_record=None, options=None):
    """Only external reads/storage are fixtures; execute shipped editor method."""
    ctx = context_module()
    calls = []
    class Status:
        current_map = 0
        state = NS(name='charging')
        async def refresh(self):
            calls.append('status')
            if calls.count('status') > 1:
                self.current_map = map_after
    data = NS(charger=NS(x=0, y=0), additional_parameters={'map_index': 1},
              calibration=lambda: CALIBRATION, image=NS(as_dict=lambda: META))
    content = NS(map_data=data, raw_api_response=parked_frame())
    class Home:
        _discovery_completed = discovered
        current_map_data = NS(map_flag=0, name='Home')
        home_map_content = {0: NS(raw_api_response=parked_frame() if raw_match else b'old')}
        async def refresh(self):
            assert discovered, 'initial discovery may change maps and must not run'
            calls.append('home')
    class ZoneStore:
        async def async_get(self, duid):
            from _garage_pkg.safe_zone import SafeZone
            return NS(zone=SafeZone(min_x=-1000, max_x=3000, min_y=-1000, max_y=1000))
    class ConfirmationStore:
        async def async_load(self):
            pass
        def get_loaded(self, duid):
            return confirmation_record
    registry = NS(async_get=lambda eid: NS(device_id='device'),
                  async_get_entity_id=lambda *a: 'image.robot_home')
    class Entity:
        entity_id = 'vacuum.robot'
        hass = NS(states=NS(get=lambda eid: NS(attributes={'entity_picture': '/image/current'})))
        coordinator = NS(duid='robot', duid_slug='robot', properties_api=NS(map_content=content),
                         config_entry=NS(entry_id='entry', options={'garage_bindings': {'robot': binding() if options is None else options}}),
                         note_map_position_sample=lambda: calls.append('read_complete'),
                         resolve_vacuum_position=lambda: NS(x=0, y=0, trusted=True, reason='docked_at_charger'))
        _status_trait = Status()
        _home_trait = Home()
        async def _async_try_refresh_map_content(self, trait):
            calls.append('map')
            return map_read
    fn = method('get_safe_zone_editor_context', RoborockException=RuntimeError,
                er=NS(async_get=lambda hass: registry), slugify=lambda text: text.lower(),
                get_safe_zone_store=lambda hass: ZoneStore(), get_door_sweep_store=lambda hass: ConfirmationStore(),
                read_dock_position=ctx.read_dock_position, build_preview=ctx.build_preview)
    return Entity(), fn, calls


def test_actual_editor_returns_real_dock_and_separate_geometry():
    entity, fn, calls = editor_entity()
    result = asyncio.run(fn(entity, prepare_candidate=False))
    assert result['dock_position'] == {'x': 0.0, 'y': 0.0}
    assert result['safe_zone'] == {'min_x': -1000, 'max_x': 3000, 'min_y': -1000, 'max_y': 1000}
    assert result['door_sweep']['source_available'] is True
    assert result['door_sweep']['can_confirm'] is False
    assert result['door_sweep']['reason'] == 'parked_candidate_required'
    assert result['door_sweep']['position_verifiable'] is False
    assert calls == ['status', 'map', 'read_complete', 'home', 'status']


def test_invalidated_saved_placement_remains_only_an_unconfirmed_suggestion():
    record = confirmation(preview())
    record['placement'] = {'heading_deg': 15, 'lateral_offset_mm': 40, 'alignment_confirmed': True}
    entity, fn, _ = editor_entity(confirmation_record=record,
        options={**binding(), 'parked_body_to_door_gap_mm': 900})
    sweep = asyncio.run(fn(entity, prepare_candidate=False))['door_sweep']
    assert sweep['placement_suggestion'] == {'heading_deg': 15, 'lateral_offset_mm': 40}
    assert sweep['placement_suggestion_source'] == 'saved_confirmation'
    assert sweep['can_confirm'] is False and sweep['confirmed'] is False
    assert sweep.get('draft_id') is None


@pytest.mark.parametrize('values,expected', [
    ({'door_heading_deg': 20, 'door_lateral_offset_mm': 45}, {'heading_deg': 20, 'lateral_offset_mm': 45}),
    ({'door_heading_deg': 20, 'door_lateral_offset_mm': float('nan')}, {'heading_deg': 20}),
    ({'door_heading_deg': True, 'door_lateral_offset_mm': 45}, {'lateral_offset_mm': 45}),
    ({'door_heading_deg': 360, 'door_lateral_offset_mm': float('inf')}, None),
])
def test_legacy_placement_suggestions_only_keep_legal_fields(values, expected):
    options = {key: value for key, value in binding().items() if key != 'geometry_schema'}
    options.update(values)
    entity, fn, _ = editor_entity(options=options)
    sweep = asyncio.run(fn(entity, prepare_candidate=False))['door_sweep']
    assert sweep['placement_suggestion'] == expected
    assert sweep['placement_suggestion_source'] == (None if expected is None else 'legacy_configuration')
    assert sweep['can_confirm'] is False and sweep['confirmed'] is False


@pytest.mark.parametrize('record', [
    {'geometry_schema': True, 'placement': {'heading_deg': 20, 'lateral_offset_mm': 45, 'alignment_confirmed': True}},
    {'geometry_schema': 2, 'placement': {'heading_deg': True, 'lateral_offset_mm': 45, 'alignment_confirmed': True}},
    {'geometry_schema': 2, 'placement': {'heading_deg': 20, 'lateral_offset_mm': float('nan'), 'alignment_confirmed': True}},
    {'geometry_schema': 2, 'placement': {'heading_deg': 20, 'lateral_offset_mm': 45, 'alignment_confirmed': False}},
])
def test_invalid_saved_placement_is_not_suggested(record):
    from _garage_pkg.door_sweep_candidate import placement_suggestion
    assert placement_suggestion({}, record) == (None, None)
    assert placement_suggestion({'door_lateral_offset_mm': 10}, record) == (
        {'lateral_offset_mm': 10}, 'legacy_configuration')


@pytest.mark.parametrize('options', [{'discovered': False}, {'map_read': False},
                                    {'raw_match': False}, {'map_after': 1}])
def test_actual_editor_does_not_confirm_discovery_cache_or_floor_race(options):
    entity, fn, _ = editor_entity(**options)
    result = asyncio.run(fn(entity, prepare_candidate=False))
    assert result['door_sweep']['available'] is False
    assert result['door_sweep']['can_confirm'] is False
    assert result['door_sweep']['reason'] == 'map_source_unverified'


def test_zone_suggestion_uses_dock_from_refreshed_map():
    ctx = context_module()
    from _garage_pkg.safe_zone import suggest_safe_zone
    class Map:
        map_data = NS(charger=NS(x=0, y=0), image=None)
        async def refresh(self):
            self.map_data = NS(charger=NS(x=1000, y=2000), image=None)
    class Entity:
        entity_id = 'vacuum.robot'
        coordinator = NS(properties_api=NS(map_content=Map()))
        async def get_dock_position(self):
            return ctx.read_dock_position(self.coordinator.properties_api.map_content.map_data)
    result = asyncio.run(method('get_safe_zone_suggestion', suggest_safe_zone=suggest_safe_zone,
                                RoborockException=RuntimeError)(Entity(), 'north', 1000, 500, 100))
    assert (result['dock_x'], result['dock_y']) == (1000, 2000)


def test_confirmation_service_only_saves_calibration_record():
    ctx = context_module()
    result = preview()
    saves = []
    class Store:
        async def async_confirm(self, *args, validate, **metadata):
            validate()
            saves.append((args, metadata))
    class Entity:
        # Deliberately has no device service dispatcher or reload method.
        hass = object()
        coordinator = NS(duid='robot', config_entry=NS(options={'garage_bindings': {'robot': binding()}}))
        _status_trait = NS(state=NS(name='charging'), current_map=0)
        async def get_safe_zone_editor_context(self, *, prepare_candidate=True):
            return {'door_sweep': result}
    fn = method('async_confirm_door_sweep', validate_confirmation=ctx.validate_confirmation,
                build_door_sweep=importlib.import_module('_garage_pkg.door_sweep').build_door_sweep,
                get_door_sweep_store=lambda hass: Store())
    entity = Entity()
    draft = seed_candidate(entity, result)
    asyncio.run(fn(entity, draft['preview_revision'], 'image.robot', 'candidate', True))
    assert saves == [(('robot', draft['preview_revision'], {'x': 0, 'y': 0}),
                      {**{key: draft[key] for key in ('map_reference', 'passage_reference_version', 'reviewed_dock')},
                       'geometry_schema': 2, 'placement': draft['placement'],
                       'return_wall_reference': None})]


def test_unsafe_parked_record_cannot_be_restored_as_ready():
    options = {**binding(), 'parked_body_to_door_gap_mm': 0}
    result = preview(binding=options)
    unsafe = preview(binding=options, confirmation=confirmation(result))
    assert unsafe['status'] != 'ready'
    assert unsafe['confirmed'] is False
    assert unsafe['reason'] == 'dock_inside_sweep'
