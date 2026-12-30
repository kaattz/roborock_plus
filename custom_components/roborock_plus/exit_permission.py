"""User consent is local to one loaded runtime. Options only persist intent and locks."""
from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import asdict, dataclass
from hashlib import sha256

from .door_sweep import build_parked_door_sweep
from .door_sweep_context import preview_revision, saved_map_added_at
from .door_sweep_fixed import check_fixed_return
from .exit_sweep import ExitBounds, ExitCorridor, ExitPlan, map_route, plan_exit
from .garage_config import GarageConfigError, resolve_binding
from .garage_door import GarageControlError

# A human action must follow promptly. This is never a sensor freshness limit.
ARM_SECONDS = 300
FREEZE = 'roborock_plus_exit_frozen'
MODE_FIELDS = {'exit_clearance_mode', 'exit_verification_pending', 'exit_auto_close'}


def frame_id(raw):
    """V1 index and sequence in the header do not make a second observation."""
    if not isinstance(raw, bytes) or len(raw) < 20:
        raise GarageControlError('position_unverifiable')
    return sha256(memoryview(raw)[int.from_bytes(raw[2:4], 'little'):]).hexdigest()


@dataclass(frozen=True)
class ExitEvidence:
    """From an independently verified installation. Never populated by HA form fields."""
    bounds: ExitBounds
    corridor: ExitCorridor
    buffer_mm: float
    max_age_s: float
    site_revision: str
    external_clear: bool


def fixed_geometry(rt, raw):
    review = rt.fixed_review
    api = rt.coordinator.properties_api
    flag = api.status.current_map
    if type(flag) is not int or api.home.current_map_data.map_flag != flag:
        raise ValueError('map_reference_generation_changed')
    check = check_fixed_return(raw, review, binding=rt.binding, duid=rt.coordinator.duid,
                               map_flag=flag, map_added_at=saved_map_added_at(api, flag))
    if check.dock_drift_mm != 0:
        raise ValueError('baseline_dock_changed')
    return build_parked_door_sweep(rt.binding, review['reference']['parked_position'], review['placement'])


@dataclass(frozen=True)
class Assessment:
    revision: str
    identity: str
    geometry: bool
    reason: str | None
    evidence: ExitEvidence | None = None
    plan: ExitPlan | None = None


def assess(rt, raw=None, *, _preview_evidence=...):
    """Never use either the old rectangle or its offset to plan a sweep exit."""
    review = rt.fixed_review
    binding = rt.binding
    evidence = None
    reason = None
    geometry = False
    plan = None
    try:
        if not review:
            raise ValueError('fixed_review_required')
        if raw is None:
            from .v1_map_access import position_content
            raw = position_content(rt.coordinator).raw_api_response
        sweep = fixed_geometry(rt, raw)
        geometry = True
        if rt.exit_evidence is None:
            raise ValueError('exit_bounds_unverified')
        evidence = rt.exit_evidence() if _preview_evidence is ... else _preview_evidence
        if evidence is None or not isinstance(evidence, ExitEvidence):
            evidence = None
            raise ValueError('exit_bounds_unverified')
        if (not evidence.site_revision or type(evidence.max_age_s) not in (float, int)
                or not 0 < evidence.max_age_s < math.inf):
            raise ValueError('exit_bounds_unverified')
        point = review['reference']['parked_position']
        args = {'bounds': evidence.bounds, 'corridor': evidence.corridor,
                'buffer_mm': evidence.buffer_mm, 'revision': review['physical_revision']}
        plan = plan_exit(sweep, point, **args)
        b = evidence.bounds
        radius = sweep.radius_mm + max(b.dock_mm, b.travel_mm, b.stopped_mm) + evidence.corridor.max_deviation_mm
        route = map_route(raw, point, plan.candidate, radius_mm=radius)
        plan = plan_exit(sweep, point, **args, route=route)
        if evidence.external_clear is not True:
            reason = 'exit_external_conflict'
        elif plan.verdict != 'pass':
            reason = plan.reason or 'exit_route_unverified'
    except ValueError as err:
        reason = getattr(err, 'reason', None) or str(err) or 'geometry_unconfirmed'
    except Exception:  # noqa: BLE001 - an unavailable evidence source must revoke consent
        reason = 'exit_evidence_unavailable'
    try:
        identity = preview_revision(duid=rt.coordinator.duid, review=review,
                                    binding={k: v for k, v in binding.items() if k not in MODE_FIELDS},
                                    evidence=asdict(evidence) if evidence else None)
    except (TypeError, ValueError, OverflowError):
        identity = 'invalid'
        reason = 'exit_evidence_unavailable'
    revision = preview_revision(identity=identity, mode={k: binding.get(k) for k in MODE_FIELDS})
    return Assessment(revision, identity, geometry, reason, evidence, plan)


