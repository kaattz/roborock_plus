"""T59. The recovery hint is advisory, one per incident, on its own event."""

from types import SimpleNamespace as NS

import pytest

from test_fixed_dock_status import charging_polls, poll
from test_garage_explicit_reset import FAULT, held, issue_events
from test_garage_short_exit import short_exit
from _garage_pkg.garage_door import GarageControlError


READY = "roborock_plus_garage_recovery_ready"
ISSUE = "roborock_plus_garage_issue"


def hints(rig):
    return [payload for name, payload in rig.issues if name == READY]


@pytest.mark.parametrize("opened", [False, True])
def test_one_hint_after_the_entire_window_not_a_second_issue(monkeypatch, opened):
    rig = held(monkeypatch, seconds=4, opened=opened, short=True)
    rt = rig.runtime
    assert not hints(rig)
    rt.coordinator.vacuum_entity_id = "vacuum.renamed"
    rt.coordinator.garage_vacuum_entity_id = "vacuum.old"
    poll(rig)
    assert [name for name, _ in rig.issues] == [ISSUE, READY]
    hint, = hints(rig)
    assert "active" not in hint
    assert hint["reason"] == hint["initial_reason"] == FAULT
    assert hint["phase"] == "held_at_door"
    assert hint["door_state"] == ("open" if opened else "closed")
    assert hint["cover_entity_id"] == rt.binding["cover_entity_id"]
    assert hint["vacuum_entity_id"] == "vacuum.renamed"
    assert hint["fault_generation"] == rt.controller.fault_generation
    charging_polls(rig, 100)
    assert [name for name, _ in rig.issues] == [ISSUE, READY]
    assert rt.controller.held_at_door
    assert rt.last_issue == rt.safety_issue == rt.controller.last_error == FAULT
    assert not rig.robot.events and not rig.calls


@pytest.mark.parametrize("lookup", ["present", "absent", "unregistered", "unavailable"])
def test_both_events_resolve_the_same_robot(monkeypatch, lookup):
    rig = held(monkeypatch, seconds=4, short=True)
    rt = rig.runtime
    c = rt.coordinator
    c.garage_vacuum_entity_id = "vacuum.fallback"
    if lookup == "unavailable":
        def missing_registry(_self):
            raise KeyError("entity_registry")
        monkeypatch.setattr(type(c), "vacuum_entity_id", property(missing_registry), raising=False)
    elif lookup != "absent":
        c.vacuum_entity_id = "vacuum.live" if lookup == "present" else None
    expected = "vacuum.live" if lookup == "present" else "vacuum.fallback"
    rt._safety.issue = rt.controller.last_error = "unmanaged_return"
    rt.notify("unmanaged_return")
    poll(rig)
    assert len(hints(rig)) == 1
    assert issue_events(rig)[-1][1]["vacuum_entity_id"] == expected
    assert hints(rig)[0]["vacuum_entity_id"] == expected


def test_unsettled_brake_does_not_consume_the_hint(monkeypatch):
    rig = held(monkeypatch, seconds=4, short=True)
    rt = rig.runtime
    rt._safety._brake = NS(done=lambda: False)
    poll(rig)
    assert not hints(rig)
    rt._safety._brake = None
    poll(rig)
    assert len(hints(rig)) == 1


def test_reentrant_listener_sees_ready_snapshot_and_cannot_duplicate_hint(monkeypatch):
    rig = held(monkeypatch, seconds=4, short=True)
    rt = rig.runtime
    original = rt.hass.bus.async_fire

    def fire(name, data):
        original(name, data)
        if name == READY and len(hints(rig)) == 1:
            assert rt.diagnostic_snapshot["attributes"]["recovery_ready"] is True
            rt.publish()

    rt.hass.bus.async_fire = fire
    poll(rig)
    assert len(hints(rig)) == 1


def test_contact_dropout_and_failed_reset_do_not_rearm(monkeypatch):
    rig = held(monkeypatch, short=True)
    rt = rig.runtime
    assert len(hints(rig)) == 1
    generation = rt.controller.fault_generation
    rig.robot.door_broken = True
    rt.publish()
    assert not rt.diagnostic_snapshot["attributes"]["recovery_ready"]
    with pytest.raises(GarageControlError):
        rt.reset(recover=True)
    rig.robot.door_broken = False
    rt.publish()
    assert rt.diagnostic_snapshot["attributes"]["recovery_ready"]
    assert rt.controller.fault_generation == generation and len(hints(rig)) == 1


def test_updated_fault_time_does_not_replace_incident_identity(monkeypatch):
    rig = held(monkeypatch, short=True)
    rt, ctl = rig.runtime, rig.runtime.controller
    stamp, generation = ctl.fault_utc, ctl.fault_generation
    ctl.hold_at_door("return_context_lost")
    assert ctl.fault_utc > stamp and ctl.fault_generation == generation
    charging_polls(rig, 4)
    assert not rt.diagnostic_snapshot["attributes"]["recovery_ready"]
    poll(rig)
    assert rt.diagnostic_snapshot["attributes"]["recovery_ready"]
    assert len(hints(rig)) == 1


def test_only_successful_reset_rearms_the_next_static_hold(monkeypatch):
    rig = held(monkeypatch, short=True)
    rt, ctl = rig.runtime, rig.runtime.controller
    rt.reset()
    assert len(hints(rig)) == 1
    rt.reset(recover=True)
    assert not ctl.held_at_door and not rt.diagnostic_snapshot["attributes"]["recovery_ready"]
    ctl.hold_at_door(FAULT)
    rt.notify(FAULT)
    charging_polls(rig, 5)
    assert len(hints(rig)) == 2
    assert hints(rig)[1]["fault_generation"] > hints(rig)[0]["fault_generation"]
    assert [data["active"] for _, data in issue_events(rig)] == [True, False, True]
    assert not rig.robot.events and not rig.calls


@pytest.mark.parametrize("case", ["closed", "setup", "ordinary_block"])
def test_no_recovery_hint_from_an_ineligible_runtime(monkeypatch, case):
    if case == "ordinary_block":
        rig = short_exit(monkeypatch)
        rig.issues = []
        rig.runtime.hass.bus.async_fire = lambda name, data: rig.issues.append((name, data))
        rig.runtime._safety.issue = "unmanaged_task"
    else:
        rig = held(monkeypatch, seconds=4, short=True)
        poll_owner = rig.runtime.coordinator
        if case == "closed":
            rig.runtime._closed = True
        else:
            poll_owner.garage_setup_error = "garage_reload_blocked"
    poll(rig)
    assert not hints(rig)
