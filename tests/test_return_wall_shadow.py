"""Verify door + 4-quadrant wall IoU, charger coarse guard, and PATH approach protection."""

import asyncio
from copy import deepcopy
from math import cos, floor, radians, sin
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401
from _garage_pkg import return_wall_shadow as shadow
from _garage_pkg.door_sweep_map_reference import build_wall_reference
from _garage_pkg.garage_door import GarageControlError
from test_door_sweep_map_reference import WALLS, frame, image_block, path_block, position_block
from test_garage_post_pause_map import confirm_map, response_frame, setup


def anchors():
    """Return asymmetric wall features covering all four quadrants plus local door walls."""
    walls = set(WALLS)
    for x, y, dx, dy in (
        (-80, -40, 18, 12), (-40, -80, -16, 13),
        (40, -80, 15, -14), (80, -40, -15, -15),
        (-80, 40, -17, -11), (-40, 80, 12, -19),
        (40, 80, -14, 16), (80, 40, 19, 16),
    ):
        walls.update((x + i, y) for i in range(min(0, dx), max(0, dx) + 1))
        walls.update((x, y + j) for j in range(min(0, dy), max(0, dy) + 1))
    return walls


def _closed_door_walls(walls):
    return walls | {(x, -15) for x in range(-10, 8)}


def _walls_with_distributed_loss(walls):
    quadrants = shadow._split_quadrants(walls - WALLS, 0, 0)
    return WALLS | {wall for quadrant in quadrants for i, wall in enumerate(sorted(quadrant)) if i % 5 != 0}


def _deformed_quadrant(walls):
    return {(x + 2, y) if x <= -60 and y < -25 else (x, y) for x, y in walls}


def sample(walls, point=(2000, 0), *, charger=(0, 0), left=-160, bottom=-160, width=321, height=321, path=None):
    blocks = [
        image_block(walls, left=left, top=bottom, width=width, height=height),
        position_block(1, charger),
        position_block(8, point),
    ]
    if path is not None:
        blocks.append(path_block(path))
    return frame(*blocks)


@pytest.fixture
def wall_frames():
    walls = anchors()
    old = sample(walls)
    zone = {"min_x": -1000, "min_y": -1000, "max_x": 1000, "max_y": 1000}
    map_ref = {"map_flag": 0, "map_added_at": 123,
               "walls": build_wall_reference(old, {"x": 0, "y": 0}, zone)}
    confirmation = {
        "revision": "a" * 64,
        "parked_position": {"x": 0, "y": 0},
        "reviewed_dock": {"x": 0.0, "y": 0.0},
        "map_reference": map_ref,
    }
    return walls, old, confirmation


def test_small_local_edit_and_minor_dock_drift_pass_while_shift_and_rotation_fail(wall_frames):
    walls, old, confirmation = wall_frames
    ref = shadow.build_reference(old, confirmation)
    assert ref["format"] == 2

    local_edit = walls | {(4, 10), (4, 11)}
    check = shadow.verify_return_walls(sample(local_edit, charger=(60, -40)), ref, confirmation)
    assert check.door_iou == pytest.approx(len(WALLS) / (len(WALLS) + 2))
    assert check.global_iou >= shadow.MIN_GLOBAL_IOU
    assert check.min_quadrant_iou >= shadow.MIN_QUADRANT_IOU
    assert check.dock_drift_mm == pytest.approx(72.111, abs=0.1)

    with pytest.raises(ValueError, match="^wall_alignment_mismatch$"):
        shadow.verify_return_walls(sample({(x + 1, y) for x, y in local_edit}), ref, confirmation)

    angle = radians(2)
    rotated = {
        (floor((x + 0.5) * cos(angle) - (y + 0.5) * sin(angle)),
         floor((x + 0.5) * sin(angle) + (y + 0.5) * cos(angle)))
        for x, y in local_edit
    }
    with pytest.raises(ValueError, match="wall_alignment_mismatch|quadrant_wall_mismatch"):
        shadow.verify_return_walls(sample(rotated), ref, confirmation)


def test_local_non_rigid_quadrant_deformation_is_rejected(wall_frames):
    walls, old, confirmation = wall_frames
    ref = shadow.build_reference(old, confirmation)
    # Shift one SW anchor cluster (global IoU stays >= 0.85, SW quadrant drops below 0.78).
    deformed = _deformed_quadrant(walls)
    with pytest.raises(ValueError, match="quadrant_wall_mismatch"):
        shadow.verify_return_walls(sample(deformed), ref, confirmation)


