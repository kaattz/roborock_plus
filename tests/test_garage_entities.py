"""Exercise the real garage entity code with only the HA boundary faked.

The entity keys are unchanged so dashboards and the existing notification
automation keep working. What the entities *mean* changed with the position-driven
rewrite:

* ``garage_problem`` now reports unusable evidence, not a latch a human must
  clear. There is no ``manual_hold`` phase any more, by design.
* the phase vocabulary matches the seven-step controller.

These tests pin the meanings that a household actually sees.
"""

import ast
import asyncio
from collections.abc import Mapping
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import garage_pkg_loader  # noqa: F401
from _garage_pkg.garage_runtime import GarageRuntime
from _garage_pkg.garage_config import requires_exit_reconfirmation


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components/roborock_plus"


class FakeEntity:
    def __init__(self, unique_id, device_info):
        self._attr_unique_id = unique_id
        self._attr_device_info = device_info
        self.removers = []
        self.writes = 0

    async def async_added_to_hass(self):
        pass

    def async_on_remove(self, callback):
        self.removers.append(callback)

    def async_write_ha_state(self):
        self.writes += 1


@pytest.fixture
def entities():
    path = COMPONENT / "garage_entities.py"
    assert path.is_file(), "Garage diagnostic entities have not been implemented"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if not isinstance(node, (ast.Import, ast.ImportFrom))]
    tree.body.insert(0, ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0))
    scope = {
        "RoborockEntity": FakeEntity,
        "BinarySensorEntity": type("BinarySensorEntity", (), {}),
        "SensorEntity": type("SensorEntity", (), {}),
        "BinarySensorDeviceClass": SimpleNamespace(PROBLEM="problem"),
        "SensorDeviceClass": SimpleNamespace(ENUM="enum"),
        "EntityCategory": SimpleNamespace(DIAGNOSTIC="diagnostic"),
        "Mapping": Mapping,
        "requires_exit_reconfirmation": requires_exit_reconfirmation,
        "deepcopy": deepcopy,
        "callback": lambda fn: fn,
    }
    exec(compile(ast.fix_missing_locations(tree), str(path), "exec"), scope)
    return SimpleNamespace(**scope)


def coordinator(*, enabled=True, runtime=None, error=None, duid="robot-a"):
    return SimpleNamespace(
        duid=duid, duid_slug=duid.replace("-", "_"),
        device_info={"identifiers": {("roborock_plus", duid)}}, data=None,
        config_entry=SimpleNamespace(options={"garage_bindings": {duid: {
            "enabled": enabled, "cover_entity_id": "cover.door",
            "task_door_mode": "after_exit", "open_source": "contact",
            "close_source": "contact"}}}),
        garage_runtime=runtime, garage_setup_error=error,
    )


class SnapshotRuntime:
    """No controller or calculation methods are available to entity getters."""

    def __init__(self, snapshot):
        self.diagnostic_snapshot = snapshot
        self.listeners = []

    @property
    def controller(self):
        raise AssertionError("entity read live controller instead of published snapshot")

    def add_listener(self, callback):
        self.listeners.append(callback)
        return lambda: self.listeners.remove(callback)


def runtime(*, quality="confirmed", reached=True, passage=True,
            phase="outside", last_error=None):
    state = SimpleNamespace(
        operation_id=7, open_confirmed=reached if quality == "confirmed" else None,
        closed_confirmed=False if quality == "confirmed" else None,
        open=SimpleNamespace(quality=quality, source="position", reason=None),
        close=SimpleNamespace(quality="confirmed", source="contact", reason=None),
    )
    observation = SimpleNamespace(
        controller=SimpleNamespace(
            state=state if quality != "unknown" else None, passage_allowed=passage,
            phase=phase, last_error=last_error, held_at_door=phase == "held_at_door",
            initial_reason=None, reason_history=(), task_in_progress=True, return_pause_timing={
                "sent_at": 100., "ack_at": 101., "push_at": None, "confirmed_at": 109.85,
            },
        ),
        _safety=SimpleNamespace(issue=None), diagnostic_close_allowed=lambda: True,
        _recovery_attributes=lambda phase, reason: dict(
            recovery_required=phase == "held_at_door", recovery_ready=False,
            recovery_blocker=None, recovery_reason=reason),
        binding={"cover_entity_id": "cover.door", "task_door_mode": "after_exit",
                 "open_source": "position", "close_source": "contact"},
        stage_attributes=lambda: {
            "stage_runtime_id": "run", "stage_session_id": "stage",
            "stage_interruption_revision": 2, "stage_result": "failed",
            "stage_reason": "interrupted",
        },
        exit_target_attributes=lambda: {
            "exit_clearance": {"permitted": False}, "controlled_exit_target": [123, 456],
        },
    )
    return SnapshotRuntime(GarageRuntime._capture_diagnostics(observation))


