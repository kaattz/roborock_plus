"""Safe-zone storage for Roborock Plus."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .safe_zone import SafeZone

STORAGE_KEY = f"{DOMAIN}_safe_zone"
STORAGE_VERSION = 1
DISPATCH_SAFE_ZONE_UPDATED = f"{DOMAIN}_safe_zone_updated"


@dataclass(frozen=True)
class StoredSafeZone:
    """Persisted safe-zone record."""

    duid: str
    zone: SafeZone
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        """Convert the record to a serializable mapping."""
        return {
            "duid": self.duid,
            "zone": self.zone.as_dict(),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StoredSafeZone":
        """Restore a record from storage."""
        return cls(
            duid=str(data["duid"]),
            zone=SafeZone.from_dict(data["zone"]),
            updated_at=str(data["updated_at"]),
        )


class SafeZoneStore:
    """Safe-zone persistence wrapper."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the store."""
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._zones: dict[str, StoredSafeZone] = {}
        self._loaded = False
        self._lock = asyncio.Lock()
        self._versions: dict[str, int] = {}

    async def async_load(self) -> None:
        """Load storage once."""
        async with self._lock:
            await self._load_locked()

    async def _load_locked(self) -> None:
        if self._loaded:
            return
        raw = await self._store.async_load() or {}
        self._zones = {
            duid: StoredSafeZone.from_dict(record) for duid, record in raw.items()
        }
        self._loaded = True

    async def async_get(self, duid: str) -> StoredSafeZone | None:
        """Get a safe zone by device id."""
        await self.async_load()
        return self._zones.get(duid)

    @callback
    def get_loaded(self, duid: str) -> StoredSafeZone | None:
        """Get a safe zone without triggering I/O."""
        return self._zones.get(duid)

    def version(self, duid: str) -> int:
        """An editor lease and its version live only in this HA process."""
        return self._versions.get(duid, 0)

    async def async_write(self, duid: str, zone: SafeZone | None, *, validate: Callable[[], None] | None) -> None:
        """Finish the disk transaction under its lock even if the caller disconnects."""
        task = asyncio.create_task(self._write(duid, zone, validate))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.shield(task)
            raise

    async def _write(self, duid: str, zone: SafeZone | None, validate: Callable[[], None] | None) -> None:
        async with self._lock:
            await self._load_locked()
            if validate is not None:
                validate()
            updated = self._zones.copy()
            if zone is None:
                updated.pop(duid, None)
            else:
                updated[duid] = StoredSafeZone(duid, zone, dt_util.utcnow().isoformat())
            # Validation under this lock is the commit decision. A later floor
            # change is a separate event; no unapproved draft is ever written.
            await self._store.async_save({key: item.as_dict() for key, item in updated.items()})
            self._zones = updated
            self._versions[duid] = self.version(duid) + 1
            async_dispatcher_send(self.hass, f"{DISPATCH_SAFE_ZONE_UPDATED}_{duid}")


@callback
def get_safe_zone_store(hass: HomeAssistant) -> SafeZoneStore:
    """Return the singleton safe-zone store."""
    store = hass.data.get(STORAGE_KEY)
    if store is None:
        store = hass.data[STORAGE_KEY] = SafeZoneStore(hass)
    return store
