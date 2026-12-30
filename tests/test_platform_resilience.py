"""Platform state and lifecycle regressions using local trait doubles."""
import asyncio
import json
from pathlib import Path
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from roborock.exceptions import RoborockException

from custom_components import roborock_plus as integration
from custom_components.roborock_plus import binary_sensor, button, number, select, switch, time
from custom_components.roborock_plus.entity import RoborockCoordinatedEntityV1


@pytest.mark.parametrize(("cls", "method", "write", "args"), [
    (switch.RoborockSwitch, "async_turn_on", "enable", ()),
    (switch.RoborockSwitch, "async_turn_off", "disable", ()),
    (number.RoborockNumberEntity, "async_set_native_value", "set_value", (5,)),
    (time.RoborockTimeEntity, "async_set_value", "update_value", (None,)),
])
def test_coordinated_write(cls, method, write, args, monkeypatch):
    coord = NS(device_info={}, dock_device_info={"name": "Dock"}, last_update_success=True,
               properties_api=NS(command=None))
    trait = NS()
    description = NS(is_dock_entity=cls is switch.RoborockSwitch, key="local")
    action = AsyncMock()
    setattr(trait if description.is_dock_entity else description, write, action)
    entity = cls("stable_id", coord, description, trait)
    assert isinstance(entity, RoborockCoordinatedEntityV1) and not entity.should_poll
    assert entity.unique_id == "stable_id" and entity.available
    assert entity.device_info == (coord.dock_device_info if description.is_dock_entity else coord.device_info)
    coord.last_update_success = False
    assert not entity.available
    coord.last_update_success = True
    publish = Mock()
    monkeypatch.setattr(cls, "async_write_ha_state", publish)
    asyncio.run(getattr(entity, method)(*args))
    publish.assert_called_once()
    action.side_effect = RoborockException("offline")
    with pytest.raises(HomeAssistantError):
        asyncio.run(getattr(entity, method)(*args))
    publish.assert_called_once()


def test_binary_unknown_and_invalid_map():
    binary = object.__new__(binary_sensor.RoborockBinarySensorEntity)
    binary.coordinator = NS(data=NS())
    binary.entity_description = NS(value_fn=lambda _: None)
    assert binary.is_on is None
    selector = object.__new__(select.RoborockCurrentMapSelectEntity)
    selector._home_trait = NS(home_map_info={1: NS(name="First")})
    with pytest.raises(ServiceValidationError) as error:
        asyncio.run(selector.async_select_option("missing"))
    assert error.value.translation_domain == integration.DOMAIN and error.value.translation_key


def test_failed_routines_keep_other_platform_entities(monkeypatch, caplog):
    class V1:
        def __init__(self, **kwargs):
            self.get_routines = AsyncMock(**kwargs)
    broken = V1(side_effect=ValueError("redacted"))
    healthy = V1(return_value=[NS(id=7, name="Local")])
    monkeypatch.setattr(button, "RoborockDataUpdateCoordinator", V1)
    for name in ("RoborockButtonEntity", "RoborockRoutineButtonEntity", "RoborockQ10EmptyDustbinButtonEntity"):
        monkeypatch.setattr(button, name, lambda c, d: (c, d.key))
    q10 = object()
    data = NS(v1=[broken, healthy], a01=[], b01_q10=[q10])
    collected = []
    asyncio.run(button.async_setup_entry(None, NS(runtime_data=data), collected.extend))
    assert (healthy, "7") in collected and (broken, "7") not in collected
    assert (q10, "empty_dustbin") in collected
    assert any(c is broken for c, _ in collected)
    assert "ValueError" in caplog.text and "redacted" not in caplog.text


@pytest.mark.parametrize("exc", [ValueError(), integration.ConfigEntryNotReady(), asyncio.CancelledError()])
def test_first_refresh_failure_closes_coordinator(exc):
    c = NS(async_config_entry_first_refresh=AsyncMock(side_effect=exc), async_shutdown=AsyncMock())
    with pytest.raises(type(exc)):
        asyncio.run(integration.setup_coordinator(c))
    c.async_shutdown.assert_awaited_once()


@pytest.mark.parametrize("success", [True, False])
def test_snapshot_lifetime(success):
    snapshots = {"one": {}, "two": {}}
    hass = NS(data={"roborock_plus_options_snapshot": snapshots},
              config_entries=NS(async_unload_platforms=AsyncMock(return_value=success)))
    assert asyncio.run(integration.async_unload_entry(hass, NS(entry_id="one"))) == success
    assert ("one" in snapshots) is not success and "two" in snapshots


def test_icons_cover_registered_services_and_entities():
    root = Path(integration.__file__).parent
    icons = json.loads((root / "icons.json").read_text("utf8"))
    services = yaml.safe_load((root / "services.yaml").read_text("utf8"))
    assert set(icons["services"]) == set(services)
    keys = ["task_active", "stuck", "has_danger_zone", "in_danger_zone", "outside_danger_zone"]
    values = [icons["entity"]["binary_sensor"][key]["default"] for key in keys]
    values.extend(icons["services"][key]["service"] for key in services)
    assert all(re.fullmatch("mdi:[a-z0-9]+(-[a-z0-9]+)*", value) for value in values)


def test_ha_stop_and_unload_share_the_same_shutdown():
    async def run():
        manager, cache = NS(close=AsyncMock()), NS(flush=AsyncMock())
        shutdown = integration._shutdown_once(manager, cache)
        await asyncio.gather(shutdown(object()), shutdown())
        await shutdown()
        manager.close.assert_awaited_once()
        cache.flush.assert_awaited_once()
    asyncio.run(run())
