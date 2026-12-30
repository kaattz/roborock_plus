"""The Roborock Plus component."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Mapping
import logging
from typing import Any

from roborock import (
    RoborockException,
    RoborockInvalidCredentials,
    RoborockInvalidUserAgreement,
    RoborockNoUserAgreement,
)
from roborock.data import UserData
from roborock.devices.device import RoborockDevice
from roborock.devices.device_manager import UserParams, create_device_manager
from roborock.map.map_parser import MapParserConfig
from roborock.mqtt.session import MqttSessionUnauthorized

from homeassistant.const import CONF_USERNAME, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_BASE_URL,
    CONF_SHOW_BACKGROUND,
    CONF_SHOW_ROOMS,
    CONF_SHOW_WALLS,
    CONF_USER_DATA,
    DEFAULT_DRAWABLES,
    DOMAIN,
    DRAWABLES,
    MAP_SCALE,
    PLATFORMS,
)
from .garage_binding_guard import binding_changes_control
from .garage_config import CONF_GARAGE_BINDINGS
from .coordinator import (
    RoborockB01Q7UpdateCoordinator,
    RoborockB01Q10UpdateCoordinator,
    RoborockConfigEntry,
    RoborockCoordinators,
    RoborockDataUpdateCoordinator,
    RoborockDataUpdateCoordinatorA01,
    RoborockDataUpdateCoordinatorB01,
    RoborockWashingMachineUpdateCoordinator,
    RoborockWetDryVacUpdateCoordinator,
)
from .models import get_device_info
from .panel import async_setup_panel
from .roborock_storage import CacheStore, async_cleanup_map_storage
from .services import async_setup_services
from .garage_runtime import async_setup_garages, INITIALIZED_KEY

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the component."""
    async_setup_services(hass)
    await async_setup_panel(hass)
    return True


LEGACY_GUARD_ENABLED = 'garage_guard_enabled'
LEGACY_GUARD_COVER = 'garage_door_entity_id'


async def _async_migrate_retired_guard(hass: HomeAssistant, entry: Any) -> None:
    """Move a retired flat-guard configuration onto the native bindings.

    Before the controller existed there was one flat pair of options,
    ``garage_guard_enabled`` / ``garage_door_entity_id``, consumed by a module
    that could only open and close the cover. That module is gone, so the keys
    must not linger: an Options page offering a control that does nothing is
    worse than no control at all.

    The migration copies only what the old pair actually expressed -- which cover
    was protected -- and writes the produced binding **disabled**. Evidence
    sources, travel times, settle windows and the handover acknowledgement were
    never part of the old configuration, so inventing them would assert safety
    facts nobody measured. The operator completes the binding in the UI.

    An existing enabled binding is never touched: it already carries a verified
    configuration.
    """
    options = dict(entry.options)
    if LEGACY_GUARD_ENABLED not in options and LEGACY_GUARD_COVER not in options:
        return

    enabled = options.get(LEGACY_GUARD_ENABLED) is True
    cover = options.get(LEGACY_GUARD_COVER)
    bindings = options.get(CONF_GARAGE_BINDINGS)
    bindings = dict(bindings) if isinstance(bindings, Mapping) else {}

    if enabled and isinstance(cover, str) and cover:
        migrated: dict[str, Any] = {}
        for duid, binding in bindings.items():
            if not isinstance(binding, Mapping):
                continue
            if binding.get('enabled') is True:
                # Already the owner of a real configuration; leave it alone.
                continue
            if binding.get('cover_entity_id') not in (None, cover):
                # A different door was configured later; the flat pair is stale.
                continue
            candidate = dict(binding)
            candidate['cover_entity_id'] = cover
            candidate['enabled'] = False
            migrated[duid] = candidate
        bindings.update(migrated)
        if migrated:
            _LOGGER.info(
                'Migrated the retired garage guard of %s to %s binding(s); '
                'open the options to complete and enable them',
                entry.entry_id, len(migrated))
        else:
            _LOGGER.info(
                'Retired garage guard of %s dropped: no binding needed migration',
                entry.entry_id)

    options.pop(LEGACY_GUARD_ENABLED, None)
    options.pop(LEGACY_GUARD_COVER, None)
    if bindings:
        options[CONF_GARAGE_BINDINGS] = bindings
    hass.config_entries.async_update_entry(entry, options=options)


