"""UI suggestions must ease setup without granting new runtime authority."""

import asyncio

import pytest

from test_options_ui import _garage_basics, _normal_options, _options_handler, _valid_garage


def timing_page(**changes):
    handler = _options_handler()
    handler._garage_duid = "robot-a"
    handler._garage_draft = {
        **_garage_basics(open_source="timed", close_source="contact"),
        "close_contact": "binary_sensor.closed", "close_contact_state": "on", **changes,
    }
    return handler, asyncio.run(handler.async_step_garage_timing())


def defaults(page):
    return {marker.key: marker.default for marker in page["data_schema"]}


def test_calibrated_exit_uses_the_reviewed_heading_and_expanded_edge():
    handler, page = timing_page(door_type="swing_single", geometry_schema=2,
                                controlled_exit_enabled=True, controlled_exit_distance_mm=100)
    assert "controlled_exit_direction" not in defaults(page)
    assert defaults(page)["controlled_exit_distance_mm"] == 100
    handler.hass.config.language = "zh-Hans"
    assert "防撞范围" in handler._exit_distance_placeholder()


@pytest.mark.parametrize("mode", ["legacy", "sweep"])
def test_first_enable_reveals_missing_exit_parameters_without_saving(mode):
    handler = _options_handler()
    handler._garage_duid = "robot-a"
    handler._garage_draft = dict(_valid_garage(), controlled_exit_enabled=False,
                                 exit_clearance_mode=mode)
    initial = asyncio.run(handler.async_step_garage_timing())
    assert initial["description_placeholders"].get("exit_from_dock") == ""
    page = asyncio.run(handler.async_step_garage_timing({"controlled_exit_enabled": True}))
    assert page.get("step_id") == "garage_timing" and not page["errors"]
    assert defaults(page)["controlled_exit_timeout_seconds"] == 120
    assert "controlled_exit_timeout_seconds" not in handler._garage_draft
    assert "garage_bindings" not in handler.config_entry.options
    if mode == "legacy":
        assert defaults(page)["controlled_exit_distance_mm"] == 623
        assert page["description_placeholders"]["exit_from_dock"]
    else:
        assert "controlled_exit_distance_mm" not in defaults(page)
        assert page["description_placeholders"]["exit_from_dock"] == ""
    # A second, incomplete submission must reach the real validator.
    again = asyncio.run(handler.async_step_garage_timing({"controlled_exit_enabled": True}))
    assert again["errors"]["base"] == "missing_controlled_exit_target"


def test_first_enable_with_complete_parameters_validates_immediately():
    handler = _options_handler()
    handler._garage_duid = "robot-a"
    handler._garage_draft = dict(_valid_garage(), door_type="unconfigured")
    result = asyncio.run(handler.async_step_garage_timing({
        "controlled_exit_enabled": True, "controlled_exit_distance_mm": 750,
        "controlled_exit_timeout_seconds": 90,
    }))
    assert result["type"] == "create_entry"
    saved = handler.config_entry.options["garage_bindings"]["robot-a"]
    assert saved["controlled_exit_distance_mm"] == 750
    assert saved["controlled_exit_timeout_seconds"] == 90


@pytest.mark.parametrize("language", ["zh-Hans", "en", "fr"])
def test_exit_hint_is_localized_for_each_conversion_result(language):
    handler, _ = timing_page(controlled_exit_enabled=True)
    handler.hass.config.language = language

    def hint(zh, en):
        page = asyncio.run(handler.async_step_garage_timing())
        text = page["description_placeholders"]["exit_from_dock"]
        assert (zh if language == "zh-Hans" else en) in text
        assert text.isascii() is (language != "zh-Hans")

    handler._exit_geometry = lambda: None
    hint("充电座位置未知", "Dock position")
    handler._exit_geometry = lambda: ((0, 0), (-100, -100), (100, 100))
    hint("方向未知", "direction")
    handler._garage_draft["controlled_exit_direction"] = "north"
    hint("723 mm", "723 mm")
    handler._garage_draft["controlled_exit_distance_mm"] = "bad"
    hint("无法换算", "calculate")
    handler._garage_draft["door_type"] = "swing_single"
    hint("防撞范围", "calibrated")


def test_missing_monitoring_translation_uses_field_name(monkeypatch):
    handler = _options_handler()
    handler.hass.config.language = "fr"

    async def missing(*args):
        return {}

    monkeypatch.setitem(handler.async_step_drawables.__globals__, "async_get_translations", missing)
    values = _normal_options()
    values["v1_stuck_radius"] = -1
    page = asyncio.run(handler.async_step_drawables(values))
    assert page["description_placeholders"]["fields"] == "v1_stuck_radius"
    assert "monitoring.v1_stuck_radius" in page["errors"]


def test_new_mixed_source_form_suggests_only_auxiliary_parameters():
    handler, page = timing_page()
    values = defaults(page)
    assert values["travel_margin_seconds"] == 10
    # A magnetic contact confirms from one reading, so its settle window defaults to 0;
    # a non-zero window can only elapse if something re-reads the door, and nothing does.
    assert "contact_settle_seconds" not in values
    assert values["dock_settle_seconds"] == 5
    assert values["operation_timeout_seconds"] == 90
    assert values["open_travel_seconds"] is None
    assert "close_travel_seconds" not in values
    assert "position_settle_seconds" not in values
    assert values["allow_estimated"] is False
    assert values["handover_confirmed"] is False
    # Rendering suggestions does not save settings or fabricate calibration.
    assert "open_travel_seconds" not in handler._garage_values()
    assert "garage_bindings" not in handler.options


def test_timeout_suggestion_uses_only_selected_sources_and_known_values():
    _, page = timing_page(open_travel_seconds=300, close_travel_seconds=600)
    assert defaults(page)["operation_timeout_seconds"] == 340


def test_measured_position_only_suggests_position_and_dock_stability():
    _, page = timing_page(open_source="position", close_source="position", position_kind="measured")
    values = defaults(page)
    assert values["position_settle_seconds"] == 2
    assert values["dock_settle_seconds"] == 5
    assert values["operation_timeout_seconds"] == 90
    assert "travel_margin_seconds" not in values
    assert "open_travel_seconds" not in values
    assert "allow_estimated" not in values


@pytest.mark.parametrize("value", [0, 21, None, "", float("nan")])
def test_ui_does_not_replace_a_supplied_timeout_with_a_recommendation(value):
    handler, page = timing_page(operation_timeout_seconds=value)
    saved_draft = handler._garage_values()["operation_timeout_seconds"]
    assert saved_draft is value
    if value not in (None, ""):
        assert defaults(page)["operation_timeout_seconds"] is value
    else:
        assert defaults(page)["operation_timeout_seconds"] is None


def test_explicit_zero_stabilization_is_preserved():
    handler, page = timing_page(contact_settle_seconds=0, travel_margin_seconds=0)
    assert "contact_settle_seconds" not in defaults(page)
    assert handler._garage_values()["contact_settle_seconds"] == 0
    assert defaults(page)["travel_margin_seconds"] == 0


def test_disabled_draft_still_saves_without_hardware_or_auxiliary_values():
    handler = _options_handler(_normal_options())
    handler._garage_duid = "robot-a"
    handler._garage_draft = {}
    result = asyncio.run(handler.async_step_garage({"enabled": False}))
    assert result["type"] == "create_entry"
    assert result["data"] is None
    assert handler.config_entry.options["garage_bindings"]["robot-a"] == {"enabled": False}
