"""A passage gets its own status reads on either side of a slow map reply."""

import asyncio

import pytest
from jinja2 import Template

from garage_automation_fixtures import load_garage_automation
from test_garage_post_pause_map import GarageControlError, setup
from _garage_pkg.garage_runtime import EVENT_GARAGE_ISSUE


@pytest.mark.parametrize(('failure', 'sample', 'reason'), [
    (TimeoutError, 'paused', None),
    (ConnectionError, 'paused', None),
    (TimeoutError, 'cached', 'return_status_unavailable'),
    (TimeoutError, 'changed_floor', 'return_map_changed'),
    (ConnectionError, 'idle', 'pause_not_observed'),
    (TimeoutError, 'late_paused', 'pause_not_observed'),
    (RuntimeError, 'rejected', 'return_command_failed'),
])
def test_automatic_pause_lost_reply_needs_a_new_paused_sample(monkeypatch, failure, sample, reason):
    rig = setup(monkeypatch)
    runtime, robot = rig.runtime, rig.robot
    coordinator = runtime.coordinator
    controller = runtime.controller
    send = coordinator.properties_api.command.send
    read = coordinator.async_read_garage_status
    reads = []
    controller.clock = lambda: robot.now
    controller.sleep = robot.advance
    controller.PAUSE_CONFIRM_POLL_SECONDS = 0

    async def command(name, params=None):
        if name != 'app_pause':
            return await send(name, params)
        if sample == 'rejected':
            robot.events.append('robot:app_pause')
            raise failure('command refused') from TimeoutError()
        await send(name, params)
        if sample == 'cached':
            await coordinator.async_refresh()
        if sample == 'late_paused':
            robot.now += 14  # The first read takes one second more.
        raise failure('reply lost')

    async def status():
        reads.append(len(rig.calls))
        if sample == 'cached':
            return coordinator.garage_status_sample
        if sample == 'changed_floor':
            coordinator.properties_api.status.current_map = 1
        if sample == 'idle':
            robot.state = 'idle'
        return await read()

    coordinator.properties_api.command.send = command
    coordinator.async_read_garage_status = status
    asyncio.run(runtime._handle_return())
    assert controller.return_pause_timing['ack_at'] is None
    if reason:
        expected_reads = {'rejected': 0, 'idle': 15}.get(sample, 1)
        assert reads == [0] * expected_reads
        assert robot.events == ['robot:app_pause'] and not rig.calls
        assert controller.held_at_door and controller.last_error == reason
        assert controller.return_pause_timing['confirmed_at'] is None
    else:
        assert reads[0] == 0 and len(rig.calls) == 1
        assert robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']
        assert not controller.held_at_door and controller.last_error is None
        assert controller.return_pause_timing['confirmed_at'] is not None


def test_manual_pause_lost_reply_does_not_enter_automatic_recovery(monkeypatch):
    rig = setup(monkeypatch)
    runtime, robot = rig.runtime, rig.robot

    async def command(name, params=None):
        await robot.send(name, params)
        raise TimeoutError('reply lost')

    runtime.coordinator.properties_api.command.send = command
    with pytest.raises(GarageControlError, match='return_command_failed'):
        asyncio.run(runtime.async_send('app_charge', lambda: robot.send('app_charge')))
    assert runtime.controller.held_at_door
    assert robot.events == ['robot:app_pause'] and not rig.calls


@pytest.mark.parametrize(('stage', 'fault', 'reason'), [
    ('initial', None, None),
    ('initial', 'changed_floor', 'return_map_changed'),
    ('after_open', None, None),
    ('after_open', 'changed_floor', 'return_map_changed'),
    ('after_open', 'moved', 'return_robot_moved'),
    ('after_open', 'lost_open', 'open_not_confirmed'),
    ('after_open', 'cached', 'return_status_unavailable'),
])
def test_automatic_return_revalidates_after_one_status_timeout(monkeypatch, stage, fault, reason):
    rig = setup(monkeypatch)
    runtime, robot = rig.runtime, rig.robot
    coordinator = runtime.coordinator
    read = coordinator.async_read_garage_status
    attempts = []

    async def status():
        if (stage == 'initial' and not rig.calls) or (stage == 'after_open' and 'open_cover' in robot.events):
            attempts.append(tuple(robot.events))
            if len(attempts) == 1:
                raise TimeoutError('status reply lost')
            if fault == 'changed_floor':
                coordinator.properties_api.status.current_map = 1
            if fault == 'moved':
                robot.state = 'returning_home'
            if fault == 'lost_open':
                robot.opened = False
            if fault == 'cached':
                return coordinator.garage_status_sample
        return await read()

    coordinator.async_read_garage_status = status
    asyncio.run(runtime._handle_return())
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert runtime.controller.held_at_door is bool(reason)
    assert runtime.controller.last_error == reason
    if reason:
        assert robot.events == (['robot:app_pause'] if stage == 'initial' else ['robot:app_pause', 'open_cover'])
    else:
        assert robot.events == ['robot:app_pause', 'open_cover', 'robot:app_resume']


