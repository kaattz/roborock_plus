"""2026-12-31 incident edges, with local RPC/status doubles and a virtual clock."""

import asyncio

import pytest

from test_fixed_dock_status import charging_polls
from test_garage_charge_command import build
from test_garage_entities import coordinator, entities  # noqa: F401
from test_garage_explicit_reset import held
from test_garage_recovery_events import hints
from test_garage_short_exit import observe, short_exit
from _garage_pkg.garage_door import GarageControlError


def replay(monkeypatch):
    rig = short_exit(monkeypatch, opened=False, stable=False)
    rt = rig.runtime
    for binding in (rt.binding, rt.controller.binding, rt.entry.options["garage_bindings"]["robot"]):
        binding["dock_settle_seconds"] = 10
    rt._safety.enabled = True
    rt.coordinator.garage_runtime = rt
    rig.issues = []
    rt.hass.bus.async_fire = lambda name, data: rig.issues.append((name, data))
    # Local seconds relative to 09:50:00 or 13:30:00. Keep the rig's monotonic clock.
    origin = rig.robot.now + 15

    def sample(at, state, *, error=None):
        delta = origin + at - rig.robot.now
        assert delta >= 0
        rt.coordinator.properties_api.status.error_code = error
        observe(rig, state, seconds=delta, in_cleaning=int(state == "cleaning"),
                in_returning=int(state in ("returning_home", "docking")))

    rig.sample = sample
    return rig


def between_contacts(rig):
    """The cover reports open before the physical open contact changes."""
    rt = rig.runtime
    rig.robot.opened = True
    rt.controller.door_observation = lambda: dict(rt.door_observation(), open_contact="on")
    rt.publish()
    assert not rt.controller.open_confirmed() and not rt.controller.closed_confirmed()


def test_morning_interrupted_manual_return(monkeypatch):
    rig = replay(monkeypatch)
    rt, robot = rig.runtime, rig.robot
    ctl = rt.controller

    async def run():
        # 09:49:46 stuck-stop. This earlier unmanaged task is not a physical hold.
        await rt.async_send("app_stop", lambda: robot.send("app_stop"))
        rig.sample(-13.232, "cleaning")
        assert rt.safety_issue == "unmanaged_task" and ctl.initial_reason is None
        rig.sample(-10.562, "idle")
        between_contacts(rig)
        rig.sample(37.234, "returning_home")
        assert ctl.held_at_door and ctl.initial_reason == "unmanaged_return"
        generation = ctl.fault_generation

        async def paused():
            rig.sample(38.223, "paused")

        ctl.read_protection_status = paused
        await rt._safety._brake
        confirmed = ("unmanaged_return", "protective_pause_confirmed")
        assert ctl.reason_history == confirmed
        assert robot.events == ["robot:app_stop", "robot:app_pause"]
        # +7.095 seconds. A full-open contact alone never resumes the machine.
        ctl.door_observation = rt.door_observation
        rig.sample(44.329, "paused")
        assert ctl.held_at_door and ctl.open_confirmed() and not hints(rig)
        rig.sample(63.249, "paused")
        reads = iter((63.379, 63.686))

        async def still_paused():
            rig.sample(next(reads), "paused")
            return rt.coordinator.garage_status_sample

        rt.coordinator.async_read_garage_status = still_paused
        await rt.async_send("app_charge", lambda: robot.send("app_charge"))
        assert ctl.phase == "resuming_return"
        assert ctl.reason_history == confirmed and ctl.initial_reason == "unmanaged_return"
        assert robot.events[2:] == ["robot:app_pause", "open_cover", "robot:app_charge"]
        # The wheel fault triggers a user-side stop before a safe return completes.
        rig.sample(64.058681, "paused", error="wheels_suspended")
        await rt.async_send("app_stop", lambda: robot.send("app_stop"))
        await rt._sequence_task
        rig.sample(65.048, "error", error="wheels_suspended")
        attrs = rt.diagnostic_snapshot["attributes"]
        assert attrs["initial_reason"] == "unmanaged_return" and ctl.fault_generation == generation
        assert attrs["reason"] == "return_context_lost"
        assert tuple(attrs["reason_history"]) == (*confirmed, "return_context_lost")
        assert ctl.held_at_door and not attrs["recovery_ready"] and not hints(rig)
        assert robot.events[5:] == ["robot:app_stop"]

    asyncio.run(run())


