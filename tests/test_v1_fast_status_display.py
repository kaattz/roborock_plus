"""Publish V1 activity to both existing HA entities independently of map work."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import PlatformData
from homeassistant.helpers.update_coordinator import UpdateFailed
from roborock import RoborockStateCode as State
from roborock.roborock_typing import RoborockCommand

from custom_components.roborock_plus import coordinator as module
from custom_components.roborock_plus.sensor import SENSOR_DESCRIPTIONS, RoborockSensorEntity
from custom_components.roborock_plus.vacuum import RoborockVacuum
from test_garage_direct_status import coordinator_with_status_rpc


@asynccontextmanager
async def entities(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    state = State.returning_home

    async def status_rpc(command):
        assert command == RoborockCommand.GET_STATUS
        return {"state": int(state), "map_status": 0, "in_cleaning": 0, "in_returning": 1}

    c = coordinator_with_status_rpc(status_rpc)
    c.hass = hass
    c._device = SimpleNamespace(duid="test", is_local_connected=True)
    c.device_info = {}
    c.config_entry = SimpleNamespace(options={})
    c.last_update_success = True
    api = c.properties_api
    api.status.state = state
    api.status.fan_speed_options = []
    api.home = api.maps = api.dnd = api.consumables = api.clean_summary = None
    api.command = SimpleNamespace(send=AsyncMock(return_value={"result": "ok"}))
    c.data = SimpleNamespace(status=api.status)
    c.async_add_listener = Mock(return_value=lambda: None)
    c.async_refresh = AsyncMock()
    with patch.object(module.dt_util, "utcnow", return_value=datetime(2026, 11, 21, tzinfo=UTC)):
        await c._update_status()
    vacuum = RoborockVacuum(c)
    description = next(d for d in SENSOR_DESCRIPTIONS if d.key == "status")
    sensor = RoborockSensorEntity(c, description)
    cleanup = []
    for entity, entity_id in ((vacuum, "vacuum.test"), (sensor, "sensor.test_status")):
        platform_data = PlatformData(hass, domain=entity_id.split(".")[0], platform_name="roborock_plus")
        platform = SimpleNamespace(
            platform_data=platform_data, platform_name="roborock_plus", domain=platform_data.domain,
            config_entry=None,
        )
        entity.entity_id = entity_id
        entity.async_on_remove = cleanup.append
        # No existing entity registry entry or user options in this fresh instance.
        with patch.object(er, "async_get", return_value=SimpleNamespace(async_get_entity_id=lambda *_: None)):
            entity.add_to_platform_start(hass, platform, None)
        await entity.add_to_platform_finish()

    def ha_states():
        return hass.states.get(vacuum.entity_id).state, hass.states.get(sensor.entity_id).state

    def next_state(value):
        nonlocal state
        state = value

    try:
        yield c, vacuum, sensor, ha_states, next_state
    finally:
        for remove in cleanup:
            remove()
        await hass.async_stop()


def test_both_confirmed_transitions_reach_subscribed_entities_during_12s_map_read(tmp_path, monkeypatch):
    async def scenario():
        async with entities(tmp_path) as (c, vacuum, sensor, ha_states, next_state):
            now = datetime(2026, 11, 22, tzinfo=UTC)
            monkeypatch.setattr(module.dt_util, "utcnow", lambda: now)
            c.last_update_state = State.segment_cleaning.name
            c._local_status_poll_interval = timedelta(seconds=1)
            c._should_refresh_full_data = lambda _: False
            c._verify_api = AsyncMock()
            c._schedule_map_position_update = Mock()
            map_started, map_done = asyncio.Event(), asyncio.Event()

            async def delayed_map():
                map_started.set()
                await map_done.wait()

            c.update_map = delayed_map
            refresh = asyncio.create_task(c._async_update_data())
            try:
                async with asyncio.timeout(1):
                    await map_started.wait()
                for raw_state, activity in (
                    (State.paused, "paused"), (State.returning_home, "returning"),
                ):
                    now += timedelta(seconds=1)
                    next_state(raw_state)
                    async with asyncio.timeout(1):
                        if raw_state == State.paused:
                            await c.async_read_garage_status()
                        else:
                            await c._update_status()  # normal status poll observes resume
                        await c.hass.async_block_till_done()
                    assert ha_states() == (activity, raw_state.name)
                    assert not map_done.is_set()
                now += timedelta(seconds=10)
            finally:
                map_done.set()
                await refresh
            assert c._schedule_map_position_update.call_count == 1

    asyncio.run(scenario())


def test_older_response_cannot_rewind_either_entity(tmp_path, monkeypatch):
    async def scenario():
        async with entities(tmp_path) as (c, vacuum, sensor, ha_states, next_state):
            now = datetime(2026, 11, 22, tzinfo=UTC)
            monkeypatch.setattr(module.dt_util, "utcnow", lambda: now)
            next_state(State.paused)
            await c.async_read_garage_status()
            await c.hass.async_block_till_done()
            # Model a late ordinary response which overwrites the mutable SDK trait.
            async def old_response(coordinator, status, **kwargs):
                status.state = State.returning_home
                return now - timedelta(seconds=1)

            monkeypatch.setattr(module, "async_read_status", old_response)
            await c._update_status()
            await c.hass.async_block_till_done()
            assert (vacuum.activity, sensor.native_value) == ("paused", "paused")
            assert ha_states() == ("paused", "paused")

    asyncio.run(scenario())


def test_only_pause_ack_preserves_both_entity_states(tmp_path):
    async def scenario():
        async with entities(tmp_path) as (c, vacuum, sensor, ha_states, _):
            await vacuum.async_pause()
            c.properties_api.command.send.assert_awaited_once_with(RoborockCommand.APP_PAUSE, params=None)
            await c.hass.async_block_till_done()
            assert (vacuum.activity, sensor.native_value) == ("returning", "returning_home")
            assert ha_states() == ("returning", "returning_home")

    asyncio.run(scenario())


@pytest.mark.parametrize("reply", [{"map_status": 0}, {"map_status": 0, "state": 10000}])
def test_invalid_direct_reply_cannot_publish_cached_pause(tmp_path, reply):
    async def scenario():
        async with entities(tmp_path) as (c, vacuum, sensor, ha_states, _):
            c.properties_api.status.state = State.paused  # SDK cache already changed
            c.properties_api.status._rpc_channel.send_command = AsyncMock(return_value=reply)
            with pytest.raises(UpdateFailed):
                await c.async_read_garage_status()
            await c.hass.async_block_till_done()
            assert (vacuum.activity, sensor.native_value) == ("returning", "returning_home")
            assert ha_states() == ("returning", "returning_home")

    asyncio.run(scenario())
