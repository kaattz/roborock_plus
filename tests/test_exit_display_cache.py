"""Only cache ordinary display data. Physical dispatch rechecks the live frame."""
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

import garage_pkg_loader  # noqa: F401
from _garage_pkg.safe_zone_editor import exit_clearance_for
from test_cabinet_sweep_exit import cabinet


def test_display_cache_reuses_work_but_never_returns_shared_targets(monkeypatch):
    setup = cabinet(monkeypatch)
    rt = setup.runtime
    c = rt.coordinator
    c.garage_runtime = rt
    calculate = Mock(wraps=rt._legacy_exit_settings)
    monkeypatch.setattr(rt, '_legacy_exit_settings', calculate)
    info = rt.diagnostic_exit_clearance()
    expected = dict(info['legacy_target'])
    info['legacy_target']['x'] += 100
    for _ in range(20):
        assert exit_clearance_for(c)['legacy_target'] == expected
    assert calculate.call_count == 1
    # Same bytes from a new read must still invalidate the frame cache.
    setup.trait.raw_api_response = memoryview(setup.trait.raw_api_response).tobytes()
    assert rt.diagnostic_exit_clearance()['legacy_target'] == expected
    assert calculate.call_count == 2
    c.properties_api.status.current_map = 1
    assert rt.diagnostic_exit_clearance()['legacy_target'] is None
    assert calculate.call_count == 2  # Floor mismatch rejects before projection.
    c.properties_api.status.current_map = 0
    c.properties_api.maps.current_map_info.add_time += 1
    assert rt.diagnostic_exit_clearance()['legacy_target'] == expected
    rt.binding['controlled_exit_distance_mm'] += 10
    assert rt.diagnostic_exit_clearance()['legacy_target']['x'] == expected['x'] + 10
    rt.controller._command_epoch += 1
    rt.diagnostic_exit_clearance()
    assert calculate.call_count == 5
    rt._controlled_exit_settings()
    assert calculate.call_count == 6


def test_setup_error_hides_cached_vacuum_and_zones_target(monkeypatch):
    rt = cabinet(monkeypatch).runtime
    c = rt.coordinator
    c.garage_runtime = rt
    assert exit_clearance_for(c)['legacy_target']
    c.garage_setup_error = 'garage_reload_blocked'
    info = exit_clearance_for(c)
    assert info['reason'] == 'runtime_unavailable'
    assert info['legacy_target'] is None


def test_cabinet_target_rechecks_time_and_calibration(monkeypatch):
    setup = cabinet(monkeypatch)
    rt = setup.runtime
    calls = 0
    original = rt._legacy_exit_settings

    def counted():
        nonlocal calls
        calls += 1
        return original()

    monkeypatch.setattr(rt, '_legacy_exit_settings', counted)
    first = rt.diagnostic_exit_clearance()
    assert first['legacy_target'] == {'x': 1700, 'y': 0}
    first['legacy_target']['x'] = 0
    assert rt.diagnostic_exit_clearance()['legacy_target']['x'] == 1700
    assert calls == 1
    now = rt.utc
    rt.utc = lambda: now() + 1000
    assert rt.diagnostic_exit_clearance()['legacy_target'] is None
    rt.utc = now
    setup.record['revision'] = 'invalid'
    assert rt.diagnostic_exit_clearance()['legacy_target'] is None


def test_short_exit_never_advertises_a_goto(monkeypatch):
    rt = cabinet(monkeypatch).runtime
    rt.coordinator._device = NS(product=NS(model='roborock.vacuum.a143'))
    monkeypatch.setattr(rt, '_legacy_exit_settings', pytest.fail)
    info = rt.diagnostic_exit_clearance()
    assert info['controlled_exit_method'] == 'app_rc_start'
    assert info['legacy_target'] is None
    assert not {'target', 'supervision', 'permitted', 'auto_close'} & info.keys()


@pytest.mark.parametrize('state,attrs,expected', [
    ('on', {}, True), ('off', {}, False), ('on', {'restored': True}, False), ('unknown', {}, False),
])
def test_diagnostic_close_checks_live_permission_once(monkeypatch, state, attrs, expected):
    rt = cabinet(monkeypatch).runtime
    rt.binding['close_permission_entity'] = 'input_boolean.allowed'
    get = Mock(side_effect=[NS(state=state, attributes=attrs), NS(state='on', attributes={})])
    monkeypatch.setattr(rt.hass.states, 'get', get)
    assert rt.diagnostic_close_allowed() is expected
    get.assert_called_once_with('input_boolean.allowed')
