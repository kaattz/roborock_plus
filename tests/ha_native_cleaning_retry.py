"""Run the repository cleaning blueprint in an offline HA Script.

Only service I/O, entity discovery inputs and timer completion are in memory.
The deadline, repeat, conditions, wait templates and final alert are the actual
YAML expressions, evaluated by Home Assistant rather than a Python copy.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import yaml

from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script, _ScriptRun, async_validate_actions_config
from homeassistant.helpers.script_variables import ScriptVariables
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util


BLUEPRINT = Path(__file__).parents[1] / "blueprints/扫地机分区定时清扫.yaml"
STATUS = "sensor.memory_activity"
OPTIONS = {"options": ["charging", "manual_mode", "idle", "segment_cleaning", "washing_the_mop"]}


def load_blueprint(window=5, interval=1):
    inputs = {
        "vacuum_entity": "vacuum.memory_robot", "presence_sensors": ["binary_sensor.memory_presence"],
        "cleaning_mode": "扫拖一体", "mop_intensity": "medium", "mop_route": "standard",
        "areas": [], "retry_window_minutes": window, "retry_interval_minutes": interval,
        "notify_script": "script.memory_alert", "my_trigger": [],
        "notify_on_start": False, "notify_on_skip": False,
        "door_sensors": [], "door_open_state": "on",
    }

    class BlueprintLoader(yaml.SafeLoader):
        pass

    BlueprintLoader.add_constructor("!input", lambda loader, node: inputs[loader.construct_scalar(node)])
    return yaml.load(BLUEPRINT.read_text(encoding="utf-8"), Loader=BlueprintLoader)


def test_native_blueprint_and_optional_notifications(tmp_path):
    """Run all guarded blocks including the one shared by lock checkpoints."""
    config = load_blueprint()
    BLUEPRINT_SCHEMA(config)

    def blocks(node):
        if isinstance(node, list):
            for step in node:
                yield from blocks(step)
        elif isinstance(node, dict):
            if any("notify_script" in step.get("action", "") for step in node.get("then", [])):
                yield node
            for value in node.values():
                yield from blocks(value)

    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        calls = []

        async def broken_alert(call):
            calls.append(call.data["title"])
            raise HomeAssistantError("simulated notification failure")

        async def after(call):
            calls.append("after")

        hass.services.async_register("script", "broken_alert", broken_alert)
        hass.services.async_register("script", "after", after)
        sequence = list({id(block): block for block in blocks(config["actions"])}.values())
        assert len(sequence) == 10
        hass.states.async_set("sensor.memory_phase", "blocked")
        sequence.append({"action": "script.after"})
        actions = await async_validate_actions_config(hass, cv.SCRIPT_SCHEMA(sequence))
        script = Script(hass, actions, "Optional notifications", "automation", log_exceptions=False)
        for value in (None, "", "   ", "script.broken_alert"):
            calls.clear()
            await script.async_run({
                "notify_script": value, "notify_on_start": True, "notify_on_skip": True,
                "vacuum_entity": "vacuum.memory_robot", "cleaning_mode": "仅扫地",
                "status_entity": "", "task_active_entity": "", "mop_intensity_entity": "",
                "device_entities_list": [], "area_label": "客厅", "clean_started": True,
                "clean_minutes": 10, "occupied": False, "doors_shut": [], "busy": True,
                "repeat": {"index": 1}, "max_attempts": 1, "retry_window": 1,
                "unconfirmed": False, "presence_sensors": [], "door_sensors": [],
                "garage_phase_entity": "sensor.memory_phase", "garage_fault_entities": [],
            }, context=Context())
            assert calls[-1:] == ["after"]
            assert len(calls) == (11 if value == "script.broken_alert" else 1)

    asyncio.run(exercise())


def test_deadline_and_both_comparisons_use_native_numeric_values(monkeypatch):
    async def exercise():
        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            config = load_blueprint()
            rendered = ScriptVariables(cv.template_complex(config["variables"])).async_render(hass, {
                "device_entities_list": [], "task_active_entity": "binary_sensor.memory_task_active",
                "mop_intensity_entity": "select.memory_intensity", "mop_route_entity": "",
            })
            assert type(rendered["deadline"]) in (int, float)
            sequence = next(step["repeat"]["sequence"] for step in config["actions"] if "repeat" in step)
            variables = {**rendered, "repeat": {"index": 2}}
            comparisons = (
                sequence[0]["variables"]["should_act"],
                sequence[1]["then"][-1]["if"][0]["value_template"],
            )
            for text in comparisons:
                assert Template(text, hass).async_render(variables) is True
            variables["deadline"] = 2000
            for seconds, expected in ((2000, True), (2000.1, False)):
                monkeypatch.setattr(dt_util, "now", lambda time_zone=None, seconds=seconds:
                                    datetime.fromtimestamp(seconds, timezone.utc))
                for text in comparisons:
                    assert Template(text, hass).async_render(variables) is expected

    asyncio.run(exercise())


@pytest.mark.parametrize("scenario,window", [
    ("success_first", 5), ("success_after_failure", 5), ("failure", 5),
    ("zero_window", 0), ("busy", 2), ("occupied", 2), ("exit_interrupted", 5),
    ("manual_then_idle", 5), ("manual_then_docked", 5), ("exit_redocked", 5),
    ("success_after_manual", 5), ("success_after_washing", 5),
    ("no_status", 5), ("ambiguous_status", 5), ("unavailable_status", 5), ("other_task", 2),
    ("success_after_occupied", 5), ("lost_status", 5),
])
def test_actual_blueprint_script_retries_or_reaches_final_alert(monkeypatch, scenario, window):
    async def exercise():
        with TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            origin = datetime(2026, 10, 17, 4, 0, tzinfo=timezone.utc)
            elapsed = 0.0
            calls = []
            timers = []
            original_timeout = _ScriptRun._async_futures_with_timeout

            def utcnow():
                return origin + timedelta(seconds=elapsed)

            monkeypatch.setattr(dt_util, "utcnow", utcnow)
            monkeypatch.setattr(dt_util, "now", lambda time_zone=None: utcnow().astimezone(time_zone))

            def accelerated_timeout(run, timeout):
                futures, handle, future = original_timeout(run, timeout)
                if handle is None:
                    return futures, handle, future
                handle.cancel()

                def complete():
                    nonlocal elapsed
                    if future.done():
                        return
                    if timeout == 60 and scenario == "success_after_occupied":
                        hass.states.async_set("binary_sensor.memory_presence", "off")
                    # The first 90 seconds can pass before the actual room clean.
                    if (scenario == "success_after_washing" and timeout in (90, 180)
                            and elapsed + timeout > 100):
                        elapsed = 101
                        hass.states.async_set(STATUS, "segment_cleaning", OPTIONS)
                        hass.states.async_set("vacuum.memory_robot", "cleaning")
                        return
                    if timeout == 90 and scenario in ("manual_then_idle", "manual_then_docked"):
                        elapsed += 31
                        hass.states.async_set("binary_sensor.memory_task_active", "off")
                        hass.states.async_set("vacuum.memory_robot", "idle")
                        hass.states.async_set(STATUS, "idle", OPTIONS)
                        if scenario == "manual_then_docked":
                            elapsed += 12
                            hass.states.async_set("vacuum.memory_robot", "docked")
                            hass.states.async_set(STATUS, "charging", OPTIONS)
                    if timeout == 8 * 3600 and scenario in ("manual_then_idle", "manual_then_docked", "other_task"):
                        hass.states.async_set("binary_sensor.memory_task_active", "off")
                        hass.states.async_set("vacuum.memory_robot", "docked")
                        return
                    if timeout == 8 * 3600 and scenario.startswith("success"):
                        # The current blueprint also awaits task completion and docking.
                        elapsed += 60
                        hass.states.async_set("binary_sensor.memory_task_active", "off")
                        hass.states.async_set("vacuum.memory_robot", "docked")
                        hass.states.async_set(STATUS, "charging", OPTIONS)
                        return
                    elapsed += timeout
                    timers.append(timeout)
                    future.set_result(None)

                return futures, hass.loop.call_later(0, complete), future

            monkeypatch.setattr(_ScriptRun, "_async_futures_with_timeout", accelerated_timeout)
            hass.states.async_set("vacuum.memory_robot", "cleaning" if scenario == "busy" else "docked")
            hass.states.async_set("binary_sensor.memory_task_active", "off")
            if scenario != "no_status":
                hass.states.async_set(STATUS, "unavailable" if scenario == "unavailable_status" else "charging", OPTIONS)
            if scenario == "ambiguous_status":
                hass.states.async_set("sensor.second_activity", "charging", OPTIONS)
            if scenario == "other_task":
                hass.states.async_set("binary_sensor.memory_task_active", "on")
                hass.states.async_set("vacuum.memory_robot", "cleaning")
                hass.states.async_set(STATUS, "segment_cleaning", OPTIONS)
            occupied = scenario in ("occupied", "success_after_occupied")
            hass.states.async_set("binary_sensor.memory_presence", "on" if occupied else "off")
            hass.states.async_set("select.memory_intensity", "medium", {"options": ["off", "medium", "extreme"]})

            async def setting(call):
                calls.append(("setting", elapsed, dict(call.data)))

            async def clean(call):
                nonlocal elapsed
                calls.append(("clean", elapsed, dict(call.data)))
                attempts = sum(kind == "clean" for kind, *_ in calls)
                if scenario == "lost_status":
                    hass.states.async_set("binary_sensor.memory_task_active", "on")
                    hass.states.async_set("vacuum.memory_robot", "cleaning")
                    hass.states.async_set(STATUS, "unavailable")
                    return
                if scenario in ("exit_interrupted", "exit_redocked", "manual_then_idle",
                                "manual_then_docked", "success_after_manual"):
                    # The blocking service saw manual mode, then failed outside the dock.
                    # No later scheduled retry may turn that idle state into a clean.
                    hass.states.async_set("binary_sensor.memory_task_active", "on")
                    hass.states.async_set("vacuum.memory_robot", "cleaning")
                    hass.states.async_set(STATUS, "manual_mode", OPTIONS)
                    if scenario.startswith("manual_then"):
                        raise HomeAssistantError("failed while still in manual mode")
                    elapsed += 32
                    hass.states.async_set("binary_sensor.memory_task_active", "off")
                    hass.states.async_set("vacuum.memory_robot", "idle")
                    hass.states.async_set(STATUS, "idle", OPTIONS)
                    if scenario == "exit_redocked":
                        elapsed += 10
                        hass.states.async_set("vacuum.memory_robot", "docked")
                        hass.states.async_set(STATUS, "charging", OPTIONS)
                    if scenario != "success_after_manual":
                        raise HomeAssistantError("simulated incomplete exit")
                if scenario == "success_after_washing":
                    hass.states.async_set("binary_sensor.memory_task_active", "on")
                    hass.states.async_set(STATUS, "washing_the_mop", OPTIONS)
                    return
                if scenario.startswith("success") and (scenario != "success_after_failure" or attempts == 2):
                    hass.states.async_set("binary_sensor.memory_task_active", "on")
                    hass.states.async_set("vacuum.memory_robot", "cleaning")
                    hass.states.async_set(STATUS, "segment_cleaning", OPTIONS)
                    return
                raise HomeAssistantError("simulated manual_override")

            async def alert(call):
                calls.append(("alert", elapsed, dict(call.data)))

            hass.services.async_register("select", "select_option", setting)
            hass.services.async_register("vacuum", "set_fan_speed", setting)
            hass.services.async_register("vacuum", "clean_area", clean)
            hass.services.async_register("script", "memory_alert", alert)
            config = load_blueprint(window=window)
            config["variables"]["notify_on_start"] = True
            sequence = await async_validate_actions_config(hass, cv.SCRIPT_SCHEMA(config["actions"]))
            script = Script(
                hass, sequence, "Memory cleaning retry", "automation",
                variables=ScriptVariables(cv.template_complex(config["variables"])), log_exceptions=False,
            )
            await asyncio.wait_for(script.async_run({
                "device_entities_list": [STATUS, "sensor.second_activity"],
                "task_active_entity": "binary_sensor.memory_task_active",
                "mop_intensity_entity": "select.memory_intensity", "mop_route_entity": "",
            }, context=Context()), timeout=5)
            attempts = [item for item in calls if item[0] == "clean"]
            alerts = [item for item in calls if item[0] == "alert"]
            if scenario.startswith("success"):
                assert len(attempts) == (2 if scenario == "success_after_failure" else 1)
                assert [a[2]["title"] for a in alerts] == ["：已开始清扫", "：已完成"]
                assert all(a[2]["level"] == "info" for a in alerts)
                if scenario == "success_after_washing":
                    assert alerts[0][1] == 101
                if scenario == "success_after_occupied":
                    assert attempts[0][1] == 60
                if scenario == "success_after_failure":
                    assert attempts[1][1] >= 90 + 60
                    assert attempts[1][1] <= window * 60
            elif scenario in ("manual_then_idle", "manual_then_docked", "exit_redocked", "exit_interrupted", "lost_status"):
                assert len(attempts) == 1
                assert len(alerts) == 1 and alerts[0][2]["level"] == "warning"
                assert "未确认启动" in alerts[0][2]["title"]
                assert "不再重试" in alerts[0][2]["message"]
            elif scenario in ("no_status", "ambiguous_status", "unavailable_status", "other_task"):
                assert not attempts
                assert len(alerts) == 1 and alerts[0][2]["level"] == "warning"
                assert "已完成" not in alerts[0][2]["title"] and "已开始" not in alerts[0][2]["title"]
            else:
                assert len(alerts) == 1
                assert alerts[0][2]["title"] == "扫地机定时清扫未执行"
                assert len(attempts) == (0 if scenario in ("busy", "occupied") else 3 if scenario == "failure" else 1)
                assert alerts[0][1] >= window * 60
            if scenario == "zero_window":
                assert attempts[0][1] == 0
                assert timers == [90]

    asyncio.run(exercise())


@pytest.mark.parametrize("scenario", [
    "initial", "blocked", "unready", "missing", "unavailable", "before_clean",
    "first_wait", "second_wait", "retry_wait", "tail", "blank", "broken",
])
def test_garage_lock_checkpoints(tmp_path, monkeypatch, scenario):
    """Run the real lock guard and wake its real HA listeners, with no device I/O."""
    async def exercise():
        hass = HomeAssistant(str(tmp_path))
        phase, problem = "sensor.renamed_phase", "binary_sensor.renamed_fault"
        # 2026-12-31 at 15:00 after the brief 13:30 docking report.
        attrs = {
            "task_door_mode": "after_exit", "options": ["idle", "held_at_door", "blocked"],
            "reason": "pause_not_confirmed", "initial_reason": "unmanaged_return",
            "reason_history": ["unmanaged_return", "pause_not_confirmed"],
            "recovery_required": True, "recovery_ready": scenario != "unready",
            "recovery_blocker": "garage_dock_unverified" if scenario == "unready" else None,
        }
        problem_attrs = {
            "device_class": "problem", "task_door_mode": "after_exit",
            "reason": "return_context_lost",
        }
        hass.states.async_set("vacuum.memory_robot", "docked")
        hass.states.async_set(STATUS, "charging", OPTIONS)
        hass.states.async_set("binary_sensor.memory_task_active", "off")
        hass.states.async_set("binary_sensor.memory_presence", "on" if scenario == "retry_wait" else "off")
        hass.states.async_set(problem, "off", problem_attrs)
        if scenario in ("missing", "unavailable"):
            if scenario == "unavailable":
                hass.states.async_set(phase, "unavailable", attrs)
            hass.states.async_set(problem, "on", problem_attrs)
        elif scenario == "blocked":
            hass.states.async_set(phase, "blocked", {
                **attrs, "reason": "exit_mode_reconfirmation_required", "initial_reason": None,
                "recovery_required": False, "recovery_ready": False,
            })
        elif scenario in ("before_clean", "first_wait", "second_wait", "retry_wait"):
            hass.states.async_set(phase, "idle", attrs)
        else:
            hass.states.async_set(phase, "held_at_door", attrs)
        calls, alerts, waits = [], [], []

        async def record(call):
            calls.append(call.service)
            if scenario == "before_clean":
                hass.states.async_set(phase, "held_at_door", attrs)
            if scenario == "second_wait" and call.service == "clean_area":
                hass.states.async_set(STATUS, "washing_the_mop", OPTIONS)

        async def alert(call):
            alerts.append(dict(call.data))
            if scenario == "broken":
                raise HomeAssistantError("simulated alert failure")

        hass.services.async_register("select", "select_option", record)
        hass.services.async_register("vacuum", "set_fan_speed", record)
        hass.services.async_register("vacuum", "clean_area", record)
        hass.services.async_register("roborock_plus", "reset_garage_control", record)
        hass.services.async_register("script", "memory_alert", alert)
        original = _ScriptRun._async_futures_with_timeout

        def inject_lock(run, timeout):
            futures, handle, future = original(run, timeout)
            if handle is None:
                return futures, handle, future
            waits.append(timeout)
            if scenario == "second_wait" and len(waits) == 1:
                handle.cancel()
                return futures, hass.loop.call_later(0, future.set_result, None), future
            # Do not resolve the timeout. Only a matching state listener can wake the script.
            hass.loop.call_soon(hass.states.async_set, phase, "held_at_door", attrs)
            return futures, handle, future

        monkeypatch.setattr(_ScriptRun, "_async_futures_with_timeout", inject_lock)
        config = load_blueprint(window=30, interval=5)
        if scenario == "blank":
            config["variables"]["notify_script"] = "  "
        actions = config["actions"][-1:] if scenario == "tail" else config["actions"]
        sequence = await async_validate_actions_config(hass, cv.SCRIPT_SCHEMA(actions))
        script = Script(
            hass, sequence, "Lock checkpoints", "automation",
            variables=ScriptVariables(cv.template_complex(config["variables"])), log_exceptions=False,
        )
        await asyncio.wait_for(script.async_run({
            "device_entities_list": [STATUS, phase, problem], "area_label": "次卧",
            "task_active_entity": "binary_sensor.memory_task_active",
            "mop_intensity_entity": "select.memory_intensity", "mop_route_entity": "",
        }, context=Context()), timeout=5)
        assert waits == {"first_wait": [90], "second_wait": [90, 90], "retry_wait": [300]}.get(scenario, [])
        assert calls == {
            "before_clean": ["select_option"], "first_wait": ["select_option", "clean_area"],
            "second_wait": ["select_option", "clean_area"],
        }.get(scenario, [])
        if scenario == "blank":
            assert not alerts
            return
        assert len(alerts) == 1 and "柜门控制锁止" in alerts[0]["title"]
        message = alerts[0]["message"]
        if scenario in ("missing", "unavailable"):
            assert "返航上下文丢失" in message and "手动复位" not in message
        elif scenario == "blocked":
            assert "旧版出库模式" in message and "手动复位" not in message
        else:
            assert "未确认暂停" in message and "未受管返航" in message
            if scenario == "unready":
                assert "尚未确认稳定停靠" in message and "手动复位" not in message
            else:
                assert "手动复位" in message

    asyncio.run(exercise())
