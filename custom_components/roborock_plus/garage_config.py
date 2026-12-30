"""Pure validation of per-robot garage bindings; never operates a device."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import math
import re
from typing import Any

CONF_GARAGE_BINDINGS = "garage_bindings"
INITIALIZED_KEY = "garage_initialized_duids"
CONF_GARAGE_CONTROL_VERSION = "garage_control_version"
GARAGE_CONTROL_VERSION = 1

#: Directions a controlled exit may travel, plus ``auto`` which derives one.
EXIT_DIRECTIONS = ("auto", "north", "south", "east", "west")
#: The four concrete axes; ``auto`` is resolved before anything acts on it.
EXIT_AXES = ("north", "south", "east", "west")

NUMERIC_RANGES = {
    "open_travel_seconds": (1, 600),
    "close_travel_seconds": (1, 600),
    "travel_margin_seconds": (0, 120),
    "contact_settle_seconds": (0, 60),
    "position_settle_seconds": (0, 60),
    "operation_timeout_seconds": (1, 1800),
    "dock_settle_seconds": (1, 300),
    "controlled_exit_distance_mm": (1, 65535),
    "controlled_exit_timeout_seconds": (10, 300),
}
EVIDENCE_SOURCES = ("contact", "position", "timed")

# Physical dimensions deliberately have no invented defaults. A partial draft is
# editable, but it cannot create a runtime door-sweep model.
DOOR_TYPES = ("unconfigured", "swing_single", "swing_double", "lift_up")
DOOR_SWEEP_SIDES = ("outside", "inside", "both")
DOOR_HINGE_SIDES = ("left", "right")
DOOR_NUMERIC_RANGES = {
    "parked_body_to_door_gap_mm": (0, 65535),
    "door_heading_deg": (0, 360),  # upper endpoint excluded by validation
    "dock_to_door_mm": (0, 65535),
    "door_lateral_offset_mm": (-65535, 65535),
    "door_width_mm": (0, 65535),
    "door_leaf_width_mm": (0, 65535),
    "door_left_leaf_width_mm": (0, 65535),
    "door_right_leaf_width_mm": (0, 65535),
    "door_panel_height_mm": (0, 65535),
    "robot_diameter_mm": (0, 65535),
    "safety_margin_mm": (0, 65535),
}
DOOR_GEOMETRY_FIELDS = (
    "geometry_schema", "parked_body_to_door_gap_mm",
    "door_type", "door_heading_deg", "dock_to_door_mm", "door_lateral_offset_mm",
    "door_width_mm", "door_leaf_width_mm", "door_hinge_side",
    "door_left_leaf_width_mm", "door_right_leaf_width_mm", "door_panel_height_mm",
    "door_sweep_side", "robot_diameter_mm", "safety_margin_mm",
)

# Controlled exit: drive the robot straight out of the cabinet before a clean
# command, close the door at the waypoint, then start cleaning.
#
# The default waypoint is this household's measured geometry: the robot parks at
# (25696, 28439) and the danger zone's lower edge is y=27123, so y=26500 is
# 747mm past that edge -- enough to rotate, not so far that the trip looks like a
# detour. It is only a form default; enabling the feature requires the operator
# to state all three numbers explicitly, because default-x-with-custom-y is a
# combination nobody has verified.
DEFAULT_CONTROLLED_EXIT_TIMEOUT = 120

#: How far past the danger-zone edge the waypoint sits, in millimetres. This is
#: the number the safety rule actually constrains, and the one stored in the
#: binding. The household's current waypoint (25696, 26500) is exactly 623mm past
#: the -Y edge at y=27123, so this default reproduces it behaviour-for-behaviour.
DEFAULT_CONTROLLED_EXIT_DISTANCE = 623

#: How close the reported position must be to the waypoint to count as arrived.
#: Robot docking precision is not zero; demanding the exact point would time out
#: forever.
#:
#: 200mm rather than the original 400mm: the waypoint clears the zone edge by
#: 623mm, so a 400mm tolerance would let the robot be judged "arrived" while only
#: 223mm clear of the door -- close enough that the swing could reach it. At
#: 200mm the worst case keeps 423mm. The risk of a stricter tolerance is a
#: timeout when localisation drifts, which `trip_finished()` covers: a robot that
#: reports its trip over and is confirmed outside still counts as arrived.
CONTROLLED_EXIT_TOLERANCE_MM = 200

CONTROLLED_EXIT_FIELDS = (
    "controlled_exit_distance_mm",
    "controlled_exit_direction",
    "controlled_exit_timeout_seconds",
)


def resolve_exit_direction(
    *,
    dock: tuple[float, float],
    zone_min: tuple[float, float],
    zone_max: tuple[float, float],
    requested: str = "auto",
) -> str | None:
    """Return which way the robot leaves the cabinet.

    A manual choice always wins. Otherwise the axis is the dominant component of
    "danger-zone centre minus charger" -- **not** "the nearest edge". Measured
    2026-11-08: the dock sits 373mm from the +X edge and 325mm from the +Y edge,
    while the real exit is -Y at 1316mm, the *farthest* edge. Choosing the nearest
    edge would drive the robot at the closed door beside the cabinet, which is the
    2026-10-25 graze this whole feature exists to avoid.

    Returns ``None`` when the geometry cannot answer (the dock sits exactly at the
    zone centre), so callers refuse rather than guess a direction.
    """
    if requested in EXIT_AXES:
        return requested
    if requested != "auto":
        raise GarageConfigError("invalid_controlled_exit_direction", "controlled_exit_direction")
    dock_x, dock_y = dock
    vy = (zone_min[1] + zone_max[1]) / 2 - dock_y
    vx = (zone_min[0] + zone_max[0]) / 2 - dock_x
    if vx == 0 and vy == 0:
        return None
    if abs(vy) >= abs(vx):
        return "north" if vy < 0 else "south"
    return "west" if vx < 0 else "east"


def resolve_exit_target(
    *,
    dock: tuple[float, float],
    zone_min: tuple[float, float],
    zone_max: tuple[float, float],
    direction: str,
    distance_mm: float,
) -> tuple[int, int] | None:
    """Build the waypoint from a direction and a clearance past the zone edge.

    ``distance_mm`` is measured **past the boundary**, not from the dock: that is
    the only number the safety rule actually constrains, so it is the one worth
    storing. The dock-relative figure the household thinks in is derived for
    display (``exit_distance_from_dock``).

    Only the axis component varies. The cross-axis coordinate stays on the dock,
    which is what "drive straight out" has always meant here.
    """
    axis = resolve_exit_direction(
        dock=dock, zone_min=zone_min, zone_max=zone_max, requested=direction,
    )
    if axis is None:
        return None
    dock_x, dock_y = dock
    if axis == "north":
        return int(round(dock_x)), int(round(zone_min[1] - distance_mm))
    if axis == "south":
        return int(round(dock_x)), int(round(zone_max[1] + distance_mm))
    if axis == "west":
        return int(round(zone_min[0] - distance_mm)), int(round(dock_y))
    return int(round(zone_max[0] + distance_mm)), int(round(dock_y))


def exit_distance_from_dock(
    *,
    dock: tuple[float, float],
    zone_min: tuple[float, float],
    zone_max: tuple[float, float],
    direction: str,
    distance_mm: float,
) -> float | None:
    """Return how far the trip is measured from the dock, for display only.

    ``distance_mm`` plus the dock-to-edge distance along the axis. ``None`` when
    the direction cannot be resolved, so the form can say "unknown" instead of
    showing a number computed from a guess.
    """
    axis = resolve_exit_direction(
        dock=dock, zone_min=zone_min, zone_max=zone_max, requested=direction,
    )
    if axis is None:
        return None
    dock_x, dock_y = dock
    if axis == "north":
        to_edge = dock_y - zone_min[1]
    elif axis == "south":
        to_edge = zone_max[1] - dock_y
    elif axis == "west":
        to_edge = dock_x - zone_min[0]
    else:
        to_edge = zone_max[0] - dock_x
    return float(to_edge) + float(distance_mm)


def required_timing_fields(binding: Mapping[str, Any]) -> tuple[str, ...]:
    """Return only timings consumed by the explicitly selected evidence."""
    required = {"operation_timeout_seconds", "dock_settle_seconds"}
    for direction in ("open", "close"):
        source = binding.get(f"{direction}_source")
        if source == "contact":
            required.add("contact_settle_seconds")
        if source == "position":
            required.add("position_settle_seconds")
        if source == "timed" or (source == "position" and binding.get("position_kind") == "estimated"):
            required.update((f"{direction}_travel_seconds", "travel_margin_seconds"))
    return tuple(key for key in NUMERIC_RANGES if key in required)


def visible_timing_fields(binding: Mapping[str, Any]) -> tuple[str, ...]:
    """Keep the legacy contact delay in stored bindings, not in the editor."""
    return tuple(key for key in required_timing_fields(binding) if key != "contact_settle_seconds")


def suggested_timing_values(binding: Mapping[str, Any]) -> dict[str, int]:
    """Suggest UI policy values; never invent hardware travel or repair a binding."""
    required = required_timing_fields(binding)
    suggestions = {key: value for key, value in {
        # A magnetic door contact is a latched binary switch: one coherent reading is the
        # fact. A settle window only filters chatter, and chatter can only be observed by
        # polling -- this integration has no polling loop, so a non-zero window never
        # elapses and every endpoint stays "unsettled" forever. That made a closed door
        # unreadable and the whole binding inert. Zero is the correct default for a
        # contact; a position value genuinely varies while the door travels, so it keeps
        # its window.
        "travel_margin_seconds": 10, "contact_settle_seconds": 0,
        "position_settle_seconds": 2, "dock_settle_seconds": 5,
    }.items() if key in required}
    values = {**suggestions, **binding}
    longest = 0.0
    for direction in ("open", "close"):
        try:
            longest = max(longest, _endpoint_wait(values, direction))
        except GarageConfigError:
            # Keep the other known direction's wait. The incomplete direction
            # remains a required input and cannot pass strict validation.
            continue
    suggestions["operation_timeout_seconds"] = max(90, math.ceil(longest + 30))
    return suggestions


class GarageConfigError(ValueError):
    """A stable machine-readable configuration failure."""

    def __init__(self, reason: str, field: str | None = None) -> None:
        self.reason = reason
        self.field = field
        super().__init__(reason if field is None else f"{reason}: {field}")


class DoorSweepError(GarageConfigError):
    """An unavailable or invalid physical door-sweep model."""


def validate_door_parameters(binding: Mapping[str, Any], *, complete: bool = False) -> dict[str, Any]:
    """Copy geometry fields, rejecting bad supplied values even in drafts.

    Missing values are allowed only while editing. This never fabricates a door
    type, equal double leaves, a zero offset or a robot diameter.
    """
    if not isinstance(binding, Mapping):
        raise DoorSweepError("invalid_door_geometry")
    result = {key: binding[key] for key in DOOR_GEOMETRY_FIELDS if key in binding}
    if 'geometry_schema' in result and (type(result['geometry_schema']) is not int
                                         or result['geometry_schema'] != 2):
        raise DoorSweepError('geometry_calibration_update_required', 'geometry_schema')
    for key, choices in (("door_type", DOOR_TYPES), ("door_hinge_side", DOOR_HINGE_SIDES),
                         ("door_sweep_side", DOOR_SWEEP_SIDES)):
        if key in result and result[key] not in choices:
            raise DoorSweepError("invalid_door_geometry", key)
    for key, (minimum, maximum) in DOOR_NUMERIC_RANGES.items():
        if key not in result:
            continue
        value = result[key]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not minimum <= value <= maximum or not math.isfinite(value)):
            raise DoorSweepError("invalid_door_geometry", key)
        if key == "door_heading_deg":
            valid = value < maximum
        elif key in ("door_lateral_offset_mm", "parked_body_to_door_gap_mm"):
            valid = True
        else:
            valid = value > 0
        if not valid:
            raise DoorSweepError("invalid_door_geometry", key)
    if not complete:
        return result
    door_type = result.get("door_type", "unconfigured")
    if door_type == "unconfigured":
        raise DoorSweepError("geometry_unconfirmed", "door_type")
    reference_fields = ('parked_body_to_door_gap_mm',) if result.get('geometry_schema') == 2 else (
        'door_heading_deg', 'dock_to_door_mm', 'door_lateral_offset_mm')
    required = reference_fields + (
        "door_width_mm", "door_sweep_side", "robot_diameter_mm", "safety_margin_mm",
    ) + {
        "swing_single": ("door_leaf_width_mm", "door_hinge_side"),
        "swing_double": ("door_left_leaf_width_mm", "door_right_leaf_width_mm"),
        "lift_up": ("door_panel_height_mm",),
    }[door_type]
    for key in required:
        if key not in result:
            raise DoorSweepError("geometry_unconfirmed", key)
    return result


def validate_door_placement(placement: Any) -> dict[str, Any]:
    """Placement is reviewed separately from immutable physical measurements."""
    if not isinstance(placement, Mapping) or placement.get('alignment_confirmed') is not True:
        raise DoorSweepError('alignment_confirmation_required')
    heading = placement.get('heading_deg')
    lateral = placement.get('lateral_offset_mm')
    if (type(heading) not in (int, float) or not 0 <= heading < 360
            or not math.isfinite(heading)):
        raise DoorSweepError('invalid_door_geometry', 'heading_deg')
    if (type(lateral) not in (int, float) or not -65535 <= lateral <= 65535
            or not math.isfinite(lateral)):
        raise DoorSweepError('invalid_door_geometry', 'lateral_offset_mm')
    return {'heading_deg': float(heading), 'lateral_offset_mm': float(lateral),
            'alignment_confirmed': True}


def _number(binding: Mapping[str, Any], key: str, minimum: float, maximum: float) -> float:
    if key not in binding:
        raise GarageConfigError("missing_safety_configuration", key)
    value = binding[key]
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not minimum <= value <= maximum
        or not math.isfinite(value)
    ):
        raise GarageConfigError("invalid_numeric_value", key)
    return value


def _endpoint_wait(binding: Mapping[str, Any], direction: str) -> float:
    source = binding.get(f"{direction}_source")
    if source not in EVIDENCE_SOURCES:
        raise GarageConfigError("invalid_evidence_source", f"{direction}_source")
    wait = 0.0
    if source in ("contact", "position"):
        key = "contact_settle_seconds" if source == "contact" else "position_settle_seconds"
        wait += _number(binding, key, *NUMERIC_RANGES[key])
    if source == "timed" or (source == "position" and binding.get("position_kind") == "estimated"):
        for key in (f"{direction}_travel_seconds", "travel_margin_seconds"):
            wait += _number(binding, key, *NUMERIC_RANGES[key])
    return wait


def longest_endpoint_wait(binding: Mapping[str, Any]) -> float:
    """Strictly require both selected-source waits for validation and error hints."""
    return max(_endpoint_wait(binding, "open"), _endpoint_wait(binding, "close"))


def _entity(value: Any, domains: tuple[str, ...], field: str) -> None:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", value)
        or value.split(".", 1)[0] not in domains
    ):
        raise GarageConfigError("invalid_entity_reference", field)


def _validate_supplied_fields(binding: Mapping[str, Any]) -> None:
    """Validate supplied values independently of whether a draft is complete."""
    validate_door_parameters(binding)
    for key in ("enabled", "allow_estimated", "handover_confirmed", "controlled_exit_enabled"):
        if key in binding and not isinstance(binding[key], bool):
            raise GarageConfigError("invalid_boolean_value", key)
    for key, (minimum, maximum) in {**NUMERIC_RANGES, "open_position": (0, 100), "close_position": (0, 100)}.items():
        if key in binding:
            _number(binding, key, minimum, maximum)
    if "open_position" in binding and "close_position" in binding and binding["close_position"] >= binding["open_position"]:
        raise GarageConfigError("invalid_position_thresholds", "open_position")
    for key, domains in (
        ("cover_entity_id", ("cover",)),
        ("close_permission_entity", ("input_boolean", "binary_sensor")),
        ("open_contact", ("binary_sensor",)),
        ("close_contact", ("binary_sensor",)),
    ):
        if binding.get(key) not in (None, ""):
            _entity(binding[key], domains, key)
    for key, choices, reason in (
        ("task_door_mode", ("hold_open", "after_exit"), "invalid_task_door_mode"),
        ("open_source", EVIDENCE_SOURCES, "invalid_evidence_source"),
        ("close_source", EVIDENCE_SOURCES, "invalid_evidence_source"),
        ("open_contact_state", ("on", "off"), "invalid_contact_configuration"),
        ("close_contact_state", ("on", "off"), "invalid_contact_configuration"),
        ("position_kind", ("measured", "estimated"), "invalid_position_configuration"),
    ):
        value = binding.get(key)
        if value not in (None, "") and value not in choices:
            raise GarageConfigError(reason, key)
    if binding.get("open_contact") and binding.get("open_contact") == binding.get("close_contact"):
        raise GarageConfigError("duplicate_endpoint", "close_contact")


def requires_exit_reconfirmation(binding: Mapping[str, Any]) -> bool:
    """Even a disabled draft must not silently discard an old movement lock."""
    return (binding.get("exit_clearance_mode", "legacy") != "legacy"
            or binding.get("exit_verification_pending", False) is not False)


def without_retired_exit_fields(binding: Mapping[str, Any]) -> dict[str, Any]:
    """Clean a copy only. Loading a historical entry never rewrites it."""
    return {k: v for k, v in binding.items() if k not in (
        "exit_clearance_mode", "exit_verification_pending", "exit_auto_close", "exit_review_generation"
    )}


def validate_binding(binding: Mapping[str, Any], *, supported: bool = True) -> dict[str, Any]:
    """Validate enabled settings without coercion or optimistic safety defaults.

    Incomplete disabled drafts can be stored. Validation concerns configuration,
    so an offline source can be saved but cannot create runtime permission.
    """
    if not isinstance(binding, Mapping):
        raise GarageConfigError("invalid_binding")
    if requires_exit_reconfirmation(binding):
        raise GarageConfigError("exit_mode_reconfirmation_required")
    result = without_retired_exit_fields(binding)
    result.setdefault("enabled", False)
    _validate_supplied_fields(result)
    if not result["enabled"]:
        return result
    if not supported:
        raise GarageConfigError("unsupported_robot")
    result.setdefault("task_door_mode", "hold_open")
    if result["task_door_mode"] not in ("hold_open", "after_exit"):
        raise GarageConfigError("invalid_task_door_mode", "task_door_mode")
    if "cover_entity_id" not in result:
        raise GarageConfigError("missing_safety_configuration", "cover_entity_id")
    _entity(result["cover_entity_id"], ("cover",), "cover_entity_id")
    for direction in ("open", "close"):
        source_key = f"{direction}_source"
        if source_key not in result:
            raise GarageConfigError("missing_safety_configuration", source_key)
        if result[source_key] not in EVIDENCE_SOURCES:
            raise GarageConfigError("invalid_evidence_source", source_key)
        if result[source_key] == "contact":
            contact_key = f"{direction}_contact"
            if not result.get(contact_key) or result.get(f"{direction}_contact_state") not in ("on", "off"):
                raise GarageConfigError("invalid_contact_configuration", contact_key)
            _entity(result[contact_key], ("binary_sensor",), contact_key)
    uses_position = "position" in (result["open_source"], result["close_source"])
    if uses_position:
        if result.get("position_kind") not in ("measured", "estimated"):
            raise GarageConfigError("invalid_position_configuration", "position_kind")
        close = _number(result, "close_position", 0, 100)
        open_ = _number(result, "open_position", 0, 100)
        if close >= open_:
            raise GarageConfigError("invalid_position_thresholds", "open_position")
    uses_estimate = "timed" in (result["open_source"], result["close_source"]) or (
        uses_position and result["position_kind"] == "estimated"
    )
    if uses_estimate and not result.get("allow_estimated", False):
        raise GarageConfigError("estimated_risk_not_accepted", "allow_estimated")
    for key in required_timing_fields(result):
        _number(result, key, *NUMERIC_RANGES[key])
    longest_wait = longest_endpoint_wait(result)
    if result["operation_timeout_seconds"] <= longest_wait:
        raise GarageConfigError("operation_timeout_too_short", "operation_timeout_seconds")
    permission = result.get("close_permission_entity")
    if permission is not None and permission != "":
        _entity(permission, ("input_boolean", "binary_sensor"), "close_permission_entity")
    if not result.get("handover_confirmed", False):
        raise GarageConfigError("handover_required", "handover_confirmed")
    if result.get("controlled_exit_enabled"):
        direction = result.get("controlled_exit_direction", "auto")
        if direction not in EXIT_DIRECTIONS:
            raise GarageConfigError(
                "invalid_controlled_exit_direction", "controlled_exit_direction")
        if "controlled_exit_distance_mm" not in result:
            raise GarageConfigError(
                "missing_controlled_exit_target", "controlled_exit_distance_mm")
        _number(result, "controlled_exit_distance_mm",
                *NUMERIC_RANGES["controlled_exit_distance_mm"])
        if "controlled_exit_timeout_seconds" not in result:
            raise GarageConfigError("missing_controlled_exit_target",
                                    "controlled_exit_timeout_seconds")
        _number(result, "controlled_exit_timeout_seconds",
                *NUMERIC_RANGES["controlled_exit_timeout_seconds"])
    return result


def resolve_binding(options: Mapping[str, Any], duid: str) -> dict[str, Any] | None:
    """Return an explicitly enabled valid binding; never migrate the old guard."""
    bindings = options.get(CONF_GARAGE_BINDINGS, {})
    if not isinstance(bindings, Mapping):
        raise GarageConfigError("invalid_binding")
    binding = bindings.get(duid)
    if binding is None:
        return None
    validated = validate_binding(binding)
    if not validated["enabled"]:
        return None
    version = options.get(CONF_GARAGE_CONTROL_VERSION)
    if type(version) is not int or version != GARAGE_CONTROL_VERSION:
        raise GarageConfigError("unsupported_configuration_version")
    return validated


def validate_binding_ownership(
    binding: Mapping[str, Any],
    *,
    duid: str,
    entry_id: str,
    entries: Iterable[tuple[str, Mapping[str, Any], Iterable[str]]],
) -> None:
    """Reject a cover already claimed by an enabled binding in another entry.

    The flat global guard used to be a second owner to check against. It is gone,
    so ownership is now decided purely between native bindings.
    """
    if binding.get("enabled") is not True:
        return
    cover = binding.get("cover_entity_id")
    for other_entry_id, options, _v1_duids in entries:
        others = options.get(CONF_GARAGE_BINDINGS, {})
        if not isinstance(others, Mapping):
            raise GarageConfigError("invalid_binding")
        for other_duid, other in others.items():
            if other_entry_id == entry_id and other_duid == duid:
                continue
            if (isinstance(other, Mapping) and other.get("enabled") is True
                    and other.get("cover_entity_id") == cover):
                raise GarageConfigError("duplicate_binding", "cover_entity_id")
