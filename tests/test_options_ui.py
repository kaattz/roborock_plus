import json
import ast
import asyncio
import math
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
CONFIG_FLOW = ROOT / "custom_components" / "roborock_plus" / "config_flow.py"
TRANSLATIONS_DIR = ROOT / "custom_components" / "roborock_plus" / "translations"


def test_status_polling_option_uses_number_box_selector() -> None:
    config_flow = CONFIG_FLOW.read_text(encoding="utf-8")

    assert "NumberSelector(" in config_flow
    assert "NumberSelectorMode.BOX" in config_flow


def test_status_polling_option_description_shows_current_interval() -> None:
    for translation_file in TRANSLATIONS_DIR.glob("*.json"):
        data = json.loads(translation_file.read_text(encoding="utf-8"))
        description = data["options"]["step"]["drawables"]["description"]

        assert "{current_interval}" in description


def test_options_flow_combines_status_polling_and_drawables() -> None:
    config_flow = CONFIG_FLOW.read_text(encoding="utf-8")

    drawables_step = config_flow.split("async def async_step_drawables", 1)[1].split(
        "return self.async_show_form", 1
    )[0]

    assert "CONF_V1_LOCAL_STATUS_POLL_INTERVAL" in drawables_step
    assert "CONF_SHOW_BACKGROUND" in drawables_step
    assert "self._finish_options" in drawables_step


def test_options_flow_no_longer_exposes_the_flat_garage_guard() -> None:
    """The flat guard is retired; offering its options again would be a lie.

    It could only open/close a door and knew nothing about tasks or the robot's
    position, so every cover decision now belongs to the native controller.
    """
    config_flow = CONFIG_FLOW.read_text(encoding="utf-8")

    assert "EntitySelector(" in config_flow
    assert "CONF_GARAGE_GUARD_ENABLED" not in config_flow
    assert "CONF_GARAGE_DOOR_ENTITY_ID" not in config_flow
    assert "CONF_GARAGE_OPEN_SCRIPT_ENTITY_ID" not in config_flow


def test_options_flow_exposes_map_position_interval() -> None:
    config_flow = CONFIG_FLOW.read_text(encoding="utf-8")

    drawables_step = config_flow.split("async def async_step_drawables", 1)[1].split(
        "return self.async_show_form", 1
    )[0]

    assert "CONF_V1_MAP_POSITION_POLL_INTERVAL" in drawables_step
    assert "NumberSelector(" in drawables_step


def test_map_position_interval_description_is_translated() -> None:
    """A safety-relevant option must explain itself in every translation."""
    for translation_file in TRANSLATIONS_DIR.glob("*.json"):
        data = json.loads(translation_file.read_text(encoding="utf-8"))
        step = data["options"]["step"]["drawables"]
        key = "v1_map_position_poll_interval"

        assert key in step["data"], translation_file.name
        assert key in step["data_description"], translation_file.name
        assert "{current_map_interval}" in step["description"], translation_file.name


def test_options_description_shows_both_intervals() -> None:
    for translation_file in TRANSLATIONS_DIR.glob("*.json"):
        data = json.loads(translation_file.read_text(encoding="utf-8"))
        description = data["options"]["step"]["drawables"]["description"]

        assert "{current_interval}" in description, translation_file.name
        assert "{current_map_interval}" in description, translation_file.name


def parked_coordinator(duid):
    now = datetime.now(timezone.utc)
    status = dict(state="charging", in_cleaning=0, in_returning=0)
    return SimpleNamespace(
        duid=duid, device=SimpleNamespace(name=duid), last_update_success=True,
        update_interval=timedelta(seconds=5),
        properties_api=SimpleNamespace(status=SimpleNamespace(**status)),
        garage_status_sample=dict(status, request_started_at=now, sampled_at=now),
    )


