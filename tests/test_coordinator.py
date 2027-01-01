"""Polling: port speeds, traffic rates, offline detection, 64-bit counters and GETBULK."""
from __future__ import annotations

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.switch_port_card_pro.sensor import (
    PortStatusSensor,
    SwitchPortData,
    SystemCpuSensor,
    SystemMemorySensor,
    SystemUptimeSensor,
)

from .common import (
    BASE_OIDS,
    HC_RX,
    HC_TX,
    IFHIGH,
    IFSPEED,
    RX,
    STATUS,
    TX,
    UPTIME,
    FakeSwitch,
    make_coordinator,
    poll,
)

GBIT = 1_000_000_000
MB = 1_000_000


def _speeds(data: SwitchPortData) -> dict[str, int]:
    return {port: values["speed"] for port, values in data.ports.items()}


# --------------------------------------------------------------------------
# Port speed (ifSpeed with ifHighSpeed fallback)
# --------------------------------------------------------------------------
async def test_sfp_plus_reporting_ifspeed_zero_uses_ifhighspeed(hass):
    """MikroTik SwOS: ifSpeed is 0 on SFP+ ports, ifHighSpeed has the real speed."""
    switch = FakeSwitch({
        STATUS: dict.fromkeys(range(1, 27), 1),
        IFSPEED: dict.fromkeys(range(1, 25), GBIT) | {25: 0, 26: 0},
        IFHIGH: dict.fromkeys(range(1, 25), 1000) | {25: 10000, 26: 10000},
    })
    speeds = _speeds(await poll(make_coordinator(hass, range(1, 27)), switch))
    assert speeds["25"] == speeds["26"] == 10 * GBIT
    assert speeds["1"] == GBIT


async def test_ifspeed_at_its_maximum_uses_ifhighspeed(hass):
    """RFC 2863: ports above 4.29 Gbit/s report the ifSpeed maximum."""
    switch = FakeSwitch({STATUS: {1: 1, 2: 1}, IFSPEED: {1: 4294967295, 2: GBIT}, IFHIGH: {1: 10000, 2: 1000}})
    assert _speeds(await poll(make_coordinator(hass, [1, 2]), switch)) == {"1": 10 * GBIT, "2": GBIT}


async def test_ports_with_a_speed_cause_no_extra_request(hass):
    switch = FakeSwitch({STATUS: {1: 1, 2: 2}, IFSPEED: {1: 100 * MB, 2: 0}})
    assert _speeds(await poll(make_coordinator(hass, [1, 2]), switch)) == {"1": 100 * MB, "2": 0}
    assert switch.walked(IFHIGH) == 0  # port 2 is down: its speed is not shown


async def test_switch_without_ifhighspeed_is_asked_once(hass):
    switch = FakeSwitch({STATUS: {1: 1}, IFSPEED: {1: 0}})
    coordinator = make_coordinator(hass, [1])
    await poll(coordinator, switch)
    await poll(coordinator, switch)
    assert switch.walked(IFHIGH) == 1


async def test_ifhighspeed_is_cached_until_ports_change_or_an_hour_passes(hass):
    tables = {STATUS: {1: 1, 2: 2}, IFSPEED: {1: 0, 2: 0}, IFHIGH: {1: 10000, 2: 25000}}
    switch = FakeSwitch(tables)
    coordinator = make_coordinator(hass, [1, 2])
    for _ in range(3):
        assert _speeds(await poll(coordinator, switch))["1"] == 10 * GBIT
    assert switch.walked(IFHIGH) == 1

    tables[STATUS][2] = 1  # a second SFP+ comes up
    assert _speeds(await poll(coordinator, switch))["2"] == 25 * GBIT
    assert switch.walked(IFHIGH) == 2

    coordinator._high_speed_read_at -= 3601
    await poll(coordinator, switch)
    assert switch.walked(IFHIGH) == 3


async def test_failed_ifhighspeed_reread_keeps_last_values(hass):
    tables = {STATUS: {1: 1, 2: 2}, IFSPEED: {1: 0, 2: 0}, IFHIGH: {1: 10000}}
    switch = FakeSwitch(tables)
    coordinator = make_coordinator(hass, [1, 2])
    await poll(coordinator, switch)
    tables[STATUS][2] = 1
    del tables[IFHIGH]
    assert _speeds(await poll(coordinator, switch))["1"] == 10 * GBIT


