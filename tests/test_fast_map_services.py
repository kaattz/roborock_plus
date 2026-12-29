"""Offline service reads must not compete with the door controller."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import garage_pkg_loader  # noqa: F401
import pytest
from _garage_pkg.v1_map_access import PositionContent, map_slot, position_content
from _garage_pkg.v1_position_trust import ResolvedPosition
from test_door_sweep_candidate import prepare, rig
from test_door_sweep_services import editor_entity, method


def service_context():
    entity, editor, calls = editor_entity()
    coordinator = entity.coordinator
    trait = coordinator.properties_api.map_content
    trait.map_data.vacuum_position = NS(x=100, y=200)
    trait.refresh = AsyncMock()
    trait.image_content = b"old image"
    point = NS(x=1100, y=1200)
    data = NS(vacuum_position=point, charger=NS(x=20, y=40))
    coordinator._position_view = PositionContent(b"current", data, trait.raw_api_response)
    coordinator.resolve_vacuum_position = lambda: ResolvedPosition(1100, 1200, True, "not_docked")
    entity._async_try_refresh_map_content = method(
        "_async_try_refresh_map_content", RoborockException=RuntimeError,
    ).__get__(entity)
    return entity, editor, calls


@pytest.mark.parametrize("mode", ("closing", "independent", "queued"))
def test_position_request_never_renews_or_steals_reserved_sample(mode):
    entity, _, calls = service_context()
    coordinator = entity.coordinator
    coordinator.resolve_vacuum_position = lambda: ResolvedPosition(None, None, False, "sample_too_old")
    current = method("get_vacuum_current_position")

    async def run():
        if mode == "closing":
            coordinator.position_poll_owns_map = True
            return await current(entity)
        async with map_slot(coordinator, independent=mode == "independent"):
            task = asyncio.create_task(current(entity))
            await asyncio.sleep(0)
            if mode == "independent":
                assert task.done()
            else:
                coordinator.position_poll_owns_map = True
        return await task

    result = asyncio.run(run())
    assert result["stale"] and not result["map_read_succeeded"]
    assert (result["x"], result["y"]) == (1100, 1200)
    coordinator.properties_api.map_content.refresh.assert_not_called()
    assert calls == []


def test_editor_uses_cached_image_without_mixing_live_coordinates_or_issuing_lease():
    entity, editor, calls = service_context()
    coordinator = entity.coordinator
    coordinator.position_poll_owns_map = True
    trait = coordinator.properties_api.map_content
    trait.converter = NS(parse_map_content=lambda raw: pytest.fail("unexpected renderer"))
    display = NS(charger=NS(x=30, y=50), image=trait.map_data.image, calibration=trait.map_data.calibration)
    coordinator.live_map_frame = NS(map_flag=0, content=NS(map_data=display, raw_api_response=b"display"))
    coordinator.resolve_vacuum_position = lambda: ResolvedPosition(20, 40, True, "docked_at_charger", True)
    result = asyncio.run(editor(entity))
    assert result["image_url"] == "/image/current"
    assert result["dock_position"] == {"x": 30, "y": 50}
    assert result["current_position"] is None and not result["position_trusted"]
    assert not result["door_sweep"]["source_available"]
    assert not result["door_sweep"]["can_confirm"]
    assert result["door_sweep"]["parked_candidate"] is None
    assert result["zone_editor_snapshot"] is None
    trait.refresh.assert_not_called()
    assert calls == []


def test_editor_discards_snapshot_if_protection_starts_during_candidate_read():
    entity, editor, calls = editor_entity()
    coordinator = entity.coordinator
    trait = coordinator.properties_api.map_content
    trait.image_content = b"old image"
    trait.converter = NS(parse_map_content=lambda raw: pytest.fail("unexpected renderer"))
    coordinator.resolve_vacuum_position = lambda: ResolvedPosition(0, 0, True, "docked_at_charger", True)
    refresh = entity._status_trait.refresh

    async def reserve():
        await refresh()
        if calls.count("status") == 3:
            coordinator.position_poll_owns_map = True

    entity._status_trait.refresh = reserve
    result = asyncio.run(editor(entity))
    assert coordinator.position_poll_owns_map
    assert not result["door_sweep"]["source_available"]
    assert result["door_sweep"]["parked_candidate"] is None
    assert result["zone_editor_snapshot"] is None
    assert result["current_position"] is None and not result["position_trusted"]


def test_protected_suggestion_uses_one_cached_frame():
    from _garage_pkg.safe_zone import suggest_safe_zone

    entity, _, _ = service_context()
    coordinator = entity.coordinator
    coordinator.position_poll_owns_map = True
    trait = coordinator.properties_api.map_content
    entity.get_dock_position = method("get_dock_position", read_dock_position=lambda data: {
        "x": data.charger.x, "y": data.charger.y,
    }).__get__(entity)
    suggest = method("get_safe_zone_suggestion", RoborockException=RuntimeError,
                     suggest_safe_zone=suggest_safe_zone,
                     _safe_zone_to_display_rect=lambda zone, image: image.as_dict())
    result = asyncio.run(suggest(entity, "north", 1000, 500, 100))
    assert (result["dock_x"], result["dock_y"]) == (0, 0)
    assert position_content(coordinator).map_data.charger.x == 20
    trait.refresh.assert_not_called()


@pytest.mark.parametrize("race", ("before", "response"))
def test_candidate_is_refused_before_parse_if_protection_begins(race):
    state = rig()
    coordinator = state.entity.coordinator

    async def reserve():
        coordinator.position_poll_owns_map = True

    if race == "before":
        coordinator.position_poll_owns_map = True
    else:
        state.before_response = reserve

    async def parse(_raw):
        pytest.fail("unexpected candidate rendering")

    state.trait.converter.async_parse_map_content = parse
    assert asyncio.run(prepare(state)) is None
    assert state.candidates.pending is None
    assert state.calls.count("map") == (0 if race == "before" else 1)


def test_generic_get_map_command_respects_slot_without_locking_refresh():
    from _garage_pkg.vacuum import RoborockVacuum
    from homeassistant.exceptions import HomeAssistantError
    from roborock.roborock_typing import RoborockCommand

    coordinator = NS(config_entry=NS(options={}), duid="robot", position_poll_owns_map=True)
    calls = []

    async def command(*args, **kwargs):
        assert coordinator._map_read_lock.locked()
        calls.append("rpc")
        return {}

    async def refresh():
        assert not coordinator._map_read_lock.locked()
        calls.append("refresh")

    entity = object.__new__(RoborockVacuum)
    entity.coordinator = coordinator
    entity._api = NS(send=command)
    coordinator.async_refresh = refresh

    async def run():
        for value in (RoborockCommand.GET_MAP_V1, "get_map_v1"):
            with pytest.raises(HomeAssistantError):
                await entity.send(value)
        assert not calls
        coordinator.position_poll_owns_map = False
        await entity.send("get_map_v1")
        assert calls == ["rpc", "refresh"]

    asyncio.run(run())
