"""T47. Real V1 sampler, isolated clock, map transport and HA callbacks."""
import asyncio
from datetime import timedelta
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from roborock.devices.traits.v1.map_content import MapContent
from roborock.exceptions import RoborockException

from test_fast_map_pipeline import cleaning, integration, reply


def tick(h, second):
    h.now = h.start + timedelta(seconds=second)
    h.coordinator.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)


def test_render_cadence_retains_latest_without_delaying_coordinates(cleaning, monkeypatch):
    h, c = cleaning, cleaning.coordinator
    monkeypatch.setattr(integration, "perf_counter", lambda: (h.now - h.start).total_seconds())
    renders = []

    async def draw(raw):
        renders.append(raw)
        return MapContent(image_content=b"png", raw_api_response=raw, map_data=NS())

    async def run():
        h.trait.converter.async_parse_map_content = draw
        for n in range(60):
            tick(h, n)
            h.result = reply(150 + n)
            await h.poll()
            assert c.garage_position_sample.x == 150 + n
            if n and n % 5 == 0:
                fire_timer(c)
            await asyncio.sleep(0)
            assert renders == [reply(150 + i) for i in range(0, n + 1, 5)]
        assert h.trait._rpc_channel.send_command.await_count == 60
        assert sum(signal == integration.live_position_signal(c.duid) for _, signal in h.signals) == 60
        tick(h, 60)
        fire_timer(c)
        await asyncio.sleep(0)
        assert renders[-1] == reply(209)
        assert c.map_pipeline_stats["counts"]["accepted"] == 60
        assert c.map_pipeline_stats["render_ms"]["count"] == 13

    asyncio.run(run())


def fire_timer(c):
    # Invoke the queued timer at the simulated deadline, without real sleep.
    assert c._render_timer is not None
    c._render_timer.cancel()
    c._start_pending_render()


@pytest.mark.parametrize("event", ["closing", "collecting", "floor", "unload"])
def test_render_timer_rechecks_context(cleaning, monkeypatch, event):
    h, c = cleaning, cleaning.coordinator
    clock = [0.0]
    monkeypatch.setattr(integration, "perf_counter", lambda: clock[0])
    draw = h.trait.converter.async_parse_map_content = AsyncMock(
        side_effect=lambda raw: MapContent(image_content=b"png", raw_api_response=raw, map_data=NS()))

    async def run():
        await h.poll()
        await c._render_task
        clock[0] = 1
        tick(h, 1)
        h.result = reply(160)
        await h.poll()
        await asyncio.sleep(0)
        timer = c._render_timer
        assert timer and draw.await_count == 1
        if event in ("floor", "unload"):
            if event == "floor":
                c._change_live_map_floor(1)
                h.status.current_map = 1
                c.garage_status_sample["map_flag"] = 1
                c._queue_map_render(c._begin_live_map_read(), reply(171), h.now)
                await c._render_task
                assert draw.await_count == 2
            else:
                monkeypatch.setattr(type(c).__base__, "async_shutdown", AsyncMock())
                await c.async_shutdown()
            assert timer.cancelled() and c._pending_render is None
            return
        setattr(h.door, "closing" if event == "closing" else "collecting_close_position", True)
        clock[0] = 5
        fire_timer(c)
        await asyncio.sleep(0)
        assert draw.await_count == 1 and c._pending_render is None

    asyncio.run(run())


def test_statistics_roll_over_and_never_retain_payloads():
    from _garage_pkg.map_pipeline_stats import MapPipelineStats
    stats = MapPipelineStats()
    assert stats.snapshot()["last_result"] is None
    stats.record(-1, "dock_position_conflict", None, None)
    assert stats.snapshot()["last_result"] == "dock_position_conflict"
    for i in range(61):
        stats.record(i, "accepted" if i else "rpc_failed", i, i / 2)
    stats.rendered(0, 500)
    stats.rendered(60, 7)
    snap = stats.snapshot()
    assert snap["last_result"] == "accepted"
    assert snap["counts"]["accepted"] == 60 and snap["counts"]["rpc_failed"] == 0
    assert snap["rpc_ms"] == {"count": 60, "last": 60, "p95": 57, "max": 60}
    assert snap["coordinates_ms"]["max"] == 30
    assert snap["render_ms"] == {"count": 1, "last": 7, "p95": 7, "max": 7}
    snap["counts"]["accepted"] = 0
    assert stats.snapshot()["counts"]["accepted"] == 60


def test_timing_and_failures_are_recorded_once(cleaning, monkeypatch, caplog):
    h, c = cleaning, cleaning.coordinator
    clock = [0.0]
    h.door.collecting_close_position = True
    monkeypatch.setattr(integration, "perf_counter", lambda: clock[0])
    parse = integration.parse_map_coordinates

    def coordinates(raw):
        clock[0] += .002
        return parse(raw)

    async def read(_):
        clock[0] += .801
        if h.result is None:
            raise RoborockException("omitted")
        return h.result

    monkeypatch.setattr(integration, "parse_map_coordinates", coordinates)
    h.trait._rpc_channel.send_command = read

    async def run():
        with caplog.at_level(logging.WARNING):
            for raw in (reply(), reply(), b"bad frame", None):
                h.result = raw
                await h.poll()
        snap = c.map_pipeline_stats
        assert snap["rpc_ms"]["count"] == 4
        assert snap["rpc_ms"]["last"] == pytest.approx(801)
        assert snap["coordinates_ms"]["last"] == pytest.approx(2)
        assert snap["render_ms"]["last"] is None
        for outcome in ("accepted", "duplicate", "invalid_frame", "rpc_failed"):
            assert snap["counts"][outcome] == 1
        assert "rpc_ms=801" in caplog.text and "bad frame" not in caplog.text
        assert len([r for r in caplog.records if "rpc_ms=" in r.message]) == 1
        assert h.signals == [(c.hass, integration.live_position_signal(c.duid))] * 2

    asyncio.run(run())


def test_shutdown_stops_sampler_and_diagnostics_once(cleaning, monkeypatch):
    h, c = cleaning, cleaning.coordinator

    async def run():
        monkeypatch.setattr(type(c).__base__, "async_shutdown", AsyncMock())
        remove = c._remove_v1_diagnostics_ready_callback = Mock()
        c._map_position_task = task = asyncio.create_task(asyncio.Event().wait())
        await c.async_shutdown()
        await c.async_shutdown()
        assert task.cancelled()
        assert c._remove_v1_diagnostics_ready_callback is None
        remove.assert_called_once_with()

    asyncio.run(run())


def test_duplicate_only_signals_when_stuck_changes(cleaning):
    h, c = cleaning, cleaning.coordinator
    h.door.collecting_close_position = True
    c._stuck_tracker = NS(is_stuck=False)

    async def run():
        await h.poll()
        h.signals.clear()
        c._observe_stuck_detection = lambda: setattr(c._stuck_tracker, "is_stuck", True)
        await h.poll()
        await h.poll()
        assert h.signals == [(c.hass, integration.live_position_signal(c.duid))]
        assert c.map_pipeline_stats["counts"]["duplicate"] == 2

    asyncio.run(run())
