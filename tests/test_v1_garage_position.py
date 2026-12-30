"""Exercise the existing V1 polling path with the SDK trait and native map blocks."""

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from live_map_harness import Harness, integration
from test_door_sweep_map_reference import frame, image_block, position_block


def reply(x=150, sequence=1):
    return frame(
        position_block(8, (x, 250)),
        position_block(1, (100, 200)),
        image_block(left=0, top=0, width=120, height=20),
        sequence=sequence,
    )


@pytest.fixture
def live(monkeypatch):
    h = Harness(monkeypatch)
    c = h.coordinator
    c._device = NS(duid="v1")
    c.hass = NS(is_stopping=False)
    monkeypatch.setattr(integration, "async_dispatcher_send", lambda *_: None)
    c.config_entry = NS(options={}, data={})
    c.is_official_cloud = False
    c.garage_status_sample = {
        "request_started_at": h.start, "sampled_at": h.start, "state": "idle",
        "map_flag": 0, "in_cleaning": 0, "in_returning": 0,
    }
    h.status.in_cleaning = h.status.in_returning = 0
    h.parsed.charger = NS(x=100, y=200)
    h.result = reply()
    return h


def test_dec29_close_map_stream(live, monkeypatch, caplog):
    """Actual request ages and status timing, synthetic distinct native map blocks."""
    trace = json.loads((Path(__file__).parent / "fixtures/garage_close_20261229.json").read_text())
    h, c = live, live.coordinator
    c.config_entry.options = {"v1_map_position_poll_interval": 1}
    c.hass = NS(is_stopping=False)
    c.garage_runtime = NS(controller=NS())
    departing(h, c.garage_runtime.controller)
    c._last_map_position_attempt = None
    assert c._position_max_age() == timedelta(seconds=2)
    previous = trace["expired"] - trace["map_age"]
    pending = trace["expired"] - trace["rpc_age"]
    number = 0

    def clock(second, status_age=0.0):
        h.now = h.start + timedelta(seconds=second)
        status = h.now - timedelta(seconds=status_age)
        c.garage_status_sample.update(request_started_at=status, sampled_at=status)

    async def frame_at(second, duration=0.3):
        nonlocal number
        number += 1
        clock(second)

        async def request(_command):
            clock(second + duration)
            return reply(150 + number)

        monkeypatch.setattr(h.trait._rpc_channel, "send_command", request)
        c.garage_runtime.controller.departure_settling = True
        await h.poll()
        assert c.garage_position_sample is not None

    async def replay():
        for i in range(17):
            await frame_at(previous - 16 + i)
        assert c.garage_departure_map_ready
        c._position_requested_at = h.start + timedelta(seconds=pending)
        clock(previous + 1.9)
        assert c.garage_position_sample is not None
        assert not c.garage_departure_map_ready
        clock(trace["expired"], trace["status_age"])
        assert c.garage_position_sample is None
        assert "reason=expired age=2.088s" in caplog.text and "rpc_age=1.087" in caplog.text
        # The actual completion time was not logged. Simulate the late response.
        await frame_at(pending, 1.1)
        assert not c.garage_departure_map_ready
        for i in range(15):
            await frame_at(pending + 1.2 + i)
        assert not c.garage_departure_map_ready
        await frame_at(pending + 16.2)
        assert c.garage_departure_map_ready
        # A near miss between two controller checks must also break continuity.
        await frame_at(pending + 17.2, 0.91)
        assert not c.garage_departure_map_ready

    asyncio.run(replay())


@pytest.mark.parametrize("loss", ["duplicate", "failure"])
def test_departure_blocks_on_missed_read_before_expiry(live, monkeypatch, loss):
    h, c = live, live.coordinator
    c.config_entry.options = {"v1_map_position_poll_interval": 1}
    c._last_map_position_attempt = None
    c.hass = NS(is_stopping=False)
    c.garage_runtime = NS(controller=NS())
    departing(h, c.garage_runtime.controller)

    async def request(_command):
        h.now += timedelta(milliseconds=100)
        if tick == 17:
            if loss == "failure":
                raise ValueError("no map response")
            return reply(166)
        return reply(150 + tick)

    monkeypatch.setattr(h.trait._rpc_channel, "send_command", request)
    c.garage_runtime.controller.departure_settling = True
    for tick in range(19):
        h.now = h.start + timedelta(seconds=tick)
        c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
        asyncio.run(h.poll())
        assert c.garage_position_sample is not None
        assert c.garage_departure_map_ready is (tick == 16)


