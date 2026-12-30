"""Door motion geometry, in millimetres, with no HA or device dependencies.

The collision calculation is analytic. Preview polygons circumscribe each convex
component using supporting half-planes, so rendering never trims a dangerous
corner or arc. The map adapter must supply the verified coordinate handedness.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import cached_property, lru_cache
import math
from typing import Any

from .garage_config import (  # re-export the shared configuration contract
    DOOR_GEOMETRY_FIELDS,
    DOOR_HINGE_SIDES,
    DOOR_NUMERIC_RANGES,
    DOOR_SWEEP_SIDES,
    DOOR_TYPES,
    DoorSweepError,
    validate_door_parameters,
)

EPSILON_MM = 1e-6
PREVIEW_SIDES = 128


def _finite(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DoorSweepError("invalid_door_geometry", field)
    try:
        number = float(value)
    except OverflowError as err:
        raise DoorSweepError("invalid_door_geometry", field) from err
    if not math.isfinite(number):
        raise DoorSweepError("invalid_door_geometry", field)
    return number


@dataclass(frozen=True)
class _Rectangle:
    min_u: float
    max_u: float
    min_v: float
    max_v: float

    def distance(self, u: float, v: float) -> float:
        return math.hypot(max(self.min_u - u, 0, u - self.max_u),
                          max(self.min_v - v, 0, v - self.max_v))

    def support(self, u: float, v: float) -> float:
        return max(self.min_u * u, self.max_u * u) + max(self.min_v * v, self.max_v * v)

    @property
    def extent(self) -> float:
        return math.hypot(max(abs(self.min_u), abs(self.max_u)), max(abs(self.min_v), abs(self.max_v)))


@dataclass(frozen=True)
class _QuarterDisc:
    hinge_u: float
    towards_u: int
    towards_v: int
    length: float

    def distance(self, u: float, v: float) -> float:
        x = (u - self.hinge_u) * self.towards_u
        y = v * self.towards_v
        # Project onto the positive quadrant, then onto its radius-limited disc.
        # This also handles points behind either straight edge and the hinge.
        px, py = max(x, 0), max(y, 0)
        size = math.hypot(px, py)
        if size > self.length:
            px, py = px * self.length / size, py * self.length / size
        return math.hypot(x - px, y - py)

    def support(self, u: float, v: float) -> float:
        return self.hinge_u * u + self.length * math.hypot(
            max(u * self.towards_u, 0), max(v * self.towards_v, 0))

    @property
    def extent(self) -> float:
        return abs(self.hinge_u) + self.length


@dataclass(frozen=True)
class Sweep:
    """A union of convex door footprints, expanded by the robot's radius."""

    _parameters: dict[str, Any]
    _center: tuple[float, float]
    _forward: tuple[float, float]
    _right: tuple[float, float]
    _parts: tuple[_Rectangle | _QuarterDisc, ...]
    radius_mm: float
    parked_position: tuple[float, float] | None = None

    def _world(self, u: float, v: float) -> dict[str, float]:
        return {"x": self._center[0] + u * self._right[0] + v * self._forward[0],
                "y": self._center[1] + u * self._right[1] + v * self._forward[1]}

    @cached_property
    def outside_clearance_mm(self) -> float:
        """Forward extent from the door plane, including body radius and safety margin."""
        return max(part.support(0, 1) for part in self._parts) + self.radius_mm

    @property
    def forward(self) -> tuple[float, float]:
        """Reviewed unit vector pointing from the cabinet into the room."""
        return self._forward

    def local_mm(self, x: float, y: float) -> tuple[float, float]:
        """Signed lateral and outward coordinates relative to the door centre."""
        dx = _finite(x, "position_x") - self._center[0]
        dy = _finite(y, "position_y") - self._center[1]
        u = dx * self._right[0] + dy * self._right[1]
        v = dx * self._forward[0] + dy * self._forward[1]
        return u, v

    def distance_mm(self, x: float, y: float) -> float:
        """Shortest distance in mm from (x, y) to the unexpanded door footprint."""
        u, v = self.local_mm(x, y)
        return min(part.distance(u, v) for part in self._parts)

    def past_exit(self, x: float, y: float) -> bool:
        """A point behind or beside the door can miss the sweep without exiting."""
        return self.local_mm(x, y)[1] > self.outside_clearance_mm + EPSILON_MM

    def hits(self, x: float, y: float, *, uncertainty_mm: float = 0) -> bool:
        """True for overlap or contact; invalid positions never become safe."""
        u, v = self.local_mm(x, y)
        extra = _finite(uncertainty_mm, "uncertainty_mm")
        if extra < 0:
            raise DoorSweepError("invalid_door_geometry", "uncertainty_mm")
        return min(part.distance(u, v) for part in self._parts) <= self.radius_mm + extra + EPSILON_MM

    def fits_inside(self, zone: Any) -> bool:
        """Require the full expanded shape to fit the original axis-aligned zone."""
        try:
            bounds = {key: _finite(zone[key] if isinstance(zone, Mapping) else getattr(zone, key), key)
                      for key in ("min_x", "max_x", "min_y", "max_y")}
        except (DoorSweepError, KeyError, AttributeError):
            return False
        if bounds['min_x'] >= bounds['max_x'] or bounds['min_y'] >= bounds['max_y']:
            return False
        for nx, ny, bound in ((1, 0, bounds['max_x']), (-1, 0, -bounds['min_x']),
                              (0, 1, bounds['max_y']), (0, -1, -bounds['min_y'])):
            u = nx * self._right[0] + ny * self._right[1]
            v = nx * self._forward[0] + ny * self._forward[1]
            extent = nx * self._center[0] + ny * self._center[1] + max(
                part.support(u, v) for part in self._parts) + self.radius_mm + EPSILON_MM
            if extent > bound:
                return False
        return True

    def _polygon(self, part: _Rectangle | _QuarterDisc, padding: float) -> list[dict[str, float]]:
        """Intersect adjacent support lines; the polygon encloses the true curve."""
        normals = [(math.cos(i * math.tau / PREVIEW_SIDES), math.sin(i * math.tau / PREVIEW_SIDES))
                   for i in range(PREVIEW_SIDES)]
        supports = [part.support(*n) + padding + EPSILON_MM for n in normals]
        vertices = []
        for i, (ax, ay) in enumerate(normals):
            j = (i + 1) % PREVIEW_SIDES
            bx, by = normals[j]
            determinant = ax * by - ay * bx
            u = (supports[i] * by - ay * supports[j]) / determinant
            v = (ax * supports[j] - supports[i] * bx) / determinant
            vertices.append(self._world(u, v))
        return vertices

    @property
    def parameters(self) -> dict[str, Any]:
        """Return the validated dimensions without building preview polygons."""
        return dict(self._parameters)

    def as_dict(self) -> dict[str, Any]:
        """Return independent JSON data; clients only transform/draw these points."""
        half_width = self._parameters['door_width_mm'] / 2
        # A bound on the support-line approximation, relative to each component's
        # circumscribed radius; translation of the map does not affect this error.
        error = (max(part.extent for part in self._parts) + self.radius_mm) * (
            1 / math.cos(math.pi / PREVIEW_SIDES) - 1) + 2 * EPSILON_MM
        return {
            "available": True,
            "parameters": self.parameters,
            "radius_mm": self.radius_mm,
            "drawing_error_mm": error,
            "center": self._world(0, 0),
            "door_line": [self._world(-half_width, 0), self._world(half_width, 0)],
            "direction_line": [self._world(0, 0), self._world(0, 300)],
            "footprint_polygons": [self._polygon(part, 0) for part in self._parts],
            "danger_polygons": [self._polygon(part, self.radius_mm) for part in self._parts],
        }


