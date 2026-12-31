"""Native, push-updated garage diagnostics on the bound robot's device."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory

from .entity import RoborockEntity
from .garage_config import requires_exit_reconfirmation


GARAGE_PHASES = (
    "idle", "opening", "outside", "closing", "closed_outside",
    "pausing_return", "resuming_return", "pausing_exit", "controlled_exit", "blocked", "held_at_door",
)
BINARY_KEYS = (
    "garage_open_confirmed", "garage_closed_confirmed",
    "garage_passage_allowed", "garage_problem",
)
_BINARY_ATTRIBUTES = (
    "operation_id", "phase", "reason", "cover_entity_id", "task_door_mode",
    "open_quality", "open_source", "open_reason", "close_quality", "close_source",
    "close_reason", "stage_runtime_id", "stage_session_id", "stage_interruption_revision",
)


def _configured_binding(coordinator: Any) -> Mapping[str, Any] | None:
    bindings = coordinator.config_entry.options.get("garage_bindings", {})
    binding = bindings.get(coordinator.duid) if isinstance(bindings, Mapping) else None
    if isinstance(binding, Mapping) and (
            binding.get("enabled") is True or requires_exit_reconfirmation(binding)):
        return binding
    return None


class GarageDiagnosticEntity(RoborockEntity):
    """Keep faults visible even if robot data or garage setup is unavailable."""

    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: Any, key: str) -> None:
        super().__init__(f"{key}_{coordinator.duid_slug}", coordinator.device_info)
        self.coordinator = coordinator
        self._attr_translation_key = key

    @property
    def _runtime(self) -> Any:
        return getattr(self.coordinator, "garage_runtime", None)

    @property
    def _setup_error(self) -> str | None:
        return getattr(self.coordinator, "garage_setup_error", None)

    @property
    def _snapshot(self) -> Mapping[str, Any] | None:
        """A failed reload invalidates even a previously healthy snapshot."""
        if self._setup_error:
            return None
        return getattr(self._runtime, "diagnostic_snapshot", None) or None

    @property
    def _phase(self) -> str:
        snapshot = self._snapshot
        return snapshot["phase"] if snapshot is not None else "blocked"

    async def async_added_to_hass(self) -> None:
        """Dispose the runtime subscription along with the entity."""
        await super().async_added_to_hass()
        if not self._setup_error and (runtime := self._runtime) is not None:
            self.async_on_remove(runtime.add_listener(self.async_write_ha_state))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Read published facts only. During setup keep the blueprint's binding tags."""
        if (snapshot := self._snapshot) is not None:
            return dict(snapshot["attributes"])
        binding = _configured_binding(self.coordinator) or {}
        attributes = {
            "operation_id": None,
            "phase": "blocked",
            "reason": self._setup_error,
            "cover_entity_id": binding.get("cover_entity_id"),
            "task_door_mode": binding.get("task_door_mode", "hold_open"),
        }
        for direction in ("open", "close"):
            attributes[f"{direction}_quality"] = "unknown"
            attributes[f"{direction}_source"] = binding.get(f"{direction}_source")
            attributes[f"{direction}_reason"] = None
        return attributes


class GarageBinarySensor(GarageDiagnosticEntity, BinarySensorEntity):
    """Independent confirmed endpoints, policy permission, and blocking faults."""

    def __init__(self, coordinator: Any, key: str) -> None:
        super().__init__(coordinator, key)
        if key == "garage_problem":
            self._attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def is_on(self) -> bool | None:
        if (snapshot := self._snapshot) is None:
            return True if self._attr_translation_key == "garage_problem" else None
        return snapshot["binary"][self._attr_translation_key]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Leave detailed timing, exit and stage reports on the phase sensor."""
        attributes = super().extra_state_attributes
        return {key: attributes[key] for key in _BINARY_ATTRIBUTES if key in attributes}


class GaragePhaseSensor(GarageDiagnosticEntity, SensorEntity):
    """The garage controller's current workflow phase."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(GARAGE_PHASES)

    def __init__(self, coordinator: Any) -> None:
        super().__init__(coordinator, "garage_phase")

    @property
    def native_value(self) -> str:
        return self._phase

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Isolate nested diagnostics from edits by downstream state consumers."""
        attributes = deepcopy(super().extra_state_attributes)
        if self._snapshot is None:
            error = self._setup_error or "runtime_unavailable"
            attributes.update(recovery_required=False, recovery_ready=False,
                              recovery_blocker=error, recovery_reason=error,
                              initial_reason=None, reason_history=[])
        else:
            attributes["reason_history"] = list(attributes["reason_history"])
        return attributes


def build_garage_binary_entities(coordinators: Iterable[Any]) -> list[GarageBinarySensor]:
    """Include invalid enabled bindings so their setup fault stays visible."""
    return [
        GarageBinarySensor(coordinator, key)
        for coordinator in coordinators if _configured_binding(coordinator) is not None
        for key in BINARY_KEYS
    ]


def build_garage_sensor_entities(coordinators: Iterable[Any]) -> list[GaragePhaseSensor]:
    return [
        GaragePhaseSensor(coordinator)
        for coordinator in coordinators if _configured_binding(coordinator) is not None
    ]