def test_position_identity_is_not_status_time_or_last_success(live):
    h, c = live, live.coordinator
    asyncio.run(h.poll())
    first = c.garage_position_sample
    assert first.requested_at == h.start and first.completed_at == h.now
    assert (first.map_flag, first.duid, first.state) == (0, "v1", "idle")
    assert (first.x, first.y, first.charger_x, first.charger_y) == (150, 250, 100, 200)
    c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
    for raw in (reply(), reply(sequence=2), None):
        h.result = raw
        asyncio.run(h.poll())
        assert c.garage_position_sample is first
    assert h.calls.count("refresh") == 4
    h.now = h.start + timedelta(seconds=10)
    assert c.garage_position_sample is first
    h.now += timedelta(microseconds=1)
    c.note_map_position_sample()
    assert c.is_map_position_fresh()  # idle display semantics remain unchanged
    assert c.garage_position_sample is None


def test_cached_content_with_only_new_header_does_not_become_a_first_sample(live):
    h = live
    h.trait.raw_api_response = reply(sequence=0)
    h.trait.map_data = h.parsed
    asyncio.run(h.poll())
    assert h.coordinator.garage_position_sample is None


def test_charging_map_can_verify_fixed_reference_without_refreshing_position(live):
    h, c = live, live.coordinator
    h.status.state = c.garage_status_sample["state"] = "charging"
    h.trait.raw_api_response = reply(sequence=0)
    h.trait.map_data = h.parsed
    asyncio.run(h.poll())
    assert c.garage_position_sample is None
    assert c.garage_dock_reference.x == 150
    c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
    h.now += timedelta(seconds=1)
    assert c.garage_dock_reference is not None
    c.observe_live_status("docking")
    c.observe_live_status("charging")
    assert c.garage_dock_reference is None


def test_dock_reference_survives_same_image_and_full_charge_without_renewal(live):
    from roborock import RoborockInCleaning

    h, c = live, live.coordinator
    h.status.in_cleaning = c.garage_status_sample["in_cleaning"] = RoborockInCleaning.complete
    h.status.state = c.garage_status_sample["state"] = "charging"
    c.observe_live_status("charging")
    asyncio.run(h.poll())
    original = c.garage_dock_reference
    assert original is not None
    c.note_map_position_sample()
    assert c.garage_dock_reference is original
    h.status.state = c.garage_status_sample["state"] = "charging_complete"
    c.observe_live_status("charging_complete")
    assert c.garage_dock_reference is original
    h.trait.raw_api_response = reply(x=300)
    c.note_map_position_sample()
    assert c.garage_dock_reference is None


@pytest.mark.parametrize("bad", ["wrong_floor", "hours_old", "future", "missing_task"])
def test_no_timed_matching_status_means_no_position_but_display_still_refreshes(live, bad):
    h, c = live, live.coordinator
    if bad == "wrong_floor":
        c.garage_status_sample["map_flag"] = 1
    elif bad == "hours_old":
        c.garage_status_sample["request_started_at"] -= timedelta(hours=3)
    elif bad == "future":
        c.garage_status_sample["sampled_at"] += timedelta(seconds=1)
    else:
        h.status.in_returning = c.garage_status_sample["in_returning"] = None
    asyncio.run(h.poll())
    assert c.last_map_position_update == h.now
    assert c.garage_position_sample is None


def test_official_override_respects_minimum_and_does_not_add_requests(live):
    h, c = live, live.coordinator
    c.config_entry.options["v1_map_position_poll_interval"] = 1
    c.is_official_cloud = True
    asyncio.run(h.poll())
    h.now = h.start + timedelta(seconds=60)  # 2 × official minimum, not the idle interval
    c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
    assert c.garage_position_sample
    h.now += timedelta(microseconds=1)
    assert c.garage_position_sample is None
    assert h.calls.count("refresh") == 1


@pytest.mark.parametrize("elapsed", [10, 12, 35, 54])
def test_latency_is_included_even_for_idle(live, elapsed):
    h, c = live, live.coordinator
    h.now = h.start

    async def delay():
        h.now += timedelta(seconds=elapsed - 2)  # harness adds RPC and parse time

    h.on_request = delay
    asyncio.run(h.poll())
    assert (c.garage_position_sample is not None) == (elapsed <= 10)
    assert c.last_map_position_update == h.now