def test_coarse_dock_drift_blocks_large_shift_and_off_center_flip(wall_frames):
    walls, old, confirmation = wall_frames
    ref = shadow.build_reference(old, confirmation)
    assert shadow.verify_return_walls(sample(walls, charger=(200, 0)), ref, confirmation).dock_drift_mm == 200.0
    with pytest.raises(ValueError, match="dock_drift_too_large"):
        shadow.verify_return_walls(sample(walls, charger=(201, 0)), ref, confirmation)
    # Missing charger block must also fail closed.
    no_charger = frame(image_block(walls, left=-160, top=-160, width=321, height=321), position_block(8, (2000, 0)))
    with pytest.raises(ValueError, match="map_reference_unavailable"):
        shadow.verify_return_walls(no_charger, ref, confirmation)


def test_confirmation_rejects_symmetric_or_under_covered_floor():
    outer = anchors() - WALLS
    # 180-degree symmetric floor around parked position.
    symmetric = WALLS | outer | {(-x, -y) for x, y in outer}
    parked = {"x": 25, "y": 25}
    zone = {"min_x": -1000, "min_y": -1000, "max_x": 1000, "max_y": 1000}
    baseline = sample(symmetric, charger=(25, 25))
    confirmation = {
        "revision": "a" * 64,
        "parked_position": parked,
        "reviewed_dock": {"x": 25.0, "y": 25.0},
        "map_reference": {"walls": build_wall_reference(baseline, parked, zone)},
    }
    with pytest.raises(ValueError, match="wall_pattern_ambiguous"):
        shadow.build_reference(baseline, confirmation)

    # Fewer than 3 populated quadrants must be rejected at confirmation time.
    two_quadrants = WALLS | {(x, y) for x, y in outer if x >= 0 and y >= 0}
    sparse = sample(two_quadrants, charger=(0, 0))
    sparse_conf = {
        "revision": "a" * 64,
        "parked_position": {"x": 0, "y": 0},
        "reviewed_dock": {"x": 0.0, "y": 0.0},
        "map_reference": {"walls": build_wall_reference(sparse, {"x": 0, "y": 0}, zone)},
    }
    with pytest.raises(ValueError, match="insufficient_anchors"):
        shadow.build_reference(sparse, sparse_conf)


def test_invalid_tampered_or_mismatched_reference_fails_closed(wall_frames):
    walls, old, confirmation = wall_frames
    ref = shadow.build_reference(old, confirmation)
    with pytest.raises(ValueError, match="reference_changed"):
        shadow.verify_return_walls(old, ref, {**confirmation, "revision": "b" * 64})
    with pytest.raises(ValueError, match="reference_changed"):
        shadow.verify_return_walls(old, ref, {**confirmation, "reviewed_dock": {"x": 50.0, "y": 0.0}})
    with pytest.raises(ValueError, match="anchor_coverage"):
        shadow.verify_return_walls(sample(walls, left=-55, width=216), ref, confirmation)
    with pytest.raises(ValueError, match="baseline_walls_changed"):
        shadow.build_reference(sample(walls | {(4, 10)}), confirmation)
    with pytest.raises(ValueError, match="baseline_dock_changed"):
        shadow.build_reference(sample(walls, charger=(50, 0)), confirmation)

    bad_format = {**ref, "format": 1}
    with pytest.raises(ValueError, match="reference_invalid"):
        shadow.verify_return_walls(old, bad_format, confirmation)

    tampered_walls = {**ref, "walls_z": "not-base64!!!"}
    with pytest.raises(ValueError, match="reference_invalid"):
        shadow.verify_return_walls(old, tampered_walls, confirmation)

    # Re-encode walls with a modified door cell -> digest check must catch tampering.
    altered = walls | {(4, 10)}
    tampered_door = {**ref, "walls_z": shadow._encode_walls(altered, ref["bounds"])}
    with pytest.raises(ValueError, match="local_wall_baseline_invalid"):
        shadow.verify_return_walls(sample(altered), tampered_door, confirmation)


def test_legacy_confirmation_without_embedded_reference_returns_none(caplog):
    caplog.set_level("INFO", logger=shadow.__name__)
    assert shadow.return_passage_uncertainty("manual", {}, b"", "matched") is None
    assert "result=legacy_reference" in caplog.text


def test_embedded_reference_logs_alignment_metrics(caplog, wall_frames):
    walls, old, confirmation = wall_frames
    confirmed = {**confirmation, "return_wall_reference": shadow.build_reference(old, confirmation)}
    response = sample(walls | {(4, 10)})
    caplog.set_level("INFO", logger=shadow.__name__)
    padding = shadow.return_passage_uncertainty("manual", confirmed, response, "map_reference_walls_changed")
    assert padding == shadow.BASE_EXTRA_UNCERTAINTY_MM == 200.0
    assert "entry=manual strict=map_reference_walls_changed result=aligned" in caplog.text