def _options_handler(options=None, robots=("robot-a",)):
    """Execute the actual OptionsFlow class with small native-form substitutes.

    No HA runtime is installed in this repository's unit-test environment. The
    product methods are extracted from their real AST instead of copied here.
    """
    tree = ast.parse(CONFIG_FLOW.read_text(encoding="utf-8"))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "RoborockOptionsFlowHandler")
    scope = {node.id: node.id.removeprefix("CONF_").lower() for node in ast.walk(cls) if isinstance(node, ast.Name) and node.id.isupper()}
    module_path = CONFIG_FLOW.parent / "garage_config.py"
    if module_path.exists():
        spec = spec_from_file_location("garage_options_config", module_path)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        scope.update(vars(module))
    spec = spec_from_file_location("binding_guard", CONFIG_FLOW.parent / "garage_binding_guard.py")
    guard = module_from_spec(spec)
    spec.loader.exec_module(guard)
    scope["binding_blocker"] = guard.binding_blocker
    scope["binding_changes_control"] = guard.binding_changes_control
    class Marker:
        def __init__(self, key, **kwargs):
            self.key = key
            self.schema = key
            self.default = kwargs.get("default")
            self.description = kwargs.get("description", {})
    class Base:
        def async_show_menu(self, **kwargs):
            return {"type": "menu", **kwargs}
        def async_show_form(self, **kwargs):
            return {"type": "form", **kwargs}
        def async_create_entry(self, **kwargs):
            return {"type": "create_entry", **kwargs}
        def async_abort(self, **kwargs):
            return {"type": "abort", **kwargs}
    class Section:
        def __init__(self, schema, options=None):
            self.schema = schema
            self.options = options or {}
    async def translations(hass, language, category, integrations):
        filename = "zh-Hans.json" if language == "zh-Hans" else "en.json"
        step = json.loads((TRANSLATIONS_DIR / filename).read_text(encoding="utf-8"))["options"]["step"]["drawables"]
        return {
            f"component.roborock_plus.options.step.drawables.sections.monitoring.data.{key}": label
            for key, label in step["sections"]["monitoring"]["data"].items()
        }
    scope.update({
        "deepcopy": deepcopy,
        "OptionsFlow": Base,
        "section": Section,
        "math": math,
        "async_get_translations": translations,
        "vol": SimpleNamespace(Required=Marker, Optional=Marker, Schema=lambda value: value),
        "NumberSelector": lambda config: config,
        "_OptionsNumberSelector": lambda config: config,
        "NumberSelectorConfig": dict,
        "NumberSelectorMode": SimpleNamespace(BOX="box"),
        "EntitySelector": lambda config: config,
        "EntitySelectorConfig": dict,
        "SelectSelector": lambda config: config,
        "SelectSelectorConfig": dict,
        "SelectSelectorMode": SimpleNamespace(DROPDOWN="dropdown"),
        "CoverEntityFeature": SimpleNamespace(OPEN=1, CLOSE=2, STOP=8),
        "DOMAIN": "roborock_plus",
        "DRAWABLES": "drawables",
        "DEFAULT_DRAWABLES": {},
        "is_official_cloud_url": lambda _: False,
        "resolve_map_position_intervals": lambda *args, **kwargs: (SimpleNamespace(total_seconds=lambda: 5), None),
    })
    for key in tuple(scope):
        if key.startswith(("MIN_", "MAX_", "DEFAULT_")) and key != "DEFAULT_DRAWABLES":
            # Neutralize tuning constants so assertions do not depend on
            # production numbers. The controlled-exit waypoint is different: it
            # is a measured coordinate the UI must show verbatim, so stubbing it
            # would make the "defaults describe the geometry" test meaningless.
            if key.startswith("DEFAULT_CONTROLLED_EXIT"):
                continue
            scope[key] = 5
    # The form method now validates numeric ranges itself; use real constants
    # from their dependency-free declarations instead of placeholder bounds.
    for filename in ("v1_status_polling.py", "v1_map_position.py", "clean_command_watch.py", "v1_stuck_detection.py"):
        constants = ast.parse((CONFIG_FLOW.parent / filename).read_text(encoding="utf-8"))
        for node in constants.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id.startswith(("MIN_", "MAX_", "DEFAULT_")):
                        try:
                            scope[target.id] = ast.literal_eval(node.value)
                        except ValueError:
                            pass
    extract = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), cls], type_ignores=[])
    exec(compile(ast.fix_missing_locations(extract), str(CONFIG_FLOW), "exec"), scope)
    entry = SimpleNamespace(
        entry_id="entry-a", options=options or {}, data={},
        runtime_data=SimpleNamespace(v1=[parked_coordinator(duid) for duid in robots]),
    )
    def update(entry, *, options):
        entry.options = options
        return True

    handler = scope["RoborockOptionsFlowHandler"](entry)
    handler.config_entry = entry
    handler.hass = SimpleNamespace(
        config=SimpleNamespace(language="zh-Hans"),
        states=SimpleNamespace(get=lambda _: SimpleNamespace(state="closed", attributes={"supported_features": 11})),
        config_entries=SimpleNamespace(async_entries=lambda domain: [entry], async_update_entry=update),
    )
    return handler