def keyed(values):
    return {value._attr_translation_key: value for value in values}


def test_factories_only_register_explicit_enabled_robot_bindings(entities):
    coords = [coordinator(), coordinator(enabled=False), coordinator(enabled="true")]
    binary = entities.build_garage_binary_entities(coords)
    sensors = entities.build_garage_sensor_entities(coords)
    assert set(keyed(binary)) == {"garage_open_confirmed", "garage_closed_confirmed",
                                 "garage_passage_allowed", "garage_problem"}
    assert len(binary) == 4
    assert len(sensors) == 1
    for entity in binary + sensors:
        assert entity._attr_unique_id == f"{entity._attr_translation_key}_robot_a"
        assert entity._attr_device_info == coords[0].device_info


def test_unobserved_endpoints_and_passage_are_unknown(entities):
    rt = runtime(quality="unknown", passage=None)
    binary = keyed(entities.build_garage_binary_entities([coordinator(runtime=rt)]))
    for name in ("garage_open_confirmed", "garage_closed_confirmed", "garage_passage_allowed"):
        assert binary[name].is_on is None


def test_estimated_passage_never_makes_confirmed_endpoint_on(entities):
    binary = keyed(entities.build_garage_binary_entities([coordinator(runtime=runtime(quality="estimated"))]))
    assert binary["garage_open_confirmed"].is_on is None
    assert binary["garage_passage_allowed"].is_on is True
    assert binary["garage_problem"].is_on is False


def test_confirmed_endpoint_not_reached_is_false(entities):
    binary = keyed(entities.build_garage_binary_entities([coordinator(runtime=runtime(reached=False, passage=False))]))
    assert binary["garage_open_confirmed"].is_on is False
    assert binary["garage_passage_allowed"].is_on is False


def test_a_problem_is_unusable_evidence_not_a_latch(entities):
    """``garage_problem`` reports evidence trouble, and clears on its own.

    The old meaning was "someone must reset this". That latch is gone; what
    remains is "the door cannot be read right now", which resolves itself.
    """
    broken = keyed(entities.build_garage_binary_entities(
        [coordinator(runtime=runtime(phase="blocked", last_error="feedback_unavailable"))]))
    assert broken["garage_problem"].is_on is True

    healthy = keyed(entities.build_garage_binary_entities(
        [coordinator(runtime=runtime(phase="outside", last_error=None))]))
    assert healthy["garage_problem"].is_on is False


def test_bad_enabled_config_still_exposes_problem_and_blocked_phase(entities):
    coord = coordinator(error="duplicate_binding")
    binary = keyed(entities.build_garage_binary_entities([coord]))
    phase = entities.build_garage_sensor_entities([coord])[0]
    assert binary["garage_problem"].is_on is True
    assert binary["garage_open_confirmed"].is_on is None
    assert binary["garage_passage_allowed"].is_on is None
    assert phase.native_value == "blocked"
    assert phase.extra_state_attributes["reason"] == "duplicate_binding"


def test_phase_attributes_expose_evidence_without_a_session(entities):
    """The diagnostics still explain the state; the session id is gone by design."""
    sensor = entities.build_garage_sensor_entities([coordinator(runtime=runtime(phase="outside"))])[0]
    attrs = sensor.extra_state_attributes
    assert attrs["phase"] == "outside"
    assert attrs["cover_entity_id"] == "cover.door"
    assert attrs["task_door_mode"] == "after_exit"
    assert attrs["open_source"] == "position"
    assert attrs["open_quality"] == "confirmed"
    assert "session_id" not in attrs, 'task attribution was removed from the design'


def test_phase_exposes_a_snapshot_of_return_pause_times(entities):
    rt = runtime()
    sensor = entities.build_garage_sensor_entities([coordinator(runtime=rt)])[0]
    snapshot = sensor.extra_state_attributes["return_pause_timing"]
    assert snapshot["push_at"] is None
    assert snapshot["confirmed_at"] == "1970-01-01T00:01:49.850000+00:00"
    snapshot["push_at"] = "1970-01-01T00:01:43+00:00"
    assert sensor.extra_state_attributes["return_pause_timing"]["push_at"] is None