@pytest.mark.parametrize("offset", [4306, 4928])
def test_docked_stale_robot_is_never_replaced_for_control(live, offset):
    from roborock.devices.traits.v1.map_content import MapContentTrait

    h, c = live, live.coordinator
    h.status.state = c.garage_status_sample["state"] = "charging"
    h.result = reply(x=100 + offset)
    h.parsed = MapContentTrait().converter.parse_map_content(h.result).map_data
    if offset == 4928:
        # A cold start can preload the same response before the first background read.
        h.trait.raw_api_response, h.trait.map_data = h.result, h.parsed
    asyncio.run(h.poll())
    assert c.resolve_vacuum_position().from_dock
    assert c.garage_position_sample is None
    assert c.garage_dock_reference is None
    assert c.garage_dock_conflict_at == h.start


def charging_frame(h, distance):
    h.status.state = h.coordinator.garage_status_sample["state"] = "charging"
    h.result = frame(
        position_block(8, (100 + distance, 200)), position_block(1, (100, 200)),
        image_block(left=0, top=0, width=120, height=20),
    )
    h.parsed.vacuum_position = NS(x=100 + distance, y=200)


@pytest.mark.parametrize("case", ["boundary", "far", "missing", "mismatch", "not_docked", "slow"])
def test_only_verified_dock_distance_is_a_conflict(live, case):
    h, c = live, live.coordinator
    charging_frame(h, 1000 if case == "boundary" else 1001)
    if case == "missing":
        h.result = frame(position_block(1, (100, 200)), image_block())
    elif case == "mismatch":
        h.parsed.charger.x += 1
    elif case == "not_docked":
        h.status.state = c.garage_status_sample["state"] = "cleaning"
    elif case == "slow":
        async def delay():
            h.now += timedelta(seconds=9)
            c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
        h.on_request = delay
    asyncio.run(h.poll())
    assert c.garage_dock_conflict_at == (h.start if case == "far" else None)
    assert (c.garage_dock_reference is not None) == (case == "boundary")
    assert (c.garage_position_sample is not None) == (case in ("boundary", "not_docked"))


@pytest.mark.parametrize("change", [
    "valid", "invalid", "rpc", "floor", "push", "discovery", "changed_raw", "expired", "stale", "same",
])
def test_dock_conflict_cannot_outlive_its_frame(live, change):
    h, c = live, live.coordinator
    charging_frame(h, 4306)
    c.observe_live_status()
    asyncio.run(h.poll())
    assert c.garage_dock_conflict_at == h.start
    if change in ("valid", "invalid", "rpc", "same"):
        if change == "valid":
            charging_frame(h, 1)
        elif change == "invalid":
            h.result = b"invalid"
        elif change == "rpc":
            h.result = None
        before = h.now
        asyncio.run(h.poll())
        if change == "same":
            assert c.garage_dock_conflict_at == before
            assert c.garage_dock_reference is None and c.garage_position_sample is None
            return
        assert (c.garage_dock_reference is not None) == (change == "valid")
    elif change == "floor":
        for flag in (1, 0):
            h.status.current_map = flag
            c.observe_live_status()
    elif change == "push":
        c.observe_live_status("cleaning", from_push=True)
        c.observe_live_status("charging", from_push=True)
    elif change == "discovery":
        c.properties_api.home = NS(discover_home=AsyncMock())
        asyncio.run(c._discover_home())
    elif change == "changed_raw":
        h.trait.raw_api_response = reply()
        c.note_map_position_sample()
    elif change == "expired":
        h.now = h.start + timedelta(seconds=120, microseconds=1)
        c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
    elif change == "stale":
        h.now = h.start + timedelta(seconds=11)
    assert c.garage_dock_conflict_at is None
    c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
    assert c.garage_dock_conflict_at is None


@pytest.mark.parametrize(("official", "active", "interval"), [(False, 1, 10), (False, 15, 15), (True, 1, 30)])
def test_idle_dock_recheck_uses_one_rate_limited_slot(live, official, active, interval):
    h, c = live, live.coordinator
    charging_frame(h, 4306)
    c.is_official_cloud = official
    c.config_entry.options["v1_map_position_poll_interval"] = active
    c.hass = NS()
    c._last_map_position_attempt = h.start
    c._map_position_task = None
    c.config_entry.async_create_background_task = lambda hass, coro, **kw: asyncio.create_task(coro)
    c._async_update_map_position = AsyncMock()
    c.garage_runtime = NS(needs_idle_dock_map=True)

    async def run():
        h.now = h.start + timedelta(seconds=interval, microseconds=-1)
        c._schedule_map_position_update(h.status)
        assert c._map_position_task is None
        h.now += timedelta(microseconds=1)
        async with c._home_map_lock:
            c._schedule_map_position_update(h.status)
        assert c._map_position_task is None and c._last_map_position_attempt == h.start
        c._schedule_map_position_update(h.status)
        assert c._map_position_task is not None
        h.now += timedelta(seconds=interval)
        c._schedule_map_position_update(h.status)
        await c._map_position_task
        c.garage_runtime.needs_idle_dock_map = False
        c._schedule_map_position_update(h.status)
        c._async_update_map_position.assert_awaited_once()
        assert c._close_map_timer is None

    asyncio.run(run())


