"""Offline command ownership and lifecycle tests."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.roborock_plus import clean_command_watch as watch
from test_garage_stage_integration import installation, stage


def robot(duid, tasks):
    def start(hass, coro, **kwargs):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task
    return NS(duid=duid, config_entry=NS(
        options={}, entry_id="entry", async_create_background_task=start))


def test_watch_replacement_is_per_device_and_stale_cleanup_is_harmless(monkeypatch):
    async def run():
        hass = NS(data={}, bus=NS(async_fire=Mock()))
        gate = asyncio.Event()
        tasks = []
        a, b = robot("a", tasks), robot("b", tasks)

        async def never_started(**kwargs):
            await gate.wait()
            return False
        monkeypatch.setattr(watch, "async_watch_until_task_starts", never_started)
        watch.async_watch_clean_command_started(hass, a, "first")
        watch.async_watch_clean_command_started(hass, b, "other")
        await asyncio.sleep(0)
        watch.async_watch_clean_command_started(hass, a, "second")
        await asyncio.sleep(0)
        assert tasks[0].cancelled() and not tasks[1].done()
        await asyncio.sleep(0)  # Let the old task's done callback run before replacement.
        watch.async_watch_clean_command_started(hass, a, "third")
        gate.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert tasks[2].cancelled()
        assert sorted(call.args[1]["command"] for call in hass.bus.async_fire.call_args_list) == ["other", "third"]
        assert not hass.data[watch.WATCHERS]
    asyncio.run(run())


@pytest.mark.parametrize("source", ["vacuum", "routine", "stage"])
def test_real_garage_dispatch_takes_over_start_watch(monkeypatch, source):
    async def run():
        from custom_components.roborock_plus.button import RoborockRoutineButtonEntity
        from homeassistant.components.button import ButtonEntityDescription
        rig = installation(monkeypatch)
        rt, vacuum = rig.runtime, rig.vacuum
        c, hass = rt.coordinator, rt.hass
        vacuum.hass = hass
        vacuum.entity_id = "vacuum.test"
        generic = []
        c.config_entry.async_create_background_task = robot(c.duid, generic).config_entry.async_create_background_task
        gate = asyncio.Event()
        monkeypatch.setattr(watch, "async_watch_until_task_starts", lambda **kw: gate.wait())
        watch.async_watch_clean_command_started(hass, c, "earlier_unmanaged")
        await asyncio.sleep(0)
        assert len(generic) == 1
        monitor = AsyncMock(wraps=rt._await_clean_started)
        monkeypatch.setattr(rt, "_await_clean_started", monitor)
        if source == "routine":
            c.execute_routines = AsyncMock()
            btn = RoborockRoutineButtonEntity(c, ButtonEntityDescription(key="7", name="Test"))
            btn.hass, btn.entity_id = hass, "button.test"
            await btn.async_press()
        elif source == "vacuum":
            await vacuum.async_send_command("app_start")
        else:
            await vacuum.async_start_garage_cleaning_stage(stage(), timeout_minutes=2)
        if rt._sequence_task:
            await rt._sequence_task
        await asyncio.sleep(0)
        monitor.assert_awaited_once()
        assert len(generic) == 1 and generic[0].cancelled()
    asyncio.run(run())


def test_unowned_command_still_warns_and_unload_cleans_up(monkeypatch):
    async def run():
        hass = NS(data={}, bus=NS(async_fire=Mock()))
        tasks = []
        c = robot("a", tasks)
        c.garage_runtime = NS(monitors_clean_start=lambda command: False)
        monkeypatch.setattr(watch, "async_watch_until_task_starts", AsyncMock(return_value=False))
        watch.async_watch_clean_command_started(hass, c, "app_start")
        assert len(tasks) == 1
        await tasks[0]
        hass.bus.async_fire.assert_called_once()
        assert hass.bus.async_fire.call_args.args[1]["command"] == "app_start"
        watch.async_watch_clean_command_started(hass, c, "execute_scene")
        tasks[1].cancel()  # HA cancels entry-owned tasks on unload.
        await asyncio.gather(tasks[1], return_exceptions=True)
        assert not hass.data[watch.WATCHERS]
        hass.bus.async_fire.assert_called_once()
    asyncio.run(run())