def _normal_options():
    return {
        "v1_local_status_poll_interval": 3,
        "v1_map_position_poll_interval": 5,
        "clean_command_watch_timeout": 90,
        "v1_stuck_detection_enabled": True,
        "v1_stuck_window": 120,
        "v1_stuck_radius": 200,
        "show_background": False,
        "show_rooms": True,
        "show_walls": True,
        "path": True,
    }


def _valid_garage():
    return {
        "enabled": True, "cover_entity_id": "cover.door", "task_door_mode": "hold_open",
        "open_source": "timed", "close_source": "timed", "open_travel_seconds": 40,
        "close_travel_seconds": 45, "travel_margin_seconds": 1, "contact_settle_seconds": 1,
        "position_settle_seconds": 1, "operation_timeout_seconds": 90, "dock_settle_seconds": 5,
        "allow_estimated": True, "handover_confirmed": True,
    }


def _submit_garage(handler, values):
    """Follow the real native steps using only fields visible on each page."""
    page = asyncio.run(handler.async_step_garage())
    for _ in range(4):
        if page["type"] != "form":
            return page
        visible = {marker.key for marker in page["data_schema"]}
        submitted = {key: value for key, value in values.items() if key in visible}
        if page["step_id"] == "garage_geometry":
            submitted.setdefault("door_type", "unconfigured")
        method = getattr(handler, f"async_step_{page['step_id']}")
        page = asyncio.run(method(submitted))
        if page.get("errors"):
            return page
    return page


def test_native_garage_entry_preserves_combined_options_and_selects_current_v1():
    saved_display = asyncio.run(_options_handler().async_step_drawables(_normal_options()))["data"]
    handler = _options_handler(saved_display)
    result = asyncio.run(handler.async_step_garage_select())
    assert result["type"] == "menu" and result["step_id"] == "garage_menu"
    assert result["menu_options"] == ["garage_geometry", "garage"]
    assert handler._garage_duid == "robot-a"
    assert handler.options["v1_local_status_poll_interval"] == 3
    assert handler.options["drawables"] == {"path": True}
    assert "do_configure_garage" not in handler.options["drawables"]
    result = _submit_garage(handler, _valid_garage())
    assert result["type"] == "create_entry"
    assert result["data"] is None
    saved = handler.config_entry.options
    assert saved["garage_control_version"] == 1
    assert saved["garage_bindings"]["robot-a"]["cover_entity_id"] == "cover.door"
    assert saved["drawables"] == {"path": True}


def test_multi_robot_menu_edits_only_selected_enabled_robots_timing():
    bindings = {"robot-a": {"enabled": False}, "robot-b": _valid_garage()}
    handler = _options_handler({"garage_bindings": deepcopy(bindings)}, robots=tuple(bindings))
    select = asyncio.run(handler.async_step_garage_select())
    assert select["step_id"] == "garage_select" and _page_keys(select) == {"duid"}
    for duid in bindings:
        menu = asyncio.run(handler.async_step_garage_select({"duid": duid}))
        assert menu["step_id"] == "garage_menu"
        assert handler._garage_duid == duid
        assert menu["menu_options"] == ["garage_geometry", "garage"] + (
            ["garage_timing"] if duid == "robot-b" else []
        )
    page = asyncio.run(handler.async_step_garage_timing())
    assert "operation_timeout_seconds" in _page_keys(page)
    result = asyncio.run(handler.async_step_garage_timing({"operation_timeout_seconds": 115}))
    assert result["type"] == "create_entry"
    bindings["robot-b"]["operation_timeout_seconds"] = 115
    assert handler.config_entry.options["garage_bindings"] == bindings


def test_previous_options_submit_still_saves_in_one_page():
    result = asyncio.run(_options_handler().async_step_drawables(_normal_options()))
    assert result["type"] == "create_entry"
    assert result["data"]["drawables"] == {"path": True}


