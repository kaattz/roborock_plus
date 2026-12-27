"""Initial return pause uses a bounded handshake; the push alone never opens a door."""

import asyncio
from datetime import UTC, datetime

import pytest

from test_garage_observation_revocation import push, wire_live_status
from test_garage_post_pause_map import GarageControlError, setup
from _garage_pkg.garage_runtime import EVENT_GARAGE_ISSUE


async def request_return(rig, manual):
    if manual:
        await rig.runtime.async_send('app_charge', lambda: rig.robot.send('app_charge'))
    else:
        await rig.runtime._handle_return()


@pytest.mark.parametrize('manual', [False, True], ids=['automatic', 'manual'])
@pytest.mark.parametrize(('ack_delay', 'first_paused', 'success'), [
    (0, 9.85, True),  # 15:06:22.807 -> 15:06:32.661, without a DPS push
    (12, 16, False),  # a slow acknowledgment does not create a new 15 s window
    (16, 0, False),   # even a paused first sample cannot authorize an expired command
    (0, None, False),
])
def test_pause_deadline_starts_at_dispatch(monkeypatch, manual, ack_delay, first_paused, success):
    rig = setup(monkeypatch)
    runtime, robot = rig.runtime, rig.robot
    c = runtime.controller
    origin = robot.now
    c.clock = lambda: robot.now - origin
    c.sleep = robot.advance
    c.PAUSE_CONFIRM_POLL_SECONDS = 0  # each scripted status query advances the clock
    send = runtime.coordinator.properties_api.command.send
    read_status = runtime.coordinator.async_read_garage_status
    alerts = []

    def capture_alert(event_type, data):
        if event_type == EVENT_GARAGE_ISSUE and data['active']:
            alerts.append(data['reason'])

    runtime.hass.bus.async_fire = capture_alert

    async def delayed_ack(name, params=None):
        if name == 'app_pause':
            robot.now += ack_delay
        return await send(name, params)

    async def delayed_report():
        # The fixture's RPC publishes a fresh sample one second later.
        if not rig.calls:
            elapsed_at_reply = robot.now + 1 - origin
            robot.state = 'paused' if first_paused is not None and elapsed_at_reply >= first_paused else 'returning_home'
        return await read_status()

    runtime.coordinator.properties_api.command.send = delayed_ack
    runtime.coordinator.async_read_garage_status = delayed_report
    if manual and not success:
        with pytest.raises(GarageControlError, match='pause_not_observed'):
            asyncio.run(request_return(rig, manual))
    else:
        asyncio.run(request_return(rig, manual))
    if success:
        assert len(rig.calls) == 1
        assert robot.events == ['robot:app_pause', 'open_cover', 'robot:app_charge' if manual else 'robot:app_resume']
        assert not c.held_at_door
        assert not alerts
        assert c.return_pause_timing['push_at'] is None
    else:
        assert c.held_at_door and c.last_error == 'pause_not_observed'
        assert 'pause_not_observed' in alerts
        assert robot.events == ['robot:app_pause'] and not rig.calls
        if first_paused is None:
            assert robot.now - origin == pytest.approx(15)
        # A later observation cannot resume the expired attempt.
        status, _ = wire_live_status(rig)
        push(status, 'paused')
        assert c.held_at_door
        assert robot.events == ['robot:app_pause'] and not rig.calls


