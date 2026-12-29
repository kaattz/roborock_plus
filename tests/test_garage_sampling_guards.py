"""Replay the December 22 sampling gaps and action lock without a device."""
import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from live_map_harness import Harness
from roborock import RoborockStateCode
from roborock.const import NO_MAP
from roborock.devices.rpc.v1_channel import RpcChannel
from roborock.devices.traits.v1.status import StatusTrait
from roborock.exceptions import RoborockException
from test_cabinet_close_geometry import opened
from test_dock_close_recovery import interrupt_close
from test_fixed_dock_status import charging_polls, final_close_rig
from test_garage_charge_command import build
from test_garage_short_exit import GarageControlError, short_exit
from test_v1_garage_position import reply


def docked(monkeypatch):
    h = Harness(monkeypatch)
    c = h.coordinator
    c._device = NS(duid="v1", is_local_connected=True)
    c.config_entry = NS(options={"v1_map_position_poll_interval": 1}, data={})
    c.is_official_cloud = False
    c._local_status_poll_interval = timedelta(seconds=1)
    c.garage_status_sample = {
        "request_started_at": h.start, "sampled_at": h.start,
        "state": "charging", "map_flag": 0, "in_cleaning": 0, "in_returning": 0,
    }
    h.status.state = "charging"
    h.status.in_cleaning = h.status.in_returning = 0
    h.parsed.charger = NS(x=100, y=200)
    h.trait.raw_api_response, h.trait.map_data = reply(), h.parsed
    c.observe_live_status()
    c.garage_runtime = Mock()
    c.garage_runtime.controller.collecting_close_position = True
    return h


@pytest.mark.parametrize("age", [0.766, 1.686])
@pytest.mark.parametrize("status_age", [1.98, 2.01])
def test_dock_status_expiry_is_distinct_from_map_expiry(monkeypatch, caplog, age, status_age):
    h = docked(monkeypatch)
    c = h.coordinator
    c.garage_status_sample["request_started_at"] -= timedelta(seconds=status_age - age)
    identity = c._position_identity(h.now)
    c._record_position(c._begin_live_map_read(), h.start, h.start, identity, None, h.trait)
    ref = c.garage_dock_reference
    assert ref and c.garage_position_sample
    h.now += timedelta(seconds=age)
    assert (c.garage_position_sample is not None) == (status_age < 2)
    assert (c.garage_dock_reference is not None) == (status_age < 2)
    if status_age > 2:
        assert "reason=status_expired" in caplog.text and "status_age=2.01" in caplog.text
    else:
        assert "revoked" not in caplog.text
    h.now += timedelta(milliseconds=260)
    c.garage_status_sample.update(request_started_at=h.now, sampled_at=h.now)
    assert c.garage_dock_reference is ref
    if status_age > 2:
        assert c.garage_position_sample is None


@pytest.mark.parametrize("case", ["due", "early", "local_off", "official", "busy", "ended"])
def test_dock_refresh_respects_normal_poll_and_lock(monkeypatch, case):
    h = docked(monkeypatch)
    c = h.coordinator
    c.async_read_garage_status = AsyncMock()
    c._device.is_local_connected = case != "local_off"
    c.is_official_cloud = case == "official"
    c.garage_runtime.controller.collecting_close_position = case != "ended"
    c._v1_status_read_lock = asyncio.Lock()
    h.now += timedelta(seconds=0.999 if case == "early" else 1)

    async def run():
        if case == "busy":
            await c._v1_status_read_lock.acquire()
        read = c.dock_status_read_due()
        if read:
            await read()
        assert c.async_read_garage_status.await_count == int(case == "due")

    asyncio.run(run())


def test_protective_pause_with_no_push_or_scheduled_poll(monkeypatch, caplog):
    from test_garage_departure_map import DepartureRig

    h = docked(monkeypatch)
    c = h.coordinator
    c._local_status_poll_interval = timedelta(seconds=5)
    rig = DepartureRig()
    ctl = rig.runtime.controller
    ctl.hold_at_door("close_aborted_position_lost")
    ctl.collecting_close_position = ctl.close_interrupted = True
    ctl.close_protection = None
    c.garage_runtime.controller = ctl
    ctl.dock_status_read_due = c.dock_status_read_due
    reads = []

    async def read():
        reads.append(h.now)
        rig.state = "paused"
        rig.publish_sample(new_map=False)
        return rig.coordinator.garage_status_sample

    async def wait(seconds):
        rig.mono += seconds
        rig.now += seconds
        h.now += timedelta(seconds=seconds)

    async def pause():
        rig.events.append("pause")

    c.async_read_garage_status = read
    ctl.sleep = wait
    asyncio.run(ctl._protect_close(None, pause, ctl.last_error, ctl._command_epoch))
    assert rig.events == ["pause"] and ctl.held_at_door
    assert reads == [h.start + timedelta(seconds=1)]
    assert "stop_verified=False pause_safe=True" in caplog.text