@pytest.mark.parametrize("owner", ["exit", "final", "cleaning", "close"])
def test_idle_recheck_never_slows_existing_active_sampling(live, owner):
    h, c = live, live.coordinator
    charging_frame(h, 4306)
    c.hass = NS()
    c._last_map_position_attempt = h.start
    c._map_position_task = None
    c.garage_runtime = NS(
        needs_idle_dock_map=True, needs_exit_dock_map=owner == "exit", needs_final_dock_map=owner == "final",
        controller=NS(collecting_close_position=owner == "close", robot=NS(docked=True)),
    )
    h.status.in_cleaning = int(owner == "cleaning")
    h.now += timedelta(seconds=5)
    c.config_entry.async_create_background_task = lambda hass, coro, **kw: asyncio.create_task(coro)
    c._async_update_map_position = AsyncMock()

    async def run():
        c._schedule_map_position_update(h.status)
        await c._map_position_task
        c._async_update_map_position.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["state", "floor", "discovery"])
def test_context_change_and_switch_back_revoke_inflight_position(live, kind):
    h, c = live, live.coordinator
    asyncio.run(h.poll())
    assert c.garage_position_sample

    async def change():
        if kind == "floor":
            for flag in (1, 0):
                h.status.current_map = flag
                c.observe_live_status()
        elif kind == "state":
            c.observe_live_status("cleaning", from_push=True)
            c.observe_live_status("idle", from_push=True)
        else:
            async def discover():
                pass
            c.properties_api.home = NS(discover_home=discover)
            await c._discover_home()

    h.on_request = change
    h.parsed.vacuum_position.x = 170
    h.result = reply(170)
    asyncio.run(h.poll())
    assert c.garage_position_sample is None


@pytest.mark.parametrize("official,interval", [(False, 5), (True, 60)])
def test_idle_close_uses_active_cadence_without_bypassing_rate_limit(live, official, interval):
    h, c = live, live.coordinator
    c.is_official_cloud = official
    c.hass = NS()
    c._last_map_position_attempt = h.start
    c._map_position_task = None
    c.garage_runtime = NS(controller=NS(collecting_close_position=False))
    scheduled = []
    def schedule(hass, job, **kwargs):
        scheduled.append(h.now)
        job.close()
        return NS(done=lambda: True)
    c.config_entry.async_create_background_task = schedule
    h.now = h.start + timedelta(seconds=interval)
    c._schedule_map_position_update(h.status)
    assert not scheduled
    c.garage_runtime.controller.collecting_close_position = True
    c._schedule_map_position_update(h.status)
    c._schedule_map_position_update(h.status)
    assert scheduled == [h.now]
    c.garage_runtime.controller.collecting_close_position = False
    h.now += timedelta(seconds=interval)
    c._schedule_map_position_update(h.status)
    assert len(scheduled) == 1


@pytest.mark.parametrize("case", ["local", "official", "normal", "selection", "discovery", "refreshing"])
def test_exit_dock_map_uses_existing_slot(live, case):
    """An old dock frame can predate the new charging session while the door opens."""
    h, c = live, live.coordinator
    c.config_entry.options = {"v1_map_position_poll_interval": 1}
    c.is_official_cloud = case == "official"
    c.hass = NS()
    h.status.state = c.garage_status_sample["state"] = "charging"
    c._map_position_task = None
    c.config_entry.async_create_background_task = lambda hass, coro, **kw: asyncio.create_task(coro)
    c.garage_runtime = NS(
        controller=NS(task_in_progress=False, collecting_close_position=False, robot=NS(docked=True)),
        needs_exit_dock_map=case != "normal",
    )

    async def run():
        await h.poll()
        old = c.garage_dock_reference
        assert old is not None
        c._last_map_position_attempt = last = h.now
        due = last + timedelta(seconds=30 if c.is_official_cloud else 1)
        h.now = due - timedelta(milliseconds=10)
        c._schedule_map_position_update(h.status)
        assert c._map_position_task is None and c._close_map_timer is None
        h.now = due
        c.garage_status_sample.update(request_started_at=due, sampled_at=due)
        if case == "selection":
            c._map_selection = object()
        if case == "discovery":
            c._active_discoveries = 1
        if case == "refreshing":
            async with c._home_map_lock:
                c._schedule_map_position_update(h.status)
        else:
            c._schedule_map_position_update(h.status)
        if case not in ("local", "official"):
            assert c._map_position_task is None and c._last_map_position_attempt == last
            return
        assert c._map_position_task is not None
        h.now += timedelta(seconds=1)
        c._schedule_map_position_update(h.status)
        await c._map_position_task
        assert h.calls.count("refresh") == 2
        assert c.garage_dock_reference.requested_at > old.requested_at
        assert c._close_map_timer is None
        c.garage_runtime.needs_exit_dock_map = False
        h.now += timedelta(seconds=30 if c.is_official_cloud else 1)
        c._schedule_map_position_update(h.status)
        assert c._map_position_task.done() and c._last_map_position_attempt == due

    asyncio.run(run())