@pytest.mark.parametrize("page", ["drawables", "garage_geometry", "garage_timing"])
def test_open_options_form_cannot_overwrite_a_newer_dimensions_save(page):
    binding = dict(_valid_garage(), door_type="lift_up", safety_margin_mm=70)
    handler = _options_handler({"garage_bindings": {"robot-a": binding}})
    if page != "drawables":
        asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
        asyncio.run(handler.async_step_garage_geometry())
    # Another editor has just saved new measurements through the ConfigEntry.
    handler.config_entry.options = {"garage_bindings": {"robot-a": dict(binding, safety_margin_mm=80)}}
    submitted = _normal_options() if page == "drawables" else {"safety_margin_mm": 75}
    result = asyncio.run(getattr(handler, f"async_step_{page}")(submitted))
    assert result == {"type": "abort", "reason": "options_changed"}
    assert handler.config_entry.options["garage_bindings"]["robot-a"]["safety_margin_mm"] == 80


@pytest.mark.parametrize("page", ["drawables", "garage_geometry"])
def test_option_flow_preserves_newer_journal_metadata(page):
    binding = dict(_valid_garage(), door_type="lift_up", safety_margin_mm=70)
    current = {"garage_bindings": {"robot-a": binding}, "garage_initialized_duids": ["robot-a"]}
    handler = _options_handler(current)
    if page == "garage_geometry":
        asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    handler.config_entry.options = {**current, "garage_initialized_duids": ["robot-a", "robot-b"]}
    submitted = _normal_options() if page == "drawables" else {"safety_margin_mm": 75}
    result = asyncio.run(getattr(handler, f"async_step_{page}")(submitted))
    assert result["type"] == "create_entry"
    saved = handler.config_entry.options if page == "garage_geometry" else result["data"]
    assert saved["garage_initialized_duids"] == ["robot-a", "robot-b"]


def test_new_native_binding_has_no_implicit_sources_or_safety_durations():
    handler = _options_handler()
    result = asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    assert result["step_id"] == "garage_menu" and "garage" in result["menu_options"]
    result = asyncio.run(handler.async_step_garage())
    schema = {marker.key: marker for marker in result["data_schema"]}
    assert len(schema) <= 6
    for field in ("open_source", "close_source"):
        assert schema[field].default is None, field
    assert schema["enabled"].default is False
    assert schema["task_door_mode"].default == "after_exit"


def test_incomplete_draft_saves_but_cannot_be_enabled():
    handler = _options_handler()
    asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    result = _submit_garage(handler, {"enabled": False, "cover_entity_id": "cover.door"})
    assert result["data"] is None
    assert handler.config_entry.options["garage_bindings"]["robot-a"]["enabled"] is False
    result = _submit_garage(handler, {"enabled": True, "cover_entity_id": "cover.door"})
    assert result["type"] == "form"
    assert result["errors"]


def test_native_ui_accepts_after_exit_and_rejects_unsupported_duid_and_cover():
    handler = _options_handler(robots=("robot-a", "robot-b"))
    result = asyncio.run(handler.async_step_garage_select({"duid": "q10"}))
    assert result["errors"]["base"] == "unsupported_robot"
    asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    value = _valid_garage()
    value["task_door_mode"] = "after_exit"
    result = _submit_garage(handler, value)
    assert result["type"] == "create_entry"
    assert handler.config_entry.options["garage_bindings"]["robot-a"]["task_door_mode"] == "after_exit"
    handler.hass.states.get = lambda _: SimpleNamespace(state="open", attributes={"supported_features": 4})
    result = _submit_garage(handler, _valid_garage())
    assert "unsupported_cover" in result["errors"].values()


def test_after_exit_uses_existing_form_without_an_unsafe_return_switch():
    handler = _options_handler()
    page = asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    assert "garage" in page["menu_options"]
    page = asyncio.run(handler.async_step_garage())
    fields = {marker.key for marker in page["data_schema"]}
    assert fields == {"enabled", "cover_entity_id", "task_door_mode", "open_source", "close_source", "close_permission_entity"}