@pytest.mark.parametrize(("alter_walls", "charger", "reason", "metrics"), [
    (_closed_door_walls, (250, 0), "dock_drift_too_large",
     "door_iou=0.625(30/48/30) global_iou=0.940 min_q_iou=0.887 dock_drift_mm=250.0"),
    (_walls_with_distributed_loss, (0, 0), "wall_alignment_mismatch",
     "door_iou=1.000(30/30/30) global_iou=0.811 min_q_iou=0.794 dock_drift_mm=0.0"),
    (_deformed_quadrant, (0, 0), "quadrant_wall_mismatch",
     "door_iou=1.000(30/30/30) global_iou=0.905 min_q_iou=0.705 dock_drift_mm=0.0"),
], ids=["dock", "global", "quadrant"])
def test_wall_hold_logs_the_actual_measurements(caplog, wall_frames, alter_walls, charger, reason, metrics):
    walls, old, confirmation = wall_frames
    confirmed = {**confirmation, "passage_reference_version": 2,
                 "return_wall_reference": shadow.build_reference(old, confirmation)}
    observed = sample(alter_walls(walls), charger=charger)
    caplog.set_level("INFO", logger=shadow.__name__)

    with pytest.raises(ValueError, match="^map_reference_walls_changed$") as held:
        shadow.return_passage_uncertainty("automatic", confirmed, observed, "map_reference_walls_changed")

    assert isinstance(held.value.__cause__, ValueError)
    assert str(held.value.__cause__) == reason
    assert caplog.messages == [
        f"Return wall check: entry=automatic strict=map_reference_walls_changed result=held reason={reason} {metrics}"
    ]


def test_executor_failure_keeps_return_paused(monkeypatch):
    rig = setup(monkeypatch)
    hass = rig.runtime.hass

    def offline_executor(*_):
        raise RuntimeError("executor unavailable")

    monkeypatch.setattr(hass, "async_add_executor_job", offline_executor, raising=False)
    asyncio.run(rig.runtime._handle_return())
    assert rig.runtime.controller.last_error == "position_unverifiable"
    assert rig.robot.events == ["robot:app_pause"]


def test_manual_takeover_during_an_automatic_read_does_not_check_the_old_frame(monkeypatch):
    rig = setup(monkeypatch)
    runtime = rig.runtime
    rig.response_bytes = response_frame((2000, 0), walls=WALLS | {(4, 10)})
    jobs = []
    monkeypatch.setattr(runtime.hass, "async_add_executor_job", lambda *args: jobs.append(args), raising=False)

    async def take_over():
        runtime._manual_return_pending = True
        runtime.controller.cancel_return()

    rig.before_response = take_over
    asyncio.run(runtime._handle_return())
    assert rig.robot.events == ["robot:app_pause"]
    assert len(rig.calls) == 1
    assert jobs == []


def test_losing_pause_while_checking_walls_does_not_open(monkeypatch):
    rig = setup(monkeypatch)
    runtime = rig.runtime

    async def check(*_):
        rig.robot.state = "returning_home"
        await runtime.coordinator.async_refresh()
        return None

    runtime.hass.async_add_executor_job = check
    asyncio.run(runtime._handle_return())
    assert rig.robot.events == ["robot:app_pause"]
    assert runtime.controller.last_error == "return_robot_moved"


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("strict_mismatch", [False, True])
def test_runtime_passes_the_active_reply_to_wall_check(monkeypatch, manual, strict_mismatch):
    rig = setup(monkeypatch)
    if strict_mismatch:
        rig.response_bytes = response_frame((2000, 0), walls=WALLS | {(4, 10)})
    jobs = []

    async def check(*args):
        jobs.append(args)
        return args[0](*args[1:])

    monkeypatch.setattr(rig.runtime.hass, "async_add_executor_job", check)
    if manual:
        request = rig.runtime.async_send("app_charge", lambda: rig.robot.send("app_charge"))
        asyncio.run(request)
    else:
        asyncio.run(rig.runtime._handle_return())
    assert len(rig.calls) == len(jobs) == 1
    submitted = jobs[0]
    assert submitted[0] is shadow.return_passage_uncertainty
    assert submitted[1] == ("manual" if manual else "automatic")
    assert submitted[3] is rig.response_bytes
    assert submitted[4] == ("map_reference_walls_changed" if strict_mismatch else "matched")
    expected = ["robot:app_pause", "open_cover", "robot:app_charge" if manual else "robot:app_resume"]
    assert rig.robot.events == expected


