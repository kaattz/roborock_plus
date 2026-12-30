"""Read-only evidence for a bound V1 found cleaning outside a managed sequence."""

from __future__ import annotations

import asyncio
import math

from .door_sweep_context import build_confirmed_passage_sweep, saved_map_added_at
from .garage_close import CloseReference
from .garage_door import ACTIVE_CLEANING_STATES, GarageControlError


def relative_clearance(frame, confirmation, sweep, generation):
    """Use the reviewed charger origin, preserving the offset to the parked body."""
    marker = (frame.charger_x, frame.charger_y)
    if not all(type(v) in (int, float) and math.isfinite(v) for v in marker):
        raise GarageControlError('position_unverifiable')
    dock = confirmation['reviewed_dock']
    relative = (frame.x - frame.charger_x + dock['x'], frame.y - frame.charger_y + dock['y'])
    raw = (frame.x, frame.y)
    # Marker-only motion must never turn a near robot into a clear one.
    clear = sweep.past_exit(*relative) and sweep.past_exit(*raw)
    distance = min(sweep.distance_mm(*relative), sweep.distance_mm(*raw))
    reference = CloseReference(confirmation['revision'], generation, marker)
    return clear, max(0, distance - sweep.radius_mm), reference


def outside(runtime, robot) -> bool | None:
    """True only beyond both v3 edges. Unknown evidence grants no exemption."""
    from .door_sweep_store import get_door_sweep_store

    if (robot.state not in ACTIVE_CLEANING_STATES or robot.in_returning != 0
            or robot.position_sample is None or not runtime._uses_parked_center):
        return None
    try:
        frame = runtime._cabinet_frame(robot)
        runtime._passage_bindings()
        confirmation = get_door_sweep_store(runtime.hass).for_motion(frame.duid)
        if not confirmation or confirmation.get("passage_reference_version") != 3:
            return None
        generation = runtime._return_map_generation(
            confirmation, getattr(runtime.coordinator, "_position_saved_at", None))
        # On restart the SDK can skip home discovery while cleaning. V3
        # signs the device, floor and physical binding without an image ID.
        sweep = build_confirmed_passage_sweep(
            binding=runtime.binding, confirmation=confirmation, duid=frame.duid, map_flag=frame.map_flag,
        )
        return relative_clearance(frame, confirmation, sweep, generation)[0]
    except (GarageControlError, AttributeError, KeyError, ValueError, TypeError, OverflowError):
        return None


async def async_read_once(runtime) -> bool | None:
    """Join one fast poll within the caller's deadline. Never retry or delay a pause."""
    c = runtime.coordinator
    api = c.properties_api
    if (runtime._closed or c.garage_runtime is not runtime or c.is_official_cloud
            or not c.position_poll_owns_map):
        return None
    epoch = c._position_epoch
    floor = api.status.current_map
    if type(floor) is not int:
        return None
    if c.garage_position_sample is None:
        c._schedule_map_position_update(api.status)
        task = c._map_position_task
        if task is None:
            return None
        await asyncio.shield(task)
    if (runtime._closed or c.garage_runtime is not runtime or c._position_epoch != epoch
            or c.garage_position_sample is None):
        return None
    if saved_map_added_at(api, floor) is None:
        # GET_MULTI_MAPS_LIST only. No floor selection or full map discovery.
        await api.maps.refresh()
    if runtime._closed or c.garage_runtime is not runtime or c._position_epoch != epoch:
        return None
    if c._position_saved_at is None:
        c._position_saved_at = saved_map_added_at(api, floor)
    return outside(runtime, runtime.robot_observation())
