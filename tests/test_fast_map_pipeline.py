"""Offline checks of the production coordinator with scripted V1 responses."""

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import garage_pkg_loader  # noqa: F401
import pytest
from _garage_pkg.v1_map_access import map_slot, position_content
from live_map_harness import Harness, integration
from roborock.devices.traits.v1.map_content import MapContent
from test_v1_garage_position import departing, reply


@pytest.fixture
def cleaning(monkeypatch):
    h = Harness(monkeypatch)
    c = h.coordinator
    c._device = NS(duid="real-protocol", is_local_connected=True)
    c.hass = NS(is_stopping=False)
    c.config_entry = NS(options={"v1_map_position_poll_interval": 1}, data={},
                        async_create_background_task=lambda hass, coro, **kw: asyncio.create_task(coro))
    c.is_official_cloud = False
    c.garage_status_sample = {"request_started_at": h.start, "sampled_at": h.start,
                             "map_flag": 0, "in_returning": 0}
    c._last_map_position_attempt = c._map_position_task = None
    h.status.in_returning = 0
    h.door = NS(robot=NS(docked=False))
    c.garage_runtime = NS(controller=h.door, observe_live_status=lambda *a, **kw: None)
    departing(h, h.door)
    h.door.open_confirmed = lambda: False
    h.result = reply()
    h.trait._rpc_channel.send_command = AsyncMock(side_effect=lambda *_: h.result)
    h.signals = []
    monkeypatch.setattr(integration, "async_dispatcher_send", lambda *a: h.signals.append(a))
    return h


def test_closing_has_coordinates_without_any_render(cleaning):
    h, c = cleaning, cleaning.coordinator
    h.door.collecting_close_position = True
    h.trait.converter.async_parse_map_content = AsyncMock(side_effect=AssertionError("render during close"))
    asyncio.run(h.poll())
    assert c.garage_position_sample.x == 150
    assert position_content(c).raw_api_response == h.result
    assert c.resolve_vacuum_position().x == 150
    assert h.trait.raw_api_response == b"previous" and c.live_map_frame is None
    assert h.trait._rpc_channel.send_command.await_count == 1
    h.now += timedelta(seconds=2, microseconds=1)
    assert c.garage_position_sample is None and not c.resolve_vacuum_position().trusted


def test_slow_render_never_blocks_samples_and_only_latest_pending_runs(cleaning, monkeypatch):
    clock = [0.]
    monkeypatch.setattr(integration, "perf_counter", lambda: clock[0])
    h, c = cleaning, cleaning.coordinator
    started, allow = asyncio.Event(), asyncio.Event()
    renders = []

    async def slow(raw):
        renders.append(raw)
        started.set()
        await allow.wait()
        return MapContent(image_content=b"png", raw_api_response=raw, map_data=NS(path=raw))

    async def scenario():
        h.trait.converter.async_parse_map_content = slow
        await asyncio.wait_for(h.poll(), 1)
        await asyncio.wait_for(started.wait(), 1)
        for x in (160, 170):
            h.now += timedelta(seconds=1)
            c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
            h.result = reply(x)
            await asyncio.wait_for(h.poll(), 1)
            assert c.garage_position_sample.x == x
        latest = c.garage_position_sample
        assert renders == [reply()]
        clock[0] = 5
        allow.set()
        await asyncio.wait_for(c._render_task, 1)
        assert renders == [reply(), reply(170)]
        assert c.live_map_frame.content.raw_api_response == reply(170)
        assert c.garage_position_sample is latest
        assert h.trait._rpc_channel.send_command.await_count == 3

    asyncio.run(scenario())


def test_locked_pause_reader_needs_new_dispatch(cleaning):
    c = cleaning.coordinator
    calls = []

    async def fresh():
        async with map_slot(c, independent=True):
            calls.append("new")

    async def scenario():
        async with map_slot(c):
            calls.append("pre-pause")
            task = asyncio.create_task(fresh())
            await asyncio.sleep(0)
            assert not task.done() and calls == ["pre-pause"]
        await task
        assert calls == ["pre-pause", "new"] and c._independent_map_reads == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["robot", "charger", "bad_bytes", "external_read", "replay"])
