"""Read-only diagnostics with real option shapes and local device doubles."""

import asyncio
import json
from types import SimpleNamespace as NS

from custom_components.roborock_plus.coordinator import RoborockCoordinators
from custom_components.roborock_plus.diagnostics import async_get_config_entry_diagnostics
from custom_components.roborock_plus.door_sweep_store import STORAGE_KEY as SWEEPS
from custom_components.roborock_plus.safe_zone_store import STORAGE_KEY as ZONES


def snapshot(hass, entry):
    return asyncio.run(async_get_config_entry_diagnostics(hass, entry))


def test_diagnostics_only_export_safe_cached_values():
    def forbidden():
        raise AssertionError("must not refresh the controller or serialize SDK traits")

    duid = "private-robot"
    device = NS(
        diagnostic_data=forbidden, product=NS(model="roborock.vacuum.a01"),
        is_local_connected=True, is_connected=True,
    )
    timing = {"sent_at": 12.0, "ack_at": None, "push_at": 12.5, "confirmed_at": 12.7}
    controller = NS(
        phase="held_at_door", held_at_door=True, last_error="pause_not_confirmed",
        task_in_progress=True, refresh=forbidden, return_pause_timing=timing,
        state=NS(open=NS(quality="measured", source="contact"),
                 close=NS(quality="estimated", source="position")),
    )
    stats = {"rpc_ms": {"last": 3, "p95": 8, "max": 12}, "counts": {"accepted": 54}}
    robot = NS(
        device=device, duid=duid, garage_setup_error=None, is_official_cloud=False,
        garage_runtime=NS(controller=controller, _safety=NS(issue="door_not_open")),
        map_pipeline_stats=stats, is_stuck=True, stuck_seconds=95,
        is_stuck_detection_enabled=True, stuck_is_backstop=False,
    )
    sweep = {"revision": "a" * 64, "passage_reference_version": 3,
             "parked_position": {"x": 961234}, "map_reference": b"private-map"}
    hass = NS(data={
        SWEEPS: NS(get_loaded={duid: sweep}.get),
        ZONES: NS(get_loaded={duid: NS(zone={"x": 961234})}.get),
    })
    entry = NS(
        data={"username": "private-email", "base_url": "https://private-url",
              "user_data": {"token": "private-token", "localKey": "private-key"}},
        options={"v1_map_position_poll_interval": 5, "password": "private-password",
                 "garage_initialized_duids": [duid], "raw": b"private-map",
                 "garage_bindings": {duid: {"enabled": True, "open_source": "contact",
                     "open_contact": "binary_sensor.private", "cover_entity_id": "cover.private",
                     "controlled_exit_x": 961234, "custom": {"secret": "private-value"}}}},
        runtime_data=RoborockCoordinators([robot], [], [], [NS(device=device)]),
    )
    result = snapshot(hass, entry)
    assert {"password", "raw", "garage_initialized_duids"}.isdisjoint(result["options"])
    wire = json.dumps(result, allow_nan=False)
    assert "private" not in wire and "961234" not in wire
    assert "config_entry" in result
    assert result["options"]["v1_map_position_poll_interval"] == 5
    binding = result["options"]["garage_bindings"]["**REDACTED-0**"]
    assert binding["enabled"] and binding["open_source"] == "contact"
    first, second = result["coordinators"].values()
    assert "garage" not in second
    assert first["product"]["model"] == device.product.model
    garage = first["garage"]
    assert garage["phase"] == "held_at_door" and garage["held_at_door"]
    assert garage["last_error"] == "pause_not_confirmed" and garage["task_in_progress"]
    assert garage["safety_issue"] == "door_not_open"
    assert garage["open_source"] == "contact" and garage["open_quality"] == "measured"
    assert garage["close_source"] == "position" and garage["close_quality"] == "estimated"
    assert garage["return_pause_timing"] == timing
    assert first["door_sweep"] == {"revision": "a" * 64, "passage_reference_version": 3}
    assert first["safe_zone_configured"] and first["map_pipeline"] == stats
    assert first["stuck_detection"]["is_stuck"] and first["stuck_detection"]["seconds"] == 95
    assert first["connection"]["local"] and not first["connection"]["official_cloud"]
    timing["ack_at"] = 42
    assert garage["return_pause_timing"]["ack_at"] is None
    assert entry.options["garage_bindings"][duid]["controlled_exit_x"] == 961234


def test_partial_setup_and_unconfigured_robot_have_no_side_effects():
    hass = NS(data={})
    entry = NS(data={}, options={})
    assert snapshot(hass, entry)["coordinators"] == {}
    robots = [NS(duid="one"), NS(duid="two", garage_setup_error="garage_reload_blocked")]
    entry.runtime_data = RoborockCoordinators(robots, [], [], [])
    first, second = snapshot(hass, entry)["coordinators"].values()
    assert first["garage"]["phase"] is None
    assert second["garage"]["garage_setup_error"] == "garage_reload_blocked"
    assert second["garage"]["phase"] == "blocked"
    assert second["door_sweep"] is None and second["safe_zone_configured"] is None
    assert hass.data == {}


def test_bad_record_and_unloaded_binding_cannot_leak_or_match_another_device():
    hass = NS(data={
        SWEEPS: NS(get_loaded=lambda duid: {"revision": b"private", "passage_reference_version": 3}),
        ZONES: NS(_loaded=False),
    })
    entry = NS(
        data={}, options={"garage_bindings": {"private-offline": {"enabled": False}}},
        runtime_data=RoborockCoordinators([NS(duid="private-one")], [NS()], [], []),
    )
    result = snapshot(hass, entry)
    first = result["coordinators"]["**REDACTED-0**"]
    assert first["door_sweep"] == {"invalid": True}
    assert first["safe_zone_configured"] is None
    bindings = result["options"]["garage_bindings"]
    assert bindings and bindings.keys().isdisjoint(result["coordinators"])
    assert "private" not in json.dumps(result)
