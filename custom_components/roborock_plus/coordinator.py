"""Roborock Coordinator."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from time import perf_counter
from typing import Any, Literal, TypeVar

from propcache.api import cached_property
from roborock import B01Props, RoborockStateCode
from roborock.data import HomeDataScene
from roborock.devices.device import RoborockDevice
from roborock.devices.traits.common import TraitUpdateListener
from roborock.devices.traits.a01 import DyadApi, ZeoApi
from roborock.devices.traits.b01 import Q7PropertiesApi, Q10PropertiesApi
from roborock.devices.traits.v1 import PropertiesApi
from roborock.devices.traits.v1.map_content import MapContent
from roborock.exceptions import RoborockDeviceBusy, RoborockException
from roborock.roborock_typing import RoborockCommand
from roborock.roborock_message import (
    RoborockB01Props,
    RoborockDataProtocol,
    RoborockDyadDataProtocol,
    RoborockZeoProtocol,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util, slugify

from .const import (
    A01_UPDATE_INTERVAL,
    CONF_BASE_URL,
    DOMAIN,
    IMAGE_CACHE_INTERVAL,
    Q10_UPDATE_INTERVAL,
    V1_CLOUD_IN_CLEANING_INTERVAL,
    V1_CLOUD_NOT_CLEANING_INTERVAL,
    V1_LOCAL_NOT_CLEANING_INTERVAL,
)
from .garage_close import POLL_SECONDS
from .map_pipeline_stats import MapPipelineStats
from .models import DeviceState, get_device_info
from .server_url import is_official_cloud_url
from .v1_diagnostics import install_v1_raw_message_diagnostics
from .v1_map_access import PositionContent, map_reserved, map_slot, position_content
from .v1_map_coordinates import parse_map_coordinates
from .v1_map_position import (
    DockPositionConflict,
    GaragePositionSample,
    assess_garage_frame,
    get_map_position_max_age,
    is_v1_map_position_fresh,
    resolve_map_position_intervals,
    should_refresh_v1_map_position,
)
from .v1_position_trust import ResolvedPosition, resolve_position_trust
from .v1_status_polling import (
    async_read_status,
    get_v1_local_status_poll_interval,
    should_refresh_full_v1_data,
)
from .v1_stuck_detection import (
    EVENT_VACUUM_STUCK,
    StuckTracker,
    build_stuck_event_data,
    resolve_stuck_options,
    should_assess_movement,
)
from .v1_task_state import is_v1_task_active

MAP_RENDER_INTERVAL = 5.0
SLOW_MAP_RPC_MS = 800

# Roborock devices have a known issue where they go offline for a short period
# around 3AM local time for ~1 minute and reset both the local connection
# and MQTT connection. To avoid log spam, we will avoid reporting failures refreshing
# data until this duration has passed.
MIN_UNAVAILABLE_DURATION = timedelta(minutes=2)

_LOGGER = logging.getLogger(__name__)


def live_position_signal(duid: str) -> str:
    """Notify only entities that depend on this robot's position."""
    return f"{DOMAIN}_live_position_{duid}"


def live_map_signal(duid: str) -> str:
    """Notify image entities belonging to this V1 device."""
    return f"{DOMAIN}_live_map_{duid}"


class V1DisplayStatus(TraitUpdateListener):
    """Last queried activity, independent of map refresh and the mutable SDK trait."""

    def __init__(self) -> None:
        super().__init__(_LOGGER)
        self.state: RoborockStateCode | None = None
        self._request_started_at: datetime | None = None

    def publish(self, started_at: datetime, state: RoborockStateCode | None) -> None:
        if self._request_started_at is not None and started_at <= self._request_started_at:
            return
        self._request_started_at = started_at
        if self.state != state:
            self.state = state
            self._notify_update()


@dataclass(frozen=True, slots=True)
class LiveMapFrame:
    """One floor's rendered PNG and the parsed/raw content that produced it."""

    map_flag: int
    content: MapContent
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class _LiveMapRead:
    map_flag: int
    discovery_epoch: int
    sequence: int


@dataclass(slots=True)
class _MapSelection:
    target: int | None
    finished: datetime | None = None


@dataclass
class RoborockCoordinators:
    """Roborock coordinators type."""

    v1: list[RoborockDataUpdateCoordinator]
    a01: list[RoborockDataUpdateCoordinatorA01]
    b01_q7: list[RoborockB01Q7UpdateCoordinator]
    b01_q10: list[RoborockB01Q10UpdateCoordinator]
    options_reload_pending: bool = False

    def values(
        self,
    ) -> list[
        RoborockDataUpdateCoordinator
        | RoborockDataUpdateCoordinatorA01
        | RoborockB01Q7UpdateCoordinator
        | RoborockB01Q10UpdateCoordinator
    ]:
        """Return all coordinators."""
        return self.v1 + self.a01 + self.b01_q7 + self.b01_q10


type RoborockConfigEntry = ConfigEntry[RoborockCoordinators]


