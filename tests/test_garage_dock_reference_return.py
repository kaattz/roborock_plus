"""Replay the November 22 map change at safe, unsafe and uncertain positions."""
import asyncio
from types import SimpleNamespace

import pytest

from test_door_sweep_display_return import render, use_map
from test_door_sweep_map_reference import WALLS, frame, image_block, position_block
from test_garage_post_pause_map import setup, confirm_map
from _garage_pkg.garage_door import GarageControlError


PARKED = (25695, 28167)
SAVED_DOCK = (25698, 28355)
CURRENT_DOCK = (25697, 28344)


def sample(point, dock=CURRENT_DOCK, index=2498, extra_dock=False):
    walls = {(x + 514, y + 563) for x, y in WALLS}
    return frame(image_block(walls, left=449, top=498, width=131, height=131),
                 position_block(1, (*dock, 0)), position_block(8, (*point, 0)),
                 *((position_block(1, (*SAVED_DOCK, 0)),) if extra_dock else ()), index=index)


def reviewed_garage(monkeypatch, *, saved_at=123):
    state = setup(monkeypatch)
    state.runtime._zone_provider = lambda: SimpleNamespace(min_x=PARKED[0]-3000, max_x=PARKED[0]+3000,
                                                          min_y=PARKED[1]-3000, max_y=PARKED[1]+3000)
    at_save = sample(PARKED, SAVED_DOCK, 2491)
    confirm_map(state, at_save, render(at_save, 4, 0), PARKED, map_added_at=saved_at)
    return state


@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
@pytest.mark.parametrize("current_save", [1795312687, 1795314624], ids=["same_save", "later_save"])
@pytest.mark.parametrize("scenario,reason", [
    ("clear", None), ("inside", "robot_in_door_sweep"), ("near", None),
    ("cached_near", None), ("reply_near", None),
    ("opening_near", None),
    ("large_drift", None), ("duplicate_dock", "position_unverifiable"),
    ("converter_dock_mismatch", None),
])
def test_reconfirmed_return_uses_fixed_door_despite_marker_drift(monkeypatch, manual, current_save, scenario, reason):
    state = reviewed_garage(monkeypatch, saved_at=1795312687)
    runtime = state.runtime
    runtime.coordinator.properties_api.maps.current_map_info.add_time = current_save
    # In this fixture the original (already padded) outer boundary is 1600 mm.
    distance = 1100 if scenario == "inside" else 1610 if "near" in scenario else 2000
    point = (PARKED[0] + distance, PARKED[1])
    reply_dock = ((SAVED_DOCK[0]+100, SAVED_DOCK[1]) if scenario == "large_drift"
                  else SAVED_DOCK if scenario in ("cached_near", "opening_near") else CURRENT_DOCK)
    cache = sample(point, SAVED_DOCK if scenario in ("reply_near", "opening_near") else CURRENT_DOCK)
    use_map(state, cache, 2, 90)
    state.response_bytes = sample(point, reply_dock, extra_dock=scenario == "duplicate_dock")
    state.response_map = render(state.response_bytes, 2, 90)
    if scenario == "converter_dock_mismatch":
        state.response_map.charger.x += 1
    if scenario == "opening_near":
        move = runtime.controller.move_door
        async def open_and_refresh(direction):
            await move(direction)
            use_map(state, sample(point), 2, 90)
        runtime.controller.move_door = open_and_refresh

    async def run():
        if manual:
            await runtime.async_send("app_charge", lambda: state.robot.send("app_charge"))
        else:
            await runtime._handle_return()
    if reason and manual:
        with pytest.raises(GarageControlError, match=reason):
            asyncio.run(run())
    else:
        asyncio.run(run())
    events = ["robot:app_pause"]
    if not reason:
        events.extend(["open_cover", "robot:app_charge" if manual else "robot:app_resume"])
    assert state.robot.events == events
    assert runtime.controller.held_at_door is bool(reason)
    if reason:
        assert runtime.controller.last_error == reason


