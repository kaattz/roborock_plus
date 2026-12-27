"""Verify return map alignment with global + quadrant wall IoU, dock guard, and path approach."""

from __future__ import annotations

import base64
from collections.abc import Mapping
import logging
from math import cos, floor, hypot, isfinite, radians, sin
from struct import Struct
from typing import NamedTuple
import zlib

from .door_sweep_map_reference import (
    _CELL_MM,
    _CHARGER_TYPE,
    _mask_digest,
    _read_frame,
    _wall_mask,
    read_dock_reference,
    validate_wall_reference,
)

_LOGGER = logging.getLogger(__name__)
_FORMAT = 2
_RADIUS_CELLS = 120
_MAX_SPAN_CELLS = 512
_MAX_DECOMPRESSED_BYTES = 64_000
_MIN_VALID_QUADRANTS = 3
_MIN_QUADRANT_WALLS = 20

MIN_GLOBAL_IOU = 0.85
MIN_QUADRANT_IOU = 0.78
MAX_SELF_SIMILARITY_IOU = 0.70
MAX_DOCK_DRIFT_MM = 200.0

ALIGNMENT_UNCERTAINTY_MM = 100.0
POSE_UNCERTAINTY_MM = 100.0
BASE_EXTRA_UNCERTAINTY_MM = ALIGNMENT_UNCERTAINTY_MM + POSE_UNCERTAINTY_MM
APPROACH_EXTRA_UNCERTAINTY_MM = 150.0
MAX_PATH_ROBOT_GAP_MM = 400.0
_MIN_DIRECTION_STEP_MM = 20.0
_POINT_PAIR = Struct("<HH")


class WallCheck(NamedTuple):
    door_iou: float
    global_iou: float
    min_quadrant_iou: float
    dock_drift_mm: float
    valid_quadrants: int


class _WallCheckFailure(ValueError):
    """ValueError carrying measured alignment metrics for diagnostic logging."""

    def __init__(self, reason: str, metrics: str) -> None:
        super().__init__(reason)
        self.metrics = metrics


def _image_bounds(image):
    return (image.left, image.bottom, image.left + image.width - 1, image.bottom + image.height - 1)


def _contains(outer, inner):
    return outer[0] <= inner[0] <= inner[2] <= outer[2] and outer[1] <= inner[1] <= inner[3] <= outer[3]


def _walls(image, bounds) -> set[tuple[int, int]]:
    left, bottom, right, top = bounds
    width = right - left + 1
    column = left - image.left
    points: set[tuple[int, int]] = set()
    for y in range(bottom, top + 1):
        offset = (y - image.bottom) * image.width + column
        points.update(
            (left + i, y)
            for i, pixel in enumerate(image.pixels[offset:offset + width])
            if pixel & 7 == 1
        )
    return points


def _finite_xy(mapping: Mapping | None, name: str) -> tuple[float, float]:
    if not isinstance(mapping, Mapping):
        raise ValueError(f"{name}_invalid")
    x, y = mapping.get("x"), mapping.get("y")
    if type(x) not in (int, float) or type(y) not in (int, float) or not (isfinite(x) and isfinite(y)):
        raise ValueError(f"{name}_invalid")
    return float(x), float(y)


def _iou(a: set[tuple[int, int]], b: set[tuple[int, int]]) -> float:
    union = len(a | b)
    return 0.0 if union == 0 else len(a & b) / union


def _split_quadrants(walls: set[tuple[int, int]], cx: int, cy: int) -> tuple[set[tuple[int, int]], ...]:
    quadrants: tuple[set[tuple[int, int]], ...] = (set(), set(), set(), set())
    for x, y in walls:
        quadrants[(0 if x >= cx else 1) + (0 if y >= cy else 2)].add((x, y))
    return quadrants


def _encode_walls(walls: set[tuple[int, int]], bounds: list[int]) -> str:
    left, bottom, right, top = bounds
    if not (1 <= right - left + 1 <= _MAX_SPAN_CELLS and 1 <= top - bottom + 1 <= _MAX_SPAN_CELLS):
        raise ValueError("reference_bounds_invalid")
    raw = b"".join(_POINT_PAIR.pack(x - left, y - bottom) for x, y in sorted(walls))
    return base64.b64encode(zlib.compress(raw, level=6)).decode("ascii")


