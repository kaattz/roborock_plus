"""Exercise the raw V1 frame boundary and exact world-coordinate wall matching."""

from __future__ import annotations

from importlib import import_module
from struct import pack
from types import SimpleNamespace

import pytest

import garage_pkg_loader  # noqa: F401

PARKED = {"x": 26.0, "y": -10.0}
ZONE = {"min_x": -1140, "min_y": -635, "max_x": 1060, "max_y": 1186}
WALLS = (
    {(-12, y) for y in range(-9, 4)}
    | {(x, -9) for x in range(-12, 2)}
    | {(-6, 7), (-6, 8), (-6, 9), (7, 5)}
)


def module():
    return import_module("_garage_pkg.door_sweep_map_reference")


def image_block(walls=WALLS, *, left=-30, top=-31, width=65, height=65, floor=7, wall=1):
    image = bytearray([floor]) * (width * height)
    for x, y in walls:
        if left <= x < left + width and top <= y < top + height:
            image[(y - top) * width + x - left] = wall
    return pack("<HHIIiiii", 2, 28, len(image), 0, top, left, height, width) + image


def frame(*blocks, index=2456, sequence=205, version=(1, 0)):
    payload = b"".join(blocks)
    return pack("<2sHIHHii", b"rr", 20, len(payload), *version, index, sequence) + payload


def position_block(kind, coords):
    payload = pack("<" + "i" * len(coords), *coords)
    return pack("<HHI", kind, 8, len(payload)) + payload


def path_block(points, *, point_size=4, angle=0, header_size=20, declared_count=None):
    count = len(points) if declared_count is None else declared_count
    payload = b"".join(pack("<HH", x, y) for x, y in points)
    extra = pack("<IIi", count, point_size, angle)
    if header_size != 20:
        extra = extra.ljust(max(0, header_size - 8), b"\x00")[:max(0, header_size - 8)]
    return pack("<HHI", 3, header_size, len(payload)) + extra + payload


def test_read_return_path_tail_handles_absent_empty_trailing_and_malformed():
    api = module()
    img = image_block(left=0, top=0, width=10, height=10)
    assert api.read_return_path_tail(frame(img)) == ()
    assert api.read_return_path_tail(frame(img, path_block(()))) == ()
    pts = [(25000 + i * 10, 26000 + i * 5) for i in range(12)]
    assert api.read_return_path_tail(frame(img, path_block(pts)), limit=4) == tuple(pts[-4:])
    for bad in (
        frame(img, path_block(pts), path_block(pts)),
        frame(img, path_block(pts, point_size=2)),
        frame(img, path_block(pts, header_size=16)),
        frame(img, path_block(pts, declared_count=len(pts) + 1)),
    ):
        with pytest.raises(ValueError, match="^map_reference_invalid$"):
            api.read_return_path_tail(bad)


def test_departure_positions_are_native_mm_from_the_same_frame():
    # Coverage X [500, 600), Y [-100, 50). The optional heading is irrelevant.
    image = image_block(left=10, top=-2, width=2, height=3)
    robot = position_block(8, (599, 49))
    charger = position_block(1, (500, -100, 90))
    assert module().read_departure_positions(frame(charger, image, robot)) == ((599, 49), (500, -100))


@pytest.mark.parametrize("kind", [1, 8], ids=["charger", "robot"])
@pytest.mark.parametrize("defect", ["missing", "conflict", "short", "long", "partial-heading",
                                    "unknown-header", "left", "right", "bottom", "top"])
def test_departure_requires_unique_complete_in_frame_positions(kind, defect):
    image = image_block(left=10, top=-2, width=2, height=3)
    good = position_block(kind, (552, -1))
    bad = {
        "missing": (),
        "conflict": (good, position_block(kind, (540, -12))),
        "short": (position_block(kind, (551,)),),
        "long": (position_block(kind, (551, 12, 0, 1)),),
        "partial-heading": (pack("<HHIiiB", kind, 8, 9, 552, -1, 0),),
        "unknown-header": (pack("<HHIiii", kind, 12, 8, 0, 552, -1),),
        "left": (position_block(kind, (499, 0)),),
        "right": (position_block(kind, (600, 0)),),
        "bottom": (position_block(kind, (560, -101)),),
        "top": (position_block(kind, (560, 50)),),
    }
    other = position_block(8 if kind == 1 else 1, (550, -25))
    with pytest.raises(ValueError):
        module().read_departure_positions(frame(image, other, *bad[defect]))


@pytest.mark.parametrize("images", [[], [image_block(), image_block()]], ids=["missing", "duplicate"])
def test_departure_requires_exactly_one_image(images):
    with pytest.raises(ValueError):
        module().read_departure_positions(frame(*images, position_block(1, (0, 0)), position_block(8, (1, 1))))


def test_return_checks_native_image_edges_without_requiring_a_charger_block():
    image = image_block(left=10, top=-2, width=2, height=3)
    for xy in ((500, -100), (599, 49)):
        assert module().read_return_position(frame(image, position_block(8, xy))) == xy
    for xy in ((499, 0), (600, 0), (525, -101), (525, 50)):
        with pytest.raises(ValueError):
            module().read_return_position(frame(image, position_block(8, xy)))


def test_cropped_rendering_and_map_headers_do_not_move_world_wall_cells():
    api = module()
    original = frame(image_block())
    body = pack("<HHIiii", 8, 8, 12, 1000, 950, 0)
    refreshed = frame(image_block(left=-24, top=-22, width=50, height=48, floor=23, wall=17),
                      body, index=2471, sequence=153)
    reference = api.build_wall_reference(original, PARKED, ZONE)

    assert reference == api.build_wall_reference(refreshed, PARKED, SimpleNamespace(**ZONE))
    assert reference["format"] == 1
    assert reference["bounds"] == [-23, -21, 22, 24]
    assert len(reference["digest"]) == 64
    assert api.validate_wall_reference(reference) is None
    assert api.match_wall_reference(refreshed, reference) is True