def test_fast_frame_never_borrows_old_verification(cleaning, monkeypatch, change):
    h, c = cleaning, cleaning.coordinator
    h.door.collecting_close_position = True
    asyncio.run(h.poll())
    assert c.garage_position_sample.x == 150
    h.result = reply(170)
    if change in ("robot", "charger"):
        data = integration.parse_map_coordinates(h.result)
        key = "vacuum_position" if change == "robot" else "charger"
        other = getattr(data, key)._replace(x=500)
        monkeypatch.setattr(integration, "parse_map_coordinates",
                            lambda raw: data._replace(**{key: other}))
    elif change == "bad_bytes":
        h.result = h.result[:-1]
    elif change == "replay":
        asyncio.run(h.poll())
        assert c.garage_position_sample.x == 170
        h.result = reply(sequence=3)
    if change == "external_read":
        h.trait.raw_api_response = reply(900)
    else:
        asyncio.run(h.poll())
    assert c.garage_position_sample is None
    assert position_content(c).map_data is None
    assert not c.resolve_vacuum_position().trusted
    assert not c.garage_departure_map_ready


def test_duplicate_does_not_buy_two_more_seconds(cleaning):
    h, c = cleaning, cleaning.coordinator
    h.door.collecting_close_position = True
    asyncio.run(h.poll())
    first = c.garage_position_sample
    assert first.requested_at == h.start
    h.now += timedelta(seconds=1)
    c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
    h.result = reply(sequence=11)
    asyncio.run(h.poll())
    assert c.garage_position_sample is first and c.last_map_position_update == h.start
    h.now += timedelta(seconds=1, microseconds=1)
    assert c.garage_position_sample is None and not c.resolve_vacuum_position().trusted


@pytest.mark.parametrize("phase", ["returning_home", "going_to_wash_the_mop", "paused", "manual"])
def test_return_guard_reserves_new_read_through_pause(cleaning, phase):
    h, c = cleaning, cleaning.coordinator
    c.properties_api.home = NS(discover_home=AsyncMock(), refresh=AsyncMock())
    if phase == "manual":
        h.door.task_in_progress = False
        c.garage_runtime._manual_return_pending = True
        h.status.state = "idle"
    else:
        h.door.return_in_progress = phase == "paused"
        h.status.state = phase

    async def run():
        await c.update_map()
        c._schedule_map_position_update(h.status)
        await h.poll()
        assert c.position_poll_owns_map and c._map_position_task is None
        c.properties_api.home.discover_home.assert_not_awaited()
        h.trait._rpc_channel.send_command.assert_not_awaited()
        h.status.state = "charging"
        c.garage_runtime._manual_return_pending = False
        assert not c.position_poll_owns_map

    asyncio.run(run())


def test_full_read_crossing_floor_change_cannot_refresh_old_coordinates(cleaning):
    h, c = cleaning, cleaning.coordinator
    h.door.task_in_progress = False

    async def switch(_):
        for floor in (1, 0):
            h.status.current_map = floor
            c.observe_live_status()
        return reply()

    h.trait._rpc_channel.send_command = switch
    asyncio.run(h.poll())
    assert c.live_map_frame is None and c.garage_position_sample is None
    assert c.last_map_position_update is None and not c.resolve_vacuum_position().trusted
    assert position_content(c).map_data is None


@pytest.mark.parametrize("outcome", ["no_frame", "floor_aba", "changed_trait", "new_frame"])
def test_home_refresh_after_cleaning_cannot_retime_an_old_sdk_map(cleaning, outcome):
    h, c = cleaning, cleaning.coordinator
    h.door.collecting_close_position = True
    home = c.properties_api.home = NS(discover_home=AsyncMock(), home_map_content={})

    async def refresh():
        if outcome == "no_frame":
            return  # SDK returns early when the current map is unknown.
        if outcome == "floor_aba":
            for floor in (1, 0):
                h.status.current_map = floor
                c.observe_live_status()
        h.trait.raw_api_response = reply(175)
        h.trait.map_data = integration.parse_map_coordinates(h.trait.raw_api_response)
        home.home_map_content[0] = MapContent(
            image_content=b"png", raw_api_response=h.trait.raw_api_response, map_data=h.trait.map_data,
        )
        if outcome == "changed_trait":
            h.trait.raw_api_response = reply(200)

    async def run():
        await h.poll()
        assert c.resolve_vacuum_position().x == 150
        h.door.collecting_close_position = h.door.task_in_progress = False
        h.now += timedelta(seconds=3)
        home.refresh = refresh
        await c.update_map()
        assert c.garage_position_sample is None
        if outcome == "new_frame":
            assert c.last_map_position_update == h.now and c.resolve_vacuum_position().x == 175
        else:
            assert c.last_map_position_update != h.now and not c.resolve_vacuum_position().trusted

    asyncio.run(run())