@pytest.mark.parametrize("manual", [False, True])
def test_wall_difference_never_substitutes_for_open_feedback(monkeypatch, manual):
    rig = setup(monkeypatch)
    rig.response_bytes = response_frame((2000, 0), walls=set())

    async def unconfirmed_open(direction):
        rig.robot.events.append(direction)
        raise GarageControlError("open_not_confirmed")

    rig.runtime.controller.move_door = unconfirmed_open
    if manual:
        with pytest.raises(GarageControlError, match="open_not_confirmed"):
            asyncio.run(rig.runtime.async_send("app_charge", lambda: rig.robot.send("app_charge")))
    else:
        asyncio.run(rig.runtime._handle_return())
    assert rig.robot.events == ["robot:app_pause", "open"]
    assert rig.runtime.controller.held_at_door


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("drift", [200, 201])
def test_v3_without_extended_reference_checks_dock_even_when_walls_change(monkeypatch, manual, drift):
    rig = setup(monkeypatch)
    rig.response_bytes = response_frame((2000, 0), charger=(drift, 0), walls=set())
    assert "return_wall_reference" not in rig.record
    if manual:
        action = rig.runtime.async_send("app_charge", lambda: rig.robot.send("app_charge"))
        if drift > 200:
            with pytest.raises(GarageControlError, match="position_unverifiable"):
                asyncio.run(action)
        else:
            asyncio.run(action)
    else:
        asyncio.run(rig.runtime._handle_return())
    if drift > 200:
        assert rig.robot.events == ["robot:app_pause"]
        assert rig.runtime.controller.last_error == "position_unverifiable"
    else:
        assert rig.robot.events == ["robot:app_pause", "open_cover", "robot:app_charge" if manual else "robot:app_resume"]


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("case,point,path,reason", [
    # Sweep edge at x = 1600 (parked=10000 -> door center=11000, leaf=600 -> sweep x<=11600, radius=200 => 11800;
    # wait: parked=(10000,10000) keeps PATH coordinates positive (<HH)!
    # With binding() robot_diameter=350 (r=175), safety_margin=50 => radius=225;
    # parked_body_to_door_gap_mm=850 => dock_to_door=1025, leaf=350 (or check setup()).
    # Let's compute exact distances dynamically below, using symbolic offsets from sweep boundary!
    ("away_past_base", "base+30", "away", None),
    ("away_inside_base", "base-10", "away", "robot_in_door_sweep"),
    ("approaching_inside_350", "base+100", "approach", "robot_in_door_sweep"),
    ("approaching_past_350", "approach+30", "approach", None),
    ("no_path_inside_350", "base+100", None, "robot_in_door_sweep"),
    ("no_path_past_350", "approach+30", None, None),
    ("path_gap_too_large", "approach+30", "gap_450", "position_unverifiable"),
    ("malformed_path", "approach+30", "malformed", "position_unverifiable"),
    ("quadrant_deformed", "away_far", "away", None),
    ("dock_drift_too_large", "away_far", "away", "position_unverifiable"),
    ("closed_door_local_walls", "away_far", "away", None),
    ("global_wall_mismatch", "away_far", "away", None),
    ("shifted_outer_exact_door", "away_far", "away", None),
    ("tampered_reference", "away_far", "away", "geometry_confirmation_changed"),
    ("wrong_confirmation", "away_far", "away", "geometry_confirmation_changed"),
    ("missing_reference_on_edit", "away_far", "away", None),
    ("no_walls", "away_far", "away", None),
    ("no_walls", "base+100", "approach", "robot_in_door_sweep"),
    ("no_walls", "away_far", "gap_450", "position_unverifiable"),
    ("no_walls_drift", "away_far", "away", "position_unverifiable"),
    ("no_walls_no_dock", "away_far", "away", "position_unverifiable"),
])
def test_boundary_uses_reviewed_walls_and_path_on_both_return_entries(monkeypatch, caplog, manual, case, point, path, reason):
    caplog.set_level("INFO", logger=shadow.__name__)
    parked = (0, 0)
    base_walls = anchors()
    door_walls = set(WALLS)

    rig = setup(monkeypatch, point=(2200, 0), parked=parked, charger=parked)
    rig.runtime._zone_provider = lambda: NS(min_x=-2500, max_x=2500, min_y=-2500, max_y=2500)
    baseline = sample(base_walls, (2200, 0), charger=parked)
    confirm_map(rig, baseline, rig.response_map, parked)
    sweep = rig.runtime._confirmed_return_sweep(rig.record)
    edge_x = int(round(sweep._center[0] + max(part.support(0, 1) for part in sweep._parts)))
    rad = int(round(sweep.radius_mm))
    offsets = {
        "base-10": edge_x + rad + int(shadow.BASE_EXTRA_UNCERTAINTY_MM) - 10,
        "base+30": edge_x + rad + int(shadow.BASE_EXTRA_UNCERTAINTY_MM) + 30,
        "base+100": edge_x + rad + int(shadow.BASE_EXTRA_UNCERTAINTY_MM) + 100,
        "approach+30": edge_x + rad + int(shadow.BASE_EXTRA_UNCERTAINTY_MM + shadow.APPROACH_EXTRA_UNCERTAINTY_MM) + 30,
        "away_far": edge_x + rad + 600,
    }
    rx, ry = offsets[point], 0

    reference = shadow.build_reference(baseline, rig.record)
    if case == "wrong_confirmation":
        reference["revision"] = "b" * 64
    elif case == "tampered_reference":
        reference["walls_z"] = shadow._encode_walls(base_walls | {(4, 10)}, reference["bounds"])
    if case != "missing_reference_on_edit":
        rig.record["return_wall_reference"] = reference

    charger = parked
    if case.startswith("no_walls"):
        observed = set()
        charger = (201 if case == "no_walls_drift" else 200, 0)
    elif case == "quadrant_deformed":
        observed = _deformed_quadrant(base_walls)
    elif case == "closed_door_local_walls":
        observed = _closed_door_walls(base_walls)
    elif case == "global_wall_mismatch":
        observed = _walls_with_distributed_loss(base_walls)
    elif case == "shifted_outer_exact_door":
        # Exact door digest matches, but outer walls shifted -> multi-wall must still run and catch it!
        observed = door_walls | {(x + 1, y) for x, y in base_walls - door_walls}
    elif case == "dock_drift_too_large":
        observed = base_walls | {(4, 10)}
        charger = (250, 0)
    else:
        observed = base_walls | {(4, 10)}

    extra_blocks = []
    path_pts = None
    if path == "away":
        path_pts = [(rx - 200, ry), (rx - 80, ry)]
    elif path == "approach":
        path_pts = [(rx + 200, ry), (rx + 80, ry)]
    elif path == "gap_450":
        path_pts = [(rx - 450, ry)]
    elif path == "malformed":
        extra_blocks.append(path_block([(rx - 80, ry)], point_size=2))

    blocks = [
        image_block(observed, left=-160, top=-160, width=321, height=321),
        *([] if case == "no_walls_no_dock" else [position_block(1, charger)]),
        position_block(8, (rx, ry)),
    ]
    if path_pts is not None:
        blocks.append(path_block(path_pts))
    blocks.extend(extra_blocks)
    rig.response_bytes = frame(*blocks)

    if case == "closed_door_local_walls":
        check = shadow.verify_return_walls(rig.response_bytes, reference, rig.record)
        assert check.door_iou < 0.70
        assert check.global_iou >= 0.85
        assert check.valid_quadrants == 4 and check.min_quadrant_iou >= 0.78
        assert check.dock_drift_mm == 0.0
    elif case == "global_wall_mismatch":
        # The door mask and the valid quadrants still pass, so the global gate must catch this.
        with pytest.raises(ValueError, match="^wall_alignment_mismatch$"):
            shadow.verify_return_walls(rig.response_bytes, reference, rig.record)

    if manual:
        action = rig.runtime.async_send("app_charge", lambda: rig.robot.send("app_charge"))
        manual_error = None
        try:
            asyncio.run(action)
        except GarageControlError as err:
            manual_error = err.reason
        assert manual_error == reason
    else:
        asyncio.run(rig.runtime._handle_return())
    assert len(rig.calls) == 1
    if case in ("quadrant_deformed", "global_wall_mismatch", "shifted_outer_exact_door", "no_walls"):
        assert "result=diagnostic" in caplog.text and "min_q_iou=" in caplog.text
        if case == "quadrant_deformed":
            assert "quadrant_wall_mismatch" in caplog.text
    if reason is not None:
        assert rig.runtime.controller.last_error == reason
        assert rig.robot.events == ["robot:app_pause"]
    else:
        assert rig.robot.events == [
            "robot:app_pause", "open_cover", "robot:app_charge" if manual else "robot:app_resume",
        ]
