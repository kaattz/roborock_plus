"""Contracts shared by Home Assistant forms, service metadata and translations."""

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1] / "custom_components" / "roborock_plus"
FILES = ("strings.json", "translations/en.json", "translations/zh-Hans.json")


@pytest.mark.parametrize("file", FILES)
def test_options_form_messages(file):
    data = json.loads((ROOT / file).read_text(encoding="utf-8"))
    assert data["config"]["abort"]["already_configured"]
    options = data["options"]
    assert {"missing_controlled_exit_target", "exit_mode_reconfirmation_required", "options_changed",
            "invalid_controlled_exit_direction"} <= options["error"].keys()
    assert "exit_write_failed" not in options["error"]
    assert "error" not in options["step"]["drawables"]
    timing = options["step"]["garage_timing"]
    assert "description_placeholders" not in timing
    assert timing["description"].count("{exit_from_dock}") == 1


def test_sweep_optional_metadata():
    services = yaml.safe_load((ROOT / "services.yaml").read_text(encoding="utf-8"))
    for service, names in (
        ("preview_door_sweep", ("image_snapshot_id",)),
        ("confirm_door_sweep", ("image_snapshot_id", "draft_id")),
    ):
        for name in names:
            assert services[service]["fields"][name].get("required", False) is False


def _translations(tree, path=()):
    assert isinstance(tree, dict) and tree, path
    for key, value in tree.items():
        child = (*path, key)
        if isinstance(value, dict):
            yield from _translations(value, child)
        else:
            assert isinstance(value, str) and value.strip(), child
            yield child, sorted(re.findall(r"{[^{}]+}", value))


def test_all_translation_keys_and_placeholders_match():
    source, english, chinese = [
        dict(_translations(json.loads((ROOT / file).read_text(encoding="utf-8"))))
        for file in FILES
    ]
    assert source == english
    assert english == chinese
