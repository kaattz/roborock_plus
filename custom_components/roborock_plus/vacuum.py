"""Support for Roborock vacuum class."""

import logging
from typing import Any

from roborock.data import RoborockStateCode, SCWindMapping, WorkStatusMapping
from roborock.data.b01_q10.b01_q10_code_mappings import (
    B01_Q10_DP,
    YXDeviceState,
    YXFanLevel,
)
from roborock.exceptions import RoborockException
from roborock.roborock_typing import RoborockCommand
from vacuum_map_parser_base.map_data import Point

from homeassistant.components.vacuum import (
    Segment,
    StateVacuumEntity,
    VacuumActivity,
    VacuumEntityFeature,
)
from homeassistant.core import HomeAssistant, ServiceResponse, callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceNotSupported,
    ServiceValidationError,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import slugify

from .const import DOMAIN
from .coordinator import (
    RoborockB01Q7UpdateCoordinator,
    RoborockB01Q10UpdateCoordinator,
    RoborockConfigEntry,
    RoborockDataUpdateCoordinator,
)
from .entity import (
    RoborockCoordinatedEntityB01Q7,
    RoborockCoordinatedEntityB01Q10,
    RoborockCoordinatedEntityV1,
    RoborockEntityV1,
)
from .clean_command_watch import async_watch_clean_command_started
from .garage_commands import command_value, should_guard_clean_command
from .garage_door import GarageControlError
from .garage_runtime import configured as is_garage_configured, command_name
from .resume_logic import (
    select_resume_command,
    select_resume_command_for_clean_command,
    select_resume_command_from_status,
    select_start_or_resume_command,
)
from .safe_zone import SafeZone, suggest_safe_zone
from .safe_zone_store import get_safe_zone_store
from .door_sweep_context import build_preview, read_dock_position, validate_confirmation
from .door_sweep_store import get_door_sweep_store

_LOGGER = logging.getLogger(__name__)


def _safe_zone_to_display_rect(zone: SafeZone, image_meta: Any) -> dict[str, float]:
    """Convert a map-coordinate safe zone into image display coordinates."""
    top_left = Point(zone.min_x, zone.min_y).to_img(image_meta.dimensions)
    bottom_right = Point(zone.max_x, zone.max_y).to_img(image_meta.dimensions)
    return {
        "x": min(top_left.x, bottom_right.x),
        "y": min(top_left.y, bottom_right.y),
        "width": abs(bottom_right.x - top_left.x),
        "height": abs(bottom_right.y - top_left.y),
    }

STATE_CODE_TO_STATE = {
    RoborockStateCode.starting: VacuumActivity.IDLE,  # "Starting"
    RoborockStateCode.attaching_the_mop: VacuumActivity.DOCKED,  # "Attaching the mop"
    RoborockStateCode.charger_disconnected: VacuumActivity.IDLE,  # "Charger disconnected"
    RoborockStateCode.idle: VacuumActivity.IDLE,  # "Idle"
    RoborockStateCode.remote_control_active: VacuumActivity.CLEANING,  # "Remote control active"
    RoborockStateCode.cleaning: VacuumActivity.CLEANING,  # "Cleaning"
    RoborockStateCode.detaching_the_mop: VacuumActivity.DOCKED,  # "Detaching the mop"
    RoborockStateCode.returning_home: VacuumActivity.RETURNING,  # "Returning home"
    RoborockStateCode.manual_mode: VacuumActivity.CLEANING,  # "Manual mode"
    RoborockStateCode.charging: VacuumActivity.DOCKED,  # "Charging"
    RoborockStateCode.charging_problem: VacuumActivity.ERROR,  # "Charging problem"
    RoborockStateCode.paused: VacuumActivity.PAUSED,  # "Paused"
    RoborockStateCode.spot_cleaning: VacuumActivity.CLEANING,  # "Spot cleaning"
    RoborockStateCode.error: VacuumActivity.ERROR,  # "Error"
    RoborockStateCode.shutting_down: VacuumActivity.IDLE,  # "Shutting down"
    RoborockStateCode.updating: VacuumActivity.DOCKED,  # "Updating"
    RoborockStateCode.docking: VacuumActivity.RETURNING,  # "Docking"
    RoborockStateCode.going_to_target: VacuumActivity.CLEANING,  # "Going to target"
    RoborockStateCode.zoned_cleaning: VacuumActivity.CLEANING,  # "Zoned cleaning"
    RoborockStateCode.segment_cleaning: VacuumActivity.CLEANING,  # "Segment cleaning"
    RoborockStateCode.emptying_the_bin: VacuumActivity.DOCKED,  # "Emptying the bin" on s7+
    RoborockStateCode.washing_the_mop: VacuumActivity.DOCKED,  # "Washing the mop" on s7maxV
    RoborockStateCode.going_to_wash_the_mop: VacuumActivity.RETURNING,  # "Going to wash the mop" on s7maxV
    RoborockStateCode.charging_complete: VacuumActivity.DOCKED,  # "Charging complete"
    RoborockStateCode.device_offline: VacuumActivity.ERROR,  # "Device offline"
}

Q7_STATE_CODE_TO_STATE = {
    WorkStatusMapping.SLEEPING: VacuumActivity.IDLE,
    WorkStatusMapping.WAITING_FOR_ORDERS: VacuumActivity.IDLE,
    WorkStatusMapping.PAUSED: VacuumActivity.PAUSED,
    WorkStatusMapping.DOCKING: VacuumActivity.RETURNING,
    WorkStatusMapping.CHARGING: VacuumActivity.DOCKED,
    WorkStatusMapping.SWEEP_MOPING: VacuumActivity.CLEANING,
    WorkStatusMapping.SWEEP_MOPING_2: VacuumActivity.CLEANING,
    WorkStatusMapping.MOPING: VacuumActivity.CLEANING,
    WorkStatusMapping.UPDATING: VacuumActivity.DOCKED,
    WorkStatusMapping.MOP_CLEANING: VacuumActivity.DOCKED,
    WorkStatusMapping.MOP_AIRDRYING: VacuumActivity.DOCKED,
}

