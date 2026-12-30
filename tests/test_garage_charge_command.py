"""A new manual return requires a fresh pause and a confirmed open door.

The robot may be idle, cleaning or returning already. Only a confirmed dock
skips the entire request. Even an open door gets one explicit open command.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401 - builds the package namespace
from garage_verified import allow_close
from _garage_pkg.garage_door import GarageControlError
from _garage_pkg.garage_runtime import GarageRuntime

COVER = "cover.garage"


class Rig:
    """A robot and a door whose every change is recorded in order."""

    def __init__(self, *, state="cleaning", docked=False, outside=True,
                 task_active=True, opened=False):
        self.events = []
        self.state = state
        self.docked = docked
        self.outside = outside
        self.task_active = task_active
        self.opened = opened
        self.door_broken = False
        self.samples = 0
        self.now = 1000.0

    # -- home assistant surface ------------------------------------------------
    def states(self):
        rig = self

        class States:
            def get(self, entity_id):
                if entity_id == COVER:
                    if rig.door_broken:
                        return NS(state="unavailable", attributes={})
                    return NS(state="open" if rig.opened else "closed", attributes={
                        "current_position": 100 if rig.opened else 0,
                    })
                if entity_id == "binary_sensor.open":
                    return NS(state="off" if rig.opened else "on", attributes={})
                if entity_id == "binary_sensor.closed":
                    return NS(state="on" if rig.opened else "off", attributes={})
                return None

        return States()

    async def async_call(self, domain, service, data, blocking=False, context=None):
        """Match Home Assistant's service-call signature, including `blocking`."""
        self.events.append(service)
        if service == "open_cover":
            self.opened = True
        elif service == "close_cover":
            self.opened = False

    def bus(self):
        return NS(async_fire=lambda *a, **k: None,
                  async_listen=lambda *a, **k: (lambda: None))

    # -- the robot -------------------------------------------------------------
    def observe(self):
        self.samples += 1
        self.now += 1.0
        stamp = NS()
        import datetime as dt
        stamp = dt.datetime.fromtimestamp(self.now, dt.timezone.utc)
        self.sample = {
            "sampled_at": stamp, "state": self.state,
            "in_cleaning": 1 if self.state in ("cleaning", "segment_cleaning") else 0,
            "in_returning": 1 if self.state in ("returning_home", "docking") else 0,
        }
        self.map_stamp = stamp

    async def advance(self, delay):
        self.now += delay
        await asyncio.sleep(0)

    async def send(self, name, params=None):
        self.events.append(f"robot:{name}")
        if name == 'app_pause':
            self.state = 'paused'
        return {"ok": True}


def build(*, state="cleaning", docked=False, outside=True, task_active=True,
          opened=False, trusted_passage=False, timed=False):
    rig = Rig(state=state, docked=docked, outside=outside,
              task_active=task_active, opened=opened)
    rig.observe()

    class Coordinator:
        def __init__(self):
            self.duid = "robot"
            self.duid_slug = "robot"
            self.last_update_success = True
            self.update_interval = __import__("datetime").timedelta(seconds=1)
            self.garage_status_sample = None
            self.last_map_position_update = None
            self.config_entry = NS(options={}, entry_id="entry")
            self.data = NS(clean_summary=None)
            self.robot = rig
            self.samples = 0
            self.now = 1000.0
            self.properties_api = NS(
                status=NS(current_map=0),
                map_content=NS(map_data=NS(charger=NS(x=25696.0, y=28439.0))),
                command=NS(send=rig.send),
            )

        async def async_refresh(self):
            rig.observe()
            self.garage_status_sample = dict(rig.sample, request_started_at=rig.sample['sampled_at'])
            self.last_map_position_update = rig.map_stamp

        async def async_read_garage_status(self):
            await self.async_refresh()
            status = getattr(self.properties_api, 'status', None)
            self.garage_status_sample['map_flag'] = getattr(status, 'current_map', None)
            return self.garage_status_sample

        def resolve_vacuum_position(self):
            # Coordinates must agree with the `outside` flag: the observation layer
            # derives `outside_danger_zone` from the position, so a fixed point
            # here would make the flag meaningless.
            return NS(x=25696.0,
                      y=26500.0 if rig.outside else 28400.0,
                      trusted=True)

    coordinator = Coordinator()
    coordinator.garage_status_sample = rig.sample
    coordinator.last_map_position_update = rig.map_stamp

    binding = {
        "enabled": True, "cover_entity_id": COVER, "task_door_mode": "after_exit",
        "open_source": "contact", "close_source": "contact",
        "open_contact": "binary_sensor.open", "close_contact": "binary_sensor.closed",
        "open_contact_state": "off", "close_contact_state": "off",
        "position_settle_seconds": 0, "contact_settle_seconds": 0,
        "handover_confirmed": True, "operation_timeout_seconds": 5,
        "dock_settle_seconds": 1,
    }
    if timed:
        for key in ("open_contact", "close_contact", "open_contact_state", "close_contact_state"):
            binding.pop(key)
        binding.update(open_source="timed", close_source="timed", allow_estimated=True,
                       open_travel_seconds=3, close_travel_seconds=3, travel_margin_seconds=1)
    coordinator.config_entry.options = {"garage_bindings": {"robot": dict(binding)}}
    ticks = {"n": 0}

    def clock():
        ticks["n"] += 1
        # A sequence of synchronous status reads must fit within one 5 s operation.
        return float(ticks["n"]) * 0.05

    hass = NS(states=rig.states(), services=rig, bus=rig.bus(), data={})
    runtime = GarageRuntime(
        hass, coordinator, binding, store=None,
        zone_provider=lambda: NS(min_x=24997, max_x=26069, min_y=27123, max_y=28764),
        clock=clock,
        # Follow the sample clock: the freshness rule rejects a status sample
        # older than twice the poll interval, so a frozen "now" would make every
        # observation stale and `outside_danger_zone` would silently read None.
        utc=lambda: rig.now,
    )
    runtime.controller.clock = clock

    async def advance(delay):
        if runtime.controller.clock is clock:
            ticks["n"] += delay / 0.05
            await asyncio.sleep(0)
        else:
            await asyncio.sleep(delay)

    runtime.controller.sleep = advance
    runtime.controller.docked_clearance = lambda: None
    allow_close(runtime.controller)
    if trusted_passage:
        # Explicit test-only source boundary, not a claim about V1 maps.
        runtime.controller.passage_clearance = lambda: None
        runtime.controller.prepare_passage_clearance = None
    runtime.controller.refresh()
    return runtime, rig


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    real = asyncio.sleep

    async def immediate(_d, *a, **k):
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", immediate)


