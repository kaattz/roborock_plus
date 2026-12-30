"""Exercise real native service registration without dispatching device calls."""

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/roborock_plus"


@pytest.mark.parametrize("reason", ["door_reference_review_required", "dock_reference_drift", "return_context_lost"])
def test_return_button_reports_localized_reference_failure(monkeypatch, reason):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.roborock_plus import vacuum

    calls = []

    async def reject(command, transport):
        calls.append(command)
        raise vacuum.GarageControlError(reason)

    entity = object.__new__(vacuum.RoborockVacuum)
    entity.coordinator = SimpleNamespace(garage_runtime=SimpleNamespace(async_send=reject))
    monkeypatch.setattr(vacuum, "is_garage_configured", lambda _: True)
    with pytest.raises(ServiceValidationError) as caught:
        asyncio.run(entity.async_return_to_base())
    assert calls == [vacuum.RoborockCommand.APP_CHARGE]
    expected = "garage_control_error" if reason == "return_context_lost" else reason
    assert caught.value.translation_key == expected
    assert caught.value.translation_domain == "roborock_plus"
    for path in ("strings.json", "translations/en.json", "translations/zh-Hans.json"):
        message = json.loads((COMPONENT / path).read_text(encoding="utf-8"))["exceptions"][expected]["message"]
        assert message and (("{reason}" in message) == (expected == "garage_control_error"))


def test_garage_services_register_on_vacuum_without_force_schema():
    path = COMPONENT / "services.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if not isinstance(node, (ast.Import, ast.ImportFrom))]
    tree.body.insert(0, ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0))
    calls = []
    scope = {
        "DOMAIN": "roborock_plus", "VACUUM_DOMAIN": "vacuum", "callback": lambda fn: fn,
        "SupportsResponse": SimpleNamespace(ONLY="only", NONE="none"),
        "service": SimpleNamespace(async_register_platform_entity_service=lambda *args, **kwargs: calls.append((args, kwargs))),
        "cv": SimpleNamespace(make_entity_service_schema=lambda value: value, entity_id=str),
        "vol": SimpleNamespace(Required=lambda value: value, Optional=lambda value: value,
                               In=lambda value: value, Coerce=lambda value: value,
                               All=lambda *validators: validators,
                               Any=lambda *validators: validators,
                               Range=lambda **bounds: bounds),
    }
    exec(compile(ast.fix_missing_locations(tree), str(path), "exec"), scope)
    scope["async_setup_services"](object())
    registered = {args[2]: kwargs for args, kwargs in calls}
    assert set(registered['confirm_door_sweep']['schema']) == {
        'preview_revision', 'image_entity_id', 'candidate_id', 'physical_checked', 'draft_id', 'image_snapshot_id'}
    assert set(registered['preview_door_sweep']['schema']) == {
        'candidate_id', 'heading_deg', 'lateral_offset_mm', 'alignment_confirmed', 'image_snapshot_id'}
    assert registered['preview_door_sweep']['supports_response'] == 'only'
    assert registered['preview_door_sweep']['func'] == 'async_preview_door_sweep'
    for name in ("request_garage_close", "request_garage_open", "reset_garage_control"):
        assert name in registered
        assert registered[name]["entity_domain"] == "vacuum"
        assert registered[name]["schema"] is None
        assert registered[name]["func"] == f"async_{name}"
        assert registered[name]["supports_response"] == "none"


@pytest.mark.parametrize("name", ["preview_door_sweep", "confirm_door_sweep"])
def test_retired_strategy_rejected_by_native_schema(monkeypatch, name):
    import voluptuous as vol
    from custom_components.roborock_plus import services

    schemas = {}

    def register(hass, domain, service_name, **kwargs):
        schemas[service_name] = kwargs["schema"]

    monkeypatch.setattr(services.service, "async_register_platform_entity_service", register)
    services.async_setup_services(object())
    data = {"entity_id": "vacuum.test", "candidate_id": "candidate"}
    if name == "preview_door_sweep":
        data.update(heading_deg=0, lateral_offset_mm=0, alignment_confirmed=True)
    else:
        data.update(preview_revision="rev", image_entity_id="image.test", physical_checked=True)
    assert schemas[name](data)["candidate_id"] == "candidate"
    with pytest.raises(vol.Invalid):
        schemas[name](dict(data, strategy="parked_20_v1"))
    fields = yaml.safe_load((COMPONENT / "services.yaml").read_text(encoding="utf-8"))[name]["fields"]
    assert "strategy" not in fields


def test_the_open_request_is_registered_beside_the_close_request():
    """Opening is the symmetrical entry the folding-door link now uses.

    Without it an automation has to call ``cover.open_cover`` directly, which the
    runtime classifies as an outside takeover and which never waits out the travel
    (2026-10-22/23: two clean runs stranded on ``manual_override``).
    """
    path = COMPONENT / "services.py"
    text = path.read_text(encoding="utf-8")
    assert 'REQUEST_GARAGE_OPEN_SERVICE_NAME = "request_garage_open"' in text
    assert 'func="async_request_garage_open"' in text


def test_garage_service_descriptions_target_vacuum_and_have_no_force_field():
    data = yaml.safe_load((COMPONENT / "services.yaml").read_text(encoding="utf-8"))
    for name in ("request_garage_close", "request_garage_open", "reset_garage_control"):
        assert data[name]["target"]["entity"]["domain"] == "vacuum"
        assert data[name]["target"]["entity"]["integration"] == "roborock_plus"
        assert not data[name].get("fields"), (
            f"{name} must not accept parameters: no force bypass, nothing to tune"
        )


def test_opening_does_not_claim_to_consult_the_close_permission():
    """The permission only restricts closing; saying otherwise misleads the user."""
    text = (COMPONENT / "services.yaml").read_text(encoding="utf-8")
    block = text.split("request_garage_open:", 1)[1].split("reset_garage_control:", 1)[0]
    assert "close permission is not consulted" in block


def test_garage_services_and_failure_reasons_have_translations():
    for name in ("strings.json", "translations/en.json", "translations/zh-Hans.json"):
        data = json.loads((COMPONENT / name).read_text(encoding="utf-8"))
        for service in ("request_garage_close", "request_garage_open", "reset_garage_control"):
            assert data["services"][service]["name"]
            assert data["services"][service]["description"]
        assert "{reason}" in data["exceptions"]["garage_control_error"]["message"]