@pytest.mark.parametrize('stage', ['initial', 'after_open'])
@pytest.mark.parametrize('late_result', ['timeout', 'success'])
def test_automatic_return_deadline_cannot_be_swallowed_by_status_rpc(monkeypatch, stage, late_result):
    rig = setup(monkeypatch)
    runtime, robot = rig.runtime, rig.robot
    controller = runtime.controller
    coordinator = runtime.coordinator
    read = coordinator.async_read_garage_status
    attempts = []
    cancellations = []
    if stage == 'initial':
        controller.RETURN_PAUSE_TIMEOUT_SECONDS = 0.05
    else:
        controller.PAUSE_CONFIRM_TIMEOUT_SECONDS = 0.05

    async def status():
        if (stage == 'initial' and not rig.calls) or (stage == 'after_open' and robot.opened):
            attempts.append(tuple(robot.events))
            if len(attempts) == 1:
                try:
                    await asyncio.sleep(0.5)
                except asyncio.CancelledError:
                    # A transport can translate cancellation into its own timeout
                    # or finish decoding a late but otherwise valid paused reply.
                    cancellations.append(stage)
                    if late_result == 'timeout':
                        raise TimeoutError('SDK timeout') from None
        return await read()

    async def run():
        controller.clock = asyncio.get_running_loop().time
        coordinator.async_read_garage_status = status
        await runtime._handle_return()

    asyncio.run(run())
    expected = ['robot:app_pause'] if stage == 'initial' else ['robot:app_pause', 'open_cover']
    assert cancellations == [stage]
    assert attempts == [tuple(expected)]
    assert robot.events == expected and controller.held_at_door
    assert controller.last_error == ('pause_not_observed' if stage == 'initial' else 'return_status_unavailable')


