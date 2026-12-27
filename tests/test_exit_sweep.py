"""Pure REQ-80 checks; none of these calculations dispatch a real waypoint."""
import math
from dataclasses import replace

import garage_pkg_loader  # noqa: F401
import pytest
from _garage_pkg.door_sweep import build_parked_door_sweep
from _garage_pkg.exit_sweep import (
    ExitBounds,
    ExitCorridor,
    assess_arrival,
    map_route,
    plan_exit,
)
from test_door_sweep_map_reference import frame, image_block

P = (25683, 28161)
REVISION = "reviewed-physical-door"
BOUNDS = ExitBounds(dock_mm=12, travel_mm=15, stopped_mm=20, shortfall_mm=80)
CORRIDOR = ExitCorridor(REVISION, -290, 290, 1600, 10, -50, 50)
FLOOR = frame(image_block((), left=450, top=490, width=130, height=150, floor=31))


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


def proposal(*, sweep=None, **changes):
    sweep = sweep or door()
    options = {"buffer_mm": 201, "bounds": BOUNDS, "corridor": CORRIDOR, "revision": REVISION}
    options.update(changes)
    if "route" not in options:
        target = plan_exit(sweep, P, **options).candidate
        options["route"] = map_route(FLOOR, P, target, radius_mm=255)
    return plan_exit(sweep, P, **options)


@pytest.mark.parametrize(("dimensions", "travel"), [
    ({}, 1281),
    ({"door_hinge_side": "right"}, 1281),
    ({"door_sweep_side": "inside"}, 681),
    ({"door_type": "swing_double", "door_left_leaf_width_mm": 250,
      "door_right_leaf_width_mm": 350, "door_sweep_side": "both"}, 1031),
    ({"door_type": "lift_up", "door_panel_height_mm": 730}, 1411),
    ({"safety_margin_mm": 75}, 1306),
])
def test_historical_buffer_is_an_explicit_comparison_not_a_permission(dimensions, travel):
    sweep = door(**dimensions)
    plan = plan_exit(sweep, P, buffer_mm=201)
    assert plan.candidate == (P[0] + travel, P[1])
    assert plan.travel_mm == travel
    assert plan.outside_clearance_mm == travel - 255 - 201
    assert plan.verdict == "unknown" and plan.reason == "exit_bounds_unverified"
    assert assess_arrival(plan, plan.candidate).verdict != "pass"
    for stopped in (200, 350):
        bounds = replace(BOUNDS, stopped_mm=stopped, shortfall_mm=0)
        comparison = plan_exit(sweep, P, buffer_mm=201, bounds=bounds)
        assert comparison.required_buffer_mm == stopped
        assert comparison.verdict != "pass"


@pytest.mark.parametrize("lateral", [-100, 0, 100])
def test_historical_waypoint_is_on_the_parked_center_line(lateral):
    sweep = door(heading=268.923661936195, lateral=lateral)
    plan = plan_exit(sweep, {"x": P[0], "y": P[1]}, buffer_mm=201)
    assert plan.candidate == (25659, 26880)
    assert plan.travel_mm == pytest.approx(1281)
    assert math.dist(plan.candidate, (25641, 26865)) == pytest.approx(23.43075, abs=0.001)


def test_diagonal_rounding_loss_can_consume_the_last_fraction_of_clearance():
    # With an ideal 1180.05 mm projection, rounding down by ~0.59 mm loses clearance.
    sweep = door(heading=45)
    plan = plan_exit(sweep, P, buffer_mm=100.05, bounds=BOUNDS)
    assert plan.rounding_loss_mm > 0.05
    assert plan.verdict == "would_block" and plan.reason == "exit_buffer_insufficient"
    assert plan.required_buffer_mm == pytest.approx(100 + plan.rounding_loss_mm)


def test_buffer_is_strict_and_parked_anchor_cannot_be_substituted():
    assert proposal(buffer_mm=100).reason == "exit_buffer_insufficient"
    assert proposal(buffer_mm=101).verdict == "pass"
    assert proposal(bounds=replace(BOUNDS, dock_mm=30)).reason == "dock_inside_sweep"
    with pytest.raises(ValueError):
        plan_exit(door(), (P[0], P[1] + 2), buffer_mm=201)


