"""Physical geometry, tested independently of HA or a robot connection."""

import importlib
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

import garage_pkg_loader  # noqa: F401


@pytest.fixture
def geometry():
    path = Path(__file__).resolve().parents[1] / 'custom_components/roborock_plus/door_sweep.py'
    assert path.exists(), 'The approved door-sweep geometry is not implemented'
    return importlib.import_module('_garage_pkg.door_sweep')


def parameters(**changes):
    result = dict(door_type='lift_up', door_heading_deg=0, dock_to_door_mm=1000,
                  door_lateral_offset_mm=0, door_width_mm=800,
                  door_panel_height_mm=600, door_sweep_side='outside',
                  robot_diameter_mm=200, safety_margin_mm=50)
    result.update(changes)
    return result


def local_point(u, v, *, heading=0, y_down=False, dock=(0, 0), lateral=0):
    a = math.radians(heading)
    e = (math.cos(a), math.sin(a))
    r = (-e[1], e[0]) if y_down else (e[1], -e[0])
    return (dock[0] + (1000 + v) * e[0] + (lateral + u) * r[0],
            dock[1] + (1000 + v) * e[1] + (lateral + u) * r[1])


@pytest.mark.parametrize('u,v,expected', [
    (0, 0, True), (0, 300, True), (0, 600, True),
    (0, -150, True), (0, -150.01, False),
    (550, 200, True), (550.01, 200, False),
    (400 + 150 / math.sqrt(2), 600 + 150 / math.sqrt(2), True),
    (510, 710, False), (0, 750, True), (0, 750.01, False),
])
def test_lift_disc_rectangle_edges_and_corners(geometry, u, v, expected):
    sweep = geometry.build_door_sweep(parameters(), (0, 0), y_down=False)
    assert sweep.hits(*local_point(u, v)) is expected


@pytest.mark.parametrize('side,points', [
    ('outside', [(0, 400, True), (0, -400, False)]),
    ('inside', [(0, 400, False), (0, -400, True)]),
    ('both', [(0, 400, True), (0, -400, True)]),
])
def test_sweep_side(geometry, side, points):
    sweep = geometry.build_door_sweep(parameters(door_sweep_side=side), (0, 0), y_down=False)
    for u, v, expected in points:
        assert sweep.hits(*local_point(u, v)) is expected


@pytest.mark.parametrize('hinge,mirror', [('left', 1), ('right', -1)])
def test_single_swing_uses_sector_not_its_bounding_rectangle(geometry, hinge, mirror):
    sweep = geometry.build_door_sweep(parameters(
        door_type='swing_single', door_hinge_side=hinge, door_leaf_width_mm=800,
        robot_diameter_mm=20, safety_margin_mm=1), (0, 0), y_down=False)
    assert sweep.hits(*local_point(-400 * mirror, 700))
    assert not sweep.hits(*local_point(350 * mirror, 700))
    assert sweep.hits(*local_point((-400 + 811) * mirror, 0))
    assert not sweep.hits(*local_point((-400 + 811.01) * mirror, 0))
    assert not sweep.hits(*local_point(-420 * mirror, -20))


def test_double_swing_respects_unequal_leaf_widths(geometry):
    sweep = geometry.build_door_sweep(parameters(
        door_type='swing_double', door_left_leaf_width_mm=300,
        door_right_leaf_width_mm=500, robot_diameter_mm=20, safety_margin_mm=1),
        (0, 0), y_down=False)
    assert not sweep.hits(*local_point(-400, 400))
    assert sweep.hits(*local_point(400, 400))
    assert not sweep.hits(*local_point(0, 450))


@pytest.mark.parametrize('heading', [0, 90, 180, 270, 37])
@pytest.mark.parametrize('y_down', [False, True])
@pytest.mark.parametrize('lateral', [-210, 0, 170])
def test_heading_handedness_translation_and_lateral_offset(geometry, heading, y_down, lateral):
    dock = (12345, 28765)
    sweep = geometry.build_door_sweep(parameters(
        door_heading_deg=heading, door_lateral_offset_mm=lateral), dock, y_down=y_down)
    for u, v, hit in [(0, 300, True), (550, 300, True), (551, 300, False), (0, -151, False)]:
        assert sweep.hits(*local_point(u, v, heading=heading, y_down=y_down,
                                       dock=dock, lateral=lateral)) is hit
    assert sweep.as_dict()['center'] == pytest.approx(dict(zip(('x', 'y'), local_point(
        0, 0, heading=heading, y_down=y_down, dock=dock, lateral=lateral))))