def departing(h, controller):
    """The first eligible observation must work even before a valid map arrives."""
    h.status.state = h.status.state_name = h.coordinator.garage_status_sample["state"] = "segment_cleaning"
    h.status.in_cleaning = h.coordinator.garage_status_sample["in_cleaning"] = 1
    controller.task_in_progress = True
    controller.collecting_close_position = False
    controller.held_at_door = controller.return_in_progress = False
    controller.binding = {"task_door_mode": "after_exit"}
    controller.open_confirmed = controller.automatic_close = lambda: True


@pytest.mark.parametrize("case", ["discovery", "map_selection", "home_refresh"])
def test_departure_poll_respects_map_ownership(live, case):
    h, c = live, live.coordinator
    c.hass = NS()
    c._map_position_task = None
    c._last_map_position_attempt = None
    c.garage_runtime = NS(controller=NS())
    departing(h, c.garage_runtime.controller)
    c.config_entry.async_create_background_task = lambda hass, coro, **kw: asyncio.create_task(coro)
    c._async_update_map_position = AsyncMock()

    async def run():
        c._active_discoveries = int(case == "discovery")
        c._map_selection = object() if case == "map_selection" else None
        c._home_map_lock = Mock(locked=lambda: case == "home_refresh")
        c._schedule_map_position_update(h.status)
        assert c._map_position_task is None and c._last_map_position_attempt is None
        c._active_discoveries = 0
        c._map_selection = None
        c._home_map_lock = asyncio.Lock()
        c._schedule_map_position_update(h.status)
        await c._map_position_task
        c._async_update_map_position.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("case", [
    "closing", "finished", "refreshed", "refreshing", "normal", "official", "departure", "cancelled",
    "early_sleep",
])
def test_early_poll_during_close(live, monkeypatch, case):
    h, c = live, live.coordinator
    c.config_entry.options = {"v1_map_position_poll_interval": 1, "v1_local_status_poll_interval": 1}
    c.is_official_cloud = case == "official"
    c.hass = NS()
    c._last_map_position_attempt = h.start
    c._map_position_task = None
    controller = NS(collecting_close_position=case != "normal")
    c.garage_runtime = NS(controller=controller)
    if case in ("departure", "cancelled"):
        departing(h, controller)
    c.config_entry.async_create_background_task = lambda hass, coro, **kw: asyncio.create_task(coro)
    h.now += timedelta(milliseconds=980)
    times = []
    waits = []

    async def wait(seconds):
        assert seconds == pytest.approx(0.004 if waits else 0.02)
        if case == "early_sleep" and not waits:
            seconds -= 0.004
        waits.append(seconds)
        h.now += timedelta(seconds=seconds)
        if case == "finished":
            controller.collecting_close_position = False
        if case == "cancelled":
            controller.task_in_progress = False
        if case == "refreshed":
            c._last_map_position_attempt = h.now

    async def request():
        times.append(h.now)

    async def run():
        monkeypatch.setattr(asyncio, "sleep", wait)
        c._async_update_map_position = request
        c._schedule_map_position_update(h.status)
        c._schedule_map_position_update(h.status)
        assert not times and c._last_map_position_attempt == h.start
        if case in ("normal", "official"):
            assert c._map_position_task is None
            return
        assert c._map_position_task is not None
        if case == "refreshing":
            async with c._home_map_lock:
                await c._map_position_task
        else:
            await c._map_position_task
        if case in ("closing", "departure", "early_sleep"):
            assert times == [h.start + timedelta(seconds=1)]
            assert c._last_map_position_attempt == times[0]
        else:
            assert not times

    asyncio.run(run())