def run(coro):
    return asyncio.run(coro)


# --- the dangerous case ------------------------------------------------------

def test_a_working_robot_outside_is_paused_then_let_in():
    """THE SHUT-DOOR CASE.

    Clean running, robot beyond the door, door shut. The command must not reach
    the robot until the door is confirmed open, and the robot must be stopped
    while that happens.
    """
    runtime, rig = build(state="cleaning", outside=True, opened=False, trusted_passage=True)

    try:
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    except GarageControlError:
        # A later interlock can block a missing pause. Check actual order too.
        assert rig.events[:1] == ["robot:app_pause"]
        raise

    assert "robot:app_pause" in rig.events, (
        "the robot must be stopped before anything else moves")
    assert "open_cover" in rig.events
    pause_at = next(i for i, e in enumerate(rig.events) if "pause" in e)
    open_at = rig.events.index("open_cover")
    charge_at = rig.events.index("robot:app_charge")
    assert pause_at < open_at < charge_at, (
        f"order must be pause -> open -> charge, got {rig.events}")


def test_feedback_loss_during_charge_rpc_pauses_before_the_rpc_returns():
    runtime, rig = build(opened=True)

    async def charge():
        await rig.send("app_charge")
        rig.door_broken = True
        runtime.observe_status()
        rig.door_broken = False
        runtime.observe_status()
        await asyncio.sleep(0)
        assert rig.events[-1] == "robot:app_pause"

    with pytest.raises(GarageControlError):
        run(runtime.async_send("app_charge", charge))
    assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge", "robot:app_pause"]
    assert runtime.controller.held_at_door


def test_the_command_is_never_sent_while_the_door_cannot_open():
    """Refusing beats driving the robot into a door that would not budge."""
    runtime, rig = build(state="cleaning", outside=True, opened=False, trusted_passage=True)

    async def door_stays_closed(direction):
        rig.events.append(f"door:{direction}")

    runtime.controller.move_door = door_stays_closed
    with pytest.raises(GarageControlError, match="open_not_confirmed"):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ["robot:app_pause", "door:open"]
    assert not runtime.controller.task_in_progress
    assert not runtime.controller.is_on_the_way_back()


@pytest.mark.parametrize("initial", ["idle", "paused", "returning_home", "going_to_wash_the_mop"])
def test_open_door_manual_return_requires_its_own_fresh_pause(initial):
    runtime, rig = build(state=initial, opened=True)
    read = runtime.coordinator.async_read_garage_status

    async def observe():
        status = await read()
        rig.events.append(f"status:{status['state']}")
        return status

    runtime.coordinator.async_read_garage_status = observe
    run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ["robot:app_pause", "status:paused", "open_cover", "status:paused", "robot:app_charge"]


def idle_return_rig(initial, *, opened=True, timed=False):
    """The 09:07 robot acknowledged app_pause but only reported idle."""
    runtime, rig = build(state=initial, opened=opened, timed=timed, task_active=False)
    rig.sample.update(request_started_at=rig.sample["sampled_at"], map_flag=0)
    status = runtime.coordinator.properties_api.status
    status.state = initial
    status.in_cleaning = rig.sample["in_cleaning"]
    status.in_returning = rig.sample["in_returning"]
    runtime.controller.refresh()
    runtime.controller.PAUSE_CONFIRM_POLL_SECONDS = 0
    runtime.controller.RETURN_PAUSE_MAX_READS = 4

    async def acknowledge(command, params=None):
        rig.events.append(f"robot:{command}")
        if command == "app_pause":
            status.state = rig.state = "idle"
        return {"ok": True}

    runtime.coordinator.properties_api.command.send = acknowledge
    return runtime, rig


