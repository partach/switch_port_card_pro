"""The diagnostics download."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

from custom_components.switch_port_card_pro.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .common import PKG, RX, STATUS, TX, FakeSwitch, make_entry


async def test_diagnostics_hide_the_community_and_show_the_state(hass):
    entry = make_entry(hass, data={"host": "10.0.0.1", "community": "s3cret", "snmp_port": 161})
    switch = FakeSwitch({STATUS: {1: 1, 2: 2}, RX: {1: 5, 2: 5}, TX: {1: 5, 2: 5}})
    with switch.patched(), patch(f"{PKG}.discover_physical_ports", AsyncMock(return_value={})):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert "s3cret" not in str(diagnostics)
    assert diagnostics["entry"]["data"]["host"] == "10.0.0.1"
    coordinator = diagnostics["coordinator"]
    assert coordinator["snmp_version"] == "v2c"
    assert coordinator["getbulk"] == "yes"
    assert coordinator["traffic_counters"] == "32-bit"
    assert coordinator["data"]["ports"]["1"]["status"] == "on"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_diagnostics_for_a_switch_that_is_not_set_up(hass):
    entry = make_entry(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["coordinator"] is None
    assert diagnostics["entry"]["data"]["community"] == "**REDACTED**"
