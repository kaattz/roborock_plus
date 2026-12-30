"""Runtime-owned diagnostic observations, isolated from actual HA devices."""
import asyncio
from unittest.mock import Mock

from test_garage_runtime_behaviour import build_runtime


def test_permission_event_refreshes_one_snapshot(monkeypatch):
    from homeassistant.helpers import event
    rt, robot, services, _ = build_runtime(permission=False)
    robot.garage_runtime = rt
    callbacks = []
    def track(hass, watched, callback):
        assert "input_boolean.permit" in watched
        callbacks.append(callback)
        return lambda: None
    monkeypatch.setattr(event, "async_track_state_change_event", track)
    monkeypatch.setattr(rt.hass.bus, "async_listen", lambda *_: lambda: None, raising=False)
    asyncio.run(rt.async_attach())
    refresh = Mock(wraps=rt.controller.refresh)
    monkeypatch.setattr(rt.controller, "refresh", refresh)
    snapshots = []
    for _ in range(5):
        rt.add_listener(lambda: snapshots.append(rt.diagnostic_snapshot))
    rt.publish()
    assert refresh.call_count == 1
    assert len(snapshots) == 5
    assert snapshots[0]["attributes"]["close_allowed"] is False
    from custom_components.roborock_plus.garage_entities import (
        GarageBinarySensor, GaragePhaseSensor, BINARY_KEYS,
    )
    robot.device_info = {}
    phase = GaragePhaseSensor(robot)
    binary = [GarageBinarySensor(robot, key) for key in BINARY_KEYS]
    for _ in range(100):
        assert phase.native_value == phase.extra_state_attributes["phase"]
        for sensor in binary:
            assert sensor.is_on == snapshots[0]["binary"][sensor.translation_key]
            assert sensor.extra_state_attributes["task_door_mode"] == "after_exit"
    assert refresh.call_count == 1
    for n, (state, restored, expected) in enumerate((
        ("on", False, True), ("on", True, False), ("unknown", False, False),
        ("on", False, True), ("off", False, False),
    ), 2):
        rt.hass.states.set("input_boolean.permit", state, restored=restored)
        callbacks[0](None)
        assert len(snapshots) == n * 5 and refresh.call_count == n
        assert snapshots[-1]["attributes"]["close_allowed"] is expected
    assert snapshots[5]["attributes"]["close_allowed"] is True
    assert not services.calls and not robot.robot_commands


def test_snapshot_uses_observation_identity_not_controller(monkeypatch):
    rt, _, _, _ = build_runtime()
    c = rt.controller
    c.refresh()
    c.state = c.state._replace(operation_id=32)
    c.return_pause_timing = {"sent_at": 12.0, "push_at": None}
    c.held_at_door = True
    c.phase = "held_at_door"
    snap = rt._capture_diagnostics()
    c.return_pause_timing["push_at"] = 14.0
    attrs = snap["attributes"]
    assert attrs["operation_id"] == 32
    assert attrs["held_at_door"] and not attrs["task_in_progress"]
    assert attrs["return_pause_timing"]["push_at"] is None
    assert snap["binary"]["garage_closed_confirmed"] is True
