"""Helpers for V1 status-only polling."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

CONF_V1_LOCAL_STATUS_POLL_INTERVAL = "v1_local_status_poll_interval"
DEFAULT_V1_LOCAL_STATUS_POLL_INTERVAL = 5
MIN_V1_LOCAL_STATUS_POLL_INTERVAL = 1
MAX_V1_LOCAL_STATUS_POLL_INTERVAL = 60


async def _refresh_garage_status(status: Any, *, short_exit: bool = False) -> None:
    """Validate raw status before the SDK can coerce a bad map field to floor 0."""
    from roborock import RoborockStateCode
    from roborock.devices.traits.v1.common import merge_trait_values
    from roborock.exceptions import RoborockException

    response = await status.rpc_channel.send_command(status.command)
    record = response[0] if isinstance(response, list) and len(response) == 1 else response
    if not isinstance(record, dict) or type(record.get("state")) is not int:
        raise RoborockException("GET_STATUS did not return an explicit state and map")
    map_status = record.get("map_status", record.get("mapStatus"))
    missing = short_exit and map_status is None
    if (("map_status" in record and "mapStatus" in record)
            or (not missing and (type(map_status) is not int or map_status < 0))):
        raise RoborockException("GET_STATUS did not return one valid map status")
    decoded = status.converter.convert(record)
    if decoded.state in (None, RoborockStateCode.unknown) or (decoded.current_map is None and not short_exit):
        raise RoborockException("GET_STATUS returned an unknown state or map")
    if (decoded.state in (RoborockStateCode.charging, RoborockStateCode.charging_complete)
            and (decoded.in_cleaning is None or decoded.in_returning is None)):
        raise RoborockException("GET_STATUS did not report task flags for a docked robot")
    merge_trait_values(status, decoded)


async def async_read_status(
    coordinator: Any, status: Any, *, now: Callable[[], datetime] = lambda: datetime.now(UTC),
    for_garage: bool = False,
    already_sampled: Callable[[], bool] | None = None,
) -> datetime | None:
    """Read status, reconciling a query overtaken by this return's first pause."""
    from roborock.exceptions import RoborockException

    lock = getattr(coordinator, '_v1_status_read_lock', None)
    if lock is None:
        coordinator._v1_status_read_lock = lock = asyncio.Lock()
    async with lock:
        # A scheduled poll can arrive while a dock check owns this lock.
        # Only a routine poll may consume that result. Never retime its sample.
        if not for_garage and already_sampled is not None and already_sampled():
            return None
        runtime = getattr(coordinator, 'garage_runtime', None)
        controller = getattr(runtime, 'controller', None)
        for _ in range(2):
            pause = getattr(controller, 'return_pause_observation', None)
            floor = getattr(status, 'current_map', None)
            started = now()
            if for_garage:
                await _refresh_garage_status(status)
            elif getattr(runtime, 'observing_short_exit', False) is True:
                await _refresh_garage_status(status, short_exit=True)
            else:
                await status.refresh()
            # A response spanning the first paused observation cannot establish
            # motion or stillness after it. A floor change still revokes at once.
            if (controller is None or pause == controller.return_pause_observation
                    or controller.phase != 'pausing_return'
                    or floor is None or floor != status.current_map):
                return started
        raise RoborockException('Status reads repeatedly overlapped a new return pause')


def get_v1_local_status_poll_interval(options: Mapping[str, Any]) -> timedelta:
    """Return the configured local status-only poll interval."""
    raw_interval = options.get(
        CONF_V1_LOCAL_STATUS_POLL_INTERVAL,
        DEFAULT_V1_LOCAL_STATUS_POLL_INTERVAL,
    )
    if not isinstance(raw_interval, int):
        raise ValueError("V1 local status poll interval must be an integer")
    if not (
        MIN_V1_LOCAL_STATUS_POLL_INTERVAL
        <= raw_interval
        <= MAX_V1_LOCAL_STATUS_POLL_INTERVAL
    ):
        raise ValueError(
            "V1 local status poll interval must be between "
            f"{MIN_V1_LOCAL_STATUS_POLL_INTERVAL} and "
            f"{MAX_V1_LOCAL_STATUS_POLL_INTERVAL} seconds"
        )
    return timedelta(seconds=raw_interval)


def should_refresh_full_v1_data(
    *,
    now: datetime,
    last_full_update: datetime | None,
    full_update_interval: timedelta,
) -> bool:
    """Return whether the slower full V1 refresh should run now."""
    return last_full_update is None or now - last_full_update >= full_update_interval
