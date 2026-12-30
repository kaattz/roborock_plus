"""Door geometry options use the real OptionsFlow class and existing selectors."""
import asyncio
import json
from pathlib import Path

from test_options_ui import _options_handler, _valid_garage

ROOT = Path(__file__).resolve().parents[1]


def flow(kind=None):
    handler = _options_handler()
    handler._garage_duid = 'robot-a'
    handler._garage_draft = _valid_garage()
    if kind:
        handler._garage_draft['door_type'] = kind
    return handler


def fields(page):
    return {marker.key: (marker, selector) for marker, selector in page['data_schema'].items()}


def test_unconfigured_options_do_not_invent_physical_dimensions():
    page = fields(flow()._garage_form('garage_geometry'))
    assert 'door_type' in page
    assert 'robot_diameter_mm' not in page


def test_changing_door_type_displays_its_fields_before_save():
    handler = flow()
    page = asyncio.run(handler.async_step_garage_geometry({'door_type': 'lift_up'}))
    assert page['type'] == 'form'
    visible = fields(page)
    assert 'door_panel_height_mm' in visible
    assert 'door_leaf_width_mm' not in visible
    assert 'garage_bindings' not in handler.options


def test_geometry_dimensions_have_units_and_no_implicit_measurements():
    visible = fields(flow('swing_single')._garage_form('garage_geometry'))
    for key in ('door_width_mm', 'parked_body_to_door_gap_mm', 'robot_diameter_mm', 'door_leaf_width_mm'):
        marker, selector = visible[key]
        assert marker.default is None, key
        assert selector['unit_of_measurement'] == 'mm', key
    assert visible['safety_margin_mm'][0].default == 100
    assert 'door_heading_deg' not in visible
    assert 'door_lateral_offset_mm' not in visible
    assert 'door_hinge_side' in visible
    assert 'door_panel_height_mm' not in visible


def test_double_doors_request_both_leaves_and_preserve_partial_draft():
    handler = flow('swing_double')
    visible = fields(handler._garage_form('garage_geometry'))
    assert 'door_left_leaf_width_mm' in visible
    assert 'door_right_leaf_width_mm' in visible
    assert 'door_leaf_width_mm' not in visible
    result = asyncio.run(handler.async_step_garage_geometry({'door_width_mm': 700}))
    assert result['type'] == 'create_entry'
    assert result['data'] is None
    binding = handler.config_entry.options['garage_bindings']['robot-a']
    assert binding['door_width_mm'] == 700
    assert 'door_left_leaf_width_mm' not in binding


def test_door_translations_explain_unverifiable_position_and_measurements():
    for name in ('strings.json', 'translations/en.json', 'translations/zh-Hans.json'):
        data = json.loads((ROOT / 'custom_components/roborock_plus' / name).read_text(encoding='utf-8'))
        step = data['options']['step']['garage_geometry']
        for key in ('door_type', 'door_width_mm', 'parked_body_to_door_gap_mm', 'robot_diameter_mm', 'safety_margin_mm'):
            assert key in step['data'] and key in step['data_description'], (name, key)
        assert 'position_unverifiable' in step['description']
        assert 'held_at_door' in data['entity']['sensor']['garage_phase']['state']
        for service in ('preview_door_sweep', 'confirm_door_sweep'):
            assert 'image_snapshot_id' in data['services'][service]['fields'], (name, service)
