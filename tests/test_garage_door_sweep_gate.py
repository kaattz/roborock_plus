"""Exercise the real return controller; no hardware or copy of the state machine."""
import asyncio
import time
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401
from _garage_pkg.garage_door import GarageControlError
from test_garage_return_trip import controller, settle_departure


class ReturnRig:
    def __init__(self, reason=None):
        self.controller, self.box = controller(state='returning_home', opened=False)
        self.calls = []
        self.reason = reason
        self.sample = time.time()
        self.started = self.sample
        self.fresh = True
        self.controller.robot_observation = lambda: NS(
            state=self.box['state'], docked=False, fresh=self.fresh,
            sample_id=self.sample, sample_started_utc=self.started,
            position_trusted=True, x=2000, y=2000, task_active=True,
            outside_danger_zone=True,
        )
        self.controller.passage_clearance = lambda: self.reason
        self.controller.refresh()

    def observe(self, state):
        self.box['state'] = state
        self.sample = time.time()
        self.started = self.sample

    async def pause(self):
        self.calls.append('pause')
        self.observe('paused')

    async def resume(self):
        self.calls.append('resume')
        self.observe('returning_home')

    def run(self):
        return asyncio.run(self.controller.update_returning(pause=self.pause, resume=self.resume))


@pytest.mark.parametrize('reason', ['robot_in_door_sweep', 'geometry_unconfirmed', 'position_unverifiable'])
def test_unsafe_or_unknown_position_never_moves_door(reason):
    rig = ReturnRig(reason)
    with pytest.raises(GarageControlError, match=reason):
        rig.run()
    assert rig.calls == ['pause']
    assert rig.box['calls'] == []
    assert rig.controller.phase == 'held_at_door'
    assert rig.controller.last_error == reason


def test_repeat_ticks_and_coordinate_change_do_not_release_hold():
    rig = ReturnRig('robot_in_door_sweep')
    with pytest.raises(GarageControlError):
        rig.run()
    rig.reason = None
    rig.run()
    assert rig.calls == ['pause'] and rig.box['calls'] == []
    asyncio.run(rig.controller.continue_return(resume=rig.resume))
    assert rig.calls == ['pause', 'resume'] and rig.box['calls'] == ['open']


def test_ordinary_open_cannot_spend_a_held_return_permission():
    rig = ReturnRig('robot_in_door_sweep')
    with pytest.raises(GarageControlError):
        rig.run()
    rig.reason = None
    with pytest.raises(GarageControlError, match='return_continue_required'):
        asyncio.run(rig.controller.open_door())
    assert rig.calls == ['pause'] and rig.box['calls'] == []


def test_stale_paused_response_cannot_authorize_open():
    rig = ReturnRig()
    async def stale_pause():
        rig.calls.append('pause')
        rig.box['state'] = 'paused'  # no new status request/sample
    rig.pause = stale_pause
    with pytest.raises(GarageControlError, match='pause_not_observed'):
        rig.run()
    assert rig.box['calls'] == [] and rig.calls == ['pause']


def test_poll_started_before_pause_is_not_command_confirmation():
    rig = ReturnRig()
    before = rig.started
    async def old_request():
        await ReturnRig.pause(rig)
        rig.started = before
    rig.pause = old_request
    with pytest.raises(GarageControlError, match='pause_not_observed'):
        rig.run()
    assert rig.box['calls'] == []


def test_resume_must_be_observed_and_is_never_repeated_on_ticks():
    rig = ReturnRig()
    async def no_effect():
        rig.calls.append('resume')
    rig.resume = no_effect
    with pytest.raises(GarageControlError, match='resume_not_observed'):
        rig.run()
    rig.run()
    assert rig.box['calls'] == ['open'] and rig.calls == ['pause', 'resume']


def test_new_controller_cannot_resume_an_unowned_pause():
    rig = ReturnRig()
    rig.observe('paused')
    with pytest.raises(GarageControlError, match='return_context_lost'):
        asyncio.run(rig.controller.continue_return(resume=rig.resume))
    assert rig.box['calls'] == [] and rig.calls == []


def test_runtime_does_not_treat_an_unowned_pause_as_a_new_resume():
    from test_garage_charge_command import build
    runtime, rig = build(state='paused', opened=True)
    with pytest.raises(GarageControlError, match='return_context_lost'):
        asyncio.run(runtime.async_send('app_resume', lambda: rig.send('app_resume')))
    assert rig.events == []


def test_current_v1_read_timestamp_is_never_a_source_timestamp():
    from test_garage_charge_command import build
    runtime, _rig = build(state='returning_home', docked=False, outside=True)
    # A fresh background read cannot substitute for this pause's own response.
    assert runtime._passage_clearance() == 'position_unverifiable'


@pytest.mark.parametrize('entry', ['request_open', 'app_charge'])
def test_stale_charging_status_cannot_bypass_opening_gate(entry):
    from test_garage_charge_command import build
    runtime, rig = build(state='charging', docked=True, opened=False)
    runtime.coordinator.last_update_success = False
    with pytest.raises(GarageControlError):
        if entry == 'request_open':
            asyncio.run(runtime.async_request_open())
        else:
            asyncio.run(runtime.async_send('app_charge', lambda: rig.send('app_charge')))
    assert 'open_cover' not in rig.events
    assert 'robot:app_charge' not in rig.events
    assert runtime.controller.held_at_door


