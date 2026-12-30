"""D1–D5. Run the actual option steps and listener with no HA or device calls."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from test_garage_observation_revocation import options_listener
from test_garage_ownership_release import _hass, _runtime
from test_options_ui import _options_handler, _valid_garage


def editor(*, disable=False):
    bindings = {"robot-a": _valid_garage(), "robot-b": dict(_valid_garage(), cover_entity_id="cover.b")}
    flow = _options_handler({"garage_bindings": bindings}, robots=tuple(bindings))
    entry = flow.config_entry
    flow.hass.data = {"roborock_plus_options_snapshot": {entry.entry_id: deepcopy(entry.options)}}
    flow._garage_duid = "robot-a"
    flow._garage_draft = dict(bindings["robot-a"], enabled=not disable, cover_entity_id="cover.new")
    for robot in entry.runtime_data.v1:
        robot.garage_runtime = _runtime(_hass(), robot.duid)
        robot.garage_setup_error = None
    flow.hass.config_entries.async_update_entry = Mock(wraps=flow.hass.config_entries.async_update_entry)
    return flow, *entry.runtime_data.v1


def save(flow):
    return asyncio.run(flow.async_step_garage_timing({}))


def test_reconfirmation_cannot_interrupt_an_independent_brake():
    saved = dict(_valid_garage(), exit_verification_pending=True)
    flow = _options_handler({"garage_bindings": {"robot-a": saved}})
    robot = flow.config_entry.runtime_data.v1[0]
    robot.garage_runtime = _runtime(_hass(), robot.duid)
    robot.garage_runtime._safety = NS(busy=True)
    flow.hass.config_entries.async_update_entry = Mock()
    asyncio.run(flow.async_step_garage_select({"duid": "robot-a"}))
    result = asyncio.run(flow.async_step_garage_reconfirm({"exit_decision": "disable", "confirm_exit_mode": True}))
    assert result["errors"]["base"] == "garage_busy"
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize("state", ["held_at_door", "blocked", "setup_failed"])
@pytest.mark.parametrize("disable", [False, True])
def test_static_fault_allows_repair_or_disable_without_contacts(state, disable):
    flow, robot, _ = editor(disable=disable)
    flow.hass.states.get = lambda entity: (
        NS(state="closed", attributes={"supported_features": 3}) if entity.startswith("cover.") else None
    )
    if state == "setup_failed":
        robot.garage_runtime = None
        robot.garage_setup_error = "garage_setup_failed"
    else:
        ctl = robot.garage_runtime.controller
        ctl.phase = state
        ctl.held_at_door = True
        ctl.close_interrupted = True
        ctl.return_in_progress = True
    result = save(flow)
    assert "data" in result and result["data"] is None
    flow.hass.config_entries.async_update_entry.assert_called_once()
    assert flow.config_entry.options["garage_bindings"]["robot-a"]["enabled"] is not disable


@pytest.mark.parametrize("fault", ["sequence", "lock", "protection", "return_pause", "closing",
                                   "manual", "stale", "sdk", "poll", "service", "initializing"])
def test_busy_sibling_rejects_before_write(fault):
    flow, robot, other = editor(disable=True)
    rt = other.garage_runtime
    rt.controller.held_at_door = True
    if fault == "sequence":
        rt._sequence_task = NS(done=lambda: False)
    elif fault == "lock":
        asyncio.run(rt._passage_lock.acquire())
    elif fault == "protection":
        rt._safety = NS(busy=True)
    elif fault == "return_pause":
        rt.controller._protecting_return = NS(done=lambda: False)
    elif fault == "closing":
        rt.controller._closing = True
    elif fault == "manual":
        rt._manual_return_pending = True
    elif fault == "stale":
        other.garage_status_sample["request_started_at"] -= timedelta(seconds=20)
    elif fault == "sdk":
        other.properties_api.status.in_cleaning = 1
    elif fault == "poll":
        other.garage_status_sample["in_returning"] = 1
    elif fault == "service":
        other.garage_status_sample["state"] = other.properties_api.status.state = "washing_the_mop"
    else:
        other.garage_runtime = None
        other.garage_setup_error = "session_recovery_required"
    result = save(flow)
    assert result.get("errors", {}).get("base") in ("garage_busy", "garage_dock_unverified")
    flow.hass.config_entries.async_update_entry.assert_not_called()
    assert not robot.garage_runtime._closed and not rt._closed
    assert flow.config_entry.options["garage_bindings"]["robot-a"]["enabled"]


@pytest.mark.parametrize("cover", ["cover.door", "cover.new", "cover.b"])
@pytest.mark.parametrize("state", ["opening", "closing"])
def test_must_confirm_all_old_and_new_doors_stationary(cover, state):
    flow, robot, _ = editor()
    robot.garage_runtime = None
    robot.garage_setup_error = "garage_setup_failed"
    original = flow.hass.states.get
    flow.hass.states.get = lambda key: (
        NS(state=state, attributes={"supported_features": 3, "restored": True})
        if key == cover else original(key)
    )
    assert save(flow)["errors"]["base"] == "garage_motion_unverified"
    flow.hass.config_entries.async_update_entry.assert_not_called()


def test_disabled_draft_does_not_interrupt_busy_sibling():
    flow, robot, other = editor(disable=True)
    entry = flow.config_entry
    entry.options["garage_bindings"]["robot-a"] = {"enabled": False}
    flow._original_options = deepcopy(entry.options)
    flow.options = deepcopy(entry.options)
    flow.hass.data["roborock_plus_options_snapshot"][entry.entry_id] = deepcopy(entry.options)
    robot.garage_runtime = None
    robot.garage_status_sample = None
    other.garage_runtime.entry = entry
    other.garage_runtime._installed_binding = deepcopy(entry.options["garage_bindings"][other.duid])
    other.garage_runtime._safety = NS(busy=True, issue=None)
    flow.hass.config_entries.async_reload = Mock(side_effect=AssertionError("unexpected reload"))
    result = save(flow)
    assert result["type"] == "create_entry" and result.get("data") is None
    assert entry.options["garage_bindings"]["robot-a"]["cover_entity_id"] == "cover.new"
    assert "garage_control_version" not in entry.options
    assert robot.garage_setup_error is other.garage_setup_error is None
    asyncio.run(options_listener()(flow.hass, entry))
    assert not other.garage_runtime._closed and not entry.runtime_data.options_reload_pending
    other.garage_runtime.require_current_binding()
    assert robot.garage_setup_error is other.garage_setup_error is None
    flow.hass.config_entries.async_reload.assert_not_called()


def test_unbound_sibling_need_not_be_docked():
    from test_options_ui import parked_coordinator

    flow, _, _ = editor()
    sibling = parked_coordinator("never-bound")
    sibling.garage_status_sample["state"] = sibling.properties_api.status.state = "cleaning"
    flow.config_entry.runtime_data.v1.append(sibling)
    result = save(flow)
    assert result["type"] == "create_entry"
    assert flow.config_entry.options["garage_bindings"]["robot-a"]["cover_entity_id"] == "cover.new"


def set_old_door(flow, state):
    original = flow.hass.states.get
    flow.hass.states.get = lambda key: (
        NS(state="closed" if state == "restored" else state,
           attributes={"supported_features": 3, "restored": state == "restored"})
        if key == "cover.door" else original(key)
    )


@pytest.mark.parametrize("mode", ["replace", "disable"])
def test_offline_cover_repair(mode):
    for state in ("unavailable", "unknown", "restored"):
        flow, robot, _ = editor(disable=mode == "disable")
        robot.garage_runtime.controller.held_at_door = True
        set_old_door(flow, state)
        result = save(flow)
        assert result["type"] == "create_entry"
        saved = flow.config_entry.options["garage_bindings"]["robot-a"]
        assert saved["enabled"] is (mode == "replace") and saved["cover_entity_id"] == "cover.new"


def test_offline_cover_rejects_moving_old_door():
    for state in ("opening", "closing"):
        flow, _, _ = editor(disable=True)
        set_old_door(flow, state)
        result = save(flow)
        assert result.get("errors", {}).get("base") == "garage_motion_unverified"
        flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize("cover", ["cover.new", "cover.b", "unchanged"])
@pytest.mark.parametrize("state", ["unknown", "unavailable", "restored"])
def test_offline_cover_cannot_be_kept_or_adopted(cover, state):
    flow, _, _ = editor()
    if cover == "unchanged":
        flow._garage_draft.update(cover_entity_id="cover.door", dock_settle_seconds=7)
        cover = "cover.door"
    original = flow.hass.states.get
    flow.hass.states.get = lambda key: (
        NS(state="closed" if state == "restored" else state,
           attributes={"supported_features": 3, "restored": state == "restored"})
        if key == cover else original(key)
    )
    result = save(flow)
    assert result.get("errors", {}).get("base") == "garage_motion_unverified"
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize("fault", ["brake", "moving", "unknown"])
def test_offline_old_cover_does_not_waive_brake_or_dock_check(fault):
    flow, robot, _ = editor(disable=True)
    set_old_door(flow, "unavailable")
    if fault == "brake":
        robot.garage_runtime._safety = NS(busy=True)
    elif fault == "moving":
        robot.properties_api.status.state = "cleaning"
    else:
        robot.garage_status_sample = None
    result = save(flow)
    assert result.get("errors", {}).get("base") in ("garage_busy", "garage_dock_unverified")
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize("failure", ["false", "exception"])
def test_failure_restores_prior_error_and_blocks_interleaved_start(failure):
    flow, robot, other = editor()
    robot.garage_setup_error = "garage_setup_failed"
    robot.garage_runtime = None
    seen = []

    def write(entry, *, options):
        seen.append((robot.garage_setup_error, other.garage_setup_error))
        if failure == "exception":
            raise RuntimeError("injected storage error")
        return False

    flow.hass.config_entries.async_update_entry = write
    assert save(flow)["errors"]["base"] == "garage_write_failed"
    assert seen == [("garage_reload_blocked", "garage_reload_blocked")]
    assert robot.garage_setup_error == "garage_setup_failed"
    assert other.garage_setup_error is None and not other.garage_runtime._closed


@pytest.mark.parametrize("outcome", ["false", "exception", "success"])
def test_external_disable_revokes_before_reload(outcome):
    flow, robot, other = editor()
    entry = flow.config_entry
    entry.options["garage_bindings"]["robot-a"]["enabled"] = False
    alarms = []
    robot.garage_runtime.hass.bus.async_fire = lambda name, event: alarms.append(event["reason"])
    observations = []
    robot.garage_runtime.add_listener(
        lambda: observations.append((robot.garage_setup_error, robot.garage_runtime._closed))
    )
    reloads = []

    async def reload(entry_id):
        reloads.append(entry_id)
        assert robot.garage_setup_error == other.garage_setup_error == "garage_reload_blocked"
        assert robot.garage_runtime._closed and other.garage_runtime._closed
        assert observations == [("garage_reload_blocked", False)]
        assert alarms == ["garage_reload_blocked"]
        if outcome == "exception":
            raise RuntimeError("injected reload error")
        return outcome == "success"

    flow.hass.config_entries.async_reload = reload
    if outcome == "exception":
        with pytest.raises(RuntimeError, match="injected reload"):
            asyncio.run(options_listener()(flow.hass, entry))
    else:
        asyncio.run(options_listener()(flow.hass, entry))
    assert reloads == [entry.entry_id]
    assert robot.garage_setup_error == "garage_reload_blocked"
    assert alarms == ["garage_reload_blocked"]