async def async_setup_entry(hass: HomeAssistant, entry: RoborockConfigEntry) -> bool:
    """Set up Roborock Plus from a config entry."""
    await async_cleanup_map_storage(hass, entry.entry_id)
    await _async_migrate_retired_guard(hass, entry)

    user_data = UserData.from_dict(entry.data[CONF_USER_DATA])
    user_params = UserParams(
        username=entry.data[CONF_USERNAME],
        user_data=user_data,
        base_url=entry.data[CONF_BASE_URL],
    )
    cache = CacheStore(hass, entry.entry_id)
    try:
        device_manager = await create_device_manager(
            user_params,
            cache=cache,
            session=async_get_clientsession(hass),
            map_parser_config=MapParserConfig(
                drawables=[
                    drawable
                    for drawable, default_value in DEFAULT_DRAWABLES.items()
                    if entry.options.get(DRAWABLES, {}).get(drawable, default_value)
                ],
                show_background=entry.options.get(CONF_SHOW_BACKGROUND, False),
                show_rooms=entry.options.get(CONF_SHOW_ROOMS, True),
                show_walls=entry.options.get(CONF_SHOW_WALLS, True),
                map_scale=MAP_SCALE,
            ),
            mqtt_session_unauthorized_hook=lambda: entry.async_start_reauth(hass),
            prefer_cache=False,
        )
    except RoborockInvalidCredentials as err:
        raise ConfigEntryAuthFailed(
            "Invalid credentials",
            translation_domain=DOMAIN,
            translation_key="invalid_credentials",
        ) from err
    except RoborockInvalidUserAgreement as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="invalid_user_agreement",
        ) from err
    except RoborockNoUserAgreement as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="no_user_agreement",
        ) from err
    except MqttSessionUnauthorized as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="mqtt_unauthorized",
        ) from err
    except RoborockException as err:
        _LOGGER.debug("Failed to get Roborock home data: %s", err)
        raise ConfigEntryNotReady(
            "Failed to get Roborock home data",
            translation_domain=DOMAIN,
            translation_key="home_data_fail",
        ) from err

    shutdown_roborock = _shutdown_once(device_manager, cache)

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, shutdown_roborock)
    )
    entry.async_on_unload(shutdown_roborock)

    devices = await device_manager.get_devices()
    _LOGGER.debug("Device manager found %d devices", len(devices))

    # Register all discovered devices in the device registry so we can
    # check the disabled state before creating coordinators.
    device_registry = dr.async_get(hass)
    for device in devices:
        info = get_device_info(device)
        if isinstance(info, dict):  # Legacy DeviceInfo is a TypedDict.
            device_registry.async_get_or_create(config_entry_id=entry.entry_id, **info)
        else:
            device_registry.async_get_or_create_from_info(
                config_entry_id=entry.entry_id, device_info=info
            )

    enabled_devices = [
        device
        for device in devices
        if not _is_device_disabled(device_registry, entry.entry_id, device)
    ]
    _LOGGER.debug("%d of %d devices are enabled", len(enabled_devices), len(devices))

    coordinators = await asyncio.gather(
        *build_setup_functions(hass, entry, enabled_devices, user_data),
        return_exceptions=True,
    )
    for index, result in enumerate(coordinators):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, Exception):
            _LOGGER.warning(
                "Coordinator #%d failed to initialize (%s)", index + 1, type(result).__name__
            )
    v1_coords = [
        coord
        for coord in coordinators
        if isinstance(coord, RoborockDataUpdateCoordinator)
    ]
    a01_coords = [
        coord
        for coord in coordinators
        if isinstance(coord, RoborockDataUpdateCoordinatorA01)
    ]
    b01_q7_coords = [
        coord
        for coord in coordinators
        if isinstance(coord, RoborockB01Q7UpdateCoordinator)
    ]
    b01_q10_coords = [
        coord
        for coord in coordinators
        if isinstance(coord, RoborockB01Q10UpdateCoordinator)
    ]
    if (
        len(v1_coords) + len(a01_coords) + len(b01_q7_coords) + len(b01_q10_coords) == 0
        and enabled_devices
    ):
        raise ConfigEntryNotReady(
            "No devices were able to successfully setup",
            translation_domain=DOMAIN,
            translation_key="no_coordinators",
        )
    entry.runtime_data = RoborockCoordinators(
        v1_coords, a01_coords, b01_q7_coords, b01_q10_coords
    )

    await async_setup_garages(hass, entry)
    _watch_deferred_options(hass, entry)
    hass.data.setdefault('roborock_plus_options_snapshot', {})[entry.entry_id] = {
        key: value for key, value in entry.options.items() if key != INITIALIZED_KEY
    }
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _remove_stale_devices(hass, entry, devices)

    return True


