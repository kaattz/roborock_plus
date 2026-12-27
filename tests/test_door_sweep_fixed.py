"""Isolated fixed-window rehearsal. Never substitute a review for a live record."""
import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from importlib import import_module

import garage_pkg_loader  # noqa: F401
import pytest
from _garage_pkg import door_sweep_context as context
from _garage_pkg import door_sweep_map_reference as grid
from test_door_sweep_candidate import prepare, rig
from test_door_sweep_map_reference import WALLS, frame
from test_return_wall_shadow import anchors, sample

FLOOR = {'map_flag': 0, 'map_added_at': 123}
P = {'x': 100, 'y': 20}
PLACEMENT = {'heading_deg': 0, 'lateral_offset_mm': 0, 'alignment_confirmed': True}


def api():
    return import_module('_garage_pkg.door_sweep_fixed')


def parked(walls=None, **kwargs):
    return sample(anchors() if walls is None else walls, (100, 20), **kwargs)


def test_fixed_bounds_round_down_and_ignore_legacy_expansion():
    raw = parked()
    point = {'x': 100, 'y': -1}
    fixed = grid.build_fixed_wall_reference(raw, point)
    assert fixed['bounds'] == [-18, -21, 22, 19]
    assert grid.match_wall_reference(raw, fixed)
    old = grid.build_wall_reference(raw, point, {'min_x': -1500, 'max_x': 3000, 'min_y': -500, 'max_y': 2000})
    assert old['bounds'] == [-30, -21, 60, 40]
    assert grid.match_wall_reference(raw, old)


@pytest.mark.parametrize('problem,reason', [
    ('crop', 'coverage'), ('sparse', 'wall_pattern'), ('duplicate', 'ambiguous'),
    ('local_only', 'insufficient_anchors'), ('dock', 'dock'), ('missing', 'generation'),
])
def test_bad_baselines_do_not_produce_a_review(problem, reason):
    walls = anchors()
    if problem == 'local_only':
        walls = WALLS
    if problem == 'duplicate':
        walls.update((x + 125, y) for x, y in WALLS)
    if problem == 'sparse':
        walls -= WALLS
    raw = parked(walls, **({'left': -17} if problem == 'crop' else {}))
    args = dict(FLOOR)
    if problem == 'missing':
        args['map_added_at'] = None
    if problem == 'dock':
        args.update(parked_position=P, reviewed_dock={'x': 201, 'y': 0})
    with pytest.raises(ValueError, match=reason):
        api().fixed_reference(raw, **args)


def test_fixed_anchor_allows_archived_p_without_substituting_return_position():
    raw = sample(anchors(), (2500, 0))
    record = api().fixed_reference(raw, **FLOOR, parked_position=P, reviewed_dock={'x': 0, 'y': 0})
    assert record['map_reference']['walls']['bounds'] == [-18, -20, 22, 20]
    assert api().check_fixed_reference(raw, record, **FLOOR).valid_quadrants == 4
    assert api().check_fixed_reference(parked(), json.loads(json.dumps(record)), **FLOOR).door_iou == 1


def test_rehearse_existing_v3_preserves_signature_and_cannot_be_used_as_a_review():
    from test_door_sweep_identity import door_binding
    from test_door_sweep_services import confirmation, preview

    binding = door_binding()
    prior = confirmation(preview(binding=binding))
    original = deepcopy(prior)
    options = {'duid': 'robot', 'binding': binding, **FLOOR}
    reference = api().rehearse_v3(parked(), prior, **options)
    assert prior == original
    assert reference['map_reference']['walls']['bounds'] == [-20, -20, 20, 20]
    assert api().check_fixed_reference(parked(), reference, **FLOOR).door_iou == 1
    with pytest.raises(ValueError):
        api().check_fixed_return(parked(), reference, **options)
    for change in ({'passage_reference_version': 2}, {'revision': 'bad'}):
        with pytest.raises(ValueError):
            api().rehearse_v3(parked(), prior | change, **options)
    with pytest.raises(ValueError):
        api().rehearse_v3(parked(), prior, **(options | {'map_added_at': 777}))


def test_invalid_generation_permanently_revokes_preview():
    state = asyncio.run(draft())
    info = state.entity.coordinator.properties_api.maps.current_map_info
    for added in [456, 123]:
        info.add_time = added
        with pytest.raises(ValueError):
            api().prepare_fixed_preview(state.entity, state.key, state.context, placement=PLACEMENT)


@pytest.mark.parametrize('change', ['dock', 'wall', 'quadrant', 'flag', 'generation', 'corrupt',
                                    'strategy', 'bounds', 'repeated_area', 'legacy'])
def test_cross_frame_identity_checks(change):
    record = api().fixed_reference(parked(), **FLOOR)
    walls = anchors()
    args = dict(FLOOR)
    if change == 'wall':
        walls.add((11, 10))
    if change == 'quadrant':
        walls = {(x, y) for x, y in walls if not (x < -30 and y > 30)}
    if change == 'flag':
        args['map_flag'] = 1
    if change == 'generation':
        args['map_added_at'] += 1
    if change == 'corrupt':
        record['return_wall_reference']['walls_z'] = 'bad'
    if change == 'strategy':
        record['strategy'] = 'legacy'
    if change == 'bounds':
        record['map_reference']['walls']['bounds'][0] -= 1
    if change == 'legacy':
        del record['strategy']
    if change == 'repeated_area':
        walls.update((x + 125, y) for x, y in WALLS)
    raw = sample(walls, charger=(201, 0) if change == 'dock' else (0, 0))
    with pytest.raises(ValueError):
        api().check_fixed_reference(raw, record, **args)