class ExitPermission:
    def __init__(self, rt):
        self.rt = rt
        self.signature = None
        self.armed_until = None
        self.running_epoch = None
        self.completed = None
        self.pending = None
        self.frames = deque(maxlen=64)
        self.key = (getattr(rt.entry, 'entry_id', None), rt.coordinator.duid)
        self._preview = None
        self._legacy_preview = None

    def preview_assessment(self):
        """One display-only assessment. Control and options commits always call assess."""
        from .v1_map_access import position_content

        rt = self.rt
        api = getattr(rt.coordinator, 'properties_api', None)
        flag = getattr(getattr(api, 'status', None), 'current_map', None)
        floor = getattr(getattr(api, 'home', None), 'current_map_data', None)
        raw = (getattr(position_content(rt.coordinator), 'raw_api_response', None)
               if getattr(api, 'map_content', None) is not None else None)
        # Keep one immutable frame reference. Comparing its identity is O(1) and
        # retaining it prevents an unrelated frame reusing the same object ID.
        try:
            key = json.dumps((
                rt.coordinator.duid, rt.binding, rt.controller.binding,
                rt.entry.options.get('garage_bindings', {}).get(rt.coordinator.duid),
                rt.fixed_review, flag, getattr(floor, 'map_flag', None),
                saved_map_added_at(api, flag), self.signature, self.armed_until,
                self.running_epoch, self.frozen, rt._closed, rt.controller._command_epoch,
                rt.controller.held_at_door, rt.exit_evidence is None,
            ), allow_nan=False)
        except (TypeError, ValueError, AttributeError):
            self._preview = None
            return assess(rt)
        evidence = ...
        if self._preview is not None:
            frame, previous, result = self._preview
            if frame is raw and previous == key:
                if rt.exit_evidence is None and result.evidence is None:
                    return result
                if result.evidence is not None and rt.exit_evidence is not None:
                    try:
                        evidence = rt.exit_evidence()
                        if (isinstance(evidence, ExitEvidence) and evidence == result.evidence
                                and evidence.external_clear is result.evidence.external_clear):
                            return result
                    except Exception:  # noqa: BLE001 - do not retry a failed live check
                        self._preview = None
                        return Assessment('invalid', 'invalid', False, 'exit_evidence_unavailable')
        # A volatile provider must not replace a denial with a second reading.
        result = assess(rt) if evidence is ... else assess(rt, _preview_evidence=evidence)
        if (raw is None or isinstance(raw, bytes)) and result.reason != 'exit_evidence_unavailable':
            self._preview = raw, key, result
        else:
            self._preview = None
        return result

    def accept_frame(self, raw, previous):
        from .v1_map_access import position_content
        current = position_content(self.rt.coordinator).raw_api_response
        token = frame_id(raw)
        if token in self.frames or any(token == frame_id(frame) for frame in (previous, current)):
            raise GarageControlError('position_unverifiable')
        self.frames.append(token)

    @property
    def mode(self):
        return self.rt.binding.get('exit_clearance_mode', 'legacy')

    @property
    def supervised(self):
        return self.rt.binding.get('exit_verification_pending') is True

    @property
    def active(self):
        return self.supervised or self.mode != 'legacy'

    @property
    def frozen(self):
        return self.key[0] in getattr(self.rt.hass, 'data', {}).get(FREEZE, set())

    def revoke(self):
        self.signature = self.armed_until = self.running_epoch = self.completed = None

    def matches(self):
        rt = self.rt
        try:
            configured = rt.entry.options.get('garage_bindings', {}).get(rt.coordinator.duid)
            return (rt.binding == rt.controller.binding and
                    (configured == rt.binding or resolve_binding(rt.entry.options, rt.coordinator.duid) == rt.binding))
        except (ValueError, AttributeError, TypeError):
            return False

    def reason(self, result, *, revoke=True):
        rt = self.rt
        if rt._closed or self.frozen:
            return 'exit_reload_required'
        if result.reason or not self.matches():
            if revoke:
                self.revoke()
            return result.reason or 'exit_preview_expired'
        if not self.active:
            return 'exit_observation_only'
        if self.signature != result.revision:
            if revoke and (self.signature is not None or self.completed != result.identity):
                self.revoke()
            return 'exit_review_required'
        if self.supervised:
            if self.armed_until is not None:
                if rt.clock() >= self.armed_until:
                    if revoke:
                        self.revoke()
                    return 'exit_authorization_expired'
            elif self.running_epoch != rt.controller._command_epoch:
                if revoke:
                    self.signature = self.running_epoch = None
                return 'exit_verification_locked'
        return None

    def require(self, raw=None):
        result = assess(self.rt, raw)
        reason = self.reason(result)
        if reason:
            raise GarageControlError(reason)
        return result

    def check(self):
        if self.active:
            self.require()
        elif self.frozen:
            raise GarageControlError('exit_reload_required')

    def begin(self, controlled):
        self.check()
        if self.supervised:
            if self.armed_until is None or not controlled:
                raise GarageControlError('exit_verification_locked')
            self.armed_until = None
            self.running_epoch = self.rt.controller._command_epoch

    def end(self, success):
        if self.running_epoch is None:
            return
        result = assess(self.rt)
        passed = success and not self.reason(result)
        self.revoke()
        if passed:
            self.completed = result.identity

    def idle(self):
        rt = self.rt
        c = rt.controller
        rt.controller.refresh()
        return (not rt._closed and not rt._manual_return_blocks_commands()
                and not (rt._sequence_task and not rt._sequence_task.done())
                and not c.task_in_progress and not c.task_running() and not c.held_at_door
                and not c._closing and not c.close_interrupted
                and not (c.return_in_progress and not c.return_completed)
                and c.robot_docked() and c.robot.task_active is False
                and not c.door_blocked_reason() and (c.open_confirmed() != c.closed_confirmed()))

    def validate(self, action, result):
        rt = self.rt
        if not self.idle() or not self.matches():
            raise GarageConfigError('exit_not_idle')
        if action == 'release':
            if not self.supervised:
                raise GarageConfigError('exit_verification_locked')
            return
        if action == 'legacy':
            if self.supervised or self.mode != 'sweep' or not rt.legacy_exit_valid():
                raise GarageConfigError('exit_legacy_invalid')
            return
        if action == 'disable_close' and self.mode == 'sweep' and not self.supervised:
            return
        if result.reason or self.supervised:
            raise GarageConfigError(result.reason or 'exit_verification_locked')
        if action == 'arm':
            if not rt.binding.get('controlled_exit_enabled'):
                raise GarageConfigError('exit_verification_locked')
        elif action == 'sweep':
            if self.completed != result.identity:
                raise GarageConfigError('exit_supervision_required')
        elif action == 'enable_close' and self.mode == 'sweep':
            if self.reason(result):
                raise GarageConfigError('exit_review_required')
            try:
                rt.controller._protection_age()
            except GarageControlError as err:
                raise GarageConfigError(err.reason) from err
        else:
            raise GarageConfigError('exit_review_required')
        if reason := rt._fixed_dock_reason(result):
            raise GarageConfigError(reason)

    async def change(self, action, revision, save):
        rt = self.rt
        if rt._passage_lock.locked() or self.frozen:
            raise GarageConfigError('exit_not_idle')
        async with rt._passage_lock:
            result = assess(rt)
            if revision != result.revision:
                raise GarageConfigError('exit_preview_expired')
            self.validate(action, result)
            updated = dict(rt.binding, exit_clearance_mode=(
                action if action in ('legacy', 'sweep') else self.mode),
                exit_verification_pending=action == 'arm', exit_auto_close=action == 'enable_close')
            # No await between the last inspection, reserving the runtime and HA's write.
            frozen = rt.hass.data.setdefault(FREEZE, set())
            frozen.add(self.key[0])
            self.pending = (action, result.identity, updated.copy(), self.completed, rt.clock() + ARM_SECONDS,
                            self.signature == result.revision)
            try:
                save(updated)
            except Exception as err:
                self.pending = None
                frozen.discard(self.key[0])
                raise GarageConfigError('exit_save_failed') from err
            self.revoke()

    def finish(self, old):
        rt = self.rt
        pending, old.pending = old.pending, None
        if (not pending or old is self or old.key != self.key or not self.frozen
                or not self.idle() or not self.matches()):
            raise GarageConfigError('exit_reload_failed')
        action, identity, expected, completed, deadline, signed = pending
        result = assess(rt)
        if (expected != rt.binding or result.identity != identity or rt.clock() >= deadline
                or (action == 'legacy' and not rt.legacy_exit_valid())):
            raise GarageConfigError('exit_reload_failed')
        if self.active and action != 'release' and (action != 'disable_close' or signed):
            if result.reason or rt._fixed_dock_reason(result):
                raise GarageConfigError(result.reason or 'exit_reload_failed')
            if action == 'enable_close':
                try:
                    rt.controller._protection_age()
                except GarageControlError as err:
                    raise GarageConfigError(err.reason) from err
            self.signature = result.revision
            if self.supervised:
                self.armed_until = deadline
        if action == 'release' and completed == identity:
            self.completed = identity
        rt.hass.data[FREEZE].discard(self.key[0])
        rt.publish()
