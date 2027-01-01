"""PoE power and status, numeric and as text (e.g. D-Link DGS-1210)."""
from __future__ import annotations

import pytest

from custom_components.switch_port_card_pro.sensor import (
    PortStatusSensor,
    _poe_power_mw,
    _poe_status_value,
)

from .common import BASE_OIDS, IFSPEED, STATUS, FakeSwitch, make_coordinator, poll

# D-Link DGS-1210 (DLINK-DGS-1210-Fx-SERIES-MIB): sysPoEPortSettingEntry is
# indexed {poeportgroup, poeportid}; poePortPower and poePortStatus are text.
DLINK_POWER = "1.3.6.1.4.1.171.11.153.1000.22.1.1.9"
DLINK_STATUS = "1.3.6.1.4.1.171.11.153.1000.22.1.1.99"
CISCO_POWER = "1.3.6.1.4.1.9.9.402.1.2.1.10"  # cpeExtPsePortPwrConsumption, mW
PETH_STATUS = "1.3.6.1.2.1.105.1.1.1.6"  # pethPsePortDetectionStatus


def _table(values: dict) -> dict[str, str]:
    return {f"1.2.3.{index}": value for index, value in values.items()}


def _mw(values: dict) -> dict[int, int]:
    return {int(oid.rsplit(".", 1)[1]): mw for oid, mw in _poe_power_mw(_table(values)).items()}


def test_integer_milliwatts_are_unchanged():
    assert _mw({1: "15400", 2: "0", 3: 4400}) == {1: 15400, 2: 0, 3: 4400}


def test_decimal_watts_become_milliwatts():
    assert _mw({1: "4.4", 2: "0.0", 3: '"21.8"', 4: " 2.3 "}) == {1: 4400, 2: 0, 3: 21800, 4: 2300}


def test_the_unit_is_decided_for_the_whole_table():
    """A port reading "5" next to ports reading "4.4" is 5 W, not 5 mW."""
    assert _mw({1: "4.4", 2: "5", 3: "0"}) == {1: 4400, 2: 5000, 3: 0}


def test_values_that_are_not_numbers_are_skipped():
    """One odd value must not fail the whole poll ("inf" used to raise)."""
    assert _mw({1: "4.4", 2: "inf", 3: "nan", 4: "", 5: "N/A"}) == {1: 4400}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("POWER ON", 1),
        ("POWER OFF", 0),
        ('"POWER ON"', 1),
        ("power on", 1),
        ("Delivering Power", 1),
        ("deliveringPower", 1),
        ("ON (class 3)", 1),
        ("Searching", 0),
        ("Disabled", 0),
        ("Fault", 0),
        ("3", 3),
        (2, 2),
        ("", None),
        ("  ", None),
    ],
)
def test_status_values(raw, expected):
    assert _poe_status_value(raw) == expected


async def test_dlink_text_tables_end_to_end(hass):
    switch = FakeSwitch({
        STATUS: {1: 1, 2: 1, 3: 1},
        IFSPEED: {1: 10**9, 2: 10**9, 3: 10**9},
        DLINK_POWER: {"1.1": "4.4", "1.2": "0.0", "1.3": "15.5"},
        DLINK_STATUS: {"1.1": "POWER ON", "1.2": "POWER OFF", "1.3": "POWER ON"},
    })
    coordinator = make_coordinator(
        hass, [1, 2, 3], base=BASE_OIDS | {"poe_power": DLINK_POWER, "poe_status": DLINK_STATUS}
    )
    coordinator.data = await poll(coordinator, switch)
    assert coordinator.data.system["poe_total_watts"] == 19.9
    attrs = {port: PortStatusSensor(coordinator, "e", port).extra_state_attributes for port in (1, 2, 3)}
    assert (attrs[1]["poe_power_watts"], attrs[1]["poe_enabled"]) == (4.4, True)
    assert (attrs[2]["poe_power_watts"], attrs[2]["poe_enabled"]) == (0.0, False)
    assert (attrs[3]["poe_power_watts"], attrs[3]["poe_enabled"]) == (15.5, True)


async def test_numeric_tables_behave_as_before(hass):
    switch = FakeSwitch({
        STATUS: {1: 1, 2: 1},
        IFSPEED: {1: 10**9, 2: 10**9},
        CISCO_POWER: {1: 15400, 2: 0},
        PETH_STATUS: {1: 3, 2: 2},
    })
    coordinator = make_coordinator(
        hass, [1, 2], base=BASE_OIDS | {"poe_power": CISCO_POWER, "poe_status": PETH_STATUS}
    )
    coordinator.data = await poll(coordinator, switch)
    assert coordinator.data.system["poe_total_watts"] == 15.4
    first = PortStatusSensor(coordinator, "e", 1).extra_state_attributes
    second = PortStatusSensor(coordinator, "e", 2).extra_state_attributes
    assert (first["poe_power_watts"], first["poe_enabled"]) == (15.4, True)
    assert (second["poe_power_watts"], second["poe_enabled"]) == (0.0, False)


def test_nul_terminated_texts():
    """Some D-Link switches end texts with a NUL byte, which arrives as hex (issue #73)."""
    assert _mw({1: "0x342e3400", 2: "0.0"}) == {1: 4400, 2: 0}
    assert _poe_status_value("0x504f574552204f4e00") == 1  # "POWER ON\\0"
    assert _poe_status_value("0x504f574552204f464600") == 0  # "POWER OFF\\0"
