"""Projection from the real, calibrated cabinet boundary."""
import math


import garage_pkg_loader  # noqa: F401
import pytest
from _garage_pkg.door_sweep import build_parked_door_sweep, project_exit

P = (25683, 28161)


def door(*, heading=0, lateral=0, **dimensions):
    binding = {
        "geometry_schema": 2, "door_type": "swing_single", "door_sweep_side": "outside",
        "door_hinge_side": "left", "door_width_mm": 600, "door_leaf_width_mm": 600,
        "parked_body_to_door_gap_mm": 80, "robot_diameter_mm": 350, "safety_margin_mm": 50,
    }
    return build_parked_door_sweep(
        {**binding, **dimensions}, P,
        {"heading_deg": heading, "lateral_offset_mm": lateral, "alignment_confirmed": True},
    )


@pytest.mark.parametrize(("dimensions", "travel"), [
    ({}, 1281),
    ({"door_hinge_side": "right"}, 1281),
    ({"door_sweep_side": "inside"}, 681),
    ({"door_type": "swing_double", "door_left_leaf_width_mm": 250,
      "door_right_leaf_width_mm": 350, "door_sweep_side": "both"}, 1031),
    ({"door_type": "lift_up", "door_panel_height_mm": 730}, 1411),
    ({"safety_margin_mm": 75}, 1306),
])
def test_projected_waypoint_includes_full_body_and_buffer(dimensions, travel):
    sweep = door(**dimensions)
    point, distance = project_exit(sweep, 201)
    assert point == (P[0] + travel, P[1])
    assert distance == travel
    assert sweep.outside_clearance_mm == travel - 255 - 201
    assert sweep.past_exit(*point)
    tangent, _ = project_exit(sweep, 0)
    assert not sweep.past_exit(*tangent)


def test_tangency_counts_as_collision():
    sweep = door(door_type="lift_up", door_panel_height_mm=400)
    x, y = P[0] + 255 + 400 + 225 + 20, P[1]
    assert sweep.hits(x, y, uncertainty_mm=20)
    assert not sweep.hits(x + 0.01, y, uncertainty_mm=20)


@pytest.mark.parametrize("lateral", [-100, 0, 100])
def test_projection_preserves_parked_centerline(lateral):
    point, distance = project_exit(door(heading=268.923661936195, lateral=lateral), 201)
    assert point == (25659, 26880)
    assert distance == pytest.approx(1281)
    assert math.dist(point, (25641, 26865)) == pytest.approx(23.43075, abs=0.001)


def test_diagonal_rounding_uses_nearest_native_mm():
    point, distance = project_exit(door(heading=45), 100.05)
    assert distance == pytest.approx(1180.05)
    assert point == (P[0] + 834, P[1] + 834)
    assert distance - math.dist(point, P) > 0.05


@pytest.mark.parametrize('invalid', [True, math.nan, math.inf, -1, None])
def test_invalid_buffer_is_not_projected(invalid):
    with pytest.raises(ValueError, match='exit_buffer_invalid'):
        project_exit(door(), invalid)
