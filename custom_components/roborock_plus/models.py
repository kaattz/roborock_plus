"""Roborock Models."""

from dataclasses import dataclass

from roborock.data import (
    CleanSummaryWithDetail,
    Consumable,
    DnDTimer,
)
from roborock.devices.device import RoborockDevice
from roborock.devices.traits.v1.status import StatusTrait

from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN

def get_device_info(device: RoborockDevice) -> DeviceInfo:
    """Create a DeviceInfo for a Roborock device."""
    return DeviceInfo(
        name=device.name,
        identifiers={(DOMAIN, device.duid)},
        manufacturer="Roborock",
        model=device.product.model,
        model_id=device.product.model,
        sw_version=device.device_info.fv,
    )


@dataclass
class DeviceState:
    """Data about the current state of a device."""

    status: StatusTrait
    dnd_timer: DnDTimer
    consumable: Consumable
    clean_summary: CleanSummaryWithDetail
