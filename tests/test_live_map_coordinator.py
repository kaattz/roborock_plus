"""Exercise display publication at the existing background and full-map RPC boundaries."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest
from roborock.devices.traits.v1.map_content import MapContent

from live_map_harness import Harness, integration


def frame(raw):
    return MapContent(image_content=b"png:" + raw, map_data=NS(path=raw), raw_api_response=raw)


class Home:
    def __init__(self):
        self.home_map_content = {0: frame(b"cached")}
        self.during_discovery = self.during_refresh = None
        self.calls = []

    async def discover_home(self):
        self.calls.append("discover")
        if self.during_discovery:
            await self.during_discovery()

    async def refresh(self):
        self.calls.append("refresh")
        if self.during_refresh:
            await self.during_refresh()
        self.home_map_content[0] = frame(b"full")


@pytest.fixture
def live(monkeypatch):
    h = Harness(monkeypatch)
    c = h.coordinator
    c.hass = object()
    c._device = NS(duid="test-vacuum")
    c.properties_api.home = h.home = Home()
    h.signals = []
    monkeypatch.setattr(integration, "async_dispatcher_send",
                        lambda hass, signal: h.signals.append(signal), raising=False)

    async def parse(raw):
        return frame(raw)

    h.trait.converter = NS(async_parse_map_content=parse)
    return h


def test_one_request_publishes_snapshot_duplicate_and_failure_keep_it(live):
    h = live
    c = h.coordinator
    asyncio.run(h.poll())
    first = c.live_map_frame
    assert (first.map_flag, first.updated_at, first.content.image_content) == (0, h.now, b"png:current")
    assert first.content is not h.trait and first.content.map_data is h.trait.map_data
    asyncio.run(h.poll())
    h.result = None
    asyncio.run(h.poll())
    assert h.calls.count("refresh") == 3 and c.live_map_frame is first
    assert h.signals == ["roborock_plus_live_map_test-vacuum"]


def test_regular_home_refresh_and_late_background_do_not_roll_back(live):
    h = live
    h.on_request = h.coordinator.update_map
    asyncio.run(h.poll())
    assert h.coordinator.live_map_frame.content.raw_api_response == b"full"
    assert h.home.calls == ["discover", "refresh"]
    assert h.calls.count("refresh") == 1
    assert len(h.signals) == 1


def test_newer_background_wins_even_if_sdk_full_map_finishes_last(live):
    h = live
    h.home.during_refresh = h.poll
    asyncio.run(h.coordinator.update_map())
    assert h.coordinator.live_map_frame.content.raw_api_response == b"current"
    assert len(h.signals) == 1


def test_background_response_from_temporary_discovery_floor_is_hidden(live):
    h = live

    async def sample_other_floor():
        h.result = b"temporary-other-floor"
        await h.poll()
        assert h.coordinator.live_map_frame is None

    h.home.during_discovery = sample_other_floor
    asyncio.run(h.coordinator.update_map())
    assert h.coordinator.live_map_frame.content.raw_api_response == b"full"
    assert len(h.signals) == 1


def test_floor_switch_revokes_visible_frame_and_rejects_inflight_aba(live):
    h = live
    asyncio.run(h.poll())

    async def switch_back():
        for floor in (1, 0):
            h.status.current_map = floor
            h.coordinator.observe_live_status()
            assert h.coordinator.live_map_frame is None

    h.result = b"late"
    h.on_request = switch_back
    asyncio.run(h.poll())
    assert h.coordinator.live_map_frame is None
    assert len(h.signals) == 2


def test_duplicate_current_response_still_prevents_older_full_image(live):
    h = live
    asyncio.run(h.poll())
    first = h.coordinator.live_map_frame
    h.home.during_refresh = h.poll
    asyncio.run(h.coordinator.update_map())
    assert h.coordinator.live_map_frame is first
    assert len(h.signals) == 1


def test_successful_home_call_with_no_new_map_keeps_live_image(live):
    h = live
    asyncio.run(h.poll())
    first = h.coordinator.live_map_frame

    async def no_current_map_info():
        return

    h.home.refresh = no_current_map_info
    asyncio.run(h.coordinator.update_map())
    assert h.coordinator.live_map_frame is first
    assert len(h.signals) == 1


@pytest.mark.parametrize("outcome", ["late", "failed", "cancelled", "immediate"])
def test_ha_floor_selector_requires_post_switch_floor_before_publishing(live, monkeypatch, outcome):
    from _garage_pkg import select as select_platform
    from homeassistant.exceptions import HomeAssistantError
    from roborock.exceptions import RoborockException

    h = live
    c = h.coordinator
    monkeypatch.setattr(select_platform, "MAP_SLEEP", 0)
    h.status.in_cleaning = h.status.in_returning = 0
    requested = None

    async def read_status(*args, **kwargs):
        return requested

    monkeypatch.setattr(integration, "async_read_status", read_status)

    async def load(flag):
        assert flag == 1
        await h.poll()  # device can change floor before its status cache does
        assert c.live_map_frame is None
        await c.update_map()
        assert h.home.calls == []
        if outcome == "failed":
            raise RoborockException("map load failed")
        if outcome == "cancelled":
            raise asyncio.CancelledError
        if outcome == "immediate":
            h.status.current_map = flag

    async def refresh():
        h.home.calls.append("refresh")
        h.home.home_map_content[h.status.current_map] = frame(b"confirmed")

    c.properties_api.maps = NS(set_current_map=load)
    h.home.refresh = refresh
    entity = NS(coordinator=c, _available_map_names={1: "upstairs"}, _maps_trait=c.properties_api.maps,
                _home_trait=h.home)
    async def scenario():
        nonlocal requested
        await h.poll()
        select = select_platform.RoborockCurrentMapSelectEntity.async_select_option(entity, "upstairs")
        if outcome in ("failed", "cancelled"):
            with pytest.raises(HomeAssistantError if outcome == "failed" else asyncio.CancelledError):
                await select
        else:
            await select
        if outcome == "immediate":
            assert c.live_map_frame.map_flag == 1
            assert h.home.calls == ["refresh"]
            return
        await h.poll()
        assert c.live_map_frame is None and not h.home.calls
        requested = h.start - timedelta(seconds=1)
        await c._update_status()
        await h.poll()
        assert c.live_map_frame is None
        requested = h.now
        if outcome == "late":
            await c._update_status()
            await h.poll()
            assert c.live_map_frame is None and not h.home.calls
            h.status.current_map = 1
        await c._update_status()
        await h.poll()
        assert c.live_map_frame.map_flag == h.status.current_map
        assert h.home.calls == []
        if outcome == "late":
            # The next normally scheduled full read can now persist the right floor.
            await c.update_map()
            assert h.home.calls == ["discover", "refresh"]
            assert h.home.home_map_content[0].raw_api_response == b"cached"

    asyncio.run(scenario())


def test_floor_load_cannot_interrupt_a_full_home_cache_write(live):
    h = live

    async def scenario():
        writing = asyncio.Event()
        finish = asyncio.Event()
        switched = asyncio.Event()

        async def hold_write():
            writing.set()
            await finish.wait()

        async def select():
            async with h.coordinator.selecting_map(1):
                switched.set()

        h.home.during_refresh = hold_write
        home = asyncio.create_task(h.coordinator.update_map())
        await writing.wait()
        requested = asyncio.create_task(select())
        await asyncio.sleep(0)
        assert not switched.is_set()
        finish.set()
        await asyncio.gather(home, requested)
        assert switched.is_set() and h.home.calls == ["discover", "refresh"]
        assert h.coordinator.live_map_frame is None

    asyncio.run(scenario())