@pytest.mark.parametrize("features,mode,enabled,expected", [
    (1, "after_exit", True, "unsupported_cover"),
    (8, "after_exit", True, "unsupported_cover"),
    (3, "after_exit", True, "unsupported_cover_stop"),
    (11, "after_exit", True, None),
    (3, "hold_open", True, None),
    (0, "after_exit", False, None),
])
def test_stop_is_required_only_for_enabled_after_exit(features, mode, enabled, expected):
    handler = _options_handler()
    handler.hass.states.get = lambda _: SimpleNamespace(
        state="closed", attributes={"supported_features": features},
    )
    asyncio.run(handler.async_step_garage_select())
    result = _submit_garage(handler, dict(_valid_garage(), task_door_mode=mode, enabled=enabled))
    if expected:
        assert result.get("errors", {}).get("cover_entity_id") == expected
        assert result["errors"]["base"] == expected
        assert handler.config_entry.options == {}
    else:
        assert result["type"] == "create_entry"
        assert handler.config_entry.options["garage_bindings"]["robot-a"]["enabled"] is enabled


@pytest.mark.parametrize("state", ["unavailable", "unknown", None])
def test_offline_after_exit_can_be_disabled_without_stop(state):
    binding = dict(_valid_garage(), task_door_mode="after_exit")
    handler = _options_handler({"garage_bindings": {"robot-a": binding}})
    handler.hass.states.get = lambda _: None if state is None else SimpleNamespace(state=state, attributes={})
    asyncio.run(handler.async_step_garage_select())
    result = asyncio.run(handler.async_step_garage({"enabled": False}))
    assert result["type"] == "create_entry"
    assert not handler.config_entry.options["garage_bindings"]["robot-a"]["enabled"]


def test_after_exit_description_requires_return_pause_and_hardware_acceptance():
    for path in [CONFIG_FLOW.parent / "strings.json", TRANSLATIONS_DIR / "en.json", TRANSLATIONS_DIR / "zh-Hans.json"]:
        data = json.loads(path.read_text(encoding="utf-8"))
        description = data["options"]["step"]["garage"]["data_description"]["task_door_mode"]
        label = data["selector"]["garage_task_mode"]["options"]["after_exit"]
        if path.name == "zh-Hans.json":
            assert "暂停" in description and "确认" in description and "实测" in description
            assert "不支持" not in label
        else:
            assert "pause" in description.lower() and "confirm" in description.lower()
            assert "hardware" in description.lower()
            assert "unsupported" not in label.lower()
        assert "app_resume" in description


def test_native_ui_rejects_a_door_another_entry_already_owns():
    """The only cross-entry conflict left is two bindings on one cover."""
    handler = _options_handler(robots=("robot-a", "robot-b"))
    asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    other = SimpleNamespace(entry_id="other", options={"garage_bindings": {"other-robot": _valid_garage()}}, runtime_data=SimpleNamespace(v1=[]))
    handler.hass.config_entries.async_entries = lambda _: [handler.config_entry, other]
    result = _submit_garage(handler, _valid_garage())
    assert "duplicate_binding" in result["errors"].values()


def test_a_retired_flat_guard_option_is_not_silently_honoured():
    """Submitting the old keys must not create a second owner.

    They are no longer read at all, so a form carrying them saves normally and
    the native bindings decide ownership on their own.
    """
    handler = _options_handler()
    other = SimpleNamespace(entry_id="other", options={"garage_bindings": {"other-robot": _valid_garage()}}, runtime_data=SimpleNamespace(v1=[]))
    handler.hass.config_entries.async_entries = lambda _: [handler.config_entry, other]
    value = _normal_options()
    value.update({"garage_guard_enabled": True, "garage_door_entity_id": "cover.other"})
    result = asyncio.run(handler.async_step_drawables(value))
    assert "legacy_guard_conflict" not in (result.get("errors") or {}).values()