@pytest.mark.parametrize('manual', [False, True], ids=['automatic', 'manual'])
@pytest.mark.parametrize(('scenario', 'reason'), [
    ('safe', None),
    ('moved', 'return_robot_moved'),
    ('changed_floor', 'return_map_changed'),
    ('failed_before_map', 'return_status_unavailable'),
    ('failed_after_map', 'return_status_unavailable'),
    ('cached_after_map', 'return_status_unavailable'),
    ('failed_after_open', 'return_status_unavailable'),
])
def test_return_checks_pause_around_three_second_map(monkeypatch, manual, scenario, reason):
    rig = setup(monkeypatch)
    runtime, robot = rig.runtime, rig.robot
    coordinator = runtime.coordinator
    assert coordinator.update_interval.total_seconds() == 1
    events = robot.events
    alerts = []
    failures = []

    def capture_event(event_type, data):
        if event_type == EVENT_GARAGE_ISSUE and data['active']:
            alerts.append(data)

    runtime.hass.bus.async_fire = capture_event

    async def direct_status():
        events.append('status')
        map_returned = 'map returned' in events
        if ((scenario == 'failed_before_map' and not map_returned)
                or (scenario == 'failed_after_map' and map_returned)
                or (scenario == 'failed_after_open' and robot.opened)):
            failures.append(scenario)
            raise TimeoutError('no response to status request')
        if scenario == 'cached_after_map' and map_returned:
            assert coordinator.garage_status_sample['state'] == 'paused'
            return coordinator.garage_status_sample
        if map_returned and scenario == 'moved':
            robot.state = 'returning_home'
        if map_returned and scenario == 'changed_floor':
            coordinator.properties_api.status.current_map = 1
        await publish_sample()
        coordinator.garage_status_sample['map_flag'] = coordinator.properties_api.status.current_map
        return coordinator.garage_status_sample

    # Ordinary background updates run independently. No such update arrives
    # in the three seconds during which this particular map request is pending.
    publish_sample = coordinator.async_refresh
    coordinator.async_read_garage_status = direct_status

    async def full_refresh():
        # The ordinary coordinator may still be waiting for unrelated traits.
        # Dispatching pause must reach the first status RPC independently.
        assert robot.opened, 'the pause handshake waited for a full coordinator refresh'
        await publish_sample()

    coordinator.async_refresh = full_refresh

    async def delay_map():
        events.append('map requested')
        robot.now += 3
        assert not runtime.robot_observation().fresh
        events.append('map returned')

    rig.before_response = delay_map

    move = runtime.controller.move_door

    async def delay_door(direction):
        await move(direction)
        robot.now += 3
        assert not runtime.robot_observation().fresh

    runtime.controller.move_door = delay_door

    async def run():
        if manual:
            await runtime.async_send('app_charge', lambda: robot.send('app_charge'))
        else:
            await runtime._handle_return()

    reported_error = None
    try:
        asyncio.run(run())
    except GarageControlError as err:
        reported_error = err.reason
    assert reported_error == (reason if manual else None)

    assert events[0] == 'robot:app_pause'
    if scenario.startswith('failed_'):
        assert failures == [scenario] * (1 if manual else 2)
    if scenario == 'failed_before_map':
        assert not rig.calls
        assert events[1:] == ['status'] * (1 if manual else 2)
    else:
        assert len(rig.calls) == 1
        assert 'status' in events[1:events.index('map requested')]
        after_map = events[events.index('map returned') + 1:]
        assert after_map[:1] == ['status'], 'a new status read must follow the completed map'
    if not reason:
        assert [e for e in after_map if e != 'status'] == [
            'open_cover', 'robot:app_charge' if manual else 'robot:app_resume',
        ]
        assert 'status' in after_map[after_map.index('open_cover') + 1:-1]
        assert not runtime.controller.held_at_door
    else:
        assert runtime.controller.held_at_door and runtime.controller.phase == 'held_at_door'
        assert runtime.controller.last_error == reason
        assert any(alert['reason'] == reason
                   and alert['phase'] == 'held_at_door' for alert in alerts)
        expected = ['robot:app_pause']
        if scenario == 'failed_after_open':
            expected.append('open_cover')
            assert after_map[-1] == 'status'
        assert robot.opened is (scenario == 'failed_after_open')
        assert [e for e in events if e.startswith('robot:') or e.endswith('_cover')] == expected


@pytest.mark.parametrize(('state', 'floor', 'reason'), [
    ('returning_home', 0, 'return_robot_moved'), ('paused', 1, 'return_map_changed'),
])
def test_return_cannot_reuse_map_after_transient_motion_or_floor_change(monkeypatch, state, floor, reason):
    rig = setup(monkeypatch)
    runtime = rig.runtime
    coordinator = runtime.coordinator

    async def direct_status():
        await coordinator.async_refresh()
        coordinator.garage_status_sample['map_flag'] = 0
        return coordinator.garage_status_sample

    coordinator.async_read_garage_status = direct_status

    async def observation_during_map():
        runtime.observe_live_status(state, floor)
        runtime.observe_live_status('paused', 0)

    rig.before_response = observation_during_map
    asyncio.run(runtime._handle_return())
    assert runtime.controller.held_at_door and runtime.controller.last_error == reason
    assert rig.robot.events == ['robot:app_pause']


@pytest.mark.parametrize(('reason', 'explanation'), [
    ('return_robot_moved', '离开暂停状态'),
    ('return_map_changed', '地图发生变化'),
    ('return_status_unavailable', '未能确认扫地机已停稳'),
])
def test_return_hold_notification_explains_failed_status_check(reason, explanation):
    automation = load_garage_automation('roborock_garage_issue_notify.yaml')
    template = Template(automation['actions'][0]['then'][0]['data']['message'])
    message = template.render(trigger={'event': {'data': {'phase': 'held_at_door', 'reason': reason}}})
    assert explanation in message