class RoborockDataUpdateCoordinator(DataUpdateCoordinator[DeviceState | None]):
    """Class to manage fetching data from the API."""

    config_entry: RoborockConfigEntry
    live_map_frame: LiveMapFrame | None = None
    _live_read_sequence = 0
    _live_published_sequence = 0
    _live_read_floor: int | None = None
    _discovery_epoch = 0
    _active_discoveries = 0
    _map_selection: _MapSelection | None = None
    _position_epoch = 0
    _position_context: tuple | None = None
    _position_sample: GaragePositionSample | None = None
    _position_saved_at: int | None = None
    _position_raw: bytes | None = None
    _position_view: PositionContent | None = None
    _previous_poll_raw: bytes | None = None
    _render_timer: asyncio.TimerHandle | None = None
    _render_started: float | None = None
    _last_slow_rpc_warning: float | None = None
    _pending_render: tuple[_LiveMapRead, bytes, datetime] | None = None
    _render_task: asyncio.Task[None] | None = None
    _position_requested_at: datetime | None = None
    _position_result = "none"
    _position_stream_since: datetime | None = None
    _close_map_timer: asyncio.TimerHandle | None = None
    _dock_top_up: dict[str, Any] | None = None
    _dock_reference: tuple[GaragePositionSample, bytes] | None = None
    _dock_conflict: tuple[DockPositionConflict, bytes] | None = None
    _exit_map_due = False

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RoborockConfigEntry,
        device: RoborockDevice,
        properties_api: PropertiesApi,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            # Assume we can use the local api.
            update_interval=get_v1_local_status_poll_interval(config_entry.options),
        )
        self._device = device
        self.properties_api = properties_api
        self._local_status_poll_interval = get_v1_local_status_poll_interval(
            config_entry.options
        )
        self.device_info = get_device_info(device)
        if mac := properties_api.network_info.mac:
            connections = {(dr.CONNECTION_NETWORK_MAC, dr.format_mac(mac))}
            if isinstance(self.device_info, dict):
                self.device_info["connections"] = connections
            else:
                self.device_info.connections = connections
        self.last_update_state: str | None = None
        # Keep track of last attempt to refresh maps/rooms to know when to try again.
        self._last_home_update_attempt: datetime
        self.last_home_update: datetime | None = None
        # Tracks when the vacuum map position was last sampled, so safe-zone
        # entities can reject a position that is too old to act on.
        self._last_map_position_attempt: datetime | None = None
        self.last_map_position_update: datetime | None = None
        self._map_position_task: asyncio.Task[None] | None = None
        # Reports a robot that should be moving but is not, which is how a
        # robot pressed against the cabinet door shows up.
        self._stuck_options = resolve_stuck_options(config_entry.options)
        self._stuck_tracker = StuckTracker(
            window=self._stuck_options.window,
            radius=self._stuck_options.radius,
        )
        self._stuck_event_sent = False
        # Tracks the last successful update to control when we report failure
        # to the base class. This is reset on successful data update.
        self._last_update_success_time: datetime | None = None
        self._last_full_update_success_time: datetime | None = None
        # Snapshot the actual status RPC, before slower trait/map work. The
        # library's status object is mutable, so garage safety reads scalars.
        self.garage_status_sample: dict[str, Any] | None = None
        self._has_connected_locally: bool = False
        self.last_resume_command: str | None = None
        self._remove_v1_diagnostics_ready_callback = None
        self._setup_v1_raw_message_diagnostics()
        self._setup_v1_status_observer()

    def _setup_v1_status_observer(self) -> None:
        """Observe explicit state DPS, including a repeat matching the SDK cache."""
        def on_dps(values: dict) -> None:
            if RoborockDataProtocol.STATE in values:
                raw = values[RoborockDataProtocol.STATE]
                state = RoborockStateCode(raw).name if type(raw) is int else 'unknown'
                self.observe_live_status(state, from_push=True)

        unsubscribe = self.properties_api._add_dps_listener(on_dps)
        self.config_entry.async_on_unload(unsubscribe)

    def observe_live_status(self, state: str | None = None, *, from_push: bool = False) -> None:
        """Revoke old safety contexts on pushes and direct status refreshes."""
        status = self.properties_api.status
        if state is None:
            state = str(getattr(status.state, 'name', status.state))
        map_flag = getattr(status, 'current_map', None)
        context = (state, map_flag, getattr(status, "in_cleaning", None),
                   getattr(status, "in_returning", None))
        previous = getattr(self, "_position_context", None)
        if context != previous:
            charging = ("charging", "charging_complete")
            if (previous is None or previous[0] not in charging or state not in charging
                    or previous[1:] != context[1:]):
                self._dock_reference = None
                self._dock_conflict = None
            self._position_context = context
            self._position_epoch = getattr(self, "_position_epoch", 0) + 1
            if getattr(self, "_position_sample", None) is not None:
                self._log_close_map_loss("context_changed")
            self._position_sample = self._position_raw = None
        if (runtime := getattr(self, 'garage_runtime', None)) is not None:
            runtime.observe_live_status(state, map_flag, from_push=from_push)
        if (candidates := getattr(self, 'door_sweep_candidates', None)) is not None:
            candidates.observe_status(state, map_flag)
        if map_flag != getattr(self, '_live_read_floor', map_flag):
            self._change_live_map_floor(map_flag)

    def _setup_v1_raw_message_diagnostics(self) -> None:
        """Install raw V1 message logging when the device channel is ready."""
        install_v1_raw_message_diagnostics(self._device)
        add_ready_callback = getattr(self._device, "add_ready_callback", None)
        if callable(add_ready_callback):
            self._remove_v1_diagnostics_ready_callback = add_ready_callback(
                install_v1_raw_message_diagnostics
            )

    @cached_property
    def is_official_cloud(self) -> bool:
        """Return whether this entry talks to Roborock's own servers.

        Map content is fetched over MQTT with no local fallback (the trait is
        marked `map_rpc_channel` upstream), so every map read counts against
        whichever server is configured. Only a base URL we can prove is
        self-hosted is allowed to poll aggressively.
        """
        return is_official_cloud_url(self.config_entry.data.get(CONF_BASE_URL))

    @cached_property
    def dock_device_info(self) -> DeviceInfo:
        """Gets the device info for the dock.

        This must happen after the coordinator does the first update.
        Which will be the case when this is called.
        """
        dock_type = self.properties_api.status.dock_type
        return DeviceInfo(
            name=f"{self._device.device_info.name} Dock",
            identifiers={(DOMAIN, f"{self.duid}_dock")},
            manufacturer="Roborock",
            model=f"{self._device.product.model} Dock",
            model_id=str(dock_type.value) if dock_type is not None else "Unknown",
            sw_version=self._device.device_info.fv,
        )

    async def _async_setup(self) -> None:
        """Set up the coordinator."""
        await self._verify_api()
        try:
            await async_read_status(self, self.properties_api.status)
        except RoborockException as err:
            _LOGGER.debug("Failed to update data during setup: %s", err)
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_data_fail",
            ) from err

        self._last_home_update_attempt = dt_util.utcnow()

        # This populates a cache of maps/rooms so we have the information
        # even for maps that are inactive but is a no-op if we already have
        # the information. This will cycle through all the available maps and
        # requires the device to be idle. If the device is busy cleaning, then
        # we'll retry later in `update_map` and in the mean time we won't have
        # all map/room information.
        try:
            await self._discover_home()
        except RoborockDeviceBusy:
            _LOGGER.info("Home discovery skipped while device is busy/cleaning")
        except RoborockException as err:
            _LOGGER.debug("Failed to get maps: %s", err)
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="map_failure",
                translation_placeholders={"error": str(err)},
            ) from err
        else:
            # Force a map refresh on first setup
            self.last_home_update = dt_util.utcnow() - IMAGE_CACHE_INTERVAL

    async def _discover_home(self) -> None:
        # Discovery can temporarily load other floors without the status trait
        # observing them. Invalidate display reads spanning that interval.
        self._discovery_epoch += 1
        self._dock_reference = None
        self._dock_conflict = None
        self._log_close_map_loss("discovery")
        self._position_sample = self._position_raw = None
        self.last_map_position_update = None
        self._active_discoveries += 1
        try:
            async with map_slot(self):
                await self.properties_api.home.discover_home()
        finally:
            self._active_discoveries -= 1

    async def update_map(self) -> None:
        """Update the currently selected map."""
        if self._home_map_lock.locked() or map_reserved(self):
            return
        async with self._home_map_lock, map_slot(self):
            if self._map_selection is not None or map_reserved(self):
                return
            try:
                await self._discover_home()
                await self._refresh_home_frame()
            except RoborockException as ex:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="map_failure",
                ) from ex
            self.last_home_update = dt_util.utcnow()
            self._last_map_position_attempt = dt_util.utcnow()

    @cached_property
    def _home_map_lock(self) -> asyncio.Lock:
        """Keep an SDK home-cache write from spanning a user floor change."""
        return asyncio.Lock()

    @asynccontextmanager
    async def selecting_map(self, map_flag: int) -> AsyncIterator[None]:
        """Suppress display reads until the map-load command's floor is known."""
        async with self._home_map_lock:
            self._map_selection = selection = _MapSelection(map_flag)
            if (runtime := getattr(self, 'garage_runtime', None)) is not None:
                runtime.observe_map_selection()
            self._change_live_map_floor(None)
            try:
                yield
            except (Exception, asyncio.CancelledError):
                # A failed response may have followed a successful device command.
                # The next independently requested status determines the active floor.
                selection.target = None
                raise
            finally:
                selection.finished = dt_util.utcnow()
            # set_current_map includes its own status refresh. An outstanding
            # older coordinator query could still overwrite that status.
            status_lock = getattr(self, '_v1_status_read_lock', None)
            if (self.properties_api.status.current_map == map_flag
                    and not (status_lock and status_lock.locked())):
                self._map_selection = None
                await self._refresh_home_frame()

    def _confirm_display_floor(self, requested: datetime) -> None:
        selection = self._map_selection
        floor = self.properties_api.status.current_map
        if (selection is not None and selection.finished is not None
                and requested >= selection.finished and floor is not None
                and selection.target in (None, floor)):
            self._map_selection = None

    async def _refresh_home_frame(self) -> None:
        """Publish only the new snapshot stored by this home refresh."""
        home = self.properties_api.home
        async with map_slot(self):
            read = self._begin_live_map_read()
            previous = (home.home_map_content or {}).get(read.map_flag) if read else None
            await home.refresh()
            if read is None:
                return
            content = (home.home_map_content or {}).get(read.map_flag)
            if content is None or content is previous:
                return
            # The SDK may return without a new map, or finish after a floor
            # change. A cached image cannot renew a previous position's clock.
            completed = dt_util.utcnow()
            trait = self.properties_api.map_content
            if (self._current_map_read(read) and content.raw_api_response
                    and content.raw_api_response == trait.raw_api_response
                    and content.map_data is not None and content.map_data is trait.map_data):
                self._position_view = None
                self.last_map_position_update = completed
            self._publish_live_map(read, content, completed)

    def _change_live_map_floor(self, map_flag: int | None) -> None:
        """Retire even in-flight display reads, including on a switch back."""
        self._dock_reference = None
        self._dock_conflict = None
        self._log_close_map_loss("floor_changed")
        self._position_sample = self._position_raw = None
        if self._live_read_floor is not None or self._map_selection is not None:
            self._position_view = PositionContent(None, None, None)
        self._discard_pending_render()
        self._render_started = None
        self.last_map_position_update = None
        self._live_read_floor = map_flag
        self._live_published_sequence = self._live_read_sequence
        if self.live_map_frame is not None:
            self.live_map_frame = None
            async_dispatcher_send(self.hass, live_map_signal(self.duid))

    def _begin_live_map_read(self) -> _LiveMapRead | None:
        if self._map_selection is not None:
            return None
        map_flag = getattr(self.properties_api.status, 'current_map', None)
        if self._live_read_floor != map_flag:
            self._change_live_map_floor(map_flag)
        if map_flag is None or self._active_discoveries:
            return None
        self._live_read_sequence += 1
        return _LiveMapRead(map_flag, self._discovery_epoch, self._live_read_sequence)

    def _current_map_read(self, read: _LiveMapRead) -> bool:
        return (read.sequence == self._live_read_sequence
                and read.sequence > self._live_published_sequence
                and read.discovery_epoch == self._discovery_epoch
                and read.map_flag == self.properties_api.status.current_map)

    def _publish_live_map(
        self, read: _LiveMapRead | None, content: MapContent, completed: datetime,
    ) -> None:
        if (read is None or self.properties_api.status.current_map != read.map_flag
                or self._discovery_epoch != read.discovery_epoch
                or read.sequence <= self._live_published_sequence):
            return
        if not content.image_content or not content.raw_api_response or content.map_data is None:
            return
        self._live_published_sequence = read.sequence
        previous = self.live_map_frame
        if (previous is not None and previous.map_flag == read.map_flag
                and previous.content.raw_api_response == content.raw_api_response):
            return
        # MapContentTrait is mutable, but each parse replaces its fields.
        # Keep the three matching values together after the next SDK refresh.
        snapshot = MapContent(image_content=content.image_content, map_data=content.map_data,
                              raw_api_response=content.raw_api_response)
        self.live_map_frame = LiveMapFrame(read.map_flag, snapshot, completed)
        async_dispatcher_send(self.hass, live_map_signal(self.duid))

    @property
    def position_poll_owns_map(self) -> bool:
        """Use one sampler for a self-hosted V1 cleaning or cabinet close."""
        garage = getattr(getattr(self, "garage_runtime", None), "controller", None)
        # The first refresh precedes GarageRuntime publication. A bound robot
        # already cleaning needs the same fast sample for its startup guard.
        if getattr(self, "config_entry", None) is None or self.is_official_cloud:
            return False
        from .garage_door import ACTIVE_CLEANING_STATES

        state = self.properties_api.status.state
        name = getattr(state, "name", state)
        if name in ACTIVE_CLEANING_STATES:
            from .garage_runtime import configured

            if getattr(garage, "task_in_progress", False) is True or configured(self):
                return True
        if garage is None:
            return False
        return (self._passage_map_pending()
                or (name not in ("charging", "charging_complete") and self._needs_close_map_timer(garage)))

    def _passage_map_pending(self) -> bool:
        """Leave the slot free for the fresh, independently timed post-pause read."""
        runtime = getattr(self, "garage_runtime", None)
        garage = getattr(runtime, "controller", None)
        if garage is None:
            return False
        if getattr(runtime, "manual_return_pending", False) is True:
            return True
        if (getattr(garage, "task_in_progress", False) is not True
                or getattr(garage, "held_at_door", False) is True
                or getattr(garage, "return_dispatch", None) is not None):
            return False
        from .garage_door import RETURNING_STATES

        state = self.properties_api.status.state
        name = getattr(state, "name", state)
        return (name in RETURNING_STATES or
                (name == "paused" and getattr(garage, "return_in_progress", False) is True))

    def _render_frozen(self) -> bool:
        """Freeze only while collecting actual clearance or moving the door."""
        garage = getattr(getattr(self, "garage_runtime", None), "controller", None)
        return (getattr(garage, "closing", False) is True
                or getattr(garage, "collecting_close_position", False) is True
                or (self._observing_departure()
                    and getattr(garage, "departure_settling", False) is True))

    @cached_property
    def _map_stats(self) -> MapPipelineStats:
        return MapPipelineStats()

    @property
    def map_pipeline_stats(self) -> dict[str, Any]:
        return self._map_stats.snapshot()

    def _discard_pending_render(self) -> None:
        if self._render_timer is not None:
            self._render_timer.cancel()
            self._render_timer = None
        self._pending_render = None

    def _queue_map_render(self, read: _LiveMapRead, raw: bytes, completed: datetime) -> None:
        """Coalesce display frames only. Never occupy the map RPC slot."""
        if self._render_frozen() or getattr(self, "_shutdown_requested", False):
            self._discard_pending_render()
            return
        current = self.live_map_frame
        if (current is not None and current.map_flag == read.map_flag
                and current.content.raw_api_response == raw):
            self._discard_pending_render()
            self._live_published_sequence = read.sequence
            return
        self._pending_render = read, raw, completed
        if self._render_timer is None and (self._render_task is None or self._render_task.done()):
            self._start_pending_render()

    def _start_pending_render(self) -> None:
        self._render_timer = None
        if self._render_frozen() or getattr(self, "_shutdown_requested", False):
            self._pending_render = None
            return
        if self._pending_render is not None:
            self._render_task = self.config_entry.async_create_background_task(
                self.hass, self._render_maps(), name=f"{DOMAIN}_map_image_{self.duid_slug}",
                eager_start=False,  # Finish position observers and timing before rendering.
            )

    async def _render_maps(self) -> None:
        """Wait outside the sampler. Always take the newest frame after a delay."""
        converter = self.properties_api.map_content.converter
        while self._pending_render is not None:
            read, raw, completed = self._pending_render
            if (self._render_frozen() or self._discovery_epoch != read.discovery_epoch
                    or read.sequence <= self._live_published_sequence
                    or getattr(self, "_shutdown_requested", False)):
                self._pending_render = None
                return
            start = perf_counter()
            if self._render_started is not None:
                delay = self._render_started + MAP_RENDER_INTERVAL - start
                if delay > 0:
                    self._render_timer = asyncio.get_running_loop().call_later(delay, self._start_pending_render)
                    return
            self._pending_render = None
            self._render_started = start
            try:
                content = await converter.async_parse_map_content(raw)
                if content.raw_api_response != raw:
                    raise ValueError("rendered map does not match input")
            except (RoborockException, ValueError, TypeError, OSError, LookupError, OverflowError) as err:
                _LOGGER.warning("V1 map display render failed (%s)", type(err).__name__)
                continue
            finally:
                elapsed = (perf_counter() - start) * 1000
                self._map_stats.rendered(read.sequence, elapsed)
                _LOGGER.debug("V1 map render request=%s render_ms=%.1f", read.sequence, elapsed)
            if not self._render_frozen() and not getattr(self, "_shutdown_requested", False):
                self._publish_live_map(read, content, completed)

    async def _verify_api(self) -> None:
        """Verify that the api is reachable."""
        if self._device.is_connected:
            self._has_connected_locally |= self._device.is_local_connected
            if self._has_connected_locally:
                async_delete_issue(
                    self.hass, DOMAIN, f"cloud_api_used_{self.duid_slug}"
                )
            else:
                self.update_interval = V1_CLOUD_NOT_CLEANING_INTERVAL
                async_create_issue(
                    self.hass,
                    DOMAIN,
                    f"cloud_api_used_{self.duid_slug}",
                    is_fixable=False,
                    severity=IssueSeverity.WARNING,
                    translation_key="cloud_api_used",
                    translation_placeholders={"device_name": self._device.name},
                    learn_more_url="https://www.home-assistant.io/integrations/roborock/#the-integration-tells-me-it-cannot-reach-my-vacuum-and-is-using-the-cloud-api-and-that-this-is-not-supported-or-i-am-having-any-networking-issues",
                )

    async def _update_device_prop(self) -> bool:
        """Always read status and report whether all remaining traits were refreshed."""
        await self._update_status()
        return await _refresh_traits(
            [
                trait
                for trait in (
                    self.properties_api.consumables,
                    self.properties_api.clean_summary,
                    self.properties_api.dnd,
                    self.properties_api.dust_collection_mode,
                    self.properties_api.wash_towel_mode,
                    self.properties_api.smart_wash_params,
                    self.properties_api.sound_volume,
                    self.properties_api.child_lock,
                    self.properties_api.flow_led_status,
                    self.properties_api.valley_electricity_timer,
                )
                if trait is not None
            ],
            self,
        )

    async def async_read_garage_status(self) -> dict[str, Any]:
        """Request and publish one validated status sample for a door interlock."""
        return await self._update_status(for_garage=True)

    def dock_status_read_due(self) -> Callable[[], Awaitable[None]] | None:
        """Top up a delayed local status poll without waiting behind another read."""
        garage = getattr(getattr(self, "garage_runtime", None), "controller", None)
        lock = getattr(self, "_v1_status_read_lock", None)
        if (not garage or not garage.collecting_close_position or self.is_official_cloud
                or not self._device.is_local_connected or (lock and lock.locked())
                or getattr(self, "_shutdown_requested", False)):
            return None
        start = (self.garage_status_sample or {}).get("request_started_at")
        interval = self._local_status_poll_interval
        # A normal five-second local poll can miss the entire pause deadline.
        # Only top up status during this protective hold, never the map RPC.
        if getattr(garage, "close_interrupted", False) is True and garage.held_at_door:
            interval = min(interval, timedelta(seconds=1))
        if start is None or dt_util.utcnow() - start >= interval:
            return self._top_up_dock_status
        return None

    async def _top_up_dock_status(self) -> None:
        """A regular refresh may have won the slot since the task was queued."""
        if self.dock_status_read_due() is not None:
            self._dock_top_up = await self.async_read_garage_status()

    def _dock_already_sampled(self) -> bool:
        sample = self._dock_top_up
        if sample is None or sample is not self.garage_status_sample:
            return False
        garage = getattr(getattr(self, "garage_runtime", None), "controller", None)
        now = dt_util.utcnow()
        return (garage is not None and garage.collecting_close_position
                and sample.get("state") in ("charging", "charging_complete")
                and self._position_identity(now) is not None
                and now - sample["request_started_at"] < self._local_status_poll_interval)

    async def async_send_garage_resume(self) -> Any:
        """Use only the first available SDK route for this consumed permission."""
        return await self._async_send_garage_once("app_resume")

    async def async_send_garage_rc_start(self) -> Any:
        """Return the unmodified reply to a single guarded remote-mode request."""
        return await self._async_send_garage_once("app_rc_start")

    async def _async_send_garage_once(self, command: Literal["app_resume", "app_rc_start"]) -> Any:
        """Keep a failed request from being replayed over another transport."""
        from roborock.devices.rpc.v1_channel import RpcChannel

        # python-roborock 7.12 retries even a device refusal on the next route.
        # A separate channel leaves the shared command and status paths intact.
        rpc = self.properties_api.command._rpc_channel
        if not isinstance(rpc, RpcChannel):
            raise RoborockException(f"No single-dispatch {command.removeprefix('app_')} transport")
        once = RpcChannel(lambda: rpc._rpc_strategies_cb()[:1], _LOGGER)
        return await once.send_command(command)

    @cached_property
    def display_status(self) -> V1DisplayStatus:
        """State shared only by the two V1 activity displays for this device."""
        return V1DisplayStatus()

    async def _update_status(self, *, for_garage: bool = False) -> dict[str, Any]:
        """Update only the status trait used by vacuum/status/running entities."""
        status = self.properties_api.status
        try:
            request_started_at = await async_read_status(
                self, status, now=dt_util.utcnow, for_garage=for_garage,
                already_sampled=self._dock_already_sampled,
            )
            if request_started_at is None:
                return self.garage_status_sample
        except (Exception, asyncio.CancelledError) as err:
            runtime = getattr(self, "garage_runtime", None)
            if (failed := getattr(runtime, "observe_status_failure", None)) is not None:
                failed()
            if not isinstance(err, RoborockException):
                raise
            garage = getattr(runtime, "controller", None)
            if getattr(garage, "collecting_close_position", False) is True:
                _LOGGER.warning("Garage close status RPC failed (%s)", type(err).__name__)
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="update_data_fail") from err
        self.garage_status_sample = {
            "request_started_at": request_started_at,
            "sampled_at": dt_util.utcnow(),
            "state": str(getattr(status.state, "name", status.state)),
            "in_cleaning": status.in_cleaning,
            "in_returning": status.in_returning,
        }
        if for_garage or getattr(status, "current_map", None) is not None:
            self.garage_status_sample["map_flag"] = status.current_map
        if (runtime := getattr(self, 'garage_runtime', None)) is not None:
            runtime.observe_status()
        self.observe_live_status()
        if getattr(self, '_map_selection', None) is not None:
            self._confirm_display_floor(request_started_at)
        self.display_status.publish(request_started_at, status.state)
        _LOGGER.debug("Updated device status")
        return self.garage_status_sample

    def _observing_departure(self) -> bool:
        """Protect the entire clearance window, including its first missing frame."""
        garage = getattr(getattr(self, "garage_runtime", None), "controller", None)
        if getattr(garage, "task_in_progress", False) is not True or self.is_official_cloud:
            return False
        from .garage_door import ACTIVE_CLEANING_STATES

        status = self.properties_api.status
        return (
            getattr(status.state, "name", status.state) in ACTIVE_CLEANING_STATES
            and status.in_returning == 0
            and not garage.held_at_door
            and (not garage.return_in_progress or garage.return_completed)
            and garage.binding.get("task_door_mode") == "after_exit"
            and garage.automatic_close() and garage.open_confirmed()
        )

    def _defer_garage_refresh(self) -> bool:
        """Keep nonessential work due until observation or the close finishes."""
        runtime = getattr(self, "garage_runtime", None)
        garage = getattr(runtime, "controller", None)
        return (
            getattr(garage, "collecting_close_position", False) is True
            or self._observing_departure()
            or (getattr(garage, "task_in_progress", False) is True
                and not self.is_official_cloud and not garage.held_at_door
                and getattr(runtime, "waiting_for_dock", False) is True)
        )

    async def _async_update_data(self) -> DeviceState | None:
        """Update data via library."""
        await self._verify_api()
        update_time = dt_util.utcnow()
        try:
            # Update device props and standard api information
            if self._should_refresh_full_data(update_time):
                if await self._update_device_prop():
                    self._last_full_update_success_time = update_time
                    _LOGGER.debug("Updated device properties")
            else:
                await self._update_status()
        except UpdateFailed:
            if self._should_suppress_update_failure():
                _LOGGER.debug(
                    "Suppressing update failure until unavailable duration passed"
                )
                return self.data
            raise

        # Discovery on charging -> manual -> idle can outlast the next status
        # deadline. Coalesce those changes, including the refresh inside send().
        new_status = self.properties_api.status
        changed = self.last_update_state != new_status.state_name
        priority = getattr(getattr(self, "garage_runtime", None), "short_exit_status_only", False) is True
        if priority:
            if changed:
                self._exit_map_due = True
        else:
            pending = getattr(self, "_exit_map_due", False)
            periodic = (new_status.in_cleaning
                        and dt_util.utcnow() - self._last_home_update_attempt > IMAGE_CACHE_INTERVAL)
            due = changed or ((pending or periodic) and not self._defer_garage_refresh())
            if due and map_reserved(self):
                self._exit_map_due = True
                due = False
            if due and (not pending or (not self._home_map_lock.locked() and self._map_selection is None)):
                await self._async_update_map_if_due()
                self._exit_map_due = False

        # Keep real cleaning and return position samples on their usual schedule.
        if (not priority or new_status.in_cleaning or new_status.in_returning
                or getattr(new_status.state, "name", new_status.state) not in (
                    "charging", "charging_complete", "manual_mode", "idle")):
            self._schedule_map_position_update(new_status)

        if self._device.is_local_connected:
            self.update_interval = self._local_status_poll_interval
        elif self.properties_api.status.in_cleaning:
            self.update_interval = V1_CLOUD_IN_CLEANING_INTERVAL
        else:
            self.update_interval = V1_CLOUD_NOT_CLEANING_INTERVAL
        self.last_update_state = self.properties_api.status.state_name
        self._last_update_success_time = dt_util.utcnow()
        _LOGGER.debug("Data update successful %s", self._last_update_success_time)
        return DeviceState(
            status=self.properties_api.status,
            dnd_timer=self.properties_api.dnd,
            consumable=self.properties_api.consumables,
            clean_summary=self.properties_api.clean_summary,
        )

    def _should_refresh_full_data(self, update_time: datetime) -> bool:
        """Return whether this poll should refresh all V1 traits."""
        if not self._device.is_local_connected:
            return True
        return should_refresh_full_v1_data(
            now=update_time,
            last_full_update=self._last_full_update_success_time,
            full_update_interval=V1_LOCAL_NOT_CLEANING_INTERVAL,
        )

    async def _async_update_map_if_due(self) -> None:
        """Refresh the full home/map data and record the attempt."""
        self._last_home_update_attempt = dt_util.utcnow()
        try:
            await self.update_map()
        except HomeAssistantError as err:
            _LOGGER.debug("Failed to update map: %s", err)

    @property
    def position_saved_at(self) -> int | None:
        """Map generation observed with the accepted position sample."""
        return self._position_saved_at

    async def async_join_guard_position(self, runtime: Any) -> bool:
        """Join the ordinary position slot without taking ownership of its task."""
        from .door_sweep_context import saved_map_added_at

        api = self.properties_api
        if (runtime.closed or self.garage_runtime is not runtime or self.is_official_cloud
                or not self.position_poll_owns_map):
            return False
        epoch = self._position_epoch
        floor = api.status.current_map
        if type(floor) is not int:
            return False
        if self.garage_position_sample is None:
            self._schedule_map_position_update(api.status)
            task = self._map_position_task
            if task is None:
                return False
            await asyncio.shield(task)
        if (runtime.closed or self.garage_runtime is not runtime or self._position_epoch != epoch
                or self.garage_position_sample is None):
            return False
        if saved_map_added_at(api, floor) is None:
            # GET_MULTI_MAPS_LIST only. No floor selection or full map discovery.
            await api.maps.refresh()
        if runtime.closed or self.garage_runtime is not runtime or self._position_epoch != epoch:
            return False
        if self._position_saved_at is None:
            self._position_saved_at = saved_map_added_at(api, floor)
        return True

    def _schedule_map_position_update(self, status: Any) -> None:
        """Sample the vacuum position in the background when it is due.

        The safe-zone entities decide whether it is safe to close the garage
        door from the vacuum's position, which is only carried in the map
        content. That content is otherwise refreshed only on a full map update,
        which is skipped while the device is busy cleaning -- exactly when the
        position matters most.

        Map reads always travel to the configured server (the trait is marked
        `map_rpc_channel` upstream and has no local fallback), so the cadence
        comes from `is_official_cloud`: aggressive only against a self-hosted
        server, conservative against Roborock's own.

        The read runs as a background task so a slow (or timing out) map RPC
        cannot delay the fast status poll that the same automations rely on.
        """
        if getattr(self, "_shutdown_requested", False):
            return
        # A bounded door observation borrows the active cadence of this same
        # scheduler. Never create a competing RPC or bypass the server limit.
        if self._passage_map_pending():
            self._cancel_close_map_timer()
            return
        if self._map_position_task is not None and not self._map_position_task.done():
            return
        runtime = getattr(self, "garage_runtime", None)
        garage = getattr(runtime, "controller", None)
        timed = self._needs_close_map_timer(garage)
        if not timed:
            self._cancel_close_map_timer()
        # A status gap while opening can retire the dock frame before task ownership.
        # A previous charging window can still have a cached reference.
        urgent = (timed or getattr(runtime, "needs_exit_dock_map", False) is True
                  or getattr(runtime, "needs_final_dock_map", False) is True)
        collecting = urgent or getattr(garage, "collecting_close_position", False) is True
        # Keep the normal active cadence until the final dock check has a map.
        if (getattr(garage, "task_in_progress", False) is True
                and getattr(getattr(garage, "robot", None), "docked", False) is True
                and self._dock_reference is None):
            collecting = True
        active = collecting or is_v1_task_active(
            state=status.state, in_cleaning=status.in_cleaning, in_returning=status.in_returning,
        )
        recheck = not active and getattr(runtime, "needs_idle_dock_map", False) is True
        if urgent or recheck:
            if self._active_discoveries or self._home_map_lock.locked() or self._map_selection is not None:
                return
            active = True
        now = dt_util.utcnow()
        # Only the extra idle poll has a ten-second minimum. A real departure
        # must still be able to take the next normal active slot.
        if (recheck and self._last_map_position_attempt is not None
                and now - self._last_map_position_attempt < timedelta(seconds=10)):
            return
        if not should_refresh_v1_map_position(
            now=now,
            last_attempt=self._last_map_position_attempt,
            task_active=active,
            is_official_cloud=self.is_official_cloud,
            options=self.config_entry.options,
        ):
            # A slightly early status poll can otherwise cost a whole interval.
            # Use the same task slot and never start a map request early.
            if (self._close_map_timer is None and not self.is_official_cloud
                    and self._last_map_position_attempt is not None
                    and timed):
                interval, _ = resolve_map_position_intervals(
                    self.config_entry.options, is_official_cloud=False)
                due = self._last_map_position_attempt + interval
                if timedelta() < due - now < interval / 2:
                    self._map_position_task = self.config_entry.async_create_background_task(
                        self.hass, self._await_close_position(due, garage),
                        name=f"{DOMAIN}_map_position_{self.duid_slug}",
                    )
            return

        self._cancel_close_map_timer()
        self._last_map_position_attempt = dt_util.utcnow()
        self._map_position_task = self.config_entry.async_create_background_task(
            self.hass,
            self._async_update_map_position(),
            name=f"{DOMAIN}_map_position_{self.duid_slug}",
        )

    def _cancel_close_map_timer(self) -> None:
        if self._close_map_timer is not None:
            self._close_map_timer.cancel()
            self._close_map_timer = None

    async def async_shutdown(self) -> None:
        """Retire the deadline before HA unloads the coordinator's tasks."""
        self._shutdown_requested = True
        self._cancel_close_map_timer()
        self._discard_pending_render()
        if remove := getattr(self, "_remove_v1_diagnostics_ready_callback", None):
            self._remove_v1_diagnostics_ready_callback = None
            remove()
        tasks = [task for task in (getattr(self, "_map_position_task", None), self._render_task)
                 if task is not None and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await super().async_shutdown()

    def _needs_close_map_timer(self, garage: Any) -> bool:
        return (
            getattr(getattr(garage, "robot", None), "docked", False) is not True
            and (getattr(garage, "collecting_close_position", False) is True
                 or self._observing_departure())
        )

    def _schedule_next_close_map(self, requested: datetime) -> None:
        """Wake the existing map slot at its next deadline, independent of status jitter."""
        garage = getattr(getattr(self, "garage_runtime", None), "controller", None)
        if (getattr(self, "_last_map_position_attempt", None) is None
                or not self._needs_close_map_timer(garage)
                or self.is_official_cloud or getattr(self, "_shutdown_requested", False)
                or getattr(self.hass, "is_stopping", False) is True):
            return
        interval, _ = resolve_map_position_intervals(self.config_entry.options, is_official_cloud=False)
        due = requested + interval

        def wake() -> None:
            self._close_map_timer = None
            # An event loop can wake slightly early. Keep the same deadline
            # instead of losing a whole poll or starting the RPC prematurely.
            remaining = (due - dt_util.utcnow()).total_seconds()
            if 0 < remaining < interval.total_seconds():
                self._close_map_timer = asyncio.get_running_loop().call_later(remaining, wake)
                return
            if self._close_map_due(due, garage):
                self._schedule_map_position_update(self.properties_api.status)

        self._cancel_close_map_timer()
        self._close_map_timer = asyncio.get_running_loop().call_later(
            max(0.0, (due - dt_util.utcnow()).total_seconds()), wake)

    def _close_map_due(self, due: datetime, garage: Any) -> bool:
        """Recheck ownership and rate limits after waiting for the next slot."""
        now = dt_util.utcnow()
        return not (getattr(getattr(self, "garage_runtime", None), "controller", None) is not garage
                or not self._needs_close_map_timer(garage) or now < due
                or self.is_official_cloud or getattr(self, "_shutdown_requested", False)
                or getattr(self.hass, "is_stopping", False) is True
                or self._active_discoveries or self._home_map_lock.locked() or self._map_selection is not None
                or not should_refresh_v1_map_position(
                    now=now, last_attempt=self._last_map_position_attempt, task_active=True,
                    is_official_cloud=self.is_official_cloud, options=self.config_entry.options))

    async def _await_close_position(self, due: datetime, garage: Any) -> None:
        """Cover the first close deadline when the last read preceded closing."""
        remaining = (due - dt_util.utcnow()).total_seconds()
        while remaining > 0:
            await asyncio.sleep(remaining)
            left = (due - dt_util.utcnow()).total_seconds()
            if left >= remaining:  # A stopped or reversed wall clock cannot own the slot.
                return
            remaining = left
        if not self._close_map_due(due, garage):
            return
        self._last_map_position_attempt = dt_util.utcnow()
        await self._async_update_map_position()

    async def _async_update_map_position(self) -> None:
        """Only the owner of the device slot may assign the request clock."""
        async with map_slot(self):
            if (getattr(self, "_independent_map_reads", 0) or self._passage_map_pending()
                    or getattr(self, "_shutdown_requested", False)):
                return
            await self._poll_position()

    async def _poll_position(self) -> None:
        from .door_sweep_context import saved_map_added_at

        read = self._begin_live_map_read()
        saved_at = saved_map_added_at(self.properties_api, read.map_flag) if read else None
        trait = self.properties_api.map_content
        previous = self._previous_poll_raw if self._position_view is not None else trait.raw_api_response
        fast = self.position_poll_owns_map
        requested = dt_util.utcnow()
        if fast and getattr(self, "_last_map_position_attempt", None) is not None:
            self._last_map_position_attempt = requested
        context = self._position_identity(requested)
        self._position_requested_at = requested
        start = perf_counter()
        received = None
        rpc_ms = coordinates_ms = None
        old_sample = self._position_sample
        tracker = getattr(self, "_stuck_tracker", None)
        was_stuck = tracker is not None and tracker.is_stuck
        try:
            if fast:
                sdk_raw = trait.raw_api_response
                raw = await trait.rpc_channel.send_command(RoborockCommand.GET_MAP_V1)
                received = perf_counter()
                coordinates = parse_map_coordinates(raw)
                rpc_ms = (received - start) * 1000
                coordinates_ms = (perf_counter() - received) * 1000
            else:
                await trait.refresh()
        except (RoborockException, ValueError) as err:
            if fast:
                failed = perf_counter()
                rpc_ms = ((failed if received is None else received) - start) * 1000
                if received is not None:
                    coordinates_ms = (failed - received) * 1000
            self._position_result = "rpc_failed"
            if read is not None and read.sequence == self._live_read_sequence:
                self._dock_conflict = None
                if received is not None:
                    # A malformed reply revokes evidence, unlike a missed RPC.
                    self._position_result = "invalid_frame"
                    self._log_close_map_loss("invalid_frame")
                    self._position_sample = self._position_raw = None
                    self._position_view = PositionContent(None, None, sdk_raw)
                    self._dock_reference = None
            # A failed sample leaves the previous position in place; the age
            # check in `is_map_position_fresh` stops trusting it in time.
            _LOGGER.debug("Failed to refresh map position (%s)", type(err).__name__)
        else:
            completed = dt_util.utcnow()
            if self._position_requested_at == requested:
                self._position_requested_at = None
            self._position_result = "superseded"
            if read is None or not self._current_map_read(read) or (fast and trait.raw_api_response != sdk_raw):
                if not fast:
                    # The SDK mutates the trait before returning. A superseded
                    # result must not expose a new clock or another floor's data.
                    self._position_view = PositionContent(None, None, None)
                    self._position_sample = self._position_raw = None
                    self.last_map_position_update = None
                return
            content = PositionContent(raw, coordinates, sdk_raw) if fast else trait
            self._previous_poll_raw = content.raw_api_response
            self._record_position(read, requested, completed, context, previous, content)
            frame = self._position_sample
            if self._position_result == "accepted":
                self._position_saved_at = saved_at
            if fast:
                _LOGGER.debug("V1 map request=%s rpc_ms=%.1f coordinates_ms=%.2f result=%s",
                              read.sequence, rpc_ms, coordinates_ms, self._position_result)
                if self._position_result not in ("accepted", "duplicate"):
                    self._position_view = PositionContent(None, None, None)
                    return
                self._position_view = content
                if self._position_result == "accepted":
                    self.last_map_position_update = requested
                self._queue_map_render(read, raw, completed)
            else:
                self._position_view = None
                self.last_map_position_update = completed
                self._publish_live_map(read, trait, completed)
            if frame is not None and frame.request_id == read.sequence:
                runtime = getattr(self, "garage_runtime", None)
                if (observe := getattr(runtime, "observe_guard_position", None)) is not None:
                    observe()
            self._observe_stuck_detection()
        finally:
            if self._position_requested_at == requested:
                self._position_requested_at = None
            if not asyncio.current_task().cancelling():
                self._schedule_next_close_map(requested)
                if read is not None:
                    self._map_stats.record(read.sequence, self._position_result, rpc_ms, coordinates_ms)
                    last = self._last_slow_rpc_warning
                    if (rpc_ms is not None and rpc_ms > SLOW_MAP_RPC_MS
                            and (last is None or start - last >= 30)):
                        self._last_slow_rpc_warning = start
                        _LOGGER.warning("Slow V1 map request=%s rpc_ms=%.1f", read.sequence, rpc_ms)
                if not getattr(self, "_shutdown_requested", False) and (
                    old_sample is not self._position_sample
                    or (tracker is not None and tracker.is_stuck != was_stuck)
                ):
                    async_dispatcher_send(self.hass, live_position_signal(self.duid))

    def _log_close_map_loss(self, reason: str) -> None:
        """Explain revocation without logging map coordinates or RPC payloads."""
        garage = getattr(getattr(self, "garage_runtime", None), "controller", None)
        if self._position_sample is None or (
                getattr(garage, "collecting_close_position", False) is not True and not self._observing_departure()):
            return
        now = dt_util.utcnow()
        requested = self._position_requested_at
        status = (self.garage_status_sample or {}).get("request_started_at")
        age = (now - status).total_seconds() if isinstance(status, datetime) and status.utcoffset() is not None else None
        if reason == "context_changed" and age is not None and age > self._position_max_age().total_seconds():
            reason = "status_expired"
        _LOGGER.warning(
            "Garage close map revoked: reason=%s age=%.3fs last=%s in_flight=%s rpc_age=%s status_age=%s",
            reason, (now - self._position_sample.requested_at).total_seconds(), self._position_result,
            requested is not None, round((now - requested).total_seconds(), 3) if requested else None,
            round(age, 3) if age is not None else None)

    def _position_max_age(self) -> timedelta:
        active, _ = resolve_map_position_intervals(
            self.config_entry.options, is_official_cloud=self.is_official_cloud,
        )
        return get_map_position_max_age(
            is_official_cloud=self.is_official_cloud, active_interval=active,
        )

    def _position_identity(self, now: datetime) -> tuple | None:
        """Match one timed status observation with the current device and floor."""
        sample = getattr(self, "garage_status_sample", None)
        if (not isinstance(sample, dict) or getattr(self, "config_entry", None) is None
                or self._map_selection is not None or self._active_discoveries):
            return None
        status = self.properties_api.status
        raw_state = getattr(status, "state", None)
        state = getattr(raw_state, "name", raw_state)
        floor = getattr(status, "current_map", None)
        flags = (getattr(status, "in_cleaning", None), getattr(status, "in_returning", None))
        context = (state, floor, *flags)
        if (not isinstance(state, str) or state in ("", "unknown", "unavailable")
                or type(floor) is not int or floor < 0 or type(sample.get("map_flag")) is not int
                or any(not isinstance(flag, int) for flag in flags)  # SDK task flags include IntEnum
                or not getattr(getattr(self, "_device", None), "duid", None)
                or not isinstance(self.duid, str) or self.duid != self._device.duid
                or (self._position_context is not None and context != self._position_context)
                or context != (sample.get("state"), sample.get("map_flag"),
                               sample.get("in_cleaning"), sample.get("in_returning"))):
            return None
        start, end = sample.get("request_started_at"), sample.get("sampled_at")
        if (not isinstance(start, datetime) or not isinstance(end, datetime)
                or start.utcoffset() is None or end.utcoffset() is None
                or not start <= end <= now or now - start > self._position_max_age()):
            return None
        return self.duid, floor, state, self._position_epoch

    @cached_property
    def _recent_position_frames(self) -> deque[str]:
        """Suppress short replay cycles without retaining a history of maps."""
        return deque(maxlen=64)

    def _record_position(
        self, read: _LiveMapRead, started: datetime, completed: datetime,
        context: tuple | None, previous: bytes | None, trait: MapContent | PositionContent,
    ) -> None:
        raw = getattr(trait, "raw_api_response", None)
        self._dock_reference = None
        self._dock_conflict = None
        if (context is None or context != self._position_identity(completed)
                or not started <= completed <= started + self._position_max_age()):
            slow = context is not None and completed - started > self._position_max_age()
            self._position_result = "slow_response" if slow else "context_changed"
            self._log_close_map_loss(self._position_result)
            self._position_sample = self._position_raw = None
            return
        old = self._position_sample
        charging = context[2] in ("charging", "charging_complete")
        sample = assess_garage_frame(
            raw, trait.map_data, request_id=read.sequence, requested_at=started,
            completed_at=completed, duid=self.duid, map_flag=read.map_flag, state=context[2],
            previous=None if old or charging else previous,
        )
        if isinstance(sample, DockPositionConflict):
            self._dock_conflict = sample, raw
            self._position_result = "dock_position_conflict"
            self._log_close_map_loss(self._position_result)
            self._position_sample = self._position_raw = None
            return
        if charging and sample is not None:
            # An unchanged map can corroborate a stationary dock. It must
            # never be counted as another independent movement sample.
            self._dock_reference = sample, raw
            if old is None and isinstance(previous, bytes) and (
                memoryview(previous)[int.from_bytes(previous[2:4], "little"):]
                == memoryview(raw)[int.from_bytes(raw[2:4], "little"):]
            ):
                return
        if sample and old and old.content_id == sample.content_id:
            self._position_result = "duplicate"
            self._position_raw = raw  # same content, preserve the original time
            return
        if not sample or sample.content_id in self._recent_position_frames:
            self._position_result = "invalid_frame" if not sample else "replay"
            self._log_close_map_loss(self._position_result)
            self._position_sample = self._position_raw = None
            return
        self._position_result = "accepted"
        # Track continuity at the map source, including gaps that start and
        # finish between two garage observations. A duplicate cannot renew it.
        if (old is None or completed - old.requested_at
                > self._position_max_age() - timedelta(seconds=POLL_SECONDS)):
            self._position_stream_since = completed
        self._recent_position_frames.append(sample.content_id)
        self._position_sample = sample
        self._position_raw = raw

    @property
    def garage_departure_map_ready(self) -> bool:
        """Reserve one protection tick before starting a close, never during travel."""
        from .garage_door import DEPARTURE_CLOSE_SETTLE_SECONDS

        sample = self._position_sample
        since = self._position_stream_since
        return (
            self._position_result == "accepted" and sample is not None and since is not None
            and sample.requested_at - since >= timedelta(seconds=DEPARTURE_CLOSE_SETTLE_SECONDS)
            and dt_util.utcnow() + timedelta(seconds=POLL_SECONDS)
            <= sample.requested_at + self._position_max_age()
        )

    def _current_dock_image(
        self, sample: GaragePositionSample | DockPositionConflict, raw: bytes, now: datetime,
    ) -> bool:
        _, idle = resolve_map_position_intervals(
            self.config_entry.options, is_official_cloud=self.is_official_cloud)
        return (self.properties_api.map_content.raw_api_response == raw
                and sample.completed_at <= now <= sample.requested_at + 2 * idle)

    def _same_dock(self, sample: GaragePositionSample | DockPositionConflict, now: datetime) -> bool:
        identity = self._position_identity(now)
        return (identity is not None and identity[:2] == (sample.duid, sample.map_flag)
                and identity[2] in ("charging", "charging_complete"))

    @property
    def garage_dock_conflict_at(self) -> datetime | None:
        """UTC request start for a verified conflict, never a position sample."""
        if self._dock_conflict is None:
            return None
        sample, raw = self._dock_conflict
        now = dt_util.utcnow()
        if not self._same_dock(sample, now) or not self._current_dock_image(sample, raw, now):
            self._dock_conflict = None
            return None
        return sample.requested_at

    @property
    def garage_dock_reference(self) -> GaragePositionSample | None:
        """Map identity from this uninterrupted charging session only."""
        if self._dock_reference is None:
            return None
        sample, raw = self._dock_reference
        now = dt_util.utcnow()
        if not self._same_dock(sample, now):
            return None
        if not self._current_dock_image(sample, raw, now):
            self._dock_reference = None
            return None
        return sample

    @property
    def garage_position_sample(self) -> GaragePositionSample | None:
        """Bound observation age even at idle. Physical clearance requires a separate budget."""
        sample = self._position_sample
        if sample is None:
            return None
        now = dt_util.utcnow()
        identity = self._position_identity(now)
        if (identity is None or identity[:3] != (sample.duid, sample.map_flag, sample.state)
                or not sample.completed_at <= now <= sample.requested_at + self._position_max_age()
                or position_content(self).raw_api_response != self._position_raw):
            reason = ("expired" if now > sample.requested_at + self._position_max_age()
                      else "raw_changed" if position_content(self).raw_api_response != self._position_raw
                      else "context_changed")
            self._log_close_map_loss(reason)
            self._position_sample = self._position_raw = None
            return None
        return sample

    def _observe_stuck_detection(self) -> None:
        """Feed the freshly sampled position to the stuck detector.

        Runs only after a successful read, so a failed refresh cannot supply a
        repeated position and be mistaken for the robot standing still.
        """
        options = self._stuck_options
        if not options.enabled:
            return

        status = self.properties_api.status
        position = position_content(self).map_data
        position = None if position is None else position.vacuum_position

        was_stuck = self._stuck_tracker.is_stuck
        stuck = self._stuck_tracker.observe(
            now=dt_util.utcnow(),
            sample_time=self.last_map_position_update,
            x=None if position is None else position.x,
            y=None if position is None else position.y,
            should_move=should_assess_movement(state=status.state),
        )

        if not stuck:
            self._stuck_event_sent = False
            return

        if was_stuck and self._stuck_event_sent:
            return
        self._stuck_event_sent = True
        self.hass.bus.async_fire(
            EVENT_VACUUM_STUCK,
            build_stuck_event_data(
                entity_id=self.vacuum_entity_id,
                x=None if position is None else position.x,
                y=None if position is None else position.y,
                state=status.state,
                seconds_stuck=self._stuck_tracker.seconds_stuck(dt_util.utcnow()),
                entry_id=getattr(self.config_entry, "entry_id", None),
                reason=(
                    "trapped"
                    if self._stuck_tracker.is_backstopped()
                    else "stopped"
                ),
            ),
        )

    @property
    def is_stuck(self) -> bool:
        """Return whether the robot is believed to be stuck."""
        if not self._stuck_options.enabled:
            return False
        return self._stuck_tracker.is_stuck

    @property
    def vacuum_entity_id(self) -> str | None:
        """Resolve this robot's current entity ID even in a multi-robot account."""
        return er.async_get(self.hass).async_get_entity_id("vacuum", DOMAIN, self.duid_slug)

    @property
    def is_stuck_detection_enabled(self) -> bool:
        """Return whether stuck detection is configured on."""
        return self._stuck_options.enabled

    @property
    def stuck_seconds(self) -> float | None:
        """Return how long the robot has been stuck, if it is."""
        return self._stuck_tracker.seconds_stuck(dt_util.utcnow())

    @property
    def stuck_is_backstop(self) -> bool:
        """Return whether the current verdict came from the long-horizon rule.

        False means the short window fired: the robot simply stopped. True means
        it kept moving but never left the region it started in -- rubbing against
        something, which the short window cannot see because each swing resets it.
        """
        if not self._stuck_options.enabled:
            return False
        return self._stuck_tracker.is_backstopped()

    def is_map_position_fresh(self) -> bool:
        """Return whether the last sampled vacuum position may be trusted."""
        status = self.properties_api.status
        active_interval, _ = resolve_map_position_intervals(
            self.config_entry.options,
            is_official_cloud=self.is_official_cloud,
        )
        return is_v1_map_position_fresh(
            now=dt_util.utcnow(),
            position_time=self.last_map_position_update,
            task_active=is_v1_task_active(
                state=status.state,
                in_cleaning=status.in_cleaning,
                in_returning=status.in_returning,
            ),
            is_official_cloud=self.is_official_cloud,
            active_interval=active_interval,
        )

    def note_map_position_sample(self) -> None:
        """Record that the map content was just read successfully.

        The services re-read the map on demand, so the position they are about
        to return is newer than the last background sample. Recording that keeps
        `resolve_vacuum_position` from rejecting a position read a moment ago
        merely because the background cadence had not come round yet.
        """
        self._position_view = None
        self.last_map_position_update = dt_util.utcnow()
        # An unrelated on-demand read can replace the same mutable SDK trait.
        # It has no background request identity and cannot extend a permit.
        self._position_epoch += 1
        raw = getattr(self.properties_api.map_content, "raw_api_response", None)
        if self._dock_reference and raw != self._dock_reference[1]:
            self._dock_reference = None
        if self._dock_conflict and raw != self._dock_conflict[1]:
            self._dock_conflict = None
        if raw != self._position_raw:
            self._log_close_map_loss("external_read")
            self._position_sample = self._position_raw = None

    def resolve_vacuum_position(self) -> ResolvedPosition:
        """Return the position a door decision may be based on.

        `is_map_position_fresh` only bounds how old the *read* is. It cannot
        tell that the payload describes a previous task: on 2026-10-08 the map
        kept returning the living room for thirteen hours while the robot sat
        on its dock, which made `outside_danger_zone` report that closing the
        door was safe while the robot was standing in the danger zone.

        While the robot is docked, the map's own charger marker is where the
        robot physically is, so it corroborates or replaces the reported
        position. See `v1_position_trust` for the tolerances.
        """
        if (not self.is_map_position_fresh()
                or (self._position_view is not None and self.garage_position_sample is None)):
            return ResolvedPosition(None, None, False, "sample_too_old")

        map_data = position_content(self).map_data
        return resolve_position_trust(
            state=self.properties_api.status.state,
            position=None if map_data is None else map_data.vacuum_position,
            charger=None if map_data is None else map_data.charger,
        )

    def _should_suppress_update_failure(self) -> bool:
        """Determine if we should suppress update failure reporting.

        We suppress reporting update failures until a minimum duration has
        passed since the last successful update. This is used to avoid reporting
        the device as unavailable for short periods, a known issue.

        The intent is to apply to routine background state refreshes and not
        other failures such as the first update or map updates.
        """
        if self._last_update_success_time is None:
            # Never had a successful update, do not suppress
            return False
        failure_duration = dt_util.utcnow() - self._last_update_success_time
        _LOGGER.debug("Update failure duration: %s", failure_duration)
        return failure_duration < MIN_UNAVAILABLE_DURATION

    async def get_routines(self) -> list[HomeDataScene]:
        """Get routines."""
        try:
            return await self.properties_api.routines.get_routines()
        except RoborockException as err:
            _LOGGER.error("Failed to get routines %s", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "get_scenes",
                },
            ) from err

    async def execute_routines(self, routine_id: int) -> None:
        """Execute routines."""
        try:
            await self.properties_api.routines.execute_routine(routine_id)
        except RoborockException as err:
            _LOGGER.error("Failed to execute routines %s %s", routine_id, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "execute_scene",
                },
            ) from err

    @cached_property
    def duid(self) -> str:
        """Get the unique id of the device as specified by Roborock."""
        return self._device.duid

    @cached_property
    def duid_slug(self) -> str:
        """Get the slug of the duid."""
        return slugify(self.duid)

    @property
    def device(self) -> RoborockDevice:
        """Get the RoborockDevice."""
        return self._device