@pytest.mark.parametrize("initial", ["idle", "charger_disconnected"])
def test_idle_manual_return_requires_two_fresh_reads(initial):
    runtime, rig = idle_return_rig(initial)
    controller = runtime.controller
    controller.hold_at_door("pause_not_observed")
    read = runtime.coordinator.async_read_garage_status

    async def observe():
        sample = await read()
        rig.events.append(f"status:{sample['state']}")
        return sample

    runtime.coordinator.async_read_garage_status = observe
    try:
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    except GarageControlError as err:
        raise AssertionError((err.reason, rig.events)) from err
    assert rig.events == [
        "robot:app_pause", "status:idle", "status:idle",
        "open_cover", "status:idle", "robot:app_charge",
    ]
    assert not controller.held_at_door
    assert controller.manual_return_waiting()


def test_idle_push_before_first_poll_is_not_a_confirmation():
    runtime, rig = idle_return_rig("charger_disconnected")
    command = runtime.coordinator.properties_api.command
    acknowledge = command.send
    read = runtime.coordinator.async_read_garage_status

    async def pushed(name, params=None):
        result = await acknowledge(name, params)
        runtime.observe_live_status("idle", 0, from_push=True)
        return result

    async def observe():
        sample = await read()
        runtime.observe_status()
        runtime.observe_live_status("idle", 0)
        rig.events.append("read")
        return sample

    command.send = pushed
    runtime.coordinator.async_read_garage_status = observe
    try:
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    except GarageControlError as err:
        raise AssertionError((err.reason, rig.events)) from err
    assert rig.events == ["robot:app_pause", "read", "read", "open_cover", "read", "robot:app_charge"]
    assert not runtime.controller._pause_owned
    assert runtime.controller.return_pause_timing["confirmed_at"] is None


@pytest.mark.parametrize("change", [
    "starting_clean", "starting_task", "starting_stale", "starting_floor", "starting_missing_flag",
    "starting_active", "starting_returning", "closed", "timed",
    "one_idle", "stale", "active", "returning", "missing_flag", "floor",
    "door_loss", "cancel", "pushed_motion", "after_open", "door_after_open",
])
def test_idle_manual_return_blocks_uncertain_state(change):
    runtime, rig = idle_return_rig(
        "cleaning" if change == "starting_clean" else "idle",
        opened=change != "closed", timed=change == "timed",
    )
    controller = runtime.controller
    if change == "starting_task":
        controller.task_in_progress = True
    elif change == "starting_stale":
        rig.now += 3
    elif change == "starting_floor":
        rig.sample["map_flag"] = 1  # Current SDK floor is still 0.
    elif change == "starting_missing_flag":
        rig.sample.pop("in_cleaning")
    elif change == "starting_active":
        rig.sample["in_cleaning"] = 1
    elif change == "starting_returning":
        rig.sample["in_returning"] = 1
    read = runtime.coordinator.async_read_garage_status
    polls = 0

    async def observe():
        nonlocal polls
        polls += 1
        if polls == 2:
            if change == "one_idle":
                return runtime.coordinator.garage_status_sample
            if change == "floor":
                runtime.coordinator.properties_api.status.current_map = 1
            elif change == "cancel":
                controller.cancel_return()
            elif change == "pushed_motion":
                runtime.observe_live_status("returning_home", 0, from_push=True)
                runtime.observe_live_status("idle", 0, from_push=True)
            elif change == "door_loss":
                get = runtime.hass.states.get
                runtime.hass.states.get = lambda key: None if key == "binary_sensor.open" else get(key)
                controller.refresh()
                runtime.hass.states.get = get
                controller.refresh()
        if polls == 3:
            if change == "after_open":
                rig.state = "returning_home"
            elif change == "door_after_open":
                rig.opened = False
        sample = await read()
        if polls == 2:
            if change == "stale":
                sample["request_started_at"] -= timedelta(seconds=3)
            elif change == "active":
                sample["in_cleaning"] = 1
            elif change == "returning":
                sample["in_returning"] = 1
            elif change == "missing_flag":
                sample.pop("in_returning")
        return sample

    runtime.coordinator.async_read_garage_status = observe
    with pytest.raises(GarageControlError):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    expected = ["robot:app_pause"]
    if change in ("after_open", "door_after_open"):
        expected.append("open_cover")
        assert polls == 3
    assert rig.events == expected
    assert controller.held_at_door


@pytest.mark.parametrize("conflict", ["floor", "in_cleaning", "in_returning"])
def test_idle_manual_return_rejects_sdk_conflict_after_open(conflict):
    """The SDK can change again after the third immutable status sample."""
    runtime, rig = idle_return_rig("idle")
    read = runtime.coordinator.async_read_garage_status
    status = runtime.coordinator.properties_api.status
    status.in_cleaning = status.in_returning = 0
    polls = 0

    async def observe():
        nonlocal polls
        sample = await read()
        polls += 1
        if polls == 3:
            assert rig.events == ["robot:app_pause", "open_cover"]
            if conflict == "floor":
                status.current_map = 7
            else:
                setattr(status, conflict, 1)
                runtime.observe_live_status("idle", 0, from_push=True)
        return sample

    runtime.coordinator.async_read_garage_status = observe
    with pytest.raises(GarageControlError):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert polls == 3
    assert rig.events == ["robot:app_pause", "open_cover"]
    assert runtime.controller.held_at_door