def test_safety_configuration_fields_and_errors_are_translated():
    for path in [CONFIG_FLOW.parent / "strings.json", TRANSLATIONS_DIR / "en.json", TRANSLATIONS_DIR / "zh-Hans.json"]:
        data = json.loads(path.read_text(encoding="utf-8"))["options"]
        steps = [data["step"][key] for key in ("garage", "garage_feedback", "garage_timing")]
        labels = {key: value for step in steps for key, value in step["data"].items()}
        descriptions = {key: value for step in steps for key, value in step["data_description"].items()}
        visible_keys = set(_valid_garage()) - {"contact_settle_seconds"}
        for key in (*visible_keys, "open_contact", "close_contact", "open_contact_state", "close_contact_state", "position_kind", "open_position", "close_position", "close_permission_entity"):
            assert labels.get(key), (path.name, key)
            assert descriptions.get(key), (path.name, key)
        assert "do_configure_garage" not in data["step"]["drawables"]["data"]
        assert "show_advanced_settings" not in data["step"]["garage_geometry"]["data"]
        assert "contact_settle_seconds" not in labels
        assert data["error"]["unsupported_cover_stop"]
        for step, choices in {
            "init": {"drawables", "garage_select"},
            "garage_menu": {"garage_geometry", "garage", "garage_timing", "garage_exit"},
        }.items():
            menu = data["step"][step]["menu_options"]
            assert set(menu) == choices and all(menu.values())
        assert data["step"]["garage_select"]["data"]["duid"]
        assert data["error"]["unsupported_return_interlock"]
        assert data["error"]["legacy_guard_conflict"]


def _page_keys(page):
    return {marker.key for marker in page["data_schema"]}


def _garage_basics(**changes):
    values = {key: value for key, value in _valid_garage().items() if key in {
        "enabled", "cover_entity_id", "task_door_mode", "open_source", "close_source",
    }}
    values.update(changes)
    return values


def test_timed_source_skips_feedback_and_only_shows_estimate_timing():
    handler = _options_handler()
    asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    page = asyncio.run(handler.async_step_garage(_garage_basics()))
    assert page["step_id"] == "garage_timing"
    assert _page_keys(page) == {"open_travel_seconds", "close_travel_seconds", "travel_margin_seconds", "operation_timeout_seconds", "dock_settle_seconds", "allow_estimated", "handover_confirmed", "controlled_exit_enabled"}
    for marker in page["data_schema"]:
        if marker.key in ("open_travel_seconds", "close_travel_seconds"):
            assert marker.default is None
        elif marker.key.endswith("seconds"):
            assert marker.default == {"travel_margin_seconds": 10, "operation_timeout_seconds": 90, "dock_settle_seconds": 5}[marker.key]
    values = {key: value for key, value in _valid_garage().items() if key in _page_keys(page)}
    result = asyncio.run(handler.async_step_garage_timing(values))
    assert result.get("step_id") == "garage_geometry" and not result["errors"]
    assert "garage_bindings" not in handler.config_entry.options
    result = asyncio.run(handler.async_step_garage_geometry({"door_type": "unconfigured", "enabled": True}))
    assert result["data"] is None
    saved = handler.config_entry.options["garage_bindings"]["robot-a"]
    assert "contact_settle_seconds" not in saved
    assert "position_settle_seconds" not in saved


def test_contact_source_requires_polarity_then_only_contact_stabilization():
    handler = _options_handler()
    asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    page = asyncio.run(handler.async_step_garage(_garage_basics(open_source="contact", close_source="contact")))
    assert page["step_id"] == "garage_feedback"
    assert _page_keys(page) == {"open_contact", "close_contact", "open_contact_state", "close_contact_state"}
    assert all(marker.default is None for marker in page["data_schema"])
    missing = asyncio.run(handler.async_step_garage_feedback({}))
    assert missing["errors"]
    assert missing["step_id"] == "garage_feedback"
    page = asyncio.run(handler.async_step_garage_feedback({"open_contact": "binary_sensor.open", "close_contact": "binary_sensor.closed", "open_contact_state": "off", "close_contact_state": "on"}))
    assert page["step_id"] == "garage_timing"
    assert _page_keys(page) == {"operation_timeout_seconds", "dock_settle_seconds", "handover_confirmed", "controlled_exit_enabled"}


@pytest.mark.parametrize("kind,extra", [("measured", set()), ("estimated", {"open_travel_seconds", "close_travel_seconds", "travel_margin_seconds", "allow_estimated"})])
def test_position_feedback_kind_controls_visible_timing(kind, extra):
    handler = _options_handler()
    asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    page = asyncio.run(handler.async_step_garage(_garage_basics(open_source="position", close_source="position")))
    assert _page_keys(page) == {"position_kind", "open_position", "close_position"}
    page = asyncio.run(handler.async_step_garage_feedback({"position_kind": kind, "open_position": 95, "close_position": 5}))
    assert _page_keys(page) == {"position_settle_seconds", "operation_timeout_seconds", "dock_settle_seconds", "handover_confirmed", "controlled_exit_enabled"} | extra