@pytest.mark.parametrize("event", ["floor_aba", "close", "shutdown", "failure", "settle"])
def test_renderer_cannot_resurrect_or_revoke_a_position(cleaning, monkeypatch, event):
    h, c = cleaning, cleaning.coordinator
    started, release = asyncio.Event(), asyncio.Event()

    async def render(raw):
        started.set()
        await release.wait()
        if event == "failure":
            raise ValueError("image conversion failed")
        return MapContent(image_content=b"png", raw_api_response=raw, map_data=NS())

    async def scenario():
        h.trait.converter.async_parse_map_content = render
        await h.poll()
        await asyncio.wait_for(started.wait(), 1)
        first = c.garage_position_sample
        assert first is not None
        if event == "floor_aba":
            for floor in (1, 0):
                h.status.current_map = floor
                c.observe_live_status()
        elif event == "close":
            h.door.collecting_close_position = True
        elif event == "settle":
            h.door.open_confirmed = lambda: True
            h.door._window = NS(first_end=0)
        elif event == "shutdown":
            monkeypatch.setattr(type(c).__base__, "async_shutdown", AsyncMock())
            await c.async_shutdown()
            assert c._render_task.cancelled()
        release.set()
        await asyncio.gather(c._render_task, return_exceptions=True)
        assert c.live_map_frame is None
        assert h.signals == [(c.hass, integration.live_position_signal(c.duid))]
        if event == "floor_aba":
            assert c.garage_position_sample is None
        elif event != "shutdown":
            assert c.garage_position_sample is first

    asyncio.run(scenario())


@pytest.mark.parametrize("stall", ["render", "transport"])
def test_dec29_render_and_transport_are_different_failures(cleaning, stall):
    """Replay measured request ages, varying only the simulated source of delay."""
    trace = json.loads((Path(__file__).parent / "fixtures/garage_close_20261229.json").read_text())
    h, c = cleaning, cleaning.coordinator
    start = trace["expired"] - trace["map_age"]
    pending = trace["expired"] - trace["rpc_age"]
    blocked = asyncio.Event()
    permit = asyncio.Event()
    latest = reply(300)
    requests = []

    def clock(at, age=0):
        h.now = h.start + timedelta(seconds=at)
        status = h.now - timedelta(seconds=age)
        c.garage_status_sample.update(request_started_at=status, sampled_at=status)

    async def request(command):
        requests.append(h.now)
        if len(requests) == 1:
            clock(start + .3)
            return reply()
        if stall == "transport":
            blocked.set()
            await permit.wait()
        else:
            clock(pending + .3)
        return latest

    async def render(raw):
        blocked.set()
        await permit.wait()
        return MapContent(image_content=b"png", raw_api_response=raw, map_data=NS())

    async def scenario():
        h.trait._rpc_channel.send_command = request
        h.trait.converter.async_parse_map_content = render
        h.door.collecting_close_position = stall == "transport"
        clock(start)
        await h.poll()
        if stall == "render":
            await asyncio.wait_for(blocked.wait(), 1)
            h.door.collecting_close_position = True
        clock(pending)
        work = asyncio.create_task(h.poll())
        if stall == "transport":
            await asyncio.wait_for(blocked.wait(), 1)
        else:
            await asyncio.wait_for(work, 1)
        clock(trace["expired"], trace["status_age"])
        assert len(requests) == 2 and (requests[1] - requests[0]).total_seconds() == pytest.approx(1.001)
        if stall == "transport":
            assert c.garage_position_sample is None
            assert not c.resolve_vacuum_position().trusted
        else:
            assert c.garage_position_sample.x == 300
            assert c.garage_position_sample.requested_at == requests[1]
        permit.set()
        await work
        if c._render_task is not None:
            await c._render_task
        assert c.live_map_frame is None

    asyncio.run(scenario())
