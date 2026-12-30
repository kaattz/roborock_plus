"""Config flow for Roborock Plus."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import logging
import math
from typing import Any

from roborock.data import UserData
from roborock.exceptions import (
    RoborockAccountDoesNotExist,
    RoborockException,
    RoborockInvalidCode,
    RoborockInvalidEmail,
    RoborockTooFrequentCodeRequests,
    RoborockUrlException,
)
from roborock.web_api import RoborockApiClient
import voluptuous as vol

from homeassistant.components.cover import CoverEntityFeature
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.translation import async_get_translations

from . import RoborockConfigEntry
from .clean_command_watch import (
    CONF_CLEAN_COMMAND_WATCH_TIMEOUT,
    DEFAULT_CLEAN_COMMAND_WATCH_TIMEOUT,
    MAX_CLEAN_COMMAND_WATCH_TIMEOUT,
)
from .const import (
    CONF_BASE_URL,
    CONF_ENTRY_CODE,
    CONF_REGION,
    CONF_ROBOROCK_SERVER_URL,
    CONF_SHOW_BACKGROUND,
    CONF_SHOW_ROOMS,
    CONF_SHOW_WALLS,
    CONF_USER_DATA,
    DEFAULT_DRAWABLES,
    DOMAIN,
    DRAWABLES,
    REGION_AUTO,
    REGION_CUSTOM,
    REGION_OPTIONS,
)
from .garage_binding_guard import binding_blocker, binding_changes_control
from .garage_config import (
    CONF_GARAGE_BINDINGS,
    CONF_GARAGE_CONTROL_VERSION,
    DEFAULT_CONTROLLED_EXIT_DISTANCE,
    DEFAULT_CONTROLLED_EXIT_TIMEOUT,
    DOOR_TYPES,
    DOOR_GEOMETRY_FIELDS,
    DOOR_NUMERIC_RANGES,
    DOOR_SWEEP_SIDES,
    DOOR_HINGE_SIDES,
    EVIDENCE_SOURCES,
    exit_distance_from_dock,
    EXIT_DIRECTIONS,
    GARAGE_CONTROL_VERSION,
    INITIALIZED_KEY,
    NUMERIC_RANGES,
    GarageConfigError,
    longest_endpoint_wait,
    visible_timing_fields,
    suggested_timing_values,
    validate_binding,
    validate_binding_ownership,
)
from .server_url import (
    is_official_cloud_url,
    is_valid_server_url,
    normalize_server_url,
)
from .v1_map_position import (
    CONF_V1_MAP_POSITION_POLL_INTERVAL,
    DEFAULT_V1_MAP_POSITION_POLL_INTERVAL,
    MAX_V1_MAP_POSITION_POLL_INTERVAL,
    MIN_V1_MAP_POSITION_POLL_INTERVAL,
    resolve_map_position_intervals,
)
from .v1_status_polling import (
    CONF_V1_LOCAL_STATUS_POLL_INTERVAL,
    DEFAULT_V1_LOCAL_STATUS_POLL_INTERVAL,
    MAX_V1_LOCAL_STATUS_POLL_INTERVAL,
    MIN_V1_LOCAL_STATUS_POLL_INTERVAL,
)
from .v1_stuck_detection import (
    CONF_V1_STUCK_DETECTION_ENABLED,
    CONF_V1_STUCK_RADIUS,
    CONF_V1_STUCK_WINDOW,
    DEFAULT_V1_STUCK_RADIUS,
    DEFAULT_V1_STUCK_WINDOW,
    MAX_V1_STUCK_RADIUS,
    MAX_V1_STUCK_WINDOW,
    MIN_V1_STUCK_RADIUS,
    MIN_V1_STUCK_WINDOW,
)

_LOGGER = logging.getLogger(__name__)


class _OptionsNumberSelector(NumberSelector):
    """Render a number box; let the options step return localized errors.

    FlowManager validates the wire schema before invoking the step. Preserve
    missing/invalid input here so the step can name every offending field.
    """

    def __call__(self, value: Any) -> Any:
        return value


class RoborockFlowHandler(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Roborock Plus."""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._username: str | None = None
        self._client: RoborockApiClient | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        errors: dict[str, str] = {}

        if user_input is not None:
            username = user_input[CONF_USERNAME]
            region = user_input[CONF_REGION]
            self._username = username
            _LOGGER.debug("Requesting code for Roborock account")
            if region == REGION_CUSTOM:
                return await self.async_step_custom_url()
            base_url = None
            if region != REGION_AUTO:
                base_url = f"https://{region}iot.roborock.com"
            self._client = RoborockApiClient(
                username,
                base_url=base_url,
                session=async_get_clientsession(self.hass),
            )
            errors = await self._request_code()
            if not errors:
                return await self.async_step_code()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_REGION, default=REGION_AUTO): SelectSelector(
                        SelectSelectorConfig(
                            options=REGION_OPTIONS,
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key="region",
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_custom_url(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle custom server URL entry.

        Used for self-hosted Roborock servers such as Roborock Local Server,
        where the account is served from a user-provided base URL rather than
        one of the fixed regional cloud endpoints.
        """
        errors: dict[str, str] = {}
        assert self._username
        if user_input is not None:
            url = user_input[CONF_ROBOROCK_SERVER_URL]
            if not is_valid_server_url(url):
                errors[CONF_ROBOROCK_SERVER_URL] = "invalid_url_format"
            else:
                self._client = RoborockApiClient(
                    self._username,
                    base_url=normalize_server_url(url),
                    session=async_get_clientsession(self.hass),
                )
                errors = await self._request_code()
                if not errors:
                    return await self.async_step_code()

        return self.async_show_form(
            step_id="custom_url",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ROBOROCK_SERVER_URL,
                        default=(
                            user_input[CONF_ROBOROCK_SERVER_URL]
                            if user_input is not None
                            else "https://usiot.roborock.com"
                        ),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                }
            ),
            errors=errors,
        )

    async def _request_code(self) -> dict:
        assert self._client
        errors: dict[str, str] = {}
        try:
            await self._client.request_code_v4()
        except RoborockAccountDoesNotExist:
            errors["base"] = "invalid_email"
        except RoborockUrlException:
            errors["base"] = "unknown_url"
        except RoborockInvalidEmail:
            errors["base"] = "invalid_email_format"
        except RoborockTooFrequentCodeRequests:
            errors["base"] = "too_frequent_code_requests"
        except RoborockException:
            _LOGGER.exception("Unexpected exception")
            errors["base"] = "unknown_roborock"
        except Exception:
            _LOGGER.exception("Unexpected exception")
            errors["base"] = "unknown"
        return errors

    async def async_step_code(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        errors: dict[str, str] = {}
        assert self._client
        assert self._username
        if user_input is not None:
            code = user_input[CONF_ENTRY_CODE]
            _LOGGER.debug("Logging into Roborock account using email provided code")
            try:
                user_data = await self._client.code_login_v4(code)
            except RoborockInvalidCode:
                errors["base"] = "invalid_code"
            except RoborockAccountDoesNotExist:
                errors["base"] = "invalid_email_or_region"
            except RoborockException:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown_roborock"
            except Exception:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(user_data.rruid)
                if self.source == SOURCE_REAUTH:
                    self._abort_if_unique_id_mismatch(reason="wrong_account")
                    reauth_entry = self._get_reauth_entry()
                    return self.async_update_reload_and_abort(
                        reauth_entry, data_updates={CONF_USER_DATA: user_data.as_dict()}
                    )
                self._abort_if_unique_id_configured(error="already_configured_account")
                return await self._create_entry(self._client, self._username, user_data)

        return self.async_show_form(
            step_id="code",
            data_schema=vol.Schema({vol.Required(CONF_ENTRY_CODE): str}),
            errors=errors,
        )

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """Handle a flow started by a dhcp discovery."""
        await self._async_handle_discovery_without_unique_id()
        device_registry = dr.async_get(self.hass)
        # A connection is only unique per config entry, so ask for every device
        # matching it: a match owned by this domain means the vacuum is already
        # configured.
        devices = device_registry.async_get_devices(
            connections={
                (dr.CONNECTION_NETWORK_MAC, dr.format_mac(discovery_info.macaddress))
            }
        )
        if any(
            identifier[0] == DOMAIN
            for device in devices
            for identifier in device.identifiers
        ):
            return self.async_abort(reason="already_configured")
        return await self.async_step_user()

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Perform reauth upon an API authentication error."""
        self._username = entry_data[CONF_USERNAME]
        assert self._username
        self._client = RoborockApiClient(
            self._username,
            base_url=entry_data[CONF_BASE_URL],
            session=async_get_clientsession(self.hass),
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm reauth dialog."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._request_code()
            if not errors:
                return await self.async_step_code()
        return self.async_show_form(step_id="reauth_confirm", errors=errors)

    async def _create_entry(
        self, client: RoborockApiClient, username: str, user_data: UserData
    ) -> ConfigFlowResult:
        """Finished config flow and create entry."""
        return self.async_create_entry(
            title=username,
            data={
                CONF_USERNAME: username,
                CONF_USER_DATA: user_data.as_dict(),
                CONF_BASE_URL: await client.base_url,
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: RoborockConfigEntry,
    ) -> RoborockOptionsFlowHandler:
        """Create the options flow."""
        return RoborockOptionsFlowHandler(config_entry)


class RoborockOptionsFlowHandler(OptionsFlow):
    """Handle options; the config-entry update listener owns reloading."""

    def __init__(self, config_entry: RoborockConfigEntry) -> None:
        """Initialize options flow."""
        self.options = deepcopy(dict(config_entry.options))
        self._original_options = deepcopy({
            key: value for key, value in config_entry.options.items() if key != INITIALIZED_KEY
        })
        self._garage_duid: str | None = None
        self._garage_draft: dict[str, Any] | None = None
        self._exit_preview: tuple[Any, str] | None = None
        self._drawables_input: dict[str, Any] | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Separate display preferences from device control."""
        choices = ["drawables"]
        if self._garage_devices():
            choices.append("garage_select")
        return self.async_show_menu(step_id="init", menu_options=choices)

    async def async_step_drawables(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage status polling and map drawable options."""
        errors: dict[str, str] = {}
        invalid_fields: dict[str, str] = {}
        if user_input is not None:
            user_input = dict(user_input)
            # Sections are presentation only; keep the existing options format
            # and accept flat submissions from already-open older forms.
            for group in ("monitoring", "map_display", "legacy_compatibility"):
                values = user_input.pop(group, None)
                if values is not None:
                    user_input.update(values)
            user_input.pop("do_configure_garage", None)  # Never persist a retired navigation field.
            numeric_ranges = {
                CONF_V1_LOCAL_STATUS_POLL_INTERVAL: (MIN_V1_LOCAL_STATUS_POLL_INTERVAL, MAX_V1_LOCAL_STATUS_POLL_INTERVAL),
                CONF_V1_MAP_POSITION_POLL_INTERVAL: (MIN_V1_MAP_POSITION_POLL_INTERVAL, MAX_V1_MAP_POSITION_POLL_INTERVAL),
                CONF_CLEAN_COMMAND_WATCH_TIMEOUT: (0, MAX_CLEAN_COMMAND_WATCH_TIMEOUT),
                CONF_V1_STUCK_WINDOW: (MIN_V1_STUCK_WINDOW, MAX_V1_STUCK_WINDOW),
                CONF_V1_STUCK_RADIUS: (MIN_V1_STUCK_RADIUS, MAX_V1_STUCK_RADIUS),
            }
            entered = {field: user_input.pop(field, None) for field in numeric_ranges}
            for field, (minimum, maximum) in numeric_ranges.items():
                value = entered[field]
                if value is None or value == "":
                    invalid_fields[field] = "required_field"
                    continue
                try:
                    number = float(value)
                except (TypeError, ValueError, OverflowError):
                    invalid_fields[field] = "invalid_monitoring_number"
                    continue
                if isinstance(value, bool) or not math.isfinite(number) or not number.is_integer() or not minimum <= number <= maximum:
                    invalid_fields[field] = "invalid_monitoring_number"
                    continue
                self.options[field] = int(number)
            self._drawables_input = None
            if invalid_fields:
                self._drawables_input = {
                    field: None if (
                        not isinstance(value, (int, float, str)) or isinstance(value, bool)
                        or isinstance(value, float) and not math.isfinite(value)
                    ) else value
                    for field, value in entered.items()
                }
                errors.update({f"monitoring.{field}": reason for field, reason in invalid_fields.items()})
                errors["base"] = (
                    "missing_monitoring_fields" if set(invalid_fields.values()) == {"required_field"}
                    else "invalid_monitoring_fields"
                )
            self.options[CONF_V1_STUCK_DETECTION_ENABLED] = bool(
                user_input.pop(CONF_V1_STUCK_DETECTION_ENABLED, self.options.get(CONF_V1_STUCK_DETECTION_ENABLED, True))
            )
            self.options[CONF_SHOW_BACKGROUND] = user_input.pop(CONF_SHOW_BACKGROUND)
            self.options[CONF_SHOW_ROOMS] = user_input.pop(CONF_SHOW_ROOMS)
            self.options[CONF_SHOW_WALLS] = user_input.pop(CONF_SHOW_WALLS)
            self.options.setdefault(DRAWABLES, {}).update(user_input)
            if not errors:
                return self._finish_options()

        current_interval = self.options.get(
            CONF_V1_LOCAL_STATUS_POLL_INTERVAL,
            DEFAULT_V1_LOCAL_STATUS_POLL_INTERVAL,
        )
        current_map_interval = self.options.get(
            CONF_V1_MAP_POSITION_POLL_INTERVAL,
            DEFAULT_V1_MAP_POSITION_POLL_INTERVAL,
        )
        current_watch_timeout = self.options.get(
            CONF_CLEAN_COMMAND_WATCH_TIMEOUT,
            DEFAULT_CLEAN_COMMAND_WATCH_TIMEOUT,
        )
        current_stuck_window = self.options.get(
            CONF_V1_STUCK_WINDOW,
            DEFAULT_V1_STUCK_WINDOW,
        )
        current_stuck_radius = self.options.get(
            CONF_V1_STUCK_RADIUS,
            DEFAULT_V1_STUCK_RADIUS,
        )
        form_values = {**self.options, **(self._drawables_input or {})}
        data_schema = {
            vol.Optional(
                CONF_V1_LOCAL_STATUS_POLL_INTERVAL,
                description={"suggested_value": form_values.get(CONF_V1_LOCAL_STATUS_POLL_INTERVAL, current_interval)},
            ): _OptionsNumberSelector(
                NumberSelectorConfig(
                    min=MIN_V1_LOCAL_STATUS_POLL_INTERVAL,
                    max=MAX_V1_LOCAL_STATUS_POLL_INTERVAL,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="s",
                ),
            ),
            vol.Optional(
                CONF_V1_MAP_POSITION_POLL_INTERVAL,
                description={"suggested_value": form_values.get(CONF_V1_MAP_POSITION_POLL_INTERVAL, current_map_interval)},
            ): _OptionsNumberSelector(
                NumberSelectorConfig(
                    min=MIN_V1_MAP_POSITION_POLL_INTERVAL,
                    max=MAX_V1_MAP_POSITION_POLL_INTERVAL,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="s",
                ),
            ),
            vol.Optional(
                CONF_CLEAN_COMMAND_WATCH_TIMEOUT,
                description={"suggested_value": form_values.get(CONF_CLEAN_COMMAND_WATCH_TIMEOUT, current_watch_timeout)},
            ): _OptionsNumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=MAX_CLEAN_COMMAND_WATCH_TIMEOUT,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="s",
                ),
            ),
            vol.Optional(
                CONF_V1_STUCK_WINDOW,
                description={"suggested_value": form_values.get(CONF_V1_STUCK_WINDOW, current_stuck_window)},
            ): _OptionsNumberSelector(
                NumberSelectorConfig(
                    min=MIN_V1_STUCK_WINDOW,
                    max=MAX_V1_STUCK_WINDOW,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="s",
                ),
            ),
            vol.Optional(
                CONF_V1_STUCK_RADIUS,
                description={"suggested_value": form_values.get(CONF_V1_STUCK_RADIUS, current_stuck_radius)},
            ): _OptionsNumberSelector(
                NumberSelectorConfig(
                    min=MIN_V1_STUCK_RADIUS,
                    max=MAX_V1_STUCK_RADIUS,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                ),
            ),
        }
        data_schema[
            vol.Required(
                CONF_V1_STUCK_DETECTION_ENABLED,
                default=self.options.get(CONF_V1_STUCK_DETECTION_ENABLED, True),
            )
        ] = bool
        for drawable, default_value in DEFAULT_DRAWABLES.items():
            data_schema[
                vol.Required(
                    drawable.value,
                    default=self.options.get(DRAWABLES, {}).get(
                        drawable, default_value
                    ),
                )
            ] = bool
        data_schema[
            vol.Required(
                CONF_SHOW_BACKGROUND,
                default=self.options.get(CONF_SHOW_BACKGROUND, False),
            )
        ] = bool
        data_schema[
            vol.Required(
                CONF_SHOW_ROOMS,
                default=self.options.get(CONF_SHOW_ROOMS, True),
            )
        ] = bool
        data_schema[
            vol.Required(
                CONF_SHOW_WALLS,
                default=self.options.get(CONF_SHOW_WALLS, True),
            )
        ] = bool
        monitoring_fields = {
            CONF_V1_LOCAL_STATUS_POLL_INTERVAL, CONF_V1_MAP_POSITION_POLL_INTERVAL,
            CONF_CLEAN_COMMAND_WATCH_TIMEOUT, CONF_V1_STUCK_DETECTION_ENABLED,
            CONF_V1_STUCK_WINDOW, CONF_V1_STUCK_RADIUS,
        }
        monitoring_schema = {
            marker: value for marker, value in data_schema.items()
            if marker.schema in monitoring_fields
        }
        map_schema = {
            marker: value for marker, value in data_schema.items()
            if marker.schema not in monitoring_fields
        }
        data_schema = {
            vol.Required("monitoring"): section(
                vol.Schema(monitoring_schema), {"collapsed": False}
            ),
            vol.Required("map_display"): section(
                vol.Schema(map_schema), {"collapsed": True}
            ),
        }
        is_official_cloud = is_official_cloud_url(
            self.config_entry.data.get(CONF_BASE_URL)
        )
        resolved_map_interval, _ = resolve_map_position_intervals(
            self.options,
            is_official_cloud=is_official_cloud,
        )
        placeholders = {
            "current_interval": str(current_interval),
            "current_map_interval": str(int(resolved_map_interval.total_seconds())),
        }
        if invalid_fields:
            translations = await async_get_translations(
                self.hass, self.hass.config.language, "options", {DOMAIN}
            )
            prefix = f"component.{DOMAIN}.options.step.{DRAWABLES}.sections.monitoring.data."
            placeholders["fields"] = ", ".join(
                translations.get(prefix + field, field) for field in invalid_fields
            )
        return self.async_show_form(
            step_id=DRAWABLES,
            data_schema=vol.Schema(data_schema),
            errors=errors,
            description_placeholders=placeholders,
        )

    def _garage_devices(self) -> dict[str, str]:
        """Offer only this entry's supported V1 coordinators."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        return {
            coordinator.duid: coordinator.device.name
            for coordinator in getattr(runtime, "v1", ())
        }

    async def async_step_garage_select(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Skip the picker only when there is exactly one eligible device."""
        devices = self._garage_devices()
        if not devices:
            return self.async_abort(reason="no_supported_v1")
        if user_input is None and len(devices) == 1:
            user_input = {"duid": next(iter(devices))}
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("duid") not in devices:
                errors["base"] = "unsupported_robot"
            else:
                self._garage_duid = user_input["duid"]
                self._garage_draft = None
                self._garage_equal_leaves = False
                self._exit_preview = None
                return await self.async_step_garage_menu()
        return self.async_show_form(
            step_id="garage_select",
            data_schema=vol.Schema({
                vol.Required("duid"): SelectSelector(SelectSelectorConfig(
                    options=[{"value": duid, "label": name} for duid, name in devices.items()],
                    mode=SelectSelectorMode.DROPDOWN,
                )),
            }),
            errors=errors,
        )

    async def async_step_garage_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Only advertise actionable reviews. The review itself rechecks consent."""
        devices = self._garage_devices()
        if self._garage_duid not in devices:
            return self.async_abort(reason="unsupported_robot")
        choices = ["garage_geometry", "garage"]
        saved = self.options.get(CONF_GARAGE_BINDINGS, {}).get(self._garage_duid, {})
        if saved.get("enabled"):
            choices.append("garage_timing")
        special_mode = saved.get("exit_clearance_mode") == "sweep" or saved.get("exit_verification_pending")
        runtime = getattr(self._garage_coordinator(), "garage_runtime", None)
        preview = {}
        if not special_mode and runtime is not None and getattr(runtime, "fixed_review", None):
            preview = runtime.diagnostic_exit_clearance()
        if special_mode or (preview.get("review_revision") and preview.get("revision") and preview.get("target")):
            choices.append("garage_exit")
        return self.async_show_menu(
            step_id="garage_menu", menu_options=choices,
            description_placeholders={"robot": devices[self._garage_duid]},
        )

    async def async_step_garage_exit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Review the server's immutable preview and explicitly request one transition."""
        runtime = getattr(self._garage_coordinator(), "garage_runtime", None)
        if runtime is None:
            return self.async_abort(reason="exit_unavailable")
        preview = runtime.exit_clearance()
        revision = preview.get("revision")
        if not isinstance(revision, str) or not revision:
            return self.async_abort(reason="exit_unavailable")
        if preview["supervision"] != "none":
            actions = ["release"]
        elif preview["mode"] == "sweep":
            approved = self._garage_values().get("exit_auto_close", False)
            actions = ["arm", "sweep", "disable_close" if approved else "enable_close", "legacy"]
        else:
            actions = ["arm", "sweep"]
        errors = {}
        reason = preview.get("reason") or "—"
        if user_input is not None:
            action = user_input.get("action")
            if (not self._exit_preview or self._exit_preview[0] is not runtime
                    or self._exit_preview[1] != revision):
                errors["base"] = "exit_preview_expired"
            elif action not in actions or user_input.get("physical_checked") is not True:
                errors["base"] = "exit_confirmation_required"
            else:
                try:
                    await runtime.async_exit_options(
                        action, revision, lambda binding: self._write_exit_options(runtime, binding)
                    )
                except GarageConfigError as exc:
                    errors["base"] = "exit_change_refused"
                    reason = exc.reason
                else:
                    # The mutation already ran synchronously under the task lock.
                    # HA's OptionsFlowManager skips its second write for data=None.
                    return self.async_create_entry(title="", data=None)
        self._exit_preview = (runtime, revision)
        target = preview.get("target")
        if reason != "—":
            translations = await async_get_translations(
                self.hass, self.hass.config.language, "options", {DOMAIN}
            )
            reason = translations.get(f"component.{DOMAIN}.options.error.{reason}", reason)
        return self.async_show_form(
            step_id="garage_exit",
            data_schema=vol.Schema({
                vol.Required("action"): SelectSelector(SelectSelectorConfig(
                    options=actions, mode=SelectSelectorMode.DROPDOWN,
                    translation_key="garage_exit_action",
                )),
                vol.Optional("physical_checked", default=False): bool,
            }),
            description_placeholders={
                "robot": self._garage_devices()[self._garage_duid],
                "mode": preview["mode"], "supervision": preview["supervision"],
                "geometry": "✓" if preview["geometry_valid"] else "✗",
                "permission": "✓" if preview["permitted"] else "✗",
                "revision": revision, "reason": reason,
                "target": f"({target['x']}, {target['y']}) mm" if target else "—",
            },
            errors=errors,
        )

    def _write_exit_options(self, runtime: Any, binding: dict[str, Any]) -> None:
        """No await between final ownership check, registration and synchronous write."""
        entry = self.config_entry
        duid = self._garage_duid
        current = {k: v for k, v in entry.options.items() if k != INITIALIZED_KEY}
        if (current != self._original_options
                or getattr(self._garage_coordinator(), "garage_runtime", None) is not runtime):
            raise GarageConfigError("options_changed")
        validated = validate_binding(binding)
        self._validate_garage_ownership(validated)
        options = deepcopy(self.options)
        options[CONF_GARAGE_BINDINGS][duid] = validated
        if reason := binding_blocker(self.hass, entry, options[CONF_GARAGE_BINDINGS], reviewed=runtime):
            raise GarageConfigError(reason)
        # A fresh on-site review can keep identical settings. Force exactly one
        # listener reload without storing the live permission in the binding.
        options["exit_review_generation"] = current.get("exit_review_generation", 0) + 1
        options.pop(INITIALIZED_KEY, None)
        pending = self.hass.data.setdefault("roborock_plus_exit_reload", {})
        if entry.entry_id in pending:
            raise GarageConfigError("garage_busy")
        if INITIALIZED_KEY in entry.options:
            options[INITIALIZED_KEY] = deepcopy(entry.options[INITIALIZED_KEY])
        # HA starts listeners eagerly, even before async_update_entry returns.
        # Never allow a handoff until that synchronous write actually succeeded.
        committed = self.hass.loop.create_future()
        expected = {k: v for k, v in options.items() if k != INITIALIZED_KEY}
        pending[entry.entry_id] = (duid, runtime, deepcopy(expected), committed)
        try:
            if not self.hass.config_entries.async_update_entry(entry, options=options):
                raise GarageConfigError("exit_save_failed")
        except Exception as exc:
            committed.set_result(False)
            pending.pop(entry.entry_id, None)
            raise GarageConfigError("exit_save_failed") from exc
        committed.set_result(True)

    def _garage_ownership_entries(self) -> list[tuple[str, Mapping[str, Any], tuple[str, ...]]]:
        """Use pending options for this entry and stored options for all others."""
        entries = []
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            runtime = getattr(entry, "runtime_data", None)
            entries.append((
                entry.entry_id,
                self.options if entry.entry_id == self.config_entry.entry_id else entry.options,
                tuple(coordinator.duid for coordinator in getattr(runtime, "v1", ())),
            ))
        return entries

    def _validate_garage_ownership(self, binding: dict[str, Any]) -> None:
        """Check saved bindings and unresolved legacy users across entries."""
        validate_binding_ownership(
            binding, duid=self._garage_duid,
            entry_id=self.config_entry.entry_id, entries=self._garage_ownership_entries(),
        )

    async def async_step_garage(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose basic settings and sources before showing hardware fields."""
        if self._garage_duid is None:
            return await self.async_step_garage_select()
        values = self._garage_values()
        if user_input is not None:
            values.update(user_input)
            try:
                if not isinstance(values.get("enabled", False), bool):
                    raise GarageConfigError("invalid_boolean_value", "enabled")
                validate_binding({**values, "enabled": False})
                if not values.get("enabled", False):
                    return self._save_garage_binding()
                if not values.get("cover_entity_id"):
                    raise GarageConfigError("missing_safety_configuration", "cover_entity_id")
                if not isinstance(values["cover_entity_id"], str) or not values["cover_entity_id"].startswith("cover."):
                    raise GarageConfigError("invalid_entity_reference", "cover_entity_id")
                if values.get("task_door_mode", "hold_open") not in ("hold_open", "after_exit"):
                    raise GarageConfigError("invalid_task_door_mode", "task_door_mode")
                for direction in ("open", "close"):
                    key = f"{direction}_source"
                    if key not in values:
                        raise GarageConfigError("missing_safety_configuration", key)
                    if values[key] not in EVIDENCE_SOURCES:
                        raise GarageConfigError("invalid_evidence_source", key)
            except GarageConfigError as error:
                return self._garage_error_form(error)
            if self._garage_feedback_fields():
                return await self.async_step_garage_feedback()
            return await self.async_step_garage_timing()
        return self._garage_form("garage")

    def _garage_values(self) -> dict[str, Any]:
        """Keep inactive hardware values while a user changes evidence sources."""
        if self._garage_draft is None:
            self._garage_draft = deepcopy(dict(
                self.options.get(CONF_GARAGE_BINDINGS, {}).get(self._garage_duid, {})
            ))
            self._garage_draft.setdefault('task_door_mode', 'after_exit')
        return self._garage_draft

    async def async_step_garage_geometry(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Keep measurements primary; hardware settings stay on their own pages."""
        if self._garage_duid is None:
            return await self.async_step_garage_select()
        values = self._garage_values()
        if user_input is not None:
            previous_type = values.get('door_type', 'unconfigured')
            submitted = dict(user_input)
            submitted.pop('show_advanced_settings', None)
            equal = submitted.pop('equal_door_leaves', False)
            if not isinstance(equal, bool):
                return self._garage_form('garage_geometry', {'base': 'invalid_boolean_value'})
            values.update(submitted)
            values['geometry_schema'] = 2
            if equal and not getattr(self, '_garage_equal_leaves', False):
                width = values.get('door_width_mm')
                if type(width) in (int, float) and math.isfinite(width) and width > 0:
                    values.setdefault('door_left_leaf_width_mm', width / 2)
                    values.setdefault('door_right_leaf_width_mm', width / 2)
                self._garage_equal_leaves = True
                return self._garage_form('garage_geometry')
            self._garage_equal_leaves = equal
            if values.get('door_type', 'unconfigured') != previous_type:
                return self._garage_form('garage_geometry')
            if values.get('enabled') and not all(
                values.get(key) for key in ('cover_entity_id', 'open_source', 'close_source')
            ):
                return await self.async_step_garage()
            try:
                return self._save_garage_binding()
            except GarageConfigError as error:
                return self._garage_error_form(error)
        return self._garage_form('garage_geometry')

    def _garage_feedback_fields(self) -> tuple[str, ...]:
        values = self._garage_values()
        fields = []
        for direction in ("open", "close"):
            if values.get(f"{direction}_source") == "contact":
                fields.extend((f"{direction}_contact", f"{direction}_contact_state"))
        if "position" in (values.get("open_source"), values.get("close_source")):
            fields.extend(("position_kind", "open_position", "close_position"))
        return tuple(fields)

    async def async_step_garage_feedback(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for only the explicitly selected endpoint sensors and polarity."""
        values = self._garage_values()
        if user_input is not None:
            values.update(user_input)
            try:
                validate_binding({**values, "enabled": False})
                for direction in ("open", "close"):
                    if values.get(f"{direction}_source") == "contact":
                        key = f"{direction}_contact"
                        if not values.get(key) or values.get(f"{direction}_contact_state") not in ("on", "off"):
                            raise GarageConfigError("invalid_contact_configuration", key)
                if "position_kind" in self._garage_feedback_fields():
                    if values.get("position_kind") not in ("measured", "estimated"):
                        raise GarageConfigError("invalid_position_configuration", "position_kind")
                    for key in ("open_position", "close_position"):
                        if key not in values:
                            raise GarageConfigError("missing_safety_configuration", key)
            except GarageConfigError as error:
                return self._garage_error_form(error)
            return await self.async_step_garage_timing()
        return self._garage_form("garage_feedback")

    async def async_step_garage_timing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm only active-source timings, estimation risk and handover."""
        if user_input is not None:
            values = self._garage_values()
            was_enabled = values.get("controlled_exit_enabled", False)
            values.update(user_input)
            if was_enabled is False and values.get("controlled_exit_enabled") is True:
                # The previous schema hid these fields. Let the user review
                # suggestions before the normal validation and save.
                if "controlled_exit_timeout_seconds" not in values or (
                    values.get("exit_clearance_mode", "legacy") == "legacy"
                    and "controlled_exit_distance_mm" not in values
                ):
                    return self._garage_form("garage_timing")
            try:
                return self._save_garage_binding()
            except GarageConfigError as error:
                return self._garage_error_form(error)
        return self._garage_form("garage_timing")

    def _save_garage_binding(self) -> ConfigFlowResult:
        values = self._garage_values()
        if values.get("enabled") and "contact" in (values.get("open_source"), values.get("close_source")):
            values.setdefault("contact_settle_seconds", 0)
        binding = validate_binding(values, supported=self._garage_duid in self._garage_devices())
        saved = self.options.get(CONF_GARAGE_BINDINGS, {}).get(self._garage_duid, {})
        if saved.get("exit_verification_pending") or any(
            binding.get(key) != saved.get(key)
            for key in ("exit_clearance_mode", "exit_verification_pending", "exit_auto_close")
        ):
            return self.async_abort(reason="exit_review_required")
        if binding != saved and saved.get("exit_auto_close"):
            binding["exit_auto_close"] = False
        if binding["enabled"]:
            state = self.hass.states.get(binding["cover_entity_id"])
            # Command capabilities never stand in for physical feedback.
            if state is not None and state.state not in ("unknown", "unavailable"):
                features = state.attributes.get("supported_features", 0)
                required = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
                if not isinstance(features, int) or features & required != required:
                    raise GarageConfigError("unsupported_cover", "cover_entity_id")
                if binding["task_door_mode"] == "after_exit" and not features & CoverEntityFeature.STOP:
                    raise GarageConfigError("unsupported_cover_stop", "cover_entity_id")
            self._validate_garage_ownership(binding)
            if not saved and "door_type" not in binding and "geometry_schema" not in binding:
                # Hardware-first setup: keep validated answers while the user
                # chooses the geometry, including an explicit unconfigured door.
                return self._garage_form("garage_geometry")
        return self._finish_options(binding)

    def _finish_options(self, binding: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Protect settings saved after another editor opened this form."""
        current = self.config_entry.options
        current_settings = {key: value for key, value in current.items() if key != INITIALIZED_KEY}
        if current_settings != self._original_options:
            return self.async_abort(reason="options_changed")
        result = dict(self.options)
        result.pop(INITIALIZED_KEY, None)
        if INITIALIZED_KEY in current:
            result[INITIALIZED_KEY] = deepcopy(current[INITIALIZED_KEY])
        if binding is None:
            return self.async_create_entry(title="", data=result)
        previous = current.get(CONF_GARAGE_BINDINGS, {})
        bindings = {**previous, self._garage_duid: binding}
        result[CONF_GARAGE_BINDINGS] = bindings
        if bindings == previous:
            return self.async_create_entry(title="", data=result)
        entry = self.config_entry
        if reason := binding_blocker(self.hass, entry, bindings):
            raise GarageConfigError(reason)
        # Do not yield between the last observation and the write. Freeze old
        # entries even if HA schedules its update listener for the next turn.
        changing_control = binding_changes_control(previous, bindings)
        if changing_control:
            result[CONF_GARAGE_CONTROL_VERSION] = GARAGE_CONTROL_VERSION
        frozen = entry.runtime_data.v1 if changing_control else ()
        owners = [(c, getattr(c, "garage_setup_error", None)) for c in frozen]
        for coordinator, _ in owners:
            coordinator.garage_setup_error = "garage_reload_blocked"
        try:
            if not self.hass.config_entries.async_update_entry(entry, options=result):
                raise GarageConfigError("garage_write_failed")
        except Exception as exc:
            if entry.options == current:
                for coordinator, error in owners:
                    coordinator.garage_setup_error = error
            raise GarageConfigError("garage_write_failed") from exc
        return self.async_create_entry(title="", data=None)

    def _garage_fields(self, step_id: str) -> tuple[str, ...]:
        if step_id == "garage":
            return ("enabled", "cover_entity_id", "task_door_mode", "open_source", "close_source", "close_permission_entity")
        if step_id == "garage_feedback":
            return self._garage_feedback_fields()
        values = self._garage_values()
        if step_id == 'garage_geometry':
            fields = ['enabled', 'door_type']
            door_type = values.get('door_type', 'unconfigured')
            if door_type in DOOR_TYPES and door_type != 'unconfigured':
                fields.extend(('parked_body_to_door_gap_mm', 'door_width_mm',
                               'door_sweep_side', 'robot_diameter_mm', 'safety_margin_mm'))
                fields.extend({
                    'swing_single': ('door_leaf_width_mm', 'door_hinge_side'),
                    'swing_double': ('equal_door_leaves', 'door_left_leaf_width_mm', 'door_right_leaf_width_mm'),
                    'lift_up': ('door_panel_height_mm',),
                }[door_type])
            return tuple(fields)
        fields = list(visible_timing_fields(values))
        sources = (values.get("open_source"), values.get("close_source"))
        if "timed" in sources or ("position" in sources and values.get("position_kind") == "estimated"):
            fields.append("allow_estimated")
        fields.append("handover_confirmed")
        fields.append("controlled_exit_enabled")
        if values.get("controlled_exit_enabled"):
            # Only ask for the waypoint once the feature is switched on: an
            # off feature should not demand numbers nobody will use.
            if values.get("exit_clearance_mode", "legacy") == "legacy":
                if values.get("door_type", "unconfigured") == "unconfigured":
                    fields.append("controlled_exit_direction")
                fields.append("controlled_exit_distance_mm")
            fields.append("controlled_exit_timeout_seconds")
        return tuple(fields)

    def _garage_coordinator(self) -> Any:
        """Return the selected robot's coordinator, if it is loaded."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        for coordinator in getattr(runtime, "v1", ()):
            if coordinator.duid == self._garage_duid:
                return coordinator
        return None

    def _stored_zone(self, duid: str) -> Any:
        """Return the persisted danger zone for a robot, or None.

        Behind a method so the form logic can be exercised without Home
        Assistant's storage layer: that import reaches into `homeassistant`,
        which the offline harness cannot import.
        """
        try:
            from .safe_zone_store import get_safe_zone_store
        except ImportError:      # offline harness
            return None
        return get_safe_zone_store(self.hass).get_loaded(duid)

    def _exit_geometry(self) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]] | None:
        """Return (dock, zone_min, zone_max) when both are readable.

        Used only to phrase the form. When the map has not loaded there is no
        charger marker, and the form must still render and save -- the operator is
        entering a distance, not a dock position -- so this returns None instead
        of raising.
        """
        coordinator = self._garage_coordinator()
        if coordinator is None:
            return None
        stored = self._stored_zone(coordinator.duid)
        if stored is None:
            return None
        try:
            map_data = coordinator.properties_api.map_content.map_data
            charger = getattr(map_data, "charger", None)
        except (AttributeError, TypeError):
            return None
        if charger is None:
            return None
        dock_x, dock_y = getattr(charger, "x", None), getattr(charger, "y", None)
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   for v in (dock_x, dock_y)):
            return None
        zone = stored.zone
        return (
            (float(dock_x), float(dock_y)),
            (float(zone.min_x), float(zone.min_y)),
            (float(zone.max_x), float(zone.max_y)),
        )

    def _exit_distance_placeholder(self) -> str:
        """Phrase the distance the way the household thinks about it.

        "623mm past the edge" is precise but abstract; "1939mm forward from the
        dock" is the same trip described in the terms the question was asked in.
        """
        values = self._garage_values()
        chinese = self.hass.config.language.lower().startswith("zh")
        if values.get("door_type", "unconfigured") != "unconfigured":
            return (
                "按标定的出柜方向，从防撞范围最外沿再前进所填距离" if chinese else
                "Travel the entered distance beyond the outer edge of the danger zone "
                "in the calibrated exit direction."
            )
        geometry = self._exit_geometry()
        distance = values.get("controlled_exit_distance_mm",
                              DEFAULT_CONTROLLED_EXIT_DISTANCE)
        if geometry is None:
            return ("充电座位置未知，无法换算成「从充电座前进多少」" if chinese else
                    "Dock position unknown. The distance from the dock is unavailable.")
        try:
            total = exit_distance_from_dock(
                dock=geometry[0], zone_min=geometry[1], zone_max=geometry[2],
                direction=values.get("controlled_exit_direction", "auto"),
                distance_mm=float(distance),
            )
        except (TypeError, ValueError):
            return "无法换算" if chinese else "Unable to calculate the distance from the dock."
        if total is None:
            return ("方向未知，无法换算" if chinese else
                    "Exit direction unknown. The distance from the dock is unavailable.")
        return (f"相当于从充电座前进 {total:.0f} mm" if chinese else
                f"Equivalent to traveling {total:.0f} mm from the dock.")

    def _garage_error_form(self, error: GarageConfigError) -> ConfigFlowResult:
        errors = {"base": error.reason}
        if error.field:
            errors[error.field] = error.reason
        for step_id in ("garage_geometry", "garage", "garage_feedback", "garage_timing"):
            if error.field in self._garage_fields(step_id):
                return self._garage_form(step_id, errors)
        if error.field:
            step_id = "garage_feedback" if error.field in (
                "open_contact", "close_contact", "open_contact_state", "close_contact_state",
                "position_kind", "open_position", "close_position",
            ) else "garage_timing"
            # An invalid retained value must be editable even while its source
            # is inactive; otherwise a hidden field would prevent every save.
            return self._garage_form(step_id, errors, extra_fields=(error.field,))
        return self._garage_form("garage_timing", errors)

    def _garage_form(
        self, step_id: str, errors: dict[str, str] | None = None,
        *, extra_fields: tuple[str, ...] = (),
    ) -> ConfigFlowResult:
        values = self._garage_values()
        timing_suggestions = suggested_timing_values(values) if step_id == "garage_timing" else {}
        if step_id == 'garage_geometry':
            timing_suggestions['safety_margin_mm'] = 100
            if values.get('door_type') == 'swing_single':
                timing_suggestions['door_leaf_width_mm'] = values.get('door_width_mm')
        if step_id == "garage_timing":
            # Prefill the waypoint from the measured geometry. These are form
            # defaults only: validation still refuses to enable the feature
            # unless the operator states the values.
            for key, value in (
                ('controlled_exit_direction', 'auto'),
                ('controlled_exit_distance_mm', DEFAULT_CONTROLLED_EXIT_DISTANCE),
                ('controlled_exit_timeout_seconds', DEFAULT_CONTROLLED_EXIT_TIMEOUT),
            ):
                if key not in values:
                    timing_suggestions[key] = value
        def field(key: str, default: Any = None) -> Any:
            # The waypoint numbers are only shown once the switch is on, so they
            # cannot be Required: a hidden Required field would block the form.
            optional = (
                "allow_estimated", "handover_confirmed",
                "controlled_exit_enabled", "controlled_exit_direction",
                "controlled_exit_distance_mm", "controlled_exit_timeout_seconds",
                *DOOR_GEOMETRY_FIELDS,
            )
            marker = vol.Required if step_id in ("garage_feedback", "garage_timing") and key not in optional else vol.Optional
            if key in values and values[key] not in (None, ""):
                return marker(key, default=values[key])
            if default is not None:
                return marker(key, default=default)
            return marker(key)

        def choice(options: list[str], translation_key: str) -> SelectSelector:
            return SelectSelector(SelectSelectorConfig(
                options=options, mode=SelectSelectorMode.DROPDOWN,
                translation_key=translation_key,
            ))

        selectors = {
            field("enabled", False): bool,
            field("cover_entity_id"): EntitySelector(EntitySelectorConfig(domain="cover")),
            field("task_door_mode", "after_exit"): choice(["hold_open", "after_exit"], "garage_task_mode"),
            field('equal_door_leaves', getattr(self, '_garage_equal_leaves', False)): bool,
            field("open_source"): choice(list(EVIDENCE_SOURCES), "garage_evidence_source"),
            field("close_source"): choice(list(EVIDENCE_SOURCES), "garage_evidence_source"),
            field("open_contact"): EntitySelector(EntitySelectorConfig(domain="binary_sensor")),
            field("close_contact"): EntitySelector(EntitySelectorConfig(domain="binary_sensor")),
            field("open_contact_state"): choice(["on", "off"], "garage_contact_state"),
            field("close_contact_state"): choice(["on", "off"], "garage_contact_state"),
            field("position_kind"): choice(["measured", "estimated"], "garage_position_kind"),
            field("close_permission_entity"): EntitySelector(EntitySelectorConfig(domain=["input_boolean", "binary_sensor"])),
            field("allow_estimated", False): bool,
            field("handover_confirmed", False): bool,
            field("controlled_exit_enabled", False): bool,
            field("controlled_exit_direction", "auto"): choice(
                list(EXIT_DIRECTIONS), "garage_exit_direction"),
            field("door_type", "unconfigured"): choice(list(DOOR_TYPES), "garage_door_type"),
            field("door_sweep_side"): choice(list(DOOR_SWEEP_SIDES), "garage_door_sweep_side"),
            field("door_hinge_side"): choice(list(DOOR_HINGE_SIDES), "garage_door_hinge_side"),
        }
        for key, (minimum, maximum) in {
            **NUMERIC_RANGES, **DOOR_NUMERIC_RANGES, 'parked_body_to_door_gap_mm': (0, 65535),
            "open_position": (0, 100), "close_position": (0, 100)
        }.items():
            if key == "controlled_exit_direction":
                continue
            default = timing_suggestions.get(key) if key not in values else None
            selectors[field(key, default)] = NumberSelector(NumberSelectorConfig(
                min=minimum, max=maximum, step=0.1 if key == "door_heading_deg" else 1,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement=(
                    "%" if key.endswith("_position")
                    else "°" if key == "door_heading_deg"
                    else "mm" if key.endswith("_mm")
                    else "s"
                ),
            ))
        visible = (*self._garage_fields(step_id), *extra_fields)
        data_schema = {key: selector for key, selector in selectors.items() if key.schema in visible}
        placeholders = {"robot": self._garage_devices().get(self._garage_duid, self._garage_duid)}
        if step_id == 'garage_geometry':
            saved = self.options.get('garage_bindings', {}).get(self._garage_duid, {})
            placeholders['saved_margin'] = str(saved.get('safety_margin_mm', '—'))
            placeholders['saved_leaf'] = str(saved.get('door_leaf_width_mm', '—'))
        if step_id == "garage_timing":
            placeholders["exit_from_dock"] = (
                self._exit_distance_placeholder()
                if values.get("controlled_exit_enabled")
                and values.get("exit_clearance_mode", "legacy") == "legacy"
                else ""
            )
        if errors and "operation_timeout_too_short" in errors.values():
            placeholders.update(
                current_timeout=f"{values['operation_timeout_seconds']:g}",
                required_wait=f"{longest_endpoint_wait(values):g}",
            )
        return self.async_show_form(
            step_id=step_id, data_schema=vol.Schema(data_schema), errors=errors or {},
            description_placeholders=placeholders,
        )
