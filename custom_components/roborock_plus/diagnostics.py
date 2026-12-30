"""Read-only Roborock Plus diagnostics from local runtime snapshots."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from math import isfinite
import re
from typing import Any

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant

from .const import DEFAULT_DRAWABLES
from .coordinator import RoborockConfigEntry
from .door_sweep_store import STORAGE_KEY as SWEEPS
from .garage_config import DOOR_TYPES, EVIDENCE_SOURCES, NUMERIC_RANGES
from .safe_zone_store import STORAGE_KEY as ZONES

_SETTINGS = {
    "v1_local_status_poll_interval", "v1_map_position_poll_interval",
    "clean_command_watch_timeout", "v1_stuck_detection_enabled", "v1_stuck_window",
    "v1_stuck_radius", "show_background", "show_rooms", "show_walls",
    "garage_control_version", "exit_review_generation",
}
_BINDING_SETTINGS = {
    *NUMERIC_RANGES, "enabled", "allow_estimated", "handover_confirmed",
    "controlled_exit_enabled", "exit_verification_pending", "exit_auto_close",
    "geometry_schema", "open_position", "close_position",
}
_BINDING_CHOICES = {
    "door_type": DOOR_TYPES,
    "open_source": EVIDENCE_SOURCES,
    "close_source": EVIDENCE_SOURCES,
    "position_kind": ("measured", "estimated"),
    "task_door_mode": ("hold_open", "after_exit"),
    "exit_clearance_mode": ("legacy", "sweep"),
}


def _numbers(values: Mapping, keys: Collection[str]) -> dict[str, Any]:
    """Only copy known numeric settings and switches, never arbitrary nested data."""
    return {
        key: value for key, value in values.items() if key in keys
        and (type(value) in (int, bool) or (type(value) is float and isfinite(value)))
    }


def _options(options: Mapping, aliases: dict[str, str]) -> dict[str, Any]:
    """DUIDs also occur as dictionary keys and inside the initialized list."""
    result = _numbers(options, _SETTINGS)
    if isinstance(drawables := options.get("drawables"), Mapping):
        result["drawables"] = _numbers(drawables, DEFAULT_DRAWABLES)
    if isinstance(bindings := options.get("garage_bindings"), Mapping):
        result["garage_bindings"] = {}
        for index, (duid, binding) in enumerate(bindings.items()):
            if not isinstance(binding, Mapping):
                continue
            alias = aliases.get(duid, f"**UNLOADED-{index}**")
            summary = _numbers(binding, _BINDING_SETTINGS)
            for key, choices in _BINDING_CHOICES.items():
                if binding.get(key) in choices:
                    summary[key] = binding[key]
            result["garage_bindings"][alias] = summary
    return result


def _garage(coordinator: Any) -> dict[str, Any]:
    """Read the last observed contacts without refreshing controller evidence."""
    runtime = getattr(coordinator, "garage_runtime", None)
    controller = getattr(runtime, "controller", None)
    state = getattr(controller, "state", None)
    error = getattr(coordinator, "garage_setup_error", None)
    issue = getattr(getattr(runtime, "_safety", None), "issue", None)
    phase = getattr(controller, "phase", None)
    timing = getattr(controller, "return_pause_timing", None)
    result = {
        "phase": "blocked" if error or (issue and phase != "held_at_door") else phase,
        "last_error": getattr(controller, "last_error", None),
        "garage_setup_error": error,
        "held_at_door": getattr(controller, "held_at_door", None),
        "task_in_progress": getattr(controller, "task_in_progress", None),
        "safety_issue": issue,
        "return_pause_timing": None if timing is None else {
            key: timing.get(key) for key in ("sent_at", "ack_at", "push_at", "confirmed_at")
        },
    }
    binding = getattr(runtime, "binding", None) or {}
    for direction in ("open", "close"):
        endpoint = getattr(state, direction, None)
        source = f"{direction}_source"
        result[source] = getattr(endpoint, "source", binding.get(source))
        result[f"{direction}_quality"] = getattr(endpoint, "quality", None)
    return result


def _v1_snapshot(hass: HomeAssistant, coordinator: Any) -> dict[str, Any]:
    """Read existing stores only. A missing store means unknown calibration."""
    zones, sweeps = hass.data.get(ZONES), hass.data.get(SWEEPS)
    duid = getattr(coordinator, "duid", None)
    zone = None
    if duid and zones is not None and getattr(zones, "_loaded", True):
        zone = zones.get_loaded(duid) is not None
    sweep = None
    if duid and sweeps is not None and getattr(sweeps, "_loaded", True):
        try:
            record = sweeps.get_loaded(duid)
        except ValueError:
            sweep = {"invalid": True}
        else:
            if record is not None:
                revision = record.get("revision")
                version = record.get("passage_reference_version")
                if (isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{64}", revision)
                        and type(version) is int):
                    sweep = {"revision": revision, "passage_reference_version": version}
                else:
                    sweep = {"invalid": True}
    device = getattr(coordinator, "device", None)
    return {
        "garage": _garage(coordinator),
        "door_sweep": sweep,
        "safe_zone_configured": zone,
        "map_pipeline": getattr(coordinator, "map_pipeline_stats", {}),
        "stuck_detection": {
            "enabled": getattr(coordinator, "is_stuck_detection_enabled", None),
            "is_stuck": getattr(coordinator, "is_stuck", None),
            "seconds": getattr(coordinator, "stuck_seconds", None),
            "backstop": getattr(coordinator, "stuck_is_backstop", None),
        },
        "connection": {
            "connected": getattr(device, "is_connected", None),
            "local": getattr(device, "is_local_connected", None),
            "official_cloud": getattr(coordinator, "is_official_cloud", None),
        },
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: RoborockConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinators = getattr(config_entry, "runtime_data", None)
    aliases = {}
    devices = {}
    if coordinators is not None:
        v1 = {id(robot) for robot in coordinators.v1}
        for i, coordinator in enumerate(coordinators.values()):
            alias = f"**REDACTED-{i}**"
            # SDK diagnostic_data() serializes all traits, including home data.
            device = getattr(coordinator, "device", None)
            devices[alias] = {
                "device": {"online": getattr(device, "is_connected", None)},
                "product": {"model": getattr(getattr(device, "product", None), "model", None)},
            }
            if id(coordinator) in v1:
                if duid := getattr(coordinator, "duid", None):
                    aliases[duid] = alias
                devices[alias].update(_v1_snapshot(hass, coordinator))
    return {
        "config_entry": {
            key: REDACTED for key in ("username", "base_url", "user_data")
            if key in config_entry.data
        },
        "options": _options(config_entry.options, aliases),
        "coordinators": devices,
    }
