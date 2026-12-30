"""Support for Roborock sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from roborock.data import CleanFluidStatus, RoborockStateCode
from roborock.roborock_message import RoborockZeoProtocol

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import ATTR_BATTERY_CHARGING, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .coordinator import (
    RoborockConfigEntry,
    RoborockDataUpdateCoordinator,
    RoborockDataUpdateCoordinatorA01,
    RoborockWashingMachineUpdateCoordinator,
    live_position_signal,
)
from .entity import RoborockCoordinatedEntityA01, RoborockCoordinatedEntityV1
from .models import DeviceState
from .garage_entities import build_garage_binary_entities
from .safe_zone_entities import build_safe_zone_entities
from .safe_zone import point_in_danger_zone, point_outside_danger_zone
from .safe_zone_store import DISPATCH_SAFE_ZONE_UPDATED, get_safe_zone_store
from .v1_task_state import is_v1_task_active

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class RoborockBinarySensorDescription(BinarySensorEntityDescription):
    """A class that describes Roborock binary sensors."""

    value_fn: Callable[[DeviceState], bool | int | None]
    """A function that extracts the sensor value from DeviceState."""

    is_dock_entity: bool = False
    """Whether this sensor is for the dock."""


@dataclass(frozen=True, kw_only=True)
class RoborockBinarySensorDescriptionA01(BinarySensorEntityDescription):
    """A class that describes Roborock A01 binary sensors."""

    data_protocol: RoborockZeoProtocol
    value_fn: Callable[[StateType], bool]


BINARY_SENSOR_DESCRIPTIONS = [
    RoborockBinarySensorDescription(
        key="dry_status",
        translation_key="mop_drying_status",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.status.dry_status,
        is_dock_entity=True,
    ),
    RoborockBinarySensorDescription(
        key="water_box_carriage_status",
        translation_key="mop_attached",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.status.water_box_carriage_status,
    ),
    RoborockBinarySensorDescription(
        key="water_box_status",
        translation_key="water_box_attached",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.status.water_box_status,
    ),
    RoborockBinarySensorDescription(
        key="water_shortage",
        translation_key="water_shortage",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.status.water_shortage_status,
    ),
    RoborockBinarySensorDescription(
        key="dirty_box_full",
        translation_key="dirty_box_full",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.status.dirty_water_box_status,
        is_dock_entity=True,
    ),
    RoborockBinarySensorDescription(
        key="clean_box_empty",
        translation_key="clean_box_empty",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.status.clear_water_box_status,
        is_dock_entity=True,
    ),
    RoborockBinarySensorDescription(
        key="clean_fluid_empty",
        translation_key="clean_fluid_empty",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: (
            data.status.clean_fluid_status == CleanFluidStatus.empty_not_installed
            if data.status.clean_fluid_status is not None
            else None
        ),
        is_dock_entity=True,
    ),
    RoborockBinarySensorDescription(
        key="in_cleaning",
        translation_key="in_cleaning",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.status.in_cleaning,
    ),
    RoborockBinarySensorDescription(
        key="task_active",
        translation_key="task_active",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: is_v1_task_active(
            state=data.status.state,
            in_cleaning=data.status.in_cleaning,
            in_returning=data.status.in_returning,
        ),
    ),
    RoborockBinarySensorDescription(
        key=ATTR_BATTERY_CHARGING,
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: (
            data.status.state
            in (RoborockStateCode.charging, RoborockStateCode.charging_complete)
        ),
    ),
]


ZEO_BINARY_SENSOR_DESCRIPTIONS: list[RoborockBinarySensorDescriptionA01] = [
    RoborockBinarySensorDescriptionA01(
        key="detergent_empty",
        data_protocol=RoborockZeoProtocol.DETERGENT_EMPTY,
        device_class=BinarySensorDeviceClass.PROBLEM,
        translation_key="detergent_empty",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=bool,
    ),
    RoborockBinarySensorDescriptionA01(
        key="softener_empty",
        data_protocol=RoborockZeoProtocol.SOFTENER_EMPTY,
        device_class=BinarySensorDeviceClass.PROBLEM,
        translation_key="softener_empty",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=bool,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: RoborockConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Roborock vacuum binary sensors."""
    entities: list[BinarySensorEntity] = [
        RoborockBinarySensorEntity(
            coordinator,
            description,
        )
        for coordinator in config_entry.runtime_data.v1
        for description in BINARY_SENSOR_DESCRIPTIONS
        # Note: Currently coordinator.data is always available on startup but won't be in the future
        if (
            coordinator.data is not None
            and description.value_fn(coordinator.data) is not None
        )
    ]
    entities.extend(
        RoborockBinarySensorEntityA01(
            coordinator,
            description,
        )
        for coordinator in config_entry.runtime_data.a01
        if isinstance(coordinator, RoborockWashingMachineUpdateCoordinator)
        for description in ZEO_BINARY_SENSOR_DESCRIPTIONS
        if description.data_protocol in coordinator.request_protocols
    )
    entities.extend(
        build_safe_zone_entities(
            config_entry.runtime_data.v1,
            RoborockHasDangerZoneBinarySensorEntity,
            RoborockInDangerZoneBinarySensorEntity,
            RoborockOutsideDangerZoneBinarySensorEntity,
        )
    )
    entities.extend(
        RoborockStuckBinarySensorEntity(coordinator)
        for coordinator in config_entry.runtime_data.v1
    )
    entities.extend(build_garage_binary_entities(config_entry.runtime_data.v1))
    async_add_entities(entities)


