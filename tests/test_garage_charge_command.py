"""Pressing "return to base" during a clean must not aim the robot at a shut door.

The household presses it from Home Assistant. `vacuum.return_to_base` sends
`app_charge`, which the garage runtime used to forward untouched. That is correct
for a docked or idle robot, and wrong in the one case that matters: a clean is
running, the robot is beyond the door, and the departure rule has already shut it.
Nothing opened it again, so the robot drove at a closed door.

The chosen behaviour (2026-11-08) is the careful one:

    pause -> open, confirmed -> send app_charge

The pause is not about the door. A robot already on its way home may be metres
away and would turn back; stopping it first means nothing moves while the door
does. Once the way is clear it is released.

Everything else keeps the old behaviour, because a command sent late is a
different bug from a command sent into a shut door.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401 - builds the package namespace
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

    async def send(self, name, params=None):
        self.events.append(f"robot:{name}")
        if name == 'app_pause':
            self.state = 'paused'
        return {"ok": True}


def build(*, state="cleaning", docked=False, outside=True, task_active=True,
          opened=False, trusted_passage=False):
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
    coordinator.config_entry.options = {"garage_bindings": {"robot": dict(binding)}}
    ticks = {"n": 0}

    def clock():
        ticks["n"] += 1
        return float(ticks["n"]) * 0.5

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

    run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))

    assert "robot:app_pause" in rig.events, (
        "the robot must be stopped before anything else moves")
    assert "open_cover" in rig.events
    pause_at = next(i for i, e in enumerate(rig.events) if "pause" in e)
    open_at = rig.events.index("open_cover")
    charge_at = rig.events.index("robot:app_charge")
    assert pause_at < open_at < charge_at, (
        f"order must be pause -> open -> charge, got {rig.events}")


def test_the_command_is_never_sent_while_the_door_cannot_open():
    """Refusing beats driving the robot into a door that would not budge."""
    runtime, rig = build(state="cleaning", outside=True, opened=False, trusted_passage=True)

    async def door_stays_closed(direction):
        rig.events.append(f"door:{direction}")

    runtime.controller.move_door = door_stays_closed
    with pytest.raises(GarageControlError, match="open_not_confirmed"):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ["robot:app_pause", "door:open"]
    assert not runtime.controller.is_on_the_way_back()


@pytest.mark.parametrize("already_open", [False, True])
def test_manual_return_keeps_the_door_open_until_docked(already_open):
    runtime, rig = build(state="segment_cleaning", opened=already_open, trusted_passage=True)
    controller = runtime.controller
    controller.task_in_progress = True

    async def exercise():
        await runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        expected = ["robot:app_charge"] if already_open else [
            "robot:app_pause", "open_cover", "robot:app_charge",
        ]
        # The return RPC has been accepted, but the sample still says cleaning or paused.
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


def test_manual_return_takes_over_a_held_return_until_a_new_dock_observation():
    runtime, rig = build(state="idle", opened=True, task_active=False)
    controller = runtime.controller
    controller.task_in_progress = True
    controller.note_return_latched()
    controller.hold_at_door("return_context_lost")

    async def exercise():
        await runtime.async_send("app_charge", lambda: rig.send("app_charge"))
        assert not controller.held_at_door
        assert rig.events == ["robot:app_charge"]
        await controller.update_after_departure(pause=runtime._pause_robot)
        assert not await controller.sequence_finished()
        with pytest.raises(GarageControlError, match="return_continue_required"):
            await runtime.async_request_close()

        # A poll initiated before dispatch completes after it.
        rig.docked, rig.state = True, "charging"
        await runtime.coordinator.async_refresh()
        sample = runtime.coordinator.garage_status_sample
        sample["request_started_at"] = sample["sampled_at"] - timedelta(seconds=5)
        runtime.observe_status()
        assert not await controller.sequence_finished()
        assert rig.events == ["robot:app_charge"]

        await runtime.coordinator.async_refresh()
        runtime.observe_status()
        assert await controller.sequence_finished()
        assert rig.events == ["robot:app_charge", "close_cover"]

    run(exercise())


@pytest.mark.parametrize("clearance", [None, "robot_in_door_sweep", "geometry_confirmation_changed"])
def test_held_manual_return_with_closed_door_requires_a_new_passage_check(clearance):
    runtime, rig = build(state="idle", opened=False, trusted_passage=True)
    controller = runtime.controller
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
    assert rig.events == []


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
            expected = ["robot:app_pause", "magnet:endpoint"]
            if transition == "closing":
                expected.append("open_cover")
            assert rig.events == [*expected, "robot:app_charge"]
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
        await opening.wait()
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
        assert rig.events == ["robot:app_charge"]

    run(exercise())


def test_full_open_from_an_old_door_binding_cannot_authorize_manual_return():
    runtime, rig = build(state="idle", opened=True)
    runtime.entry.options = {"garage_bindings": {"robot": {**runtime.binding, "cover_entity_id": "cover.other"}}}
    with pytest.raises(GarageControlError, match="geometry_confirmation_changed"):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == []


def test_replaced_cleaning_stage_fails_even_if_manual_return_docks():
    runtime, rig = build(state="idle", opened=True, task_active=False)

    async def exercise():
        started = asyncio.Event()

        async def clean():
            await rig.send("app_segment_clean")
            rig.state, rig.task_active = "segment_cleaning", True
            await runtime.coordinator.async_refresh()
            started.set()

        stage = asyncio.create_task(runtime.async_start_stage({"command": "app_segment_clean"}, clean))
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
        assert rig.events == ["robot:app_charge"]
        assert rig.opened
        assert controller.last_error == "return_command_failed"
        assert controller.held_at_door

    run(exercise())


# --- the cases that must stay untouched --------------------------------------

def test_a_docked_robot_needs_no_return_command():
    runtime, rig = build(state="charging", docked=True, outside=False,
                         task_active=True, opened=False)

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
        expected = ["robot:app_charge"] if opened else ["robot:app_pause", "open_cover", "robot:app_charge"]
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
            assert rig.events == ["robot:app_charge", "robot:app_stop"]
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


def test_a_failed_pause_neither_opens_the_door_nor_sends_charge():
    """The door can sweep into a moving robot; unconfirmed pause must stop here."""
    runtime, rig = build(state="cleaning", outside=True, opened=False)

    async def no_pause_effect(name, params=None):
        rig.events.append(f"robot:{name}")   # pause "works" but state never changes
        return {"ok": True}

    runtime.coordinator.properties_api.command = NS(send=no_pause_effect)

    with pytest.raises(GarageControlError, match='pause_not_observed'):
        run(runtime.async_send("app_charge", lambda: rig.send("app_charge")))
    assert rig.events == ['robot:app_pause']
