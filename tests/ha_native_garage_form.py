"""Real HA form schemas in memory; no accounts, listeners or physical devices."""

import asyncio
import importlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS

import pytest

from homeassistant.core import HomeAssistant
import voluptuous as vol

from ha_native_garage import MemoryEntries, _binding
from test_options_ui import parked_coordinator


def test_native_suggestions_required_fields_and_screenshot_recovery():
    async def exercise():
        module = importlib.import_module("custom_components.roborock_plus.config_flow")
        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            entry = NS(entry_id="memory-form", options={}, data={}, runtime_data=NS(
                v1=[parked_coordinator("memory-robot")],
            ))
            hass.config_entries = MemoryEntries(entry)
            hass.states.async_set("cover.memory", "closed", {"supported_features": 11})

            class Options(module.RoborockOptionsFlowHandler):
                @property
                def config_entry(self):
                    return entry

            flow = Options(entry)
            flow.hass = hass
            flow.context = {}
            flow.handler = "roborock_plus"
            flow.flow_id = "memory-form-flow"
            menu = await flow.async_step_garage_select()
            assert menu["step_id"] == "garage_menu"
            assert menu["menu_options"] == ["garage_geometry", "garage"]
            page = await flow.async_step_garage_geometry()
            assert page["step_id"] == "garage_geometry"
            page = await flow.async_step_garage_geometry(page["data_schema"]({
                "enabled": True, "door_type": "unconfigured",
            }))
            assert page["step_id"] == "garage"
            page = await flow.async_step_garage(page["data_schema"]({
                "enabled": True, "cover_entity_id": "cover.memory",
                "open_source": "timed", "close_source": "contact", "task_door_mode": "after_exit",
            }))
            assert page["step_id"] == "garage_feedback"
            with pytest.raises(vol.Invalid):
                page["data_schema"]({"close_contact": "binary_sensor.memory_closed"})
            page = await flow.async_step_garage_feedback(page["data_schema"]({
                "close_contact": "binary_sensor.memory_closed", "close_contact_state": "off",
            }))
            assert page["step_id"] == "garage_timing"
            markers = {marker.schema: marker for marker in page["data_schema"].schema}
            assert isinstance(markers["open_travel_seconds"], vol.Required)
            assert isinstance(markers["dock_settle_seconds"], vol.Required)
            assert isinstance(markers["allow_estimated"], vol.Optional)
            with pytest.raises(vol.Invalid):
                page["data_schema"]({})
            suggested = page["data_schema"]({"open_travel_seconds": 35})
            assert suggested["travel_margin_seconds"] == 10
            assert "contact_settle_seconds" not in markers
            assert "contact_settle_seconds" not in suggested
            assert suggested["operation_timeout_seconds"] == 90
            assert suggested["dock_settle_seconds"] == 5
            assert suggested["allow_estimated"] is False
            assert suggested["handover_confirmed"] is False

            denied = await flow.async_step_garage_timing(suggested)
            assert denied["errors"]["base"] == "estimated_risk_not_accepted"
            assert "garage_bindings" not in flow.options

            # The exact screenshot values are accepted as numeric input but
            # rejected by the cross-field safety rule, with visible context.
            attempted = {**suggested, "operation_timeout_seconds": 21,
                         "allow_estimated": True, "handover_confirmed": True}
            denied = await flow.async_step_garage_timing(attempted)
            assert denied["errors"]["base"] == "operation_timeout_too_short"
            assert denied["errors"]["operation_timeout_seconds"] == "operation_timeout_too_short"
            assert denied["description_placeholders"]["current_timeout"] == "21"
            assert denied["description_placeholders"]["required_wait"] == "45"
            assert denied["data_schema"]({})["operation_timeout_seconds"] == 21
            assert "garage_bindings" not in flow.options

            resources = Path(__file__).resolve().parents[1]/"custom_components/roborock_plus"
            for filename in ("strings.json", "translations/en.json", "translations/zh-Hans.json"):
                errors = json.loads((resources/filename).read_text(encoding="utf-8"))["options"]["error"]
                # These are the same substitutions HA's options dialog passes
                # to localize for both its top alert and its field message.
                message = errors[denied["errors"]["base"]].format(**denied["description_placeholders"])
                assert "21" in message and "45" in message

            corrected = denied["data_schema"]({"operation_timeout_seconds": 90})
            saved = await flow.async_step_garage_timing(corrected)
            assert saved["type"] == "create_entry"
            assert saved["data"] is None
            binding = entry.options["garage_bindings"]["memory-robot"]
            assert binding["open_travel_seconds"] == 35
            assert binding["operation_timeout_seconds"] == 90
            assert binding["close_contact_state"] == "off"
            assert binding["contact_settle_seconds"] == 0
            assert "close_travel_seconds" not in binding
            assert "position_settle_seconds" not in binding
            await hass.async_block_till_done()
    asyncio.run(exercise())


@pytest.mark.parametrize("mode,features,error", [
    ("after_exit", 1, "unsupported_cover"),
    ("after_exit", 3, "unsupported_cover_stop"),
    ("after_exit", 11, None),
    ("hold_open", 3, None),
])
def test_native_timing_shortcut_preserves_contact_delay_and_rechecks_cover(mode, features, error):
    async def exercise():
        module = importlib.import_module("custom_components.roborock_plus.config_flow")
        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            binding = dict(_binding(), task_door_mode=mode, contact_settle_seconds=2,
                           operation_timeout_seconds=30, dock_settle_seconds=5)
            entry = NS(entry_id="memory-timing", options={"garage_bindings": {"robot": binding}},
                       data={}, runtime_data=NS(v1=[parked_coordinator("robot")]))
            hass.config_entries = MemoryEntries(entry)
            hass.states.async_set(binding["cover_entity_id"], "closed", {"supported_features": features})

            class Options(module.RoborockOptionsFlowHandler):
                @property
                def config_entry(self):
                    return entry

            flow = Options(entry)
            flow.hass = hass
            flow.context = {}
            flow.handler = "roborock_plus"
            flow.flow_id = "memory-timing-flow"
            menu = await flow.async_step_garage_select()
            assert menu["menu_options"] == ["garage_geometry", "garage", "garage_timing"]
            timing = await flow.async_step_garage_timing()
            assert "contact_settle_seconds" not in {m.schema for m in timing["data_schema"].schema}
            result = await flow.async_step_garage_timing(timing["data_schema"]({
                "operation_timeout_seconds": 32,
            }))
            if error:
                assert result["step_id"] == "garage"
                assert result["errors"]["base"] == result["errors"]["cover_entity_id"] == error
                assert entry.options["garage_bindings"]["robot"] == binding
            else:
                assert result["type"] == "create_entry"
                saved = entry.options["garage_bindings"]["robot"]
                assert saved["operation_timeout_seconds"] == 32
                assert saved["contact_settle_seconds"] == 2
            await hass.async_block_till_done()

    asyncio.run(exercise())
