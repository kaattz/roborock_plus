"""Compare local V1 wall cells in the original 50 mm map grid."""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
from math import ceil, floor
import re
from struct import Struct, pack
from typing import Any, NamedTuple

_FORMAT = 1
_CELL_MM = 50
_PARKED_RADIUS_CELLS = 20
_MAX_REFERENCE_SIDE = 256
_MIN_CELL, _MAX_CELL = -(2**31), 2**31 - 1

_FRAME_HEADER_SIZE = 20
_MAX_FRAME_SIZE = 8 * 1024 * 1024
_MAX_BLOCKS = 512
_MAX_IMAGE_SIDE = 2048
_FRAME_HEADER = Struct("<2sHIHH")
_BLOCK_HEADER = Struct("<HHI")
_IMAGE_BOUNDS = Struct("<iiii")
_POSITION_XY = Struct("<ii")
_PATH_HEADER = Struct("<IIi")
_PATH_POINT = Struct("<HH")
_CHARGER_TYPE = 1
_IMAGE_TYPE = 2
_PATH_TYPE = 3
_ROBOT_TYPE = 8
_PATH_HEADER_SIZE = 20
_PATH_POINT_SIZE = 4
_WALL_MASK = bytes(pixel & 7 == 1 for pixel in range(256))
_INVALID = "map_reference_invalid"
_UNAVAILABLE = "map_reference_unavailable"
_COVERAGE = "map_reference_coverage_unverified"
_PATTERN = "map_reference_wall_pattern_unverified"


class _Image(NamedTuple):
    left: int
    bottom: int
    width: int
    height: int
    pixels: memoryview


