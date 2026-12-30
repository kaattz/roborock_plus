"""Exercise position-only notifications with an isolated, in-memory HA dispatcher."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send


def test_live_position_notifies_only_matching_position_entities(tmp_path, monkeypatch):
    from custom_components.roborock_plus import binary_sensor as binary
    from custom_components.roborock_plus.coordinator import live_position_signal
    from custom_components.roborock_plus.safe_zone import SafeZone
    from custom_components.roborock_plus.sensor import RoborockCurrentRoom
    from custom_components.roborock_plus.v1_map_access import PositionContent

    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        stored = NS(zone=SafeZone(0, 10, 0, 10))
        store = NS(async_load=AsyncMock(), get_loaded=lambda duid: stored)
        monkeypatch.setattr(binary, "get_safe_zone_store", lambda hass: store)
        position = NS(trusted=True, x=5, y=5)
        rooms = [NS(segment_id=1, name="Dock"), NS(segment_id=2, name="Hall")]
        robot = NS(
            duid="robot-A", duid_slug="robot_a", device_info={}, is_stuck=False,
            properties_api=NS(
                command=None, home=NS(current_map_data=NS(rooms=rooms)),
                map_content=NS(raw_api_response=b"old", map_data=NS(vacuum_room=1)),
            ),
            resolve_vacuum_position=lambda: position,
            async_add_listener=lambda fn, context: lambda: None,
        )
        entities = [
            binary.RoborockHasDangerZoneBinarySensorEntity(robot),
            binary.RoborockInDangerZoneBinarySensorEntity(robot),
            binary.RoborockOutsideDangerZoneBinarySensorEntity(robot),
            binary.RoborockStuckBinarySensorEntity(robot),
            RoborockCurrentRoom(robot),
        ]
        writes = []

        @callback
        def write(entity):
            value = entity.native_value if isinstance(entity, RoborockCurrentRoom) else entity.is_on
            writes.append((entity.translation_key, value))

        for entity in entities:
            entity.hass = hass
            monkeypatch.setattr(type(entity), "async_write_ha_state", write)
            await entity.async_added_to_hass()

        def send(duid):
            async_dispatcher_send(hass, live_position_signal(duid))

        send("robot-B")
        assert not writes
        send(robot.duid)
        assert sorted(writes) == [
            ("current_room", "Dock"), ("in_danger_zone", True),
            ("outside_danger_zone", False), ("stuck", False),
        ]
        writes.clear()
        position.x = 30
        robot.is_stuck = True
        robot._position_view = PositionContent(b"new", NS(vacuum_room=2), b"old")
        send(robot.duid)
        assert sorted(writes) == [
            ("current_room", "Hall"), ("in_danger_zone", False),
            ("outside_danger_zone", True), ("stuck", True),
        ]
        writes.clear()
        async_dispatcher_send(hass, f"{binary.DISPATCH_SAFE_ZONE_UPDATED}_{robot.duid}")
        assert sorted(key for key, _ in writes) == [
            "has_danger_zone", "in_danger_zone", "outside_danger_zone",
        ]
        writes.clear()
        for entity in entities:
            entity._call_on_remove_callbacks()
        send(robot.duid)
        await hass.async_block_till_done()
        assert not writes

    asyncio.run(exercise())