@pytest.mark.parametrize("first", ["ordinary", "top_up", "ordinary_finished"])
def test_dock_poll_race_preserves_timestamps_and_explicit_reads(monkeypatch, first):
    from _garage_pkg import v1_status_polling

    h = docked(monkeypatch)
    c = h.coordinator
    calls, start, finish = [], asyncio.Event(), asyncio.Event()

    async def query(status=None):
        calls.append("direct" if status else "ordinary")
        start.set()
        await finish.wait()

    monkeypatch.setattr(v1_status_polling, "_refresh_garage_status", query)
    h.status.refresh = query

    async def run():
        h.now += timedelta(seconds=1)
        supplement = c.dock_status_read_due()
        assert supplement
        a, b = (supplement, c._update_status) if first == "top_up" else (c._update_status, supplement)
        one = asyncio.create_task(a())
        await start.wait()
        if first == "ordinary_finished":
            finish.set()
            await one
        two = asyncio.create_task(b())
        await asyncio.sleep(0)
        finish.set()
        await asyncio.gather(one, two)
        assert calls == (["direct"] if first == "top_up" else ["ordinary"])
        sample = c.garage_status_sample
        h.now += timedelta(milliseconds=100)
        if first == "top_up":
            assert await c._update_status() is sample
            assert len(calls) == 1
        assert await c.async_read_garage_status() is not sample
        assert calls[1:] == ["direct"]
        h.now += timedelta(seconds=1)
        await c._update_status()
        assert calls[-1] == "ordinary"

    asyncio.run(run())


def test_dock_preflight_refresh_can_veto_closing(monkeypatch):
    rig = final_close_rig(monkeypatch)
    charging_polls(rig)
    ctl = rig.runtime.controller
    reads = []

    async def lost():
        reads.append("poll")
        rig.runtime.coordinator.last_update_success = False

    ctl.dock_status_read_due = lambda: lost
    asyncio.run(rig.runtime._sequence_step(False))
    assert reads == ["poll"]
    assert "close_cover" not in rig.robot.events


def test_slow_dock_read_cannot_delay_protection(monkeypatch, caplog):
    rig = opened(monkeypatch)
    ctl = rig.runtime.controller
    calls = []
    started = asyncio.Event()
    move = ctl.move_door

    async def moving(*args, **kwargs):
        await started.wait()
        await move(*args, **kwargs)

    async def slow():
        calls.append("reading")
        started.set()
        try:
            await asyncio.Future()
        finally:
            calls.append("cancelled")

    ctl.move_door = moving
    ctl.sleep = lambda delay: asyncio.sleep(0)
    ctl.dock_status_read_due = lambda: slow if ctl.phase == "closing" else None
    asyncio.run(asyncio.wait_for(interrupt_close(rig), timeout=2))
    assert calls == ["reading", "cancelled"]
    assert "cause=close_aborted_position_lost" in caplog.text
    assert "stop_verified=False" in caplog.text


@pytest.mark.parametrize("locked", [True, False])
def test_single_transport_for_guarded_resume(monkeypatch, caplog, locked):
    h = docked(monkeypatch)
    runtime, rig = build(state="paused", opened=True, trusted_passage=True)
    sent = []
    channel = RpcChannel(lambda: [NS(name="local"), NS(name="mqtt")], logging.getLogger("test"))

    async def request(strategy, request, logger):
        sent.append((strategy.name, request.method))
        if locked:
            raise RoborockException({"code": -10003, "message": "private payload"})
        return ["ok"]

    monkeypatch.setattr(RpcChannel, "_send_rpc", staticmethod(request))
    h.coordinator.properties_api.command = NS(_rpc_channel=channel)
    runtime.coordinator.async_send_garage_resume = h.coordinator.async_send_garage_resume
    runtime._recheck_resume = AsyncMock()
    asyncio.run(runtime._resume_robot())
    assert sent == [("local", "app_resume")]
    if locked:
        assert "action_locked" in caplog.text and "-10003" in caplog.text
        assert "private payload" not in caplog.text
        assert runtime._recheck_resume.await_args.args[1] == "return_resume_send_failed"
    assert not rig.events


