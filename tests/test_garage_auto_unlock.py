"""Replay the November 29 close/open race in an isolated Home Assistant."""
from __future__ import annotations

import asyncio

import pytest
from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import event as event_helper
from homeassistant.setup import async_setup_component

from garage_automation_fixtures import load_garage_automation

DOOR = "cover.vacuum_garage_door"
CONTACT = "binary_sensor.vacuum_garage_door_close_state"
OPEN_AFTER_CLOSE = 6.259437


@pytest.mark.parametrize(("target", "contact_change", "expected"), [
    pytest.param(DOOR, None, [], id="recorded-opening"),
    pytest.param(["cover.other", DOOR], None, [], id="opening-multiple"),
    pytest.param("all", None, [], id="opening-all"),
    pytest.param("cover.other", None, [[DOOR]], id="different-door"),
    pytest.param(None, None, [[DOOR]], id="normal-close"),
    pytest.param(None, "unavailable", [], id="contact-reconnect"),
    pytest.param(None, "unknown", [], id="contact-still-lost"),
    pytest.param(DOOR, "on", [], id="new-close-after-cancellation"),
])
def test_unlock_is_bound_to_one_closed_cycle(tmp_path, monkeypatch, target, contact_change, expected):
    async def replay():
        config = load_garage_automation("vacuum_garage_door_auto_unlock.yaml")
        hass = HomeAssistant(str(tmp_path))
        hass.config.skip_pip = True
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        assert await async_load_base_functionality(hass)
        stopped = []
        alerts = []

        @callback
        def warn(call):
            alerts.append(call.data["level"])


        @callback
        def stop(call):
            stopped.append(call.data["entity_id"])

        @callback
        def noop(_call):
            pass

        hass.services.async_register("cover", "stop_cover", stop)
        hass.services.async_register("cover", "open_cover", noop)
        hass.services.async_register("script", "alert_notify", warn)
        hass.services.async_register("script", "no_notification", noop)
        assert await async_setup_component(hass, "automation", {"automation": [config]})
        await hass.async_start()
        await hass.async_block_till_done()
        loop = asyncio.get_running_loop()
        real_loop_time = loop.time
        real_utc = event_helper.time_tracker_timestamp
        offset = 0.0
        monkeypatch.setattr(loop, "time", lambda: real_loop_time() + offset)
        monkeypatch.setattr(event_helper, "time_tracker_timestamp", lambda: real_utc() + offset)

        async def advance(seconds):
            nonlocal offset
            offset = seconds
            # Drain event callbacks without waiting on the in-flight script delay.
            for _ in range(12):
                await asyncio.sleep(0)

        try:
            hass.states.async_set(CONTACT, "on")
            await advance(0)
            # 10:31:20.891498 Asia/Shanghai. The later open command came while
            # the close magnet still reported off. Keep it there throughout.
            hass.states.async_set(CONTACT, "off")
            await advance(0)
            if target is not None:
                await advance(OPEN_AFTER_CLOSE)
                await hass.services.async_call("cover", "open_cover", {"entity_id": target}, blocking=True)
                await advance(OPEN_AFTER_CLOSE)
            if contact_change is not None:
                await advance(7)
                hass.states.async_set(CONTACT, contact_change)
                await advance(8)
                if contact_change != "unknown":
                    hass.states.async_set(CONTACT, "off")
                await advance(8)
            await advance(9.9)
            assert stopped == []
            await advance(10.05)
            assert stopped == expected
            assert alerts == (["warning"] if contact_change in ("unknown", "unavailable") else [])
            if contact_change is not None:
                await advance(17.9)
                assert stopped == []
                await advance(18.05)
                assert stopped == ([[DOOR]] if contact_change == "on" else [])
        finally:
            await hass.async_stop()

    asyncio.run(replay())