def _decode_walls(encoded: str, bounds: list[int]) -> set[tuple[int, int]]:
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("reference_invalid")
    left, bottom, right, top = bounds
    width, height = right - left + 1, top - bottom + 1
    if not (1 <= width <= _MAX_SPAN_CELLS and 1 <= height <= _MAX_SPAN_CELLS):
        raise ValueError("reference_bounds_invalid")
    try:
        compressed = base64.b64decode(encoded.encode("ascii"), validate=True)
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(compressed, _MAX_DECOMPRESSED_BYTES)
        if decompressor.unconsumed_tail or not decompressor.eof:
            raise ValueError("reference_invalid")
    except (ValueError, zlib.error) as err:
        raise ValueError("reference_invalid") from err
    if not raw or len(raw) % _POINT_PAIR.size != 0:
        raise ValueError("reference_invalid")
    points: set[tuple[int, int]] = set()
    for offset in range(0, len(raw), _POINT_PAIR.size):
        dx, dy = _POINT_PAIR.unpack_from(raw, offset)
        if dx >= width or dy >= height:
            raise ValueError("reference_invalid")
        point = (left + dx, bottom + dy)
        if point in points:
            raise ValueError("reference_invalid")
        points.add(point)
    return points


def _door_subset_mask(walls: set[tuple[int, int]], door_bounds: list[int]) -> bytes:
    left, bottom, right, top = door_bounds
    width, height = right - left + 1, top - bottom + 1
    mask = bytearray(width * height)
    for x, y in walls:
        if left <= x <= right and bottom <= y <= top:
            mask[(y - bottom) * width + (x - left)] = 1
    return bytes(mask)


def _check_baseline_uniqueness(walls: set[tuple[int, int]], ox: float, oy: float) -> None:
    """Reject periodic or symmetric floor plans once at confirmation time."""
    for dx in (-2, -1, 0, 1, 2):
        for dy in (-2, -1, 0, 1, 2):
            if dx == 0 and dy == 0:
                continue
            shifted = {(x + dx, y + dy) for x, y in walls}
            if _iou(walls, shifted) >= MAX_SELF_SIMILARITY_IOU:
                raise ValueError("wall_pattern_ambiguous")
    orientations = [(angle, False) for angle in (-3, -2, -1, 1, 2, 3, 90, 180, 270)] + [
        (angle, True) for angle in (0, 90, 180, 270)
    ]
    for angle, reflected in orientations:
        c, s = cos(radians(angle)), sin(radians(angle))
        direction = -1 if reflected else 1
        transformed = {
            (
                floor(ox + direction * (x + 0.5 - ox) * c - (y + 0.5 - oy) * s),
                floor(oy + direction * (x + 0.5 - ox) * s + (y + 0.5 - oy) * c),
            )
            for x, y in walls
        }
        if _iou(walls, transformed) >= MAX_SELF_SIMILARITY_IOU:
            raise ValueError("wall_pattern_ambiguous")


def build_reference(raw: bytes, confirmation: dict) -> dict:
    """Build a compact door + 4-quadrant wall reference from the reviewed frame."""
    walls_ref = confirmation["map_reference"]["walls"]
    validate_wall_reference(walls_ref)
    door_bounds = walls_ref["bounds"]
    local_mask = _wall_mask(raw, door_bounds)
    if _mask_digest(local_mask, door_bounds) != walls_ref["digest"]:
        raise ValueError("baseline_walls_changed")

    px, py = _finite_xy(confirmation.get("parked_position"), "parked_position")
    dock_x, dock_y = _finite_xy(confirmation.get("reviewed_dock"), "reviewed_dock")
    image, positions = _read_frame(raw, position_types=(_CHARGER_TYPE,))
    charger_x, charger_y = positions[_CHARGER_TYPE]
    if hypot(charger_x - dock_x, charger_y - dock_y) > 1.0:
        raise ValueError("baseline_dock_changed")

    cx, cy = round(px / _CELL_MM), round(py / _CELL_MM)
    ib = _image_bounds(image)
    window = (
        max(ib[0], min(door_bounds[0], cx - _RADIUS_CELLS)),
        max(ib[1], min(door_bounds[1], cy - _RADIUS_CELLS)),
        min(ib[2], max(door_bounds[2], cx + _RADIUS_CELLS)),
        min(ib[3], max(door_bounds[3], cy + _RADIUS_CELLS)),
    )
    region_walls = _walls(image, window)
    valid_quadrants = sum(len(q) >= _MIN_QUADRANT_WALLS for q in _split_quadrants(region_walls, cx, cy))
    if valid_quadrants < _MIN_VALID_QUADRANTS:
        raise ValueError("insufficient_anchors")

    bounds = [
        min(door_bounds[0], min(x for x, _ in region_walls)),
        min(door_bounds[1], min(y for _, y in region_walls)),
        max(door_bounds[2], max(x for x, _ in region_walls)),
        max(door_bounds[3], max(y for _, y in region_walls)),
    ]
    _check_baseline_uniqueness(region_walls, px / _CELL_MM, py / _CELL_MM)
    return {
        "format": _FORMAT,
        "revision": confirmation["revision"],
        "map_reference": confirmation["map_reference"],
        "reviewed_dock": {"x": dock_x, "y": dock_y},
        "bounds": bounds,
        "center": [cx, cy],
        "walls_z": _encode_walls(region_walls, bounds),
    }


