"""The return trip must open the door and leave it open until the robot is in.

Measured 2026-11-08 14:32-14:34, the first real return after a clean:

    14:32:28  returning_home          the clean is over, robot heads back
    14:32:39  paused                  return pause (correct)
    14:32:39  cover opening           door opens (correct)
    14:33:14  phase = outside         open_door() finished
    14:33:16  cover closing           THE BUG: door shut on a robot still outside
    14:33:50  paused                  and paused again, then nothing

Two things went wrong.

1. ``update_returning()`` ended by setting ``phase = 'outside'``, which is the same
   value the controller uses for "a clean is running beyond the door". The very
   next tick, ``update_after_departure()`` saw "robot outside, door open" and shut
   the door -- on a robot that was driving home through it.

2. The second pause had no matching resume or actionable error.

The same shape appears mid-task: a robot that goes back to charge, empty or wash
during a clean also reports ``returning_home`` while ``task_active`` is still on.
It has to be excluded too, or the door is shut on it for the same reason.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401 - builds the package namespace
from _garage_pkg.garage_door import GarageControlError, GarageController
from garage_verified import allow_close, replay_departure


async def verified_outside():
    """Simulate the position reader confirming the stopped robot is outside."""
    return None


def publish_sample(box, state):
    """Publish a status response only when the scripted robot reports it."""
    box["state"] = state
    box["sample_id"] = time.time()
    box["sample_started_utc"] = box["sample_id"]


def settle_departure(c, box, *, pause=None):
    """Drive two distinct clear samples 15 s apart through update_after_departure."""
    replay_departure(c, lambda: box["now"])
    assert asyncio.run(c.update_after_departure(pause=pause)) is False
    box["now"] += 15.0
    box["sample_id"] += 1.0
    return asyncio.run(c.update_after_departure(pause=pause))


def controller(*, state, docked=False, outside=True, task_active=False,
               opened=False, close_raises=None, resume_raises=None):
    """A controller whose door and robot the test drives explicitly."""
    box = {"opened": opened, "calls": [], "close_raises": close_raises,
           "resume_raises": resume_raises, "now": 0.0, "distance": 2000.0}

    def door():
        # Polarity as deployed: BOTH contacts read 'off' at their own endpoint
        # (measured 2026-10-14). Reading them as a complementary pair makes the
        # evidence layer report endpoint_conflict and nothing moves.
        return {
            "cover_available": True,
            "position": 100 if box["opened"] else 0,
            "open_contact": "off" if box["opened"] else "on",
            "close_contact": "off" if not box["opened"] else "on",
        }

    publish_sample(box, state)
    box["docked"] = docked
    box["outside"] = outside
    box["task_active"] = task_active

    def robot():
        return NS(state=box["state"], docked=box["docked"],
                  outside_danger_zone=box["outside"],
                  position_trusted=True, fresh=True,
                  sample_id=box["sample_id"],
                  sample_started_utc=box["sample_started_utc"],
                  task_active=box.get("task_active", task_active),
                  x=25696.0, y=26500.0)

    async def move(direction):
        if direction == "close" and box["close_raises"] is not None:
            raise GarageControlError(box["close_raises"])
        box["calls"].append(direction)
        box["opened"] = direction == "open"

    async def stop_door():
        box["calls"].append("stop")

    async def instant(delay):
        box["now"] += delay

    c = GarageController(
        binding={"open_source": "contact", "close_source": "contact",
                 "open_contact": "binary_sensor.open",
                 "close_contact": "binary_sensor.closed",
                 "open_contact_state": "off", "close_contact_state": "off",
                 "position_settle_seconds": 0, "contact_settle_seconds": 0,
                 "operation_timeout_seconds": 5, "dock_settle_seconds": 1},
        door_observation=door,
        robot_observation=robot,
        move_door=move,
        close_allowed=lambda: True,
        clock=lambda: box["now"],
        sleep=instant,
        # Test-only trustworthy position source; production V1 cannot prove it.
        passage_clearance=lambda: None,
        departure_distance_mm=lambda: box["distance"],
        stop_door=stop_door,
    )
    c.docked_clearance = lambda: None
    allow_close(c, moving=lambda: "close" in box["calls"] and "stop" not in box["calls"],
                held=lambda: "stop" in box["calls"])
    c.refresh()
    return c, box


# --- the return trip ---------------------------------------------------------

def test_a_returning_robot_is_never_closed_out():
    """THE 14:33:16 BUG, at its narrowest.

    The robot is outside the zone (it is driving home through the doorway) and the
    door is open. `update_after_departure` used to treat that as "the clean went
    out, shut the door". Being on the way back must win.
    """
    c, box = controller(state="returning_home", outside=True, opened=True)
    c.task_in_progress = True

    assert c.robot_outside() is True, "the robot really is outside the zone"
    assert c.is_on_the_way_back() is True

    decided = asyncio.run(c.update_after_departure())
    assert decided is False, "the departure rule must not act on a returning robot"
    assert "close" not in box["calls"], "the door must stay open for it"
    assert box["opened"] is True


@pytest.mark.parametrize("state", ["returning_home", "docking", "going_to_wash_the_mop"])
def test_every_returning_state_is_excluded(state):
    c, box = controller(state=state, outside=True, opened=True, task_active=True)
    c.task_in_progress = True
    assert c.is_on_the_way_back() is True
    assert asyncio.run(c.update_after_departure()) is False
    assert "close" not in box["calls"]


def test_a_mid_task_dock_visit_is_excluded_too():
    """Charging, emptying or washing mid-clean: the task is still running.

    The robot sits on its dock inside the zone here, but the exclusion must not
    depend on which side of the zone it happens to report -- the point is that the
    clean is not finished, so the door is not the departure rule's business.
    """
    c, box = controller(state="charging", docked=True, outside=False,
                        task_active=True, opened=True)
    c.task_in_progress = True
    assert c.is_on_the_way_back() is True
    assert asyncio.run(c.update_after_departure()) is False
    assert "close" not in box["calls"]


def test_a_working_robot_outside_still_closes_the_door():
    """The rule this guards must keep working: a robot cleaning beyond the door.

    Removing the close entirely would be the easy over-correction; it would leave
    the door open for the whole clean.
    """
    c, box = controller(state="cleaning", outside=True, opened=True, task_active=True)
    assert c.is_on_the_way_back() is False

    async def pause():
        box["calls"].append("pause")

    assert settle_departure(c, box, pause=pause) is True
    assert box["calls"] == ["close"]
    assert c.phase == "closed_outside"


def test_a_return_does_not_leave_the_phase_looking_like_an_exit():
    """`phase = 'outside'` is what made the next tick shut the door.

    After a return the controller must not describe itself with the value that
    means "a clean is running beyond the door".
    """
    c, box = controller(state="returning_home", outside=True, opened=False)

    async def fake_pause():
        # `update_returning` requires the pause to be observed before opening.
        publish_sample(box, "paused")

    async def fake_resume():
        box["calls"].append("resume")
        publish_sample(box, "returning_home")

    asyncio.run(c.update_returning(pause=fake_pause, resume=fake_resume))

    assert c.phase != "outside", (
        "the return path must not report the phase that means 'a clean went out'")
    assert "open" in box["calls"]
    assert "resume" in box["calls"]


# --- the unpaired pause ------------------------------------------------------

@pytest.mark.parametrize("reason", ["return_command_failed", "resume_not_observed"])
def test_failed_or_unconfirmed_resume_is_held_even_after_open(reason):
    c, box = controller(state="returning_home")

    async def pause():
        publish_sample(box, "paused")

    async def resume():
        box["calls"].append("resume")
        if reason == "return_command_failed":
            raise RuntimeError("command failed")
        # A successful acknowledgement without a fresh return status.

    with pytest.raises(GarageControlError, match=reason):
        asyncio.run(c.update_returning(pause=pause, resume=resume))
    assert box["calls"] == ["open", "resume"]
    assert c.held_at_door and c.last_error == reason
    assert c.phase == "held_at_door"


def test_the_pause_is_waited_for_rather_than_read_once():
    """THE 15:19:49 BUG: one lagging sample was treated as "pause failed".

    The pause command went out, the robot really stopped, and the status sample in
    hand was the one taken *before* it. The code gave up, never opened the door,
    and left the robot paused outside it.

    The fix is to wait for the pause to show up. The order stays pause -> open ->
    resume, because a door told to move while the robot is still driving is a
    collision.
    """
    c, box = controller(state="returning_home", outside=True, opened=False)

    box["state"] = "returning_home"      # the stale reading
    samples = {"n": 0}
    order = []

    async def pause():
        order.append("pause")

    async def resume():
        order.append("resume")
        publish_sample(box, "returning_home")

    # A delayed status response reports paused on the third poll only.
    original_refresh = c.refresh

    def refresh_and_age():
        original_refresh()
        samples["n"] += 1
        if samples["n"] == 3:
            publish_sample(box, "paused")

    c.refresh = refresh_and_age

    failure = None
    try:
        asyncio.run(c.update_returning(pause=pause, resume=resume))
    except GarageControlError as exc:
        failure = exc.reason

    assert (order, failure) == (["pause", "resume"], None)
    assert box["calls"] == ["open"], "the door opens between pause and resume"
    assert c.phase == "resuming_return"


def test_a_pause_that_never_arrives_neither_opens_nor_resumes():
    """THE HARD RULE: an unconfirmed stop leaves everything where it is.

    No door movement (the robot may still be driving) and no resume (that would
    send it at a door that never opened). The robot waits for a human. Stopping is
    inconvenient; driving into a door is damage, and the two are not exchangeable.
    """
    c, box = controller(state="returning_home", outside=True, opened=False)
    box["state"] = "returning_home"      # never becomes paused

    order = []

    async def pause():
        order.append("pause")

    async def resume():
        order.append("resume")

    with pytest.raises(GarageControlError):
        asyncio.run(c.update_returning(pause=pause, resume=resume))

    assert order == ["pause"], "the robot must not be resumed"
    assert box["calls"] == [], "the door must not move"
    assert c.last_error == "pause_not_observed"
    assert c.phase == "held_at_door"


def test_the_pause_this_integration_commands_does_not_unlatch_the_return():
    """THE 16:16 LOOP: `paused` is not a returning state, so a snapshot lies.

    The real sequence was:

        16:15:37  returning_home
        16:15:40  cover opening
        16:15:42  paused            <- commanded here
        16:16:16  open confirmed
        16:16:17  cover closing     <- the departure rule, 1.4s later
        16:16:19  returning_home
        16:16:23  paused            <- again
        16:16:51  cover opening     <- and round again

    Between the pause and the resume the robot reads `paused`, which is not in
    RETURNING_STATES, so `is_on_the_way_back()` said no and the departure rule shut
    the door it had just opened. The latch is what survives that gap.
    """
    c, box = controller(state="returning_home", outside=True, opened=True)
    c.task_in_progress = True

    # A return has been seen and opened for.
    c.update_returning  # noqa: B018 - the attribute exists
    c.note_return_latched()

    # Now the robot is paused by this integration, and is parked outside the zone.
    box["state"] = "paused"

    c.refresh()
    assert c.is_returning() is False, "paused is genuinely not a returning state"
    assert c.is_on_the_way_back() is True, (
        "but the return is still in progress, so the door must stay open")
    assert asyncio.run(c.update_after_departure()) is False
    assert "close" not in box["calls"]


def test_the_latch_is_released_once_the_robot_is_on_its_dock():
    """Otherwise the door would never be allowed to shut again."""
    c, box = controller(state="returning_home", outside=False, opened=True)
    c.task_in_progress = True
    c.note_return_latched()

    box["state"] = "charging"
    box["docked"] = True
    box["outside"] = False
    box["task_active"] = False

    c.refresh()
    assert c.is_on_the_way_back() is False, (
        "home and idle: the return is over, the door may close")

    asyncio.run(c.sequence_finished())
    assert c.return_completed is True


def test_a_latched_return_stops_the_departure_rule_for_the_whole_trip():
    """Every pause in the trip, not just the first one."""
    c, box = controller(state="returning_home", outside=True, opened=True)
    c.task_in_progress = True
    c.note_return_latched()

    for state in ("paused", "returning_home", "paused", "docking"):
        box["state"] = state
        c.refresh()
        assert c.is_on_the_way_back() is True, state
        assert asyncio.run(c.update_after_departure()) is False, state
    assert "close" not in box["calls"]


def test_latched_return_blocks_even_two_clear_cleaning_frames():
    """Even a stale cleaning state plus convincing geometry cannot revoke a return."""
    c, box = controller(state="cleaning", outside=True, opened=True, task_active=True)
    c.note_return_latched()
    assert settle_departure(c, box) is False
    assert box["calls"] == []


def test_departure_does_not_close_before_15s_or_without_distance():
    """A robot just past the edge or not yet settled must not trigger a close."""
    c, box = controller(state="cleaning", outside=True, opened=True, task_active=True)
    replay_departure(c, lambda: box["now"])
    box["distance"] = 1499.0
    assert asyncio.run(c.update_after_departure()) is False
    box["now"] += 20.0
    box["sample_id"] += 1.0
    assert asyncio.run(c.update_after_departure()) is False
    assert box["calls"] == []
    assert not c.held_at_door

    box["distance"] = 1501.0  # 1 mm uncertainty leaves 1500 mm clear.
    box["sample_id"] += 1.0
    assert asyncio.run(c.update_after_departure()) is False
    box["now"] += 14.9
    box["sample_id"] += 1.0
    assert asyncio.run(c.update_after_departure()) is False
    assert box["calls"] == []
    box["now"] += 0.1
    box["sample_id"] += 1.0
    assert asyncio.run(c.update_after_departure()) is True
    assert box["calls"] == ["close"]


@pytest.mark.parametrize("state", ["returning_home", "docking", "going_to_wash_the_mop"])
def test_return_during_departure_close_aborts_stops_door_and_pauses(state):
    c, box = controller(state="cleaning", outside=True, opened=True, task_active=True)

    async def pause():
        box["calls"].append("pause")
        publish_sample(box, "paused")

    async def slow_close(direction):
        box["calls"].append(direction)
        # Door starts moving (neither open nor closed confirmed), and robot turns back.
        box["state"] = state
        c.door_observation = lambda: {"cover_available": True, "open_contact": "on", "close_contact": "on"}

    c.move_door = slow_close
    assert settle_departure(c, box, pause=pause) is True
    assert box["calls"] == ["close", "stop", "pause"]
    assert c.held_at_door and c.phase == "held_at_door"
    assert c.last_error == "close_aborted_robot_approaching"


@pytest.mark.parametrize("hazard", ["inside_zone", "distance_under_800"])
def test_robot_approaching_door_during_close_aborts_stops_door_and_pauses(hazard):
    c, box = controller(state="cleaning", outside=True, opened=True, task_active=True)

    async def pause():
        box["calls"].append("pause")
        publish_sample(box, "paused")

    async def slow_close(direction):
        box["calls"].append(direction)
        if hazard == "inside_zone":
            box["outside"] = False
        else:
            box["distance"] = 799.0
        c.door_observation = lambda: {"cover_available": True, "open_contact": "on", "close_contact": "on"}

    c.move_door = slow_close
    assert settle_departure(c, box, pause=pause) is True
    assert box["calls"] == ["close", "stop", "pause"]
    assert c.held_at_door and c.last_error == "close_aborted_robot_approaching"


@pytest.mark.parametrize(("contact", "reason"), [
    (None, "feedback_unavailable"),
    ("on", "close_not_confirmed"),
])
def test_missing_close_contact_after_dispatch_holds_through_the_next_tick(contact, reason):
    c, box = controller(state="cleaning", outside=True, opened=True, task_active=True)
    c.binding["operation_timeout_seconds"] = 0

    async def move(direction):
        box["calls"].append(direction)
        c.door_observation = lambda: {"cover_available": True, "open_contact": contact, "close_contact": contact}

    c.move_door = move
    assert settle_departure(c, box) is True
    # Subsequent tick while held must never retry close.
    box["now"] += 20.0
    box["sample_id"] += 1.0
    assert asyncio.run(c.update_after_departure()) is False
    assert box["calls"] == ["close", "stop"]
    assert c.held_at_door and c.phase == "held_at_door"
    assert c.last_error == reason


def test_user_stop_during_departure_close_stops_door_and_holds():
    c, box = controller(state="cleaning", outside=True, opened=True, task_active=True)

    async def move_then_cancel(direction):
        box["calls"].append(direction)
        c.door_observation = lambda: {"cover_available": True, "open_contact": "on", "close_contact": "on"}
        c.cancel_return()

    c.move_door = move_then_cancel
    assert settle_departure(c, box) is True
    assert box["calls"] == ["close", "stop"]
    assert c.held_at_door and c.last_error == "return_context_lost"


@pytest.mark.parametrize("initial", ["returning_home", "going_to_wash_the_mop", "docking"])
def test_every_trip_reopens_once_even_if_open(initial):
    c, box = controller(state=initial, opened=True)
    c.task_in_progress = True

    async def pause():
        box["calls"].append("pause")
        publish_sample(box, "paused")

    async def resume():
        box["calls"].append("resume")
        publish_sample(box, "returning_home")

    async def trip():
        for index in range(2):
            box["docked"] = False
            for state in (initial, "returning_home", "docking", "docking"):
                publish_sample(box, state)
                await c.update_returning(pause=pause, resume=resume)
            assert box["calls"] == ["pause", "open", "resume"] * (index + 1)
            box["docked"] = box["task_active"] = True
            publish_sample(box, "charging")
            c.refresh()
            c.observe_status_sample()
            assert not await c.sequence_finished()

    asyncio.run(trip())


@pytest.mark.parametrize("loss", ["pause", "open_failed", "lost", "cancel"])
def test_already_open_does_not_skip_post_command_checks(loss):
    c, box = controller(state="returning_home", opened=True)
    box["calls"] = []

    async def pause():
        box["calls"].append("pause")
        if loss != "pause":
            publish_sample(box, "paused")

    async def move(direction):
        box["calls"].append(direction)
        if loss == "open_failed":
            raise OSError
        if loss == "cancel":
            c.cancel_return()
        if loss == "lost":
            box["opened"] = False
            box["now"] += 6

    async def tick(delay):
        box["now"] += 1

    c.move_door = move
    c.sleep = tick
    with pytest.raises(GarageControlError):
        asyncio.run(c.update_returning(pause=pause, resume=lambda: pytest.fail("unsafe resume")))
    assert box["calls"] == (["pause"] if loss == "pause" else ["pause", "open"])
    assert c.held_at_door


@pytest.mark.parametrize("loss", ["none", "no_consent", "closed", "cancel", "offline"])
def test_return_timer_is_scoped_to_a_new_accepted_open(loss):
    from _garage_pkg.door_evidence import DoorEvidence
    c, box = controller(state="returning_home")
    c.binding.update(open_source="timed", open_travel_seconds=3, travel_margin_seconds=1,
                     allow_estimated=loss != "no_consent", operation_timeout_seconds=8)
    c.binding.pop("open_contact")
    c.evidence = DoorEvidence(c.binding)
    initial = c.door_observation
    c.door_observation = lambda: dict(initial(), open_contact=None,
                                      cover_available=loss != "offline" or box["now"] < 12)

    async def pause():
        box["calls"].append("pause")
        publish_sample(box, "paused")

    async def move(direction):
        box["calls"].append(direction)
        box["now"] = 10
        box["opened"] = loss != "closed"

    async def tick(delay):
        box["now"] += 1
        if loss == "cancel":
            c.cancel_return()

    async def resume():
        box["calls"].append("resume")
        assert box["now"] >= 14
        assert not c.open_confirmed()
        publish_sample(box, "returning_home")

    c.move_door, c.sleep = move, tick
    if loss == "none":
        asyncio.run(c.update_returning(pause=pause, resume=resume))
        assert box["calls"] == ["pause", "open", "resume"]
    else:
        with pytest.raises(GarageControlError):
            asyncio.run(c.update_returning(pause=pause, resume=resume))
        assert "resume" not in box["calls"] and c.held_at_door


@pytest.mark.parametrize('during_resume', [True, False])
def test_loss_after_release_pauses_once_and_holds(during_resume):
    c, box = controller(state="returning_home", opened=False)
    async def pause():
        box["calls"].append("pause")
        publish_sample(box, "paused")

    async def resume():
        box["calls"].append("resume")
        publish_sample(box, "returning_home")
        if during_resume:
            box["opened"] = False

    async def run():
        with pytest.raises(GarageControlError):
            await c.update_returning(pause=pause, resume=resume)
            box["opened"] = False
            publish_sample(box, "docking")
            await c.update_returning(pause=pause, resume=resume)
        assert c.held_at_door
        box["opened"] = True
        await c.update_returning(pause=pause, resume=resume)
        assert box["calls"] == ["pause", "open", "resume", "pause"]

    asyncio.run(run())


def test_close_push_triggers_pause_before_stop_acknowledgement():
    c, box = controller(state="cleaning", opened=True, task_active=True)
    async def pause():
        box["calls"].append("pause")
        publish_sample(box, "paused")

    async def close(direction):
        box["calls"].append(direction)
        c.observe_live_status("returning_home", 0)
        c.observe_live_status("cleaning", 0)
        box["opened"] = False

    async def stop():
        box["calls"].append("stop")
        for _ in range(3):
            await asyncio.sleep(0)
        box["calls"].append("ack")

    c.stop_door = stop
    c.move_door = close
    settle_departure(c, box, pause=pause)
    assert box["calls"] == ["close", "stop", "pause", "ack"]
    assert c.held_at_door