@pytest.mark.parametrize("change", ["door", "moving", "floor", "old_status", "cancel"])
def test_open_door_manual_return_rechecks_before_charge(change):
    runtime, rig = build(state="cleaning", opened=True)
    read = runtime.coordinator.async_read_garage_status
    failures = []
    runtime.hass.bus.async_fire = lambda _, event: failures.append(event["reason"])
    polls = 0

    async def lose_evidence():
        nonlocal polls
        polls += 1
        if polls == 2:
            if change == "door":
                rig.opened = False
            elif change == "moving":
                rig.state = "returning_home"
            elif change == "floor":
                runtime.coordinator.properties_api.status.current_map = 1
            elif change == "old_status":
                return runtime.coordinator.garage_status_sample
            else:
                runtime.controller.cancel_return()
        return await read()

    runtime.coordinator.async_read_garage_status = lose_evidence
    with pytest.raises(GarageControlError) as rejected:
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert polls == 2
    assert rig.events == ["robot:app_pause", "open_cover"]
    assert runtime.controller.held_at_door
    assert failures == [rejected.value.reason]


@pytest.mark.parametrize("loss", [None, "feedback", "stop", "geometry", "closed", "timeout"])
def test_manual_timed_return_requires_new_open_and_full_travel(monkeypatch, loss):
    runtime, rig = build(state="cleaning", timed=True, trusted_passage=True)
    controller = runtime.controller
    now = runtime.clock()
    runtime.clock = controller.clock = lambda: now
    opened_at = None
    command = rig.async_call

    async def verify_map():
        assert controller.passage_context_valid()
        rig.events.append("map_check")
        if loss == "geometry":
            raise GarageControlError("robot_in_door_sweep")

    async def open_door(domain, service, data, **kwargs):
        nonlocal now, opened_at
        await command(domain, service, data, **kwargs)
        if loss == "closed":
            rig.opened = False
        # Service latency is not part of the estimated travel time.
        now += 0.5
        opened_at = now

    async def advance(delay):
        nonlocal now
        now += 10 if loss == "timeout" else delay
        assert not controller.open_confirmed()
        if opened_at is not None and now - opened_at >= 2:
            if loss == "feedback":
                rig.door_broken = True
            if loss == "stop":
                controller.cancel_return()

    # Assert outside the command callback: the runtime translates transport
    # exceptions, which would otherwise obscure a premature charge attempt.
    charge_attempts = []

    async def charge():
        charge_attempts.append((None if opened_at is None else now - opened_at,
                                controller.open_confirmed()))
        return await rig.send("app_charge")

    runtime.hass.services.async_call = open_door
    controller.prepare_passage_clearance = verify_map
    controller.sleep = advance
    monkeypatch.setattr(asyncio, "sleep", advance)
    request = runtime.async_send("app_charge", charge)
    if loss is None:
        run(request)
        assert rig.events == ["robot:app_pause", "map_check", "open_cover", "robot:app_charge"]
        assert len(charge_attempts) == 1
        elapsed, confirmed = charge_attempts[0]
        assert elapsed is not None and elapsed >= 4
        assert not confirmed
    else:
        with pytest.raises(GarageControlError):
            run(request)
        assert not charge_attempts
        expected = ["robot:app_pause", "map_check"]
        if loss != "geometry":
            expected.append("open_cover")
        assert rig.events == expected
        assert controller.held_at_door


def test_manual_return_never_uses_timer_for_lost_open_contact():
    runtime, rig = build(state="cleaning", opened=True)
    controller = runtime.controller
    lookup = runtime.hass.states.get

    def contact_lost_after_command(entity_id):
        result = lookup(entity_id)
        if entity_id == "binary_sensor.open" and "open_cover" in rig.events:
            result.state = "unavailable"
        return result

    runtime.hass.states.get = contact_lost_after_command
    with pytest.raises(GarageControlError, match="feedback_unavailable"):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ["robot:app_pause", "open_cover"]
    assert controller.held_at_door


@pytest.mark.parametrize("loss", ["closed", "unavailable"])
def test_manual_return_loses_open_feedback_during_docking(loss):
    runtime, rig = build(state="cleaning", opened=True)
    alarms = []
    runtime.hass.bus.async_fire = lambda _, event: alarms.append(event["reason"])

    async def exercise():
        ticks = 0

        async def tick(_delay):
            nonlocal ticks
            ticks += 1
            assert ticks <= 3, "the protection must not loop or replay a manual return"
            rig.state = "docking"
            if ticks == 2:
                rig.opened = loss != "closed"
                rig.door_broken = loss == "unavailable"
            await runtime.coordinator.async_refresh()

        runtime._sequence_sleep = tick
        await runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        rig.state = "returning_home"
        await runtime.coordinator.async_refresh()
        await asyncio.wait_for(runtime._sequence_task, timeout=2)
        assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge", "robot:app_pause"]
        assert runtime.controller.held_at_door
        assert runtime.controller.last_error and alarms == [runtime.controller.last_error]

        # Restoring the contact does not permit automatic resumption.
        rig.opened, rig.door_broken = True, False
        await runtime.coordinator.async_refresh()
        runtime.observe_status()
        assert runtime.controller.held_at_door
        assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge", "robot:app_pause"]

    run(exercise())


