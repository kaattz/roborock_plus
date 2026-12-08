"""Run the shipped editor against real library refresh/cache semantics, offline."""
import asyncio
from types import SimpleNamespace as NS

import pytest
from roborock.data import CombinedMapInfo, MultiMapsListMapInfo
from roborock.devices.traits.v1.home import HomeTrait
from roborock.devices.traits.v1.map_content import MapContent, MapContentTrait
from roborock.roborock_typing import RoborockCommand

from test_door_sweep_services import editor_entity


def real_home_editor(*, responses=(b'A', b'B'), room_failure=False,
                     background_change=False, **options):
    entity, editor, calls = editor_entity(**options)
    data = entity.coordinator.properties_api.map_content.map_data
    payloads = iter(responses)
    requests = []

    class RPC:
        async def send_command(self, command):
            # A command outside this read-only protocol is a test failure.
            assert command == RoborockCommand.GET_MAP_V1
            requests.append(command)
            value = next(payloads)
            if isinstance(value, Exception):
                raise value
            return value

    class Converter:
        async def async_parse_map_content(self, raw):
            return MapContent(raw_api_response=raw, map_data=data)

    trait = MapContentTrait()
    trait._rpc_channel = RPC()
    trait.converter = Converter()
    trait.map_data = data
    trait.raw_api_response = b'cached'

    class Maps:
        map_info = [MultiMapsListMapInfo(map_flag=0, name='Home')]
        current_map_info = map_info[0]
        current_map = 0

        async def refresh(self):
            pass

    class Rooms:
        rooms = []

        async def refresh(self):
            if room_failure:
                raise ValueError('room refresh failed')

    class Cache:
        data = NS(home_map_info={}, home_map_content_base64={})

        async def get(self):
            return self.data

        async def set(self, value):
            self.data = value

    home = HomeTrait(entity._status_trait, Maps(), trait, Rooms(), Cache())
    home._discovery_completed = options.get('discovered', True)
    home._home_map_info = {0: CombinedMapInfo(map_flag=0, name='Home', rooms=[])}
    home._home_map_content = {0: MapContent(raw_api_response=b'cached', map_data=data)}
    entity._home_trait = home
    entity.coordinator.properties_api.map_content = trait

    async def refresh_map(value):
        try:
            await value.refresh()
        except ValueError:
            return False
        return True

    entity._async_try_refresh_map_content = refresh_map
    original_refresh = entity._status_trait.refresh

    async def refresh_status():
        await original_refresh()
        if background_change and calls.count('status') == 2:
            trait.raw_api_response = b'background'

    entity._status_trait.refresh = refresh_status
    return entity, editor, requests


@pytest.mark.parametrize('responses', [(b'A', b'B'), (b'A', b'A')])
def test_editor_accepts_latest_floor_associated_response(responses):
    entity, editor, requests = real_home_editor(responses=responses)
    result = asyncio.run(editor(entity, prepare_candidate=False))
    assert result['door_sweep']['source_available'] is True
    assert result['door_sweep']['can_confirm'] is False
    assert len(requests) == 2
    assert entity._home_trait.home_map_content[0].raw_api_response == responses[-1]
    assert entity.coordinator.properties_api.map_content.raw_api_response == responses[-1]


@pytest.mark.parametrize('options', [
    {'responses': (ValueError('map failed'), b'B')},
    {'responses': (b'A', ValueError('home map failed'))},
    {'room_failure': True},
    {'background_change': True},
    {'map_after': 1},
    {'discovered': False},
])
def test_editor_still_rejects_failed_or_unassociated_reads(options):
    entity, editor, requests = real_home_editor(**options)
    result = asyncio.run(editor(entity, prepare_candidate=False))
    assert result['door_sweep']['source_available'] is False
    assert result['door_sweep']['can_confirm'] is False
    assert result['door_sweep']['reason'] == 'map_source_unverified'
    if options.get('discovered') is False:
        assert len(requests) == 1  # No discovery / map switching.
