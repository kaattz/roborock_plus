"""T44: explicit, motionless recovery after a garage fault."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from test_fixed_dock_status import charging_polls, poll
from test_garage_short_exit import short_exit
from _garage_pkg.garage_door import GarageControlError


FAULT = "pause_not_confirmed"


def issue_events(rig):
    """Readiness is informational and must not replace the T44 fault lifecycle."""
    return [(name, data) for name, data in rig.issues if name == "roborock_plus_garage_issue"]


def held(monkeypatch, *, opened=False, short=False, seconds=5):
    rig = short_exit(monkeypatch, opened=opened)
    rt = rig.runtime
    ctl, c = rt.controller, rt.coordinator
    if not short:
        c._device.product.model = "roborock.vacuum.other"
    assert rt._uses_short_exit is short
    for binding in (rt.binding, ctl.binding, rt.entry.options["garage_bindings"]["robot"]):
        binding["dock_settle_seconds"] = 5
    rig.issues = []
    rt.hass.bus.async_fire = lambda name, data: rig.issues.append((name, data))
    ctl.hold_at_door(FAULT)
    ctl.close_interrupted = True
    rt._safety.issue = FAULT
    rt._safety._attempted = rt._safety._dock_retry = True
    rt.notify(FAULT)
    charging_polls(rig, seconds)
    assert not rig.robot.events and not rig.calls
    return rig


def reject(rig):
    rt = rig.runtime
    ctl = rt.controller
    before = (ctl.fault_utc, ctl.last_error, ctl._command_epoch, rt._last_issue, rt._safety.issue)
    with pytest.raises(GarageControlError) as failure:
        rt.reset(recover=True)
    assert failure.value.reason
    assert ctl.held_at_door and ctl.close_interrupted
    assert (ctl.fault_utc, ctl.last_error, ctl._command_epoch, rt._last_issue, rt._safety.issue) == before
    assert rt._safety._attempted and rt._safety._dock_retry
    assert len(issue_events(rig)) == 1 and issue_events(rig)[0][1]["active"]
    assert not rig.robot.events and not rig.calls


def recover(rig):
    rt = rig.runtime
    ctl = rt.controller
    try:
        rt.reset(recover=True)
    except GarageControlError as err:
        raise AssertionError((err.reason, ctl.last_error, rig.robot.events)) from err
    assert not ctl.held_at_door and not ctl.close_interrupted
    assert ctl.phase == "idle" and ctl.last_error is None
    assert not rt._safety._attempted and not rt._safety._dock_retry
    assert rt._safety.issue is rt._last_issue is None
    assert [(name, data["active"], data["reason"]) for name, data in issue_events(rig)] == [
        ("roborock_plus_garage_issue", True, FAULT),
        ("roborock_plus_garage_issue", False, None),
    ]
    assert not rig.robot.events and not rig.calls


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("state", ["charging", "charging_complete"])
def test_reset_requires_one_stationary_endpoint(monkeypatch, opened, state):
    rig = held(monkeypatch, opened=opened)
    rig.runtime.coordinator.properties_api.status.state = state
    poll(rig, state=state)
    recover(rig)


def test_reset_requires_post_fault_settle(monkeypatch):
    rig = held(monkeypatch, seconds=4)
    rt = rig.runtime
    assert rt._dock_polls.first_end < rt.controller.fault_utc
    reject(rig)
    poll(rig)
    recover(rig)


def test_new_dock_window_must_also_settle(monkeypatch):
    rig = held(monkeypatch)
    c = rig.runtime.coordinator
    poll(rig, in_cleaning=1)
    poll(rig, in_cleaning=0)
    stamp = c.garage_status_sample["sampled_at"]
    c.garage_dock_reference = replace(c.garage_dock_reference, requested_at=stamp, completed_at=stamp)
    charging_polls(rig, 4)
    reject(rig)
    poll(rig)
    recover(rig)


def test_observation_reset_cannot_recover(monkeypatch):
    rig = held(monkeypatch)
    rig.runtime.reset()
    assert rig.runtime.controller.held_at_door and rig.runtime.controller.last_error == FAULT
    assert len(issue_events(rig)) == 1 and rig.runtime._safety.issue == FAULT
    assert not rig.robot.events and not rig.calls


def test_short_exit_accepts_only_saved_sweep(monkeypatch):
    rig = held(monkeypatch, short=True)
    c = rig.runtime.coordinator
    c.garage_dock_reference = c.garage_position_sample = None
    rig.trait.raw_api_response = None
    recover(rig)


def test_short_exit_rejects_invalid_sweep(monkeypatch):
    rig = held(monkeypatch, short=True)
    rig.record["revision"] = "changed"
    reject(rig)


def test_reset_revokes_old_epoch(monkeypatch):
    rig = held(monkeypatch)
    rt = rig.runtime
    ctl = rt.controller
    epoch = ctl._command_epoch
    ctl._pause_owned = True
    ctl._pause_epoch = epoch

    async def old_request():
        await asyncio.sleep(0)
        rt._require_command_epoch(epoch)
        rig.robot.events.append("stale request admitted")

    async def run():
        pending = asyncio.create_task(old_request())
        await asyncio.sleep(0)
        recover(rig)
        with pytest.raises(GarageControlError):
            await pending
        assert ctl._command_epoch != epoch and not ctl._pause_owned
        assert not rig.robot.events

    asyncio.run(run())


@pytest.mark.parametrize("case", [
    "lock", "sequence", "manual", "protecting_return", "protecting_dock", "closing",
    "task", "cleaning_flag", "returning_flag", "sdk_flag", "sdk_state", "service",
    "floor", "sample_floor", "stale", "missing_frame", "failed_poll", "revision",
    "conflict", "travel", "moving", "restored", "missing_open", "missing_close", "same_contact",
])
def test_reset_rejects_unsafe(monkeypatch, case):
    rig = held(monkeypatch)
    rt = rig.runtime
    ctl, c = rt.controller, rt.coordinator
    if case == "lock":
        asyncio.run(rt._passage_lock.acquire())
    elif case == "sequence":
        rt._sequence_task = NS(done=lambda: False)
    elif case == "manual":
        rt._manual_return_pending = True
    elif case == "protecting_return":
        ctl._protecting_return = NS(done=lambda: False)
    elif case == "protecting_dock":
        rt._safety._brake = NS(done=lambda: False)
    elif case == "closing":
        ctl._closing = True
    elif case == "task":
        ctl.task_in_progress = True
    elif case == "cleaning_flag":
        poll(rig, in_cleaning=1)
    elif case == "returning_flag":
        poll(rig, in_returning=1)
    elif case == "sdk_flag":
        c.properties_api.status.in_cleaning = 1
    elif case == "sdk_state":
        c.properties_api.status.state = "cleaning"
    elif case == "service":
        c.properties_api.status.state = "washing_the_mop"
        poll(rig, state="washing_the_mop")
    elif case == "floor":
        c.properties_api.status.current_map = 1
        poll(rig, map_flag=1)
    elif case == "sample_floor":
        c.garage_status_sample["map_flag"] = 1
    elif case == "stale":
        rig.robot.now += 180
    elif case == "missing_frame":
        c.garage_dock_reference = None
    elif case == "failed_poll":
        c.last_update_success = False
    elif case == "revision":
        rig.record["revision"] = "changed"
    elif case == "same_contact":
        ctl.binding["open_contact"] = ctl.binding["close_contact"]
    else:
        changes = {
            "conflict": {"open_contact": "off"},
            "travel": {"close_contact": "on"},
            "moving": {"moving": True},
            "restored": {"restored": True},
            "missing_open": {"open_contact": None},
            "missing_close": {"close_contact": None},
        }[case]
        observed = ctl.door_observation
        ctl.door_observation = lambda: {**observed(), **changes}
    reject(rig)


@pytest.mark.parametrize("gap", ["push", "failed_poll", "wrong_sample_floor"])
def test_reset_does_not_bridge_an_interruption(monkeypatch, gap):
    rig = held(monkeypatch, short=True)
    rt = rig.runtime
    if gap == "push":
        rt.observe_live_status("cleaning", 0, from_push=True)
    elif gap == "failed_poll":
        rt.observe_status_failure()
    else:
        poll(rig, map_flag=1)
    poll(rig, map_flag=0)
    reject(rig)
    charging_polls(rig, 5)
    recover(rig)


def test_failed_sequence_retires_at_dock_without_unlocking(monkeypatch):
    rig = held(monkeypatch)
    rt, ctl = rig.runtime, rig.runtime.controller

    async def run():
        ctl.task_in_progress = True
        async def already_started(*args):
            return True
        rt._await_clean_started = already_started
        rt._sequence_task = asyncio.create_task(rt._finish_sequence(clean_epoch=ctl._command_epoch))
        assert await asyncio.wait_for(rt._sequence_task, 1) is False
        assert ctl.held_at_door and not ctl.task_in_progress
        recover(rig)
    asyncio.run(run())
