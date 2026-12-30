"""Offline replay of an ambiguous automatic app_resume after confirmed opening."""

import asyncio

import pytest
from test_garage_charge_command import build

TRIP = ["robot:app_pause", "open_cover", "robot:app_resume"]


@pytest.mark.parametrize(("travel", "fault"), [
    (0, None), (0.75, None), (3, None),
    (0, "cancel"), (0, "moved"), (0, "floor"), (0, "door"), (0, "binding"),
    (0, "stale"), (0, "door_during_query"), (0, "frozen_clock"),
])
def test_automatic_resume_requires_continuous_pause_then_fresh_confirmation(travel, fault):
    runtime, rig = build(state="returning_home", opened=not travel, trusted_passage=True)
    controller = runtime.controller
    controller.task_in_progress = True
    coordinator = runtime.coordinator
    move, read = controller.move_door, coordinator.async_read_garage_status
    now = 0.0
    queries = []
    resumes = []

    def lose_door():
        rig.opened = False
        controller.refresh()
        rig.opened = True
        controller.refresh()

    async def tick(delay):
        nonlocal now
        if fault != "frozen_clock":
            now += delay
        if fault == "cancel":
            controller.cancel_return()
        elif fault == "moved":
            controller.observe_live_status("cleaning", 0)
        elif fault == "floor":
            controller.observe_live_status("paused", 1)
        elif fault == "door":
            lose_door()
        elif fault == "binding":
            runtime.entry.options = {'garage_bindings': {}}

    async def open_door(direction):
        nonlocal now
        await move(direction)
        now += travel

    async def status():
        nonlocal now
        if not queries:
            now += 4  # Waiting for the first confirmed pause earns no settling time.
        queries.append(now)
        if rig.events == TRIP[:2]:
            if fault == "stale":
                return coordinator.garage_status_sample
            if fault == "door_during_query":
                lose_door()
        return await read()

    async def send(name, params=None):
        if name == "app_resume":
            resumes.append(now)
            rig.state = "returning_home"
        return await rig.send(name, params)

    controller.clock = lambda: now
    controller.sleep = tick
    controller.move_door = open_door
    coordinator.async_read_garage_status = status
    coordinator.properties_api.command.send = send
    asyncio.run(runtime._handle_return())
    if fault:
        assert rig.events == TRIP[:2]
        assert controller.held_at_door
    else:
        assert rig.events == TRIP
        assert resumes == [4 + max(2, travel)]
        assert queries[-1] == resumes[0]
        assert not controller.held_at_door


async def replay(failure, states, *, fault=None):
    runtime, rig = build(state="returning_home", opened=True, trusted_passage=True)
    controller = runtime.controller
    controller.task_in_progress = True
    coordinator = runtime.coordinator
    refresh = coordinator.async_refresh
    read = coordinator.async_read_garage_status
    reads = []
    now = 0.0

    async def tick(delay):
        nonlocal now
        now += delay
        await asyncio.sleep(0)

    async def send(name, params=None):
        result = await rig.send(name, params)
        if name == "app_resume" and failure == "send":
            raise TimeoutError("private RPC payload")
        return result

    async def update():
        if rig.events == TRIP and not reads:
            if failure == "refresh":
                raise ConnectionError("private RPC payload")
            if failure == "unchanged":
                return
            if failure == "flag":
                coordinator.last_update_success = False
                return
            rig.state = states[0]
        await refresh()

    async def status():
        nonlocal now
        if rig.events != TRIP:
            return await read()
        rig.state = states[min(len(reads), len(states) - 1)]
        reads.append(rig.state)
        if fault == "unavailable" or (fault == "transient" and len(reads) == 1):
            raise TimeoutError
        if fault == "stale":
            return coordinator.garage_status_sample
        # A dedicated get_status updates the snapshot and the live watchers,
        # independently of HA's last_update_success flag.
        await refresh()
        sample = coordinator.garage_status_sample
        sample["map_flag"] = coordinator.properties_api.status.current_map
        if fault == "floor":
            sample["map_flag"] = 1
        if fault == "door":
            rig.opened = False
        if fault == "cancel":
            controller.cancel_return()
        if fault == "binding":
            runtime.entry.options = {'garage_bindings': {}}
        if fault == "late":
            now += controller.PAUSE_CONFIRM_TIMEOUT_SECONDS + 1
        if fault == "aged":
            rig.now += 10
        if fault == "live_floor":
            coordinator.properties_api.status.current_map = 2
        runtime.observe_status()
        runtime.observe_live_status(rig.state, coordinator.properties_api.status.current_map)
        return sample

    controller.sleep = tick
    controller.clock = lambda: now
    coordinator.async_read_garage_status = status
    coordinator.properties_api.command.send = send
    coordinator.async_refresh = update
    await runtime._handle_return()
    assert rig.events == TRIP + (["robot:app_pause"] if fault == "door" else [])
    assert controller.task_in_progress
    return controller, reads