@pytest.mark.parametrize('command', ['app_start', 'app_goto_target', 'app_resume_build_map'])
def test_held_runtime_rejects_other_movement_commands(command):
    from test_garage_charge_command import build
    runtime, rig = build(state='paused', outside=False)
    runtime.controller.hold_at_door('robot_in_door_sweep')
    with pytest.raises(GarageControlError):
        asyncio.run(runtime.async_send(command, lambda: rig.send(command)))
    assert rig.events == []


def test_reset_and_close_cannot_release_a_held_robot():
    from test_garage_charge_command import build
    runtime, rig = build(state='paused', outside=True, opened=True)
    runtime.controller.hold_at_door('robot_in_door_sweep')
    runtime.reset()
    assert runtime.controller.phase == 'held_at_door'
    with pytest.raises(GarageControlError):
        asyncio.run(runtime.async_request_close())
    assert rig.events == []


@pytest.mark.parametrize('exhaust_reads', [False, True], ids=['normal_deadline', 'read_limit'])
def test_explicit_charge_failed_pause_never_moves_the_door(exhaust_reads):
    from test_garage_charge_command import build
    runtime, rig = build(state='cleaning')
    if exhaust_reads:
        # Exercise a negative status result before the outer timeout can fire.
        runtime.controller.RETURN_PAUSE_MAX_READS = 1

    async def no_effect(name, params=None):
        rig.events.append(f'robot:{name}')
    runtime.coordinator.properties_api.command.send = no_effect
    with pytest.raises(GarageControlError, match='pause_not_observed'):
        asyncio.run(runtime.async_send('app_charge', lambda: rig.send('app_charge')))
    assert rig.events == ['robot:app_pause']


def test_cancel_during_pause_revokes_the_pending_open():
    rig = ReturnRig()
    async def pause_then_cancel():
        await ReturnRig.pause(rig)
        rig.controller.cancel_return()
    rig.pause = pause_then_cancel
    with pytest.raises(GarageControlError, match='return_context_lost'):
        rig.run()
    assert rig.box['calls'] == [] and rig.calls == ['pause']


@pytest.mark.parametrize('change', ['cancel', 'geometry_changed'])
def test_change_while_opening_prevents_resume(change):
    rig = ReturnRig()
    original_move = rig.controller.move_door
    async def move_then_change(direction):
        await original_move(direction)
        if change == 'cancel':
            rig.controller.cancel_return()
        else:
            rig.reason = 'geometry_confirmation_changed'
    rig.controller.move_door = move_then_change
    with pytest.raises(GarageControlError):
        rig.run()
    assert rig.box['calls'] == ['open'] and rig.calls == ['pause']
    assert rig.controller.held_at_door


@pytest.mark.parametrize('intervention', ['open', 'stop'])
def test_concurrent_entry_cannot_overtake_a_return_pause(intervention):
    from test_garage_charge_command import build
    async def scenario():
        runtime, rig = build(state='returning_home')
        pause_started, release_pause = asyncio.Event(), asyncio.Event()
        async def transport(name, params=None):
            result = await rig.send(name, params)
            if name == 'app_pause':
                pause_started.set()
                await release_pause.wait()
            return result
        runtime.coordinator.properties_api.command.send = transport
        returning = asyncio.create_task(runtime._handle_return())
        await pause_started.wait()
        if intervention == 'stop':
            # Stop must bypass the lock, but revoke the pending passage permit.
            await runtime.async_send('app_stop', lambda: rig.send('app_stop'))
            waiting_open = None
        else:
            waiting_open = asyncio.create_task(runtime.async_request_open())
            await asyncio.sleep(0)
            assert not waiting_open.done()
        release_pause.set()
        await returning
        if waiting_open is not None:
            with pytest.raises(GarageControlError, match='return_continue_required'):
                await waiting_open
        assert rig.events == (['robot:app_pause', 'robot:app_stop']
                              if intervention == 'stop' else ['robot:app_pause'])
        assert runtime.controller.held_at_door
    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


@pytest.mark.parametrize('when', ['close', 'failed_close'])
def test_stop_during_departure_close_stops_door_and_holds(when):
    c, box = controller(state='cleaning', opened=True, task_active=True)

    async def move_then_stop(direction):
        box['calls'].append(direction)
        c.door_observation = lambda: {'cover_available': True, 'open_contact': 'on', 'close_contact': 'on'}
        c.cancel_return()
        if when == 'failed_close':
            raise GarageControlError('close_not_confirmed')

    c.move_door = move_then_stop
    assert settle_departure(c, box) is True
    assert box['calls'] == ['close', 'stop']
    assert c.last_error == 'return_context_lost'
    assert c.held_at_door and c.phase == 'held_at_door'
    assert asyncio.run(c.update_after_departure()) is False
    assert box['calls'] == ['close', 'stop']


@pytest.mark.parametrize('method', ['sequence_finished', 'update_after_departure', 'close_door'])
def test_held_robot_cannot_be_closed_out_by_old_reactive_paths(method):
    c, box = controller(state='charging' if method == 'sequence_finished' else 'cleaning',
                        docked=method == 'sequence_finished', opened=True)
    c.task_in_progress = True
    c.hold_at_door('position_unverifiable')
    if method == 'close_door':
        with pytest.raises(GarageControlError, match='return_continue_required'):
            asyncio.run(c.close_door())
    else:
        assert asyncio.run(getattr(c, method)()) is False
    assert box['calls'] == []
    assert c.phase == 'held_at_door' and c.last_error == 'position_unverifiable'