def _is_device_disabled(
    device_registry: dr.DeviceRegistry,
    entry_id: str,
    device: RoborockDevice,
) -> bool:
    """Check if a device is disabled in the device registry.

    Looked up scoped to the config entry: identifiers are only unique per
    config entry, so an unscoped lookup would be ambiguous.
    """
    device_entry = device_registry.async_get_device_by_identifier(
        (DOMAIN, device.duid), entry_id
    )
    return device_entry is not None and device_entry.disabled


def _remove_stale_devices(
    hass: HomeAssistant,
    entry: RoborockConfigEntry,
    devices: list[RoborockDevice],
) -> None:
    device_map: dict[str, RoborockDevice] = {device.duid: device for device in devices}
    device_registry = dr.async_get(hass)
    device_entries = dr.async_entries_for_config_entry(
        device_registry, config_entry_id=entry.entry_id
    )
    for device in device_entries:
        # Remove any devices that are no longer in the account.
        # The API returns all devices, even if they are offline
        device_duids = {
            identifier[1].replace("_dock", "") for identifier in device.identifiers
        }
        if any(device_duid in device_map for device_duid in device_duids):
            continue
        _LOGGER.info(
            "Removing device: %s because it is no longer exists in your account",
            device.name,
        )
        # A device belongs to a single config entry now, so removing it from
        # the entry is no longer meaningful -- the device itself is removed.
        device_registry.async_remove_device(device.id)


async def async_migrate_entry(hass: HomeAssistant, entry: RoborockConfigEntry) -> bool:
    """Migrate old configuration entries to the new format."""
    _LOGGER.debug(
        "Migrating configuration from version %s.%s",
        entry.version,
        entry.minor_version,
    )
    if entry.version > 1:
        # Downgrade from future version
        return False

    # 1->2: Migrate from unique id as email address to unique id as rruid
    if entry.minor_version == 1:
        user_data = UserData.from_dict(entry.data[CONF_USER_DATA])
        _LOGGER.debug("Updating unique id to %s", user_data.rruid)
        hass.config_entries.async_update_entry(
            entry,
            unique_id=user_data.rruid,
            version=1,
            minor_version=2,
        )

    return True


