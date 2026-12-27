"""Roborock Plus services."""

import voluptuous as vol

from homeassistant.components.vacuum import DOMAIN as VACUUM_DOMAIN
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.helpers import config_validation as cv, service

from .const import DOMAIN

GET_MAPS_SERVICE_NAME = "get_maps"
SET_VACUUM_GOTO_POSITION_SERVICE_NAME = "set_vacuum_goto_position"
GET_VACUUM_CURRENT_POSITION_SERVICE_NAME = "get_vacuum_current_position"
RESUME_TASK_SERVICE_NAME = "resume_task"
REQUEST_GARAGE_CLOSE_SERVICE_NAME = "request_garage_close"
REQUEST_GARAGE_OPEN_SERVICE_NAME = "request_garage_open"
RESET_GARAGE_CONTROL_SERVICE_NAME = "reset_garage_control"
START_GARAGE_CLEANING_STAGE_SERVICE_NAME = "start_garage_cleaning_stage"
GET_DOCK_POSITION_SERVICE_NAME = "get_dock_position"
GET_SAFE_ZONE_SERVICE_NAME = "get_safe_zone"
GET_SAFE_ZONE_SUGGESTION_SERVICE_NAME = "get_safe_zone_suggestion"
GET_SAFE_ZONE_EDITOR_CONTEXT_SERVICE_NAME = "get_safe_zone_editor_context"
SET_SAFE_ZONE_SERVICE_NAME = "set_safe_zone"
CLEAR_SAFE_ZONE_SERVICE_NAME = "clear_safe_zone"
CONFIRM_DOOR_SWEEP_SERVICE_NAME = "confirm_door_sweep"
PREVIEW_DOOR_SWEEP_SERVICE_NAME = "preview_door_sweep"


def _physical_check(value):
    if value is not True:
        raise vol.Invalid('physical_checked must be true')
    return value


def _alignment_check(value):
    if value is not True:
        raise vol.Invalid('alignment_confirmed must be true')
    return value

SAFE_ZONE_SUGGESTION_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required("cabinet_direction"): vol.In(
            ["north", "south", "east", "west"]
        ),
        vol.Required("safe_distance_front"): vol.Coerce(int),
        vol.Required("safe_half_width"): vol.Coerce(int),
        vol.Required("close_margin"): vol.Coerce(int),
    }
)

ZONE_WRITE_SOURCE_FIELDS = {
    vol.Optional("image_entity_id"): cv.entity_id,
    vol.Optional("zone_snapshot_id"): str,
    vol.Optional("coordinate_space"): vol.In(["vacuum"]),
}
CLEAR_SAFE_ZONE_SCHEMA = cv.make_entity_service_schema(ZONE_WRITE_SOURCE_FIELDS)
SET_SAFE_ZONE_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required("min_x"): vol.Coerce(int),
        vol.Required("max_x"): vol.Coerce(int),
        vol.Required("min_y"): vol.Coerce(int),
        vol.Required("max_y"): vol.Coerce(int),
        **ZONE_WRITE_SOURCE_FIELDS,
    }
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Set up services."""

    service.async_register_platform_entity_service(
        hass, DOMAIN, CONFIRM_DOOR_SWEEP_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=cv.make_entity_service_schema({
            vol.Required('preview_revision'): str,
            vol.Optional('strategy'): vol.In(['parked_20_v1']),
            vol.Required('image_entity_id'): cv.entity_id,
            vol.Required('candidate_id'): str,
            vol.Optional('image_snapshot_id'): str,
            vol.Optional('draft_id'): str,
            vol.Required('physical_checked'): _physical_check,
        }),
        func='async_confirm_door_sweep', supports_response=SupportsResponse.NONE,
    )

    service.async_register_platform_entity_service(
        hass, DOMAIN, PREVIEW_DOOR_SWEEP_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=cv.make_entity_service_schema({
            vol.Required('candidate_id'): str,
            vol.Optional('image_snapshot_id'): str,
            vol.Required('heading_deg'): vol.Any(int, float),
            vol.Optional('strategy'): vol.In(['parked_20_v1']),
            vol.Required('lateral_offset_mm'): vol.Any(int, float),
            vol.Required('alignment_confirmed'): _alignment_check,
        }),
        func='async_preview_door_sweep', supports_response=SupportsResponse.ONLY,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        START_GARAGE_CLEANING_STAGE_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=cv.make_entity_service_schema({
            vol.Required("stage"): dict,
            vol.Optional("previous_receipt"): dict,
            vol.Optional("timeout_minutes"): vol.All(
                vol.Coerce(float), vol.Range(min=1, max=720)
            ),
        }),
        func="async_start_garage_cleaning_stage",
        supports_response=SupportsResponse.ONLY,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        REQUEST_GARAGE_CLOSE_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=None,
        func="async_request_garage_close",
        supports_response=SupportsResponse.NONE,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        REQUEST_GARAGE_OPEN_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=None,
        func="async_request_garage_open",
        supports_response=SupportsResponse.NONE,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        RESET_GARAGE_CONTROL_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=None,
        func="async_reset_garage_control",
        supports_response=SupportsResponse.NONE,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        GET_MAPS_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=None,
        func="get_maps",
        supports_response=SupportsResponse.ONLY,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        GET_VACUUM_CURRENT_POSITION_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=None,
        func="get_vacuum_current_position",
        supports_response=SupportsResponse.ONLY,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SET_VACUUM_GOTO_POSITION_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=cv.make_entity_service_schema(
            {
                vol.Required("x"): vol.Coerce(int),
                vol.Required("y"): vol.Coerce(int),
            },
        ),
        func="async_set_vacuum_goto_position",
        supports_response=SupportsResponse.NONE,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        RESUME_TASK_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=None,
        func="async_resume_task",
        supports_response=SupportsResponse.NONE,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        GET_DOCK_POSITION_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=None,
        func="get_dock_position",
        supports_response=SupportsResponse.ONLY,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        GET_SAFE_ZONE_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=None,
        func="get_safe_zone",
        supports_response=SupportsResponse.ONLY,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        GET_SAFE_ZONE_SUGGESTION_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=SAFE_ZONE_SUGGESTION_SCHEMA,
        func="get_safe_zone_suggestion",
        supports_response=SupportsResponse.ONLY,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        GET_SAFE_ZONE_EDITOR_CONTEXT_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=None,
        func="get_safe_zone_editor_context",
        supports_response=SupportsResponse.ONLY,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SET_SAFE_ZONE_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=SET_SAFE_ZONE_SCHEMA,
        func="async_set_safe_zone",
        supports_response=SupportsResponse.NONE,
    )

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        CLEAR_SAFE_ZONE_SERVICE_NAME,
        entity_domain=VACUUM_DOMAIN,
        schema=CLEAR_SAFE_ZONE_SCHEMA,
        func="async_clear_safe_zone",
        supports_response=SupportsResponse.NONE,
    )