async def _refresh_traits(traits: list[Any], coordinator: RoborockDataUpdateCoordinator) -> bool:
    """Refresh a list of traits serially.

    We refresh traits serially to avoid overloading the cloud servers or device
    with requests. If any single trait fails to refresh, we stop the whole
    update process and raise UpdateFailed.
    """
    for trait in traits:
        if getattr(getattr(coordinator, "garage_runtime", None), "short_exit_status_only", False) is True:
            return False
        # Closing can start during the previous RPC. Leave the batch due so the
        # first poll after closing can finish it without delaying status samples.
        if (coordinator._defer_garage_refresh()
                and coordinator._device.is_local_connected and not coordinator.is_official_cloud):
            return False
        try:
            await trait.refresh()
        except RoborockException as ex:
            _LOGGER.debug(
                "Failed to update data (%s): %s", trait.__class__.__name__, ex
            )
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_data_fail",
            ) from ex
    return True


_V = TypeVar("_V", bound=RoborockDyadDataProtocol | RoborockZeoProtocol)


class RoborockDataUpdateCoordinatorA01(DataUpdateCoordinator[dict[_V, StateType]]):
    """Class to manage fetching data from the API for A01 devices."""

    config_entry: RoborockConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RoborockConfigEntry,
        device: RoborockDevice,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=A01_UPDATE_INTERVAL,
        )
        self._device = device
        self.device_info = get_device_info(device)
        self.request_protocols: list[_V] = []

    @cached_property
    def duid(self) -> str:
        """Get the unique id of the device as specified by Roborock."""
        return self._device.duid

    @cached_property
    def duid_slug(self) -> str:
        """Get the slug of the duid."""
        return slugify(self.duid)

    @property
    def device(self) -> RoborockDevice:
        """Get the RoborockDevice."""
        return self._device