class RoborockBinarySensorEntity(RoborockCoordinatedEntityV1, BinarySensorEntity):
    """Representation of a Roborock binary sensor."""

    entity_description: RoborockBinarySensorDescription

    def __init__(
        self,
        coordinator: RoborockDataUpdateCoordinator,
        description: RoborockBinarySensorDescription,
    ) -> None:
        """Initialize the entity."""
        super().__init__(
            f"{description.key}_{coordinator.duid_slug}",
            coordinator,
            is_dock_entity=description.is_dock_entity,
        )
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return the value reported by the sensor."""
        if (data := self.coordinator.data) is not None:
            value = self.entity_description.value_fn(data)
            return None if value is None else bool(value)
        return None


class RoborockBinarySensorEntityA01(RoborockCoordinatedEntityA01, BinarySensorEntity):
    """Representation of a A01 Roborock binary sensor."""

    entity_description: RoborockBinarySensorDescriptionA01

    def __init__(
        self,
        coordinator: RoborockDataUpdateCoordinatorA01,
        description: RoborockBinarySensorDescriptionA01,
    ) -> None:
        """Initialize the entity."""
        self.entity_description = description
        super().__init__(f"{description.key}_{coordinator.duid_slug}", coordinator)

    @property
    def is_on(self) -> bool:
        """Return the value reported by the sensor."""
        value = self.coordinator.data[self.entity_description.data_protocol]
        return self.entity_description.value_fn(value)


class RoborockSafeZoneBinarySensorBase(RoborockCoordinatedEntityV1, BinarySensorEntity):
    """Base entity for safe-zone binary sensors."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_added_to_hass(self) -> None:
        """Load store state and subscribe to changes."""
        await super().async_added_to_hass()
        await get_safe_zone_store(self.hass).async_load()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{DISPATCH_SAFE_ZONE_UPDATED}_{self.coordinator.duid}",
                self._handle_safe_zone_update,
            )
        )

    @callback
    def _handle_safe_zone_update(self) -> None:
        """Update state after the safe zone changes."""
        self.async_write_ha_state()


class RoborockHasDangerZoneBinarySensorEntity(RoborockSafeZoneBinarySensorBase):
    """Whether a danger zone is configured."""

    _attr_translation_key = "has_danger_zone"

    def __init__(self, coordinator: RoborockDataUpdateCoordinator) -> None:
        """Initialize the entity."""
        # Unique_id unchanged; see the note on the entities below.
        super().__init__(f"has_safe_zone_{coordinator.duid_slug}", coordinator)

    @property
    def is_on(self) -> bool:
        """Return True if a safe zone exists."""
        return (
            get_safe_zone_store(self.hass).get_loaded(self.coordinator.duid) is not None
        )


class _PositionZoneBinarySensor(RoborockSafeZoneBinarySensorBase):
    """A zone comparison depends on position as well as the stored rectangle."""

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, live_position_signal(self.coordinator.duid), self.async_write_ha_state
            )
        )


