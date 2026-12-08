"""The existing HA image entity must publish the same picture it serves."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import garage_pkg_loader  # noqa: F401
from _garage_pkg.image import RoborockMap
from homeassistant.core import HomeAssistant
from roborock.devices.traits.v1.map_content import MapContent

from live_map_harness import Harness


def content(png):
    return NS(image_content=png, raw_api_response=png,
              map_data=NS(vacuum_position=NS(x=2000, y=2000), charger=NS(x=0, y=0)))


def entity(flag, coordinator, home):
    image = object.__new__(RoborockMap)
    image.map_flag = flag
    image.coordinator = coordinator
    image._home_trait = home
    image._corrected_cache = None
    image._map_content = home.home_map_content.get(flag)
    image._display_key = None
    image.async_write_ha_state = Mock()
    return image


def test_published_state_and_png_follow_current_floor_only():
    start = datetime(2026, 11, 22, tzinfo=UTC)
    status = NS(current_map=0, state="cleaning")
    coordinator = NS(properties_api=NS(status=status), live_map_frame=None,
                     last_home_update=start, is_map_position_fresh=lambda: True)
    home = NS(home_map_content={0: content(b"old"), 1: content(b"upstairs")})
    current, other = [entity(flag, coordinator, home) for flag in (0, 1)]
    for image in (current, other):
        image._handle_live_map_update()
    initial = current.state
    other_state = other.state
    home.home_map_content[1] = content(b"unverified replacement")
    for seconds, png in enumerate((b"position A", b"position A, longer track"), 1):
        coordinator.live_map_frame = NS(
            map_flag=0, content=content(png), updated_at=start + timedelta(seconds=seconds))
        current._handle_live_map_update()
        other._handle_live_map_update()
        assert current.state != initial
        initial = current.state
        assert asyncio.run(current.async_image()) == png
        assert asyncio.run(other.async_image()) == b"upstairs"
        assert other.state == other_state
    current._handle_live_map_update()
    assert current.state == initial
    assert current.async_write_ha_state.call_count == 3
    assert other.async_write_ha_state.call_count == 1
    status.state = "charging"
    current._handle_live_map_update()
    assert current.state != initial  # same PNG now needs a dock correction
    other._handle_live_map_update()
    assert other.state == other_state
    assert asyncio.run(other.async_image()) == b"upstairs"
    status.current_map = 1
    status.state = "cleaning"
    coordinator.live_map_frame = NS(map_flag=1, content=content(b"new upstairs"),
                                    updated_at=start + timedelta(seconds=4))
    for image in (current, other):
        image._handle_live_map_update()
    assert asyncio.run(current.async_image()) == b"position A, longer track"
    assert asyncio.run(other.async_image()) == b"new upstairs"


def test_existing_background_poll_reaches_subscribed_card_and_unloads(monkeypatch, tmp_path):
    async def exercise():
        h = Harness(monkeypatch)
        c = h.coordinator
        hass = HomeAssistant(str(tmp_path))
        try:
            c.hass = hass
            c._device = NS(duid="robot")
            c.last_home_update = h.start
            c.async_add_listener = Mock(return_value=lambda: None)
            c.is_map_position_fresh = lambda: True
            img = entity(0, c, NS(home_map_content={0: content(b"cached")}))
            img.hass = hass
            img.coordinator_context = None
            cleanup = []
            img.async_on_remove = cleanup.append
            await img.async_added_to_hass()
            assert await img.async_image() == b"cached"

            async def parse(raw):
                return MapContent(image_content=b"png:" + raw, raw_api_response=raw,
                                  map_data=content(raw).map_data)

            h.trait.converter = NS(async_parse_map_content=parse)
            await h.poll()
            await hass.async_block_till_done()
            assert await img.async_image() == b"png:current"
            assert h.calls.count("refresh") == 1
            assert img.async_write_ha_state.call_count == 2
            for remove in cleanup:
                remove()
            h.result = b"later"
            await h.poll()
            await hass.async_block_till_done()
            assert img.async_write_ha_state.call_count == 2
        finally:
            await hass.async_stop()

    asyncio.run(exercise())