async def test_configured_ifhighspeed_is_always_mbps(hass):
    switch = FakeSwitch({STATUS: {1: 1, 2: 1, 3: 1}, IFHIGH: {1: 100000, 2: 400000, 3: 1000}})
    coordinator = make_coordinator(hass, [1, 2, 3], base=BASE_OIDS | {"speed": IFHIGH})
    assert _speeds(await poll(coordinator, switch)) == {"1": 100 * GBIT, "2": 400 * GBIT, "3": GBIT}


@pytest.mark.parametrize(("raw", "expected"), [(1000, GBIT), (100, 100 * MB), (10 * MB, 10 * MB)])
async def test_agents_reporting_ifspeed_in_mbps_keep_working(hass, raw, expected):
    switch = FakeSwitch({STATUS: {1: 1}, IFSPEED: {1: raw}})
    assert _speeds(await poll(make_coordinator(hass, [1]), switch)) == {"1": expected}


# --------------------------------------------------------------------------
# Offline detection
# --------------------------------------------------------------------------
async def test_silent_switch_fails_the_update(hass):
    """Entities must go unavailable instead of showing every port as off."""
    switch = FakeSwitch(reachable=False)
    with pytest.raises(UpdateFailed, match="No SNMP response from 10.0.0.1:161"):
        await poll(make_coordinator(hass, [1, 2]), switch)


async def test_after_a_failed_poll_only_a_probe_is_sent_until_the_switch_answers(hass):
    tables = {STATUS: {1: 1}, IFSPEED: {1: GBIT}, RX: {1: 5}, TX: {1: 5}}
    switch = FakeSwitch(tables)
    coordinator = make_coordinator(hass, [1])
    with switch.patched():
        await coordinator.async_refresh()
        assert coordinator.last_update_success

        switch.reachable = False
        await coordinator.async_refresh()
        assert not coordinator.last_update_success

        walks_before = len(switch.walks)
        await coordinator.async_refresh()  # still down: no full poll
        assert len(switch.walks) == walks_before
        assert not coordinator.last_update_success

        switch.reachable = True
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.data.ports["1"]["status"] == "on"


async def test_reachable_switch_with_empty_tables_is_not_a_failure(hass):
    """Wrong OIDs must not make the whole device unavailable."""
    data = await poll(make_coordinator(hass, [1]), FakeSwitch({}))
    assert data.ports["1"]["status"] == "off"


# --------------------------------------------------------------------------
# Traffic rates
# --------------------------------------------------------------------------
def _traffic(rx, tx=None, speed=GBIT):
    ports = list(rx)
    return {
        STATUS: dict.fromkeys(ports, 1),
        IFSPEED: dict.fromkeys(ports, speed),
        RX: dict(rx),
        TX: dict(tx or dict.fromkeys(ports, 0)),
    }


async def test_first_poll_has_no_rates(hass):
    data = await poll(make_coordinator(hass, [1]), FakeSwitch(_traffic({1: 123456789})))
    assert data.bandwidth_mbps == 0.0
    assert data.ports["1"]["rx_bps_live"] == 0


async def test_rates_are_per_port_and_the_total_is_their_sum(hass):
    coordinator = make_coordinator(hass, [1, 2])
    await poll(coordinator, FakeSwitch(_traffic({1: 1000, 2: 1000}, {1: 0, 2: 0})))
    data = await poll(
        coordinator,
        FakeSwitch(_traffic({1: 1000 + 25 * MB, 2: 1000}, {1: 0, 2: 50 * MB})),
        seconds_later=20,
    )
    assert data.ports["1"]["rx_bps_live"] == pytest.approx(10 * MB, rel=0.01)
    assert data.ports["2"]["tx_bps_live"] == pytest.approx(20 * MB, rel=0.01)
    assert data.bandwidth_mbps == pytest.approx(30, rel=0.01)