@pytest.mark.parametrize('stall', ['ack', 'query'])
def test_return_deadline_bounds_hung_io(monkeypatch, stall):
    rig = setup(monkeypatch)
    runtime = rig.runtime
    runtime.controller.RETURN_PAUSE_TIMEOUT_SECONDS = 0.03
    runtime.controller.clock = lambda: asyncio.get_running_loop().time()
    cancelled = []

    async def hang(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(stall)

    if stall == 'ack':
        runtime.coordinator.properties_api.command.send = hang
    else:
        runtime.coordinator.async_read_garage_status = hang

    async def scenario():
        async with asyncio.timeout(1):
            await runtime._handle_return()

    asyncio.run(scenario())
    assert cancelled == [stall]
    assert runtime.controller.held_at_door
    assert not rig.robot.opened and not rig.calls


@pytest.mark.parametrize('overlap', [False, True], ids=['between_queries', 'during_query'])
def test_first_device_push_wakes_next_query_and_does_not_authorize(monkeypatch, overlap):
    rig = setup(monkeypatch)
    runtime, robot = rig.runtime, rig.robot
    c = runtime.controller
    c.PAUSE_CONFIRM_POLL_SECONDS = 30
    c.clock = lambda: robot.now
    c.sleep = robot.advance
    status, _ = wire_live_status(rig)
    first = asyncio.Event()
    finish_first = asyncio.Event()
    rechecking = asyncio.Event()
    allow_reply = asyncio.Event()
    read_status = runtime.coordinator.async_read_garage_status

    async def direct_status():
        if not first.is_set():
            started = robot.now
            first.set()
            if overlap:
                await finish_first.wait()
            robot.state = 'paused' if overlap else 'returning_home'
            sample = await read_status()
            sample['request_started_at'] = datetime.fromtimestamp(started, UTC)
            return sample
        rechecking.set()
        await allow_reply.wait()
        robot.state = 'paused'
        return await read_status()

    runtime.coordinator.async_read_garage_status = direct_status

    async def scenario():
        async with asyncio.timeout(1):
            task = asyncio.create_task(request_return(rig, False))
            try:
                await first.wait()
                robot.now += 0.25
                push(status, 'paused')
                finish_first.set()
                await rechecking.wait()
                assert robot.events == ['robot:app_pause'] and not rig.calls
                allow_reply.set()
                await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']


@pytest.mark.parametrize(('request_offset', 'reads_needed'), [
    (0.25, 1),  # lock wait / SDK retry: accepted query was sent after the push
    (0, 2),     # same timestamp cannot establish which happened first
    (-0.25, 2),
])
def test_pause_push_compared_with_accepted_status_request_start(monkeypatch, request_offset, reads_needed):
    rig = setup(monkeypatch)
    runtime, robot = rig.runtime, rig.robot
    origin = robot.now
    runtime.controller.clock = lambda: robot.now - origin
    runtime.controller.sleep = robot.advance
    status, _ = wire_live_status(rig)
    read_status = runtime.coordinator.async_read_garage_status
    requests = []

    async def direct_status():
        if not rig.calls and not requests:
            # The controller entered _read_return_status() before the push.
            # The coordinator reports the start of the RPC whose reply it accepted.
            robot.now += 12.5
            push(status, 'paused')
            started = robot.now + request_offset
        else:
            started = robot.now
        sample = await read_status()
        sample['request_started_at'] = datetime.fromtimestamp(started, UTC)
        if not rig.calls:
            requests.append(started)
        return sample

    runtime.coordinator.async_read_garage_status = direct_status
    asyncio.run(request_return(rig, False))
    assert len(requests) == reads_needed
    assert len(rig.calls) == 1
    assert robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']


def test_pause_records_command_ack_first_device_push_and_first_confirming_query(monkeypatch):
    rig = setup(monkeypatch)
    runtime, robot = rig.runtime, rig.robot
    status, _ = wire_live_status(rig)
    send = runtime.coordinator.properties_api.command.send
    query = runtime.coordinator.async_read_garage_status
    expected = {}

    async def device_send(name, params=None):
        if name == 'app_pause':
            expected['sent_at'] = robot.now
            robot.now += 0.5
            push(status, 'paused')
            expected['push_at'] = robot.now
            robot.now += 0.5
            expected['ack_at'] = robot.now
        return await send(name, params)

    async def status_reply():
        push(status, 'paused')
        result = await query()
        expected.setdefault('confirmed_at', robot.now)
        return result

    runtime.coordinator.properties_api.command.send = device_send
    runtime.coordinator.async_read_garage_status = status_reply
    asyncio.run(request_return(rig, False))
    assert robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']
    assert runtime.controller.return_pause_timing == expected


def test_initial_read_uses_remaining_return_window(monkeypatch):
    rig = setup(monkeypatch)
    controller = rig.runtime.controller
    controller.PAUSE_CONFIRM_TIMEOUT_SECONDS = 0.01
    controller.RETURN_PAUSE_TIMEOUT_SECONDS = 1
    controller.clock = lambda: asyncio.get_running_loop().time()
    original = rig.runtime.coordinator.async_read_garage_status

    async def status():
        if not rig.calls:
            await asyncio.sleep(0.04)
        return await original()

    rig.runtime.coordinator.async_read_garage_status = status
    asyncio.run(request_return(rig, False))
    assert rig.robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']
