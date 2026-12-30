"""Read-only display queries must neither consume nor revive control permissions."""
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

import garage_pkg_loader  # noqa: F401
from _garage_pkg import exit_permission as ep
from _garage_pkg.safe_zone_editor import exit_clearance_for
from test_cabinet_sweep_exit import cabinet
from test_exit_takeover import rig


def test_display_cache_reuses_work_but_never_returns_shared_targets(monkeypatch):
    rt, c, *_ = rig(monkeypatch)
    c.garage_runtime = rt
    calls = 0
    original = ep.assess

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(ep, 'assess', counted)
    info = rt.exit_clearance()
    expected = dict(info['target'])
    info['target']['x'] += 100
    for _ in range(20):
        assert exit_clearance_for(c)['target'] == expected
    assert calls == 1
    c.properties_api.map_content.raw_api_response += b'changed'
    rt.diagnostic_exit_clearance()
    c.properties_api.status.current_map = 1
    rt.diagnostic_exit_clearance()
    c.properties_api.maps = NS(current_map_info=NS(map_flag=1, add_time=17))
    rt.diagnostic_exit_clearance()
    rt.fixed_review['physical_revision'] = 'changed'
    rt.diagnostic_exit_clearance()
    rt.binding['operation_timeout_seconds'] += 1
    rt.diagnostic_exit_clearance()
    rt.binding['exit_clearance_mode'] = 'sweep'
    rt.diagnostic_exit_clearance()
    rt.controller._command_epoch += 1
    rt.diagnostic_exit_clearance()
    assert calls == 8


def test_setup_error_hides_cached_vacuum_and_zones_target(monkeypatch):
    rt, c, *_ = rig(monkeypatch)
    c.garage_runtime = rt
    assert exit_clearance_for(c)['target']
    c.garage_setup_error = 'garage_reload_blocked'
    info = exit_clearance_for(c)
    assert info['reason'] == 'runtime_unavailable'
    assert info['target'] is None and not info['permitted']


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


def test_read_only_does_not_revoke_or_reuse_expired_authorization(monkeypatch):
    rt, c, *_ = rig(monkeypatch, exit_verification_pending=True)
    c.garage_runtime = rt
    permission = rt._exit
    permission.signature = rt.exit_clearance()['revision']
    permission.armed_until = 10
    rt.clock = lambda: 9
    assert exit_clearance_for(c)['supervision'] == 'armed'
    rt.clock = lambda: 10
    monkeypatch.setattr(permission, 'revoke', pytest.fail)
    assert exit_clearance_for(c)['reason'] == 'exit_authorization_expired'
    assert rt.exit_target_attributes()['exit_clearance']['supervision'] == 'locked'
    assert permission.signature and permission.armed_until == 10
    permission.armed_until = None
    permission.running_epoch = rt.controller._command_epoch - 1
    assert exit_clearance_for(c)['reason'] == 'exit_verification_locked'
    assert permission.signature and permission.running_epoch is not None


def test_diagnostic_close_checks_live_permission_without_revoke(monkeypatch):
    rt, c, *_ = rig(monkeypatch, exit_clearance_mode='sweep',
                    close_permission_entity='input_boolean.allowed')
    c.garage_runtime = rt
    permission = rt._exit
    permission.signature = rt.exit_clearance()['revision']
    rt.hass.states.set('input_boolean.allowed', 'on')
    assert rt.diagnostic_close_allowed()
    rt.hass.states.set('input_boolean.allowed', 'on', restored=True)
    assert not rt.diagnostic_close_allowed()
    rt.hass.states.set('input_boolean.allowed', 'on')
    rt.hass.data[ep.FREEZE] = {permission.key[0]}
    assert not rt.diagnostic_close_allowed()
    rt.hass.data[ep.FREEZE].clear()
    evidence = rt.exit_evidence()
    rt.exit_evidence = lambda: replace(evidence, external_clear=False)
    assert not rt.diagnostic_close_allowed()
    assert exit_clearance_for(c)['reason'] == 'exit_external_conflict'
    assert permission.signature is not None
    assert not rt.close_allowed()
    assert permission.signature is None


@pytest.mark.parametrize('failure', ['denial', 'unavailable'])
def test_display_never_retries_a_failed_live_check(monkeypatch, failure):
    rt, *_ = rig(monkeypatch, exit_clearance_mode='sweep')
    rt._exit.signature = rt.exit_clearance()['revision']
    assert rt.diagnostic_close_allowed()
    allowed = rt.exit_evidence()
    calls = 0

    def changing_evidence():
        nonlocal calls
        calls += 1
        if calls > 1:
            return allowed
        if failure == 'unavailable':
            raise ValueError('offline')
        return replace(allowed, external_clear=False)

    rt.exit_evidence = changing_evidence
    assert not rt.diagnostic_close_allowed()
    assert calls == 1
    assert rt._exit.signature is not None