async def test_one_wrapping_32bit_counter_does_not_zero_the_total(hass):
    """Port 1 passes 2^32 bytes; the total used to drop to 0."""
    coordinator = make_coordinator(hass, [1, 2])
    await poll(coordinator, FakeSwitch(_traffic({1: 4_200_000_000, 2: 1 * MB})))
    wrapped = (4_200_000_000 + 250 * MB) % 2**32
    data = await poll(coordinator, FakeSwitch(_traffic({1: wrapped, 2: 26 * MB})), seconds_later=20)
    assert data.ports["1"]["rx_bps_live"] == pytest.approx(100 * MB, rel=0.01)
    assert data.bandwidth_mbps == pytest.approx(110, rel=0.01)


async def test_wrap_is_recognised_wherever_the_counter_was(hass):
    """It used to be recognised only above 3 billion."""
    coordinator = make_coordinator(hass, [1])
    await poll(coordinator, FakeSwitch(_traffic({1: 2_000_000_000})))
    wrapped = (2_000_000_000 + 2_400 * MB) % 2**32  # 960 Mbit/s for 20 s
    data = await poll(coordinator, FakeSwitch(_traffic({1: wrapped})), seconds_later=20)
    assert data.ports["1"]["rx_bps_live"] == pytest.approx(960 * MB, rel=0.01)


async def test_fast_ports_are_not_capped_at_20_gbit(hass):
    coordinator = make_coordinator(hass, [1], base=BASE_OIDS | {"rx": HC_RX, "tx": HC_TX, "speed": IFHIGH})
    tables = {STATUS: {1: 1}, IFHIGH: {1: 40000}, HC_RX: {1: 10**12}, HC_TX: {1: 0}}
    await poll(coordinator, FakeSwitch(tables))
    tables[HC_RX] = {1: 10**12 + 75_000 * MB}  # 30 Gbit/s for 20 s
    data = await poll(coordinator, FakeSwitch(tables), seconds_later=20)
    assert data.ports["1"]["rx_bps_live"] == pytest.approx(30 * GBIT, rel=0.01)


async def test_impossible_rate_is_dropped(hass):
    coordinator = make_coordinator(hass, [1], base=BASE_OIDS | {"rx": HC_RX, "tx": HC_TX})
    tables = {STATUS: {1: 1}, IFSPEED: {1: GBIT}, HC_RX: {1: 10**12}, HC_TX: {1: 0}}
    await poll(coordinator, FakeSwitch(tables))
    tables[HC_RX] = {1: 10**12 + 10**12}  # 400 Gbit/s on a 1G port
    data = await poll(coordinator, FakeSwitch(tables), seconds_later=20)
    assert data.ports["1"]["rx_bps_live"] == 0


async def test_restarted_switch_gives_no_bogus_rate(hass):
    """Counters start again from 0 after a reboot: that is not a wrap."""
    coordinator = make_coordinator(hass, [1], system={"uptime": UPTIME})
    await poll(coordinator, FakeSwitch(_traffic({1: 3_500_000_000}), system={UPTIME: "8640000"}))
    data = await poll(coordinator, FakeSwitch(_traffic({1: 5000}), system={UPTIME: "3000"}), seconds_later=20)
    assert data.ports["1"]["rx_bps_live"] == 0
    assert data.bandwidth_mbps == 0.0


async def test_64bit_counter_going_backwards_is_a_reset(hass):
    coordinator = make_coordinator(hass, [1], base=BASE_OIDS | {"rx": HC_RX, "tx": HC_TX})
    tables = {STATUS: {1: 1}, IFSPEED: {1: GBIT}, HC_RX: {1: 9 * 10**12}, HC_TX: {1: 0}}
    await poll(coordinator, FakeSwitch(tables))
    tables[HC_RX] = {1: 1000}
    data = await poll(coordinator, FakeSwitch(tables), seconds_later=20)
    assert data.ports["1"]["rx_bps_live"] == 0


async def test_reading_attributes_twice_gives_the_same_rate(hass):
    """The rate used to be worked out in the attribute getter: a second read gave 0."""
    coordinator = make_coordinator(hass, [1])
    coordinator.data = await poll(coordinator, FakeSwitch(_traffic({1: 1000})))
    coordinator.data = await poll(coordinator, FakeSwitch(_traffic({1: 1000 + 25 * MB})), seconds_later=20)
    entity = PortStatusSensor(coordinator, "entry", 1)
    first = entity.extra_state_attributes["rx_bps_live"]
    assert first == entity.extra_state_attributes["rx_bps_live"] == pytest.approx(10 * MB, rel=0.01)


