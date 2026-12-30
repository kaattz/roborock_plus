"""Automatic return can reach a dock state before a returning poll is seen."""

import asyncio
from datetime import timedelta

import pytest

from test_garage_charge_command import build
from test_garage_resume_recheck import TRIP
from _garage_pkg.garage_door import DOCK_SERVICE_STATES


async def arrive(state, route="refresh", fault=None):
    runtime, rig = build(state="returning_home", opened=True, trusted_passage=True)
    ctl, c = runtime.controller, runtime.coordinator
    c.garage_runtime = runtime
    runtime._sequence_task = asyncio.current_task()
    runtime._safety.enabled = True
    ctl.task_in_progress = True
    refresh, read = c.async_refresh, c.async_read_garage_status
    polls = []

    async def send(command, params=None):
        reply = await rig.send(command, params)
        if command == "app_resume":
            ctl._window.first_end = rig.now
            if route == "lost":
                raise TimeoutError
        return reply

    async def publish():
        # Like a real coordinator, notify the synchronous door watcher before
        # returning the RPC result to _finish_return / _recheck_resume.
        if fault in ("cleaning", "idle", "bad_flag"):
            rig.state = "charging" if fault == "bad_flag" else fault
            await refresh()
            c.garage_status_sample.update(map_flag=0, in_returning=int(fault == "bad_flag"))
            runtime.observe_status()
        rig.state = state
        await refresh()
        sample = c.garage_status_sample
        sample["map_flag"] = 0
        if fault == "stale":
            sample["request_started_at"] -= timedelta(seconds=2)
        elif fault == "expired":
            rig.now += 4
        elif fault == "floor":
            sample["map_flag"] = 1
        elif fault == "live_floor":
            c.properties_api.status.current_map = 1
        elif fault == "flag":
            sample["in_returning"] = 1
        elif fault == "missing":
            sample["in_returning"] = None
        elif fault == "door":
            rig.opened = False
            ctl.refresh()
            rig.opened = True
        elif fault == "cancel":
            ctl.cancel_return()
        elif fault == "swapped":
            ctl._return_dispatch = tuple(list(ctl._return_dispatch))
        elif fault == "binding":
            runtime.entry.options = {'garage_bindings': {}}
        runtime.observe_status()
        runtime.observe_live_status(state, c.properties_api.status.current_map)
        return sample

    async def update():
        if rig.events != TRIP:
            return await refresh()
        if route == "flag":
            c.last_update_success = False
        elif route == "refresh":
            await publish()
        else:
            await refresh()  # First refresh still says paused.

    async def query():
        if rig.events != TRIP:
            return await read()
        polls.append(state)
        return await publish()

    c.properties_api.command.send = send
    c.async_refresh = update
    c.async_read_garage_status = query
    assert await runtime._handle_return()
    if ctl._protecting_return is not None:
        await ctl._protecting_return
    assert rig.events[:3] == TRIP
    assert rig.events[3:] in ([], ["robot:app_pause"])
    assert ctl.task_in_progress and not ctl._pause_owned
    return ctl, polls, rig.events


@pytest.mark.parametrize("route", ["refresh", "lost", "paused", "flag"])
@pytest.mark.parametrize("state", ["charging", "charging_complete", *sorted(DOCK_SERVICE_STATES)])
def test_post_resume_arrival_ends_only_this_passage(state, route):
    ctl, polls, events = asyncio.run(arrive(state, route))
    assert ctl.last_error is None and not ctl.held_at_door
    assert ctl.return_completed and ctl._return_dispatch is None and ctl._return_seen_at is None
    assert ctl._window.first_end is None
    assert events == TRIP
    assert polls == ([] if route == "refresh" else [state])
    if state in DOCK_SERVICE_STATES:
        assert not ctl.robot_docked()


@pytest.mark.parametrize("route", ["refresh", "lost"])
@pytest.mark.parametrize("state", ["charging", "washing_the_mop"])
@pytest.mark.parametrize("fault", [
    "stale", "expired", "floor", "live_floor", "flag", "missing", "door", "cancel", "binding", "swapped",
    "cleaning", "idle", "bad_flag",
])
def test_invalid_arrival_never_completes_passage(fault, state, route):
    ctl, _, _ = asyncio.run(arrive(state, route, fault))
    assert ctl.held_at_door and ctl.last_error
    assert not ctl.return_completed


@pytest.mark.parametrize("state", ["idle", "cleaning", "going_to_target"])
@pytest.mark.parametrize("route", ["refresh", "lost"])
def test_unexpected_movement_cannot_claim_arrival(state, route):
    ctl, _, _ = asyncio.run(arrive(state, route))
    assert ctl.held_at_door and ctl.last_error
    assert not ctl.return_completed
