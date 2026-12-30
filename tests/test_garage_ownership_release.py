"""A reloaded integration must be able to take its own door back.

History: `GarageRuntime.shutdown()` cancelled tasks and dropped listeners, but left
itself in the process-wide `owners` map under the cover entity id. A reload then
found the door "already owned" by a runtime that no longer existed, raised
`duplicate_binding`, and the `except` around setup turned that into
`coordinator.garage_setup_error`. The runtime was never attached, so every clean
command hit `session_recovery_required` -- the robot beeped and did nothing.

Observed 2026-11-08 13:50, immediately after a reload:
    binary_sensor.ke_ting_sao_di_ji_garage_control_problem  on
    reason = duplicate_binding
    phase  = blocked

The leak is invisible until something reloads, which is why it survived two
rewrites: no test ever built a runtime, shut it down, and asked for the door again.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401 - builds the package namespace
from _garage_pkg import garage_runtime
from _garage_pkg.garage_runtime import GarageRuntime


COVER = "cover.garage"


def _states():
    class States:
        def __init__(self):
            self._states = {}

        def set(self, entity_id, state, **attributes):
            self._states[entity_id] = NS(state=state, attributes=dict(attributes), context=None)

        def get(self, entity_id):
            return self._states.get(entity_id)

    states = States()
    states.set(COVER, "closed", current_position=0)
    states.set("binary_sensor.open", "on")
    states.set("binary_sensor.closed", "off")
    return states


def _runtime(hass, duid="robot-a"):
    """A runtime with inert dependencies; only ownership bookkeeping is tested."""
    binding = {
        "enabled": True,
        "cover_entity_id": COVER,
        "task_door_mode": "after_exit",
        "open_source": "contact",
        "close_source": "contact",
        "open_contact": "binary_sensor.open",
        "close_contact": "binary_sensor.closed",
        "open_contact_state": "on",
        "close_contact_state": "off",
        "contact_settle_seconds": 0,
        "handover_confirmed": True,
        "operation_timeout_seconds": 5,
        "dock_settle_seconds": 1,
    }
    coordinator = NS(
        duid=duid, duid_slug=duid,
        config_entry=NS(options={}, entry_id="entry"),
        data=NS(clean_summary=None),
        properties_api=NS(
            map_content=NS(map_data=NS(charger=NS(x=0.0, y=0.0))),
            command=NS(send=_noop_send),
        ),
    )
    return GarageRuntime(
        hass, coordinator, binding, store=None,
        zone_provider=lambda: None, clock=lambda: 0.0, utc=lambda: 0.0,
    )


async def _noop_send(name, params=None):
    return {"ok": True}


def _hass():
    return NS(
        states=_states(),
        services=NS(async_call=_noop_call),
        bus=NS(async_fire=lambda *a, **k: None, async_listen=lambda *a, **k: (lambda: None)),
        data={},
    )


async def _noop_call(*args, **kwargs):
    return None


def test_shutdown_releases_the_door_for_the_next_runtime():
    """The whole defect, at its smallest.

    Without the release the second registration sees a stale owner and the door
    can never come back after any reload.
    """
    hass = _hass()
    owners = hass.data.setdefault(garage_runtime.REGISTRY_KEY, {})

    first = _runtime(hass)
    owners[COVER] = first
    first.shutdown()

    assert COVER not in owners, (
        "a shut-down runtime must not keep owning the door; otherwise the next "
        "setup raises duplicate_binding and every clean is refused")

    second = _runtime(hass, duid="robot-a")
    assert COVER not in owners
    owners[COVER] = second
    assert owners[COVER] is second


def test_shutdown_leaves_another_runtime_alone():
    """Only release the entry that is actually mine.

    A second entry managing a different door must be untouched, and a map entry
    that already points at somebody else must not be deleted by my teardown.
    """
    hass = _hass()
    owners = hass.data.setdefault(garage_runtime.REGISTRY_KEY, {})

    mine = _runtime(hass)
    other = object()
    owners[COVER] = mine
    owners["cover.other"] = other

    mine.shutdown()

    assert "cover.other" in owners and owners["cover.other"] is other
    assert COVER not in owners


def test_shutdown_is_idempotent():
    """Unload can run twice; the second pass must not raise or remove a new owner."""
    hass = _hass()
    owners = hass.data.setdefault(garage_runtime.REGISTRY_KEY, {})
    mine = _runtime(hass)
    owners[COVER] = mine
    mine.shutdown()

    successor = object()
    owners[COVER] = successor
    mine.shutdown()          # late second call, after a new owner appeared

    assert owners.get(COVER) is successor, (
        "a stale runtime must not evict the runtime that replaced it")


def test_setup_after_shutdown_no_longer_reports_duplicate_binding():
    """The user-visible symptom, expressed as the ownership check it fails on.

    The real symptom was `reason = duplicate_binding` on
    `garage_control_problem`, produced by exactly this branch:

        if binding['cover_entity_id'] in owners:
            raise GarageControlError('duplicate_binding')

    `async_setup_garages` itself needs a live HomeAssistant object, so the branch
    is exercised directly rather than through the whole setup function; the state
    that decides it is the map this file owns.
    """
    hass = _hass()
    owners = hass.data.setdefault(garage_runtime.REGISTRY_KEY, {})

    first = _runtime(hass)
    owners[COVER] = first
    first.shutdown()

    # This is the predicate that raised, and what it must now answer.
    assert COVER not in owners, "the reload would raise duplicate_binding again"
    assert first.binding["cover_entity_id"] == COVER

@pytest.mark.parametrize('fault', ['store', 'restore', 'upgrade', 'listen', 'cancel', 'parallel'])
def test_atomic_setup(monkeypatch, fault):
    from unittest.mock import AsyncMock, Mock
    from homeassistant.helpers import event
    from _garage_pkg import safe_zone_store, door_sweep_store

    hass = _hass()
    rt = _runtime(hass)
    c = rt.coordinator
    entry = c.config_entry
    entry.options = {'garage_bindings': {c.duid: rt.binding}}
    entry.runtime_data = NS(v1=[c])
    entry.async_on_unload = Mock()
    hass.config_entries = NS(async_entries=lambda _: [entry])
    hass.bus.async_fire = Mock()
    monkeypatch.setattr(garage_runtime, 'resolve_binding', lambda *_: rt.binding)
    monkeypatch.setattr(garage_runtime, 'validate_binding_ownership', lambda *a, **k: None)
    for module, name in [(safe_zone_store, 'get_safe_zone_store'), (door_sweep_store, 'get_door_sweep_store')]:
        monkeypatch.setattr(module, name, lambda _: NS(async_load=AsyncMock()))
    release = Mock()
    seen = []
    def register(*_):
        seen.append(c.garage_runtime)
        return release
    monkeypatch.setattr(event, 'async_track_state_change_event', register)
    monkeypatch.setattr(GarageRuntime, 'async_restore', AsyncMock(side_effect=ValueError if fault == 'restore' else None))
    monkeypatch.setattr(GarageRuntime, '_upgrade_door_confirmation', AsyncMock(side_effect=ValueError if fault == 'upgrade' else None))

    async def read(_):
        assert c.garage_runtime is None and c.garage_setup_error
        assert COVER in hass.data[garage_runtime.REGISTRY_KEY]
        if fault == 'store':
            raise ValueError
        if fault == 'parallel':
            other = NS(**vars(c))
            await garage_runtime.async_setup_garages(hass, NS(**{**vars(entry), 'runtime_data': NS(v1=[other])}))
            assert other.garage_setup_error == 'duplicate_binding'
    monkeypatch.setattr(door_sweep_store, 'FixedReviewStore', lambda _: NS(async_get=read))
    if fault in ('listen', 'cancel'):
        hass.bus.async_listen = Mock(side_effect=ValueError if fault == 'listen' else asyncio.CancelledError)
    if fault == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(garage_runtime.async_setup_garages(hass, entry))
    else:
        asyncio.run(garage_runtime.async_setup_garages(hass, entry))
    if fault == 'parallel':
        assert c.garage_runtime and not c.garage_setup_error
        entry.options['garage_bindings'][c.duid] = {'enabled': False}
        with pytest.raises(garage_runtime.GarageControlError, match='garage_reload_blocked'):
            asyncio.run(c.garage_runtime.move_door('open'))
        c.garage_runtime.shutdown()
    else:
        assert c.garage_setup_error and c.garage_runtime is None
        entry.async_on_unload.assert_not_called()
    assert COVER not in hass.data[garage_runtime.REGISTRY_KEY]
    if fault in ('listen', 'cancel', 'parallel'):
        assert seen == [None]
        release.assert_called_once()


def test_only_unbound_routine_can_go_direct(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.roborock_plus import button, vacuum, garage_entities

    c = NS(duid='a', config_entry=NS(options={}), execute_routines=AsyncMock(), garage_runtime=None)
    entity = object.__new__(button.RoborockRoutineButtonEntity)
    entity._coordinator, entity._routine_id = c, 5
    monkeypatch.setattr(button, 'async_watch_clean_command_started', Mock())
    asyncio.run(entity.async_press())
    c.execute_routines.assert_awaited_once_with(5)
    v = object.__new__(vacuum.RoborockVacuum)
    v.coordinator = c
    phase = object.__new__(garage_entities.GaragePhaseSensor)
    phase.coordinator = c
    assert phase._phase == 'blocked' and phase._phase in garage_entities.GARAGE_PHASES
    for bound, error in [(True, None), (True, 'garage_setup_failed'), (False, 'garage_reload_blocked')]:
        c.config_entry.options = {'garage_bindings': {'a': {'enabled': bound}}}
        c.garage_setup_error = error
        for call in [entity.async_press(), v.send('app_start'), v.send('app_charge'), v.send('app_resume'),
                     v.send('app_goto_target'), v.async_start_garage_cleaning_stage({'command': 'app_start'}),
                     v.async_request_garage_open(), v.async_request_garage_close()]:
            with pytest.raises(ServiceValidationError):
                asyncio.run(call)
    assert c.execute_routines.await_count == 1


def test_first_return_between_refresh_and_registration_is_protected(monkeypatch):
    """C4/C5. A door subscription takes effect after the first poll."""
    import time
    from unittest.mock import AsyncMock
    from homeassistant.helpers import event
    from test_garage_runtime_behaviour import build_runtime
    from _garage_pkg import safe_zone_store, door_sweep_store

    template, c, services, door = build_runtime(opened=False)
    hass, entry = template.hass, c.config_entry
    c.properties_api.status = NS(current_map=0)
    entry.options = {'garage_bindings': {c.duid: template.binding}}
    entry.runtime_data = NS(v1=[c])
    unload, callbacks, removed = [], [], []
    entry.async_on_unload = unload.append
    hass.config_entries = NS(async_entries=lambda _: [entry])
    monkeypatch.setattr(garage_runtime, 'resolve_binding', lambda *_: template.binding)
    monkeypatch.setattr(garage_runtime, 'validate_binding_ownership', lambda *a, **k: None)
    monkeypatch.setattr(safe_zone_store, 'get_safe_zone_store',
                        lambda _: NS(async_load=AsyncMock(), get_loaded=lambda _: None))
    monkeypatch.setattr(door_sweep_store, 'get_door_sweep_store', lambda _: NS(async_load=AsyncMock()))
    monkeypatch.setattr(door_sweep_store, 'FixedReviewStore', lambda _: NS(async_get=AsyncMock()))

    def register(_hass, entities, callback):
        assert c.garage_runtime is None
        callbacks.append(callback)
        c.sample('docking', docked=False, outside=True, now=time.time())
        def fail_unsubscribe():
            raise RuntimeError('injected disconnect')
        return fail_unsubscribe

    monkeypatch.setattr(event, 'async_track_state_change_event', register)
    hass.bus.async_listen = lambda *_: lambda: removed.append('service')

    async def send(name):
        assert c.garage_runtime is not None
        c.robot_commands.append(name)

    async def read():
        c.sample('paused', docked=False, outside=True, now=time.time())
        c.garage_status_sample['map_flag'] = 0
        c.garage_runtime.observe_status()
        return c.garage_status_sample

    c.properties_api.command.send = send
    c.async_read_garage_status = read

    async def run():
        c.sample('charging', docked=True, outside=False, now=time.time())
        await garage_runtime.async_setup_garages(hass, entry)
        rt = c.garage_runtime
        assert rt and rt._safety.busy
        await rt._safety._brake
        assert rt.controller.last_error == 'protective_pause_confirmed'
        unload[0]()
        door(True)
        callbacks[0](None)
        assert removed == ['service'] and not hass.data[garage_runtime.REGISTRY_KEY]
        assert c.robot_commands == ['app_pause'] and not services.calls
    asyncio.run(run())
