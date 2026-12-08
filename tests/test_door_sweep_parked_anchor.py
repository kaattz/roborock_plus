"""Schema 2 uses a reviewed parked center, never a moving robot or charger."""
from types import SimpleNamespace as NS
import math

import pytest
import garage_pkg_loader  # noqa: F401
from _garage_pkg import door_sweep, door_sweep_context as context, garage_config


def binding(**changes):
    return dict(geometry_schema=2, door_type='lift_up', parked_body_to_door_gap_mm=850,
                door_width_mm=500, door_panel_height_mm=400, door_sweep_side='outside',
                robot_diameter_mm=300, safety_margin_mm=50, **changes)


PLACEMENT = dict(heading_deg=0, lateral_offset_mm=0, alignment_confirmed=True)
PARKED = dict(x=20, y=30)
from test_door_sweep_services import CALIBRATION, META, wall_reference


def build(values=None, placement=None):
    fn = getattr(door_sweep, 'build_parked_door_sweep', None)
    assert callable(fn), 'parked center geometry not implemented'
    return fn(values or binding(), PARKED, placement or PLACEMENT)


def preview(**changes):
    data = NS(charger=NS(x=-20, y=-30), vacuum_position=NS(x=4000, y=4000),
              additional_parameters={'map_index': 1})
    params = dict(binding=binding(), duid='r', map_flag=0, map_data=data,
                  image_entity_id='image.r', calibration=CALIBRATION, image_meta=META, bind_coordinates=True, map_reference=wall_reference(),
                  source_verified=True, zone=NS(min_x=-3000, max_x=3000, min_y=-3000, max_y=3000),
                  parked_position=PARKED, placement=PLACEMENT, image_snapshot_id='a' * 64)
    return context.build_preview(**{**params, **changes})


def record(value):
    return dict(**{k:value[k] for k in ('map_reference','passage_reference_version','reviewed_dock')},
                geometry_schema=2, revision=value['preview_revision'],
                parked_position=PARKED, placement=PLACEMENT)


def test_gap_plus_actual_radius_positions_door_from_parked_center():
    sweep = build()
    assert sweep.as_dict()['center'] == {'x': 1020.0, 'y': 30.0}
    assert sweep.radius_mm == 200


def test_margin_never_moves_the_door():
    original = build()
    more = build({**binding(), 'safety_margin_mm': 150})
    assert more.as_dict()['center'] == original.as_dict()['center']
    assert more.radius_mm == original.radius_mm + 100


@pytest.mark.parametrize('heading', [0, 90, 180, 270, 37])
def test_heading_and_lateral_offset_use_native_right_basis(heading):
    placement = {**PLACEMENT, 'heading_deg': heading, 'lateral_offset_mm': 80}
    sweep = build(placement=placement)
    theta = math.radians(heading)
    assert sweep.as_dict()['center']['x'] == pytest.approx(20 + 1000*math.cos(theta) + 80*math.sin(theta))
    assert sweep.as_dict()['center']['y'] == pytest.approx(30 + 1000*math.sin(theta) - 80*math.cos(theta))


@pytest.mark.parametrize('gap', [-1, True, None, float('nan'), float('inf'), '850'])
def test_invalid_gap_rejected(gap):
    with pytest.raises(garage_config.DoorSweepError):
        build({**binding(), 'parked_body_to_door_gap_mm': gap})


def test_zero_gap_parses_but_collision_blocks_confirmation():
    value = {**binding(), 'parked_body_to_door_gap_mm': 0}
    assert build(value).hits(**PARKED)
    result = preview(binding=value)
    assert result['can_confirm'] is False
    assert result['reason'] == 'dock_inside_sweep'


@pytest.mark.parametrize('schema', [None, 1, 3, True, 2.0])
def test_schema_two_does_not_accept_old_or_future_schema(schema):
    value = {**binding(), 'geometry_schema': schema}
    if schema is None:
        value.pop('geometry_schema')
    with pytest.raises(garage_config.DoorSweepError):
        build(value)


def test_placement_requires_explicit_alignment_confirmation():
    with pytest.raises(garage_config.DoorSweepError, match='alignment_confirmation_required'):
        build(placement={**PLACEMENT, 'alignment_confirmed': False})


def test_source_available_without_door_dimensions_or_parked_anchor():
    result = preview(binding={'geometry_schema': 2}, parked_position=None, placement=None)
    assert result['source_available'] is True
    assert result['can_confirm'] is False


def test_physical_revision_independent_of_live_robot_position_and_bound_to_cover():
    first = preview(binding=binding(cover_entity_id='cover.garage'))
    second = preview(binding=binding(cover_entity_id='cover.garage'),
                     map_data=NS(charger=NS(x=-20, y=-30), vacuum_position=NS(x=100, y=200),
                                 additional_parameters={'map_index': 2}))
    assert first['preview_revision'] == second['preview_revision']
    changed = preview(binding=binding(cover_entity_id='cover.changed'))
    assert changed['preview_revision'] != first['preview_revision']


def test_committed_fixed_anchor_ignores_current_robot_position():
    draft = preview()
    stored = record(draft)
    runtime = preview(parked_position=None, placement=None, confirmation=stored)
    assert runtime['status'] == 'ready'
    assert runtime['geometry']['center'] == draft['geometry']['center']
    moved = preview(parked_position=None, placement=None, confirmation=stored,
                    map_data=NS(charger=NS(x=-20, y=-30), vacuum_position=NS(x=500, y=600),
                                additional_parameters={'map_index': 1}))
    assert moved['status'] == 'ready'
    assert moved['preview_revision'] == draft['preview_revision']


def test_legacy_confirmation_never_grants_schema_two_permission():
    draft = preview()
    result = preview(confirmation={'revision': draft['preview_revision'], 'parked_position': PARKED})
    assert result['confirmed'] is False
    assert result['reason'] == 'geometry_calibration_update_required'


def test_missing_anchor_is_not_replaced_by_charger_or_current_robot():
    result = preview(parked_position=None, placement=None)
    assert result['can_confirm'] is False
    assert result['geometry'] is None


def test_source_or_placement_change_invalidates_commit():
    stored = record(preview())
    changed = preview(binding={**binding(), 'parked_body_to_door_gap_mm': 851}, confirmation=stored)
    assert changed['status'] == 'invalid'
    assert changed['reason'] == 'geometry_confirmation_changed'
    changed = preview(confirmation={**stored, 'placement': {**PLACEMENT, 'heading_deg': 90}},
                      parked_position=None, placement=None)
    assert changed['status'] == 'invalid'


def test_reopening_editor_draft_does_not_overwrite_committed_anchor():
    stored = record(preview())
    result = preview(confirmation=stored, parked_position={'x': 500, 'y': 500})
    assert result['status'] == 'ready'
    assert result['parked_position'] == PARKED