@pytest.mark.parametrize("routes", [("local", "mqtt"), ("mqtt",)])
@pytest.mark.parametrize("outcome", [["ok"], {}, ["unexpected"], RoborockException("no reply")])
def test_single_transport_for_garage_rc_start(monkeypatch, routes, outcome):
    coordinator = docked(monkeypatch).coordinator
    strategies = [NS(name=name) for name in routes]
    channel = RpcChannel(lambda: strategies, logging.getLogger("test"))
    coordinator.properties_api.command = NS(_rpc_channel=channel)
    sent = []

    async def request(strategy, request, logger):
        sent.append((strategy.name, request.method, request.params))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(RpcChannel, "_send_rpc", staticmethod(request))
    if isinstance(outcome, Exception):
        with pytest.raises(RoborockException, match="no reply"):
            asyncio.run(coordinator.async_send_garage_rc_start())
    else:
        assert asyncio.run(coordinator.async_send_garage_rc_start()) is outcome
    assert sent == [(routes[0], "app_rc_start", None)]
    assert [s.name for s in channel._rpc_strategies_cb()] == list(routes)


def test_garage_rc_start_rejects_unknown_transport(monkeypatch):
    coordinator = docked(monkeypatch).coordinator
    command = NS(_rpc_channel=object(), send=AsyncMock())
    coordinator.properties_api.command = command
    with pytest.raises(RoborockException):
        asyncio.run(coordinator.async_send_garage_rc_start())
    command.send.assert_not_awaited()


@pytest.mark.parametrize("error", [RoborockException("lost status"), TimeoutError(), asyncio.CancelledError()])
def test_failed_status_request_revokes_departure_even_when_cached(monkeypatch, error):
    from homeassistant.helpers.update_coordinator import UpdateFailed

    h = docked(monkeypatch)
    failed = Mock()
    h.coordinator.garage_runtime.observe_status_failure = failed
    h.status.refresh = AsyncMock(side_effect=error)
    with pytest.raises(UpdateFailed if isinstance(error, RoborockException) else type(error)):
        asyncio.run(h.coordinator._update_status())
    failed.assert_called_once_with()