class RoborockWashingMachineUpdateCoordinator(
    RoborockDataUpdateCoordinatorA01[RoborockZeoProtocol]
):
    """Coordinator for Zeo devices."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RoborockConfigEntry,
        device: RoborockDevice,
        api: ZeoApi,
    ) -> None:
        """Initialize."""
        super().__init__(hass, config_entry, device)
        self.api = api
        self.request_protocols: list[RoborockZeoProtocol] = []
        # This currently only supports the washing machine protocols
        self.request_protocols = [
            RoborockZeoProtocol.STATE,
            RoborockZeoProtocol.COUNTDOWN,
            RoborockZeoProtocol.WASHING_LEFT,
            RoborockZeoProtocol.ERROR,
            RoborockZeoProtocol.TIMES_AFTER_CLEAN,
            RoborockZeoProtocol.DETERGENT_EMPTY,
            RoborockZeoProtocol.SOFTENER_EMPTY,
            RoborockZeoProtocol.DETERGENT_TYPE,
            RoborockZeoProtocol.SOFTENER_TYPE,
            RoborockZeoProtocol.MODE,
            RoborockZeoProtocol.PROGRAM,
            RoborockZeoProtocol.TEMP,
            RoborockZeoProtocol.RINSE_TIMES,
            RoborockZeoProtocol.SPIN_LEVEL,
            RoborockZeoProtocol.DRYING_MODE,
            RoborockZeoProtocol.SOUND_SET,
        ]

    async def _async_update_data(
        self,
    ) -> dict[RoborockZeoProtocol, StateType]:
        try:
            return await self.api.query_values(self.request_protocols)
        except RoborockException as ex:
            _LOGGER.debug("Failed to update washing machine data: %s", ex)
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_data_fail",
            ) from ex


class RoborockWetDryVacUpdateCoordinator(
    RoborockDataUpdateCoordinatorA01[RoborockDyadDataProtocol]
):
    """Coordinator for Dyad devices."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RoborockConfigEntry,
        device: RoborockDevice,
        api: DyadApi,
    ) -> None:
        """Initialize."""
        super().__init__(hass, config_entry, device)
        self.api = api
        # This currenltly only supports the WetDryVac protocols
        self.request_protocols: list[RoborockDyadDataProtocol] = [
            RoborockDyadDataProtocol.STATUS,
            RoborockDyadDataProtocol.POWER,
            RoborockDyadDataProtocol.MESH_LEFT,
            RoborockDyadDataProtocol.BRUSH_LEFT,
            RoborockDyadDataProtocol.ERROR,
            RoborockDyadDataProtocol.TOTAL_RUN_TIME,
        ]

    async def _async_update_data(
        self,
    ) -> dict[RoborockDyadDataProtocol, StateType]:
        try:
            return await self.api.query_values(self.request_protocols)
        except RoborockException as ex:
            _LOGGER.debug("Failed to update wet dry vac data: %s", ex)
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_data_fail",
            ) from ex


