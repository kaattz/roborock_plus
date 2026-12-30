"""Synchronous checks immediately before writing garage bindings."""

from __future__ import annotations

from datetime import datetime, timedelta
import time
from typing import Any


def _parked(coordinator: Any) -> bool:
    """Require a fresh completed poll and reject newer conflicting SDK state."""
    sample = getattr(coordinator, "garage_status_sample", None) or {}
    start, end = sample.get("request_started_at"), sample.get("sampled_at")
    interval = getattr(coordinator, "update_interval", None)
    if (not getattr(coordinator, "last_update_success", False)
            or not isinstance(interval, timedelta)
            or not isinstance(start, datetime) or start.utcoffset() is None
            or not isinstance(end, datetime) or end.utcoffset() is None):
        return False
    now = time.time()
    if not now - 2 * interval.total_seconds() <= start.timestamp() <= end.timestamp() <= now:
        return False
    status = getattr(getattr(coordinator, "properties_api", None), "status", None)
    state = getattr(status, "state", None)
    return (sample.get("state") in ("charging", "charging_complete")
            and getattr(state, "name", state) == sample["state"]
            and sample.get("in_cleaning") == sample.get("in_returning") == 0
            and getattr(status, "in_cleaning", None) == getattr(status, "in_returning", None) == 0)


def _in_flight(runtime: Any) -> bool:
    """A static fault may need a binding repair. Never interrupt live work."""
    controller = runtime.controller
    return (runtime._closed or runtime._passage_lock.locked() or runtime._manual_return_pending
            or runtime._manual_return_epoch is not None or runtime._requesting_close
            or controller.task_in_progress or controller._closing or controller._pause_pending
            or (runtime._sequence_task is not None and not runtime._sequence_task.done())
            or (controller._protecting_return is not None and not controller._protecting_return.done())
            or (controller.return_in_progress and not controller.return_completed
                and not controller.held_at_door and controller.phase != "blocked"))


def binding_changes_control(previous: dict, bindings: dict) -> bool:
    """Editing a disabled draft does not change any active door permission."""
    for duid in previous.keys() | bindings.keys():
        old = previous.get(duid, {})
        new = bindings.get(duid, {})
        old_enabled, new_enabled = old.get("enabled"), new.get("enabled")
        if not old_enabled and not new_enabled:
            continue
        if old != new:
            return True
    return False


def binding_blocker(hass: Any, entry: Any, bindings: dict, *, reviewed: Any = None) -> str | None:
    """Recheck the whole entry. A reload replaces all robots, even on a one-door edit."""
    previous = entry.options.get("garage_bindings", {})
    if reviewed is None and not binding_changes_control(previous, bindings):
        return None
    robots = {device.duid: device for device in entry.runtime_data.v1}
    affected = {duid for settings in (previous, bindings)
                for duid, binding in settings.items() if binding.get("enabled")}
    if not affected.issubset(robots):
        return "garage_dock_unverified"
    for device in robots.values():
        runtime = getattr(device, "garage_runtime", None)
        # ExitPermission.change already checks the reviewed robot under its
        # passage lock. The independent safety brake need not hold that lock.
        if (getattr(device, "garage_setup_error", None) in ("session_recovery_required", "garage_reload_blocked")
                or getattr(getattr(runtime, "_safety", None), "busy", False)
                or (runtime is not None and runtime is not reviewed and _in_flight(runtime))):
            return "garage_busy"
        if device.duid in affected and not _parked(device):
            return "garage_dock_unverified"
    old_doors = {b.get("cover_entity_id") for b in previous.values() if b.get("enabled")}
    new_doors = {b.get("cover_entity_id") for b in bindings.values() if b.get("enabled")}
    for entity_id in old_doors | new_doors:
        cover = hass.states.get(entity_id) if entity_id else None
        # An offline door can be retired, never retained or newly selected.
        retiring = entity_id not in new_doors
        if retiring and (cover is None or cover.state in ("unknown", "unavailable")):
            continue
        # A broken contact must not prevent repairing its own binding.
        if (cover is None or cover.state not in ("open", "closed")
                or (not retiring and cover.attributes.get("restored"))):
            return "garage_motion_unverified"
    return None
