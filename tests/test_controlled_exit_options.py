"""The controlled-exit switch must be reachable from the options UI.

The feature is useless if it can only be enabled by editing .storage by hand. It
also must not nag: the three waypoint numbers are only asked for once the switch
is on, because an off feature should not demand values nobody will use.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_options_ui import CONFIG_FLOW, _options_handler, _page_keys, _valid_garage


def timing_step(values):
    handler = _options_handler()
    handler._garage_draft = dict(values)
    return asyncio.run(handler.async_step_garage_timing())


BASE = {
    'enabled': True,
    'task_door_mode': 'after_exit',
    'cover_entity_id': 'cover.garage',
    'open_source': 'contact',
    'close_source': 'contact',
    'open_contact': 'binary_sensor.open',
    'open_contact_state': 'on',
    'close_contact': 'binary_sensor.closed',
    'close_contact_state': 'on',
    'contact_settle_seconds': 1,
    'handover_confirmed': True,
}


def test_the_switch_is_offered_on_the_timing_step():
    page = timing_step(BASE)
    assert 'controlled_exit_enabled' in _page_keys(page)


def test_the_waypoint_numbers_are_hidden_while_the_switch_is_off():
    """An off feature must not demand three numbers."""
    page = timing_step(BASE)
    keys = _page_keys(page)
    assert 'controlled_exit_direction' not in keys
    assert 'controlled_exit_distance_mm' not in keys
    assert 'controlled_exit_timeout_seconds' not in keys


def test_the_waypoint_numbers_appear_once_the_switch_is_on():
    page = timing_step({**BASE, 'controlled_exit_enabled': True})
    keys = _page_keys(page)
    assert {'controlled_exit_direction', 'controlled_exit_distance_mm',
            'controlled_exit_timeout_seconds'} <= keys


def test_the_defaults_describe_the_measured_geometry():
    page = timing_step({**BASE, 'controlled_exit_enabled': True})
    defaults = {}
    for marker, _selector in page['data_schema'].items():
        key = marker.key
        if key.startswith('controlled_exit'):
            defaults[key] = marker.description.get('suggested_value', marker.default)
    assert defaults.get('controlled_exit_distance_mm') == 623
    assert defaults.get('controlled_exit_direction') == 'auto'
    assert defaults.get('controlled_exit_timeout_seconds') == 120


def test_saved_values_win_over_the_defaults():
    page = timing_step({**BASE, 'controlled_exit_enabled': True,
                        'controlled_exit_distance_mm': 900,
                        'controlled_exit_direction': 'west',
                        'controlled_exit_timeout_seconds': 60})
    values = {}
    for marker, _selector in page['data_schema'].items():
        key = marker.key
        if key.startswith('controlled_exit'):
            values[key] = marker.description.get('suggested_value', marker.default)
    assert values['controlled_exit_distance_mm'] == 900
    assert values['controlled_exit_direction'] == 'west'
    assert values['controlled_exit_timeout_seconds'] == 60


def test_every_label_exists_in_all_three_translation_files():
    for name in ('strings.json', 'translations/en.json', 'translations/zh-Hans.json'):
        step = json.loads((CONFIG_FLOW.parent / name).read_text(encoding='utf-8'))[
            'options']['step']['garage_timing']
        for key in ('controlled_exit_enabled', 'controlled_exit_direction',
                    'controlled_exit_distance_mm', 'controlled_exit_timeout_seconds'):
            assert key in step['data'], f'{name}: no label for {key}'
            assert key in step['data_description'], f'{name}: no description for {key}'


def test_sweep_hides_legacy_fields_and_does_not_require_legacy_distance():
    values = dict(_valid_garage(), controlled_exit_enabled=True, controlled_exit_timeout_seconds=120,
                  exit_clearance_mode='sweep')
    handler = _options_handler()
    handler._garage_draft = values
    handler._exit_geometry = lambda: pytest.fail("sweep must not consult old zone")
    page = asyncio.run(handler.async_step_garage_timing())
    assert 'controlled_exit_timeout_seconds' in _page_keys(page)
    assert {'controlled_exit_direction', 'controlled_exit_distance_mm'}.isdisjoint(_page_keys(page))
    scope = handler.async_step_garage.__globals__
    assert scope['validate_binding'](values)['exit_clearance_mode'] == 'sweep'
    for changes in ({'exit_clearance_mode': 'legacy'}, {'exit_clearance_mode': 'other'},
                    {'exit_auto_close': 1}, {'exit_verification_pending': 'false'}):
        with pytest.raises(scope['GarageConfigError']):
            scope['validate_binding']({**values, **changes})


def exit_fixture():
    binding = dict(_valid_garage(), controlled_exit_enabled=True,
                   controlled_exit_direction='west', controlled_exit_distance_mm=630,
                   controlled_exit_timeout_seconds=120)
    options = {'garage_control_version': 1, 'garage_bindings': {'robot-a': binding}}
    flow = _options_handler(options)
    entry = flow.config_entry
    flow.hass.data = {'roborock_plus_options_snapshot': {entry.entry_id: options}}
    events = []
    preview = {'revision': 'abc', 'review_revision': 'review', 'target': {'x': 112, 'y': 250}, 'mode': 'legacy',
               'permitted': False, 'geometry_valid': True, 'reason': 'field_check', 'supervision': 'none'}

    async def change(action, revision, save):
        flow.hass.loop = asyncio.get_running_loop()
        events.append(('locked', action, revision))
        save(dict(binding, exit_verification_pending=True))
        events.append('frozen')

    def update(saved_entry, *, options):
        assert saved_entry is entry
        events.append('write')
        saved_entry.options = options
        return True

    old = SimpleNamespace(
        fixed_review=True, diagnostic_exit_clearance=lambda: preview, exit_clearance=lambda: preview,
        async_exit_options=change, owns_garage_work=lambda: False,
        publish=lambda: None, shutdown=lambda: events.append('shutdown'), notify=events.append,
    )
    entry.runtime_data.v1[0].garage_runtime = old
    flow.hass.config_entries.async_update_entry = update
    menu = asyncio.run(flow.async_step_garage_select())
    assert menu["menu_options"] == ["garage_geometry", "garage", "garage_timing", "garage_exit"]
    selected = asyncio.run(flow.async_step_garage_exit())
    assert selected['step_id'] == 'garage_exit'
    assert selected['description_placeholders']['revision'] == 'abc'
    assert '112' in selected['description_placeholders']['target']
    return flow, events, preview, old


def submit(flow, **changes):
    request = {'action': 'arm', 'physical_checked': True}
    return asyncio.run(flow.async_step_garage_exit({**request, **changes}))


@pytest.mark.parametrize("missing", ["review_revision", "revision", "target", "fixed_review"])
def test_incomplete_candidate_hides_review_without_changing_permission(missing):
    flow, events, preview, runtime = exit_fixture()
    if missing == "fixed_review":
        runtime.fixed_review = None
    else:
        preview.pop(missing)

    def forbidden():
        raise AssertionError("listing menu choices must not reauthorize the exit")

    runtime.exit_clearance = forbidden
    menu = asyncio.run(flow.async_step_garage_menu())
    assert "garage_exit" not in menu["menu_options"]
    assert not events


@pytest.mark.parametrize("saved", [{"exit_clearance_mode": "sweep"}, {"exit_verification_pending": True}])
def test_review_remains_reachable_for_special_modes_without_a_candidate(saved):
    flow = _options_handler({"garage_bindings": {"robot-a": {**_valid_garage(), **saved}}})
    menu = asyncio.run(flow.async_step_garage_select())
    assert "garage_exit" in menu["menu_options"]


def test_exit_requires_explicit_confirmation_and_same_preview():
    flow, events, preview, _ = exit_fixture()
    assert submit(flow, physical_checked=False)['errors']
    assert submit(flow, physical_checked=1)['errors']
    assert submit(flow, action='force')['errors']
    preview['revision'] = 'changed'
    assert submit(flow)['errors']['base'] == 'exit_preview_expired'
    assert events == []


def test_pending_offers_only_release_and_sweep_can_restart_supervised_review():
    flow, events, preview, _ = exit_fixture()
    preview.update(mode='sweep', supervision='locked')
    page = submit(flow)
    assert page['errors'] and not events
    assert next(iter(page['data_schema'].values()))['options'] == ['release']
    preview.update(supervision='none')
    page = asyncio.run(flow.async_step_garage_exit())
    assert 'arm' in next(iter(page['data_schema'].values()))['options']


def test_ordinary_binding_form_cannot_arm_or_bypass_a_verification_lock():
    for pending in (False, True):
        saved = dict(_valid_garage(), exit_verification_pending=pending)
        handler = _options_handler({'garage_bindings': {'robot-a': saved}})
        handler._garage_duid = 'robot-a'
        handler._garage_draft = dict(saved, exit_verification_pending=not pending)
        assert handler._save_garage_binding()['reason'] == 'exit_review_required'


@pytest.mark.parametrize('failure', ['write', 'race', 'sibling', 'detached'])
def test_exit_submit_does_not_overwrite_a_concurrent_change_or_interrupt_other_work(failure):
    flow, events, _, _ = exit_fixture()
    entry = flow.config_entry
    if failure == 'write':
        flow.hass.config_entries.async_update_entry = lambda *args, **kwargs: False
    elif failure == 'race':
        entry.options = {**entry.options, 'changed': True}
    elif failure == 'sibling':
        busy = SimpleNamespace(_closed=False, _passage_lock=SimpleNamespace(locked=lambda: True),
                               controller=SimpleNamespace())
        entry.runtime_data.v1.append(SimpleNamespace(
            duid='b', garage_runtime=busy, device=SimpleNamespace(name='Robot B')))
    else:
        entry.runtime_data.v1[0].garage_runtime = None
    result = submit(flow)
    assert result['type'] == 'abort' or result['errors']
    assert 'frozen' not in events and 'write' not in events
    assert 'exit_review_generation' not in entry.options
    assert not flow.hass.data.get('roborock_plus_exit_reload')


@pytest.mark.parametrize('result', ['success', 'failed', 'exception', 'stale', 'old_runtime'])
def test_reload_hands_off_only_once_after_matching_success(result):
    from test_garage_observation_revocation import options_listener
    flow, events, _, old = exit_fixture()
    entry = flow.config_entry
    page = submit(flow)
    assert page['type'] == 'create_entry' and page['data'] is None
    assert events == [('locked', 'arm', 'abc'), 'write', 'frozen']
    assert entry.options['garage_bindings']['robot-a']['controlled_exit_distance_mm'] == 630
    assert entry.options['garage_bindings']['robot-a']['exit_verification_pending']

    async def reload(entry_id):
        assert entry_id == entry.entry_id
        assert events[-1] == 'shutdown'
        if result == 'exception':
            raise RuntimeError('reload failed')
        if result == 'stale':
            entry.options = {**entry.options, 'unrelated': 'changed'}
        if result != 'old_runtime':
            entry.runtime_data.v1[0].garage_runtime = SimpleNamespace(finish_exit_reload=events.append)
        return result != 'failed'

    flow.hass.config_entries.async_reload = reload
    listener = options_listener()
    if result == 'exception':
        with pytest.raises(RuntimeError, match='reload failed'):
            asyncio.run(listener(flow.hass, entry))
    else:
        asyncio.run(listener(flow.hass, entry))
    assert not flow.hass.data.get('roborock_plus_exit_reload')
    if result == 'success':
        asyncio.run(listener(flow.hass, entry))
        assert events.count(old) == 1
    else:
        assert events[-1] == 'exit_reload_failed'
        assert old not in events


def test_exit_options_and_strategy_translated():
    for name in ('strings.json', 'translations/en.json', 'translations/zh-Hans.json'):
        data = json.loads((CONFIG_FLOW.parent / name).read_text(encoding='utf-8'))
        assert 'review_exit' not in data['options']['step']['garage_select']['data']
        assert data['options']['step']['garage_menu']['menu_options']['garage_exit']
        step = data['options']['step']['garage_exit']
        assert {'action', 'physical_checked'} <= step['data'].keys()
        assert '{revision}' in step['description'] and '{target}' in step['description']
        for service in ('preview_door_sweep', 'confirm_door_sweep'):
            assert 'parked_20_v1' in data['services'][service]['fields']['strategy']['description']