def validate_return_baseline(reference: dict, confirmation: dict):
    """Validate saved wall data and its binding without needing a live frame."""
    if not isinstance(reference, Mapping) or type(reference.get("format")) is not int or reference["format"] != _FORMAT:
        raise ValueError("reference_invalid")
    if (reference.get("revision") != confirmation.get("revision")
            or reference.get("map_reference") != confirmation.get("map_reference")):
        raise ValueError("reference_changed")

    walls_ref = confirmation["map_reference"]["walls"]
    validate_wall_reference(walls_ref)
    door_bounds = walls_ref["bounds"]

    conf_dock = _finite_xy(confirmation.get("reviewed_dock"), "reviewed_dock")
    ref_dock = _finite_xy(reference.get("reviewed_dock"), "reference_dock")
    if conf_dock != ref_dock:
        raise ValueError("reference_changed")

    bounds = reference.get("bounds")
    center = reference.get("center")
    if (not isinstance(bounds, list) or len(bounds) != 4 or any(type(v) is not int for v in bounds)
            or not _contains(bounds, door_bounds)
            or not isinstance(center, list) or len(center) != 2 or any(type(v) is not int for v in center)):
        raise ValueError("reference_invalid")

    base_walls = _decode_walls(reference.get("walls_z"), bounds)
    if _mask_digest(_door_subset_mask(base_walls, door_bounds), door_bounds) != walls_ref["digest"]:
        raise ValueError("local_wall_baseline_invalid")

    cx, cy = center
    base_quadrants = _split_quadrants(base_walls, cx, cy)
    valid_indices = [idx for idx, q in enumerate(base_quadrants) if len(q) >= _MIN_QUADRANT_WALLS]
    if len(valid_indices) < _MIN_VALID_QUADRANTS:
        raise ValueError("insufficient_anchors")
    return base_walls, base_quadrants, valid_indices


def verify_return_walls(raw: bytes, reference: dict, confirmation: dict) -> WallCheck:
    """Verify global and quadrant wall alignment and measure the door IoU for diagnostics."""
    base_walls, base_quadrants, valid_indices = validate_return_baseline(reference, confirmation)
    bounds = reference["bounds"]
    cx, cy = reference["center"]
    door_bounds = confirmation["map_reference"]["walls"]["bounds"]
    conf_dock = _finite_xy(confirmation["reviewed_dock"], "reviewed_dock")

    image, positions = _read_frame(raw, position_types=(_CHARGER_TYPE,))
    if not _contains(_image_bounds(image), bounds):
        raise ValueError("anchor_coverage")

    charger_x, charger_y = positions[_CHARGER_TYPE]
    dock_drift = hypot(charger_x - conf_dock[0], charger_y - conf_dock[1])

    obs_walls = _walls(image, bounds)
    base_door = {
        (x, y) for x, y in base_walls
        if door_bounds[0] <= x <= door_bounds[2] and door_bounds[1] <= y <= door_bounds[3]
    }
    obs_door = {
        (x, y) for x, y in obs_walls
        if door_bounds[0] <= x <= door_bounds[2] and door_bounds[1] <= y <= door_bounds[3]
    }
    door_iou = _iou(base_door, obs_door)
    global_iou = _iou(base_walls, obs_walls)
    obs_quadrants = _split_quadrants(obs_walls, cx, cy)
    quadrant_ious = [_iou(base_quadrants[idx], obs_quadrants[idx]) for idx in valid_indices]
    min_quadrant_iou = min(quadrant_ious)

    metrics = (
        f"door_iou={door_iou:.3f}({len(base_door)}/{len(obs_door)}/{len(base_door & obs_door)}) "
        f"global_iou={global_iou:.3f} min_q_iou={min_quadrant_iou:.3f} dock_drift_mm={dock_drift:.1f}"
    )
    if dock_drift > MAX_DOCK_DRIFT_MM:
        raise _WallCheckFailure("dock_drift_too_large", metrics)
    if global_iou < MIN_GLOBAL_IOU:
        raise _WallCheckFailure("wall_alignment_mismatch", metrics)
    if min_quadrant_iou < MIN_QUADRANT_IOU:
        raise _WallCheckFailure("quadrant_wall_mismatch", metrics)

    return WallCheck(door_iou, global_iou, min_quadrant_iou, dock_drift, len(valid_indices))


