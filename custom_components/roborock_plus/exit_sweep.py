"""Offline straight-exit comparisons. These results never authorize motion.

Distances are millimetres. A candidate remains useful for a historical comparison
even if the physical corridor or positional error bounds are still unknown.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from .door_sweep import EPSILON_MM, Sweep
from .door_sweep_map_reference import (
    _CELL_MM,
    _MAX_IMAGE_SIDE,
    _coordinate,
    _read_frame,
)

Point = tuple[float, float]
Verdict = Literal["pass", "would_block", "unknown"]


@dataclass(frozen=True)
class ExitBounds:
    """Independent upper bounds, each position error already including sensor lag."""

    dock_mm: float
    travel_mm: float
    stopped_mm: float
    shortfall_mm: float


@dataclass(frozen=True)
class ExitCorridor:
    """Field-reviewed intersection of free lateral intervals along the entire run.

    Signed u limits are relative to the door centre, accounting for frame,
    sidewalls and fully open leaves. Reach is the farthest usable centre along
    the line from P. The stop interval bounds the actual centre, not the body.
    """

    revision: str
    left_mm: float
    right_mm: float
    reach_mm: float
    max_deviation_mm: float
    stop_left_mm: float
    stop_right_mm: float


@dataclass(frozen=True)
class Coverage:
    floor: int
    wall: int
    unknown: int
    outside: int

    @property
    def clear(self) -> bool:
        return self.floor > 0 and self.wall == self.unknown == self.outside == 0


@dataclass(frozen=True)
class RouteCells:
    start: Point
    end: Point
    radius_mm: float
    path: Coverage
    target: Coverage


@dataclass(frozen=True)
class ExitPlan:
    sweep: Sweep
    candidate: tuple[int, int]
    travel_mm: float
    outside_clearance_mm: float
    buffer_mm: float
    rounding_loss_mm: float
    required_buffer_mm: float | None
    bounds: ExitBounds | None
    corridor: ExitCorridor | None
    verdict: Verdict
    reason: str | None


@dataclass(frozen=True)
class ExitResult:
    verdict: Verdict
    reason: str | None
    u_mm: float | None = None
    v_mm: float | None = None


def _point(value) -> Point:
    if isinstance(value, Mapping):
        value = value.get("x"), value.get("y")
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError("exit_position_invalid")
    return _coordinate(value[0]), _coordinate(value[1])


def _valid(*values: float) -> bool:
    return all(type(n) in (int, float) and -math.inf < n < math.inf for n in values)


def _touches_cell(start: Point, end: Point, x: int, y: int, radius: float) -> bool:
    """Exact capsule vs closed grid square, including edge and corner contact."""
    x0, y0 = start
    x1, y1 = end
    dx, dy = x1 - x0, y1 - y0
    right, top = x + _CELL_MM, y + _CELL_MM
    # Test segment intersection along the square axes and the segment normal.
    if (min(x0, x1) <= right and max(x0, x1) >= x
            and min(y0, y1) <= top and max(y0, y1) >= y
            and abs((x + _CELL_MM / 2 - x0) * dy - (y + _CELL_MM / 2 - y0) * dx)
            <= _CELL_MM / 2 * (abs(dx) + abs(dy))):
        return True
    # Otherwise the closest pair includes a segment endpoint or a square corner.
    for px, py in (start, end):
        if math.hypot(max(x - px, 0, px - right), max(y - py, 0, py - top)) <= radius:
            return True
    length_sq = dx * dx + dy * dy
    if length_sq:
        for cx in (x - x0, right - x0):
            for cy in (y - y0, top - y0):
                t = (cx * dx + cy * dy) / length_sq
                if 0 < t < 1 and math.hypot(cx - t * dx, cy - t * dy) <= radius:
                    return True
    return False


def map_route(raw: bytes, start: Point, target: Point, *, radius_mm: float) -> RouteCells:
    """Count native cells under the full path and the final footprint separately."""
    start, target = _point(start), _point(target)
    if not _valid(radius_mm) or radius_mm <= 0:
        raise ValueError("exit_radius_invalid")
    image, _ = _read_frame(raw)
    radius = radius_mm + EPSILON_MM
    axes = []
    for a, b in zip(start, target, strict=True):
        low = math.floor((min(a, b) - radius) / _CELL_MM)
        high = math.floor((max(a, b) + radius) / _CELL_MM)
        if high - low > _MAX_IMAGE_SIDE:
            raise ValueError("exit_route_out_of_bounds")
        axes.append(range(low, high + 1))
    path = [0] * 4
    stop = [0] * 4
    for y in axes[1]:
        for x in axes[0]:
            if not _touches_cell(start, target, x * _CELL_MM, y * _CELL_MM, radius):
                continue
            i, j = x - image.left, y - image.bottom
            kind = 3
            if 0 <= i < image.width and 0 <= j < image.height:
                pixel = image.pixels[j * image.width + i]
                # A scan-only pixel (0x07) has no assigned room or floor.
                kind = 0 if pixel & 7 == 7 and pixel != 7 else 1 if pixel & 7 == 1 else 2
            path[kind] += 1
            if _touches_cell(target, target, x * _CELL_MM, y * _CELL_MM, radius):
                stop[kind] += 1
    return RouteCells(start, target, radius_mm, Coverage(*path), Coverage(*stop))


def _inside(low: float, first: float, last: float, high: float, padding: float) -> bool:
    return (low + padding + EPSILON_MM < min(first, last)
            and max(first, last) < high - padding - EPSILON_MM)


def project_exit(sweep: Sweep, buffer_mm: float) -> tuple[tuple[int, int], float]:
    """Project a waypoint from the parked centre. This grants no motion permission."""
    p = sweep.parked_position
    if p is None:
        raise ValueError("exit_anchor_mismatch")
    if not _valid(buffer_mm) or buffer_mm < 0:
        raise ValueError("exit_buffer_invalid")
    travel = -sweep.local_mm(*p)[1] + sweep.outside_clearance_mm + buffer_mm
    nx, ny = sweep.forward
    target = round(p[0] + travel * nx), round(p[1] + travel * ny)
    return target, travel


def plan_exit(
    sweep: Sweep, parked_position: Point | Mapping, *, buffer_mm: float,
    bounds: ExitBounds | None = None, corridor: ExitCorridor | None = None,
    revision: str | None = None, route: RouteCells | None = None,
) -> ExitPlan:
    """Project from P, never from the hinge or the charger. No implicit error budget."""
    p = _point(parked_position)
    if sweep.parked_position != p:
        raise ValueError("exit_anchor_mismatch")
    target, travel = project_exit(sweep, buffer_mm)
    u0, v0 = sweep.local_mm(*p)
    clearance = sweep.outside_clearance_mm
    u, v = sweep.local_mm(*target)
    loss = max(0.0, clearance + buffer_mm - v)
    required = None

    def result(verdict: Verdict, reason: str | None) -> ExitPlan:
        return ExitPlan(sweep, target, travel, clearance, buffer_mm, loss, required,
                        bounds, corridor, verdict, reason)

    if (bounds is None or not _valid(bounds.dock_mm, bounds.travel_mm, bounds.stopped_mm,
                                     bounds.shortfall_mm)
            or min(bounds.dock_mm, bounds.travel_mm, bounds.stopped_mm) <= 0 or bounds.shortfall_mm < 0):
        return result("unknown", "exit_bounds_unverified")
    required = bounds.stopped_mm + bounds.shortfall_mm + loss
    if buffer_mm <= required + EPSILON_MM:
        return result("would_block", "exit_buffer_insufficient")
    if sweep.hits(*p, uncertainty_mm=bounds.dock_mm):
        return result("would_block", "dock_inside_sweep")
    c = corridor
    if (c is None or not isinstance(revision, str) or not revision or c.revision != revision
            or not _valid(c.left_mm, c.right_mm, c.stop_left_mm, c.stop_right_mm,
                          c.reach_mm, c.max_deviation_mm)
            or c.max_deviation_mm < 0 or c.reach_mm <= 0
            or not c.left_mm <= c.stop_left_mm < c.stop_right_mm <= c.right_mm):
        return result("unknown", "exit_corridor_unverified")
    # A straight segment's centre spans exactly the interval between its endpoints.
    # Use the narrowest reviewed limits and the worst phase over that whole interval.
    worst = max(bounds.dock_mm, bounds.travel_mm, bounds.stopped_mm)
    radius = sweep.radius_mm + worst + c.max_deviation_mm
    if not _inside(c.left_mm, u0, u, c.right_mm, radius):
        return result("would_block", "exit_corridor_too_narrow")
    if v - v0 + bounds.stopped_mm + EPSILON_MM >= c.reach_mm:
        return result("would_block", "exit_target_out_of_range")
    if not _inside(c.stop_left_mm, u0, u, c.stop_right_mm, bounds.stopped_mm + c.max_deviation_mm):
        return result("would_block", "exit_stop_outside_corridor")
    if (route is None or route.start != p or route.end != target
            or not _valid(route.radius_mm) or route.radius_mm < radius
            or not route.target.clear or not route.path.clear):
        # A closed-door echo, a wall or an unclassified cell needs investigation.
        return result("unknown", "exit_route_unverified")
    return result("pass", None)


def assess_arrival(plan: ExitPlan, position: Point | Mapping | None) -> ExitResult:
    """Compare a verified stopped centre. Task, map and sample timing are separate gates."""
    try:
        point = _point(position)
    except ValueError:
        return ExitResult("unknown", "position_unverifiable")
    sweep = plan.sweep
    u, v = sweep.local_mm(*point)
    if plan.verdict != "pass":
        return ExitResult(plan.verdict, plan.reason, u, v)
    uncertainty = plan.bounds.stopped_mm
    radius = sweep.radius_mm + uncertainty
    c = plan.corridor
    if v <= radius + EPSILON_MM:
        return ExitResult("would_block", "exit_not_outside", u, v)
    if sweep.hits(*point, uncertainty_mm=uncertainty):
        return ExitResult("would_block", "robot_in_door_sweep", u, v)
    if (not _inside(c.left_mm, u, u, c.right_mm, radius)
            or not _inside(c.stop_left_mm, u, u, c.stop_right_mm, uncertainty)):
        return ExitResult("would_block", "exit_stop_outside_corridor", u, v)
    if v - sweep.local_mm(*sweep.parked_position)[1] + uncertainty + EPSILON_MM >= c.reach_mm:
        return ExitResult("would_block", "exit_target_out_of_range", u, v)
    return ExitResult("pass", None, u, v)
