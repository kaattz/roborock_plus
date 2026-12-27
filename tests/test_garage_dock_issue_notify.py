"""Render both the public fixture and the household template when present."""

from pathlib import Path

import pytest
import yaml
from jinja2 import Template

_TESTS = Path(__file__).resolve().parent
_NAME = "roborock_garage_issue_notify.yaml"
_HOUSEHOLD = _TESTS.parent / "automations" / _NAME
_SOURCES = [_TESTS / "fixtures" / "garage_automations" / _NAME]
if _HOUSEHOLD.is_file():
    _SOURCES.append(_HOUSEHOLD)


@pytest.mark.parametrize("source", _SOURCES, ids=lambda path: path.parent.name)
@pytest.mark.parametrize(("reason", "explanation"), [
    ("dock_position_conflict", "地图上的机身位置与停靠位置不符"),
    ("dock_map_unavailable", "当前没有可用的停靠地图"),
])
def test_dock_alert_distinguishes_conflict_from_missing_map(source, reason, explanation):
    automation = yaml.safe_load(source.read_text(encoding="utf-8"))
    template = Template(automation["actions"][0]["then"][0]["data"]["message"])
    message = template.render(trigger={"event": {"data": {"reason": reason, "phase": "idle"}}})

    assert explanation in message
    assert reason in message and "idle" in message
    for claim in ("自动恢复", "自动重试", "柜门已", "请开门", "请关门", "请重试"):
        assert claim not in message