@pytest.mark.parametrize("scenario", [
    "map", "traits", "failed", "cancelled", "busy_map", "returning_home", "segment_cleaning", "send_failed",
    "manual_map_gap", "manual_map_changed", "manual_map_selected",
])
def test_short_exit_status_cadence_and_catch_up(monkeypatch, scenario):
    """14:42:05.447 manual, 06.548 normal update complete, 07.547 stale."""
    rig = short_exit(monkeypatch)
    rt = rig.runtime
    h = docked(monkeypatch)
    c = h.coordinator
    rt.coordinator.update_interval = c._local_status_poll_interval
    c.garage_runtime = rt
    c._verify_api = AsyncMock()
    h.start = h.now = datetime.fromtimestamp(rig.robot.now, UTC)
    c._last_home_update_attempt = h.start
    c._last_full_update_success_time = due = h.start - timedelta(seconds=60)
    c._should_refresh_full_data = lambda now: scenario == "traits" and c._last_full_update_success_time == due
    c.last_update_state = "charging"
    c._schedule_map_position_update = Mock()
    changes = iter(["manual_mode"] * 30 + ["idle", "idle"])
    moving = scenario in ("returning_home", "segment_cleaning")
    paused = asyncio.Event()

    def slow():
        rig.robot.now += 1.101

    c._async_update_map_if_due = AsyncMock(side_effect=slow)
    c.properties_api.consumables = NS(refresh=AsyncMock(side_effect=slow))
    for key in ("clean_summary", "dnd", "dust_collection_mode", "wash_towel_mode", "smart_wash_params",
                "sound_volume", "child_lock", "flow_led_status", "valley_electricity_timer"):
        setattr(c.properties_api, key, None)

    # Feed the coordinator's immutable response into the cabinet harness while
    # retaining its signed installation, door and command fixtures.
    h.status = c.properties_api.status = rt.coordinator.properties_api.status = StatusTrait(None)
    h.status.state = RoborockStateCode.charging
    h.status.map_status = h.status.in_cleaning = h.status.in_returning = 0
    h.status._rpc_channel = NS(send_command=AsyncMock())
    observe_status = rt.observe_status
    gap = scenario in ("manual_map_gap", "manual_map_changed")
    sampled_floors = []
    if gap:
        rt.observe_live_status = Mock(wraps=rt.observe_live_status)

    def publish_status():
        rt.coordinator.garage_status_sample = c.garage_status_sample
        sampled_floors.append(c.garage_status_sample.get("map_flag"))
        observe_status()

    rt.observe_status = publish_status

    async def poll(state):
        rig.robot.now += 1 if rig.samples else 1.449
        h.now = datetime.fromtimestamp(rig.robot.now, UTC)
        rig.samples.append(state)
        rig.robot.state = state
        map_status = 0
        if gap:
            # Simulate a five-second map gap during the 15:04 manual phase.
            map_status = NO_MAP << 2 if 10 <= len(rig.samples) < 15 else 0
            if scenario == "manual_map_changed" and len(rig.samples) == 15:
                map_status = 1 << 2
        h.status._rpc_channel.send_command.return_value = [{
            "state": int(RoborockStateCode[state]), "map_status": map_status,
            "in_cleaning": 0, "in_returning": 0,
        }]
        await c._async_update_data()

    async def sleep(_):
        await poll(next(changes))
        if scenario == "manual_map_selected" and len(rig.samples) == 1:
            # Both selections finish between polls. A snapshot alone sees floor 0.
            c._refresh_home_frame = AsyncMock()
            for target in (1, 0):
                async with c.selecting_map(target):
                    h.status.map_status = target << 2
        if scenario == "failed":
            rt.observe_status_failure()
        if scenario == "cancelled":
            raise asyncio.CancelledError

    def check_both_observers(tail):
        assert sampled_floors == [0] * 9 + [None] * 5 + tail
        # The second callback for the same poll used to overwrite the fault.
        assert [call.args for call in rt.observe_live_status.call_args_list] == list(
            zip(rig.samples, sampled_floors, strict=True)
        )

    async def clean():
        # The entity refreshes inside send(), before the return monitor starts.
        if scenario == "manual_map_gap":
            assert rig.samples == ["manual_mode"] * 30 + ["idle", "idle"]
            check_both_observers([0] * 18)
        rig.robot.events.append("app_segment_clean")
        if scenario == "send_failed":
            raise TimeoutError
        await poll(scenario if moving else "idle")
        return "accepted"

    async def pause():
        await rig.robot.send("app_pause")
        paused.set()
        await asyncio.Event().wait()

    rt.controller.sleep = sleep
    rt._pause_return_robot = pause

    async def run():
        if scenario in ("failed", "cancelled", "manual_map_changed", "manual_map_selected"):
            with pytest.raises(asyncio.CancelledError if scenario == "cancelled" else GarageControlError):
                await rt.async_send("app_segment_clean", clean)
            assert rig.robot.events == ["app_rc_start"]
            if scenario == "manual_map_changed":
                check_both_observers([1])
            if scenario == "manual_map_selected":
                assert rig.samples == ["manual_mode"]
                assert h.status.current_map == 0 and c._map_selection is None
                assert c._refresh_home_frame.await_count == 2
        elif scenario == "send_failed":
            with pytest.raises(TimeoutError):
                await rt.async_send("app_segment_clean", clean)
            assert rig.robot.events == ["app_rc_start", "app_segment_clean"]
        else:
            assert await rt.async_send("app_segment_clean", clean) == "accepted"
            assert rig.robot.events == ["app_rc_start", "app_segment_clean"]
            assert rig.samples[-3:-1] == ["idle", "idle"]
        assert c._last_full_update_success_time == due
        c.properties_api.consumables.refresh.assert_not_awaited()
        c._async_update_map_if_due.assert_not_awaited()
        if scenario == "returning_home":
            await asyncio.wait_for(paused.wait(), 1)
            assert rig.robot.events == ["app_rc_start", "app_segment_clean", "robot:app_pause"]
        if moving:
            c._schedule_map_position_update.assert_called_once_with(h.status)
            return
        c._schedule_map_position_update.assert_not_called()
        if scenario == "busy_map":
            async with c._home_map_lock:
                await poll("idle")
            c._async_update_map_if_due.assert_not_awaited()
        await poll(h.status.state.name)
        await poll(h.status.state.name)
        c._async_update_map_if_due.assert_awaited_once()
        assert c.properties_api.consumables.refresh.await_count == int(scenario == "traits")
        assert c._schedule_map_position_update.call_count >= 2

    asyncio.run(run())