def test_binary_keeps_blueprint_and_evidence_fields_but_phase_has_all_details(entities):
    rt = runtime()
    coord = coordinator(runtime=rt)
    binary = keyed(entities.build_garage_binary_entities([coord]))
    phase = entities.build_garage_sensor_entities([coord])[0]
    details = rt.diagnostic_snapshot["attributes"]
    assert binary["garage_problem"]._attr_device_class == "problem"
    phase_only = {"exit_clearance", "controlled_exit_target", "stage_result", "stage_reason",
                  "return_pause_timing", "close_allowed", "held_at_door", "task_in_progress",
                  "recovery_required", "recovery_ready", "recovery_blocker", "recovery_reason",
                  "initial_reason", "reason_history"}
    for entity in binary.values():
        assert entity.extra_state_attributes == {k: v for k, v in details.items() if k not in phase_only}
    assert phase.extra_state_attributes == {**details, "reason_history": list(details["reason_history"])}
    assert phase_only <= phase.extra_state_attributes.keys()
    phase.extra_state_attributes["exit_clearance"]["permitted"] = True
    assert phase.extra_state_attributes["exit_clearance"]["permitted"] is False


def test_reload_failure_never_reads_stale_snapshot(entities):
    class OldRuntime:
        @property
        def diagnostic_snapshot(self):
            raise AssertionError("setup failure must take precedence over previous snapshots")

    coord = coordinator(runtime=OldRuntime(), error="garage_reload_blocked")
    sensors = keyed(entities.build_garage_binary_entities([coord]))
    phase = entities.build_garage_sensor_entities([coord])[0]
    assert phase.native_value == "blocked"
    for key, entity in sensors.items():
        assert entity.is_on is (True if key == "garage_problem" else None)
    for entity in [phase, *sensors.values()]:
        attrs = entity.extra_state_attributes
        assert attrs["phase"] == "blocked" and attrs["reason"] == "garage_reload_blocked"
        assert attrs["task_door_mode"] == "after_exit"
        assert attrs["open_quality"] == "unknown" and attrs["open_source"] == "contact"
        assert "exit_clearance" not in attrs


@pytest.mark.parametrize("rt", [None, SnapshotRuntime(None), SnapshotRuntime({})])
def test_pending_initialization_has_no_positive_evidence(entities, rt):
    coord = coordinator(runtime=rt)
    phase = entities.build_garage_sensor_entities([coord])[0]
    assert phase.native_value == "blocked"
    for entity in entities.build_garage_binary_entities([coord]):
        assert entity.is_on is (True if entity._attr_translation_key == "garage_problem" else None)
        assert entity.extra_state_attributes["task_door_mode"] == "after_exit"


def test_entities_read_replacement_snapshot_and_unsubscribe(entities):
    rt = runtime()
    coord = coordinator(runtime=rt)
    binary = keyed(entities.build_garage_binary_entities([coord]))
    phase = entities.build_garage_sensor_entities([coord])[0]
    for entity in [phase, *binary.values()]:
        asyncio.run(entity.async_added_to_hass())
    assert phase.native_value == "outside" and binary["garage_passage_allowed"].is_on
    rt.diagnostic_snapshot = runtime(phase="held_at_door", passage=False,
                                     last_error="pause_not_confirmed").diagnostic_snapshot
    for callback in rt.listeners:
        callback()
    assert phase.native_value == "held_at_door"
    assert binary["garage_passage_allowed"].is_on is False
    for entity in [phase, *binary.values()]:
        assert entity.writes == 1
        assert entity.extra_state_attributes["reason"] == "pause_not_confirmed"
        entity.removers[0]()
    assert not rt.listeners


@pytest.mark.parametrize("phase", ["idle", "opening", "outside", "closing",
                                   "closed_outside", "pausing_return",
                                   "resuming_return", "pausing_exit", "controlled_exit",
                                   "held_at_door", "blocked"])
def test_every_controller_phase_is_a_valid_enum_value(entities, phase):
    sensor = entities.build_garage_sensor_entities([coordinator(runtime=runtime(phase=phase))])[0]
    assert sensor.native_value == phase
    assert phase in sensor._attr_options


@pytest.mark.parametrize("file", ["strings.json", "translations/zh-Hans.json", "translations/en.json"])
def test_entity_phases_and_quality_descriptions_are_translated(entities, file):
    data = json.loads((COMPONENT / file).read_text(encoding="utf-8"))["entity"]
    sensor = data["sensor"]["garage_phase"]
    labels = sensor["state"]
    assert set(labels) == set(entities.GARAGE_PHASES)
    assert all(value.strip() for value in labels.values())
    assert sensor["state_attributes"]["phase"]["state"] == labels
    for key in entities.BINARY_KEYS:
        binary = data["binary_sensor"][key]
        assert binary["name"]
        assert binary["state_attributes"]["phase"]["state"] == labels
