"""Exercise V1 position decoding independently of HA and the UI renderer."""
from __future__ import annotations

from dataclasses import FrozenInstanceError
from struct import pack, unpack_from
from types import SimpleNamespace as NS

import garage_pkg_loader  # noqa: F401
import pytest
from _garage_pkg import v1_map_coordinates as api
from _garage_pkg.door_sweep_map_reference import read_departure_positions
from test_door_sweep_map_reference import frame, image_block, path_block, position_block

ROBOT = position_block(8, (120, 185, 90))
CHARGER = position_block(1, (50, 100))
IMAGE = image_block((), left=0, top=0, width=8, height=8, floor=23)


def block(kind, data=b"", extra=b""):
    return pack("<HHI", kind, 8 + len(extra), len(data)) + extra + data


@pytest.fixture
def sdk(monkeypatch):
    """Allow structural unit tests even in a Python environment without the SDK."""
    def point(size, data):
        coords = unpack_from("<II", data)
        return NS(x=coords[0], y=coords[1], a=unpack_from("<i", data, 8)[0] if size == 12 else None)

    parser = NS(
        _get_int16=lambda data, offset: unpack_from("<H", data, offset)[0],
        _get_int32=lambda data, offset: unpack_from("<I", data, offset)[0],
        _parse_object_position=point,
    )
    image = NS(get_room_at_pixel=lambda data, width, x, y: data[y * width + x] >> 3)
    monkeypatch.setattr(api, "_sdk", lambda: (parser, image))
    return parser


def test_positions_and_room_in_one_frame(sdk):
    raw = frame(ROBOT, block(600, b"future"), IMAGE, CHARGER)
    parsed = api.parse_map_coordinates(raw)
    assert (parsed.vacuum_position.x, parsed.vacuum_position.y, parsed.vacuum_position.a) == (120, 185, 90)
    assert (parsed.charger.x, parsed.charger.y, parsed.charger.a) == (50, 100, None)
    assert parsed.vacuum_room == 2
    with pytest.raises((FrozenInstanceError, AttributeError)):
        parsed.vacuum_position.x = 10


@pytest.mark.parametrize("raw", [
    b"", None, b"rr", bytearray(frame(ROBOT, CHARGER, IMAGE)),
    frame(ROBOT, IMAGE), frame(CHARGER, IMAGE), frame(ROBOT, CHARGER),
    frame(ROBOT, CHARGER, IMAGE, version=(2, 0)),
    frame(ROBOT, CHARGER, IMAGE)[:-1], frame(ROBOT, CHARGER, IMAGE) + b"x",
    b"zz" + frame(ROBOT, CHARGER, IMAGE)[2:],
    b"rr\x15\x00" + frame(ROBOT, CHARGER, IMAGE)[4:],
    frame(ROBOT, CHARGER, IMAGE, b"\x02"),
    frame(ROBOT, CHARGER, IMAGE, pack("<HHI", 30, 0, 0)),
    frame(ROBOT, CHARGER, IMAGE, pack("<HHI", 30, 256, 0) + bytes(248)),
    frame(ROBOT, CHARGER, IMAGE, pack("<HHI", 30, 8, 0xffffffff)),
    frame(ROBOT, CHARGER, IMAGE, *(block(n) for n in range(600, 1110))),
    frame(ROBOT, CHARGER, IMAGE, ROBOT), frame(ROBOT, CHARGER, IMAGE, CHARGER),
    frame(ROBOT, CHARGER, IMAGE, IMAGE),
    frame(block(8, bytes(9)), CHARGER, IMAGE),
    frame(ROBOT, block(1, bytes(8), b"extra"), IMAGE),
    frame(ROBOT, CHARGER, block(2, bytes(64), pack("<iiii", 0, 0, 8, 7))),
    frame(ROBOT, CHARGER, block(2, bytes(64), pack("<iiii", 0, 0, 0, 0))),
    frame(ROBOT, CHARGER, block(2, bytes(2049), pack("<iiii", 0, 0, 1, 2049))),
    frame(position_block(8, (400, 185)), CHARGER, IMAGE),
    frame(ROBOT, position_block(1, (0, 400)), IMAGE),
], ids=lambda value: None if not isinstance(value, bytes) else f"size-{len(value)}")
def test_rejects_invalid_frames(sdk, raw):
    with pytest.raises(ValueError):
        api.parse_map_coordinates(raw)


@pytest.mark.parametrize("extra", [
    path_block([(1, 1)], declared_count=2), path_block([(1, 1)], point_size=3),
    path_block([(1, 1)], header_size=16), path_block(()) * 2,
    block(18, b"x"), path_block([(1, 1)]) + block(18),
    block(7, b"x"), block(9, b"x", pack("<I", 1)), block(10, b"x", pack("<I", 3)),
    block(15, b"xx", pack("<I", 1)), block(16, bytes(12) + b"\xff" * 16, pack("<I", 1)),
    block(17, b"x"),
])
def test_malformed_auxiliary_blocks_cannot_look_like_a_good_map(sdk, extra):
    with pytest.raises(ValueError):
        api.parse_map_coordinates(frame(ROBOT, CHARGER, IMAGE, extra))


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), True])
def test_invalid_sdk_result_is_rejected(sdk, value):
    sdk._parse_object_position = lambda *_: NS(x=value, y=100, a=0)
    with pytest.raises(ValueError):
        api.parse_map_coordinates(frame(ROBOT, CHARGER, IMAGE))


def test_no_fallback_if_sdk_api_unavailable(monkeypatch):
    def missing():
        raise ImportError

    monkeypatch.setattr(api, "_sdk", missing)
    with pytest.raises(ValueError):
        api.parse_map_coordinates(frame(ROBOT, CHARGER, IMAGE))


def test_real_sdk_and_native_agree_without_rendering(monkeypatch):
    module = pytest.importorskip("vacuum_map_parser_roborock.map_data_parser")
    from vacuum_map_parser_base.config.color import ColorsPalette
    from vacuum_map_parser_base.config.image_config import ImageConfig
    from vacuum_map_parser_base.config.size import Sizes

    raw = frame(IMAGE, CHARGER, ROBOT, path_block([(100, 150)]), block(18, b"\x01"), block(17, bytes(64)))
    parser = module.RoborockMapDataParser
    full = parser(ColorsPalette(), Sizes(), [], ImageConfig(), []).parse(raw)
    expected = read_departure_positions(raw)

    def unexpected(*_args, **_kwargs):
        pytest.fail("image or submap used by the coordinate reader")

    for name in ("parse", "_parse_image", "_parse_submap"):
        monkeypatch.setattr(parser, name, unexpected)
    fast = api.parse_map_coordinates(raw)
    for parsed in (fast, full):
        assert tuple((p.x, p.y) for p in (parsed.vacuum_position, parsed.charger)) == expected
    assert fast.vacuum_room == full.vacuum_room == 2