def build_setup_functions(
    hass: HomeAssistant,
    entry: RoborockConfigEntry,
    devices: list[RoborockDevice],
    user_data: UserData,
) -> list[
    Coroutine[
        Any,
        Any,
        RoborockDataUpdateCoordinator
        | RoborockDataUpdateCoordinatorA01
        | RoborockDataUpdateCoordinatorB01
        | RoborockB01Q10UpdateCoordinator
        | None,
    ]
]:
    """Create a list of setup functions that can later be called asynchronously."""
    coordinators: list[
        RoborockDataUpdateCoordinator
        | RoborockDataUpdateCoordinatorA01
        | RoborockDataUpdateCoordinatorB01
        | RoborockB01Q10UpdateCoordinator
    ] = []
    for device in devices:
        _LOGGER.debug("Creating device %s: %s", device.name, device)
        if device.v1_properties is not None:
            coordinators.append(
                RoborockDataUpdateCoordinator(hass, entry, device, device.v1_properties)
            )
        elif device.dyad is not None:
            coordinators.append(
                RoborockWetDryVacUpdateCoordinator(hass, entry, device, device.dyad)
            )
        elif device.zeo is not None:
            coordinators.append(
                RoborockWashingMachineUpdateCoordinator(hass, entry, device, device.zeo)
            )
        elif device.b01_q7_properties is not None:
            coordinators.append(
                RoborockB01Q7UpdateCoordinator(
                    hass, entry, device, device.b01_q7_properties
                )
            )
        elif device.b01_q10_properties is not None:
            coordinators.append(
                RoborockB01Q10UpdateCoordinator(
                    hass, entry, device, device.b01_q10_properties
                )
            )
        else:
            _LOGGER.warning(
                "Not adding device %s because its protocol version %s or category %s is not supported",
                device.duid,
                device.device_info.pv,
                device.product.category.name,
            )

    return [setup_coordinator(coordinator) for coordinator in coordinators]


def _shutdown_once(device_manager, cache):
    """Share one shutdown even if HA stop overlaps an entry unload."""
    pending = None

    async def shutdown_roborock(_: Event | None = None) -> None:
        nonlocal pending
        if pending is None:
            pending = asyncio.gather(device_manager.close(), cache.flush())
        await asyncio.shield(pending)

    return shutdown_roborock


async def setup_coordinator(
    coordinator: RoborockDataUpdateCoordinator
    | RoborockDataUpdateCoordinatorA01
    | RoborockDataUpdateCoordinatorB01
    | RoborockB01Q10UpdateCoordinator,
) -> (
    RoborockDataUpdateCoordinator
    | RoborockDataUpdateCoordinatorA01
    | RoborockDataUpdateCoordinatorB01
    | RoborockB01Q10UpdateCoordinator
    | None
):
    """Set up a single coordinator."""
    try:
        await coordinator.async_config_entry_first_refresh()
    except (Exception, asyncio.CancelledError):
        await coordinator.async_shutdown()
        raise
    else:
        return coordinator


def _watch_deferred_options(hass: HomeAssistant, entry: RoborockConfigEntry) -> None:
    """Reconsider saved options after existing garage activity publishes a change."""
    data = entry.runtime_data
    runtimes = [c.garage_runtime for c in data.v1 if getattr(c, 'garage_runtime', None) is not None]
    pending_check: asyncio.Handle | None = None

    def check_idle() -> None:
        nonlocal pending_check
        pending_check = None
        if data.options_reload_pending and not any(rt.owns_garage_work() for rt in runtimes):
            # The listener rechecks all owners and revokes synchronously before reload.
            hass.async_create_task(_async_options_updated(hass, entry))

    def on_update() -> None:
        nonlocal pending_check
        if data.options_reload_pending and pending_check is None:
            # The last publish happens inside the sequence's finally block.
            # Let its task finish and its lock release before testing for idle.
            pending_check = hass.loop.call_soon(check_idle)

    def cancel_check() -> None:
        if pending_check is not None:
            pending_check.cancel()

    for runtime in runtimes:
        entry.async_on_unload(runtime.add_listener(on_update))
    entry.async_on_unload(cancel_check)


