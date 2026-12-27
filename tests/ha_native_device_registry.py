"""Exercise both device registration steps with a local HA registry and no robot."""

import asyncio
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import SOURCE_USER, ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components import roborock_plus as integration


@pytest.mark.parametrize("mac", ["02-AA-BB-00-00-01", None])
def test_device_registration_and_v1_connections(tmp_path, monkeypatch, mac):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        hass.config.skip_pip = True
        loader.async_setup(hass)
        hass.config_entries = ConfigEntries(hass, {})
        assert await async_load_base_functionality(hass)
        entry = ConfigEntry(
            domain=integration.DOMAIN,
            source=SOURCE_USER,
            title="Test",
            version=1,
            minor_version=1,
            unique_id="test-account",
            options={},
            data={
                integration.CONF_USER_DATA: {
                    "rriot": {"u": "", "s": "", "h": "", "k": "", "r": {}}
                },
                integration.CONF_USERNAME: "test",
                integration.CONF_BASE_URL: "https://example.invalid",
            },
            discovery_keys=MappingProxyType({}),
            subentries_data=(),
        )
        hass.config_entries._entries[entry.entry_id] = entry
        registry = dr.async_get(hass)
        device = SimpleNamespace(
            name="Test robot",
            duid="test-robot",
            product=SimpleNamespace(model="test-model"),
            device_info=SimpleNamespace(fv="1.2.3"),
        )
        identifier = (integration.DOMAIN, device.duid)
        manager = SimpleNamespace(get_devices=AsyncMock(return_value=[device]))
        monkeypatch.setattr(
            integration, "create_device_manager", AsyncMock(return_value=manager)
        )
        monkeypatch.setattr(integration, "async_get_clientsession", lambda _: None)
        monkeypatch.setattr(integration, "async_cleanup_map_storage", AsyncMock())
        monkeypatch.setattr(integration, "async_setup_garages", AsyncMock())
        forward = AsyncMock()
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)

        if hasattr(dr, "_report_deprecated_mapping_use"):
            monkeypatch.setattr(dr, "_report_deprecated_mapping_use", pytest.fail)

        async def setup_robot():
            api = SimpleNamespace(
                network_info=SimpleNamespace(mac=mac),
                _add_dps_listener=lambda _callback: lambda: None,
            )
            return integration.RoborockDataUpdateCoordinator(hass, entry, device, api)

        def build(_hass, _entry, enabled, _user):
            assert enabled == [device]
            assert registry.async_get_device_by_identifier(identifier, entry.entry_id)
            return [setup_robot()]

        monkeypatch.setattr(integration, "build_setup_functions", build)
        assert await integration.async_setup_entry(hass, entry)
        forward.assert_awaited_once_with(entry, integration.PLATFORMS)
        initial = registry.async_get_device_by_identifier(identifier, entry.entry_id)
        assert initial is not None
        info = entry.runtime_data.v1[0].device_info
        if isinstance(info, dict):
            registered = registry.async_get_or_create(
                config_entry_id=entry.entry_id, **info
            )
        else:
            registered = registry.async_get_or_create_from_info(
                config_entry_id=entry.entry_id, device_info=info
            )
        assert registered.id == initial.id
        assert registered.identifiers == {identifier}
        assert registered.name == device.name
        assert registered.manufacturer == "Roborock"
        assert registered.model == registered.model_id == "test-model"
        assert registered.sw_version == "1.2.3"
        expected = {(dr.CONNECTION_NETWORK_MAC, "02:aa:bb:00:00:01")} if mac else set()
        assert registered.connections == expected

    asyncio.run(run())