def test_afternoon_fast_docking(monkeypatch):
    rig = replay(monkeypatch)
    rt, robot = rig.runtime, rig.robot
    ctl = rt.controller

    async def run():
        rig.sample(35.697, "charger_disconnected", error="robot_trapped")
        between_contacts(rig)
        rig.sample(47.915967, "charger_disconnected")
        rig.sample(49.917, "charging")
        rig.sample(51.069, "docking")
        assert ctl.held_at_door and ctl.last_error == "unmanaged_return"
        reads = iter((52.720, 54.136, 55.136, 56.083277))

        async def charging():
            # First charging sample 1.651 s after docking, never paused.
            rig.sample(next(reads), "charging")

        ctl.read_protection_status = charging
        await rt._safety._brake
        assert rig.samples[-4:] == ["charging"] * 4
        assert ctl.reason_history == ("unmanaged_return", "pause_not_confirmed")
        assert rt.safety_issue == "pause_not_confirmed"
        assert not hints(rig)
        rig.sample(57.248, "charging")
        # The closed contact changes before the cover's own endpoint echo.
        ctl.door_observation = lambda: dict(rt.door_observation(), open_contact="on", close_contact="off")
        rig.sample(58.248, "charging")
        with pytest.raises(GarageControlError):
            rt.reset(recover=True)
        # Interpolate 1 Hz charging polls between measured edges.
        charging_polls(rig, 3)
        robot.opened = False
        ctl.door_observation = rt.door_observation
        rig.sample(62.227, "charging")
        with pytest.raises(GarageControlError):
            rt.reset(recover=True)
        charging_polls(rig, 3)
        assert not rt.diagnostic_snapshot["attributes"]["recovery_ready"] and not hints(rig)
        rig.sample(66.227, "charging")
        assert rt.diagnostic_snapshot["attributes"]["recovery_ready"] and len(hints(rig)) == 1
        charging_polls(rig, 100)
        hint, = hints(rig)
        assert hint["initial_reason"] == "unmanaged_return"
        assert hint["reason"] == "pause_not_confirmed" and hint["door_state"] == "closed"
        # HA native test_garage_lock_checkpoints[initial] starts at this state.
        attrs = rt.diagnostic_snapshot["attributes"]
        assert attrs["phase"] == "held_at_door" and attrs["recovery_ready"]
        assert attrs["recovery_required"] and attrs["recovery_blocker"] is None
        assert attrs["initial_reason"] == hint["initial_reason"] and attrs["reason"] == hint["reason"]
        rt.reset(recover=True)
        attrs = rt.diagnostic_snapshot["attributes"]
        assert attrs["phase"] == "idle" and not attrs["recovery_required"]
        assert attrs["initial_reason"] is None and not attrs["reason_history"]
        assert not ctl.reason_history and ctl.initial_reason is None
        assert robot.events == ["robot:app_pause"] and not rig.calls

    asyncio.run(run())


def test_reason_history_is_bounded_and_isolated(entities, monkeypatch):
    rt = held(monkeypatch).runtime
    ctl = rt.controller
    original = ctl.initial_reason
    first = rt.diagnostic_snapshot["attributes"]
    reasons = ("unmanaged_return", "protective_pause_confirmed", "return_context_lost",
               "pause_not_confirmed", "return_context_lost")
    for reason in reasons:
        ctl.hold_at_door(reason)
        ctl.hold_at_door(reason)
    rt.publish()
    assert ctl.reason_history == reasons and ctl.initial_reason == original == "pause_not_confirmed"
    assert tuple(first["reason_history"]) == (original,)
    coord = coordinator(runtime=rt)
    phase = entities.GaragePhaseSensor(coord)
    attrs = phase.extra_state_attributes
    assert attrs["initial_reason"] == original and tuple(attrs["reason_history"]) == reasons
    assert isinstance(attrs["reason_history"], list)
    attrs["reason_history"].clear()
    assert tuple(phase.extra_state_attributes["reason_history"]) == ctl.reason_history == reasons
    for binary in entities.build_garage_binary_entities([coord]):
        assert {"initial_reason", "reason_history"}.isdisjoint(binary.extra_state_attributes)


def test_safety_report_records_confirmed_pause(monkeypatch):
    rt = short_exit(monkeypatch).runtime
    ctl = rt.controller
    ctl.hold_at_door("unmanaged_return")
    rt._safety._report("protective_pause_confirmed")
    rt._safety._report("protective_pause_confirmed")
    assert ctl.initial_reason == "unmanaged_return"
    assert ctl.reason_history == ("unmanaged_return", "protective_pause_confirmed")


@pytest.mark.parametrize("failed", [True, False])
def test_manual_return_only_ends_the_cycle_after_safe_completion(failed):
    rt, robot = build(state="paused", opened=True, task_active=False)
    ctl = rt.controller
    ctl.hold_at_door("unmanaged_return")
    generation = ctl.fault_generation

    async def charge():
        await robot.send("app_charge")
        if failed:
            raise TimeoutError

    async def run():
        if failed:
            with pytest.raises(GarageControlError, match="return_command_failed"):
                await rt.async_send("app_charge", charge)
            assert ctl.held_at_door and ctl.fault_generation == generation
            assert ctl.reason_history == ("unmanaged_return", "return_command_failed")
            attrs = rt.diagnostic_snapshot["attributes"]
            assert attrs["initial_reason"] == "unmanaged_return"
            assert attrs["reason"] == "return_command_failed"
            return
        await rt.async_send("app_charge", charge)
        assert ctl.reason_history == ("unmanaged_return",)
        robot.docked, robot.state = True, "charging"
        await rt.coordinator.async_refresh()
        rt.observe_status()
        assert await asyncio.wait_for(rt._sequence_task, timeout=2)
        assert robot.events[-1] == "close_cover" and ctl.closed_confirmed()
        assert ctl.initial_reason is None and not ctl.reason_history
        ctl.hold_at_door("pause_not_confirmed")
        assert ctl.fault_generation > generation
        assert ctl.initial_reason == "pause_not_confirmed" and ctl.reason_history == ("pause_not_confirmed",)

    asyncio.run(run())
