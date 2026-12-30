"""A2 uses a single ordinary poll slot and the signed floor, without a wall check."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from test_cabinet_close_geometry import CHANGED_WALLS, opened, position_frame
from test_fast_map_pipeline import cleaning  # noqa: F401
from _garage_pkg.garage_guard_position import async_read_once, outside


@pytest.mark.parametrize(("x", "offset", "expected"), [
    (3200, 172, True), (1601, 0, True), (1600, 0, False),
    (1620, 40, False), (1580, -40, False),
])
def test_startup_uses_both_edges_without_strict_walls(monkeypatch, x, offset, expected):
    rig = opened(monkeypatch)
    rt = rig.runtime
    position_frame(rig, 2, CHANGED_WALLS, x=x, charger=(offset, 0))
    rt.controller.task_in_progress = False
    rt._require_passage_map_reference = lambda *a: pytest.fail("strict wall comparison")
    rt.coordinator.properties_api.home.current_map_data = None
    assert outside(rt, rt.controller.robot) is expected
    assert not rig.robot.events


@pytest.mark.parametrize("change", ["floor", "revoked", "generation", "older", "old", "raw", "returning"])
def test_no_cabinet_exemption_from_unverified_position(monkeypatch, change):
    rig = opened(monkeypatch)
    rt = rig.runtime
    position_frame(rig, 2, CHANGED_WALLS)
    robot = rt.controller.robot
    if change == "floor":
        rt.coordinator.properties_api.status.current_map = 1
    elif change == "revoked":
        rig.record["revision"] = "changed"
    elif change == "generation":
        rt.coordinator.position_saved_at = rt.coordinator.properties_api.maps.current_map_info.add_time
        rt.coordinator.properties_api.maps.current_map_info.add_time += 1
    elif change == "older":
        rt.coordinator.properties_api.maps.current_map_info.add_time -= 1
    elif change == "old":
        rig.robot.now += 60
    elif change == "raw":
        rig.trait.raw_api_response = b"replacement"
    elif change == "returning":
        robot = robot._replace(in_returning=1)
    assert outside(rt, robot) is None


def unmanaged(h):
    c = h.coordinator
    c.config_entry.options["garage_bindings"] = {c.duid: {"enabled": True}}
    rt = c.garage_runtime
    rt.closed = False
    rt.coordinator = c
    rt.controller.task_in_progress = False
    c.properties_api.maps = NS(current_map_info=NS(map_flag=0, add_time=123), refresh=AsyncMock())
    c.observe_live_status()
    rt.robot_observation = lambda: NS(position_sample=c.garage_position_sample)
    return rt


@pytest.mark.parametrize("case", ["cold", "in_flight", "waiting", "cloud", "stale", "generation"])
def test_startup_sampling_shares_slot_and_limits(cleaning, monkeypatch, case):
    h, c = cleaning, cleaning.coordinator
    rt = unmanaged(h)
    maps = c.properties_api.maps
    monkeypatch.setattr("_garage_pkg.garage_guard_position.outside",
                        lambda runtime, robot: True if robot.position_sample else None)
    if case == "cloud":
        c.is_official_cloud = True
    if case == "waiting":
        c._last_map_position_attempt = h.now
    if case == "generation":
        maps.current_map_info = None
        maps.refresh.side_effect = lambda: setattr(maps, "current_map_info", NS(map_flag=0, add_time=123))
    if case == "stale":
        def late(*args):
            h.now += timedelta(seconds=3)
            return h.result
        h.trait._rpc_channel.send_command.side_effect = late

    async def run():
        if case in ("cold", "in_flight"):
            c.garage_runtime = None
            assert c.position_poll_owns_map
            c._schedule_map_position_update(h.status)
            if case == "cold":
                await c._map_position_task
            c.garage_runtime = rt
        result = await async_read_once(rt)
        assert result is (True if case in ("cold", "in_flight", "generation") else None)
        assert h.trait._rpc_channel.send_command.await_count == int(case not in ("cloud", "waiting"))
        assert maps.refresh.await_count == int(case == "generation")

    asyncio.run(run())


@pytest.mark.parametrize("change", ["epoch", "closed", "replaced"])
def test_startup_refresh_rechecks_owner_and_epoch(cleaning, monkeypatch, change):
    h, c = cleaning, cleaning.coordinator
    rt = unmanaged(h)
    maps = c.properties_api.maps
    maps.current_map_info = None

    async def refresh():
        if change == "closed":
            rt.closed = True
        elif change == "replaced":
            c.garage_runtime = None
        else:
            c._position_epoch += 1
        maps.current_map_info = NS(map_flag=0, add_time=123)

    maps.refresh.side_effect = refresh
    monkeypatch.setattr("_garage_pkg.garage_guard_position.outside",
                        lambda *_: pytest.fail("stale position reached geometry"))
    assert asyncio.run(async_read_once(rt)) is None
    assert c.position_saved_at is None
    maps.refresh.assert_awaited_once()
    assert h.trait._rpc_channel.send_command.await_count == 1


def test_cancelled_startup_probe_does_not_cancel_shared_poll(cleaning):
    h, c = cleaning, cleaning.coordinator
    rt = unmanaged(h)
    started, release = asyncio.Event(), asyncio.Event()

    async def read(*args):
        started.set()
        await release.wait()
        return h.result

    async def run():
        h.trait._rpc_channel.send_command.side_effect = read
        probe = asyncio.create_task(async_read_once(rt))
        await asyncio.wait_for(started.wait(), 1)
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
        assert not c._map_position_task.done()
        release.set()
        await c._map_position_task
        assert c.garage_position_sample.x == 150

    asyncio.run(run())


def test_new_frame_notifies_guard_before_next_status(cleaning):
    h, c = cleaning, cleaning.coordinator
    rt = unmanaged(h)
    seen = []
    rt.observe_guard_position = lambda: seen.append((c.garage_position_sample.x, c.position_saved_at))
    asyncio.run(h.poll())
    assert seen == [(150, 123)]