def test_volatile_attributes_are_not_recorded():
    assert {"rx_bps", "tx_bps", "rx_bps_live", "tx_bps_live"} <= PortStatusSensor._unrecorded_attributes


# --------------------------------------------------------------------------
# 64-bit counters
# --------------------------------------------------------------------------
def _hc_tables(hc_rx, hc_tx):
    return {
        STATUS: {1: 1, 2: 1},
        IFSPEED: {1: GBIT, 2: GBIT},
        RX: {1: 700, 2: 0},
        TX: {1: 900, 2: 0},
        HC_RX: hc_rx,
        HC_TX: hc_tx,
    }


async def test_v2c_switch_with_64bit_counters_uses_them(hass):
    tables = _hc_tables({1: 5 * 2**32 + 700, 2: 0}, {1: 2**32 + 900, 2: 0})
    switch = FakeSwitch(tables)
    coordinator = make_coordinator(hass, [1, 2], version="v2c")
    data = await poll(coordinator, switch)
    assert coordinator._use_hc is True
    assert data.ports["1"]["rx"] == 5 * 2**32 + 700

    switch.walks.clear()
    tables[HC_RX] = {1: 5 * 2**32 + 700 + 25 * MB, 2: 0}
    data = await poll(coordinator, switch, seconds_later=20)
    assert data.ports["1"]["rx_bps_live"] == pytest.approx(10 * MB, rel=0.01)
    assert switch.walked(RX) == 0  # read instead of, not on top of, the 32-bit tables
    assert switch.walked(TX) == 0
    assert switch.walked(HC_RX) == 1


async def test_64bit_counters_that_stay_zero_are_not_used(hass):
    coordinator = make_coordinator(hass, [1, 2], version="v2c")
    data = await poll(coordinator, FakeSwitch(_hc_tables({1: 0, 2: 0}, {1: 0, 2: 0})))
    assert coordinator._use_hc is False
    assert data.ports["1"]["rx"] == 700


async def test_switch_without_64bit_counters_is_asked_once(hass):
    tables = _hc_tables({}, {})
    switch = FakeSwitch(tables)
    coordinator = make_coordinator(hass, [1, 2], version="v2c")
    await poll(coordinator, switch)
    assert coordinator._use_hc is False
    asked = switch.walked(HC_RX)
    await poll(coordinator, switch)
    assert switch.walked(HC_RX) == asked


async def test_snmp_v1_never_asks_for_64bit_counters(hass):
    """SNMPv1 has no Counter64 type."""
    switch = FakeSwitch(_hc_tables({1: 5 * 2**32, 2: 0}, {1: 2**32, 2: 0}))
    coordinator = make_coordinator(hass, [1, 2], version="v1")
    await poll(coordinator, switch)
    assert coordinator._use_hc is None
    assert switch.walked(HC_RX) == 0


async def test_custom_traffic_oids_are_left_alone(hass):
    custom = "1.3.6.1.4.1.999.1"
    switch = FakeSwitch({STATUS: {1: 1}, custom: {1: 5}, TX: {1: 5}})
    coordinator = make_coordinator(hass, [1], version="v2c", base=BASE_OIDS | {"rx": custom})
    await poll(coordinator, switch)
    assert switch.walked(HC_RX) == 0


# --------------------------------------------------------------------------
# GETBULK
# --------------------------------------------------------------------------
TABLES = {STATUS: {1: 1, 2: 1}, IFSPEED: {1: GBIT, 2: GBIT}, RX: {1: 1, 2: 1}, TX: {1: 1, 2: 1}}


async def test_v2c_uses_getbulk_after_checking_it_once(hass):
    switch = FakeSwitch(TABLES)
    coordinator = make_coordinator(hass, [1, 2], version="v2c")
    data = await poll(coordinator, switch)
    assert coordinator._bulk is True
    assert data.ports["2"]["status"] == "on"
    # the one-off comparison read every table the classic way too
    assert {oid for oid, bulk in switch.walks if not bulk} == {oid for oid, bulk in switch.walks if bulk}

    switch.walks.clear()
    await poll(coordinator, switch)
    assert switch.walks
    assert all(bulk for _oid, bulk in switch.walks)