def build_door_sweep(binding: Mapping[str, Any], dock: tuple[float, float], *, y_down: bool) -> Sweep:
    """Build a calibrated geometric model; this grants no motion permission."""
    parameters = validate_door_parameters(binding, complete=True)
    if type(y_down) is not bool:
        raise DoorSweepError("invalid_door_geometry", "map_handedness")
    if not isinstance(dock, (tuple, list)) or len(dock) != 2:
        raise DoorSweepError("invalid_door_geometry", "dock_position")
    dock_x, dock_y = _finite(dock[0], "dock_x"), _finite(dock[1], "dock_y")
    theta = math.radians(parameters['door_heading_deg'])
    e = (math.cos(theta), math.sin(theta))
    r = (-e[1], e[0]) if y_down else (e[1], -e[0])
    d, lateral = parameters['dock_to_door_mm'], parameters['door_lateral_offset_mm']
    center = (dock_x + d * e[0] + lateral * r[0], dock_y + d * e[1] + lateral * r[1])
    half = parameters['door_width_mm'] / 2
    sides = {'outside': (1,), 'inside': (-1,), 'both': (1, -1)}[parameters['door_sweep_side']]
    parts = []
    for side in sides:
        match parameters['door_type']:
            case 'lift_up':
                depth = side * parameters['door_panel_height_mm']
                parts.append(_Rectangle(-half, half, min(0, depth), max(0, depth)))
            case 'swing_single':
                inward = 1 if parameters['door_hinge_side'] == 'left' else -1
                parts.append(_QuarterDisc(-half * inward, inward, side, parameters['door_leaf_width_mm']))
            case 'swing_double':
                parts.extend((_QuarterDisc(-half, 1, side, parameters['door_left_leaf_width_mm']),
                              _QuarterDisc(half, -1, side, parameters['door_right_leaf_width_mm'])))
    return Sweep(parameters, center, e, r, tuple(parts),
                 parameters['robot_diameter_mm'] / 2 + parameters['safety_margin_mm'])