@pytest.mark.parametrize("already_open", [False, True])
def test_manual_return_keeps_the_door_open_until_docked(already_open):
    runtime, rig = build(state="segment_cleaning", opened=already_open, trusted_passage=True)
    controller = runtime.controller
    controller.task_in_progress = True

    async def exercise():
        await runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        expected = ["robot:app_pause", "open_cover", "robot:app_charge"]
        # The return RPC has been accepted, but the sample still says paused.
        assert not await runtime._handle_return()
        await controller.update_after_departure(pause=runtime._pause_robot)
        assert rig.events == expected
        assert rig.opened
        with pytest.raises(GarageControlError, match="return_continue_required"):
            await runtime.async_request_close()

        rig.state = "returning_home"
        await runtime.coordinator.async_refresh()
        assert await runtime._handle_return()
        assert rig.events == expected

        rig.state, rig.docked, rig.outside = "charging", True, False
        await runtime.coordinator.async_refresh()
        runtime.observe_status()
        assert await controller.sequence_finished()
        assert rig.events == [*expected, "close_cover"]
        assert not rig.opened

    run(exercise())


@pytest.mark.parametrize("during_dispatch_gap", [False, True])
def test_manual_return_takes_over_a_held_return_until_a_new_dock_observation(during_dispatch_gap):
    runtime, rig = build(state="idle", opened=True, task_active=False)
    controller = runtime.controller
    controller.task_in_progress = True
    controller.note_return_latched()
    controller.hold_at_door("return_context_lost")
    if during_dispatch_gap:
        begin = controller.begin_manual_return

        def dispatch():
            rig.now += 1  # The last pause observation and charge dispatch have distinct times.
            begin()

        controller.begin_manual_return = dispatch

    async def exercise():
        await runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        assert not controller.held_at_door
        assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge"]
        await controller.update_after_departure(pause=runtime._pause_robot)
        assert not await controller.sequence_finished()
        with pytest.raises(GarageControlError, match="return_continue_required"):
            await runtime.async_request_close()

        # A poll initiated before dispatch completes after it.
        rig.docked, rig.state = True, "charging"
        await runtime.coordinator.async_refresh()
        sample = runtime.coordinator.garage_status_sample
        sample["request_started_at"] = sample["sampled_at"] - timedelta(seconds=1.5 if during_dispatch_gap else 5)
        runtime.observe_status()
        if during_dispatch_gap:
            assert controller.robot_docked()  # Newer than paused, still older than app_charge.
            assert controller.manual_return_waiting()
        assert not await controller.sequence_finished()
        assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge"]

        await runtime.coordinator.async_refresh()
        runtime.observe_status()
        assert await controller.sequence_finished()
        assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge", "close_cover"]

    run(exercise())


@pytest.mark.parametrize("state", ["paused", "idle"])
def test_new_return_after_close_interruption(state):
    runtime, rig = build(state=state, opened=True, task_active=False)
    controller = runtime.controller
    controller.close_interrupted = True
    controller.hold_at_door("close_stop_unverified")
    controller.refresh()
    assert controller.held_at_door and controller.close_interrupted

    async def charge():
        assert controller.close_interrupted
        return await rig.send("app_charge")

    try:
        run(runtime.async_send("app_charge", charge))
    except GarageControlError as err:
        raise AssertionError(err.reason) from err
    assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge"]
    assert not controller.held_at_door and not controller.close_interrupted
    assert controller.manual_return_waiting()