async def draft(zone=None):
    from test_door_sweep_identity import door_binding

    state = rig()
    state.entity.coordinator.config_entry.options['garage_bindings']['robot'] = door_binding()
    state.context['safe_zone'] = zone
    state.response_bytes = parked()
    candidate = await prepare(state)
    state.key = candidate['id']
    state.preview = api().prepare_fixed_preview(state.entity, state.key, state.context, placement=PLACEMENT)
    return state


def second_frame(state, *, raw=None):
    from _garage_pkg.v1_map_position import garage_position_from_frame

    if raw is None:
        raw = parked(path=[(100, 20)])
    state.trait.raw_api_response = raw
    now = datetime.now(UTC)
    state.entity.coordinator.garage_position_sample = garage_position_from_frame(
        raw, state.data, request_id=2, requested_at=now, completed_at=now,
        duid='robot', map_flag=0, state='charging', previous=None)


async def confirm(state, store, **changes):
    args = {'revision': state.preview['preview_revision'], 'physical_checked': True}
    await api().async_confirm_fixed_review(
        state.entity, state.key, state.context, store=store, **(args | changes))


def test_review_can_round_trip_without_overwriting_active_calibration(tmp_path):
    from _garage_pkg.door_sweep_store import DoorSweepStore, FixedReviewStore
    from homeassistant.core import HomeAssistant
    from test_door_sweep_store import valid_meta

    async def run():
        hass = HomeAssistant(str(tmp_path))
        try:
            active = DoorSweepStore(hass)
            await active.async_confirm('robot', 'existing', P, **valid_meta())
            state = await draft()
            moved = await draft({'min_x': 4000, 'min_y': 4000, 'max_x': 4010, 'max_y': 4010})
            assert state.preview['map_reference'] == moved.preview['map_reference']
            assert state.preview['geometry'] == moved.preview['geometry']
            assert state.candidates.last_preview is None
            assert state.calls.count('map') == 1
            second_frame(state)
            await confirm(state, FixedReviewStore(hass))
            assert state.calls.count('map') == 1
            restored = await FixedReviewStore(hass).async_get('robot')
            assert 'wall_reference_source' not in json.dumps(restored)
            binding = state.entity.coordinator.config_entry.options['garage_bindings']['robot']
            result = api().check_fixed_return(sample(anchors()), restored, binding=binding,
                                              duid='robot', **FLOOR)
            assert result.valid_quadrants == 4
            with pytest.raises(ValueError):
                context.build_confirmed_passage_sweep(binding=binding, confirmation=restored,
                                                      duid='robot', map_flag=0)
            for mismatch in ({'cover_entity_id': 'cover.other'}, {'door_width_mm': 550}):
                with pytest.raises(ValueError):
                    api().check_fixed_return(sample(anchors()), restored, binding=binding | mismatch,
                                              duid='robot', **FLOOR)
            other = DoorSweepStore(hass)
            await other.async_load()
            assert other.get_loaded('robot')['revision'] == 'existing'
            for invalid in (other.get_loaded('robot'), {'passage_reference_version': 2}, {}):
                with pytest.raises(ValueError):
                    api().check_fixed_return(sample(anchors()), invalid, binding=binding, duid='robot', **FLOOR)
        finally:
            await hass.async_stop()
    asyncio.run(run())


@pytest.mark.parametrize('defect', [
    'cancelled', 'expired', 'moved', 'wrong_cover', 'wrong_device', 'wrong_floor', 'updated',
    'unreviewed', 'preview_changed', 'stale', 'duplicate', 'header_only', 'missing', 'raw_changed',
])
def test_refuse_invalid_second_frame_or_stale_review(defect, monkeypatch):
    from dataclasses import replace

    from _garage_pkg import door_sweep_store as storage
    from test_door_sweep_store import MemoryStorage

    disk = MemoryStorage()
    monkeypatch.setattr(storage, 'Store', lambda *_: disk)
    async def run():
        state = await draft()
        second_frame(state)
        c = state.entity.coordinator
        if defect == 'cancelled':
            state.candidates.begin()
        if defect == 'expired':
            state.candidates.pending['created'] -= 301
        if defect == 'moved':
            state.candidates.observe_status('cleaning', 0)
        if defect == 'wrong_cover':
            c.config_entry.options['garage_bindings']['robot']['cover_entity_id'] = 'cover.other'
        if defect == 'wrong_device':
            c.duid = 'other'
        if defect == 'wrong_floor':
            state.entity._status_trait.current_map = 2
        if defect == 'updated':
            c.properties_api.maps.current_map_info.add_time += 1
        if defect == 'stale':
            c.garage_position_sample = replace(c.garage_position_sample,
                requested_at=datetime.now(UTC) - timedelta(hours=1))
        if defect == 'duplicate':
            second_frame(state, raw=state.response_bytes)
        if defect == 'header_only':
            second_frame(state, raw=frame(state.response_bytes[20:], sequence=8888))
        if defect == 'missing':
            c.garage_position_sample = None
        if defect == 'raw_changed':
            state.trait.raw_api_response = parked(anchors() | {(4, 13)})
        changes = {'physical_checked': False} if defect == 'unreviewed' else {}
        if defect == 'preview_changed':
            changes['revision'] = 'x'
        with pytest.raises(ValueError):
            await confirm(state, storage.FixedReviewStore(state.entity.hass), **changes)
        assert disk.saves == 0
    asyncio.run(run())