Q10_STATE_CODE_TO_STATE = {
    YXDeviceState.SLEEPING: VacuumActivity.IDLE,
    YXDeviceState.IDLE: VacuumActivity.IDLE,
    YXDeviceState.CLEANING: VacuumActivity.CLEANING,
    YXDeviceState.RETURNING_HOME: VacuumActivity.RETURNING,
    YXDeviceState.REMOTE_CONTROL_ACTIVE: VacuumActivity.CLEANING,
    YXDeviceState.CHARGING: VacuumActivity.DOCKED,
    YXDeviceState.PAUSED: VacuumActivity.PAUSED,
    YXDeviceState.ERROR: VacuumActivity.ERROR,
    YXDeviceState.UPDATING: VacuumActivity.DOCKED,
    YXDeviceState.EMPTYING_THE_BIN: VacuumActivity.DOCKED,
    YXDeviceState.MAPPING: VacuumActivity.CLEANING,
    YXDeviceState.RELOCATING: VacuumActivity.CLEANING,
    YXDeviceState.SWEEPING: VacuumActivity.CLEANING,
    YXDeviceState.MOPPING: VacuumActivity.CLEANING,
    YXDeviceState.SWEEP_AND_MOP: VacuumActivity.CLEANING,
    YXDeviceState.TRANSITIONING: VacuumActivity.CLEANING,
    YXDeviceState.WAITING_TO_CHARGE: VacuumActivity.DOCKED,
}

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: RoborockConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Roborock sensor."""
    async_add_entities(
        RoborockVacuum(coordinator) for coordinator in config_entry.runtime_data.v1
    )
    async_add_entities(
        RoborockQ7Vacuum(coordinator)
        for coordinator in config_entry.runtime_data.b01_q7
    )
    async_add_entities(
        RoborockQ10Vacuum(coordinator)
        for coordinator in config_entry.runtime_data.b01_q10
    )


class RoborockVacuum(RoborockCoordinatedEntityV1, StateVacuumEntity):
    """General Representation of a Roborock vacuum."""

    _attr_supported_features = (
        VacuumEntityFeature.PAUSE
        | VacuumEntityFeature.STOP
        | VacuumEntityFeature.RETURN_HOME
        | VacuumEntityFeature.FAN_SPEED
        | VacuumEntityFeature.SEND_COMMAND
        | VacuumEntityFeature.LOCATE
        | VacuumEntityFeature.CLEAN_SPOT
        | VacuumEntityFeature.STATE
        | VacuumEntityFeature.START
        | VacuumEntityFeature.CLEAN_AREA
    )
    _attr_translation_key = DOMAIN
    _attr_name = None

    def __init__(
        self,
        coordinator: RoborockDataUpdateCoordinator,
    ) -> None:
        """Initialize a vacuum."""
        StateVacuumEntity.__init__(self)
        RoborockCoordinatedEntityV1.__init__(
            self,
            coordinator.duid_slug,
            coordinator,
        )
        self._status_trait = coordinator.properties_api.status
        self._home_trait = coordinator.properties_api.home
        self._maps_trait = coordinator.properties_api.maps

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Report the same exit target and permission as the Zones editor."""
        from .safe_zone_editor import exit_clearance_for

        return {**(super().extra_state_attributes or {}), 'exit_clearance': exit_clearance_for(self.coordinator)}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.display_status.add_update_listener(self.async_write_ha_state)
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator.

        Creates a repair issue when the vacuum reports different segments than
        what was available when the area mapping was last configured.
        """
        super()._handle_coordinator_update()
        last_seen = self.last_seen_segments
        if last_seen is None:
            # No area mapping has been configured yet; nothing to check.
            return
        current_ids = {
            f"{map_flag}_{room.segment_id}"
            for map_flag, map_info in (self._home_trait.home_map_info or {}).items()
            for room in map_info.rooms
        }
        if current_ids != {seg.id for seg in last_seen}:
            self.async_create_segments_issue()

    @property
    def fan_speed_list(self) -> list[str]:
        """Get the list of available fan speeds."""
        if self.coordinator.data is None:
            return []
        return [mode.value for mode in self._status_trait.fan_speed_options]

    @property
    def activity(self) -> VacuumActivity | None:
        """Return the status of the vacuum cleaner."""
        if self.coordinator.data is None:
            return None
        state = self.coordinator.display_status.state
        return STATE_CODE_TO_STATE.get(state) if state is not None else None

    @property
    def fan_speed(self) -> str | None:
        """Return the fan speed of the vacuum cleaner."""
        if self.coordinator.data is None:
            return None
        return self._status_trait.fan_speed_name

    async def send(
        self, command: RoborockCommand | str,
        params: dict[str, Any] | list[Any] | int | None = None,
    ) -> dict:
        """Route every V1 transport entry through the opted-in garage owner."""
        async def dispatch() -> dict:
            if command_name(command) != "get_map_v1":
                return await super(RoborockVacuum, self).send(command, params)
            from .v1_map_access import service_map_slot

            # The usual coordinated send also refreshes HA. Release the map
            # slot first so that refresh can schedule its own position read.
            async with service_map_slot(self.coordinator) as available:
                if not available:
                    raise HomeAssistantError(translation_domain=DOMAIN, translation_key="map_failure")
                response = await RoborockEntityV1.send(self, command, params)
            await self.coordinator.async_refresh()
            return response

        try:
            runtime = getattr(self.coordinator, 'garage_runtime', None)
            error = getattr(self.coordinator, 'garage_setup_error', None)
            if error or is_garage_configured(self.coordinator) or runtime is not None:
                if error or runtime is None or getattr(runtime, '_closed', False):
                    if command_name(command) in ('app_stop', 'app_pause'):
                        return await dispatch()
                    raise GarageControlError(error or 'session_recovery_required')
                self.coordinator.garage_vacuum_entity_id = getattr(self, 'entity_id', None)
                return await runtime.async_send(command, dispatch)
        except GarageControlError as err:
            if err.reason in ("door_reference_review_required", "dock_reference_drift"):
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key=err.reason) from err
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key='garage_control_error',
                translation_placeholders={'reason': err.reason},
            ) from err
        return await dispatch()

    async def async_start_garage_cleaning_stage(
        self, stage: dict[str, Any], previous_receipt: dict[str, Any] | None = None,
        timeout_minutes: float | None = None,
    ) -> ServiceResponse:
        """Run one protected stage and wait for its real outcome.

        The call blocks until the stage finishes, so the response *is* the result.
        ``timeout_minutes`` bounds the wait; without it the binding's configured
        default applies.
        """
        runtime = getattr(self.coordinator, 'garage_runtime', None)
        try:
            if runtime is None or getattr(self.coordinator, 'garage_setup_error', None) or getattr(runtime, '_closed', False):
                raise GarageControlError(getattr(self.coordinator, 'garage_setup_error', None) or 'garage_not_configured')
            effective = dict(stage)
            if timeout_minutes is not None:
                effective['timeout_minutes'] = timeout_minutes
            return await runtime.async_start_stage(
                effective,
                lambda command, params: super(RoborockVacuum, self).send(command, params),
                previous_receipt=previous_receipt,
            )
        except GarageControlError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key='garage_control_error',
                translation_placeholders={'reason': err.reason},
            ) from err
        except HomeAssistantError:
            raise
        except Exception as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key='garage_control_error',
                translation_placeholders={'reason': f'command_failed: {type(err).__name__}: {err}'},
            ) from err

    async def async_request_garage_close(self) -> None:
        """Request closure through the same robot and household safety gates."""
        runtime = getattr(self.coordinator, 'garage_runtime', None)
        try:
            if runtime is None or getattr(self.coordinator, 'garage_setup_error', None) or getattr(runtime, '_closed', False):
                raise GarageControlError(getattr(self.coordinator, 'garage_setup_error', None) or 'garage_not_configured')
            await runtime.async_request_close()
        except GarageControlError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key='garage_control_error',
                translation_placeholders={'reason': err.reason},
            ) from err

    async def async_request_garage_open(self) -> None:
        """Request passage through the same robot and door evidence gates."""
        runtime = getattr(self.coordinator, 'garage_runtime', None)
        try:
            if runtime is None or getattr(self.coordinator, 'garage_setup_error', None) or getattr(runtime, '_closed', False):
                raise GarageControlError(getattr(self.coordinator, 'garage_setup_error', None) or 'garage_not_configured')
            await runtime.async_request_open()
        except GarageControlError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key='garage_control_error',
                translation_placeholders={'reason': err.reason},
            ) from err

    async def async_reset_garage_control(self) -> None:
        """Reconcile controller facts without issuing a hardware action."""
        runtime = getattr(self.coordinator, 'garage_runtime', None)
        try:
            if runtime is None or getattr(self.coordinator, 'garage_setup_error', None) or getattr(runtime, '_closed', False):
                raise GarageControlError(getattr(self.coordinator, 'garage_setup_error', None) or 'garage_not_configured')
            runtime.reset(recover=True)
        except GarageControlError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key='garage_control_error',
                translation_placeholders={'reason': err.reason},
            ) from err

    async def async_start(self) -> None:
        """Start the vacuum."""
        command = select_start_or_resume_command(
            in_returning=None if self.coordinator.data is None else self._status_trait.in_returning,
            in_cleaning=None if self.coordinator.data is None else self._status_trait.in_cleaning,
            state=None if self.coordinator.data is None else self._status_trait.state,
            fallback_command=self.coordinator.last_resume_command,
        )
        await self._async_guard_clean_command(command)
        await self.send(command)
        self._watch_clean_command(command)

    async def async_resume_task(self) -> None:
        """Resume the active task."""
        command = select_resume_command(
            in_returning=None if self.coordinator.data is None else self._status_trait.in_returning,
            in_cleaning=None if self.coordinator.data is None else self._status_trait.in_cleaning,
            state=None if self.coordinator.data is None else self._status_trait.state,
            fallback_command=self.coordinator.last_resume_command,
        )
        if command is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="resume_not_available",
            )
        await self.send(command)
        self.coordinator.last_resume_command = None

    async def async_pause(self) -> None:
        """Pause the vacuum."""
        resume_command = select_resume_command_from_status(
            state=None if self.coordinator.data is None else self._status_trait.state,
            in_returning=None if self.coordinator.data is None else self._status_trait.in_returning,
            in_cleaning=None if self.coordinator.data is None else self._status_trait.in_cleaning,
        )
        if resume_command is not None:
            self.coordinator.last_resume_command = resume_command
        await self.send(RoborockCommand.APP_PAUSE)

    async def async_stop(self, **kwargs: Any) -> None:
        """Stop the vacuum."""
        await self.send(RoborockCommand.APP_STOP)

    async def async_return_to_base(self, **kwargs: Any) -> None:
        """Send vacuum back to base."""
        await self.send(RoborockCommand.APP_CHARGE)

    async def async_clean_spot(self, **kwargs: Any) -> None:
        """Spot clean."""
        # Spot cleaning sends the robot out of its dock just like the other
        # clean commands, so it needs the same door guard. It was the one entry
        # point that bypassed it: `send` was called directly, so a spot clean
        # started with the cabinet door still shut.
        await self._async_guard_clean_command(RoborockCommand.APP_SPOT)
        await self.send(RoborockCommand.APP_SPOT)
        self._watch_clean_command(RoborockCommand.APP_SPOT)

    async def async_locate(self, **kwargs: Any) -> None:
        """Locate vacuum."""
        await self.send(RoborockCommand.FIND_ME)

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        """Set vacuum fan speed."""
        if self.coordinator.data is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="update_options_failed",
            )
        code_mapping = {v: k for k, v in self._status_trait.fan_speed_mapping.items()}
        if (fan_speed_code := code_mapping.get(fan_speed)) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_fan_speed",
                translation_placeholders={
                    "fan_speed": fan_speed,
                },
            )
        await self.send(RoborockCommand.SET_CUSTOM_MODE, [fan_speed_code])

    async def async_set_vacuum_goto_position(self, x: int, y: int) -> None:
        """Send vacuum to a specific target point."""
        # Goto also drives the robot out of its dock, so it needs the same door
        # guard as the clean commands. Nothing in this installation uses it
        # today; guarding it keeps a future automation from starting a move
        # into a shut door.
        await self._async_guard_clean_command(RoborockCommand.APP_GOTO_TARGET)
        await self.send(RoborockCommand.APP_GOTO_TARGET, [x, y])

    async def async_get_segments(self) -> list[Segment]:
        """Get the segments that can be cleaned."""
        home_map_info = self._home_trait.home_map_info
        if not home_map_info:
            return []
        return [
            Segment(
                id=f"{map_flag}_{room.segment_id}",
                name=room.name,
                group=map_info.name,
            )
            for map_flag, map_info in home_map_info.items()
            for room in map_info.rooms
        ]

    async def async_clean_segments(self, segment_ids: list[str], **kwargs: Any) -> None:
        """Clean the specified segments."""
        parsed: list[tuple[int, int]] = []
        for seg_id in segment_ids:
            map_flag_str, room_id_str = seg_id.split("_", maxsplit=1)
            parsed.append((int(map_flag_str), int(room_id_str)))

        # Segments from other maps are silently ignored; only segments
        # belonging to the currently active map are cleaned.
        current_map = self._maps_trait.current_map
        current_map_segments = [
            seg_id for map_flag, seg_id in parsed if map_flag == current_map
        ]
        if not current_map_segments:
            return

        await self._async_guard_clean_command(RoborockCommand.APP_SEGMENT_CLEAN)
        await self.send(
            RoborockCommand.APP_SEGMENT_CLEAN,
            [{"segments": current_map_segments}],
        )
        self._watch_clean_command(RoborockCommand.APP_SEGMENT_CLEAN)

    async def async_send_command(
        self,
        command: str,
        params: dict[str, Any] | list[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Send a command to a vacuum cleaner."""
        await self._async_guard_clean_command(command)
        await self.send(command, params)
        self._watch_clean_command(command)

    def _watch_clean_command(self, command: RoborockCommand | str) -> None:
        """Report a guarded clean command that never starts a task.

        The command call succeeds as soon as the server accepts it, so a
        routine that fails afterwards leaves the door open with nothing
        running. Watching here covers every entry point that goes through the
        guard, rather than only the routine buttons.
        """
        if not should_guard_clean_command(command):
            return
        async_watch_clean_command_started(
            self.hass,
            self.coordinator,
            command_value(command),
            entity_id=self.entity_id,
        )

    async def _async_guard_clean_command(
        self,
        command: RoborockCommand | str,
    ) -> None:
        """Remember the resume command a clean command implies.

        The door is no longer touched here. Every cover movement now goes through
        the native controller, which knows the task state and the robot's
        position; the old flat guard could only move the door and could not tell
        a fresh clean from a wash-and-resume.
        """
        if should_guard_clean_command(command):
            if resume_command := select_resume_command_for_clean_command(command):
                self.coordinator.last_resume_command = resume_command

    async def get_maps(self) -> ServiceResponse:
        """Get map information such as map id and room ids."""
        home_trait = self.coordinator.properties_api.home
        return {
            "maps": [
                {
                    "flag": vacuum_map.map_flag,
                    "name": vacuum_map.name,
                    "rooms": {
                        # JsonValueType does not accept a int as a key - was not a
                        # issue with previous asdict() implementation.
                        room.segment_id: room.name  # type: ignore[misc]
                        for room in vacuum_map.rooms
                    },
                }
                for vacuum_map in (home_trait.home_map_info or {}).values()
            ]
        }

    async def get_vacuum_current_position(self) -> ServiceResponse:
        """Get the current position of the vacuum from the map.

        The device can refuse or time out on a map read while it is busy, so
        fall back to the position the coordinator last sampled rather than
        failing outright.

        `stale` reports whether the answer is safe to act on, not merely
        whether the read succeeded. A docked robot is resolved against the
        map's charger marker, because the map payload can keep returning an
        earlier task's position for hours -- which is how a parked robot came
        to be reported in the living room while standing in the danger zone.
        """
        from .v1_map_access import position_content

        map_content_trait = self.coordinator.properties_api.map_content
        refreshed = await self._async_try_refresh_map_content(map_content_trait)
        if refreshed:
            self.coordinator.note_map_position_sample()
        map_data = position_content(self.coordinator).map_data
        if map_data is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="map_failure",
            )

        resolved = self.coordinator.resolve_vacuum_position()
        if not resolved.trusted or resolved.x is None or resolved.y is None:
            # A read that fails while the cached sample has aged out is an
            # ordinary event during a clean, not an error: the poll cadence
            # (5s) is shorter than a map read takes (measured median 6s, often
            # 11s), so the sample expires before its replacement lands. This is
            # an informational query, so answer with the last position the map
            # carried and mark it stale. Raising here made the service return
            # HTTP 500 during every clean.
            #
            # The safety entities are unaffected: they read `resolved.trusted`
            # directly and still refuse, so this cannot close a door on a stale
            # reading.
            fallback = None if map_data is None else map_data.vacuum_position
            if resolved.reason != "sample_too_old" or fallback is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="position_not_found",
                )
            return {
                "x": fallback.x,
                "y": fallback.y,
                "stale": True,
                "position_source": resolved.reason,
                "from_dock": False,
                "map_read_succeeded": refreshed,
            }

        return {
            "x": resolved.x,
            "y": resolved.y,
            # `stale` means the answer did not come from a fresh reading of the
            # robot's own location: either the read failed, or a docked robot's
            # position was replaced by the charger marker because the payload
            # still described an earlier task. The value is trustworthy either
            # way (otherwise this raises); `position_source` says which case.
            "stale": (not refreshed) or resolved.from_dock,
            "position_source": resolved.reason,
            "from_dock": resolved.from_dock,
            "map_read_succeeded": refreshed,
        }

    async def _async_try_refresh_map_content(self, map_content_trait: Any) -> bool:
        """Refresh the map content, keeping cached data if the device refuses.

        The vacuum rejects or times out on map reads while it is busy, so a
        failed read is not an error the caller has to surface.
        """
        from .v1_map_access import map_reserved, service_map_slot

        try:
            async with service_map_slot(self.coordinator) as available:
                if not available:
                    return False
                await map_content_trait.refresh()
        except (RoborockException, ValueError) as err:
            _LOGGER.debug("Keeping cached map content: %s", err)
            return False
        return not map_reserved(self.coordinator)

    async def get_dock_position(self) -> ServiceResponse:
        """Get the real marker in the currently loaded map, never a default."""
        dock = read_dock_position(self.coordinator.properties_api.map_content.map_data)
        if dock is None:
            raise HomeAssistantError('dock_position_unavailable')
        return dock

    async def get_safe_zone(self) -> ServiceResponse:
        """Get the currently configured safe zone."""
        if stored := await get_safe_zone_store(self.hass).async_get(self.coordinator.duid):
            return {"configured": True, **stored.zone.as_dict()}
        return {"configured": False}

    async def get_safe_zone_suggestion(
        self,
        cabinet_direction: str,
        safe_distance_front: int,
        safe_half_width: int,
        close_margin: int,
    ) -> ServiceResponse:
        """Get a suggested safe zone from dock-relative geometry."""
        from .v1_map_access import service_map_slot

        map_content_trait = self.coordinator.properties_api.map_content
        try:
            async with service_map_slot(self.coordinator) as available:
                if available:
                    await map_content_trait.refresh()
        except (RoborockException, ValueError) as err:
            _LOGGER.debug(
                "Safe-zone suggestion map refresh failed for %s: %s",
                self.entity_id, err,
            )
        dock = await self.get_dock_position()
        zone = suggest_safe_zone(
            dock_x=dock['x'],
            dock_y=dock['y'],
            cabinet_direction=cabinet_direction,
            safe_distance_front=safe_distance_front,
            safe_half_width=safe_half_width,
            close_margin=close_margin,
        )
        result: dict[str, Any] = {
            "dock_x": dock['x'],
            "dock_y": dock['y'],
            **zone.as_dict(),
        }
        if (
            map_content_trait.map_data is not None
            and map_content_trait.map_data.image is not None
        ):
            result["display_rect"] = _safe_zone_to_display_rect(
                zone, map_content_trait.map_data.image
            )
            result["debug"] = {
                "has_map_data": True,
                "has_image": True,
                "image_meta": map_content_trait.map_data.image.as_dict(),
                "calibration_points": map_content_trait.map_data.calibration(),
            }
        else:
            result["debug"] = {
                "has_map_data": map_content_trait.map_data is not None,
                "has_image": (
                    map_content_trait.map_data is not None
                    and map_content_trait.map_data.image is not None
                ),
            }
        _LOGGER.debug(
            "Safe-zone suggestion for %s: %s",
            self.entity_id,
            result,
        )
        return result

    async def get_safe_zone_editor_context(self, *, prepare_candidate: bool = True) -> ServiceResponse:
        """Get all frontend editor context in one response.

        The map/home reads below are best-effort: the device refuses or times
        out on map requests while it is busy (for example mid-clean), and the
        editor is far more useful with the last known map than with a 500. Only
        a completely unknown map is treated as an error.
        """
        from .door_sweep_candidate import (
            async_prepare_candidate,
            async_read_entity_status,
            get_candidates,
            placement_suggestion,
        )
        from .safe_zone_editor import exit_clearance_for
        from .v1_map_access import map_reserved, position_content, service_map_slot
        from .v1_position_trust import ResolvedPosition

        candidates = get_candidates(self.coordinator)
        generation = candidates.begin() if prepare_candidate else None
        home_read_succeeded = False
        map_before = None
        try:
            if not map_reserved(self.coordinator):
                await async_read_entity_status(self)
                map_before = self._status_trait.current_map
        except (RoborockException, ValueError) as err:
            _LOGGER.debug("Editor initial status read failed for %s: %s", self.entity_id, err)

        map_content_trait = self.coordinator.properties_api.map_content
        map_read_succeeded = await self._async_try_refresh_map_content(map_content_trait)
        if map_read_succeeded:
            self.coordinator.note_map_position_sample()
        try:
            # Initial discovery switches through every floor. A preview is not
            # permission to load maps, so only refresh an already discovered home.
            # Home.refresh also reads map_content and saves that response under
            # its floor. Run it LAST: another map read here would leave home at A
            # and map_content at B, defeating the raw-response guard below.
            if map_before is not None and getattr(self._home_trait, '_discovery_completed', False) is True:
                async with service_map_slot(self.coordinator) as available:
                    if available:
                        await self._home_trait.refresh()
                        home_read_succeeded = True
        except (RoborockException, ValueError) as err:
            _LOGGER.debug(
                "Falling back to cached home data for %s: %s", self.entity_id, err
            )
        map_after = None
        try:
            if not map_reserved(self.coordinator):
                await async_read_entity_status(self)
                map_after = self._status_trait.current_map
        except (RoborockException, ValueError):
            pass  # Browsing cached content is allowed; confirmation is not.

        current_map = self._home_trait.current_map_data
        if current_map is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="map_failure",
            )

        entity_registry = er.async_get(self.hass)
        current_map_name = current_map.name or f"Map {current_map.map_flag}"
        current_map_slug = slugify(current_map_name)
        vacuum_object_id = self.entity_id.split(".", maxsplit=1)[1]
        vacuum_entry = entity_registry.async_get(self.entity_id)
        expected_unique_id = f"{self.coordinator.duid_slug}_map_{current_map_name}"
        image_entity_id = entity_registry.async_get_entity_id(
            "image", DOMAIN, expected_unique_id
        )
        exact_image_entity_id = image_entity_id
        image_entries = []
        if image_entity_id is None:
            image_entries = [
                entry
                for entry in er.async_entries_for_config_entry(
                    entity_registry, self.coordinator.config_entry.entry_id
                )
                if entry.domain == "image"
                and entry.unique_id.startswith(f"{self.coordinator.duid_slug}_map_")
            ]
            for entry in image_entries:
                if entry.entity_id.endswith(current_map_slug):
                    image_entity_id = entry.entity_id
                    break
                if entry.original_name and slugify(entry.original_name) == current_map_slug:
                    image_entity_id = entry.entity_id
                    break
            if image_entity_id is None and len(image_entries) == 1:
                image_entity_id = image_entries[0].entity_id

        if image_entity_id is None and vacuum_entry and vacuum_entry.device_id:
            device_image_entries = [
                entry
                for entry in entity_registry.entities.values()
                if entry.domain == "image" and entry.device_id == vacuum_entry.device_id
            ]
            image_entries.extend(
                entry for entry in device_image_entries if entry not in image_entries
            )
            for entry in device_image_entries:
                if entry.entity_id.endswith(current_map_slug):
                    image_entity_id = entry.entity_id
                    break
                if entry.original_name and current_map_slug in slugify(entry.original_name):
                    image_entity_id = entry.entity_id
                    break
            if image_entity_id is None and len(device_image_entries) == 1:
                image_entity_id = device_image_entries[0].entity_id

        all_image_state_ids: list[str] = []
        if image_entity_id is None:
            all_image_entries = [
                entry
                for entry in entity_registry.entities.values()
                if entry.domain == "image"
                and vacuum_object_id in entry.entity_id
            ]
            image_entries.extend(
                entry for entry in all_image_entries if entry not in image_entries
            )
            for entry in all_image_entries:
                if entry.entity_id.endswith(current_map_slug):
                    image_entity_id = entry.entity_id
                    break
                if entry.original_name and current_map_slug in slugify(entry.original_name):
                    image_entity_id = entry.entity_id
                    break

        if image_entity_id is None:
            all_image_state_ids = sorted(
                entity_id
                for entity_id in self.hass.states.async_entity_ids("image")
                if vacuum_object_id in entity_id
            )
            for entity_id in all_image_state_ids:
                if entity_id.endswith(current_map_slug):
                    image_entity_id = entity_id
                    break
            if image_entity_id is None and len(all_image_state_ids) == 1:
                image_entity_id = all_image_state_ids[0]

        image_url = None
        if image_entity_id is not None and (
            image_state := self.hass.states.get(image_entity_id)
        ) is not None:
            image_url = image_state.attributes.get("entity_picture")

        binding = self.coordinator.config_entry.options.get('garage_bindings', {}).get(self.coordinator.duid, {})
        fixed = binding.get('exit_clearance_mode') == 'sweep'
        if fixed:
            stored_zone = None
        else:
            stored_zone = await get_safe_zone_store(self.hass).async_get(self.coordinator.duid)
            store = get_door_sweep_store(self.hass)
            await store.async_load()
        current_position = None
        calibration = None
        image_meta = None
        # The live position can be newer than every rendered image. Keep the
        # cached image browsable without drawing a marker from a different frame.
        home_content = (self._home_trait.home_map_content or {}).get(current_map.map_flag)
        browsing = map_reserved(self.coordinator) or position_content(self.coordinator) is not map_content_trait
        frame_content = map_content_trait
        if browsing:
            resolved = ResolvedPosition(None, None, False, "sample_too_old")
            live = getattr(self.coordinator, 'live_map_frame', None)
            frame_content = live.content if live is not None and live.map_flag == current_map.map_flag else home_content
        else:
            resolved = self.coordinator.resolve_vacuum_position()
        # Capture all products of this parse in the same event-loop turn.
        frame_data = getattr(frame_content, 'map_data', None)
        frame_png = getattr(frame_content, 'image_content', None)
        if frame_data is not None:
            if resolved.x is not None and resolved.y is not None:
                current_position = {"x": resolved.x, "y": resolved.y}
            calibration = frame_data.calibration()
            if frame_data.image is not None:
                image_meta = frame_data.image.as_dict()
        result = {
            "vacuum_entity_id": self.entity_id,
            "image_entity_id": image_entity_id,
            "image_entity_ids": sorted(
                {
                    *(entry.entity_id for entry in image_entries),
                    *all_image_state_ids,
                }
            ),
            "image_url": image_url,
            "dock_position": read_dock_position(frame_data),
            "current_position": current_position,
            "position_trusted": resolved.trusted,
            "position_source": resolved.reason,
            "safe_zone": None if stored_zone is None else stored_zone.zone.as_dict(),
            "current_map": {
                "flag": current_map.map_flag,
                "name": current_map.name or f"Map {current_map.map_flag}",
            },
            "image_meta": image_meta,
            "calibration": calibration,
        }
        # The exact image entity and HomeTrait's map-keyed payload must agree.
        # This only associates the preview geometry with its floor, and says
        # nothing about when the robot position inside that payload was sampled.
        raw = getattr(frame_content, 'raw_api_response', None)
        source_verified = bool(
            not browsing and home_read_succeeded and map_read_succeeded
            and map_before is not None and map_before == map_after == current_map.map_flag
            and exact_image_entity_id is not None and image_entity_id == exact_image_entity_id
            and image_url and raw is not None and home_content is not None
            and getattr(home_content, 'raw_api_response', None) == raw
        )
        invalid_review = False
        if fixed:
            from .door_sweep_fixed import fixed_confirmation
            runtime = getattr(self.coordinator, 'garage_runtime', None)
            review = runtime.fixed_review if runtime is not None else None
            try:
                confirmation = fixed_confirmation(review) if review is not None else None
            except ValueError:
                invalid_review = True
                confirmation = None
        else:
            confirmation = store.get_loaded(self.coordinator.duid)
        result['door_sweep'] = build_preview(
            binding=binding, duid=self.coordinator.duid, map_flag=current_map.map_flag,
            map_data=frame_data, image_entity_id=exact_image_entity_id,
            calibration=calibration, image_meta=image_meta, source_verified=source_verified,
            zone=None if stored_zone is None else stored_zone.zone,
            confirmation=confirmation,
        )
        result['door_sweep']['parameters'] = dict(binding)
        suggestion, suggestion_source = placement_suggestion(binding, confirmation)
        result['door_sweep'].update(placement_suggestion=suggestion,
                                   placement_suggestion_source=suggestion_source)
        if prepare_candidate:
            await async_prepare_candidate(self, result, generation)
            from .safe_zone_editor import issue_zone_snapshot
            zone_png = frame_png
            if (source_verified and not map_reserved(self.coordinator)
                    and getattr(resolved, 'from_dock', False) and isinstance(raw, bytes)
                    and (converter := getattr(map_content_trait, 'converter', None)) is not None
                    and callable(getattr(converter, 'parse_map_content', None))):
                from functools import partial
                from .v1_map_render import rerender_map_image
                drawn = (
                    None
                    if frame_data is None or getattr(frame_data, 'vacuum_position', None) is None
                    else (frame_data.vacuum_position.x, frame_data.vacuum_position.y)
                )
                rerender = partial(
                    rerender_map_image,
                    raw=raw,
                    drawn=drawn,
                    resolved_x=resolved.x,
                    resolved_y=resolved.y,
                    trusted=resolved.trusted,
                    from_dock=resolved.from_dock,
                    parse=converter.parse_map_content,
                )
                executor = getattr(self.hass, 'async_add_executor_job', None)
                corrected = await executor(rerender) if callable(executor) else rerender()
                if corrected is not None:
                    zone_png = corrected
            if not browsing and map_reserved(self.coordinator):
                # Protection may have started while preparing the candidate.
                if candidates.generation == generation:
                    candidates.begin()
                result.update(current_position=None, position_trusted=False, position_source="sample_too_old")
                result['door_sweep'].update(
                    available=False, source_available=False, confirmed=False, can_confirm=False,
                    configuration_confirmed=False, position_verifiable=False, preview_revision=None,
                    status='invalid', reason='map_source_unverified', parked_candidate=None, image_data_url=None,
                )
            result['zone_editor_snapshot'] = issue_zone_snapshot(self, result, zone_png)
        result['exit_clearance'] = exit_clearance_for(self.coordinator)
        if invalid_review:
            result['door_sweep'].update(status='invalid', reason='fixed_reference_invalid')
            result['exit_clearance'] = {
                **result['exit_clearance'], 'permitted': False, 'geometry_valid': False,
                'target': None, 'reason': 'fixed_reference_invalid',
            }
        _LOGGER.debug("Safe-zone editor context prepared for %s", self.entity_id)
        return result

    async def async_preview_door_sweep(
        self, candidate_id: str, heading_deg: float, lateral_offset_mm: float,
        alignment_confirmed: bool, image_snapshot_id: str | None = None,
        strategy: str | None = None,
    ) -> ServiceResponse:
        """Preview a placement using the current parked candidate, without actions."""
        from .door_sweep_candidate import get_candidates, prepare_preview
        try:
            context = await self.get_safe_zone_editor_context(prepare_candidate=False)
            candidates = get_candidates(self.coordinator)
            lease = candidates.require(candidate_id)
            # A placement shown under another strategy is no longer the latest preview.
            candidates.last_preview = None
            lease.pop('fixed_preview', None)
            if strategy == 'parked_20_v1':
                from .door_sweep_fixed import prepare_fixed_preview
                preview = prepare_fixed_preview(self, candidate_id, context, placement={
                    'heading_deg': heading_deg, 'lateral_offset_mm': lateral_offset_mm,
                    'alignment_confirmed': alignment_confirmed,
                })
                return {'door_sweep': preview}
            if strategy is not None or context.get('exit_clearance', {}).get('mode') == 'sweep':
                raise ValueError('invalid_review_strategy')
            preview = prepare_preview(
                self, candidate_id, context, heading_deg=heading_deg,
                lateral_offset_mm=lateral_offset_mm, alignment_confirmed=alignment_confirmed,
            )
            preview['strategy'] = None
            return {'door_sweep': preview}
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def async_confirm_door_sweep(
        self, preview_revision: str, image_entity_id: str,
        candidate_id: str, physical_checked: bool,
        draft_id: str | None = None, image_snapshot_id: str | None = None,
        strategy: str | None = None,
    ) -> None:
        """Confirm manually checked physical geometry; never move a device or reload HA."""
        from .door_sweep_candidate import get_candidates, validate_preview_for_confirm
        from .return_wall_shadow import build_reference
        candidates = get_candidates(self.coordinator)
        try:
            if strategy == 'parked_20_v1':
                from .safe_zone_editor import save_fixed_review
                await save_fixed_review(
                    self, candidate_id=candidate_id, image_entity_id=image_entity_id,
                    preview_revision=preview_revision, physical_checked=physical_checked,
                )
                return
            context = await self.get_safe_zone_editor_context(prepare_candidate=False)
            if strategy is not None or context.get('exit_clearance', {}).get('mode') == 'sweep':
                raise ValueError('invalid_review_strategy')
            saved = validate_preview_for_confirm(self, candidate_id, context)
            preview = saved['preview']
            point = saved['parked_position']
            parked = validate_confirmation(
                preview, revision=preview_revision, image_entity_id=image_entity_id,
                parked_x=point['x'], parked_y=point['y'], physical_checked=physical_checked,
            )
            wall_reference = None
            if (source := saved.get('wall_reference_source')) is not None and preview['map_reference'] is not None:
                try:
                    wall_reference = build_reference(source, {
                        'revision': preview_revision, 'map_reference': preview['map_reference'],
                        'parked_position': parked, 'reviewed_dock': preview['reviewed_dock'],
                    })
                except ValueError as err:
                    if str(err) not in ('insufficient_anchors', 'wall_pattern_ambiguous'):
                        raise
                    _LOGGER.info(
                        'Return wall reference skipped for %s (%s); keeping exact local wall check',
                        self.coordinator.duid, err,
                    )
            await get_door_sweep_store(self.hass).async_confirm(
                self.coordinator.duid, preview_revision, parked,
                geometry_schema=2, placement=saved['placement'],
                validate=lambda: validate_preview_for_confirm(self, candidate_id, context),
                map_reference=preview['map_reference'],
                passage_reference_version=preview['passage_reference_version'],
                reviewed_dock=preview['reviewed_dock'],
                return_wall_reference=wall_reference,
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        if candidates.last_preview is saved:
            candidates.begin()

    async def async_set_safe_zone(
        self,
        min_x: int,
        max_x: int,
        min_y: int,
        max_y: int,
        *, image_entity_id: str | None = None, zone_snapshot_id: str | None = None,
        coordinate_space: str | None = None,
    ) -> None:
        """Save a manual safe zone."""
        from .safe_zone_editor import write_zone
        zone = SafeZone(min_x=min_x, max_x=max_x, min_y=min_y, max_y=max_y)
        if min_x >= max_x or min_y >= max_y:
            raise ServiceValidationError("Invalid danger zone bounds")
        try:
            await write_zone(self, zone)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def async_clear_safe_zone(self, *, image_entity_id: str | None = None,
                                   zone_snapshot_id: str | None = None, coordinate_space: str | None = None) -> None:
        """Clear the saved safe zone."""
        from .safe_zone_editor import write_zone
        try:
            await write_zone(self, None)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err


class _UnsupportedGarageActions:
    """Reject V1-only actions registered for all vacuum entities."""

    entity_id: str

    async def async_resume_task(self) -> None:
        """Reject task resume."""
        raise ServiceNotSupported(DOMAIN, "resume_task", self.entity_id)

    async def async_request_garage_close(self) -> None:
        """Reject garage closure."""
        raise ServiceNotSupported(DOMAIN, "request_garage_close", self.entity_id)

    async def async_request_garage_open(self) -> None:
        """Reject garage opening."""
        raise ServiceNotSupported(DOMAIN, "request_garage_open", self.entity_id)

    async def async_reset_garage_control(self) -> None:
        """Reject garage reset."""
        raise ServiceNotSupported(DOMAIN, "reset_garage_control", self.entity_id)


class RoborockQ7Vacuum(
    _UnsupportedGarageActions, RoborockCoordinatedEntityB01Q7, StateVacuumEntity
):
    """General Representation of a Roborock vacuum."""

    async def async_start_garage_cleaning_stage(
        self, stage: dict[str, Any], previous_receipt: dict[str, Any] | None = None,
        timeout_minutes: float | None = None,
    ) -> ServiceResponse:
        """Reject this V1-only service before any device command."""
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key='garage_control_error',
            translation_placeholders={'reason': 'unsupported_protocol'},
        )

    _attr_supported_features = (
        VacuumEntityFeature.PAUSE
        | VacuumEntityFeature.STOP
        | VacuumEntityFeature.RETURN_HOME
        | VacuumEntityFeature.FAN_SPEED
        | VacuumEntityFeature.SEND_COMMAND
        | VacuumEntityFeature.LOCATE
        | VacuumEntityFeature.STATE
        | VacuumEntityFeature.START
    )
    _attr_translation_key = DOMAIN
    _attr_name = None
    coordinator: RoborockB01Q7UpdateCoordinator

    def __init__(
        self,
        coordinator: RoborockB01Q7UpdateCoordinator,
    ) -> None:
        """Initialize a vacuum."""
        StateVacuumEntity.__init__(self)
        RoborockCoordinatedEntityB01Q7.__init__(
            self,
            coordinator.duid_slug,
            coordinator,
        )

    @property
    def fan_speed_list(self) -> list[str]:
        """Get the list of available fan speeds."""
        return SCWindMapping.keys()

    @property
    def activity(self) -> VacuumActivity | None:
        """Return the status of the vacuum cleaner."""
        if self.coordinator.data.status is not None:
            return Q7_STATE_CODE_TO_STATE.get(self.coordinator.data.status)
        return None

    @property
    def fan_speed(self) -> str | None:
        """Return the fan speed of the vacuum cleaner."""
        return self.coordinator.data.wind_name

    async def async_start(self) -> None:
        """Start the vacuum."""
        try:
            await self.coordinator.api.start_clean()
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "start_clean",
                },
            ) from err

    async def async_pause(self) -> None:
        """Pause the vacuum."""
        try:
            await self.coordinator.api.pause_clean()
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "pause_clean",
                },
            ) from err

    async def async_stop(self, **kwargs: Any) -> None:
        """Stop the vacuum."""
        try:
            await self.coordinator.api.stop_clean()
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "stop_clean",
                },
            ) from err

    async def async_return_to_base(self, **kwargs: Any) -> None:
        """Send vacuum back to base."""
        try:
            await self.coordinator.api.return_to_dock()
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "return_to_dock",
                },
            ) from err

    async def async_locate(self, **kwargs: Any) -> None:
        """Locate vacuum."""
        try:
            await self.coordinator.api.find_me()
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "find_me",
                },
            ) from err

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        """Set vacuum fan speed."""
        try:
            fan_speed_code = SCWindMapping.from_value(fan_speed)
        except ValueError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_fan_speed",
                translation_placeholders={
                    "fan_speed": fan_speed,
                },
            ) from err
        try:
            await self.coordinator.api.set_fan_speed(fan_speed_code)
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "set_fan_speed",
                },
            ) from err

    async def async_send_command(
        self,
        command: str,
        params: dict[str, Any] | list[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Send a command to a vacuum cleaner."""
        try:
            await self.coordinator.api.send(command, params)
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": command,
                },
            ) from err

    async def get_maps(self) -> ServiceResponse:
        """Get map information such as map id and room ids."""
        raise ServiceNotSupported(DOMAIN, "get_maps", self.entity_id)

    async def get_vacuum_current_position(self) -> ServiceResponse:
        """Get the current position of the vacuum from the map."""
        raise ServiceNotSupported(DOMAIN, "get_vacuum_current_position", self.entity_id)

    async def get_dock_position(self) -> ServiceResponse:
        """Get the dock position."""
        raise ServiceNotSupported(DOMAIN, "get_dock_position", self.entity_id)

    async def async_preview_door_sweep(
        self, candidate_id: str, heading_deg: float, lateral_offset_mm: float,
        alignment_confirmed: bool, image_snapshot_id: str | None = None,
        strategy: str | None = None,
    ) -> ServiceResponse:
        """Geometry calibration is available only for V1 map devices."""
        raise ServiceNotSupported(DOMAIN, "preview_door_sweep", self.entity_id)

    async def async_confirm_door_sweep(
        self, preview_revision: str, image_entity_id: str,
        candidate_id: str, physical_checked: bool,
        draft_id: str | None = None, image_snapshot_id: str | None = None,
        strategy: str | None = None,
    ) -> None:
        """Geometry calibration is available only for V1 map devices."""
        raise ServiceNotSupported(DOMAIN, "confirm_door_sweep", self.entity_id)

    async def get_safe_zone(self) -> ServiceResponse:
        """Get the safe zone."""
        raise ServiceNotSupported(DOMAIN, "get_safe_zone", self.entity_id)

    async def get_safe_zone_suggestion(
        self,
        cabinet_direction: str,
        safe_distance_front: int,
        safe_half_width: int,
        close_margin: int,
    ) -> ServiceResponse:
        """Get a safe-zone suggestion."""
        raise ServiceNotSupported(DOMAIN, "get_safe_zone_suggestion", self.entity_id)

    async def get_safe_zone_editor_context(self) -> ServiceResponse:
        """Get the safe-zone editor context."""
        raise ServiceNotSupported(DOMAIN, "get_safe_zone_editor_context", self.entity_id)

    async def async_set_safe_zone(
        self,
        min_x: int,
        max_x: int,
        min_y: int,
        max_y: int,
        **source: Any,
    ) -> None:
        """Set the safe zone."""
        raise ServiceNotSupported(DOMAIN, "set_safe_zone", self.entity_id)

    async def async_clear_safe_zone(self, **source: Any) -> None:
        """Clear the safe zone."""
        raise ServiceNotSupported(DOMAIN, "clear_safe_zone", self.entity_id)

    async def async_set_vacuum_goto_position(self, x: int, y: int) -> None:
        """Set the vacuum to go to a specific position."""
        raise ServiceNotSupported(DOMAIN, "set_vacuum_goto_position", self.entity_id)


class RoborockQ10Vacuum(
    _UnsupportedGarageActions, RoborockCoordinatedEntityB01Q10, StateVacuumEntity
):
    """Representation of a Roborock Q10 vacuum."""

    async def async_start_garage_cleaning_stage(
        self, stage: dict[str, Any], previous_receipt: dict[str, Any] | None = None,
        timeout_minutes: float | None = None,
    ) -> ServiceResponse:
        """Reject this V1-only service before any device command."""
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key='garage_control_error',
            translation_placeholders={'reason': 'unsupported_protocol'},
        )

    _attr_supported_features = (
        VacuumEntityFeature.PAUSE
        | VacuumEntityFeature.STOP
        | VacuumEntityFeature.RETURN_HOME
        | VacuumEntityFeature.FAN_SPEED
        | VacuumEntityFeature.SEND_COMMAND
        | VacuumEntityFeature.LOCATE
        | VacuumEntityFeature.STATE
        | VacuumEntityFeature.START
    )
    _attr_translation_key = DOMAIN
    _attr_name = None
    _attr_fan_speed_list = [
        fan_level.value for fan_level in YXFanLevel if fan_level != YXFanLevel.UNKNOWN
    ]

    def __init__(
        self,
        coordinator: RoborockB01Q10UpdateCoordinator,
    ) -> None:
        """Initialize a vacuum."""
        StateVacuumEntity.__init__(self)
        RoborockCoordinatedEntityB01Q10.__init__(
            self,
            coordinator.duid_slug,
            coordinator,
        )

    async def async_added_to_hass(self) -> None:
        """Register trait listener for push-based status updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.api.status.add_update_listener(self.async_write_ha_state)
        )

    @property
    def activity(self) -> VacuumActivity | None:
        """Return the status of the vacuum cleaner."""
        if self.coordinator.api.status.status is not None:
            return Q10_STATE_CODE_TO_STATE.get(self.coordinator.api.status.status)
        return None

    @property
    def fan_speed(self) -> str | None:
        """Return the fan speed of the vacuum cleaner."""
        if (fan_level := self.coordinator.api.status.fan_level) is not None:
            return fan_level.value
        return None

    async def async_start(self) -> None:
        """Start the vacuum."""
        try:
            await self.coordinator.api.vacuum.start_clean()
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "start_clean",
                },
            ) from err

    async def async_pause(self) -> None:
        """Pause the vacuum."""
        try:
            await self.coordinator.api.vacuum.pause_clean()
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "pause_clean",
                },
            ) from err

    async def async_stop(self, **kwargs: Any) -> None:
        """Stop the vacuum."""
        try:
            await self.coordinator.api.vacuum.stop_clean()
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "stop_clean",
                },
            ) from err

    async def async_return_to_base(self, **kwargs: Any) -> None:
        """Send vacuum back to base."""
        try:
            await self.coordinator.api.vacuum.return_to_dock()
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "return_to_dock",
                },
            ) from err

    async def async_locate(self, **kwargs: Any) -> None:
        """Locate vacuum."""
        try:
            await self.coordinator.api.command.send(B01_Q10_DP.SEEK)
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "find_me",
                },
            ) from err

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        """Set vacuum fan speed."""
        try:
            fan_level = YXFanLevel.from_value(fan_speed)
        except ValueError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_fan_speed",
                translation_placeholders={
                    "fan_speed": fan_speed,
                },
            ) from err
        try:
            await self.coordinator.api.vacuum.set_fan_level(fan_level)
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": "set_fan_speed",
                },
            ) from err

    async def async_send_command(
        self,
        command: str,
        params: dict[str, Any] | list[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Send a command to a vacuum cleaner.

        The command string can be an enum name (e.g. "SEEK"), a DP string
        value (e.g. "dpSeek"), or an integer code (e.g. "11").
        """
        if (dp_command := B01_Q10_DP.from_any_optional(command)) is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_command",
                translation_placeholders={
                    "command": command,
                },
            )
        try:
            await self.coordinator.api.command.send(dp_command, params=params)
        except RoborockException as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={
                    "command": command,
                },
            ) from err

    async def get_maps(self) -> ServiceResponse:
        """Get map information such as map id and room ids."""
        raise ServiceNotSupported(DOMAIN, "get_maps", self.entity_id)

    async def get_vacuum_current_position(self) -> ServiceResponse:
        """Get the current position of the vacuum from the map."""
        raise ServiceNotSupported(DOMAIN, "get_vacuum_current_position", self.entity_id)

    async def get_dock_position(self) -> ServiceResponse:
        """Get the dock position."""
        raise ServiceNotSupported(DOMAIN, "get_dock_position", self.entity_id)

    async def async_preview_door_sweep(
        self, candidate_id: str, heading_deg: float, lateral_offset_mm: float,
        alignment_confirmed: bool, image_snapshot_id: str | None = None,
        strategy: str | None = None,
    ) -> ServiceResponse:
        """Geometry calibration is available only for V1 map devices."""
        raise ServiceNotSupported(DOMAIN, "preview_door_sweep", self.entity_id)

    async def async_confirm_door_sweep(
        self, preview_revision: str, image_entity_id: str,
        candidate_id: str, physical_checked: bool,
        draft_id: str | None = None, image_snapshot_id: str | None = None,
        strategy: str | None = None,
    ) -> None:
        """Geometry calibration is available only for V1 map devices."""
        raise ServiceNotSupported(DOMAIN, "confirm_door_sweep", self.entity_id)

    async def get_safe_zone(self) -> ServiceResponse:
        """Get the safe zone."""
        raise ServiceNotSupported(DOMAIN, "get_safe_zone", self.entity_id)

    async def get_safe_zone_suggestion(
        self,
        cabinet_direction: str,
        safe_distance_front: int,
        safe_half_width: int,
        close_margin: int,
    ) -> ServiceResponse:
        """Get a safe-zone suggestion."""
        raise ServiceNotSupported(DOMAIN, "get_safe_zone_suggestion", self.entity_id)

    async def get_safe_zone_editor_context(self) -> ServiceResponse:
        """Get the safe-zone editor context."""
        raise ServiceNotSupported(DOMAIN, "get_safe_zone_editor_context", self.entity_id)

    async def async_set_safe_zone(
        self,
        min_x: int,
        max_x: int,
        min_y: int,
        max_y: int,
        **source: Any,
    ) -> None:
        """Set the safe zone."""
        raise ServiceNotSupported(DOMAIN, "set_safe_zone", self.entity_id)

    async def async_clear_safe_zone(self, **source: Any) -> None:
        """Clear the safe zone."""
        raise ServiceNotSupported(DOMAIN, "clear_safe_zone", self.entity_id)

    async def async_set_vacuum_goto_position(self, x: int, y: int) -> None:
        """Set the vacuum to go to a specific position."""
        raise ServiceNotSupported(DOMAIN, "set_vacuum_goto_position", self.entity_id)
