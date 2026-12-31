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
    ("unmanaged_task", "未受管清扫"),
    ("unmanaged_return", "尚未确认停稳"),
    ("unmanaged_departure", "尚未确认停稳"),
    ("dock_service_open_lost", "尚未确认停稳"),
    ("protective_pause_confirmed", "不会自动开门或恢复"),
    ("pause_not_confirmed", "可能仍在移动"),
    ("garage_status_unavailable", "勿依赖自动防撞"),
    ("garage_reload_blocked", "勿依赖自动防撞"),
    ("garage_setup_failed", "勿依赖自动防撞"),
])
def test_dock_alert_distinguishes_conflict_from_missing_map(source, reason, explanation):
    automation = yaml.safe_load(source.read_text(encoding="utf-8"))
    template = Template(automation["actions"][0]["then"][0]["data"]["message"])
    message = template.render(trigger={"event": {"data": {"reason": reason, "phase": "idle"}}})

    assert explanation in message
    assert reason in message and "idle" in message
    for claim in ("自动恢复", "自动重试", "柜门已", "请开门", "请关门", "请重试"):
        assert claim not in message


@pytest.mark.parametrize("source", _SOURCES, ids=lambda path: path.parent.name)
@pytest.mark.parametrize("kind,active,door,expected", [
    ("issue", True, "closed", "warning"),
    ("issue", False, "closed", None),
    ("recovery_ready", None, "closed", "info"),
    ("recovery_ready", None, "open", "info"),
    ("recovery_ready", True, "moving", None),
])
def test_recovery_and_active_issue_are_independent(source, kind, active, door, expected):
    from jinja2.nativetypes import NativeEnvironment

    config = yaml.safe_load(source.read_text(encoding="utf8"))
    if source == _HOUSEHOLD:
        assert config["id"] == "1791600000001"
    event = "roborock_plus_garage_" + kind
    assert event in [row["event_type"] for row in config["triggers"]]
    data = dict(door_state=door, reason="pause_not_confirmed", initial_reason="unmanaged_return",
                phase="held_at_door", cover_entity_id="cover.door", vacuum_entity_id="vacuum.test")
    if active is not None:
        data["active"] = active
    trigger = {"event": {"event_type": event, "data": data}}
    alerts = []
    for step in config["actions"]:
        assert not step.get("else")
        assert all(action["action"] == "script.alert_notify" for action in step["then"])
        template = NativeEnvironment().from_string(step["if"][0]["value_template"])
        if template.render(trigger=trigger):
            alerts.extend(item["data"] for item in step["then"])
    assert [item["level"] for item in alerts] == ([expected] if expected else [])
    if expected == "info":
        message = Template(alerts[0]["message"]).render(trigger=trigger)
        assert ("全开" if door == "open" else "全闭") in message
        assert "重置车库控制" in message and "现场核实" in message
        assert "保护暂停未得到确认" in message and "不会移动" in message
