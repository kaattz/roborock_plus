"""PRV3 confirmation binds strictly to the 5 physical collision inputs.

Editing runtime-only settings (exit distance, timeouts, task_door_mode,
feedback mode/contacts, safe zone) must not lock out a confirmed physical door.
Existing PRV2 records remain readable for zero-recalibration upgrade.
"""
import asyncio
from copy import deepcopy

import pytest

from test_door_sweep_services import binding, confirmation, context_module, preview


def door_binding(**changes):
    return {
        **binding(),
        'cover_entity_id': 'cover.garage',
        'open_source': 'contact', 'close_source': 'contact',
        'open_contact': 'binary_sensor.open', 'open_contact_state': 'off',
        'close_contact': 'binary_sensor.closed', 'close_contact_state': 'off',
        **changes,
    }


@pytest.mark.parametrize('change', [
    {'cover_entity_id': 'cover.other'},
    {'door_type': 'swing_single', 'door_leaf_width_mm': 500, 'door_hinge_side': 'left'},
    {'door_width_mm': 520},
    {'door_panel_height_mm': 420},
    {'door_sweep_side': 'inside'},
    {'parked_body_to_door_gap_mm': 860},
    {'robot_diameter_mm': 350},
    {'safety_margin_mm': 80},
])
def test_physical_door_or_geometry_change_invalidates_confirmation(change):
    original = preview(binding=door_binding())
    record = confirmation(original)
    changed = preview(binding=door_binding(**change), confirmation=record)
    assert changed['status'] == 'invalid'
    assert changed['reason'] == 'geometry_confirmation_changed'


def test_floor_change_invalidates_confirmation():
    original = preview(binding=door_binding(), map_flag=0)
    record = confirmation(original)
    changed = preview(binding=door_binding(), map_flag=1, confirmation=record)
    assert changed['status'] == 'invalid'
    assert changed['reason'] == 'map_reference_floor_changed'


@pytest.mark.parametrize('change', [
    {'task_door_mode': 'after_exit'},
    {'close_permission_entity': 'input_boolean.close_allowed'},
    {'controlled_exit_distance_mm': 700},
    {'controlled_exit_timeout_seconds': 90},
    {'operation_timeout_seconds': 60},
    {'contact_settle_seconds': 10},
    {'open_contact': 'binary_sensor.other_open'},
    {'close_contact': 'binary_sensor.other_closed'},
    {'open_contact_state': 'on'},
    {'open_source': 'timed', 'close_source': 'timed',
     'open_travel_seconds': 35, 'close_travel_seconds': 35,
     'travel_margin_seconds': 10, 'allow_estimated': True},
    {'open_source': 'position', 'close_source': 'position',
     'position_kind': 'measured', 'open_position': 95,
     'close_position': 5, 'position_settle_seconds': 2},
])
def test_non_physical_options_do_not_invalidate_v3_confirmation(change):
    original = preview(binding=door_binding())
    record = confirmation(original)
    assert record['passage_reference_version'] == 3
    changed = preview(binding=door_binding(**change), confirmation=record)
    assert changed['status'] == 'ready'
    assert changed['confirmed'] is True


def test_safe_zone_edit_does_not_invalidate_v3_confirmation():
    from types import SimpleNamespace as NS
    original = preview(binding=door_binding())
    record = confirmation(original)
    moved_zone = NS(min_x=-500, max_x=500, min_y=-500, max_y=500)
    changed = preview(binding=door_binding(), zone=moved_zone, confirmation=record)
    assert changed['status'] == 'ready'
    assert changed['confirmed'] is True


def test_equivalent_numeric_physical_values_produce_same_revision():
    base = door_binding(door_width_mm=500, safety_margin_mm=50)
    equivalent = door_binding(door_width_mm=500.0, safety_margin_mm=50.0)
    assert preview(binding=base)['preview_revision'] == preview(binding=equivalent)['preview_revision']


def test_existing_v2_confirmation_remains_ready_without_recalibration():
    """Production PRV2 records (with source_revision/snapshot/coordinate_revision) stay valid."""
    from types import SimpleNamespace as NS
    ctx = context_module()
    b = door_binding()
    zone = NS(min_x=-1000, max_x=3000, min_y=-1000, max_y=1000)
    base = preview(binding=b, zone=zone)
    v2_record = {
        'geometry_schema': 2,
        'passage_reference_version': 2,
        'source_revision': '1' * 64,
        'image_snapshot_id': 'a' * 64,
        'coordinate_revision': '2' * 64,
        'parked_position': base['parked_position'],
        'placement': base['placement'],
        'reviewed_dock': base['reviewed_dock'],
        'map_reference': deepcopy(base['map_reference']),
    }
    v2_record['revision'] = ctx._legacy_v2_revision(
        binding=b, confirmation=v2_record, duid='robot',
        image_entity_id='image.robot', zone=zone,
        parked=v2_record['parked_position'], placement=v2_record['placement'],
        parameters=base['geometry']['parameters'], map_reference=v2_record['map_reference'],
    )
    checked = preview(binding=b, zone=zone, confirmation=v2_record)
    assert checked['status'] == 'ready'
    assert checked['confirmed'] is True
    sweep = ctx.build_confirmed_passage_sweep(
        binding=b, confirmation=v2_record, duid='robot', map_flag=0,
        image_entity_id='image.robot', zone=zone,
    )
    assert sweep.as_dict()['center'] == base['geometry']['center']
    # Tampering cover_entity_id or image_snapshot_id still blocks v2 records.
    assert preview(binding=door_binding(cover_entity_id='cover.other'),
                   zone=zone, confirmation=v2_record)['reason'] == 'geometry_confirmation_changed'
    bad_snap = {**v2_record, 'image_snapshot_id': 'invalid'}
    assert preview(binding=b, zone=zone, confirmation=bad_snap)['reason'] == 'image_snapshot_required'


def test_reloaded_runtime_cannot_open_another_door_using_old_confirmation(monkeypatch):
    from test_garage_post_pause_map import setup
    from _garage_pkg.garage_runtime import GarageRuntime
    rig = setup(monkeypatch)
    previous = rig.runtime
    new_binding = {**previous.binding, 'cover_entity_id': 'cover.other'}
    previous.entry.options['garage_bindings']['robot'] = new_binding
    old_states = previous.hass.states

    class States:
        def get(self, entity_id):
            return old_states.get('cover.garage' if entity_id == 'cover.other' else entity_id)

    previous.hass.states = States()
    reloaded = GarageRuntime(previous.hass, previous.coordinator, new_binding,
                             zone_provider=previous._zone_provider,
                             clock=previous.clock, utc=previous.utc)
    reloaded.controller.sleep = previous.controller.sleep
    asyncio.run(reloaded._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert reloaded.controller.last_error == 'geometry_confirmation_changed'