@pytest.mark.parametrize("case", [
    "closing", "finished", "stopping", "unloaded", "replaced", "busy", "official", "docked", "normal",
    "departure", "closed", "cancelled", "returning", "held", "hold_open", "supervised", "discovery",
    "map_selection", "mop_service", "repeat_departure", "departure_official", "early_wake",
])
def test_close_map_deadline(live, monkeypatch, case):
    """A 710 ms map reply leaves 290 ms until the next permitted local request."""
    h, c = live, live.coordinator
    c.config_entry.options = {"v1_map_position_poll_interval": 1}
    c.is_official_cloud = case in ("official", "departure_official")
    c.hass = NS(is_stopping=False)
    c._last_map_position_attempt = c._map_position_task = None
    controller = NS(collecting_close_position=case != "normal", robot=NS(docked=case == "docked"))
    c.garage_runtime = NS(controller=controller)
    c.config_entry.async_create_background_task = lambda hass, coro, **kw: asyncio.create_task(coro)
    h.status.state = c.garage_status_sample["state"] = "segment_cleaning"
    h.status.in_cleaning = c.garage_status_sample["in_cleaning"] = 1
    if case in ("departure", "closed", "cancelled", "returning", "held", "hold_open", "supervised",
                "discovery", "map_selection", "mop_service", "repeat_departure", "departure_official"):
        departing(h, controller)
    if case == "repeat_departure":
        controller.return_in_progress = controller.return_completed = True
    controller.departure_settling = True  # protection interval, no UI rendering
    calls = []

    async def request(_command):
        calls.append(h.now)
        h.now += timedelta(milliseconds=710)
        h.parsed.vacuum_position.x = 150 + len(calls)
        return reply(150 + len(calls))

    async def run():
        loop = asyncio.get_running_loop()
        timers = []

        def later(delay, callback, *args):
            handle = asyncio.TimerHandle(loop.time() + delay, callback, args, loop)
            timers.append((delay, handle))
            return handle

        monkeypatch.setattr(loop, "call_later", later)
        monkeypatch.setattr(h.trait._rpc_channel, "send_command", request)
        c._schedule_map_position_update(h.status)
        await c._map_position_task
        if case in ("official", "departure_official", "normal", "docked"):
            assert not timers
            return
        assert len(timers) == 1
        delay, handle = timers[0]
        assert delay == pytest.approx(0.29)
        if case == "finished":
            controller.collecting_close_position = False
        if case == "stopping":
            c.hass.is_stopping = True
        if case == "unloaded":
            monkeypatch.setattr(type(c).__base__, "async_shutdown", AsyncMock())
            await c.async_shutdown()
            assert handle.cancelled()
            return
        if case == "replaced":
            c.garage_runtime.controller = NS(collecting_close_position=True)
        if case == "busy":
            c._home_map_lock = Mock(locked=lambda: True)
        if case == "closed":
            controller.open_confirmed = lambda: False
        if case == "cancelled":
            controller.task_in_progress = False
        if case == "returning":
            controller.return_in_progress = True
            controller.return_completed = False
        if case == "held":
            controller.held_at_door = True
        if case == "hold_open":
            controller.binding["task_door_mode"] = "hold_open"
        if case == "supervised":
            controller.automatic_close = lambda: False
        if case == "discovery":
            c._active_discoveries = 1
        if case == "map_selection":
            c._map_selection = object()
        if case == "mop_service":
            h.status.state = "detaching_the_mop"
        if case == "early_wake":
            h.now = h.start + timedelta(milliseconds=996)
            handle._run()
            assert calls == [h.start] and len(timers) == 2
            delay, handle = timers.pop()
            assert delay == pytest.approx(0.004)
        h.now = h.start + timedelta(seconds=1)
        handle._run()
        if case in ("closing", "departure", "repeat_departure", "early_wake"):
            assert not c._map_position_task.done()
            c._schedule_map_position_update(h.status)
            await c._map_position_task
            assert calls == [h.start, h.start + timedelta(seconds=1)]
            assert len(timers) == 2
            assert c.garage_position_sample.x == 152
        else:
            assert c._map_position_task.done() and calls == [h.start]
            assert len(timers) == 1

    asyncio.run(run())