def _read_frame(raw: bytes, *, position_types: tuple[int, ...] = ()) -> tuple[_Image, dict[int, tuple[int, int]]]:
    if not isinstance(raw, bytes) or not raw:
        raise ValueError(_UNAVAILABLE)
    if not _FRAME_HEADER_SIZE <= len(raw) <= _MAX_FRAME_SIZE:
        raise ValueError(_INVALID)
    magic, header_size, declared_size, major, minor = _FRAME_HEADER.unpack_from(raw)
    if ((magic, header_size, major, minor) != (b"rr", _FRAME_HEADER_SIZE, 1, 0)
            or declared_size != len(raw) - header_size):
        raise ValueError(_INVALID)

    image = None
    positions = {}
    offset = header_size
    for _ in range(_MAX_BLOCKS):
        if offset == len(raw):
            break
        if len(raw) - offset < _BLOCK_HEADER.size:
            raise ValueError(_INVALID)
        kind, block_header_size, payload_size = _BLOCK_HEADER.unpack_from(raw, offset)
        payload_start = offset + block_header_size
        end = payload_start + payload_size
        if not _BLOCK_HEADER.size <= block_header_size <= 255 or end > len(raw):
            raise ValueError(_INVALID)
        if kind == _IMAGE_TYPE:
            if image is not None or block_header_size not in (24, 28):
                raise ValueError(_INVALID)
            bottom, left, height, width = _IMAGE_BOUNDS.unpack_from(raw, payload_start - _IMAGE_BOUNDS.size)
            if (not 0 < width <= _MAX_IMAGE_SIDE or not 0 < height <= _MAX_IMAGE_SIDE
                    or width * height != payload_size
                    or left + width - 1 > _MAX_CELL or bottom + height - 1 > _MAX_CELL):
                raise ValueError(_INVALID)
            image = _Image(left, bottom, width, height, memoryview(raw)[payload_start:end])
        elif kind in position_types:
            # The V1 payload is two coordinates followed by an optional heading.
            if kind in positions or block_header_size != _BLOCK_HEADER.size or payload_size not in (8, 12):
                raise ValueError(_INVALID)
            positions[kind] = _POSITION_XY.unpack_from(raw, payload_start)
        offset = end
    if offset != len(raw):
        raise ValueError(_INVALID)
    if image is None:
        raise ValueError(_UNAVAILABLE)
    for kind in position_types:
        if kind not in positions:
            raise ValueError(_UNAVAILABLE)
        x, y = positions[kind]
        if (not image.left <= x // _CELL_MM < image.left + image.width
                or not image.bottom <= y // _CELL_MM < image.bottom + image.height):
            raise ValueError(_COVERAGE)
    return image, positions


def read_departure_positions(raw: bytes) -> tuple[tuple[int, int], tuple[int, int]]:
    """Read the robot and charger in native millimetres from one V1 reply."""
    _, positions = _read_frame(raw, position_types=(_ROBOT_TYPE, _CHARGER_TYPE))
    return positions[_ROBOT_TYPE], positions[_CHARGER_TYPE]


def read_return_position(raw: bytes) -> tuple[int, int]:
    """Return the single robot position covered by this response's native image."""
    _, positions = _read_frame(raw, position_types=(_ROBOT_TYPE,))
    return positions[_ROBOT_TYPE]


def read_dock_reference(raw: bytes) -> tuple[int, int]:
    """Read the unique in-bounds charger for the raw/parsed consistency check."""
    _, positions = _read_frame(raw, position_types=(_CHARGER_TYPE,))
    return positions[_CHARGER_TYPE]


def read_return_path_tail(raw: bytes, *, limit: int = 8) -> tuple[tuple[int, int], ...]:
    """Read up to ``limit`` trailing points from the optional unique V1 PATH block."""
    _read_frame(raw)
    offset = _FRAME_HEADER_SIZE
    seen = False
    tail: tuple[tuple[int, int], ...] = ()
    for _ in range(_MAX_BLOCKS):
        if offset == len(raw):
            break
        kind, block_header_size, payload_size = _BLOCK_HEADER.unpack_from(raw, offset)
        payload_start = offset + block_header_size
        end = payload_start + payload_size
        if kind == _PATH_TYPE:
            if seen or block_header_size != _PATH_HEADER_SIZE:
                raise ValueError(_INVALID)
            seen = True
            point_count, point_size, _ = _PATH_HEADER.unpack_from(raw, offset + _BLOCK_HEADER.size)
            if point_size != _PATH_POINT_SIZE or payload_size != point_count * _PATH_POINT_SIZE:
                raise ValueError(_INVALID)
            take = min(point_count, max(0, limit))
            start = end - take * _PATH_POINT_SIZE
            tail = tuple(
                _PATH_POINT.unpack_from(raw, pos)
                for pos in range(start, end, _PATH_POINT_SIZE)
            )
        offset = end
    return tail


def _coordinate(value: Any) -> float:
    if (type(value) not in (float, int)
            or not _MIN_CELL * _CELL_MM <= value <= _MAX_CELL * _CELL_MM):
        raise ValueError(_INVALID)
    return float(value)


def fixed_bounds(parked_position: Mapping[str, Any]) -> list[int]:
    """Inclusive 41 x 41 absolute cells, with P in the central cell."""
    if not isinstance(parked_position, Mapping):
        raise ValueError(_INVALID)
    x = floor(_coordinate(parked_position.get("x")) / _CELL_MM)
    y = floor(_coordinate(parked_position.get("y")) / _CELL_MM)
    return [x - _PARKED_RADIUS_CELLS, y - _PARKED_RADIUS_CELLS,
            x + _PARKED_RADIUS_CELLS, y + _PARKED_RADIUS_CELLS]


def _bounds(parked_position: Mapping[str, Any], zone: Any) -> list[int]:
    left, bottom, right, top = fixed_bounds(parked_position)

    def zone_coordinate(key: str) -> float:
        value = zone.get(key) if isinstance(zone, Mapping) else getattr(zone, key, None)
        return _coordinate(value)

    low_x, low_y = zone_coordinate("min_x"), zone_coordinate("min_y")
    high_x, high_y = zone_coordinate("max_x"), zone_coordinate("max_y")
    if low_x >= high_x or low_y >= high_y:
        raise ValueError(_INVALID)
    return [
        min(left, floor(low_x / _CELL_MM)),
        min(bottom, floor(low_y / _CELL_MM)),
        max(right, ceil(high_x / _CELL_MM)),
        max(top, ceil(high_y / _CELL_MM)),
    ]


def _validate_bounds(bounds: Any) -> None:
    if (not isinstance(bounds, list) or len(bounds) != 4
            or any(type(cell) is not int or not _MIN_CELL <= cell <= _MAX_CELL for cell in bounds)):
        raise ValueError(_INVALID)
    left, bottom, right, top = bounds
    min_side = 2 * _PARKED_RADIUS_CELLS + 1
    if (not min_side <= right - left + 1 <= _MAX_REFERENCE_SIDE
            or not min_side <= top - bottom + 1 <= _MAX_REFERENCE_SIDE):
        raise ValueError(_INVALID)


def validate_wall_reference(reference: Any) -> None:
    """Validate the JSON representation before using a committed reference."""
    if (not isinstance(reference, Mapping) or set(reference) != {"format", "bounds", "digest"}
            or type(reference["format"]) is not int or reference["format"] != _FORMAT
            or not isinstance(reference["digest"], str)
            or re.fullmatch(r"[0-9a-f]{64}", reference["digest"]) is None):
        raise ValueError(_INVALID)
    _validate_bounds(reference["bounds"])


def _check_wall_pattern(mask: bytes, width: int) -> None:
    cells = [(offset % width, offset // width) for offset, occupied in enumerate(mask) if occupied]
    if len(cells) < 8:
        raise ValueError(_PATTERN)
    x0 = min(x for x, _ in cells)
    y0 = min(y for _, y in cells)
    span_x = max(x for x, _ in cells) - x0
    span_y = max(y for _, y in cells) - y0
    if min(span_x, span_y) < 4:
        raise ValueError(_PATTERN)

    (a, b), (c, d) = cells[:2]
    if all((x - a) * (d - b) == (y - b) * (c - a) for x, y in cells):
        raise ValueError(_PATTERN)

    # Reject shapes whose wall pattern alone cannot distinguish an axis flip
    # or a quarter-turn, even if the other copy has moved to a different origin.
    points = {(x - x0, y - y0) for x, y in cells}
    symmetries = [
        lambda x, y: (span_x - x, y),
        lambda x, y: (x, span_y - y),
        lambda x, y: (span_x - x, span_y - y),
    ]
    if span_x == span_y:
        symmetries += [
            lambda x, y: (y, x),
            lambda x, y: (span_x - y, x),
            lambda x, y: (y, span_y - x),
            lambda x, y: (span_x - y, span_y - x),
        ]
    if any(all(transform(x, y) in points for x, y in points) for transform in symmetries):
        raise ValueError(_PATTERN)


def _wall_mask(raw: bytes, bounds: list[int]) -> bytes:
    image, _ = _read_frame(raw)
    left, bottom, right, top = bounds
    if (not image.left <= left <= right < image.left + image.width
            or not image.bottom <= bottom <= top < image.bottom + image.height):
        raise ValueError(_COVERAGE)
    width = right - left + 1
    start = (bottom - image.bottom) * image.width + left - image.left
    stop = start + (top - bottom + 1) * image.width
    mask = b"".join(
        bytes(image.pixels[offset:offset + width]).translate(_WALL_MASK)
        for offset in range(start, stop, image.width)
    )
    _check_wall_pattern(mask, width)
    return mask


def _mask_digest(mask: bytes, bounds: list[int]) -> str:
    return sha256(pack("<Biiii", _FORMAT, *bounds) + mask).hexdigest()


def _wall_digest(raw: bytes, bounds: list[int]) -> str:
    return _mask_digest(_wall_mask(raw, bounds), bounds)


def build_wall_reference(raw: bytes, parked_position: Mapping[str, Any], zone: Any) -> dict:
    """Capture absolute wall cells around the parked robot and existing zone."""
    bounds = _bounds(parked_position, zone)
    _validate_bounds(bounds)
    return {"format": _FORMAT, "bounds": bounds, "digest": _wall_digest(raw, bounds)}


def build_fixed_wall_reference(raw: bytes, parked_position: Mapping[str, Any]) -> dict:
    """Capture the zone-independent mask, rejecting another copy anywhere in the image."""
    bounds = fixed_bounds(parked_position)
    _validate_bounds(bounds)
    mask = _wall_mask(raw, bounds)
    image, _ = _read_frame(raw)
    side = bounds[2] - bounds[0] + 1
    rows = [mask[i:i + side] for i in range(0, len(mask), side)]
    # Search for the densest row first, then compare the complete window at each hit.
    anchor = max(range(side), key=lambda i: rows[i].count(1))
    pixels = bytes(image.pixels).translate(_WALL_MASK)
    offset = anchor * image.width
    stop = (image.height - side + 1 + anchor) * image.width
    while (hit := pixels.find(rows[anchor], offset, stop)) >= 0:
        offset = hit + 1
        y, x = divmod(hit, image.width)
        if x + side > image.width or (x + image.left, y - anchor + image.bottom) == tuple(bounds[:2]):
            continue
        origin = hit - anchor * image.width
        if all(pixels.startswith(row, origin + i * image.width) for i, row in enumerate(rows)):
            raise ValueError("wall_pattern_ambiguous")
    return {"format": _FORMAT, "bounds": bounds, "digest": _mask_digest(mask, bounds)}


def match_wall_reference(raw: bytes, reference: Mapping[str, Any]) -> bool:
    """Compare exact fixed wall cells. This provides no subcell error bound."""
    validate_wall_reference(reference)
    return _wall_digest(raw, reference["bounds"]) == reference["digest"]