def test_robot_radius_not_diameter_or_square_diagonal(geometry):
    sweep = geometry.build_door_sweep(parameters(robot_diameter_mm=350, safety_margin_mm=25),
                                      (0, 0), y_down=False)
    assert sweep.as_dict()['radius_mm'] == 200
    assert sweep.hits(*local_point(0, 800))
    assert not sweep.hits(*local_point(0, 801))


def test_fits_inside_checks_expanded_bounds_and_accepts_mapping_or_object(geometry):
    sweep = geometry.build_door_sweep(parameters(), (0, 0), y_down=False)
    zone = dict(min_x=849, max_x=1751, min_y=-551, max_y=551)
    assert sweep.fits_inside(zone)
    assert sweep.fits_inside(SimpleNamespace(**zone))
    assert not sweep.fits_inside(dict(min_x=1000, max_x=1600, min_y=-400, max_y=400))
    assert not sweep.fits_inside(dict(zone, max_x=1749))
    assert not sweep.fits_inside(None)
    assert not sweep.fits_inside(dict(zone, min_x=float('nan')))


def inside_convex_polygon(point, polygon):
    signs = []
    for a, b in zip(polygon, polygon[1:] + polygon[:1]):
        cross = (b['x'] - a['x']) * (point[1] - a['y']) - (b['y'] - a['y']) * (point[0] - a['x'])
        if abs(cross) > 1e-5:
            signs.append(cross > 0)
    return not signs or all(signs) or not any(signs)


@pytest.mark.parametrize('door_type', ['lift_up', 'swing_single', 'swing_double'])
def test_serialized_preview_contains_true_danger_region(geometry, door_type):
    value = parameters(door_type=door_type, door_hinge_side='left', door_leaf_width_mm=800,
                       door_left_leaf_width_mm=300, door_right_leaf_width_mm=500,
                       door_heading_deg=37, door_lateral_offset_mm=90)
    sweep = geometry.build_door_sweep(value, (5432, 2345), y_down=False)
    output = sweep.as_dict()
    json.dumps(output, allow_nan=False)
    assert all(key in output for key in ('footprint_polygons', 'danger_polygons', 'door_line',
                                        'center', 'direction_line', 'radius_mm', 'parameters'))
    assert len(output['door_line']) == len(output['direction_line']) == 2
    assert output['drawing_error_mm'] > 0
    for u in range(-600, 651, 25):
        for v in range(-200, 1001, 25):
            p = local_point(u, v, heading=37, dock=(5432, 2345), lateral=90)
            if sweep.hits(*p):
                assert any(inside_convex_polygon(p, poly) for poly in output['danger_polygons'])


@pytest.mark.parametrize('bad', [True, None, float('nan'), float('inf'), '0'])
def test_bad_positions_cannot_be_reported_as_safe(geometry, bad):
    sweep = geometry.build_door_sweep(parameters(), (0, 0), y_down=False)
    with pytest.raises(geometry.DoorSweepError):
        sweep.hits(bad, 0)
    with pytest.raises(geometry.DoorSweepError):
        geometry.build_door_sweep(parameters(), (bad, 0), y_down=False)


def test_handedness_must_be_explicit_boolean(geometry):
    with pytest.raises(geometry.DoorSweepError):
        geometry.build_door_sweep(parameters(), (0, 0), y_down=None)


def test_unrepresentable_coordinates_fail_with_explicit_geometry_error(geometry):
    sweep = geometry.build_door_sweep(parameters(), (0, 0), y_down=False)
    with pytest.raises(geometry.DoorSweepError):
        sweep.hits(10 ** 500, 0)


def test_single_swing_expanded_arc_includes_tangency(geometry):
    sweep = geometry.build_door_sweep(parameters(
        door_type='swing_single', door_hinge_side='left', door_leaf_width_mm=800,
        robot_diameter_mm=20, safety_margin_mm=1), (0, 0), y_down=False)
    a = 811 / math.sqrt(2)
    assert sweep.hits(*local_point(-400 + a, a))
    b = 811.01 / math.sqrt(2)
    assert not sweep.hits(*local_point(-400 + b, b))


@pytest.mark.parametrize('door_type', ['swing_single', 'swing_double'])
@pytest.mark.parametrize('side,front,back', [('outside', True, False), ('inside', False, True),
                                           ('both', True, True)])
def test_swing_side_mirrors_around_the_closed_door(geometry, door_type, side, front, back):
    sweep = geometry.build_door_sweep(parameters(
        door_type=door_type, door_sweep_side=side, door_hinge_side='left',
        door_leaf_width_mm=800, door_left_leaf_width_mm=300, door_right_leaf_width_mm=500,
        robot_diameter_mm=20, safety_margin_mm=1), (0, 0), y_down=False)
    assert sweep.hits(*local_point(-390, 200)) is front
    assert sweep.hits(*local_point(-390, -200)) is back