@pytest.mark.parametrize("case", ["duplicate", "in_flight", "context", "slow_response", "normal"])
def test_close_map_loss_diagnostic(live, case, caplog):
    h, c = live, live.coordinator
    c.hass = NS(is_stopping=False)
    asyncio.run(h.poll())
    c.garage_runtime = Mock()
    c.garage_runtime.controller.collecting_close_position = case != "normal"
    if case == "context":
        c.observe_live_status("cleaning")
    elif case == "slow_response":
        async def delay():
            # 10 seconds plus the one-second transport, without any renderer.
            h.now += timedelta(seconds=10)
        h.on_request = delay
        h.result = reply(sequence=2)
        asyncio.run(h.poll())
    else:
        if case == "duplicate":
            asyncio.run(h.poll())
        if case == "in_flight":
            c._position_requested_at = h.now
        h.now = h.start + timedelta(seconds=10.1)
        c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
    assert c.garage_position_sample is None
    if case == "normal":
        assert "Garage close map" not in caplog.text
    else:
        expected = "in_flight=True" if case == "in_flight" else case
        assert expected in caplog.text and "age=" in caplog.text
        assert "raw_api_response" not in caplog.text


@pytest.mark.parametrize("case", [
    "normal", "closing", "mid_refresh", "official", "remote", "state_change", "departure",
    "departure_official", "dock_wait",
])
def test_close_defers_slow_traits(live, case):
    """A due, slow full update must not hold up the next local close sample."""
    h, c = live, live.coordinator
    c._device.is_local_connected = case != "remote"
    c.is_official_cloud = case in ("official", "departure_official")
    c._verify_api = AsyncMock()
    c._local_status_poll_interval = timedelta(seconds=1)
    c._last_full_update_success_time = due = h.start - timedelta(seconds=31)
    h.status.state = h.status.state_name = "charging"
    h.status.refresh = AsyncMock()
    c.last_update_state = "returning_home" if case == "state_change" else "charging"
    c._schedule_map_position_update = Mock()
    c._async_update_map_if_due = AsyncMock()
    c.garage_runtime = Mock()
    controller = c.garage_runtime.controller
    controller.collecting_close_position = case not in ("normal", "mid_refresh")
    if case in ("departure", "departure_official"):
        departing(h, controller)
        c.last_update_state = h.status.state
        c._last_home_update_attempt = h.now
    if case == "dock_wait":
        controller.collecting_close_position = controller.held_at_door = False
        controller.task_in_progress = True
        c.garage_runtime.waiting_for_dock = True

    def first_refresh():
        if case == "mid_refresh" and first.await_count == 1:
            controller.collecting_close_position = True

    def slow_refresh():
        h.now += timedelta(seconds=3)

    first, slow = AsyncMock(side_effect=first_refresh), AsyncMock(side_effect=slow_refresh)
    c.properties_api.consumables = NS(refresh=first)
    c.properties_api.clean_summary = NS(refresh=slow)
    for attr in ("dnd", "dust_collection_mode", "wash_towel_mode", "smart_wash_params",
                 "sound_volume", "child_lock", "flow_led_status", "valley_electricity_timer"):
        setattr(c.properties_api, attr, None)

    async def run():
        await c._async_update_data()
        h.status.refresh.assert_awaited_once()
        assert c.garage_status_sample["state"] == h.status.state
        c._schedule_map_position_update.assert_called_once_with(h.status)
        assert c._async_update_map_if_due.await_count == int(case == "state_change")
        if case in ("normal", "official", "remote", "departure_official"):
            first.assert_awaited_once()
            slow.assert_awaited_once()
            assert c._last_full_update_success_time == h.start
            return
        assert first.await_count == int(case == "mid_refresh")
        slow.assert_not_awaited()
        assert c._last_full_update_success_time == due
        assert h.now == h.start
        controller.collecting_close_position = False
        controller.task_in_progress = False
        c.garage_runtime.waiting_for_dock = False
        h.now += timedelta(seconds=1)
        next_poll = h.now
        await c._async_update_data()
        assert h.status.refresh.await_count == 2
        assert c.garage_status_sample["sampled_at"] == next_poll
        slow.assert_awaited_once()
        assert c._last_full_update_success_time == next_poll

    asyncio.run(run())


@pytest.mark.parametrize("closing", [True, False])
def test_close_status_rpc_failure(live, closing, caplog):
    from _garage_pkg.coordinator import RoborockException, UpdateFailed

    h, c = live, live.coordinator
    c.garage_runtime = Mock()
    c.garage_runtime.controller.collecting_close_position = closing
    before = c.garage_status_sample
    h.status.refresh = AsyncMock(side_effect=RoborockException("unprinted-secret"))
    with pytest.raises(UpdateFailed):
        asyncio.run(c._update_status())
    assert c.garage_status_sample is before
    assert ("Garage close status RPC failed" in caplog.text) is closing
    assert "unprinted-secret" not in caplog.text


