"""T45: account-wide entity resolution and V1-only services."""

import asyncio
from inspect import signature
from types import SimpleNamespace as NS

import pytest
from homeassistant.exceptions import ServiceNotSupported, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.roborock_plus.const import DOMAIN
from custom_components.roborock_plus.coordinator import RoborockDataUpdateCoordinator
from custom_components.roborock_plus.vacuum import RoborockQ7Vacuum, RoborockQ10Vacuum


def test_renamed_vacuum_uses_exact_device(monkeypatch):
    ids = {
        ("vacuum", DOMAIN, "first"): "vacuum.upstairs",
        ("vacuum", DOMAIN, "second"): "vacuum.downstairs",
        ("vacuum", "other", "missing"): "vacuum.other",
    }
    registry = NS(async_get_entity_id=lambda *key: ids.get(key))
    monkeypatch.setattr(er, "async_get", lambda hass: registry)
    monkeypatch.setattr(
        er, "async_entries_for_config_entry",
        lambda registry, entry_id: [
            NS(domain="vacuum", entity_id=name) for name in list(ids.values())[:2]
        ],
    )
    entry = NS(entry_id="shared")

    def resolve(slug):
        coordinator = NS(hass=object(), config_entry=entry, duid_slug=slug)
        return RoborockDataUpdateCoordinator.vacuum_entity_id.fget(coordinator)

    assert resolve("second") == "vacuum.downstairs"
    assert resolve("first") == "vacuum.upstairs"
    ids["vacuum", DOMAIN, "second"] = "vacuum.renamed"
    assert resolve("second") == "vacuum.renamed"
    assert resolve("missing") is None


@pytest.fixture(params=[RoborockQ7Vacuum, RoborockQ10Vacuum])
def non_v1(request):
    entity = request.param(NS(duid_slug="robot", device_info={}))
    entity.entity_id = "vacuum.robot"
    return entity


@pytest.mark.parametrize("service", [
    "resume_task", "request_garage_close", "request_garage_open", "reset_garage_control",
])
def test_non_v1_garage_methods_reject_without_dispatch(non_v1, service):
    method = getattr(non_v1, f"async_{service}", None)
    assert callable(method)
    with pytest.raises(ServiceNotSupported) as error:
        asyncio.run(method())
    assert error.value.translation_placeholders == {
        "domain": DOMAIN, "service": service, "entity_id": non_v1.entity_id,
    }


def test_non_v1_stage_timeout_keeps_unsupported_protocol(non_v1):
    method = non_v1.async_start_garage_cleaning_stage
    assert "timeout_minutes" in signature(method).parameters
    with pytest.raises(ServiceValidationError) as error:
        asyncio.run(method(stage={"command": "app_start"}, timeout_minutes=2.5))
    assert error.value.translation_key == "garage_control_error"
    assert error.value.translation_placeholders == {"reason": "unsupported_protocol"}
