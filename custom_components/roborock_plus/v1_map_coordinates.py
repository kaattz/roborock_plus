"""Read V1 coordinates with the SDK, independently of the native frame check.

The full SDK parser walks the carpet bitmap even when image drawing is disabled.
Only inspect block boundaries, position records and the robot's room pixel here.
The caller must still compare both positions against the same native frame.
"""
from __future__ import annotations

from typing import NamedTuple


class MapPoint(NamedTuple):
    x: int
    y: int
    a: int | None


class MapCoordinates(NamedTuple):
    vacuum_position: MapPoint
    charger: MapPoint
    vacuum_room: int | None


class _Block(NamedTuple):
    header: bytes
    data: memoryview


_INVALID = "invalid_v1_map_coordinates"
_MAX_BYTES = 8 * 1024 * 1024
_MAX_BLOCKS = 512
_MAX_SIDE = 2048
_CHARGER, _IMAGE, _ROBOT = 1, 2, 8
_PATH, _SUBMAP, _MOP_MASK = 3, 17, 18
_RECORD_SIZES = {6: 8, 9: 16, 10: 8, 11: 1, 12: 16, 19: 16}


def _sdk():
    # The pinned python-roborock 7.12 parser exposes no coordinate-only entry.
    from vacuum_map_parser_roborock.image_parser import RoborockImageParser
    from vacuum_map_parser_roborock.map_data_parser import RoborockMapDataParser

    return RoborockMapDataParser, RoborockImageParser


def _blocks(raw: bytes, sdk) -> dict[int, _Block]:
    """Walk headers using the SDK readers, retaining views of the original bytes."""
    u16, u32 = sdk._get_int16, sdk._get_int32
    if (not isinstance(raw, bytes) or not 20 <= len(raw) <= _MAX_BYTES
            or raw[:2] != b"rr" or u16(raw, 2) != 20 or u32(raw, 4) != len(raw) - 20
            or (u16(raw, 8), u16(raw, 10)) != (1, 0)):
        raise ValueError(_INVALID)
    blocks: dict[int, _Block] = {}
    view = memoryview(raw)
    offset = 20
    while offset < len(raw):
        if len(blocks) >= _MAX_BLOCKS or len(raw) - offset < 8:
            raise ValueError(_INVALID)
        kind, size = u16(raw, offset), u16(raw, offset + 2)
        start = offset + size
        end = start + u32(raw, offset + 4)
        if kind in blocks or not 8 <= size <= 255 or end > len(raw):
            raise ValueError(_INVALID)
        blocks[kind] = _Block(raw[offset:start], view[start:end])
        offset = end
    return blocks


def _validate_auxiliary(blocks: dict[int, _Block], sdk) -> None:
    """Reject truncated SDK records without expanding paths or per-pixel masks."""
    for kind, (header, data) in blocks.items():
        if kind in (3, 4, 5):  # path, goto path, predicted path
            if (len(header) != 20 or sdk._get_int32(header, 12) != 4
                    or sdk._get_int32(header, 8) * 4 != len(data)):
                raise ValueError(_INVALID)
        elif kind in _RECORD_SIZES:
            if len(header) < 10 or sdk._get_int16(header, 8) * _RECORD_SIZES[kind] != len(data):
                raise ValueError(_INVALID)
        elif kind == 7 and len(data) != 4:  # goto target
            raise ValueError(_INVALID)
        elif kind in (13, 14, 15, 16):  # obstacle records, optionally with ASCII photo names
            if len(header) < 10:
                raise ValueError(_INVALID)
            count = sdk._get_int16(header, 8)
            if not count:
                if data:
                    raise ValueError(_INVALID)
                continue
            size, remainder = divmod(len(data), count)
            if remainder or size < 4:
                raise ValueError(_INVALID)
            if size == 28:
                for start in range(12, len(data), size):
                    if data[start] and not bytes(data[start:start + 16]).isascii():
                        raise ValueError(_INVALID)
        elif kind == _MOP_MASK:
            if _PATH not in blocks or len(data) * 4 != len(blocks[_PATH].data):
                raise ValueError(_INVALID)
        elif kind == _SUBMAP and len(data) != len(blocks[_IMAGE].data):
            raise ValueError(_INVALID)


def _point(block: _Block, sdk) -> MapPoint:
    header, data = block
    if len(header) != 8 or len(data) not in (8, 12):
        raise ValueError(_INVALID)
    point = sdk._parse_object_position(len(data), bytes(data))
    if (type(point.x) is not int or type(point.y) is not int
            or (point.a is not None and type(point.a) is not int)):
        raise ValueError(_INVALID)
    return MapPoint(point.x, point.y, point.a)


def parse_map_coordinates(raw: bytes) -> MapCoordinates:
    """Return one immutable observation or fail closed on a malformed frame/SDK."""
    try:
        sdk, image = _sdk()
        blocks = _blocks(raw, sdk)
        header, pixels = blocks[_IMAGE]
        if len(header) not in (24, 28):
            raise ValueError(_INVALID)
        bottom = int.from_bytes(header[-16:-12], "little", signed=True)
        left = int.from_bytes(header[-12:-8], "little", signed=True)
        height, width = sdk._get_int32(header, len(header) - 8), sdk._get_int32(header, len(header) - 4)
        if (not 0 < width <= _MAX_SIDE or not 0 < height <= _MAX_SIDE
                or width * height != len(pixels)
                or left + width > 2**31 or bottom + height > 2**31):
            raise ValueError(_INVALID)
        _validate_auxiliary(blocks, sdk)
        robot = _point(blocks[_ROBOT], sdk)
        charger = _point(blocks[_CHARGER], sdk)
        for point in (robot, charger):
            if not (left <= point.x // 50 < left + width and bottom <= point.y // 50 < bottom + height):
                raise ValueError(_INVALID)
        # As in the SDK, use the nearest pixel for the room, never an adjacent row.
        x, y = round(robot.x / 50 - left), round(robot.y / 50 - bottom)
        room = image.get_room_at_pixel(pixels, width, x, y) if x < width and y < height else None
        return MapCoordinates(robot, charger, room)
    except (ImportError, AttributeError, LookupError, TypeError, OverflowError) as err:
        raise ValueError(_INVALID) from err