@pytest.mark.parametrize("case", ["normal", "closing", "state_change", "departure", "departure_transition"])
def test_due_home_discovery_during_close(live, case):
    """Status transitions must run, but discovery cannot take the cleaning map slot."""
    h, c = live, live.coordinator
    c.hass = NS()
    c._device.is_local_connected = True
    c._verify_api = AsyncMock()
    c._should_refresh_full_data = lambda _: False
    c._local_status_poll_interval = timedelta(seconds=5)
    c.properties_api.consumables = c.properties_api.dnd = c.properties_api.clean_summary = None
    home = c.properties_api.home = NS(home_map_content={}, discover_home=AsyncMock(), refresh=AsyncMock())
    c.garage_runtime = Mock()
    controller = c.garage_runtime.controller
    controller.collecting_close_position = case != "normal"
    c.config_entry.async_create_background_task = lambda hass, coro, **kw: asyncio.create_task(coro)
    c._map_position_task = None
    c._last_map_position_attempt = h.start
    c._last_home_update_attempt = due = h.start - timedelta(seconds=31)
    h.status.state = h.status.state_name = c.last_update_state = "cleaning"
    h.status.in_cleaning = 1
    h.status.refresh = AsyncMock()
    if case in ("departure", "departure_transition"):
        departing(h, controller)
        if case == "departure":
            c.last_update_state = h.status.state

    async def run():
        await c._update_status()
        await h.poll()
        first = c.garage_position_sample
        assert first is not None
        if case == "state_change":
            h.status.state = h.status.state_name = "returning_home"
            h.status.in_cleaning = 0
            h.status.in_returning = 1
        await c._async_update_data()
        assert c._map_position_task is None
        if case != "normal":
            home.discover_home.assert_not_awaited()
        if case in ("closing", "departure", "departure_transition"):
            assert c.garage_position_sample is first
            assert c._last_home_update_attempt == due
            home.discover_home.assert_not_awaited()
            h.now = h.start + timedelta(seconds=5)
            h.parsed.vacuum_position.x = 180
            h.result = reply(180)
            await c._async_update_data()
            await c._map_position_task
            assert c.garage_position_sample.x == 180
            assert h.calls.count("refresh") == 2
            home.discover_home.assert_not_awaited()
        if case != "normal":
            controller.collecting_close_position = controller.task_in_progress = False
            h.status.state = h.status.state_name = "idle"
            h.status.in_cleaning = h.status.in_returning = 0
            await c._async_update_data()
        home.discover_home.assert_awaited_once()
        home.refresh.assert_awaited_once()
        assert c._last_home_update_attempt == h.now
        assert c.garage_position_sample is None

    asyncio.run(run())



@pytest.mark.parametrize("failed", [False, True])
def test_prior_poll_never_belongs_to_a_later_exit(live, failed):
    coordinator = live.coordinator

    async def replace_trip():
        coordinator.observe_live_status("cleaning", from_push=True)
        coordinator.observe_live_status("idle", from_push=True)
        if failed:
            raise ValueError("failed earlier poll")

    live.on_request = replace_trip
    asyncio.run(live.poll())
    assert coordinator.garage_position_sample is None


def test_interleaved_read_cannot_promote_older_response(live):
    h, c = live, live.coordinator

    async def newer():
        h.on_request = None
        h.result = reply(180)
        h.parsed.vacuum_position.x = 180
        await h.poll()
        assert c.garage_position_sample.x == 180
        h.result = reply(150)
        h.parsed = NS(vacuum_position=NS(x=150, y=250), charger=NS(x=100, y=200))

    h.on_request = newer
    asyncio.run(h.poll())
    assert c.garage_position_sample is None or c.garage_position_sample.x == 180


def test_raw_parsed_mismatch_revokes_previous_sample(live):
    h, c = live, live.coordinator
    asyncio.run(h.poll())
    first = c.garage_position_sample
    h.result = reply(200)
    h.parsed = NS(vacuum_position=NS(x=200, y=250), charger=NS(x=100, y=200))
    asyncio.run(h.poll())
    second = c.garage_position_sample
    assert second.request_id > first.request_id and second.content_id != first.content_id
    h.result = reply(220)
    asyncio.run(h.poll())
    assert c.garage_position_sample is None
