"""Config Flow for Switch Port Card Pro."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

# import homeassistant.helpers.selector as selector
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import config_validation as cv

from .const import (
    CONF_COMMUNITY,
    CONF_HOST,
    CONF_PORTS,
    CONF_SNMP_PORT,
    DEFAULT_BASE_OIDS,
    DEFAULT_PORTS,
    DEFAULT_SNMP_PORT,
    DEFAULT_SYSTEM_OIDS,
    DOMAIN,
    SNMP_VERSION_TO_MP_MODEL,
)
from .snmp_helper import async_snmp_reachable, is_valid_oid, normalize_oid

_LOGGER = logging.getLogger(__name__)

_PORT_NUMBER = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))

# --- Initial setup schema ---
STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_COMMUNITY, default="public"): str,
        vol.Required(CONF_SNMP_PORT, default=DEFAULT_SNMP_PORT): _PORT_NUMBER,
    }
)

# Option name -> default OID, in the order shown in the options form.
_OID_OPTIONS: dict[str, str] = {
    # --- Port OIDs ---
    "oid_rx": DEFAULT_BASE_OIDS["rx"],
    "oid_tx": DEFAULT_BASE_OIDS["tx"],
    "oid_status": DEFAULT_BASE_OIDS["status"],
    "oid_speed": DEFAULT_BASE_OIDS["speed"],
    "oid_name": DEFAULT_BASE_OIDS.get("name", ""),
    "oid_vlan": DEFAULT_BASE_OIDS.get("vlan", ""),
    # --- System OIDs ---
    "oid_cpu": DEFAULT_SYSTEM_OIDS.get("cpu", ""),
    "oid_firmware": DEFAULT_SYSTEM_OIDS.get("firmware", ""),
    "oid_memory": DEFAULT_SYSTEM_OIDS.get("memory", ""),
    "oid_hostname": DEFAULT_SYSTEM_OIDS.get("hostname", ""),
    "oid_uptime": DEFAULT_SYSTEM_OIDS.get("uptime", ""),
    "oid_poe_power": DEFAULT_BASE_OIDS.get("poe_power", ""),
    "oid_poe_status": DEFAULT_BASE_OIDS.get("poe_status", ""),
    "oid_custom": DEFAULT_SYSTEM_OIDS.get("custom", ""),
    "oid_port_custom": DEFAULT_BASE_OIDS.get("port_custom", ""),
}
# Without these the integration shows nothing: emptying one restores its default.
_REQUIRED_OIDS = ("oid_rx", "oid_tx", "oid_status", "oid_speed")
_MIN_SELECTABLE_PORTS = 99


async def async_detect_snmp_version(
    hass: HomeAssistant, host: str, community: str, snmp_port: int, preferred: str = "v2c"
) -> str | None:
    """Return the SNMP version the switch answers ("v2c" or "v1"), or None if it is silent.

    The preferred version is tried first. Old switches (and e.g. MikroTik SwOS)
    only speak v1 and drop v2c requests without an answer.
    """
    versions = [preferred, *(v for v in ("v2c", "v1") if v != preferred)]
    for version in versions:
        if await async_snmp_reachable(
            hass, host, community, snmp_port, SNMP_VERSION_TO_MP_MODEL.get(version, 1), retries=1
        ):
            return version
    return None


class SwitchPortCardProConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for Switch Port Card Pro."""

    VERSION = 1
    # 2: the stored SNMP port is used (see async_migrate_entry in __init__.py)
    MINOR_VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Initial setup step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            await self.async_set_unique_id(host.lower())
            self._abort_if_unique_id_configured()

            # Connection test: the switch has to answer, on SNMP v2c or v1.
            snmp_version = None
            try:
                snmp_version = await async_detect_snmp_version(
                    self.hass, host, user_input[CONF_COMMUNITY], user_input[CONF_SNMP_PORT]
                )
                if snmp_version is None:
                    errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during connection test")
                errors["base"] = "unknown"

            if not errors:
                # Create entry with data and initial default options
                return self.async_create_entry(
                    title=host,
                    data={
                        CONF_HOST: host,
                        CONF_COMMUNITY: user_input[CONF_COMMUNITY],
                        CONF_SNMP_PORT: user_input[CONF_SNMP_PORT],
                    },
                    options={
                        "snmp_version": snmp_version,
                        **_OID_OPTIONS,
                        "update_interval": 20,
                    },
                )

        schema = STEP_USER_SCHEMA
        if user_input is not None:
            # keep what was typed when the form comes back with an error
            schema = self.add_suggested_values_to_schema(STEP_USER_SCHEMA, user_input)

        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Change the switch's address, community or SNMP port."""
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()

            # The host is the unique ID: refuse one another entry already uses.
            for other in self._async_current_entries(include_ignore=False):
                if other.entry_id != entry.entry_id and other.unique_id == host.lower():
                    return self.async_abort(reason="already_configured")

            current_version = entry.options.get("snmp_version", "v2c")
            snmp_version = await async_detect_snmp_version(
                self.hass,
                host,
                user_input[CONF_COMMUNITY],
                user_input[CONF_SNMP_PORT],
                preferred=current_version if current_version in ("v1", "v2c") else "v2c",
            )
            if snmp_version is None:
                errors["base"] = "cannot_connect"
            else:
                old_host = entry.data[CONF_HOST]
                changed = self.hass.config_entries.async_update_entry(
                    entry,
                    # Keep a title the user renamed; follow the host otherwise.
                    title=host if entry.title == old_host else entry.title,
                    unique_id=host.lower(),
                    data={
                        **entry.data,
                        CONF_HOST: host,
                        CONF_COMMUNITY: user_input[CONF_COMMUNITY],
                        CONF_SNMP_PORT: user_input[CONF_SNMP_PORT],
                    },
                    # the switch answered on this version (it may differ from the stored one)
                    options={**entry.options, "snmp_version": snmp_version},
                )
                # A loaded entry reloads through its update listener. One that
                # failed to set up (e.g. the old address is unreachable) has no
                # listener, so reload it here.
                if entry.state is not ConfigEntryState.LOADED or not changed:
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(entry.entry_id)
                    )
                return self.async_abort(reason="reconfigure_successful")

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
                vol.Required(
                    CONF_COMMUNITY, default=entry.data.get(CONF_COMMUNITY, "public")
                ): str,
                vol.Required(
                    CONF_SNMP_PORT,
                    default=entry.data.get(CONF_SNMP_PORT, DEFAULT_SNMP_PORT),
                ): _PORT_NUMBER,
            }
        )
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        """Return options flow."""
        return SwitchPortCardProOptionsFlow(config_entry)