def test_source_switch_and_reentry_preserve_inactive_hardware_values():
    original = dict(_valid_garage(), contact_settle_seconds=2)
    handler = _options_handler({"garage_control_version": 1, "garage_bindings": {"robot-a": original}})
    asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    contact_values = {
        **_garage_basics(open_source="contact", close_source="contact"),
        "open_contact": "binary_sensor.open", "close_contact": "binary_sensor.closed",
        "open_contact_state": "off", "close_contact_state": "on",
    }
    result = _submit_garage(handler, contact_values)
    assert result["data"] is None
    saved = handler.config_entry.options
    changed = saved["garage_bindings"]["robot-a"]
    assert changed["open_travel_seconds"] == original["open_travel_seconds"]
    assert changed["close_travel_seconds"] == original["close_travel_seconds"]
    assert changed["position_settle_seconds"] == original["position_settle_seconds"]
    again = _options_handler(saved)
    asyncio.run(again.async_step_garage_select({"duid": "robot-a"}))
    page = asyncio.run(again.async_step_garage(_garage_basics(open_source="contact", close_source="contact")))
    defaults = {marker.key: marker.default for marker in page["data_schema"]}
    assert defaults["open_contact_state"] == "off"
    result = _submit_garage(again, _garage_basics())
    assert result["data"] is None
    restored = again.config_entry.options["garage_bindings"]["robot-a"]
    assert restored["open_contact"] == "binary_sensor.open"
    assert restored["open_contact_state"] == "off"
    assert restored["contact_settle_seconds"] == 2


@pytest.mark.parametrize("field,invalid,corrected,step", [
    ("position_settle_seconds", float("nan"), 2, "garage_timing"),
    ("open_contact_state", "closed", "off", "garage_feedback"),
])
def test_invalid_retained_hidden_value_is_visible_and_can_be_corrected(field, invalid, corrected, step):
    original = {**_valid_garage(), field: invalid}
    handler = _options_handler({"garage_control_version": 1, "garage_bindings": {"robot-a": original}})
    asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    page = asyncio.run(handler.async_step_garage(_garage_basics()))
    assert page["step_id"] == step
    assert page["errors"].get(field)
    assert field in _page_keys(page)
    page = asyncio.run(getattr(handler, f"async_step_{step}")({field: corrected}))
    if page["type"] == "form":
        page = asyncio.run(handler.async_step_garage_timing({}))
    assert page["type"] == "create_entry"
    assert handler.config_entry.options["garage_bindings"]["robot-a"][field] == corrected


@pytest.mark.parametrize("field,invalid,reason", [
    ("cover_entity_id", "switch.wrong", "invalid_entity_reference"),
    ("open_source", "auto", "invalid_evidence_source"),
    ("task_door_mode", "unsafe_mode", "invalid_task_door_mode"),
    ("close_permission_entity", "sensor.wrong", "invalid_entity_reference"),
])
def test_disabled_native_draft_rejects_supplied_invalid_fields_without_discarding_sources(field, invalid, reason):
    handler = _options_handler()
    asyncio.run(handler.async_step_garage_select({"duid": "robot-a"}))
    draft = {**_garage_basics(enabled=False), field: invalid}
    page = asyncio.run(handler.async_step_garage(draft))
    assert page["type"] == "form"
    assert page["errors"][field] == reason
    assert handler._garage_values()["open_source"] == draft["open_source"]
    assert handler._garage_values()["close_source"] == "timed"


def test_geometry_is_primary_and_prefills_only_reviewable_defaults():
    handler = _options_handler()
    page = asyncio.run(handler.async_step_garage_select({'duid': 'robot-a'}))
    assert page['step_id'] == 'garage_menu'
    page = asyncio.run(handler.async_step_garage_geometry())
    assert _page_keys(page) == {'enabled', 'door_type'}
    assert hasattr(handler, 'async_step_garage_geometry')
    page = asyncio.run(handler.async_step_garage_geometry({'door_type': 'lift_up'}))
    fields = {marker.key: marker for marker in page['data_schema']}
    assert 'parked_body_to_door_gap_mm' in fields
    assert not {'dock_to_door_mm', 'door_heading_deg', 'door_lateral_offset_mm'} & fields.keys()
    assert fields['safety_margin_mm'].default == 100
    for key in ('parked_body_to_door_gap_mm', 'robot_diameter_mm', 'door_width_mm', 'door_panel_height_mm'):
        assert fields[key].default is None
    assert handler._garage_values().get('enabled', False) is False