class RoborockInDangerZoneBinarySensorEntity(_PositionZoneBinarySensor):
    """Whether the robot is inside the configured danger zone.

    The zone is called a *danger* zone because it contains the dock: a robot
    sitting on its charger is inside it, so "inside" means "do not shut the
    cabinet door". An earlier name (`in_safe_zone`) came from the opposite
    assumption -- that the dock sat outside the zone -- which the measured
    geometry disproved.
    """

    _attr_translation_key = "in_danger_zone"

    def __init__(self, coordinator: RoborockDataUpdateCoordinator) -> None:
        """Initialize the entity."""
        # The unique_id keeps its original `in_safe_zone_` text on purpose.
        # It is the entity registry's permanent identity, not a label: changing
        # it would make Home Assistant treat this as a brand-new entity, orphan
        # the existing one, and cut its recorded history. Only the translation
        # key -- which produces the display name -- and the entity_id are
        # renamed.
        super().__init__(f"in_safe_zone_{coordinator.duid_slug}", coordinator)

    @property
    def is_on(self) -> bool | None:
        """Return True if the robot position is inside the danger zone."""
        if (
            (stored := get_safe_zone_store(self.hass).get_loaded(self.coordinator.duid))
            is None
        ):
            return False
        position = _fresh_vacuum_position(self.coordinator)
        if position is None:
            return None
        return point_in_danger_zone(position[0], position[1], stored.zone)


class RoborockOutsideDangerZoneBinarySensorEntity(_PositionZoneBinarySensor):
    """Whether the robot is outside the configured danger zone.

    The counterpart of `in_danger_zone`, and strictly the negation of it. Named
    as its mirror image so the pair reads as one idea: `on` means the robot is
    outside, `off` means it is not outside. The earlier `clear_of_garage` was a
    double negative (`off` read as "not clear") and named the garage instead of
    the robot.
    """

    _attr_translation_key = "outside_danger_zone"

    def __init__(self, coordinator: RoborockDataUpdateCoordinator) -> None:
        """Initialize the entity."""
        # See the note above: the unique_id stays as originally registered so
        # the entity keeps its identity and its history.
        super().__init__(f"clear_of_garage_{coordinator.duid_slug}", coordinator)

    @property
    def is_on(self) -> bool | None:
        """Return True if the robot position is outside the danger zone.

        Reports unknown when the position is missing, or too old to act on
        while a task is running. This is a safety interlock: a stale "outside"
        reading must never be used to conclude that closing the door is safe.
        """
        if (
            (stored := get_safe_zone_store(self.hass).get_loaded(self.coordinator.duid))
            is None
        ):
            return False
        position = _fresh_vacuum_position(self.coordinator)
        if position is None:
            return None
        return point_outside_danger_zone(position[0], position[1], stored.zone)


class RoborockStuckBinarySensorEntity(RoborockCoordinatedEntityV1, BinarySensorEntity):
    """Whether the robot should be moving but is not.

    Reads the coordinator's tracker rather than the polled status, because the
    verdict depends on position history that only the coordinator holds.
    """

    _attr_translation_key = "stuck"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: RoborockDataUpdateCoordinator) -> None:
        """Initialize the entity."""
        super().__init__(f"stuck_{coordinator.duid_slug}", coordinator)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, live_position_signal(self.coordinator.duid), self.async_write_ha_state
            )
        )

    @property
    def is_on(self) -> bool | None:
        """Return True while the robot is stuck."""
        return self.coordinator.is_stuck

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose how long, and by which rule, the robot was judged stuck.

        The two rules mean different things and need different wording: "stopped"
        is a robot that has not moved, "trapped" is one that keeps moving but
        never gets away from where it started. Surfacing the reason here is what
        lets a glance at the entity tell them apart.
        """
        seconds = self.coordinator.stuck_seconds
        if seconds is None:
            return None
        return {
            "seconds_stuck": int(seconds),
            "reason": "trapped" if self.coordinator.stuck_is_backstop else "stopped",
        }


def _fresh_vacuum_position(
    coordinator: RoborockDataUpdateCoordinator,
) -> tuple[float, float] | None:
    """Return the vacuum position, or None when it is missing or untrusted.

    The coordinator resolves the sample against the map's charger marker, so a
    docked robot is reported where it actually stands rather than wherever the
    map payload last left it.
    """
    resolved = coordinator.resolve_vacuum_position()
    if not resolved.trusted or resolved.x is None or resolved.y is None:
        return None
    return resolved.x, resolved.y