def test_ha_dock_takes_over_a_held_return_and_rechecks_new_frame(monkeypatch):
    state = reviewed_garage(monkeypatch)
    runtime = state.runtime
    async def exercise():
        use_map(state, sample((PARKED[0]+1599, PARKED[1])), 2, 90)
        await runtime._handle_return()
        assert runtime.controller.held_at_door
        assert state.robot.events == ["robot:app_pause"]
        # A manual request must prove safety again, even though the previous
        # paused response was valid and had the same native coordinate system.
        use_map(state, sample((PARKED[0]+2000, PARKED[1])), 2, 90)
        await runtime.async_send("app_charge", lambda: state.robot.send("app_charge"))

    asyncio.run(exercise())
    assert len(state.calls) == 2
    assert state.robot.events[-2:] == ["open_cover", "robot:app_charge"]
    assert not runtime.controller.held_at_door


@pytest.mark.parametrize("missing", ["saved", "current"])
def test_missing_map_generation_keeps_return_paused(monkeypatch, missing):
    state = reviewed_garage(monkeypatch)
    use_map(state, sample((PARKED[0]+2000, PARKED[1])), 4, 0)
    if missing == "saved":
        state.record["map_reference"]["map_added_at"] = None
    else:
        state.runtime.coordinator.properties_api.maps.current_map_info.add_time = None
    asyncio.run(state.runtime._handle_return())
    assert state.runtime.controller.last_error == "map_reference_generation_unverified"
    assert state.robot.events == ["robot:app_pause"]


@pytest.mark.parametrize('when', ['before_return', 'reading_map', 'opening'])
def test_return_rejects_older_map_or_a_save_during_passage(monkeypatch, when):
    state = reviewed_garage(monkeypatch)
    runtime = state.runtime
    info = runtime.coordinator.properties_api.maps.current_map_info
    use_map(state, sample((PARKED[0]+2000, PARKED[1])), 4, 0)
    if when == 'before_return':
        info.add_time -= 1
    elif when == 'reading_map':
        async def change_save():
            info.add_time += 1
        state.before_response = change_save
    else:
        move = runtime.controller.move_door
        async def change_while_opening(direction):
            await move(direction)
            info.add_time += 1
        runtime.controller.move_door = change_while_opening
    asyncio.run(runtime._handle_return())
    expected = ['robot:app_pause', 'open_cover'] if when == 'opening' else ['robot:app_pause']
    assert state.robot.events == expected
    assert runtime.controller.last_error == 'map_reference_generation_changed'


@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
@pytest.mark.parametrize("margin,distance,allowed", [(50, 224, False), (50, 225, False),
                                                    (50, 226, True), (60, 226, False)])
def test_return_counts_configured_margin_once(monkeypatch, manual, margin, distance, allowed):
    rig = reviewed_garage(monkeypatch)
    rt = rig.runtime
    for binding in (rt.binding, rt.controller.binding, rt.entry.options["garage_bindings"]["robot"]):
        binding.update(door_type="swing_single", door_width_mm=600, door_leaf_width_mm=600,
                       door_hinge_side="left", door_sweep_side="outside",
                       robot_diameter_mm=350, parked_body_to_door_gap_mm=80, safety_margin_mm=margin)
    approved = sample(PARKED, SAVED_DOCK)
    confirm_map(rig, approved, render(approved, 4, 0), PARKED)
    # At heading +X the fully open leaf tip is 175+80+600 forward, 300 left.
    point = (PARKED[0]+855+distance, PARKED[1]+300)
    use_map(rig, sample(point, (SAVED_DOCK[0]+100, SAVED_DOCK[1])), 2, 90)
    if manual:
        command = rt.async_send("app_charge", lambda: rig.robot.send("app_charge"))
        if allowed:
            asyncio.run(command)
        else:
            with pytest.raises(GarageControlError, match="robot_in_door_sweep"):
                asyncio.run(command)
    else:
        asyncio.run(rt._handle_return())
    expected = ["robot:app_pause"]
    if allowed:
        expected += ["open_cover", "robot:app_charge" if manual else "robot:app_resume"]
    assert rig.robot.events == expected
    assert len(rig.calls) == 1
    assert rt.controller.held_at_door is not allowed
    if not allowed:
        assert rt.controller.last_error == "robot_in_door_sweep"
