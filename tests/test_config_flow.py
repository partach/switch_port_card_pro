"""The add, reconfigure and options forms."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType

from custom_components.switch_port_card_pro import async_options_updated
from custom_components.switch_port_card_pro.const import DOMAIN

from .common import PKG, make_entry

OLD, NEW = "192.168.1.10", "192.168.1.20"


def _answers_on(*versions: str):
    """A switch that answers only on the given SNMP versions."""
    wanted = {{"v1": 0, "v2c": 1}[v] for v in versions}

    async def probe(hass, host, community, port, mp_model=1, **kwargs):
        return mp_model in wanted

    return patch(f"{PKG}.config_flow.async_snmp_reachable", side_effect=probe)


async def _add(hass, user_input):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


# --------------------------------------------------------------------------
# Add switch
# --------------------------------------------------------------------------
async def test_add_form_defaults(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    keys = {str(key): key for key in result["data_schema"].schema}
    assert keys["snmp_port"].default() == 161
    assert keys["community"].default() == "public"


async def test_add_switch_stores_the_version_that_answered(hass):
    with _answers_on("v2c", "v1"), patch(f"{PKG}.async_setup_entry", AsyncMock(return_value=True)):
        result = await _add(hass, {"host": " 10.0.0.9 ", "community": "public", "snmp_port": 16161})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.data == {"host": "10.0.0.9", "community": "public", "snmp_port": 16161}
    assert entry.unique_id == "10.0.0.9"
    assert entry.title == "10.0.0.9"
    assert entry.options["snmp_version"] == "v2c"
    assert entry.options["oid_status"] == "1.3.6.1.2.1.2.2.1.8"
    assert entry.minor_version == 2


async def test_add_v1_only_switch(hass):
    """Old switches and MikroTik SwOS drop v2c requests without an answer."""
    with _answers_on("v1"), patch(f"{PKG}.async_setup_entry", AsyncMock(return_value=True)):
        result = await _add(hass, {"host": "10.0.0.9", "community": "public", "snmp_port": 161})
        await hass.async_block_till_done()
    assert result["result"].options["snmp_version"] == "v1"


async def test_add_switch_that_does_not_answer(hass):
    with _answers_on():
        result = await _add(hass, {"host": "10.0.0.9", "community": "public", "snmp_port": 161})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_snmp_port_range(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    schema = result["data_schema"]
    assert schema({"host": "h", "community": "c", "snmp_port": 65535})["snmp_port"] == 65535
    with pytest.raises(vol.Invalid):
        schema({"host": "h", "community": "c", "snmp_port": 70000})


# --------------------------------------------------------------------------
# Reconfigure
# --------------------------------------------------------------------------
async def _reconfigure(hass, entry, user_input):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)
    await hass.async_block_till_done()
    return result


async def test_reconfigure_changes_the_address(hass):
    entry = make_entry(hass, host=OLD)
    with _answers_on("v2c"), patch(f"{PKG}.async_setup_entry", AsyncMock(return_value=True)) as setup:
        result = await _reconfigure(hass, entry, {"host": f" {NEW} ", "community": "private", "snmp_port": 1161})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {"host": NEW, "community": "private", "snmp_port": 1161}
    assert entry.unique_id == NEW
    assert entry.title == NEW
    assert setup.await_count == 1  # the entry was not loaded, so the flow reloaded it


async def test_reconfigure_keeps_a_renamed_title(hass):
    entry = make_entry(hass, host=OLD, title="Core switch")
    with _answers_on("v2c"), patch(f"{PKG}.async_setup_entry", AsyncMock(return_value=True)):
        await _reconfigure(hass, entry, {"host": NEW, "community": "public", "snmp_port": 161})
    assert entry.title == "Core switch"
    assert entry.data["host"] == NEW


async def test_reconfigure_notices_a_v1_only_switch(hass):
    entry = make_entry(hass, host=OLD)
    with _answers_on("v1"), patch(f"{PKG}.async_setup_entry", AsyncMock(return_value=True)):
        await _reconfigure(hass, entry, {"host": NEW, "community": "public", "snmp_port": 161})
    assert entry.options["snmp_version"] == "v1"


async def test_reconfigure_to_a_silent_address_changes_nothing(hass):
    entry = make_entry(hass, host=OLD)
    with _answers_on():
        result = await _reconfigure(hass, entry, {"host": NEW, "community": "public", "snmp_port": 161})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data["host"] == OLD


async def test_reconfigure_refuses_another_switchs_address(hass):
    entry = make_entry(hass, host=OLD)
    make_entry(hass, host=NEW)
    with _answers_on("v2c"):
        result = await _reconfigure(hass, entry, {"host": NEW, "community": "public", "snmp_port": 161})
    assert result["reason"] == "already_configured"
    assert entry.data["host"] == OLD


async def test_reconfigure_reloads_a_loaded_entry_once(hass):
    entry = make_entry(hass, host=OLD)

    async def fake_setup(hass, config_entry):
        config_entry.async_on_unload(config_entry.add_update_listener(async_options_updated))
        return True

    with (
        _answers_on("v2c"),
        patch(f"{PKG}.async_setup_entry", side_effect=fake_setup) as setup,
        patch(f"{PKG}.async_unload_entry", AsyncMock(return_value=True)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await _reconfigure(hass, entry, {"host": NEW, "community": "public", "snmp_port": 161})
    assert setup.call_count == 2
    assert entry.state is ConfigEntryState.LOADED


# --------------------------------------------------------------------------
# Options
# --------------------------------------------------------------------------
async def _options(hass, entry, user_input):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "options"
    return await hass.config_entries.options.async_configure(result["flow_id"], user_input)


async def test_options_clean_pasted_oids(hass):
    entry = make_entry(hass)
    result = await _options(hass, entry, {
        "ports": ["1", "2", "4"],
        "oid_status": ".1.3.6.1.2.1.2.2.1.8",
        "oid_rx": " 1.3.6.1.2.1.31.1.1.1.6 ",
        "oid_tx": "1.3.6.1.2.1.31.1.1.1.10.",
        "oid_speed": "1.3.6.1.2.1.2.2.1.5",
    })
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["oid_status"] == "1.3.6.1.2.1.2.2.1.8"
    assert result["data"]["oid_rx"] == "1.3.6.1.2.1.31.1.1.1.6"
    assert result["data"]["oid_tx"] == "1.3.6.1.2.1.31.1.1.1.10"
    assert result["data"]["ports"] == [1, 2, 4]


async def test_options_reject_text_that_is_not_an_oid(hass):
    entry = make_entry(hass)
    result = await _options(hass, entry, {"oid_cpu": "ifInOctets", "oid_memory": "1.3.6.1.4.1.9.9.48.1.1.1.5.1"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"oid_cpu": "invalid_oid"}


async def test_an_emptied_oid_is_removed_and_a_required_one_restored(hass):
    """The browser does not send emptied text fields at all."""
    entry = make_entry(hass, options={
        "snmp_version": "v2c", "ports": [1],
        "oid_poe_power": "1.3.6.1.2.1.105.1.1.1.6", "oid_status": "1.3.6.1.4.1.1.1",
    })
    result = await _options(hass, entry, {"oid_rx": "1.3.6.1.2.1.2.2.1.10"})
    assert result["data"]["oid_poe_power"] == ""
    assert result["data"]["oid_status"] == "1.3.6.1.2.1.2.2.1.8"


async def test_options_form_fits_a_stack_with_more_than_99_ports(hass):
    """It could not be saved: '100 is not a valid option'."""
    ports = list(range(1, 105))
    entry = make_entry(hass, options={"snmp_version": "v2c", "ports": ports})
    result = await _options(hass, entry, {"ports": [str(p) for p in ports]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["ports"] == ports
