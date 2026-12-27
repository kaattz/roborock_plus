"""Startup migration uses the reviewed physical facts, never a new robot position."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
import garage_pkg_loader  # noqa: F401

from _garage_pkg import door_sweep_context as ctx, door_sweep_store as storage
from _garage_pkg import return_wall_shadow as shadow
from _garage_pkg.garage_door import GarageControlError
from _garage_pkg.door_sweep_map_reference import build_wall_reference
from test_door_sweep_store import MemoryStorage
from test_garage_post_pause_map import setup
from test_return_wall_shadow import anchors, sample


@pytest.fixture
def legacy(monkeypatch):
    rig = setup(monkeypatch, placement={'heading_deg': 0.0, 'lateral_offset_mm': 0.0,
                                       'alignment_confirmed': True})
    rt, record = rig.runtime, rig.record
    zone = rt._zone_provider()
    raw = sample(anchors())
    record['map_reference']['walls'] = build_wall_reference(raw, record['parked_position'], zone)
    from _garage_pkg.door_sweep import build_parked_door_sweep
    sweep = build_parked_door_sweep(rt.binding, record['parked_position'], record['placement'])
    record.update(passage_reference_version=2, source_revision='1' * 64, image_snapshot_id='2' * 64,
                  coordinate_revision='3' * 64, confirmed_at='2026-12-01T00:00:00+00:00')
    record['revision'] = ctx._legacy_v2_revision(
        binding=rt.binding, confirmation=record, duid='robot', image_entity_id='image.robot',
        zone=zone, parked=record['parked_position'], placement=record['placement'],
        parameters=sweep.parameters, map_reference=record['map_reference'])
    record['return_wall_reference'] = shadow.build_reference(raw, record)
    backend = MemoryStorage()
    backend.value = {'format': 2, 'committed': {'robot': record, 'other': {'untouched': True}},
                     'pending': {'older': 'untouched'}, 'legacy': []}
    monkeypatch.setattr(storage, 'Store', lambda *a: backend)
    store = storage.DoorSweepStore(rt.hass)
    rt.hass.data[storage.STORAGE_KEY] = store
    rt.async_attach = AsyncMock()
    issues = []
    rt.hass.bus.async_fire = lambda event, data: issues.append(data)
    rig.backend, rig.store, rig.issues, rig.raw, rig.sweep = backend, store, issues, raw, sweep
    return rig


async def start(rig):
    await rig.store.async_load()
    await rig.runtime.async_start()


@pytest.mark.parametrize('extended', [False, True])
def test_unmigrated_v2_keeps_wall_veto(legacy, extended):
    if not extended:
        del legacy.record['return_wall_reference']
    legacy.response_bytes = sample({(x + 1, y) for x, y in anchors()})
    asyncio.run(legacy.runtime._handle_return())
    assert legacy.robot.events == ['robot:app_pause']
    assert legacy.runtime.controller.last_error == 'map_reference_walls_changed'


@pytest.mark.parametrize('walls', [True, False])
def test_startup_migrates_once_without_replacing_observations(legacy, walls):
    rig = legacy
    if not walls:
        del rig.record['return_wall_reference']
    old = deepcopy(rig.record)
    asyncio.run(start(rig))
    assert rig.backend.saves == 1
    restored = storage.DoorSweepStore(rig.runtime.hass)
    asyncio.run(restored.async_load())
    new = restored.for_motion('robot')
    assert new == rig.store.for_motion('robot')
    assert restored.for_motion('other') == {'untouched': True}
    assert rig.backend.value['pending'] == {'older': 'untouched'} and rig.backend.value['legacy'] == []
    assert new['passage_reference_version'] == 3 and new['revision'] != old['revision']
    for key in ('parked_position', 'placement', 'reviewed_dock', 'map_reference', 'confirmed_at'):
        assert new[key] == old[key]
    assert rig.runtime._confirmed_return_sweep(new) == rig.sweep
    if walls:
        assert new['return_wall_reference']['revision'] == new['revision']
        shadow.verify_return_walls(rig.raw, new['return_wall_reference'], new)
    else:
        assert 'return_wall_reference' not in new
    rig.runtime.hass.data[storage.STORAGE_KEY] = rig.store = restored
    asyncio.run(start(rig))
    assert rig.backend.saves == 1
    assert not rig.issues and not rig.robot.events and not rig.calls


@pytest.mark.parametrize('problem', ['signature', 'door', 'floor', 'image', 'map', 'zone',
                                     'wall_link', 'wall_data', 'wall_center', 'disk'])
def test_failed_migration_preserves_original_and_warns(legacy, problem):
    rig = legacy
    rt = rig.runtime
    if problem == 'signature':
        rig.record['parked_position']['x'] += 1
    elif problem == 'door':
        rt.entry.options['garage_bindings']['robot']['cover_entity_id'] = 'cover.other'
    elif problem == 'floor':
        rt.coordinator.properties_api.status.current_map = 1
        rt.coordinator.properties_api.home.current_map_data.map_flag = 1
    elif problem == 'map':
        rt.coordinator.properties_api.home.current_map_data = None
    elif problem == 'image':
        rt._passage_image_id = lambda: (0, 'image.other')
    elif problem == 'zone':
        rt._zone_provider = lambda: None
    elif problem == 'wall_link':
        rig.record['return_wall_reference']['revision'] = '0' * 64
    elif problem == 'wall_data':
        rig.record['return_wall_reference']['walls_z'] = 'bad'
    elif problem == 'wall_center':
        rig.record['return_wall_reference']['center'][0] += 1
    else:
        rig.backend.fail = True
    before = deepcopy(rig.backend.value)
    asyncio.run(start(rig))
    assert rig.backend.value == before
    assert rig.backend.saves == int(problem == 'disk')
    assert rig.store.get_loaded('robot') == before['committed']['robot']
    assert rig.issues, 'Rejected migration did not emit a garage issue'
    assert rig.issues[-1]['active'] and rt.controller.last_error
    with pytest.raises(GarageControlError):
        rt._confirmed_return_sweep(rig.store.get_loaded('robot'))
    assert not rig.robot.events and not rig.calls


def test_concurrent_upgrade_only_saves_once(legacy):
    async def run():
        save = legacy.backend.async_save

        async def yield_before_commit(value):
            await asyncio.sleep(0)
            await save(value)

        legacy.backend.async_save = yield_before_commit
        await legacy.store.async_load()
        await asyncio.gather(*(legacy.runtime._upgrade_door_confirmation() for _ in range(2)))
    asyncio.run(run())
    assert legacy.backend.saves == 1


def test_migration_retries_after_map_available_on_reload(legacy):
    home = legacy.runtime.coordinator.properties_api.home
    current = home.current_map_data
    home.current_map_data = None
    asyncio.run(start(legacy))
    assert not legacy.backend.saves
    home.current_map_data = current
    asyncio.run(start(legacy))
    assert legacy.backend.saves == 1
    assert legacy.runtime._confirmed_return_sweep(legacy.store.for_motion('robot')) == legacy.sweep
