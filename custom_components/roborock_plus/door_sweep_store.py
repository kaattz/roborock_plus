"""Persist manual physical door-sweep confirmations using HA atomic storage."""
from __future__ import annotations

import asyncio
import copy
import math
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from homeassistant.core import CoreState
from homeassistant.helpers.storage import Store as HAStore
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

from .door_sweep_context import PASSAGE_REFERENCE_VERSION

STORAGE_KEY = 'roborock_plus_door_sweep_confirmation'
FIXED_REVIEW_KEY = 'roborock_plus_fixed_window_review'
STORAGE_VERSION = 1
PAYLOAD_FORMAT = 2


class Store(HAStore):
    """Atomic HA Store that surfaces write errors instead of deferring silently."""

    def __init__(self, hass: Any, version: int, key: str) -> None:
        super().__init__(hass, version, key, atomic_writes=True)

    async def async_save(self, data: Any) -> None:
        if self.hass.state is CoreState.stopping or self._read_only:
            raise OSError('confirmation storage cannot commit while stopping or read-only')
        await super().async_save(data)

    async def _async_write_data(self, data: dict) -> None:
        try:
            await super()._async_write_data(data)
        except (WriteError, SerializationError) as err:
            raise OSError('confirmation storage write failed') from err


class FixedReviewStore:
    """Draft-only data in a separate file; never consulted by the motion controller."""

    def __init__(self, hass: Any) -> None:
        self._store = Store(hass, STORAGE_VERSION, FIXED_REVIEW_KEY)
        self._lock = hass.data.setdefault(FIXED_REVIEW_KEY, asyncio.Lock())

    async def _read(self) -> dict:
        stored = await self._store.async_load()
        if stored is None:
            return {}
        if not isinstance(stored, dict) or not all(isinstance(v, dict) for v in stored.values()):
            raise ValueError('fixed_review_store_invalid')
        return stored

    async def async_get(self, duid: str) -> dict | None:
        async with self._lock:
            return copy.deepcopy((await self._read()).get(duid))

    async def async_save(self, duid: str, review: dict, *, validate: Callable[[], None]) -> None:
        async with self._lock:
            records = await self._read()
            validate()
            await self._store.async_save({**records, duid: copy.deepcopy(review)})


