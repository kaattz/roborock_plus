"""T58. Compare the published recovery facts with an independent, live reset."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from test_fixed_dock_status import poll
from test_garage_entities import coordinator, entities  # noqa: F401
from test_garage_explicit_reset import FAULT, held
from test_garage_short_exit import short_exit
from _garage_pkg.door_sweep_store import STORAGE_KEY
from _garage_pkg.garage_door import GarageControlError


FIELDS = ("recovery_required", "recovery_ready", "recovery_blocker", "recovery_reason")


def recovery(attributes):
    return tuple(attributes[field] for field in FIELDS)


def published(rt):
    return recovery(rt.diagnostic_snapshot["attributes"])


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("short", [False, True])
def test_only_real_charging_samples_complete_the_window(monkeypatch, opened, short):
    rig = held(monkeypatch, seconds=4, opened=opened, short=short)
    rt = rig.runtime
    for _ in range(3):
        rt.publish()
        assert published(rt) == (True, False, "garage_dock_unverified", FAULT)
    # Wall time alone does not advance the completed status sample.
    rig.robot.now += 1
    rt.publish()
    assert published(rt)[1] is False
    poll(rig, seconds=0)
    assert published(rt) == (True, True, None, FAULT)
    assert rt.controller.held_at_door and rt.controller.close_interrupted
    rt.reset(recover=True)
    assert published(rt) == (False, False, None, None)
    assert not rig.robot.events and not rig.calls


def test_no_raw_pose_needed_only_for_reviewed_short_exit(monkeypatch):
    rig = held(monkeypatch, short=True)
    rt = rig.runtime
    rt.coordinator.garage_dock_reference = rt.coordinator.garage_position_sample = None
    rig.trait.raw_api_response = None
    rt.publish()
    assert published(rt) == (True, True, None, FAULT)
    rig.record["revision"] = "different"
    rt.publish()
    assert published(rt)[1] is False
    assert published(rt)[2]
    with pytest.raises(GarageControlError) as failure:
        rt.reset(recover=True)
    assert failure.value.reason == published(rt)[2]


@pytest.mark.parametrize("phase", ["idle", "outside", "controlled_exit", "resuming_return", "blocked"])
def test_nonphysical_states_do_not_offer_recovery(monkeypatch, phase):
    rig = short_exit(monkeypatch)
    rt = rig.runtime
    reason = "unmanaged_task" if phase == "blocked" else None
    rt.controller.phase = phase
    rt.controller.task_in_progress = phase not in ("blocked", "idle")
    rt._safety.issue = reason
    rt.publish()
    assert published(rt) == (False, False, reason, reason)


def invalidate(rig, case):
    rt = rig.runtime
    c, ctl = rt.coordinator, rt.controller
    if case == "binding":
        rt.entry.options["garage_bindings"]["robot"]["cover_entity_id"] = "cover.other"
    elif case == "passage":
        asyncio.run(rt._passage_lock.acquire())
    elif case == "sequence":
        rt._sequence_task = NS(done=lambda: False)
    elif case == "brake":
        rt._safety._brake = NS(done=lambda: False)
    elif case == "pending":
        ctl._pause_map = ctl.robot.map_flag  # A floor change would revoke the pending pause at refresh.
        ctl._pause_pending = True
    elif case == "moving":
        previous = ctl.door_observation
        ctl.door_observation = lambda: {**previous(), "moving": True}
    elif case == "contact":
        previous = ctl.door_observation
        ctl.door_observation = lambda: {**previous(), "open_contact": None}
    elif case == "conflict":
        previous = ctl.door_observation
        ctl.door_observation = lambda: {**previous(), "open_contact": "off"}
    elif case == "sdk":
        c.properties_api.status.in_cleaning = 1
    elif case == "task":
        c.garage_status_sample["in_returning"] = 1
    elif case == "floor":
        c.garage_status_sample["map_flag"] = 1
    elif case == "stale":
        rig.robot.now += 180
    elif case == "missing_frame":
        c.garage_dock_reference = None
    elif case == "calibration":
        rig.record["revision"] = "different"
    else:
        raise AssertionError(case)


@pytest.mark.parametrize(("case", "reason"), [
    ("binding", "geometry_confirmation_changed"),
    ("passage", "garage_busy"),
    ("sequence", "garage_busy"),
    ("brake", "garage_busy"),
    ("pending", "garage_busy"),
    ("moving", "garage_motion_unverified"),
    ("contact", "feedback_unavailable"),
    ("conflict", "endpoint_conflict"),
    ("sdk", "garage_task_active"),
    ("task", "garage_task_active"),
    ("floor", "garage_dock_unverified"),
    ("stale", "garage_dock_unverified"),
    ("missing_frame", "dock_clearance_unverified"),
    ("calibration", None),
])
def test_diagnostics_and_real_reset_reject_the_same_fault(monkeypatch, case, reason):
    rig = held(monkeypatch)
    rt = rig.runtime
    invalidate(rig, case)
    rt.publish()
    required, ready, blocker, cause = published(rt)
    assert required and not ready and blocker
    assert cause == FAULT
    if reason:
        assert blocker == reason
    with pytest.raises(GarageControlError) as failure:
        rt.reset(recover=True)
    assert failure.value.reason == blocker
    assert rt.controller.held_at_door and rt.controller.last_error == FAULT
    assert not rig.robot.events and not rig.calls


@pytest.mark.parametrize("case", ["binding", "brake", "moving", "contact", "task", "floor", "calibration"])
def test_live_reset_must_not_trust_a_ready_snapshot(monkeypatch, case):
    rig = held(monkeypatch)
    rt = rig.runtime
    assert published(rt)[1] is True
    invalidate(rig, case)  # No status callback or publish between the fault and the request.
    with pytest.raises(GarageControlError):
        rt.reset(recover=True)
    assert rt.controller.held_at_door and rt.controller.close_interrupted
    assert not rig.robot.events and not rig.calls


@pytest.mark.parametrize("invalid_geometry", [False, True])
def test_capturing_diagnostics_is_read_only(monkeypatch, invalid_geometry):
    rig = held(monkeypatch)
    rt = rig.runtime
    ctl = rt.controller
    if invalid_geometry:
        rt.coordinator.garage_dock_reference = None

    def forbidden(*args, **kwargs):
        raise AssertionError("diagnostic read entered a mutating safety path")

    for owner, names in (
        (rt, ("_verify_reset", "robot_observation", "_observe_dock_poll")),
        (ctl, ("observe_reset_endpoint", "refresh", "require_docked_clearance", "hold_at_door")),
        (ctl.evidence, ("observe", "invalidate")),
    ):
        for name in names:
            if hasattr(owner, name):
                monkeypatch.setattr(owner, name, forbidden)
    robot, state = ctl.robot, ctl.state

    def facts():
        return (ctl.command_epoch, ctl.phase, ctl.last_error, ctl.fault_utc, ctl.held_at_door,
                ctl.close_interrupted, rt._dock_polls, rt.last_issue, rt.safety_issue,
                deepcopy(vars(ctl.evidence)), list(rig.issues))

    before = facts()
    for _ in range(3):
        attributes = rt._capture_diagnostics()["attributes"]
        assert attributes["recovery_ready"] is not invalid_geometry
    assert facts() == before
    assert ctl.robot is robot and ctl.state is state
    assert not rig.robot.events and not rig.calls


def test_absent_store_must_not_be_created_by_readiness(monkeypatch):
    rig = held(monkeypatch, short=True)
    rt = rig.runtime
    del rt.hass.data[STORAGE_KEY]
    keys = set(rt.hass.data)
    attrs = rt._capture_diagnostics()["attributes"]
    assert not attrs["recovery_ready"] and attrs["recovery_blocker"]
    assert set(rt.hass.data) == keys
    assert rt.controller.last_error == FAULT


@pytest.mark.parametrize("error", [
    None, "session_recovery_required", "garage_setup_failed", "garage_reload_blocked",
    "exit_mode_reconfirmation_required",
])
def test_setup_failures_hide_even_a_previously_ready_snapshot(entities, monkeypatch, error):
    rig = held(monkeypatch)
    coord = coordinator(runtime=rig.runtime)
    phase = entities.GaragePhaseSensor(coord)
    binaries = entities.build_garage_binary_entities([coord])
    assert recovery(phase.extra_state_attributes) == (True, True, None, FAULT)
    assert len(binaries) == 4
    assert all(set(FIELDS).isdisjoint(entity.extra_state_attributes) for entity in binaries)
    if error is None:
        coord.garage_runtime = None
    coord.garage_setup_error = error
    expected = error or "runtime_unavailable"
    assert phase.native_value == "blocked"
    assert recovery(phase.extra_state_attributes) == (False, False, expected, expected)
    assert all(set(FIELDS).isdisjoint(entity.extra_state_attributes) for entity in binaries)
