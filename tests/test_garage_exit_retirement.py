"""Historical exit permissions must never silently grant control."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from test_garage_observation_revocation import options_listener
from test_options_ui import _normal_options, _options_handler, _valid_garage
from _garage_pkg.garage_config import GarageConfigError, resolve_binding

ERROR = "exit_mode_reconfirmation_required"
RETIRED = {"exit_clearance_mode", "exit_verification_pending", "exit_auto_close", "exit_review_generation"}


def options(**fields):
    return {
        "garage_control_version": 1, "exit_review_generation": 9,
        "garage_bindings": {"robot-a": {**_valid_garage(), **fields}},
    }


def locked(**fields):
    flow = _options_handler(options(**{"exit_clearance_mode": "sweep", **fields}))
    page = asyncio.run(flow.async_step_garage_select())
    assert page["step_id"] == "garage_reconfirm"
    return flow


def decide(flow, enabled, confirm=True):
    choice = "ordinary" if enabled else "disable"
    return asyncio.run(flow.async_step_garage_reconfirm({"exit_decision": choice, "confirm_exit_mode": confirm}))


@pytest.mark.parametrize("fields", [
    {"exit_clearance_mode": "sweep"},
    {"exit_verification_pending": True},
    {"exit_clearance_mode": "other"},
    {"exit_clearance_mode": None},
    {"exit_verification_pending": 0},
    {"exit_verification_pending": "false"},
    {"exit_verification_pending": None},
])
def test_invalid_or_retired_lock_never_becomes_ordinary(fields):
    original = options(**fields)
    for enabled in (True, False):
        original["garage_bindings"]["robot-a"]["enabled"] = enabled
        before = deepcopy(original)
        try:
            resolve_binding(original, "robot-a")
        except GarageConfigError as exc:
            assert exc.reason == ERROR
        else:
            raise AssertionError("old lock bypassed")
        assert original == before


@pytest.mark.parametrize("fields", [
    {}, {"exit_clearance_mode": "legacy", "exit_verification_pending": False},
    {"exit_auto_close": True, "exit_review_generation": 12},
])
def test_inert_keys_ignore_on_load_strip_on_binding_save(fields):
    original = options(**fields)
    before = deepcopy(original)
    result = resolve_binding(original, "robot-a")
    assert result == _valid_garage() and original == before
    flow = _options_handler(original)
    assert asyncio.run(flow.async_step_garage_select())["step_id"] == "garage_menu"
    page = asyncio.run(flow.async_step_garage_timing({}))
    assert page["type"] == "create_entry"
    saved = page["data"] or flow.config_entry.options
    assert "exit_review_generation" not in saved
    assert saved["garage_bindings"]["robot-a"] == _valid_garage()


@pytest.mark.parametrize("source", ["vacuum", "routine", "stage"])
def test_disabled_lock_blocks_all_start_paths(monkeypatch, source):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.roborock_plus import (
        button, door_sweep_store, garage_entities, garage_runtime, safe_zone_store, vacuum,
    )

    flow = locked(enabled=False)
    hass, entry = flow.hass, flow.config_entry
    hass.data, hass.bus = {}, NS(async_fire=Mock())
    c = entry.runtime_data.v1[0]
    c.config_entry, c.device_info, c.duid_slug = entry, {}, "robot_a"
    c.execute_routines = AsyncMock()
    for module, name in ((door_sweep_store, "get_door_sweep_store"), (safe_zone_store, "get_safe_zone_store")):
        monkeypatch.setattr(module, name, lambda _: NS(async_load=AsyncMock()))
    assert garage_runtime.configured(c)
    asyncio.run(garage_runtime.async_setup_garages(hass, entry))
    assert c.garage_runtime is None and c.garage_setup_error == ERROR
    assert hass.bus.async_fire.call_args.args[1]["reason"] == ERROR
    phase, = garage_entities.build_garage_sensor_entities([c])
    assert phase.native_value == "blocked" and phase.extra_state_attributes["reason"] == ERROR
    assert len(garage_entities.build_garage_binary_entities([c])) == 4

    transport = AsyncMock()
    monkeypatch.setattr(vacuum.RoborockCoordinatedEntityV1, "send", transport)
    v = object.__new__(vacuum.RoborockVacuum)
    v.coordinator = c
    btn = object.__new__(button.RoborockRoutineButtonEntity)
    btn._coordinator, btn._routine_id = c, 7
    call = {"vacuum": lambda: v.send("app_start"), "routine": btn.async_press,
            "stage": lambda: v.async_start_garage_cleaning_stage({"command": "app_start"})}[source]
    def blocked(reason):
        try:
            asyncio.run(call())
        except ServiceValidationError as exc:
            assert exc.translation_placeholders["reason"] == reason
        else:
            raise AssertionError("movement bypassed the retired-mode lock")
        transport.assert_not_awaited()
        c.execute_routines.assert_not_awaited()

    blocked(ERROR)
    # A disabled binding is normally unguarded. No direct send is allowed
    # between this explicit decision and the completion of an actual reload.
    hass.data["roborock_plus_options_snapshot"] = {entry.entry_id: deepcopy(entry.options)}
    hass.config_entries.async_reload = AsyncMock(return_value=False)
    assert decide(flow, False)["type"] == "create_entry"
    assert not garage_runtime.configured(c)
    blocked("garage_reload_blocked")
    asyncio.run(options_listener()(hass, entry))
    blocked("garage_reload_blocked")
    for command in ("app_pause", "app_stop"):
        asyncio.run(v.send(command))
        transport.assert_awaited_with(command, None)


@pytest.mark.parametrize("enable", [False, True])
@pytest.mark.parametrize("confirmation", [False, 1, None])
def test_no_implicit_confirmation(enable, confirmation):
    flow = locked()
    before = deepcopy(flow.config_entry.options)
    result = decide(flow, enable, confirmation)
    assert result.get("errors", {}).get("base") == ERROR
    assert flow.config_entry.options == before
    # Even the ordinary save callback cannot bypass the missing decision.
    assert asyncio.run(flow.async_step_garage_timing({}))["errors"]["base"] == ERROR


@pytest.mark.parametrize("was_enabled", [False, True])
def test_disable_does_not_require_exit_parameters(was_enabled):
    flow = locked(enabled=was_enabled, exit_verification_pending=True, exit_review_generation=5,
                  exit_auto_close=True, task_door_mode="after_exit", controlled_exit_enabled=True,
                  door_type="swing_double", geometry_schema=2)
    flow.hass.states.get = lambda _: NS(state="unavailable", attributes={})
    assert decide(flow, False)["type"] == "create_entry"
    entry = flow.config_entry
    saved = entry.options["garage_bindings"]["robot-a"]
    assert not RETIRED.intersection(saved) and "exit_review_generation" not in entry.options
    assert saved["enabled"] is False and saved["door_type"] == "swing_double"
    assert "controlled_exit_distance_mm" not in saved and "confirm_exit_mode" not in saved
    assert entry.runtime_data.v1[0].garage_setup_error == "garage_reload_blocked"


def test_confirmation_alone_never_disables_control():
    flow = locked()
    page = asyncio.run(flow.async_step_garage_reconfirm({"confirm_exit_mode": True}))
    assert page["errors"]["base"] == ERROR
    assert flow.config_entry.options["garage_bindings"]["robot-a"]["enabled"] is True


def test_confirmation_requires_valid_ordinary_parameters():
    flow = locked(task_door_mode="after_exit", controlled_exit_enabled=True, controlled_exit_timeout_seconds=120)
    before = deepcopy(flow.config_entry.options)
    assert decide(flow, True)["step_id"] == "garage_menu"
    missing = asyncio.run(flow.async_step_garage_timing({}))
    assert missing.get("errors", {}).get("base") == "missing_controlled_exit_target"
    assert flow.config_entry.options == before
    flow.hass.states.get = lambda _: NS(state="closed", attributes={"supported_features": 3})
    no_stop = asyncio.run(flow.async_step_garage_timing({"controlled_exit_distance_mm": 700}))
    assert no_stop["errors"]["base"] == "unsupported_cover_stop"
    assert flow.config_entry.options == before
    flow.hass.states.get = lambda _: NS(state="closed", attributes={"supported_features": 11})
    assert asyncio.run(flow.async_step_garage_timing({}))["type"] == "create_entry"
    binding = flow.config_entry.options["garage_bindings"]["robot-a"]
    assert binding["enabled"] and binding["controlled_exit_distance_mm"] == 700
    assert not RETIRED.intersection(binding) and "confirm_exit_mode" not in binding


def test_incomplete_cabinet_cannot_be_reenabled():
    flow = locked(door_type="swing_double", geometry_schema=2)
    assert decide(flow, True)["step_id"] == "garage_menu"
    result = asyncio.run(flow.async_step_garage_timing({}))
    assert result["errors"]["base"] == "geometry_unconfirmed"
    assert result["step_id"] == "garage_geometry"


def test_non_target_saves_leave_lock_in_place():
    original = options(exit_verification_pending=True)
    original["garage_bindings"]["robot-b"] = {"enabled": False}
    flow = _options_handler(original, robots=("robot-a", "robot-b"))
    target = deepcopy(original["garage_bindings"]["robot-a"])
    display = asyncio.run(flow.async_step_drawables(_normal_options()))
    assert display["data"]["garage_bindings"]["robot-a"] == target
    assert display["data"]["exit_review_generation"] == 9
    asyncio.run(flow.async_step_garage_select({"duid": "robot-b"}))
    assert asyncio.run(flow.async_step_garage({"enabled": False, "cover_entity_id": "cover.b"}))["type"] == "create_entry"
    assert flow.config_entry.options["garage_bindings"]["robot-a"] == target
    assert flow.config_entry.options["exit_review_generation"] == 9


def test_confirming_one_robot_preserves_the_other_lock_until_last_decision():
    saved = options(exit_clearance_mode="sweep")
    saved["garage_bindings"]["robot-b"] = {"enabled": False, "exit_verification_pending": True}
    for robot in ("robot-a", "robot-b"):
        flow = _options_handler(saved, robots=("robot-a", "robot-b"))
        page = asyncio.run(flow.async_step_garage_select({"duid": robot}))
        assert page["step_id"] == "garage_reconfirm"
        assert decide(flow, False)["type"] == "create_entry"
        saved = flow.config_entry.options
        assert not RETIRED.intersection(saved["garage_bindings"][robot])
        if robot == "robot-a":
            assert saved["exit_review_generation"] == 9
            assert saved["garage_bindings"]["robot-b"]["exit_verification_pending"] is True
    assert "exit_review_generation" not in saved


def test_reconfirm_without_task_mode_does_not_grant_automatic_close():
    original = options(exit_verification_pending=True)
    del original["garage_bindings"]["robot-a"]["task_door_mode"]
    flow = _options_handler(original)
    asyncio.run(flow.async_step_garage_select())
    assert decide(flow, True)["step_id"] == "garage_menu"
    assert asyncio.run(flow.async_step_garage_timing({}))["type"] == "create_entry"
    assert flow.config_entry.options["garage_bindings"]["robot-a"]["task_door_mode"] == "hold_open"


def test_confirmation_cannot_transfer_between_robots():
    original = options(exit_clearance_mode="sweep")
    original["garage_bindings"]["robot-b"] = {"enabled": False, "exit_verification_pending": True}
    flow = _options_handler(original, robots=("robot-a", "robot-b"))
    asyncio.run(flow.async_step_garage_select({"duid": "robot-a"}))
    decide(flow, True)
    other = asyncio.run(flow.async_step_garage_select({"duid": "robot-b"}))
    assert other["step_id"] == "garage_reconfirm"
    assert decide(flow, False, False)["errors"]["base"] == ERROR


@pytest.mark.parametrize("failure", ["dock", "cover", "race", "write"])
def test_lock_release_rechecks_safety_and_concurrency(failure):
    flow = locked(enabled=False)
    robot = flow.config_entry.runtime_data.v1[0]
    robot.garage_setup_error = ERROR
    if failure == "dock":
        robot.garage_status_sample = None
    elif failure == "cover":
        flow.hass.states.get = lambda _: NS(state="closing", attributes={})
    elif failure == "race":
        flow.config_entry.options["show_rooms"] = True
    else:
        flow.hass.config_entries.async_update_entry = Mock(return_value=False)
    before = deepcopy(flow.config_entry.options)
    page = decide(flow, False)
    expected = {"dock": "garage_dock_unverified", "cover": "garage_motion_unverified",
                "race": "options_changed", "write": "garage_write_failed"}[failure]
    assert page.get("reason", page.get("errors", {}).get("base")) == expected
    assert flow.config_entry.options == before and robot.garage_setup_error == ERROR


def test_failed_reload_keeps_old_runtime_revoked():
    flow = locked()
    entry = flow.config_entry
    c = entry.runtime_data.v1[0]
    flow.hass.data = {"roborock_plus_options_snapshot": {entry.entry_id: deepcopy(entry.options)}}
    flow.hass.config_entries.async_reload = AsyncMock(return_value=False)
    flow.hass.bus = NS(async_fire=Mock())
    assert decide(flow, False)["type"] == "create_entry"
    # Model the old owner still attached while HA processes the options listener.
    from test_garage_ownership_release import _runtime, _hass
    old = c.garage_runtime = _runtime(_hass(), c.duid)
    asyncio.run(options_listener()(flow.hass, entry))
    assert c.garage_setup_error == "garage_reload_blocked" and old._closed
    flow.hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


def test_malformed_pending_zero_revokes_even_when_python_dicts_compare_equal():
    from test_garage_ownership_release import _runtime, _hass
    from _garage_pkg.garage_door import GarageControlError

    rt = _runtime(_hass())
    c, entry = rt.coordinator, rt.entry
    raw = dict(rt.binding, exit_verification_pending=False)
    entry.options = {"garage_control_version": 1, "garage_bindings": {c.duid: raw}}
    entry.runtime_data = NS(v1=[c])
    c.garage_runtime = rt
    rt._installed_binding = deepcopy(raw)
    rt.hass.data["roborock_plus_options_snapshot"] = {entry.entry_id: deepcopy(entry.options)}
    rt.hass.config_entries = NS(async_reload=AsyncMock(return_value=True))
    assert rt.binding_matches()
    rt.require_current_binding()
    raw["exit_verification_pending"] = 0
    assert raw == rt._installed_binding
    assert not rt.binding_matches()
    with pytest.raises(GarageControlError, match="garage_reload_blocked"):
        rt.require_current_binding()
    asyncio.run(options_listener()(rt.hass, entry))
    rt.hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)
    assert rt._closed and c.garage_setup_error == "garage_reload_blocked"


@pytest.mark.parametrize("route", ["display", "hardware"])
def test_stale_editor_cannot_overwrite_malformed_pending_zero(route):
    flow = _options_handler(options(exit_verification_pending=False))
    asyncio.run(flow.async_step_garage_select())
    current = flow.config_entry.options["garage_bindings"]["robot-a"]
    current["exit_verification_pending"] = 0
    if route == "display":
        page = asyncio.run(flow.async_step_drawables(_normal_options()))
    else:
        page = asyncio.run(flow.async_step_garage_timing({}))
    assert page == {"type": "abort", "reason": "options_changed"}
    assert type(current["exit_verification_pending"]) is int


@pytest.mark.parametrize("route", ["garage", "garage_geometry"])
@pytest.mark.parametrize("decision", ["disable", "ordinary"])
def test_switching_off_after_ordinary_choice_needs_a_new_decision(route, decision):
    flow = locked()
    original = deepcopy(flow.config_entry.options)
    assert decide(flow, True)["step_id"] == "garage_menu"
    page = asyncio.run(getattr(flow, "async_step_" + route)({"enabled": False}))
    assert page.get("step_id") == "garage_reconfirm"
    assert decide(flow, False, False)["errors"]["base"] == ERROR
    assert flow.config_entry.options == original
    if decision == "disable":
        assert decide(flow, False)["type"] == "create_entry"
    else:
        assert decide(flow, True)["step_id"] == "garage_menu"
        assert asyncio.run(flow.async_step_garage_timing({}))["type"] == "create_entry"
    saved = flow.config_entry.options["garage_bindings"]["robot-a"]
    assert saved["enabled"] is (decision == "ordinary")
    assert not RETIRED.intersection(saved)