def test_geometry_save_preserves_hidden_hardware_and_saved_margin():
    old = {**_valid_garage(), 'door_type': 'lift_up', 'safety_margin_mm': 70}
    handler = _options_handler({'garage_bindings': {'robot-a': old}})
    page = asyncio.run(handler.async_step_garage_select({'duid': 'robot-a'}))
    assert page['step_id'] == 'garage_menu'
    page = asyncio.run(handler.async_step_garage_geometry())
    assert {m.key: m.default for m in page['data_schema']}['safety_margin_mm'] == 70
    result = asyncio.run(handler.async_step_garage_geometry({'parked_body_to_door_gap_mm': 500}))
    assert result['data'] is None
    saved = handler.config_entry.options['garage_bindings']['robot-a']
    for key, value in old.items():
        assert saved[key] == value
    assert saved['geometry_schema'] == 2
    assert saved['parked_body_to_door_gap_mm'] == 500
    assert 'show_advanced_settings' not in saved


def test_geometry_advanced_settings_remain_accessible():
    handler = _options_handler({'garage_bindings': {'robot-a': _valid_garage()}})
    menu = asyncio.run(handler.async_step_garage_select())
    assert "garage" in menu["menu_options"]
    page = asyncio.run(handler.async_step_garage())
    assert page['step_id'] == 'garage'
    assert 'cover_entity_id' in _page_keys(page)


def test_new_geometry_binding_completes_missing_hardware_without_loop():
    handler = _options_handler()
    asyncio.run(handler.async_step_garage_select({'duid': 'robot-a'}))
    asyncio.run(handler.async_step_garage_geometry({'door_type': 'lift_up'}))
    page = asyncio.run(handler.async_step_garage_geometry({
        'enabled': True, 'parked_body_to_door_gap_mm': 500,
        'door_width_mm': 600, 'door_panel_height_mm': 300,
        'robot_diameter_mm': 350, 'safety_margin_mm': 100,
        'door_sweep_side': 'outside',
    }))
    assert page['step_id'] == 'garage'
    for _ in range(3):
        keys = _page_keys(page)
        values = {key: value for key, value in _valid_garage().items() if key in keys}
        page = asyncio.run(getattr(handler, f"async_step_{page['step_id']}")(values))
        if page['type'] == 'create_entry':
            break
    assert page['type'] == 'create_entry'
    binding = handler.config_entry.options['garage_bindings']['robot-a']
    assert binding['geometry_schema'] == 2
    assert binding['parked_body_to_door_gap_mm'] == 500


def test_single_leaf_prefill_and_double_equal_width_require_explicit_choice():
    handler = _options_handler()
    asyncio.run(handler.async_step_garage_select({'duid': 'robot-a'}))
    assert hasattr(handler, 'async_step_garage_geometry')
    page = asyncio.run(handler.async_step_garage_geometry({'door_type': 'swing_single', 'door_width_mm': 600}))
    assert {m.key: m.default for m in page['data_schema']}['door_leaf_width_mm'] == 600
    handler._garage_values()['door_leaf_width_mm'] = 570
    page = handler._garage_form('garage_geometry')
    assert {m.key: m.default for m in page['data_schema']}['door_leaf_width_mm'] == 570
    page = asyncio.run(handler.async_step_garage_geometry({'door_type': 'swing_double', 'door_width_mm': 700}))
    fields = {m.key: m.default for m in page['data_schema']}
    assert fields['equal_door_leaves'] is False
    assert fields['door_left_leaf_width_mm'] is None
    page = asyncio.run(handler.async_step_garage_geometry({'equal_door_leaves': True}))
    fields = {m.key: m.default for m in page['data_schema']}
    assert fields['door_left_leaf_width_mm'] == fields['door_right_leaf_width_mm'] == 350
