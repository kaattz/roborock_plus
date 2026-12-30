"""T42: exercise the actual entity, transport adapter, runtime and door controller."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.roborock_plus.garage_runtime import GarageRuntime
from custom_components.roborock_plus.vacuum import RoborockVacuum
from test_fixed_dock_status import dock


SETTINGS = [
    ("set_custom_mode", [102]),
    ("set_water_box_custom_mode", [202]),
    ("set_mop_mode", [303]),
]
CLEAN = ("app_segment_clean", [{"segments": [3, 6], "repeat": 2}])


def stage():
    return deepcopy({
        "settings": [{"command": command, "params": params} for command, params in SETTINGS],
        "command": CLEAN[0], "params": CLEAN[1],
    })


def installation(monkeypatch, *, lose_open=False):
    # Reuse only simulated hardware, HA state and the v3 calibration fixture.
    # The runtime below gets its production clearance and brake callbacks.
    rig = dock(monkeypatch)
    robot, hass, coordinator = rig.robot, rig.runtime.hass, rig.runtime.coordinator
    binding = dict(rig.runtime.binding, controlled_exit_enabled=False, task_door_mode="hold_open",
                   operation_timeout_seconds=90, dock_settle_seconds=5)
    coordinator.config_entry.options["garage_bindings"]["robot"] = binding
    coordinator.device_info = {}
    read_state = hass.states.get

    def state(entity):
        result = read_state(entity)
        if entity == binding["cover_entity_id"]:
            result.attributes["supported_features"] = 11  # open, close, stop
        return result

    hass.states.get = state
    clock = lambda: robot.now
    rt = GarageRuntime(hass, coordinator, binding, clock=clock, utc=clock, zone_provider=lambda: None)
    coordinator.garage_runtime = rt
    trace = NS(calls=[], polls=[], docked_at=None, closed_at=None, runtime=rt)

    def poll(activity):
        robot.now += 1
        stamp = datetime.fromtimestamp(robot.now, UTC)
        status = dict(state=activity, in_cleaning=int(activity == "segment_cleaning"), in_returning=0)
        vars(coordinator.properties_api.status).update(status)
        coordinator.garage_status_sample = dict(status, request_started_at=stamp, sampled_at=stamp, map_flag=0)
        if activity == "charging":
            coordinator.garage_dock_reference = replace(
                coordinator.garage_dock_reference, requested_at=stamp, completed_at=stamp,
            )
        rt.observe_status()

    async def send(command, params=None):
        trace.calls.append((command, deepcopy(params)))
        if lose_open and command == CLEAN[0]:
            raise AssertionError("clean dispatched after losing the open endpoint")
        if lose_open and command == SETTINGS[-1][0]:
            robot.opened = False
        return {"ok": True}

    async def refresh():
        # A successful RPC can still report the old idle/charging sample.
        poll("charging")

    async def advance(_delay):
        # The first observation after dispatch is still idle, then cleaning.
        await asyncio.sleep(0)
        activity = "segment_cleaning" if len(trace.polls) == 1 else "charging"
        trace.polls.append(activity)
        poll(activity)
        if len(trace.polls) == 3:
            trace.docked_at = robot.now

    async def cover(domain, service, data, **kwargs):
        trace.calls.append(service)
        await asyncio.sleep(0)
        await robot.async_call(domain, service, data, **kwargs)
        if service == "close_cover":
            trace.closed_at = robot.now

    hass.services = NS(async_call=cover)
    coordinator.properties_api.command.send = send
    coordinator.async_refresh = refresh
    rt._sequence_sleep = advance
    rt.controller.sleep = lambda delay: asyncio.sleep(0)
    for _ in range(6):
        poll("charging")
    trace.vacuum = RoborockVacuum(coordinator)
    return trace


def test_stage_settings_and_command_wait_for_final_close(monkeypatch):
    async def run():
        rig = installation(monkeypatch)
        try:
            async with asyncio.timeout(10):
                result = await rig.vacuum.async_start_garage_cleaning_stage(stage(), timeout_minutes=2)
        except (ServiceValidationError, TimeoutError) as exc:
            raise AssertionError((exc, rig.calls, rig.runtime.stage_reason)) from exc
        assert rig.calls == ["open_cover", *SETTINGS, CLEAN, "close_cover"]
        assert rig.polls[:3] == ["charging", "segment_cleaning", "charging"]
        assert rig.closed_at is not None and rig.closed_at - rig.docked_at >= 30
        assert rig.runtime.controller.closed_confirmed()
        assert not rig.runtime.controller.task_in_progress
        assert result.get("result") == "succeeded" and result.get("reason") is None

    asyncio.run(run())


def test_stage_lost_open_after_last_setting_blocks_clean(monkeypatch):
    async def run():
        rig = installation(monkeypatch, lose_open=True)
        with pytest.raises(ServiceValidationError):
            async with asyncio.timeout(10):
                await rig.vacuum.async_start_garage_cleaning_stage(stage(), timeout_minutes=2)
        assert rig.calls == ["open_cover", *SETTINGS]
        assert not rig.polls and not rig.runtime.controller.task_in_progress
        assert rig.runtime.stage_result == "failed"

    asyncio.run(run())


def test_reset_service_requests_verified_recovery(monkeypatch):
    rig = installation(monkeypatch)
    rt = rig.runtime
    rt.controller.hold_at_door("pause_not_confirmed")
    with pytest.raises(ServiceValidationError):
        asyncio.run(rig.vacuum.async_reset_garage_control())
    assert rt.controller.held_at_door and not rig.calls
    for _ in range(6):
        asyncio.run(rt.coordinator.async_refresh())
    asyncio.run(rig.vacuum.async_reset_garage_control())
    assert not rt.controller.held_at_door and not rig.calls