@pytest.mark.parametrize("queued", [False, True])
def test_return_during_interrupted_close_needs_a_new_press(queued):
    runtime, rig = build(state="paused", opened=True)
    controller = runtime.controller

    async def exercise():
        if queued:
            async with runtime._passage_lock:
                task = asyncio.create_task(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
                await asyncio.sleep(0)
                controller.close_interrupted = True
                controller.hold_at_door("close_aborted_position_lost")
        else:
            controller.close_interrupted = controller._closing = True
            controller.hold_at_door("close_aborted_position_lost")
            task = runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        with pytest.raises(GarageControlError, match="return_continue_required"):
            await task
        assert rig.events == []
        assert controller.held_at_door and controller.close_interrupted

    run(exercise())


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("clearance", [None, "robot_in_door_sweep", "geometry_confirmation_changed"])
def test_held_manual_return_with_closed_door_requires_a_new_passage_check(clearance, interrupted):
    runtime, rig = build(state="idle", opened=False, trusted_passage=True)
    controller = runtime.controller
    controller.close_interrupted = interrupted
    controller.hold_at_door("return_context_lost")

    async def verify_new_pause():
        assert controller.passage_context_valid()
        rig.events.append("map_check")
        if clearance is not None:
            raise GarageControlError(clearance)

    controller.prepare_passage_clearance = verify_new_pause
    if clearance is None:
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
        assert rig.events == ["robot:app_pause", "map_check", "open_cover", "robot:app_charge"]
    else:
        with pytest.raises(GarageControlError, match=clearance):
            run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
        assert rig.events == ["robot:app_pause", "map_check"]
        assert controller.held_at_door
    assert controller.close_interrupted is (interrupted and clearance is not None)


def test_manual_return_with_unavailable_cover_keeps_robot_still():
    runtime, rig = build(state="idle", opened=True)
    lookup = runtime.hass.states.get

    def get(entity_id):
        result = lookup(entity_id)
        if entity_id == COVER:
            result.state = "unavailable"
        return result

    runtime.hass.states.get = get
    with pytest.raises(GarageControlError, match="feedback_unavailable"):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ["robot:app_pause"]
    assert runtime.controller.held_at_door


@pytest.mark.parametrize(("transition", "reason"), [
    ("optimistic_open", None),
    ("opening", None),
    ("slow_status", None),
    ("closing", None),
    ("stuck", "open_not_confirmed"),
    ("contact_lost", "feedback_unavailable"),
    ("contact_conflict", "endpoint_conflict"),
    ("pause_lost", "return_robot_moved"),
    ("cancelled", "return_context_lost"),
])
def test_manual_return_waits_for_real_door_endpoint(monkeypatch, transition, reason):
    runtime, rig = build(state="idle", outside=True, trusted_passage=True)
    runtime.controller.hold_at_door("map_coordinates_changed")
    lookup = runtime.hass.states.get
    between_contacts = True
    contact_state = "on"
    seen = []

    def get(entity_id):
        result = lookup(entity_id)
        if between_contacts:
            if entity_id == COVER:
                result.state = transition if transition in ("opening", "closing") else "open"
            elif entity_id in ("binary_sensor.open", "binary_sensor.closed"):
                result.state = contact_state
        return result

    async def move_when_waiting(delay):
        nonlocal between_contacts, contact_state
        assert rig.events == ["robot:app_pause"]
        runtime.observe_status()  # A background poll must not announce an intentional takeover.
        if transition == "pause_lost":
            rig.state = "returning_home"
            await runtime.coordinator.async_refresh()
        elif transition == "contact_lost":
            contact_state = "unavailable"
        elif transition == "contact_conflict":
            contact_state = "off"
        elif transition == "cancelled":
            runtime.controller.cancel_return()
        elif transition != "stuck":
            if transition == "slow_status":
                rig.now += 12  # General status publishing is delayed while the door moves.
            rig.opened = transition != "closing"
            between_contacts = False
            rig.events.append("magnet:endpoint")

    async def exercise():
        runtime.hass.states.get = get
        runtime.hass.bus.async_fire = lambda _, event: seen.append(event["reason"])
        monkeypatch.setattr(asyncio, "sleep", move_when_waiting)
        cmd = runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        if reason:
            with pytest.raises(GarageControlError, match=reason):
                await cmd
            assert rig.events == ["robot:app_pause"]
            assert runtime.controller.held_at_door
            assert seen == [reason]
        else:
            await cmd
            assert rig.events == ["robot:app_pause", "magnet:endpoint", "open_cover", "robot:app_charge"]
            assert not runtime.controller.held_at_door
            assert "return_context_lost" not in seen

    run(exercise())


def test_waiting_return_opens_door_after_it_settles_during_status_query(monkeypatch):
    runtime, rig = build(state="idle", outside=True, trusted_passage=True)
    lookup = runtime.hass.states.get
    moving = False
    checked = False
    elapsed = runtime.clock()
    runtime.clock = runtime.controller.clock = lambda: elapsed
    verify = runtime.controller.recheck_return_clearance

    def get(entity_id):
        result = lookup(entity_id)
        if moving and entity_id == COVER:
            result.state = "closing"
        if moving and entity_id == "binary_sensor.closed":
            result.state = "on"
        return result

    async def check():
        nonlocal moving, checked
        if not checked:
            moving = checked = True
        await verify()

    async def settle(delay):
        nonlocal moving, elapsed
        assert rig.events == ["robot:app_pause"]
        elapsed += delay
        moving = False
        rig.events.append("magnet:closed")

    monkeypatch.setattr(asyncio, "sleep", settle)
    runtime.hass.states.get = get
    runtime.controller.recheck_return_clearance = check
    run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ["robot:app_pause", "magnet:closed", "open_cover", "robot:app_charge"]


def test_manual_return_revokes_clean_waiting_for_the_door():
    runtime, rig = build(state="charging", docked=True, opened=False)

    async def exercise():
        opening = asyncio.Event()
        finish_open = asyncio.Event()
        open_cover = rig.async_call

        async def open_delayed(domain, service, data, **kwargs):
            await open_cover(domain, service, data, **kwargs)
            opening.set()
            await finish_open.wait()

        runtime.hass.services.async_call = open_delayed
        clean = asyncio.create_task(runtime.async_send("app_start", lambda: rig.send("app_start")))
        await asyncio.wait_for(opening.wait(), timeout=3)
        returning = asyncio.create_task(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
        await asyncio.sleep(0)
        finish_open.set()
        with pytest.raises(GarageControlError, match="return_context_lost"):
            await clean
        await returning
        assert rig.events == ["open_cover"]

    run(exercise())


def test_manual_return_overtakes_an_earlier_queued_close():
    runtime, rig = build(state="idle", opened=True)

    async def exercise():
        async with runtime._passage_lock:
            close = asyncio.create_task(runtime.async_request_close())
            await asyncio.sleep(0)
            returning = asyncio.create_task(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
            await asyncio.sleep(0)
        with pytest.raises(GarageControlError, match="return_context_lost"):
            await close
        await returning
        assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge"]

    run(exercise())


def test_full_open_from_an_old_door_binding_cannot_authorize_manual_return():
    runtime, rig = build(state="idle", opened=True)
    runtime.entry.options = {"garage_bindings": {"robot": {**runtime.binding, "cover_entity_id": "cover.other"}}}
    with pytest.raises(GarageControlError, match="geometry_confirmation_changed"):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ["robot:app_pause"]
    assert runtime.controller.held_at_door


def test_replaced_cleaning_stage_fails_even_if_manual_return_docks():
    runtime, rig = build(state="idle", opened=True, task_active=False)

    async def exercise():
        started = asyncio.Event()

        async def clean(command, params):
            if command != "app_segment_clean":
                return
            await rig.send("app_segment_clean")
            rig.state, rig.task_active = "segment_cleaning", True
            await runtime.coordinator.async_refresh()
            started.set()

        from test_garage_stage_service import stage as clean_stage
        stage = asyncio.create_task(runtime.async_start_stage(clean_stage(), clean))
        await started.wait()
        await runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        rig.state, rig.docked, rig.task_active = "charging", True, False
        await runtime.coordinator.async_refresh()
        runtime.observe_status()
        with pytest.raises(GarageControlError, match="return_context_lost"):
            await stage
        assert runtime.stage_result == "failed"
        assert "robot:app_resume" not in rig.events
        assert "robot:app_start" not in rig.events

    run(exercise())


@pytest.mark.parametrize("command", ["app_stop", "app_pause"])
def test_cancel_during_manual_return_does_not_release_the_door(command):
    runtime, rig = build(state="segment_cleaning", trusted_passage=True)
    controller = runtime.controller

    async def exercise():
        sent = asyncio.Event()
        release_response = asyncio.Event()

        async def charge():
            await rig.send("app_charge")
            sent.set()
            await release_response.wait()

        pending = asyncio.create_task(runtime.async_send("app_charge", charge))
        await asyncio.wait_for(sent.wait(), timeout=2)
        await runtime.async_send(command, lambda: rig.send(command))
        release_response.set()
        await pending

        await controller.update_after_departure(pause=runtime._pause_robot)
        assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge", f"robot:{command}"]
        assert rig.opened
        assert controller.last_error == "return_context_lost"
        assert controller.held_at_door

    run(exercise())


@pytest.mark.parametrize("error", [TimeoutError, asyncio.CancelledError])
def test_uncertain_manual_return_from_open_door_keeps_passage_held(error):
    runtime, rig = build(state="segment_cleaning", opened=True)
    controller = runtime.controller

    async def charge():
        await rig.send("app_charge")
        raise error

    async def exercise():
        if error is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                await runtime.async_send("app_charge", charge)
        else:
            with pytest.raises(GarageControlError, match="return_command_failed"):
                await runtime.async_send("app_charge", charge)
        await controller.update_after_departure(pause=runtime._pause_robot)
        assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge"]
        assert rig.opened
        assert controller.last_error == "return_command_failed"
        assert controller.held_at_door

    run(exercise())


# --- the cases that must stay untouched --------------------------------------

@pytest.mark.parametrize("opened", [False, True])
def test_a_docked_robot_needs_no_return_command(opened):
    runtime, rig = build(state="charging", docked=True, outside=False,
                         task_active=True, opened=opened)

    run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))

    assert rig.events == []


def test_docked_noop_does_not_discard_existing_cleaning_monitor():
    runtime, rig = build(state="charging", docked=True, opened=True)
    controller = runtime.controller
    controller.task_in_progress = True

    async def exercise():
        sequence = asyncio.create_task(asyncio.Event().wait())
        runtime._sequence_task = sequence
        try:
            await runtime.async_send("app_charge", lambda: rig.send("app_charge"))
            assert runtime._sequence_task is sequence
            assert not sequence.cancelling()
            assert controller.task_in_progress
            assert rig.events == []
        finally:
            sequence.cancel()
            await asyncio.gather(sequence, return_exceptions=True)

    run(exercise())


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("close_allowed", [False, True])
def test_manual_return_finishes_with_normal_close_rules_without_an_old_clean(opened, close_allowed):
    runtime, rig = build(state="idle", opened=opened, task_active=False, trusted_passage=True)
    runtime.controller.hold_at_door("return_context_lost")
    runtime.controller.close_allowed = lambda: close_allowed

    async def exercise():
        sleeping = asyncio.Queue()
        ticks = asyncio.Queue()

        async def wait_for_tick(_delay):
            sleeping.put_nowait(None)
            await ticks.get()

        runtime._sequence_sleep = wait_for_tick
        await runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        sequence = runtime._sequence_task
        assert sequence is not None
        expected = ["robot:app_pause", "open_cover", "robot:app_charge"]
        try:
            await asyncio.wait_for(sleeping.get(), timeout=2)
            assert rig.events == expected

            rig.docked, rig.state = True, "charging"
            await runtime.coordinator.async_refresh()
            sample = runtime.coordinator.garage_status_sample
            sample["request_started_at"] = sample["sampled_at"] - timedelta(seconds=5)
            runtime.observe_status()
            ticks.put_nowait(None)
            await asyncio.wait_for(sleeping.get(), timeout=2)
            assert rig.events == expected

            # A temporary docking with a task still active must leave the way out open.
            await runtime.coordinator.async_refresh()
            runtime.coordinator.garage_status_sample["in_cleaning"] = 1
            runtime.observe_status()
            # Docking is proven but closing still belongs to this return.
            for action in (runtime.async_send("app_start", lambda: rig.send("app_start")),
                           runtime.async_routine(lambda: rig.send("routine"))):
                with pytest.raises(GarageControlError, match="return_continue_required"):
                    await action
            ticks.put_nowait(None)
            await asyncio.wait_for(sleeping.get(), timeout=2)
            assert rig.events == expected

            await runtime.coordinator.async_refresh()
            runtime.observe_status()
            ticks.put_nowait(None)
            await asyncio.wait_for(sequence, timeout=2)
            assert runtime.controller.return_completed
            if close_allowed:
                assert rig.events == [*expected, "close_cover"]
                assert runtime.controller.phase == "idle"
                assert runtime.controller.closed_confirmed()
            else:
                assert rig.events == expected
                assert runtime.controller.phase == "blocked"
                assert runtime.controller.last_error == "close_not_allowed"
        finally:
            if not sequence.done():
                sequence.cancel()
                await asyncio.gather(sequence, return_exceptions=True)

    run(exercise())


def test_stop_revokes_manual_close_even_after_dock_was_seen():
    runtime, rig = build(state="idle", opened=True, task_active=False)

    async def exercise():
        sleeping = asyncio.Event()
        proceed = asyncio.Event()

        async def wait_for_tick(_delay):
            sleeping.set()
            await proceed.wait()

        runtime._sequence_sleep = wait_for_tick
        await runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        sequence = runtime._sequence_task
        assert sequence is not None
        try:
            await asyncio.wait_for(sleeping.wait(), timeout=2)
            rig.docked, rig.state = True, "charging"
            await runtime.coordinator.async_refresh()
            runtime.coordinator.garage_status_sample["in_cleaning"] = 1
            runtime.observe_status()
            assert runtime.controller.return_completed

            runtime.reset()
            await runtime.async_send("app_stop", lambda: rig.send("app_stop"))
            await runtime.coordinator.async_refresh()
            runtime.observe_status()
            proceed.set()
            await asyncio.wait_for(sequence, timeout=2)
            assert rig.events == ["robot:app_pause", "open_cover", "robot:app_charge", "robot:app_stop"]
            assert rig.opened
        finally:
            if not sequence.done():
                sequence.cancel()
                await asyncio.gather(sequence, return_exceptions=True)

    run(exercise())


def test_idle_away_from_dock_cannot_bypass_position_proof():
    runtime, rig = build(state="idle", docked=False, outside=True,
                         task_active=False, opened=False)

    # A missing persisted binding must reject the request before the map RPC.
    runtime.entry.options = {}
    with pytest.raises(GarageControlError, match='geometry_confirmation_changed'):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ["robot:app_pause"]


def test_inside_zone_is_not_proof_of_being_safely_docked():
    """A point inside the zone may still be in front of the closed door."""
    runtime, rig = build(state="cleaning", outside=False, opened=False)
    runtime.entry.options = {}

    with pytest.raises(GarageControlError, match='geometry_confirmation_changed'):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))

    assert "open_cover" not in rig.events
    assert rig.events == ["robot:app_pause"]


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("opened", [False, True])
def test_a_failed_pause_neither_opens_the_door_nor_sends_charge(opened, interrupted):
    """The door can sweep into a moving robot; unconfirmed pause must stop here."""
    runtime, rig = build(state="cleaning", outside=True, opened=opened)
    if interrupted:
        runtime.controller.close_interrupted = True
        runtime.controller.hold_at_door("close_stop_unverified")

    async def no_pause_effect(name, params=None):
        rig.events.append(f"robot:{name}")   # pause "works" but state never changes
        return {"ok": True}

    runtime.coordinator.properties_api.command = NS(send=no_pause_effect)

    with pytest.raises(GarageControlError, match='pause_not_observed'):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ['robot:app_pause']
    assert runtime.controller.held_at_door
    assert runtime.controller.close_interrupted is interrupted
