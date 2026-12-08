"""The return gate uses reviewed parked geometry, never a moving map anchor."""
import asyncio

import pytest

from test_garage_post_pause_map import setup


@pytest.mark.parametrize('snapshot_id', [None, '', 'old-image', True])
def test_legacy_v2_confirmation_without_bound_image_never_opens(monkeypatch, snapshot_id):
    rig = setup(monkeypatch)
    rig.record['passage_reference_version'] = 2
    if snapshot_id is None:
        rig.record.pop('image_snapshot_id', None)
    else:
        rig.record['image_snapshot_id'] = snapshot_id
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.held_at_door
    assert rig.runtime.controller.last_error == 'image_snapshot_required'


@pytest.mark.parametrize('schema', [None, 1, 3, True])
def test_old_or_unknown_geometry_record_never_authorizes_return(monkeypatch, schema):
    rig = setup(monkeypatch)
    if schema is None:
        rig.record.pop('geometry_schema', None)
    else:
        rig.record['geometry_schema'] = schema
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.held_at_door
    assert rig.runtime.controller.last_error == 'geometry_calibration_update_required'


@pytest.mark.parametrize('field, value, reason', [
    ('geometry_schema', True, 'geometry_calibration_update_required'),
    ('passage_reference_version', None, 'door_reference_review_required'),
])
def test_old_record_is_not_shown_as_confirmed_in_zones(field, value, reason):
    from test_door_sweep_services import confirmation, preview

    record = confirmation(preview())
    if value is None:
        del record[field]
    else:
        record[field] = value
    status = preview(confirmation=record)
    assert status['confirmed'] is False and status['reason'] == reason


@pytest.mark.parametrize('point,dangerous', [((1100, 0), False), ((1700, 0), True)])
def test_return_collision_uses_reviewed_center_not_charger(monkeypatch, point, dangerous):
    # Parked P differs from charger by 600mm. The door plane is x=1600;
    # using charger would instead put it at x=1000 and invert these decisions.
    rig = setup(monkeypatch, point=point, parked=(600, 0))
    asyncio.run(rig.runtime._handle_return())
    expected = ['robot:app_pause'] if dangerous else ['robot:app_pause', 'open_cover', 'robot:app_resume']
    assert rig.robot.events == expected
    assert rig.runtime.controller.held_at_door is dangerous
    if dangerous:
        assert rig.runtime.controller.last_error == 'robot_in_door_sweep'


def test_live_position_changes_do_not_move_reviewed_door(monkeypatch):
    rig = setup(monkeypatch, point=(1700, 0), parked=(600, 0))
    centers = []
    for position in ((-1000, 0), (0, 1000), (2000, -500)):
        rig.trait.map_data = rig.map_at(position)
        centers.append(rig.runtime._confirmed_return_sweep(rig.record).as_dict()['center'])
    assert centers == [{'x': 1600.0, 'y': 0.0}] * 3
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.last_error == 'robot_in_door_sweep'


@pytest.mark.parametrize('field', ['parked_position', 'placement', 'reviewed_dock', 'map_reference'])
def test_missing_reviewed_anchor_data_never_opens(monkeypatch, field):
    rig = setup(monkeypatch)
    rig.record.pop(field)
    asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ['robot:app_pause']
    assert rig.runtime.controller.held_at_door
