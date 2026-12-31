"""Exercise the real retry predicates with HA's native template engine."""

import asyncio

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template

from test_blueprint_door_and_notify import load


def retry_actions(config):
    outer = next(action["repeat"] for action in config["actions"] if "repeat" in action)
    attempt = outer["sequence"][1]["then"]
    return next(step["then"] for step in attempt if "else" in step), attempt[-1]["then"]


def test_lock_stops_at_all_dispatch_boundaries():
    config = load()
    actions = config["actions"]
    lock = actions[0]
    dispatch, retry = retry_actions(config)
    repeat = next(step["repeat"] for step in actions if "repeat" in step)
    assert repeat["sequence"][1]["then"][0] == lock
    clean = next(i for i, step in enumerate(dispatch) if step.get("action") == "vacuum.clean_area")
    assert dispatch[clean - 1] == lock
    assert retry[0].get("wait_template") == lock["if"][0]["value_template"]
    assert retry[1] == lock
    assert actions[-1]["then"][0] == lock
    assert lock["then"][-1].get("stop")


def test_no_automatic_reset():
    assert "reset_garage_control" not in str(load()["actions"])


def test_phase_discovery_uses_only_this_device(tmp_path):
    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        attrs = {"task_door_mode": "after_exit", "options": ["held_at_door"]}
        hass.states.async_set("sensor.other", "held_at_door", attrs)
        hass.states.async_set("sensor.my_renamed", "idle", attrs)
        hass.states.async_set("sensor.similar", "blocked", {"options": ["held_at_door"]})
        hass.states.async_set("sensor.decoy", "blocked", {"task_door_mode": "after_exit"})
        expression = Template(load()["variables"]["garage_phase_entity"], hass)
        decoys = ["sensor.similar", "sensor.decoy"]
        assert expression.async_render({"device_entities_list": decoys}) == ""
        assert expression.async_render({"device_entities_list": decoys + ["sensor.my_renamed"]}) == "sensor.my_renamed"

    asyncio.run(exercise())


@pytest.mark.parametrize("phase", [
    "opening", "closing", "controlled_exit", "pausing_return", "resuming_return",
    "outside", "closed_outside", "idle", "held_at_door", "blocked", "unknown", "unavailable",
])
def test_wait_and_lock_agree_even_with_problem_active(tmp_path, phase):
    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        hass.states.async_set("sensor.phase", phase)
        hass.states.async_set("binary_sensor.problem", "on")
        config = load()
        dispatch, _ = retry_actions(config)
        gate = config["actions"][0]["if"][0]["value_template"]
        wake = next(step["wait_template"] for step in dispatch if "wait_template" in step)
        variables = {
            "garage_phase_entity": "sensor.phase", "garage_fault_entities": ["binary_sensor.problem"],
            "status_entity": "sensor.status", "task_active_entity": "binary_sensor.active",
        }
        for expression in (gate, wake):
            assert Template(expression, hass).async_render(variables) is (
                phase in {"held_at_door", "blocked", "unknown", "unavailable"}
            )

    asyncio.run(exercise())


def test_wakeup_does_not_prove_start(tmp_path):
    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        dispatch, _ = retry_actions(load())
        started = next(step for step in dispatch if any(
            action.get("variables", {}).get("clean_started") for action in step.get("then", [])
        ))
        confirmation = Template(started["if"][0]["value_template"], hass)
        variables = {
            "wait": {"completed": True}, "task_active_entity": "binary_sensor.task_active",
            "status_entity": "sensor.status",
        }
        for task, status, expected in [
            ("off", "charging", False), ("on", "manual_mode", False),
            ("off", "segment_cleaning", False), ("on", "segment_cleaning", True),
        ]:
            hass.states.async_set("binary_sensor.task_active", task)
            hass.states.async_set("sensor.status", status)
            assert confirmation.async_render(variables) is expected

    asyncio.run(exercise())