async def _async_options_updated(hass: HomeAssistant, entry: RoborockConfigEntry) -> None:
    """Keep a running garage monitor when only ordinary settings change."""
    current = {key: value for key, value in entry.options.items() if key != INITIALIZED_KEY}
    snapshots = hass.data.setdefault('roborock_plus_options_snapshot', {})
    previous = snapshots.get(entry.entry_id)
    data = getattr(entry, 'runtime_data', None)
    if data is not None:
        data.options_reload_pending = False
    if previous == current:
        return
    coordinators = getattr(data, 'v1', ())
    binding_changed = binding_changes_control(
        (previous or {}).get(CONF_GARAGE_BINDINGS, {}), current.get(CONF_GARAGE_BINDINGS, {})
    )
    transition = hass.data.get("roborock_plus_exit_reload", {}).pop(entry.entry_id, None)
    if transition is not None:
        duid, old, expected, committed = transition
        if not await committed:
            return
    elif previous is not None and not binding_changed:
        # Draft-only edits do not require a reload, even if a sibling is busy.
        # A simultaneous change to ordinary settings follows normal deferral.
        if ({k: v for k, v in previous.items() if k != CONF_GARAGE_BINDINGS}
                == {k: v for k, v in current.items() if k != CONF_GARAGE_BINDINGS}):
            snapshots[entry.entry_id] = current
            return
    if (transition is None and previous is not None and not binding_changed
            and any(runtime.owns_garage_work() for c in coordinators
                    if (runtime := getattr(c, 'garage_runtime', None)) is not None)):
        data.options_reload_pending = True
        return
    snapshots[entry.entry_id] = current
    # Revoke synchronously before reload yields: changing back cannot revive
    # coordinates or permissions belonging to the old configuration.
    for coordinator in coordinators:
        external = (binding_changed and transition is None
                    and getattr(coordinator, 'garage_setup_error', None) != 'garage_reload_blocked')
        if binding_changed:
            coordinator.garage_setup_error = 'garage_reload_blocked'
        if (candidates := getattr(coordinator, 'door_sweep_candidates', None)) is not None:
            candidates.begin()
        if (runtime := getattr(coordinator, 'garage_runtime', None)) is not None:
            if binding_changed:
                try:
                    runtime.publish()
                except Exception:
                    _LOGGER.exception("Failed to publish garage reload block")
            runtime.shutdown()
            if external:
                runtime.notify('garage_reload_blocked')
    if transition is None:
        success = False
        try:
            success = await hass.config_entries.async_reload(entry.entry_id)
        finally:
            if binding_changed and success is not True:
                for coordinator in coordinators:
                    if (runtime := getattr(coordinator, 'garage_runtime', None)) is not None:
                        runtime.notify('garage_reload_blocked')
                    elif getattr(coordinator, 'duid', None) in current.get(CONF_GARAGE_BINDINGS, {}):
                        hass.bus.async_fire('roborock_plus_garage_issue', {
                            'reason': 'garage_reload_blocked', 'phase': 'blocked', 'active': True,
                            'previous_phase': None,
                            'cover_entity_id': current[CONF_GARAGE_BINDINGS][coordinator.duid].get('cover_entity_id'),
                            'vacuum_entity_id': getattr(coordinator, 'garage_vacuum_entity_id', None),
                        })
        return

    # Only this exact options change may hand off the in-memory review. A
    # failed/cancelled reload, another update or process restart grants nothing.
    restored = False
    try:
        original = any(getattr(c, "garage_runtime", None) is old for c in coordinators)
        success = await hass.config_entries.async_reload(entry.entry_id)
        latest = {key: value for key, value in entry.options.items() if key != INITIALIZED_KEY}
        if not original or success is not True or expected != current or latest != expected:
            return
        for coordinator in getattr(getattr(entry, "runtime_data", None), "v1", ()):
            new = getattr(coordinator, "garage_runtime", None)
            if coordinator.duid == duid and new is not None and new is not old:
                new.finish_exit_reload(old)
                restored = True
                return
    finally:
        if not restored:
            old.notify("exit_reload_failed")


async def async_unload_entry(hass: HomeAssistant, entry: RoborockConfigEntry) -> bool:
    """Handle removal of an entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.get("roborock_plus_options_snapshot", {}).pop(entry.entry_id, None)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: RoborockConfigEntry) -> None:
    """Handle removal of an entry."""
    store = CacheStore(hass, entry.entry_id)
    await store.async_remove()
