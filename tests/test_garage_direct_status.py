"""A garage interlock must get its evidence from its own V1 status response."""

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed
from roborock import RoborockStateCode
from roborock.const import NO_MAP
from roborock.devices.traits.v1.status import StatusTrait
from roborock.roborock_typing import RoborockCommand

from custom_components.roborock_plus.coordinator import RoborockDataUpdateCoordinator


def coordinator_with_status_rpc(send):
    coordinator = object.__new__(RoborockDataUpdateCoordinator)
    status = StatusTrait(None)
    status.state = RoborockStateCode.paused
    status.map_status = 0
    status._rpc_channel = SimpleNamespace(send_command=send)
    coordinator.properties_api = SimpleNamespace(status=status)
    coordinator.garage_status_sample = {'state': 'paused'}
    return coordinator


def test_direct_garage_status_reads_current_floor_and_publishes_that_response():
    calls = []

    async def rpc(command):
        calls.append(command)
        return [{'state': int(RoborockStateCode.returning_home), 'map_status': 11,
                 'in_returning': 1, 'in_cleaning': 0}]

    coordinator = coordinator_with_status_rpc(rpc)
    observations = []
    coordinator.garage_runtime = SimpleNamespace(
        controller=None,
        observe_status=lambda: observations.append(coordinator.garage_status_sample),
        observe_live_status=lambda state, floor, **kw: observations.append((state, floor)),
    )
    sample = asyncio.run(coordinator.async_read_garage_status())
    assert calls == [RoborockCommand.GET_STATUS]
    assert sample is coordinator.garage_status_sample
    assert sample['request_started_at'] <= sample['sampled_at']
    assert (sample['state'], sample['map_flag']) == ('returning_home', 2)
    assert observations == [sample, ('returning_home', 2)]


@pytest.mark.parametrize('floor_key', ['map_status', 'mapStatus'])
def test_missing_task_flags_stay_unknown_even_with_cached_inactive_flags(floor_key):
    async def rpc(command):
        return {'state': int(RoborockStateCode.paused), floor_key: 7}

    coordinator = coordinator_with_status_rpc(rpc)
    coordinator.properties_api.status.in_cleaning = 0
    coordinator.properties_api.status.in_returning = 0
    sample = asyncio.run(coordinator.async_read_garage_status())
    assert (sample['state'], sample['map_flag']) == ('paused', 1)
    assert sample['in_cleaning'] is None
    assert sample['in_returning'] is None


@pytest.mark.parametrize('response', [
    {}, {'state': 8}, {'map_status': 0}, {'state': True, 'map_status': 0},
    {'state': 8, 'map_status': False}, {'state': 8, 'map_status': -1},
    {'state': 10000, 'map_status': 0}, {'state': 8, 'map_status': NO_MAP << 2},
    {'state': int(RoborockStateCode.paused), 'map_status': 0, 'mapStatus': 4},
    [{'state': 8, 'map_status': 0}, {}],
    {'state': int(RoborockStateCode.charging), 'map_status': 0, 'in_returning': 0},
    {'state': int(RoborockStateCode.charging_complete), 'map_status': 0, 'in_cleaning': 0},
])
def test_incomplete_or_ambiguous_rpc_cannot_refresh_a_cached_pause(response):
    async def rpc(command):
        assert command == RoborockCommand.GET_STATUS
        return response

    coordinator = coordinator_with_status_rpc(rpc)
    previous = coordinator.garage_status_sample
    with pytest.raises(UpdateFailed):
        asyncio.run(coordinator.async_read_garage_status())
    assert coordinator.garage_status_sample is previous


@pytest.mark.parametrize('fields', [
    {'map_status': False}, {'map_status': '0'}, {'map_status': -1},
    {'map_status': 0, 'mapStatus': 0},
])
def test_remote_exit_invalid_map_cannot_be_coerced_to_floor_zero(fields):
    async def rpc(command):
        assert command == RoborockCommand.GET_STATUS
        return [{'state': int(RoborockStateCode.idle), 'in_cleaning': 0, 'in_returning': 0, **fields}]

    coordinator = coordinator_with_status_rpc(rpc)
    coordinator.garage_runtime = SimpleNamespace(
        controller=None, observing_short_exit=True, observe_status=lambda: None,
        observe_live_status=lambda *_args, **_kwargs: None,
    )
    previous = coordinator.garage_status_sample
    with pytest.raises(UpdateFailed):
        asyncio.run(coordinator._update_status())
    assert coordinator.garage_status_sample is previous


@pytest.mark.parametrize(('fields', 'expected'), [
    ({}, None), ({'map_status': None}, None), ({'map_status': NO_MAP << 2}, None),
    ({'mapStatus': (NO_MAP << 2) + 3}, None), ({'mapStatus': 0}, 0), ({'map_status': 7}, 1),
])
def test_remote_exit_reports_actual_map_without_filling_gaps(fields, expected):
    calls = []

    async def rpc(command):
        calls.append(command)
        return [{'state': int(RoborockStateCode.manual_mode), 'in_cleaning': 0, 'in_returning': 0, **fields}]

    coordinator = coordinator_with_status_rpc(rpc)
    reports = []
    coordinator.garage_runtime = SimpleNamespace(
        controller=None, observing_short_exit=True, observe_status=lambda: None,
        observe_live_status=lambda state, flag, **kw: reports.append((state, flag)),
    )
    sample = asyncio.run(coordinator._update_status())
    assert calls == [RoborockCommand.GET_STATUS]
    assert sample.get('map_flag') == expected
    assert reports == [('manual_mode', expected)]