def test_normal_resume_needs_no_extra_poll():
    controller, reads = asyncio.run(replay(None, ["returning_home"]))
    assert not reads and controller.last_error is None
    assert controller._return_seen_at is not None


@pytest.mark.parametrize(("fault", "reason"), [
    (None, None), ("stale", "return_status_unavailable"), ("door", "open_not_confirmed"),
])
def test_successful_resume_with_paused_refresh_needs_independent_status(fault, reason):
    controller, reads = asyncio.run(replay(None, ["paused", "returning_home"], fault=fault))
    assert reads == (["paused"] if fault else ["paused", "returning_home"])
    assert controller.last_error == reason
    assert controller.held_at_door is bool(reason)
    assert not controller._pause_owned
    assert (controller._return_seen_at is None) is bool(reason)


def test_resume_can_recover_one_status_timeout_without_reissuing():
    controller, reads = asyncio.run(replay("send", ["returning_home"], fault="transient"))
    assert reads == ["returning_home", "returning_home"]
    assert not controller.held_at_door and controller.last_error is None
    assert controller._return_seen_at == controller.robot.sample_id


@pytest.mark.parametrize("failure", ["send", "refresh", "unchanged", "flag"])
@pytest.mark.parametrize("state", ["returning_home", "docking", "going_to_wash_the_mop"])
def test_ambiguous_resume_observes_only_this_trip(failure, state):
    controller, reads = asyncio.run(replay(failure, ["paused", state]))
    assert reads == ["paused", state]
    assert not controller.held_at_door and controller.last_error is None
    assert controller._return_seen_at == controller.robot.sample_id
    assert controller._return_dispatch is not None and not controller._pause_owned
    if failure == "flag":
        assert not controller.robot.fresh


@pytest.mark.parametrize(("failure", "exception"), [("send", "TimeoutError"), ("refresh", "ConnectionError")])
def test_still_paused_reports_stage_without_reissuing(failure, exception, caplog):
    controller, reads = asyncio.run(replay(failure, ["paused"]))
    assert controller.held_at_door and not controller._pause_owned
    assert controller.last_error == f"return_resume_{failure}_failed"
    assert 1 < len(reads) <= 26
    assert exception in caplog.text and "private RPC payload" not in caplog.text


@pytest.mark.parametrize(("fault", "reason"), [
    ("unavailable", "return_status_unavailable"),
    ("stale", "return_status_unavailable"),
    ("floor", "return_map_changed"),
    ("live_floor", "return_map_changed"),
    ("aged", "return_status_unavailable"),
    ("binding", "geometry_confirmation_changed"),
    ("late", "return_resume_send_failed"),
    ("door", "open_not_confirmed"),
    ("cancel", "return_context_lost"),
])
def test_failed_resume_never_accepts_invalid_confirmation(fault, reason):
    controller, reads = asyncio.run(replay("send", ["returning_home"], fault=fault))
    assert len(reads) == (2 if fault == "unavailable" else 1)
    assert controller.held_at_door and controller.last_error == reason
    assert controller._return_seen_at is None
