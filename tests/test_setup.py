"""Setting up, migrating and unloading a config entry."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.switch_port_card_pro import _migrate_host_ids
from custom_components.switch_port_card_pro.const import DOMAIN

from .common import IFSPEED, PKG, RX, STATUS, TX, FakeSwitch, make_entry

OLD, NEW = "192.168.1.10", "192.168.1.20"


def _detected(count: int, manufacturer: str = "Zyxel") -> dict:
    return {
        port: {
            "if_index": 100 + port, "name": f"Port {port}", "if_descr": f"eth{port}", "is_sfp": False,
            "is_copper": True, "detection": "default_copper", "speed_mbps": 1000, "manufacturer": manufacturer,
        }
        for port in range(1, count + 1)
    }


async def _setup(hass, entry, switch=None, detected=None):
    switch = switch or FakeSwitch({STATUS: {1: 1, 2: 1}})
    with switch.patched(), patch(f"{PKG}.discover_physical_ports", AsyncMock(return_value=detected or {})) as discover:
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return switch, discover


# --------------------------------------------------------------------------
# Reachability
# --------------------------------------------------------------------------
async def test_silent_switch_is_retried_without_running_discovery(hass):
    entry = make_entry(hass)
    _switch, discover = await _setup(hass, entry, FakeSwitch(reachable=False))
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "No SNMP response from 10.0.0.1:161" in (entry.reason or "")
    discover.assert_not_awaited()


async def test_reachable_switch_loads_and_unloads(hass):
    entry = make_entry(hass)
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.switch_10_0_0_1_port_1_status").state == "on"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.entry_id not in hass.data[DOMAIN]


async def test_switch_going_offline_makes_entities_unavailable(hass):
    entry = make_entry(hass)
    switch, _ = await _setup(hass, entry, FakeSwitch({STATUS: {1: 1, 2: 1}, RX: {1: 1, 2: 1}, TX: {1: 1, 2: 1}}))
    coordinator = hass.data[DOMAIN][entry.entry_id]
    switch.reachable = False
    with switch.patched():
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert hass.states.get("sensor.switch_10_0_0_1_port_1_status").state == "unavailable"
    await hass.config_entries.async_unload(entry.entry_id)


# --------------------------------------------------------------------------
# Ports, OIDs, device
# --------------------------------------------------------------------------
async def test_only_the_selected_ports_are_monitored(hass):
    """Deselected ports in between used to be monitored anyway."""
    entry = make_entry(hass, options={"snmp_version": "v2c", "ports": [1, 2, 4, 6]})
    await _setup(hass, entry, detected=_detected(8))
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator.ports == [1, 2, 4, 6]
    assert hass.states.get("sensor.switch_10_0_0_1_port_3_status") is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_entities_of_deselected_ports_are_removed(hass):
    """A port taken out of the selection used to stay behind as a dead entity."""
    entry = make_entry(hass, options={"snmp_version": "v2c", "ports": [1, 2]})
    ent_reg = er.async_get(hass)
    prefix = f"{entry.entry_id}_10.0.0.1"
    kept = ent_reg.async_get_or_create("sensor", DOMAIN, f"{prefix}_port_2_status", config_entry=entry)
    gone = ent_reg.async_get_or_create("sensor", DOMAIN, f"{prefix}_port_3_status", config_entry=entry)
    firmware = ent_reg.async_get_or_create("sensor", DOMAIN, f"{entry.entry_id}_firmware", config_entry=entry)
    other = make_entry(hass, host="10.0.0.2", options={"snmp_version": "v2c", "ports": [1, 2, 3]})
    foreign = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{other.entry_id}_10.0.0.2_port_3_status", config_entry=other
    )

    await _setup(hass, entry, detected=_detected(8))

    assert ent_reg.async_get(gone.entity_id) is None
    assert ent_reg.async_get(kept.entity_id) is not None
    assert ent_reg.async_get(firmware.entity_id) is not None
    assert ent_reg.async_get(foreign.entity_id) is not None  # another switch, where port 3 is selected
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_unload(other.entry_id)


async def test_failed_detection_on_first_setup_removes_nothing(hass):
    """Without a stored selection the 8-port fallback is a guess, not a choice."""
    entry = make_entry(hass, options={"snmp_version": "v2c"})
    ent_reg = er.async_get(hass)
    port_12 = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_10.0.0.1_port_12_status", config_entry=entry
    )
    await _setup(hass, entry)
    assert ent_reg.async_get(port_12.entity_id) is not None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_first_setup_selects_every_detected_port(hass):
    entry = make_entry(hass, options={"snmp_version": "v2c"})
    await _setup(hass, entry, detected=_detected(5))
    assert entry.options["ports"] == [1, 2, 3, 4, 5]
    assert hass.data[DOMAIN][entry.entry_id].ports == [1, 2, 3, 4, 5]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_stored_oids_are_cleaned_and_the_host_trimmed(hass):
    entry = make_entry(
        hass,
        data={"host": " 10.0.0.1 ", "community": "public", "snmp_port": 161},
        options={"snmp_version": "v2c", "ports": [1], "oid_status": ".1.3.6.1.2.1.2.2.1.8 ", "oid_cpu": " "},
    )
    switch, _ = await _setup(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator.host == "10.0.0.1"
    assert coordinator.base_oids["status"] == STATUS
    assert coordinator.system_oids["cpu"] == ""
    assert switch.walked(STATUS) >= 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_device_shows_the_detected_manufacturer_and_hostname(hass):
    sysname = "1.3.6.1.2.1.1.5.0"
    entry = make_entry(hass, options={"snmp_version": "v2c", "ports": [1]})
    switch = FakeSwitch({STATUS: {101: 1}, IFSPEED: {101: 10**9}}, system={sysname: "core-sw"})
    await _setup(hass, entry, switch, detected=_detected(1, manufacturer="MikroTik"))
    coordinator = hass.data[DOMAIN][entry.entry_id]
    with switch.patched():
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    assert device.manufacturer == "MikroTik"
    assert device.name == "core-sw"
    await hass.config_entries.async_unload(entry.entry_id)


# --------------------------------------------------------------------------
# Migrations
# --------------------------------------------------------------------------
async def test_entry_from_1_0_5_moves_to_port_161(hass, caplog):
    """Up to 1.0.5 the stored port was ignored and 161 used."""
    caplog.set_level(logging.INFO, logger=PKG)
    entry = make_entry(hass, port=1234, minor_version=1, options={"snmp_version": "v2c", "ports": [1], "snmp_port": 999})
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["snmp_port"] == 161
    assert entry.minor_version == 2
    assert "snmp_port" not in entry.options
    assert hass.data[DOMAIN][entry.entry_id].snmp_port == 161
    assert "SNMP port set to 161 (stored value 1234 was ignored up to 1.0.5)" in caplog.text
    await hass.config_entries.async_unload(entry.entry_id)


async def test_current_entry_keeps_its_port(hass):
    entry = make_entry(hass, port=1161)
    await _setup(hass, entry)
    assert hass.data[DOMAIN][entry.entry_id].snmp_port == 1161
    await hass.config_entries.async_unload(entry.entry_id)


async def test_entry_from_a_newer_version_is_refused(hass):
    entry = make_entry(hass, version=2)
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_changing_the_address_keeps_entities_and_device(hass):
    entry = make_entry(hass, host=OLD)
    ent_reg, dev_reg = er.async_get(hass), dr.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{entry.entry_id}_{OLD}")}
    )
    port = ent_reg.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_{OLD}_port_3_status", config_entry=entry,
        device_id=device.id, suggested_object_id="switch_port_3_status",
    )
    firmware = ent_reg.async_get_or_create("sensor", DOMAIN, f"{entry.entry_id}_firmware", config_entry=entry)

    _migrate_host_ids(hass, entry, NEW)
    _migrate_host_ids(hass, entry, NEW)  # running it again changes nothing

    moved = ent_reg.async_get(port.entity_id)
    assert moved.unique_id == f"{entry.entry_id}_{NEW}_port_3_status"
    assert moved.entity_id == "sensor.switch_port_3_status"
    assert ent_reg.async_get(firmware.entity_id).unique_id == f"{entry.entry_id}_firmware"
    assert dev_reg.async_get(device.id).identifiers == {(DOMAIN, f"{entry.entry_id}_{NEW}")}