@pytest.mark.parametrize("invalid", [True, math.nan, math.inf, -1, None])
def test_missing_or_invalid_error_limits_never_pass(invalid):
    for component in ("dock_mm", "travel_mm", "stopped_mm", "shortfall_mm"):
        plan = proposal(bounds=replace(BOUNDS, **{component: invalid}))
        assert plan.verdict == "unknown"


@pytest.mark.parametrize(("changes", "reason"), [
    ({"corridor": None}, "exit_corridor_unverified"),
    ({"revision": "another-door"}, "exit_corridor_unverified"),
    ({"corridor": replace(CORRIDOR, max_deviation_mm=None)}, "exit_corridor_unverified"),
    ({"corridor": replace(CORRIDOR, right_mm=255)}, "exit_corridor_too_narrow"),
    ({"corridor": replace(CORRIDOR, left_mm=-255)}, "exit_corridor_too_narrow"),
    ({"corridor": replace(CORRIDOR, reach_mm=1281)}, "exit_target_out_of_range"),
    ({"corridor": replace(CORRIDOR, stop_right_mm=30)}, "exit_stop_outside_corridor"),
    ({"route": None}, "exit_route_unverified"),
    ({"route": map_route(FLOOR, P, (26000, 28161), radius_mm=255)}, "exit_route_unverified"),
    ({"route": map_route(FLOOR, P, (26964, 28161), radius_mm=225)}, "exit_route_unverified"),
])
def test_door_width_alone_is_not_a_corridor(changes, reason):
    plan = proposal(**changes)
    assert plan.reason == reason and plan.verdict != "pass"


def test_signed_offset_and_route_drift_consume_both_sides():
    assert proposal(sweep=door(lateral=-40)).reason == "exit_corridor_too_narrow"
    assert proposal(sweep=door(lateral=40)).reason == "exit_corridor_too_narrow"
    assert proposal(corridor=replace(CORRIDOR, max_deviation_mm=45)).reason == "exit_corridor_too_narrow"


def test_stopped_position_needs_forward_travel_sweep_and_lateral_clearance():
    plan = proposal()
    assert plan.verdict == "pass"
    assert assess_arrival(plan, None).verdict == "unknown"
    assert assess_arrival(plan, (math.nan, 0)).verdict == "unknown"
    assert assess_arrival(plan, plan.candidate).verdict == "pass"
    assert assess_arrival(plan, (26964, 28131)).reason == "exit_stop_outside_corridor"
    assert assess_arrival(plan, (26964, 27500)).verdict == "would_block"
    assert assess_arrival(plan, (26000, 29000)).reason == "exit_not_outside"
    assert assess_arrival(plan, (27000, 28161)).verdict == "pass"
    assert assess_arrival(plan, (27500, 28161)).reason == "exit_target_out_of_range"
    short = (P[0] + 255 + 400, P[1])
    assert assess_arrival(plan, short).reason == "robot_in_door_sweep"


def test_tangency_counts_as_collision():
    plan = proposal(sweep=door(door_type="lift_up", door_panel_height_mm=400))
    tangent = (P[0] + 255 + 400 + 225 + 20, P[1])
    assert assess_arrival(plan, tangent).reason == "robot_in_door_sweep"
    assert assess_arrival(plan, (tangent[0] + 0.01, tangent[1])).verdict == "pass"


def test_floor_at_target_does_not_explain_wall_or_unknown_under_route():
    image = bytearray(image_block((), left=490, top=540, width=70, height=50, floor=31))
    for x, value in [(522, 9), (523, 0)]:
        image[28 + (563 - 540) * 70 + x - 490] = value
    route = map_route(frame(image), P, (26964, 28161), radius_mm=255)
    assert route.target.clear and route.target.floor > 0
    assert route.path.wall == route.path.unknown == 1
    assert not route.path.clear
    plan = proposal(route=route)
    assert plan.verdict == "unknown" and plan.reason == "exit_route_unverified"


def test_map_cells_touched_at_an_edge_count_even_when_their_centers_are_farther_away():
    raw = frame(image_block({(8, 1)}, left=0, top=0, width=20, height=20, floor=31))
    # y = 150 minus 50 touches the top edge of cell (8, 1).
    route = map_route(raw, (100, 150), (750, 150), radius_mm=50)
    assert route.path.wall == 1 and route.target.clear
    clipped = map_route(raw, (100, 150), (975, 150), radius_mm=50)
    assert clipped.target.outside > 0 and not clipped.target.clear
    with pytest.raises(ValueError):
        map_route(b"corrupt", (100, 150), (750, 150), radius_mm=50)
