"""Emergency pause observations stay independent of the passage owner."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from test_garage_unmanaged import installed, poll


@pytest.mark.parametrize("case", ["confirmed", "revoked", "expired", "stale", "wrong_floor", "old"])
def test_final_brake_read_is_checked_before_sleep(case):
    async def run():
        rt, c, _, _ = installed()
        ctl = rt.controller
        c.sample("returning_home", docked=False, outside=True)
        ctl.refresh()
        ctl.PAUSE_CONFIRM_MAX_READS = 1
        ctl.clock = lambda: c.now
        ctl.sleep = AsyncMock()
        pause = AsyncMock()
        before = c.garage_status_sample["sampled_at"]

        async def read():
            # The coordinator may publish without a controller callback.
            c.sample("paused", docked=False, outside=True,
                     now=c.now + ctl.PAUSE_CONFIRM_TIMEOUT_SECONDS if case == "expired" else None)
            if case == "revoked":
                ctl.cancel_return()
            elif case == "stale":
                c.last_update_success = False
            elif case == "wrong_floor":
                c.properties_api.status.current_map = 1
            elif case == "old":
                c.garage_status_sample["request_started_at"] = before - timedelta(seconds=1)

        ctl.read_protection_status = AsyncMock(side_effect=read)
        result = await ctl.brake_robot(pause, ctl._command_epoch)
        assert result is (case == "confirmed")
        assert pause.await_count == ctl.read_protection_status.await_count == 1
        assert not ctl.sleep.await_count
        assert not ctl._pause_owned

    asyncio.run(run())


def test_unverified_paused_sample_waits_between_polls():
    async def run():
        rt, c, _, _ = installed()
        ctl = rt.controller
        c.sample("returning_home", docked=False, outside=True)
        ctl.refresh()
        ctl.PAUSE_CONFIRM_MAX_READS = 2
        calls = []

        async def sleep(delay):
            calls.append(delay)

        async def read():
            calls.append("read")
            c.sample("paused", docked=False, outside=True)
            if len(calls) == 1:
                c.garage_status_sample["request_started_at"] -= timedelta(seconds=2)
            ctl.refresh()

        ctl.sleep = sleep
        ctl.read_protection_status = read
        assert await ctl.brake_robot(AsyncMock(), ctl._command_epoch)
        assert calls == ["read", 0.2, "read"]

    asyncio.run(run())


@pytest.mark.parametrize("service", ["open_cover", "close_cover", "toggle", "stop_cover", "set_cover_position"])
def test_external_cover_does_not_cancel_locked_brake(service):
    async def run():
        rt, c, services, _ = installed()
        ctl = rt.controller
        started, finish = asyncio.Event(), asyncio.Event()

        async def read():
            started.set()
            await finish.wait()
            c.sample("paused", docked=False, outside=True)

        c.properties_api.command.send = AsyncMock()
        ctl.read_protection_status = read
        async with rt._passage_lock:
            poll(rt, "returning_home")
            await asyncio.wait_for(started.wait(), 1)
            epoch = ctl._command_epoch
            assert rt._safety.busy and ctl.held_at_door and rt._passage_lock.locked()
            rt._service_event(NS(
                context=NS(id="external"),
                data={"domain": "cover", "service": service, "service_data": {"entity_id": "cover.door"}},
            ))
            finish.set()
            await asyncio.wait_for(rt._safety._brake, 1)
            assert ctl._command_epoch == epoch
            assert ctl.last_error == "protective_pause_confirmed"
            assert ctl.held_at_door and not ctl._pause_owned
            assert c.properties_api.command.send.await_count == 1 and not services.calls

    asyncio.run(run())


def test_external_open_still_revokes_normal_passage():
    async def run():
        rt, _, _, _ = installed()
        epoch = rt.controller._command_epoch
        async with rt._passage_lock:
            rt._service_event(NS(context=NS(id="external"), data={
                "domain": "cover", "service": "open_cover", "service_data": {"entity_id": "cover.door"},
            }))
        assert rt.controller._command_epoch == epoch + 1

    asyncio.run(run())
