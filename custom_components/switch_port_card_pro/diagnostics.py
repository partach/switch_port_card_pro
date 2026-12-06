"""Diagnostics for Switch Port Card Pro (Settings -> Devices & services -> Download diagnostics)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_COMMUNITY, DOMAIN

# The community string is the switch's SNMP password.
TO_REDACT = {CONF_COMMUNITY}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return what is needed to see why a switch shows what it shows."""
    diagnostics: dict[str, Any] = {
        "entry": {
            "title": entry.title,
            "version": entry.version,
            "minor_version": entry.minor_version,
            "state": str(entry.state),
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
    }

    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None:
        diagnostics["coordinator"] = None  # not set up, e.g. the switch does not answer
        return diagnostics

    data = coordinator.data
    diagnostics["coordinator"] = {
        "host": coordinator.host,
        "snmp_port": coordinator.snmp_port,
        "snmp_version": {0: "v1", 1: "v2c"}.get(coordinator.mp_model, coordinator.mp_model),
        "update_seconds": coordinator.update_seconds,
        "last_update_success": coordinator.last_update_success,
        "manufacturer": getattr(coordinator, "manufacturer", None),
        "ports": list(coordinator.ports),
        "port_mapping": {str(port): info for port, info in (coordinator.port_mapping or {}).items()},
        "base_oids": dict(coordinator.base_oids),
        "system_oids": dict(coordinator.system_oids),
        "traffic_counters": {True: "64-bit", False: "32-bit", None: "not decided"}[coordinator._use_hc],
        "getbulk": {True: "yes", False: "no (GETNEXT)", None: "not verified"}[coordinator._bulk],
        "ifhighspeed_supported": coordinator._high_speed_supported,
        "data": None
        if data is None
        else {
            "bandwidth_mbps": data.bandwidth_mbps,
            "system": data.system,
            "ports": data.ports,
        },
    }
    return diagnostics
