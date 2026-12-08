"""Confirmation persistence must commit atomically and never reload devices."""
import asyncio
import copy
import importlib
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
import garage_pkg_loader  # noqa: F401

from test_door_sweep_services import wall_reference


def module():
    path = Path(__file__).resolve().parents[1] / 'custom_components/roborock_plus/door_sweep_store.py'
    assert path.exists(), 'confirmation store not implemented'
    return importlib.import_module('_garage_pkg.door_sweep_store')


class MemoryStorage:
    def __init__(self, *args, **kwargs):
        self.value = None
        self.fail = False
        self.loads = 0
        self.saves = 0

    async def async_load(self):
        self.loads += 1
        return self.value

    async def async_save(self, value):
        self.saves += 1
        if self.fail:
            raise OSError('disk full')
        self.value = copy.deepcopy(value)


def valid_meta(**overrides):
    return {
        'geometry_schema': 2,
        'placement': {'heading_deg': 0.0, 'lateral_offset_mm': 0.0, 'alignment_confirmed': True},
        'map_reference': wall_reference(),
        'reviewed_dock': {'x': 0.0, 'y': 0.0},
        **overrides,
    }


def test_confirmation_survives_reload_and_does_not_duplicate_parameters(monkeypatch):
    mod = module()
    backend = MemoryStorage()
    monkeypatch.setattr(mod, 'Store', lambda *a: backend)
    store = mod.DoorSweepStore(NS(data={}))

    async def exercise():
        await store.async_confirm('robot', 'rev', {'x': 10.0, 'y': 20.0}, **valid_meta())
        restored = mod.DoorSweepStore(NS(data={}))
        await restored.async_load()
        record = restored.get_loaded('robot')
        assert record['revision'] == 'rev'
        assert record['parked_position'] == {'x': 10.0, 'y': 20.0}
        assert record['passage_reference_version'] == 3
        assert 'parameters' not in record and 'binding' not in record
        assert restored.get_loaded('other') is None

    asyncio.run(exercise())


def test_failed_save_does_not_publish_confirmation(monkeypatch):
    mod = module()
    backend = MemoryStorage()
    monkeypatch.setattr(mod, 'Store', lambda *a: backend)
    store = mod.DoorSweepStore(NS(data={}))

    async def exercise():
        await store.async_confirm('robot', 'old', {'x': 1, 'y': 2}, **valid_meta())
        backend.fail = True
        with pytest.raises(OSError):
            await store.async_confirm('robot', 'new', {'x': 3, 'y': 4}, **valid_meta())
        assert store.get_loaded('robot')['revision'] == 'old'

    asyncio.run(exercise())


def test_schema_two_preserves_fixed_anchor_and_placement_on_reload(monkeypatch):
    mod = module()
    backend = MemoryStorage()
    monkeypatch.setattr(mod, 'Store', lambda *a: backend)
    store = mod.DoorSweepStore(NS(data={}))
    placement = {'heading_deg': 20, 'lateral_offset_mm': 30, 'alignment_confirmed': True}

    async def exercise():
        await store.async_confirm('robot', 'reviewed', {'x': 100, 'y': 20},
                                  **valid_meta(placement=placement))
        placement['heading_deg'] = 180
        restored = mod.DoorSweepStore(NS(data={}))
        await restored.async_load()
        record = restored.get_loaded('robot')
        assert record['geometry_schema'] == 2
        assert record['parked_position'] == {'x': 100, 'y': 20}
        assert record['placement'] == {'heading_deg': 20, 'lateral_offset_mm': 30, 'alignment_confirmed': True}
        assert record['map_reference'] == wall_reference()
        assert record['reviewed_dock'] == {'x': 0.0, 'y': 0.0}

    asyncio.run(exercise())


def test_reconfirmation_requires_wall_reference_and_map_generation(monkeypatch):
    mod = module()
    backend = MemoryStorage()
    monkeypatch.setattr(mod, 'Store', lambda *a: backend)
    store = mod.DoorSweepStore(NS(data={}))

    async def exercise():
        await store.async_confirm('robot', 'verified', {'x': 0, 'y': 0}, **valid_meta())
        with pytest.raises(ValueError, match='map_reference_invalid'):
            await store.async_confirm('robot', 'without-walls', {'x': 0, 'y': 0},
                                      **valid_meta(map_reference=None))
        with pytest.raises(ValueError, match='map_reference_generation_unverified'):
            await store.async_confirm('robot', 'no-gen', {'x': 0, 'y': 0},
                                      **valid_meta(map_reference={**wall_reference(), 'map_added_at': None}))
        assert store.get_loaded('robot')['revision'] == 'verified'

    asyncio.run(exercise())


@pytest.mark.parametrize('bad_wall_ref', [
    {'format': 1, 'revision': 'rev', 'map_reference': wall_reference(), 'reviewed_dock': {'x': 0.0, 'y': 0.0}},
    {'format': 2, 'revision': 'other', 'map_reference': wall_reference(), 'reviewed_dock': {'x': 0.0, 'y': 0.0}},
    {'format': 2, 'revision': 'rev', 'map_reference': {'map_flag': 1}, 'reviewed_dock': {'x': 0.0, 'y': 0.0}},
    {'format': 2, 'revision': 'rev', 'map_reference': wall_reference(), 'reviewed_dock': {'x': 1.0, 'y': 0.0}},
])
def test_mismatched_return_wall_reference_is_rejected(monkeypatch, bad_wall_ref):
    mod = module()
    backend = MemoryStorage()
    monkeypatch.setattr(mod, 'Store', lambda *a: backend)
    store = mod.DoorSweepStore(NS(data={}))
    with pytest.raises(ValueError, match='map_reference_invalid'):
        asyncio.run(store.async_confirm('robot', 'rev', {'x': 0, 'y': 0},
                                        **valid_meta(return_wall_reference=bad_wall_ref)))
    assert backend.value is None


