"""Device-scoped V1 map reads and the position view, independent of the PNG cache."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Any


@dataclass(frozen=True, slots=True)
class PositionContent:
    """Pair only the coordinates and bytes returned by the same actual request."""

    raw_api_response: bytes | None
    map_data: Any
    sdk_raw_at_read: bytes | None


def position_content(coordinator: Any) -> Any:
    """Never let a late image change the source of a position observation."""
    trait = coordinator.properties_api.map_content
    view = getattr(coordinator, "_position_view", None)
    if not isinstance(view, PositionContent):
        return trait
    if trait.raw_api_response != view.sdk_raw_at_read:
        # An unrelated SDK read replaced the source. Do not combine its raw
        # response with the fast sample's clock, even if the floor still matches.
        return PositionContent(None, None, None)
    return view


def map_reserved(coordinator: Any) -> bool:
    """Defer nonessential full reads while a safety observation owns the map."""
    return (getattr(coordinator, "_independent_map_reads", 0) != 0
            or getattr(coordinator, "position_poll_owns_map", False) is True)


@asynccontextmanager
async def map_slot(coordinator: Any, *, independent: bool = False) -> AsyncIterator[None]:
    """Serialize map access per device without borrowing a previous request.

    A post-pause read keeps its own timeout and takes a new sample after the
    previous operation finishes. Nested calls in the owning task share its slot.
    """
    task = asyncio.current_task()
    if getattr(coordinator, "_map_reader", None) is task:
        yield
        return
    lock = getattr(coordinator, "_map_read_lock", None)
    if lock is None:
        coordinator._map_read_lock = lock = asyncio.Lock()
    if independent:
        coordinator._independent_map_reads = getattr(coordinator, "_independent_map_reads", 0) + 1
    try:
        async with lock:
            coordinator._map_reader = task
            try:
                yield
            finally:
                coordinator._map_reader = None
    finally:
        if independent:
            coordinator._independent_map_reads -= 1


@asynccontextmanager
async def service_map_slot(coordinator: Any) -> AsyncIterator[bool]:
    """Allow an optional read only if the door still has no claim on the map."""
    if map_reserved(coordinator):
        yield False
        return
    async with map_slot(coordinator):
        yield not map_reserved(coordinator)


def frame_id(raw):
    """V1 index and sequence in the header do not make a second observation."""
    if not isinstance(raw, bytes) or len(raw) < 20:
        from .garage_types import GarageControlError

        raise GarageControlError('position_unverifiable')
    return sha256(memoryview(raw)[int.from_bytes(raw[2:4], 'little'):]).hexdigest()