class RoborockDataUpdateCoordinatorB01(DataUpdateCoordinator[B01Props]):
    """Class to manage fetching data from the API for B01 devices."""

    config_entry: RoborockConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RoborockConfigEntry,
        device: RoborockDevice,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=A01_UPDATE_INTERVAL,
        )
        self._device = device
        self.device_info = get_device_info(device)

    @cached_property
    def duid(self) -> str:
        """Get the unique id of the device as specified by Roborock."""
        return self._device.duid

    @cached_property
    def duid_slug(self) -> str:
        """Get the slug of the duid."""
        return slugify(self.duid)

    @property
    def device(self) -> RoborockDevice:
        """Get the RoborockDevice."""
        return self._device


class RoborockB01Q7UpdateCoordinator(RoborockDataUpdateCoordinatorB01):
    """Coordinator for B01 Q7 devices."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RoborockConfigEntry,
        device: RoborockDevice,
        api: Q7PropertiesApi,
    ) -> None:
        """Initialize."""
        super().__init__(hass, config_entry, device)
        self.api = api
        self.request_protocols: list[RoborockB01Props] = [
            RoborockB01Props.STATUS,
            RoborockB01Props.MAIN_BRUSH,
            RoborockB01Props.SIDE_BRUSH,
            RoborockB01Props.DUST_BAG_USED,
            RoborockB01Props.MOP_LIFE,
            RoborockB01Props.MAIN_SENSOR,
            RoborockB01Props.CLEANING_TIME,
            RoborockB01Props.REAL_CLEAN_TIME,
            RoborockB01Props.HYPA,
            RoborockB01Props.WIND,
            RoborockB01Props.WATER,
            RoborockB01Props.MODE,
            RoborockB01Props.QUANTITY,
        ]

    async def _async_update_data(
        self,
    ) -> B01Props:
        try:
            data = await self.api.query_values(self.request_protocols)
        except RoborockException as ex:
            _LOGGER.debug("Failed to update Q7 data: %s", ex)
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_data_fail",
            ) from ex
        if data is None:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_data_fail",
            )
        return data


class RoborockB01Q10UpdateCoordinator(DataUpdateCoordinator[None]):
    """Coordinator for B01 Q10 devices.

    The Q10 uses push-based MQTT status updates. The `refresh()` call sends a
    REQUEST_DPS command (fire-and-forget) to solicit a status push from the
    device; the response arrives asynchronously through the MQTT subscribe loop.

    Entities manage their own state updates through listening to individual
    traits on the Q10PropertiesApi. Each trait has its own update listener
    that will notify the entity of changes.
    """

    config_entry: RoborockConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RoborockConfigEntry,
        device: RoborockDevice,
        api: Q10PropertiesApi,
    ) -> None:
        """Initialize RoborockB01Q10UpdateCoordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=Q10_UPDATE_INTERVAL,
        )
        self._device = device
        self.api = api
        self.device_info = get_device_info(device)

    async def _async_update_data(self) -> None:
        """Request a status push from the device.

        This coordinator does not wait for any specific MQTT payload because
        push messages are asynchronous and not guaranteed to contain every
        field. Entities subscribe to trait updates and update as values arrive.
        """
        try:
            await self.api.refresh()
        except RoborockException as ex:
            _LOGGER.debug("Failed to request Q10 data: %s", ex)
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="request_fail",
            ) from ex

    @cached_property
    def duid(self) -> str:
        """Get the unique id of the device as specified by Roborock."""
        return self._device.duid

    @cached_property
    def duid_slug(self) -> str:
        """Get the slug of the duid."""
        return slugify(self.duid)

    @property
    def device(self) -> RoborockDevice:
        """Get the RoborockDevice."""
        return self._device