def test_concurrent_confirmations_do_not_lose_another_robot(monkeypatch):
    mod = module()
    backend = MemoryStorage()
    monkeypatch.setattr(mod, 'Store', lambda *a: backend)
    store = mod.DoorSweepStore(NS(data={}))

    async def exercise():
        await asyncio.gather(
            store.async_confirm('a', '1', {'x': 1, 'y': 2}, **valid_meta()),
            store.async_confirm('b', '2', {'x': 3, 'y': 4}, **valid_meta()),
        )
        assert set(backend.value['committed']) == {'a', 'b'}
        assert backend.loads == 1

    asyncio.run(exercise())


def test_validate_callback_failure_blocks_write(monkeypatch):
    mod = module()
    backend = MemoryStorage()
    monkeypatch.setattr(mod, 'Store', lambda *a: backend)
    store = mod.DoorSweepStore(NS(data={}))

    def reject():
        raise ValueError('parked_candidate_changed')

    with pytest.raises(ValueError, match='parked_candidate_changed'):
        asyncio.run(store.async_confirm('robot', 'new', {'x': 1, 'y': 2},
                                        validate=reject, **valid_meta()))
    assert backend.value is None
    assert store.get_loaded('robot') is None


def test_legacy_flat_records_require_reconfirmation_and_do_not_rewrite_on_load(monkeypatch):
    mod = module()
    backend = MemoryStorage()
    legacy = {'robot': {'revision': 'possibly_failed_attempt', 'parked_position': {'x': 1, 'y': 2}}}
    backend.value = copy.deepcopy(legacy)
    monkeypatch.setattr(mod, 'Store', lambda *a, **k: backend)
    store = mod.DoorSweepStore(NS(data={}))

    async def exercise():
        await store.async_load()
        assert store.get_loaded('robot') is None
        assert backend.value == legacy, 'loading must not rewrite old storage'
        await store.async_confirm('robot', 'reviewed', {'x': 3, 'y': 4}, **valid_meta())
        restored = mod.DoorSweepStore(NS(data={}))
        await restored.async_load()
        assert restored.get_loaded('robot')['revision'] == 'reviewed'

    asyncio.run(exercise())


def test_real_ha_storage_does_not_swallow_confirmation_write_failure(monkeypatch):
    mod = module()
    from homeassistant.helpers.storage import Store as HAStore
    from homeassistant.util.file import WriteError
    backend = mod.Store.__new__(mod.Store)
    backend._write_lock = asyncio.Lock()
    backend._manager = NS(async_invalidate=lambda key: None)
    backend.key = 'confirmation-test'
    backend._data = {'data': {}}
    backend._read_only = False
    backend._async_cleanup_delay_listener = lambda: None
    backend._async_cleanup_final_write_listener = lambda: None

    async def failed_write(self, data):
        raise WriteError('disk failed')

    monkeypatch.setattr(HAStore, '_async_write_data', failed_write)
    with pytest.raises(OSError, match='confirmation'):
        asyncio.run(backend._async_handle_write_data())


def test_real_ha_stopping_cannot_report_deferred_save_as_committed():
    mod = module()
    from homeassistant.core import CoreState
    backend = mod.Store.__new__(mod.Store)
    backend.hass = NS(state=CoreState.stopping)
    backend.version = backend.minor_version = 1
    backend.key = 'confirmation-test'
    backend._read_only = False
    backend._async_ensure_final_write_listener = lambda: None
    with pytest.raises(OSError, match='confirmation'):
        asyncio.run(backend.async_save({}))


def test_real_ha_atomic_file_roundtrip(tmp_path):
    mod = module()
    from homeassistant.core import HomeAssistant

    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        try:
            store = mod.DoorSweepStore(hass)
            assert store._store._atomic_writes is True
            await store.async_confirm('robot', 'reviewed', {'x': 10.0, 'y': 20.0}, **valid_meta())
            restored = mod.DoorSweepStore(hass)
            await restored.async_load()
            assert restored.get_loaded('robot')['revision'] == 'reviewed'
        finally:
            await hass.async_stop()

    asyncio.run(exercise())


@pytest.mark.parametrize('payload', [
    {'format': 3, 'committed': {}},
    {'format': 2, 'committed': []},
    ['not', 'a', 'dict'],
])
def test_invalid_or_future_payload_never_becomes_confirmation(monkeypatch, payload):
    mod = module()
    backend = MemoryStorage()
    backend.value = payload
    monkeypatch.setattr(mod, 'Store', lambda *a, **k: backend)
    store = mod.DoorSweepStore(NS(data={}))
    with pytest.raises(ValueError, match='invalid_geometry_confirmation_store'):
        asyncio.run(store.async_load())
    assert store.get_loaded('robot') is None
