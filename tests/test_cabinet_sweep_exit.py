"""Ordinary controlled exit with a reviewed cabinet and no hand-drawn zone."""
import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest

from garage_verified import GaragePositionSample, publish_frame
from _garage_pkg.door_sweep_store import STORAGE_KEY
from _garage_pkg.v1_map_access import frame_id
from _garage_pkg.garage_door import GarageControlError
from test_garage_post_pause_map import setup


def cabinet(monkeypatch, point=(1700, 0), state='idle'):
    rig = setup(monkeypatch, point=point)
    rt = rig.runtime
    # The shared return fixture normally supplies simulated braking feedback.
    rt.controller.close_protection = None
    for binding in (rt.binding, rt.controller.binding, rt.entry.options['garage_bindings']['robot']):
        binding.update(controlled_exit_enabled=True, controlled_exit_distance_mm=100,
                       controlled_exit_timeout_seconds=120)
    rt.hass.data[STORAGE_KEY].for_motion = lambda duid: dict(rig.record)
    rt._zone_provider = lambda: None
    c = rt.coordinator
    stamp = datetime.fromtimestamp(rt.utc(), UTC)
    c.garage_status_sample = dict(sampled_at=stamp, request_started_at=stamp, state=state,
                                  in_cleaning=0, in_returning=0)
    c.resolve_vacuum_position = lambda: NS(x=point[0], y=point[1], trusted=True)
    publish_frame(c, GaragePositionSample(1, stamp, stamp, frame_id(rig.response_bytes),
                                          'robot', 0, state, *point, 0, 0))
    rt.controller.robot = rt.robot_observation()
    return rig


def test_reviewed_heading_and_expanded_edge_replace_rectangle(monkeypatch):
    rt = cabinet(monkeypatch).runtime
    for zone in (None, NS(min_x=-5000, max_x=5000, min_y=-5000, max_y=5000)):
        rt._zone_provider = lambda: zone
        attributes = rt.exit_target_attributes()
        assert attributes.get('controlled_exit_target') == [1700, 0], attributes
        assert rt.robot_observation().outside_danger_zone is True
        assert rt.departure_distance_mm() == pytest.approx(100)
    assert rt._docked_clearance() == 'dock_clearance_unverified'
    with pytest.raises(GarageControlError, match='close_protection_unverified'):
        rt.controller.protection_age()


@pytest.mark.parametrize('point,outside', [
    ((0, 0), False), ((500, 2000), False), ((1599, 0), False),
    ((1600, 0), False), ((1601, 0), True),
])
def test_whole_body_must_pass_outer_edge(monkeypatch, point, outside):
    rt = cabinet(monkeypatch, point).runtime
    assert rt.controller.robot.outside_danger_zone is outside
    assert rt.controller.controlled_exit_arrived((1700, 0)) is outside


def test_goto_still_in_motion(monkeypatch):
    rt = cabinet(monkeypatch, state='going_to_target').runtime
    assert rt.controller.robot.outside_danger_zone is True
    assert not rt.controller.controlled_exit_arrived((1700, 0))


@pytest.mark.parametrize('change', ['floor', 'revision', 'missing', 'stale', 'frame'])
def test_no_rectangle_fallback(monkeypatch, change):
    rig = cabinet(monkeypatch)
    rt = rig.runtime
    rt._zone_provider = lambda: NS(min_x=-100, max_x=100, min_y=-100, max_y=100)
    if change == 'floor':
        rt.coordinator.properties_api.status.current_map = 1
    elif change == 'revision':
        rig.record['revision'] = '0' * 64
    elif change == 'missing':
        rig.record.clear()
    elif change == 'stale':
        rt.coordinator.last_update_success = False
    else:
        rig.trait.raw_api_response = rig.response_bytes + b'x'
    rt.controller.robot = rt.robot_observation()
    assert rt.controller.robot.outside_danger_zone is None
    with pytest.raises(GarageControlError):
        rt._controlled_exit_settings()


def test_new_cabinet_calibration_without_rectangle():
    from test_door_sweep_candidate import rig, prepare, preview_service
    state = rig()
    state.context['safe_zone'] = None
    draft = asyncio.run(preview_service(state, asyncio.run(prepare(state))))
    assert draft['can_confirm'], draft


def test_reuse_only_geometry_not_permission(monkeypatch):
    rig = cabinet(monkeypatch)
    rt = rig.runtime
    sweep = rt._confirmed_return_sweep(rig.record)
    rt.binding['controlled_exit_distance_mm'] = 150
    assert rt._controlled_exit_settings()['x'] == 1750
    assert rt._confirmed_return_sweep(rig.record) is sweep
    rig.record['placement']['heading_deg'] = 180
    assert rt.robot_observation().outside_danger_zone is None
    with pytest.raises(GarageControlError, match='geometry_confirmation_changed'):
        rt._controlled_exit_settings()


def test_recompute_on_physical_change():
    from test_cabinet_projection import door
    sweep = door()
    assert door() is sweep
    assert door(heading=90).forward != sweep.forward
    assert door(lateral=10) is not sweep
    assert door(safety_margin_mm=60).outside_clearance_mm == sweep.outside_clearance_mm + 10
    assert door(robot_diameter_mm=360).outside_clearance_mm == sweep.outside_clearance_mm + 5
