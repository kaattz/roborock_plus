"""Roborock Coordinator."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any, TypeVar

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
from roborock.roborock_message import (
    RoborockB01Props,
    RoborockDataProtocol,
    RoborockDyadDataProtocol,
    RoborockZeoProtocol,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_CONNECTIONS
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
from .models import DeviceState, get_device_info
from .server_url import is_official_cloud_url
from .v1_diagnostics import install_v1_raw_message_diagnostics
from .v1_map_position import (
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

SCAN_INTERVAL = timedelta(seconds=30)

# Roborock devices have a known issue where they go offline for a short period
# around 3AM local time for ~1 minute and reset both the local connection
# and MQTT connection. To avoid log spam, we will avoid reporting failures refreshing
# data until this duration has passed.
MIN_UNAVAILABLE_DURATION = timedelta(minutes=2)

_LOGGER = logging.getLogger(__name__)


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
            self.device_info[ATTR_CONNECTIONS] = {
                (dr.CONNECTION_NETWORK_MAC, dr.format_mac(mac))
            }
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
        self._active_discoveries += 1
        try:
            await self.properties_api.home.discover_home()
        finally:
            self._active_discoveries -= 1

    async def update_map(self) -> None:
        """Update the currently selected map."""
        if self._home_map_lock.locked():
            return
        async with self._home_map_lock:
            if self._map_selection is not None:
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
            self.last_map_position_update = dt_util.utcnow()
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
        read = self._begin_live_map_read()
        previous = (home.home_map_content or {}).get(read.map_flag) if read else None
        await home.refresh()
        if read is not None:
            content = (home.home_map_content or {}).get(read.map_flag)
            if content is not None and content is not previous:
                self._publish_live_map(read, content, dt_util.utcnow())

    def _change_live_map_floor(self, map_flag: int | None) -> None:
        """Retire even in-flight display reads, including on a switch back."""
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

    async def _update_device_prop(self) -> None:
        """Update device properties."""
        await self._update_status()
        await _refresh_traits(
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
            ]
        )
        _LOGGER.debug("Updated device properties")

    async def async_read_garage_status(self) -> dict[str, Any]:
        """Request and publish one validated status sample for a door interlock."""
        return await self._update_status(for_garage=True)

    @cached_property
    def display_status(self) -> V1DisplayStatus:
        """State shared only by the two V1 activity displays for this device."""
        return V1DisplayStatus()

    async def _update_status(self, *, for_garage: bool = False) -> dict[str, Any]:
        """Update only the status trait used by vacuum/status/running entities."""
        status = self.properties_api.status
        try:
            request_started_at = await async_read_status(self, status, now=dt_util.utcnow, for_garage=for_garage)
        except RoborockException as err:
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="update_data_fail") from err
        self.garage_status_sample = {
            "request_started_at": request_started_at,
            "sampled_at": dt_util.utcnow(),
            "state": str(getattr(status.state, "name", status.state)),
            "in_cleaning": status.in_cleaning,
            "in_returning": status.in_returning,
        }
        if for_garage:
            self.garage_status_sample["map_flag"] = status.current_map
        if (runtime := getattr(self, 'garage_runtime', None)) is not None:
            runtime.observe_status()
        self.observe_live_status()
        if getattr(self, '_map_selection', None) is not None:
            self._confirm_display_floor(request_started_at)
        self.display_status.publish(request_started_at, status.state)
        _LOGGER.debug("Updated device status")
        return self.garage_status_sample

    async def _async_update_data(self) -> DeviceState | None:
        """Update data via library."""
        await self._verify_api()
        update_time = dt_util.utcnow()
        try:
            # Update device props and standard api information
            if self._should_refresh_full_data(update_time):
                await self._update_device_prop()
                self._last_full_update_success_time = update_time
            else:
                await self._update_status()
        except UpdateFailed:
            if self._should_suppress_update_failure():
                _LOGGER.debug(
                    "Suppressing update failure until unavailable duration passed"
                )
                return self.data
            raise

        # If the vacuum is currently cleaning and it has been IMAGE_CACHE_INTERVAL
        # since the last map update, you can update the map.
        new_status = self.properties_api.status
        if (
            new_status.in_cleaning
            and (dt_util.utcnow() - self._last_home_update_attempt)
            > IMAGE_CACHE_INTERVAL
        ) or self.last_update_state != new_status.state_name:
            await self._async_update_map_if_due()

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
        if not should_refresh_v1_map_position(
            now=dt_util.utcnow(),
            last_attempt=self._last_map_position_attempt,
            task_active=is_v1_task_active(
                state=status.state,
                in_cleaning=status.in_cleaning,
                in_returning=status.in_returning,
            ),
            is_official_cloud=self.is_official_cloud,
            options=self.config_entry.options,
        ):
            return
        if self._map_position_task is not None and not self._map_position_task.done():
            return

        self._last_map_position_attempt = dt_util.utcnow()
        self._map_position_task = self.config_entry.async_create_background_task(
            self.hass,
            self._async_update_map_position(),
            name=f"{DOMAIN}_map_position_{self.duid_slug}",
        )

    async def _async_update_map_position(self) -> None:
        """Read the map content so the vacuum position is current."""
        read = self._begin_live_map_read()
        try:
            trait = self.properties_api.map_content
            await trait.refresh()
        except (RoborockException, ValueError) as err:
            # A failed sample leaves the previous position in place; the age
            # check in `is_map_position_fresh` stops trusting it in time.
            _LOGGER.debug("Failed to refresh map position: %s", err)
        else:
            completed = self.last_map_position_update = dt_util.utcnow()
            self._observe_stuck_detection()
            self._publish_live_map(read, trait, completed)

    def _observe_stuck_detection(self) -> None:
        """Feed the freshly sampled position to the stuck detector.

        Runs only after a successful read, so a failed refresh cannot supply a
        repeated position and be mistaken for the robot standing still.
        """
        options = self._stuck_options
        if not options.enabled:
            return

        status = self.properties_api.status
        position = self.properties_api.map_content.map_data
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
        """Return the vacuum entity's real entity_id, if it is registered.

        The entity_id cannot be derived from the duid: it is generated from the
        device's name, so it may be renamed by the user. Reading it from the
        registry keeps the reported id one an automation can actually target --
        a guessed id would make `vacuum.stop` fail with nothing in the log.
        """
        registry = er.async_get(self.hass)
        for entry in er.async_entries_for_config_entry(
            registry, self.config_entry.entry_id
        ):
            if entry.domain == "vacuum":
                return entry.entity_id
        return None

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
        self.last_map_position_update = dt_util.utcnow()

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
        if not self.is_map_position_fresh():
            return ResolvedPosition(None, None, False, "sample_too_old")

        map_data = self.properties_api.map_content.map_data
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


async def _refresh_traits(traits: list[Any]) -> None:
    """Refresh a list of traits serially.

    We refresh traits serially to avoid overloading the cloud servers or device
    with requests. If any single trait fails to refresh, we stop the whole
    update process and raise UpdateFailed.
    """
    for trait in traits:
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