def build_parked_door_sweep(binding: Mapping[str, Any], parked_position: Any,
                           placement: Any, *, y_down: bool = False) -> Sweep:
    """Place the door from the reviewed parked center plus the measured gap.

    Actual body radius positions the door. Safety margin only expands its sweep;
    increasing margin must never move the physical door plane.
    """
    from .garage_config import validate_door_placement

    if type(binding.get('geometry_schema')) is not int or binding.get('geometry_schema') != 2:
        raise DoorSweepError('geometry_calibration_update_required')
    parameters = validate_door_parameters(binding, complete=True)
    reviewed = validate_door_placement(placement)
    if isinstance(parked_position, Mapping):
        anchor = (parked_position.get('x'), parked_position.get('y'))
    elif isinstance(parked_position, (tuple, list)) and len(parked_position) == 2:
        anchor = tuple(parked_position)
    else:
        raise DoorSweepError('invalid_parked_position')
    anchor = tuple(_finite(value, 'parked_position') for value in anchor)
    if type(y_down) is not bool:
        raise DoorSweepError("invalid_door_geometry", "map_handedness")
    physical = tuple((key, value) for key, value in parameters.items()
                     if key not in ('door_heading_deg', 'door_lateral_offset_mm', 'dock_to_door_mm'))
    return _parked_sweep(physical, anchor, reviewed['heading_deg'], reviewed['lateral_offset_mm'], y_down)


@lru_cache(maxsize=32)
def _parked_sweep(physical: tuple, anchor: tuple[float, float], heading: float,
                  lateral: float, y_down: bool) -> Sweep:
    """Share only validated static geometry. Map checks and permissions stay live."""
    parameters = dict(physical)
    # Reuse only the analytic door shapes and native coordinate basis. These
    # derived legacy-shaped inputs never become persisted user measurements.
    geometry = {key: value for key, value in parameters.items()
                if key not in ('geometry_schema', 'parked_body_to_door_gap_mm')}
    geometry.update(
        door_heading_deg=heading,
        door_lateral_offset_mm=lateral,
        dock_to_door_mm=parameters['parked_body_to_door_gap_mm'] + parameters['robot_diameter_mm'] / 2,
    )
    sweep = build_door_sweep(geometry, anchor, y_down=y_down)
    return replace(sweep, _parameters=parameters, parked_position=anchor)


def project_exit(sweep: Sweep, buffer_mm: float) -> tuple[tuple[int, int], float]:
    """Project a waypoint from the parked centre. This grants no motion permission."""
    p = sweep.parked_position
    if p is None:
        raise ValueError("exit_anchor_mismatch")
    if type(buffer_mm) not in (int, float) or not math.isfinite(buffer_mm) or buffer_mm < 0:
        raise ValueError("exit_buffer_invalid")
    travel = -sweep.local_mm(*p)[1] + sweep.outside_clearance_mm + buffer_mm
    nx, ny = sweep.forward
    target = round(p[0] + travel * nx), round(p[1] + travel * ny)
    return target, travel