class DoorSweepStore:
    def __init__(self, hass: Any) -> None:
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._records: dict[str, dict] = {}
        self._extra: dict[str, Any] = {}
        self._loaded = False
        self._unreviewed: set[str] = set()
        self._lock = asyncio.Lock()

    async def _load(self) -> None:
        if self._loaded:
            return
        raw = await self._store.async_load()
        if raw is not None and not isinstance(raw, dict):
            raise ValueError('invalid_geometry_confirmation_store')
        raw = raw or {}
        if 'format' in raw:
            if (type(raw['format']) is not int or raw['format'] != PAYLOAD_FORMAT
                    or not isinstance(raw.get('committed'), dict)):
                raise ValueError('invalid_geometry_confirmation_store')
            self._records = copy.deepcopy(raw['committed'])
            # Keep older stores' auxiliary sections opaque and out of motion decisions.
            self._extra = {k: v for k, v in raw.items() if k not in ('format', 'committed')}
        else:
            # Pre-format-2 flat records require a fresh confirmation.
            self._unreviewed = set(raw)
            self._records = {}
        self._loaded = True

    async def async_load(self) -> None:
        async with self._lock:
            await self._load()

    def get_loaded(self, duid: str) -> dict | None:
        record = self._records.get(duid)
        if record is not None and not isinstance(record, dict):
            raise ValueError('invalid_geometry_confirmation_store')
        return copy.deepcopy(record)

    def for_motion(self, duid: str) -> dict | None:
        """Only a successfully loaded store can establish absence of a record."""
        if not self._loaded:
            raise ValueError('geometry_store_unloaded')
        if duid in self._unreviewed or (duid in self._records and self._records[duid] is None):
            raise ValueError('geometry_unconfirmed')
        return self.get_loaded(duid)

    async def async_upgrade_v2(self, duid: str, context: Callable[[], dict]) -> None:
        """Serialize with editor saves and only publish a successfully committed upgrade."""
        from .door_sweep_context import upgrade_v2_confirmation

        async with self._lock:
            await self._load()
            old = self.get_loaded(duid)
            if not old or old.get('passage_reference_version') != 2:
                return
            upgraded = upgrade_v2_confirmation(confirmation=old, duid=duid, **context())
            await self._commit(duid, upgraded)

    async def _commit(self, duid: str, record: dict) -> None:
        """Called under the store lock. A failed write leaves the last good record active."""
        records = {**self._records, duid: record}
        await self._store.async_save({**self._extra, 'format': PAYLOAD_FORMAT, 'committed': records})
        self._records = records
        self._unreviewed.discard(duid)

    async def async_confirm(
        self,
        duid: str,
        revision: str,
        parked_position: dict,
        *,
        validate: Callable[[], Any] | None = None,
        geometry_schema: int = 2,
        placement: dict | None = None,
        map_reference: dict | None = None,
        passage_reference_version: int = PASSAGE_REFERENCE_VERSION,
        reviewed_dock: dict | None = None,
        return_wall_reference: dict | None = None,
        # Optional legacy kwargs accepted for caller compatibility; not required for v3.
        source_revision: str | None = None,
        image_snapshot_id: str | None = None,
        coordinate_revision: str | None = None,
    ) -> None:
        from .door_sweep_context import validate_reviewed_map_reference

        async with self._lock:
            await self._load()
            if type(geometry_schema) is not int or geometry_schema != 2:
                raise ValueError('geometry_calibration_update_required')
            if type(passage_reference_version) is not int or passage_reference_version not in (2, PASSAGE_REFERENCE_VERSION):
                raise ValueError('door_reference_review_required')
            if (not isinstance(map_reference, dict)
                    or not isinstance(reviewed_dock, dict) or set(reviewed_dock) != {'x', 'y'}
                    or not all(type(n) in (int, float) and math.isfinite(n) for n in reviewed_dock.values())):
                raise ValueError('map_reference_invalid')
            validate_reviewed_map_reference(map_reference, map_reference.get('map_flag'))
            if return_wall_reference is not None and (
                    type(return_wall_reference) is not dict
                    or type(return_wall_reference.get('format')) is not int
                    or return_wall_reference.get('format') != 2
                    or return_wall_reference.get('revision') != revision
                    or return_wall_reference.get('map_reference') != map_reference
                    or return_wall_reference.get('reviewed_dock') != reviewed_dock):
                raise ValueError('map_reference_invalid')
            if validate is not None:
                validate()
            record: dict[str, Any] = {
                'revision': revision,
                'parked_position': dict(parked_position),
                'confirmed_at': datetime.now(timezone.utc).isoformat(),
                'geometry_schema': 2,
                'passage_reference_version': passage_reference_version,
                'placement': copy.deepcopy(placement),
                'map_reference': copy.deepcopy(map_reference),
                'reviewed_dock': copy.deepcopy(reviewed_dock),
            }
            if return_wall_reference is not None:
                record['return_wall_reference'] = copy.deepcopy(return_wall_reference)
            if passage_reference_version == 2:
                if source_revision is not None:
                    record['source_revision'] = source_revision
                if image_snapshot_id is not None:
                    record['image_snapshot_id'] = image_snapshot_id
                if coordinate_revision is not None:
                    record['coordinate_revision'] = coordinate_revision
            await self._commit(duid, record)


def get_door_sweep_store(hass: Any) -> DoorSweepStore:
    store = hass.data.get(STORAGE_KEY)
    if store is None:
        store = hass.data[STORAGE_KEY] = DoorSweepStore(hass)
    return store
