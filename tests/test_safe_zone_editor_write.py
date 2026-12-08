"""Safe-zone editor snapshot helper and atomic save/clear service."""
import asyncio
from base64 import b64decode
from types import SimpleNamespace as NS

import pytest

from test_door_sweep_candidate import png
from test_door_sweep_services import CALIBRATION, editor_entity, method
from _garage_pkg.safe_zone import SafeZone
from _garage_pkg.safe_zone_store import SafeZoneStore, STORAGE_KEY


def rig(monkeypatch):
    from homeassistant.helpers import entity_registry as er
    import _garage_pkg.safe_zone_store as module

    class Disk:
        data = {}

        async def async_load(self):
            return self.data

        async def async_save(self, data):
            self.data = data

    disk = Disk()
    monkeypatch.setattr(module, 'Store', lambda *args: disk)
    monkeypatch.setattr(module, 'async_dispatcher_send', lambda *args: None)
    entity, context, _ = editor_entity()
    entity.hass.data = {}
    store = SafeZoneStore(entity.hass)
    entity.hass.data[STORAGE_KEY] = store
    registry = context.__globals__['er'].async_get(entity.hass)
    monkeypatch.setattr(er, 'async_get', lambda _: registry)
    context.__globals__['get_safe_zone_store'] = lambda _: store
    entity._status_trait.state.name = 'cleaning'
    entity.coordinator.properties_api.map_content.image_content = png()
    data = entity.coordinator.properties_api.map_content.map_data
    data.image = NS(as_dict=lambda: dict(width=20, height=10, scale=1, rotation=0))
    write = method('async_set_safe_zone', SafeZone=SafeZone, get_safe_zone_store=lambda _: store)
    clear = method('async_clear_safe_zone', get_safe_zone_store=lambda _: store)
    return entity, context, write, clear, store, disk


def test_zone_snapshot_and_atomic_save_clear(monkeypatch):
    entity, context, write, clear, store, _ = rig(monkeypatch)

    async def run():
        result = await context(entity)
        snapshot = result['zone_editor_snapshot']
        assert snapshot['vacuum_entity_id'] == entity.entity_id
        assert snapshot['calibration'] == CALIBRATION
        assert snapshot['width'] == 20 and snapshot['height'] == 10
        assert snapshot['data_url'].startswith('data:image/png;base64,')

        await write(entity, 4, 20, 6, 30)
        assert store.get_loaded('robot').zone == SafeZone(4, 20, 6, 30)

        await clear(entity)
        assert store.get_loaded('robot') is None

    asyncio.run(run())


@pytest.mark.parametrize('bounds', [(20, 20, 0, 10), (30, 10, 0, 10), (0, 10, 10, 10), (0, 10, 20, 5)])
def test_invalid_zone_bounds_are_rejected(monkeypatch, bounds):
    entity, _, write, _, store, disk = rig(monkeypatch)
    with pytest.raises(ValueError):
        asyncio.run(write(entity, *bounds))
    assert store.get_loaded('robot') is None and not disk.data


def test_editor_freezes_png_before_later_candidate_reads(monkeypatch):
    from _garage_pkg import door_sweep_candidate
    entity, context, _, _, _, _ = rig(monkeypatch)
    original = entity.coordinator.properties_api.map_content.image_content
    prepare = door_sweep_candidate.async_prepare_candidate

    async def overwrite(*args):
        entity.coordinator.properties_api.map_content.image_content = png(color='blue')
        await prepare(*args)

    monkeypatch.setattr(door_sweep_candidate, 'async_prepare_candidate', overwrite)
    snapshot = asyncio.run(context(entity))['zone_editor_snapshot']
    assert b64decode(snapshot['data_url'].split(',')[1]) == original


def test_missing_pixel_dimensions_omits_zone_snapshot(monkeypatch):
    entity, context, _, _, _, _ = rig(monkeypatch)
    entity.coordinator.properties_api.map_content.map_data.image = NS(as_dict=lambda: {'rotation': 0})
    assert asyncio.run(context(entity))['zone_editor_snapshot'] is None


def test_zone_snapshot_rerenders_stale_docked_robot_to_charger(monkeypatch):
    from _garage_pkg.v1_map_render import read_robot_position
    from _garage_pkg.v1_position_trust import ResolvedPosition
    from test_door_sweep_services import parked_frame

    entity, context, _, _, _, _ = rig(monkeypatch)
    raw = parked_frame(point=(4000, 0))
    corrected_png = png(color='green')
    trait = entity.coordinator.properties_api.map_content
    trait.raw_api_response = raw
    entity._home_trait.home_map_content[0].raw_api_response = raw
    trait.map_data.vacuum_position = NS(x=4000, y=0)
    parsed_positions = []

    def parse_map_content(patched_raw):
        parsed_positions.append(read_robot_position(patched_raw))
        return NS(image_content=corrected_png)

    trait.converter = NS(parse_map_content=parse_map_content)
    entity._status_trait.state.name = 'charging'
    entity.coordinator.resolve_vacuum_position = lambda: ResolvedPosition(
        x=0.0, y=0.0, trusted=True, reason='docked_stale_position_replaced', from_dock=True,
    )

    result = asyncio.run(context(entity))
    assert parsed_positions == [(0.0, 0.0)]
    assert b64decode(result['zone_editor_snapshot']['data_url'].split(',')[1]) == corrected_png
    assert result['door_sweep']['parked_candidate'] is None
    assert trait.image_content != corrected_png