@pytest.mark.parametrize("transform", [
    lambda x, y: (x + 1, y),
    lambda x, y: (x, y + 1),
    lambda x, y: (-y, x),
    lambda x, y: (-x, y),
])
def test_contour_translation_rotation_and_mirror_are_not_the_same_reference(transform):
    api = module()
    reference = api.build_wall_reference(frame(image_block()), PARKED, ZONE)
    moved = {transform(x, y) for x, y in WALLS}

    assert api.match_wall_reference(frame(image_block(moved)), reference) is False


def test_a_crop_must_still_cover_the_entire_absolute_reference_window():
    api = module()
    reference = api.build_wall_reference(frame(image_block()), PARKED, ZONE)
    cropped = frame(image_block(left=-21))

    with pytest.raises(ValueError, match="^map_reference_coverage_unverified$"):
        api.match_wall_reference(cropped, reference)


@pytest.mark.parametrize("walls", [
    set(),
    {(x, 0) for x in range(-11, 12)},
    {(x, y) for x in range(-8, 9) for y in range(-8, 9) if abs(x) == 8 or abs(y) == 8},
])
def test_empty_collinear_and_symmetric_wall_patterns_fail_closed(walls):
    with pytest.raises(ValueError, match="^map_reference_wall_pattern_unverified$"):
        module().build_wall_reference(frame(image_block(walls)), PARKED, ZONE)


@pytest.mark.parametrize("raw,reason", [
    (None, "map_reference_unavailable"),
    (b"", "map_reference_unavailable"),
    (b"xx" + frame(image_block())[2:], "map_reference_invalid"),
    (frame(image_block(), version=(1, 1)), "map_reference_invalid"),
    (frame(image_block())[:-1], "map_reference_invalid"),
    (frame(image_block(), b"garbage"), "map_reference_invalid"),
    (frame(image_block(), pack("<HHI", 8, 255, 0)), "map_reference_invalid"),
    (frame(image_block(), image_block()), "map_reference_invalid"),
    (frame(pack("<HHI", 8, 8, 0)), "map_reference_unavailable"),
    (frame(image_block()[:24] + pack("<i", 70) + image_block()[28:]), "map_reference_invalid"),
], ids=["none", "empty", "magic", "version", "short-frame", "trailing-junk",
        "oversized-block-header", "duplicate-image", "missing-image", "wrong-image-width"])
def test_malformed_frames_reject_even_with_an_apparent_image(raw, reason):
    with pytest.raises(ValueError, match=f"^{reason}$"):
        module().build_wall_reference(raw, PARKED, ZONE)


@pytest.mark.parametrize("parked,zone", [
    ({"x": True, "y": 18}, ZONE),
    ({"x": 26, "y": float("inf")}, ZONE),
    (PARKED, {"min_x": 100, "max_x": 0, "min_y": 0, "max_y": 500}),
    (PARKED, {**ZONE, "max_x": 100_000}),
])
def test_reference_bounds_require_finite_ordered_and_bounded_coordinates(parked, zone):
    with pytest.raises(ValueError, match="^map_reference_invalid$"):
        module().build_wall_reference(frame(image_block()), parked, zone)


@pytest.mark.parametrize("changes", [
    {"format": True},
    {"format": 2},
    {"bounds": [-23, -21, 22, 999]},
    {"bounds": [-23, -21, -24, 24]},
    {"bounds": [-23, -21, 22, True]},
    {"bounds": [-23, -21, 22, 24.0]},
    {"digest": "XYZ"},
    {"digest": "F" * 64},
    {"extra": None},
])
def test_malformed_stored_reference_never_matches(changes):
    api = module()
    data = frame(image_block())
    reference = api.build_wall_reference(data, PARKED, ZONE)
    reference.update(changes)

    with pytest.raises(ValueError, match="^map_reference_invalid$"):
        api.match_wall_reference(data, reference)


def parked(walls=None, **kwargs):
    from test_return_wall_shadow import anchors, sample
    return sample(anchors() if walls is None else walls, (100, 20), **kwargs)


def test_fixed_bounds_round_down_and_ignore_legacy_expansion():
    grid = module()
    raw = parked()
    point = {'x': 100, 'y': -1}
    fixed = grid.build_fixed_wall_reference(raw, point)
    assert fixed['bounds'] == [-18, -21, 22, 19]
    assert grid.match_wall_reference(raw, fixed)
    old = grid.build_wall_reference(raw, point, {'min_x': -1500, 'max_x': 3000, 'min_y': -500, 'max_y': 2000})
    assert old['bounds'] == [-30, -21, 60, 40]
    assert grid.match_wall_reference(raw, old)


@pytest.mark.parametrize('problem,reason', [
    ('crop', 'coverage'), ('sparse', 'wall_pattern'), ('duplicate', 'ambiguous'),
])
def test_invalid_fixed_wall_window(problem, reason):
    from test_return_wall_shadow import anchors

    walls = anchors()
    if problem == 'duplicate':
        walls.update((x + 125, y) for x, y in WALLS)
    if problem == 'sparse':
        walls -= WALLS
    raw = parked(walls, **({'left': -17} if problem == 'crop' else {}))
    with pytest.raises(ValueError, match=reason):
        module().build_fixed_wall_reference(raw, {'x': 100, 'y': 20})