def passage_extra_uncertainty(
    sweep,
    position: tuple[int, int],
    path_tail: tuple[tuple[int, int], ...],
    base_uncertainty_mm: float = BASE_EXTRA_UNCERTAINTY_MM,
) -> float:
    """Apply fixed base uncertainty plus conservative approach protection from same-frame PATH."""
    rx, ry = position
    if not path_tail:
        return base_uncertainty_mm + APPROACH_EXTRA_UNCERTAINTY_MM

    last_x, last_y = path_tail[-1]
    if hypot(rx - last_x, ry - last_y) > MAX_PATH_ROBOT_GAP_MM:
        raise ValueError("path_robot_gap_too_large")

    prev = None
    for px, py in reversed(path_tail):
        if hypot(rx - px, ry - py) >= _MIN_DIRECTION_STEP_MM:
            prev = (px, py)
            break
    if prev is None:
        return base_uncertainty_mm + APPROACH_EXTRA_UNCERTAINTY_MM

    step = hypot(rx - prev[0], ry - prev[1])
    ux, uy = (rx - prev[0]) / step, (ry - prev[1]) / step
    d_prev = sweep.distance_mm(*prev)
    d_now = sweep.distance_mm(rx, ry)
    d_proj = sweep.distance_mm(
        rx + APPROACH_EXTRA_UNCERTAINTY_MM * ux,
        ry + APPROACH_EXTRA_UNCERTAINTY_MM * uy,
    )
    if d_now > d_prev and d_proj >= d_now:
        return base_uncertainty_mm
    return base_uncertainty_mm + APPROACH_EXTRA_UNCERTAINTY_MM


def return_passage_uncertainty(
    entry: str,
    confirmation: dict,
    raw: bytes,
    strict_result: str,
) -> float | None:
    """Keep dock and path guards independent of live wall similarity on v3 returns."""
    v3 = confirmation.get("passage_reference_version") == 3
    try:
        if "return_wall_reference" not in confirmation:
            if not v3:
                _LOGGER.info("Return wall check: entry=%s strict=%s result=legacy_reference", entry, strict_result)
                return None
            dock = _finite_xy(confirmation["reviewed_dock"], "reviewed_dock")
            x, y = read_dock_reference(raw)
            drift = hypot(x - dock[0], y - dock[1])
            if drift > MAX_DOCK_DRIFT_MM:
                raise _WallCheckFailure("dock_drift_too_large", f"dock_drift_mm={drift:.1f}")
            _LOGGER.info("Return wall check: entry=%s strict=%s result=diagnostic dock_drift_mm=%.1f",
                         entry, strict_result, drift)
            return None
        check = verify_return_walls(raw, confirmation["return_wall_reference"], confirmation)
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        suffix = f" {err.metrics}" if isinstance(err, _WallCheckFailure) else ""
        # verify_return_walls checks baseline integrity, frame coverage and dock drift
        # before scoring the walls. Only these two measured differences are advisory.
        if v3 and isinstance(err, _WallCheckFailure) and str(err) in (
            "wall_alignment_mismatch", "quadrant_wall_mismatch",
        ):
            _LOGGER.info("Return wall check: entry=%s strict=%s result=diagnostic reason=%s%s",
                         entry, strict_result, err, suffix)
            return BASE_EXTRA_UNCERTAINTY_MM
        _LOGGER.info("Return wall check: entry=%s strict=%s result=held reason=%s%s", entry, strict_result, err, suffix)
        if v3:
            if isinstance(err, _WallCheckFailure) or str(err).startswith("map_reference_") or str(err) == "anchor_coverage":
                raise ValueError("position_unverifiable") from err
            raise ValueError("geometry_confirmation_changed") from err
        raise ValueError("map_reference_walls_changed") from err
    _LOGGER.info(
        "Return wall check: entry=%s strict=%s result=aligned door_iou=%.3f global_iou=%.3f "
        "min_q_iou=%.3f dock_drift_mm=%.1f base_padding_mm=%.1f",
        entry, strict_result, check.door_iou, check.global_iou,
        check.min_quadrant_iou, check.dock_drift_mm, BASE_EXTRA_UNCERTAINTY_MM,
    )
    return BASE_EXTRA_UNCERTAINTY_MM
