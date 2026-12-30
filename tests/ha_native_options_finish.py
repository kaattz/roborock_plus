"""Real HA options completion with its existing config-entry update listener.

Run explicitly in the isolated Linux HA dependency environment. The entry is
registered in memory without setup; only the reload boundary is replaced, so no
account, integration setup, network connection, or device action is possible.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
import importlib
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace

import pytest

from homeassistant.config_entries import ConfigEntries, ConfigEntry, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from ha_native_garage import options_schema_input
from test_options_ui import parked_coordinator


PACKAGE = "custom_components.roborock_plus"


@pytest.mark.parametrize("route", [
    "polling_drawables", "active_clean", "garage_enabled", "garage_disabled_draft", "controlled_exit",
    "geometry_disabled_draft",
])
def test_real_options_manager_finishes_with_one_existing_listener_reload(route):
    async def exercise():
        integration = importlib.import_module(PACKAGE)
        flow_module = importlib.import_module(f"{PACKAGE}.config_flow")
        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            hass.config_entries = ConfigEntries(hass, {})
            previous = {
                "garage_initialized_duids": ["previous-robot"],
                "garage_bindings": {"previous-robot": {"enabled": False}},
                "retained_option": "kept",
            }
            ordinary_only = route in {"polling_drawables", "active_clean"}
            if not ordinary_only:
                # These independent menu branches must preserve the last display save.
                previous.update(v1_local_status_poll_interval=3, show_rooms=True,
                                show_background=False, drawables={"path": False})
            entry = ConfigEntry(
                version=1, minor_version=1, domain="roborock_plus", title="Memory robot",
                source=SOURCE_USER, data={}, options=previous, unique_id="memory-account",
                discovery_keys=MappingProxyType({}), subentries_data=(),
            )
            entry.runtime_data = SimpleNamespace(v1=[parked_coordinator("memory-robot")])
            hass.states.async_set("cover.memory_garage", "closed", {"supported_features": 11})
            if route == "active_clean":
                from test_garage_charge_command import build

                runtime, robot = build()
                finished = asyncio.Event()
                monitor = runtime._sequence_task = asyncio.create_task(finished.wait())
                entry.runtime_data.v1[0].garage_runtime = runtime
                entry.runtime_data.options_reload_pending = False
                integration._watch_deferred_options(hass, entry)
            # Register without ConfigEntries.async_add: that API also sets up
            # the integration and could attempt account access.
            hass.config_entries._entries[entry.entry_id] = entry
            reload_requests = []

            async def memory_reload(entry_id):
                reload_requests.append(entry_id)
                return True

            hass.config_entries.async_reload = memory_reload
            hass.data["roborock_plus_options_snapshot"] = {entry.entry_id: deepcopy(previous)}
            listener_calls = []

            async def existing_listener(listener_hass, listener_entry):
                listener_calls.append(deepcopy(dict(listener_entry.options)))
                await integration._async_options_updated(listener_hass, listener_entry)

            remove_listener = entry.add_update_listener(existing_listener)
            assert len(entry.update_listeners) == 1
            flow = flow_module.RoborockOptionsFlowHandler(entry)
            flow.hass = hass
            flow.handler = entry.entry_id
            flow.flow_id = "isolated-options-finish"
            flow.context = {}
            page = await flow.async_step_init()
            assert page["type"] is FlowResultType.MENU and page["step_id"] == "init"
            assert page["menu_options"] == ["drawables", "garage_select"]
            if ordinary_only:
                display = await flow.async_step_drawables()
                ordinary = options_schema_input(display["data_schema"], {
                    "v1_local_status_poll_interval": 3, "v1_map_position_poll_interval": 5,
                    "clean_command_watch_timeout": 90, "v1_stuck_detection_enabled": True,
                    "v1_stuck_window": 120, "v1_stuck_radius": 200,
                    "show_background": False, "show_rooms": route != "active_clean", "show_walls": True,
                    "path": False,
                })
                page = await flow.async_step_drawables(ordinary)
            else:
                menu = await flow.async_step_garage_select()
                assert menu["type"] is FlowResultType.MENU and menu["step_id"] == "garage_menu"
                assert menu["menu_options"] == ["garage_geometry", "garage"]
                geometry_first = route in {"garage_enabled", "geometry_disabled_draft"}
                page = await (flow.async_step_garage_geometry() if geometry_first else flow.async_step_garage())
                values = {
                    "enabled": not route.endswith("disabled_draft"), "cover_entity_id": "cover.memory_garage",
                    "task_door_mode": "after_exit", "door_type": "unconfigured",
                }
                if values["enabled"]:
                    values.update({
                        "controlled_exit_enabled": route == "controlled_exit",
                        "open_source": "contact", "close_source": "contact",
                        "open_contact": "binary_sensor.memory_open", "open_contact_state": "on",
                        "close_contact": "binary_sensor.memory_closed", "close_contact_state": "off",
                        "operation_timeout_seconds": 3,
                        "dock_settle_seconds": 5, "handover_confirmed": True,
                    })
                visited = []
                while page["type"] is FlowResultType.FORM:
                    assert not page["errors"]
                    assert page["step_id"] not in visited
                    visited.append(page["step_id"])
                    fields = {marker.schema for marker in page["data_schema"].schema}
                    assert not {"show_advanced_settings", "contact_settle_seconds"} & fields
                    submitted = page["data_schema"]({key: value for key, value in values.items() if key in fields})
                    if route == "controlled_exit" and page["step_id"] == "garage_timing":
                        assert "controlled_exit_timeout_seconds" not in submitted
                        page = await flow.async_step_garage_timing(submitted)
                        assert page.get("step_id") == "garage_timing" and not page["errors"]
                        assert page["description_placeholders"]["exit_from_dock"]
                        assert dict(entry.options) == previous
                        assert listener_calls == reload_requests == []
                        submitted = page["data_schema"]({})
                        assert submitted["controlled_exit_distance_mm"] == 623
                        assert submitted["controlled_exit_timeout_seconds"] == 120
                        submitted["controlled_exit_distance_mm"] = 750
                    page = await getattr(flow, f"async_step_{page['step_id']}")(submitted)
                hardware = ["garage", "garage_feedback", "garage_timing"]
                assert visited == {
                    "garage_enabled": ["garage_geometry", *hardware],
                    "controlled_exit": [*hardware, "garage_geometry"],
                    "garage_disabled_draft": ["garage"],
                    "geometry_disabled_draft": ["garage_geometry"],
                }[route]
            assert page["type"] is FlowResultType.CREATE_ENTRY
            if ordinary_only:
                assert dict(entry.options) == previous
                assert listener_calls == reload_requests == []
            else:
                assert page["data"] is None
                assert dict(entry.options) != previous

            result = await hass.config_entries.options.async_finish_flow(flow, page)
            await hass.async_block_till_done()
            assert result["type"] is FlowResultType.CREATE_ENTRY
            if ordinary_only:
                assert dict(entry.options) == result["data"]
            else:
                assert result["data"] is None
            assert entry.options["v1_local_status_poll_interval"] == 3
            assert entry.options["show_rooms"] is (route != "active_clean")
            assert entry.options["show_background"] is False
            assert entry.options["drawables"]["path"] is False
            assert entry.options["retained_option"] == "kept"
            assert entry.options["garage_initialized_duids"] == ["previous-robot"]
            assert entry.options["garage_bindings"]["previous-robot"] == {"enabled": False}
            if not ordinary_only:
                saved = entry.options["garage_bindings"]["memory-robot"]
                assert saved["enabled"] is values["enabled"]
                if saved["enabled"]:
                    assert saved["contact_settle_seconds"] == 0
                    assert saved["door_type"] == "unconfigured"
                if route == "controlled_exit":
                    assert saved["controlled_exit_enabled"]
                    assert saved["controlled_exit_distance_mm"] == 750
                    assert saved["controlled_exit_timeout_seconds"] == 120
                assert saved["task_door_mode"] == "after_exit"
                if not saved["enabled"]:
                    assert "open_source" not in saved
            assert listener_calls == [dict(entry.options)]
            if route == "active_clean":
                assert not runtime._closed and not monitor.done()
                assert reload_requests == []
                finished.set()
                await monitor
                runtime.publish()
                await asyncio.sleep(0)
                await hass.async_block_till_done()
                assert runtime._closed and robot.events == []
            assert reload_requests == [entry.entry_id]

            # Saving the same options again must not fire the listener twice.
            await hass.config_entries.options.async_finish_flow(flow, page)
            await hass.async_block_till_done()
            assert len(listener_calls) == 1
            assert reload_requests == [entry.entry_id]

            # The existing listener deliberately ignores journal-initialization
            # metadata while HA still writes it into the entry's options.
            metadata_result = {**page, "data": deepcopy(dict(entry.options))}
            metadata_result["data"]["garage_initialized_duids"] = ["previous-robot", "memory-robot"]
            await hass.config_entries.options.async_finish_flow(flow, metadata_result)
            await hass.async_block_till_done()
            assert entry.options["garage_initialized_duids"] == ["previous-robot", "memory-robot"]
            assert len(listener_calls) == 2
            assert reload_requests == [entry.entry_id]
            remove_listener()

    asyncio.run(exercise())


def test_native_exit_authorization_is_written_once_in_the_locked_callback():
    """Use the native schema and flow manager with an in-memory garage and reload."""
    from test_options_ui import _valid_garage

    async def exercise():
        integration = importlib.import_module(PACKAGE)
        flow_module = importlib.import_module(f"{PACKAGE}.config_flow")
        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            hass.config_entries = ConfigEntries(hass, {})
            binding = dict(_valid_garage(), controlled_exit_enabled=True,
                           controlled_exit_distance_mm=630, controlled_exit_timeout_seconds=120)
            hass.states.async_set("cover.door", "closed", {"supported_features": 3})
            previous = {"garage_control_version": 1, "garage_bindings": {"robot": binding}}
            entry = ConfigEntry(
                version=1, minor_version=1, domain="roborock_plus", title="Memory robot",
                source=SOURCE_USER, data={}, options=previous, unique_id="memory-account",
                discovery_keys=MappingProxyType({}), subentries_data=(),
            )
            events = []

            async def change(action, revision, save):
                assert action == "arm" and revision == "xyz"
                # This isolated coordinator has no background polling. Model
                # the last dock poll under the lock, after the preview.
                coordinator.garage_status_sample = parked_coordinator("robot").garage_status_sample
                save(dict(binding, exit_verification_pending=True))
                assert entry.options["garage_bindings"]["robot"]["exit_verification_pending"]
                events.append("saved")

            def preview():
                return {
                    "mode": "legacy", "supervision": "none", "geometry_valid": True,
                    "permitted": False, "revision": "xyz", "review_revision": "checked",
                    "target": {"x": 12, "y": 42},
                }

            old = SimpleNamespace(
                fixed_review={"physical_revision": "checked"},
                diagnostic_exit_clearance=preview, exit_clearance=preview,
                async_exit_options=change, publish=lambda: events.append("publish"),
                shutdown=lambda: events.append("shutdown"),
                notify=events.append,
            )
            coordinator = parked_coordinator("robot")
            coordinator.garage_runtime = old
            entry.runtime_data = SimpleNamespace(v1=[coordinator])
            hass.config_entries._entries[entry.entry_id] = entry
            hass.data["roborock_plus_options_snapshot"] = {entry.entry_id: deepcopy(previous)}

            async def reload(entry_id):
                assert entry_id == entry.entry_id
                events.append("reload")
                coordinator.garage_runtime = SimpleNamespace(finish_exit_reload=events.append)
                return True

            hass.config_entries.async_reload = reload
            remove_listener = entry.add_update_listener(integration._async_options_updated)
            flow = flow_module.RoborockOptionsFlowHandler(entry)
            flow.hass = hass
            flow.handler = entry.entry_id
            flow.flow_id = "isolated-exit-options"
            flow.context = {}
            menu = await flow.async_step_garage_select()
            assert menu["type"] is FlowResultType.MENU and menu["step_id"] == "garage_menu"
            assert menu["menu_options"] == ["garage_geometry", "garage", "garage_timing", "garage_exit"]
            review = await flow.async_step_garage_exit()
            result = await flow.async_step_garage_exit(
                review["data_schema"]({"action": "arm", "physical_checked": True})
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY and result["data"] is None
            await hass.config_entries.options.async_finish_flow(flow, result)
            await hass.async_block_till_done()
            assert events == ["saved", "publish", "shutdown", "reload", old]
            remove_listener()

    asyncio.run(exercise())