async def test_getbulk_wrong_on_one_table_only_is_noticed(hass):
    """Every table is compared, not just the status table."""
    custom_rx = "1.3.6.1.4.1.9.1"

    class BadOnOneTable(FakeSwitch):
        async def walk(self, hass, host, community, port, oid, **kwargs):
            rows = await super().walk(hass, host, community, port, oid, **kwargs)
            return dict(list(rows.items())[:1]) if kwargs.get("bulk") and oid == custom_rx else rows

    coordinator = make_coordinator(hass, [1, 2], version="v2c", base=BASE_OIDS | {"rx": custom_rx})
    data = await poll(coordinator, BadOnOneTable(TABLES | {custom_rx: {1: 5, 2: 7}}))
    assert coordinator._bulk is False
    assert data.ports["2"]["rx"] == 7  # this poll already uses the complete read


async def test_agent_that_drops_rows_on_getbulk_is_read_with_getnext(hass):
    switch = FakeSwitch(TABLES, bulk="short")
    coordinator = make_coordinator(hass, [1, 2], version="v2c")
    data = await poll(coordinator, switch)
    assert coordinator._bulk is False
    assert data.ports["2"]["status"] == "on"  # this poll was already redone with GETNEXT

    switch.walks.clear()
    await poll(coordinator, switch)
    assert not any(bulk for _oid, bulk in switch.walks)


async def test_agent_that_ignores_getbulk_is_read_with_getnext(hass):
    switch = FakeSwitch(TABLES, bulk="silent")
    coordinator = make_coordinator(hass, [1, 2], version="v2c")
    data = await poll(coordinator, switch)
    assert coordinator._bulk is False
    assert data.ports["1"]["status"] == "on"


async def test_snmp_v1_never_uses_getbulk(hass):
    switch = FakeSwitch(TABLES)
    coordinator = make_coordinator(hass, [1, 2], version="v1")
    await poll(coordinator, switch)
    assert not any(bulk for _oid, bulk in switch.walks)
    assert coordinator._bulk is None


# --------------------------------------------------------------------------
# System sensors
# --------------------------------------------------------------------------
def test_missing_system_values_are_unknown_not_zero(hass):
    coordinator = make_coordinator(hass, [1])
    coordinator.data = SwitchPortData(ports={}, bandwidth_mbps=0, system={"cpu": None, "memory": None, "uptime": None})
    assert SystemCpuSensor(coordinator, "e").native_value is None
    assert SystemMemorySensor(coordinator, "e").native_value is None
    assert SystemUptimeSensor(coordinator, "e").native_value is None


def test_system_values_are_converted(hass):
    coordinator = make_coordinator(hass, [1])
    coordinator.data = SwitchPortData(ports={}, bandwidth_mbps=0, system={"cpu": "0", "memory": "41.5", "uptime": "8640000"})
    assert SystemCpuSensor(coordinator, "e").native_value == 0.0
    assert SystemMemorySensor(coordinator, "e").native_value == 41.5
    assert SystemUptimeSensor(coordinator, "e").native_value == 86400


async def test_texts_that_arrive_as_hex_are_readable(hass):
    """Texts with an accent or ending in a NUL byte (issue #73) arrive as hex."""
    alias = "1.3.6.1.2.1.31.1.1.1.18"
    hostname, firmware, custom = "1.3.6.1.2.1.1.5.0", "1.3.6.1.4.1.171.1.1.0", "1.3.6.1.4.1.171.1.2.0"
    switch = FakeSwitch(
        {STATUS: {1: 1, 2: 1, 3: 1, 4: 1}, alias: {1: "0x4e415300", 2: "TV", 3: "0x00", 4: "0x42c3bc726f"}},
        {hostname: "SW-1\x00", firmware: "0x56312e3000", custom: "0x4000"},
    )
    coordinator = make_coordinator(
        hass, [1, 2, 3, 4], base={**BASE_OIDS, "name": alias},
        system={"hostname": hostname, "firmware": firmware, "custom": custom},
    )
    data = await poll(coordinator, switch)
    assert [port["name"] for port in data.ports.values()] == ["NAS", "TV", "", "Büro"]
    assert data.system["hostname"] == "SW-1"
    assert data.system["firmware"] == "V1.0"
    assert data.system["custom"] == "0x4000"  # may be binary (a bitmap): not turned into "@"