class SwitchPortCardProOptionsFlow(config_entries.OptionsFlow):
    """Options flow for Switch Port Card Pro."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize."""
     #   self.config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        return await self.async_step_options(user_input)

    async def async_step_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle options."""
        current = self.config_entry.options
        errors: dict[str, str] = {}

        if user_input is not None:
            # Convert port strings (from multi-select) to integers for saving
            if CONF_PORTS in user_input and isinstance(user_input[CONF_PORTS], list):
                user_input[CONF_PORTS] = [int(p) for p in user_input[CONF_PORTS]]

            # An emptied text field is not sent at all: that means "no OID".
            for key, default in _OID_OPTIONS.items():
                oid = normalize_oid(user_input.get(key))
                if not oid and key in _REQUIRED_OIDS:
                    oid = default
                if oid and not is_valid_oid(oid):
                    errors[key] = "invalid_oid"
                user_input[key] = oid

            if not errors:
                try:
                    new = {**current, **user_input}
                    return self.async_create_entry(title="", data=new)
                except Exception:
                    _LOGGER.exception("Error saving options")
                    return self.async_abort(reason="Error storing input")

        values = {**current, **(user_input or {})}

        # Offer every port the switch has: at least 99, more for big stacks.
        selected_ports = [int(p) for p in values.get(CONF_PORTS, DEFAULT_PORTS)]
        coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        detected_ports = [int(p) for p in (getattr(coordinator, "port_mapping", None) or {})]
        max_port = max([_MIN_SELECTABLE_PORTS, *selected_ports, *detected_ports])
        ports_dict = {str(i): str(i) for i in range(1, max_port + 1)}

        # --- Options Schema ---
        fields: dict[Any, Any] = {
            vol.Optional(
                "update_interval",
                default=values.get("update_interval", 20)
            ): cv.positive_int,
            vol.Optional(
                CONF_PORTS,
                default=[str(p) for p in selected_ports],
            ): cv.multi_select(ports_dict),
        }
        # suggested_value (not default) so that a field can be emptied again
        for key, default in _OID_OPTIONS.items():
            fields[
                vol.Optional(key, description={"suggested_value": values.get(key, default)})
            ] = cv.string
        fields[
            vol.Optional(
                "snmp_version",
                default=values.get("snmp_version", "v2c"),
            )
        ] = vol.In({"v2c": "v2c", "v1": "v1"})

        return self.async_show_form(
            step_id="options",
            data_schema=vol.Schema(fields),
            errors=errors,
        )
