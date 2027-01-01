"""OID clean-up, vendor detection and the SNMP walk."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from pysnmp.proto.rfc1902 import Integer32, IpAddress, OctetString
from pysnmp.smi.builder import MibBuilder

from custom_components.switch_port_card_pro import snmp_helper
from custom_components.switch_port_card_pro.const import CONF_OID_IDESCR
from custom_components.switch_port_card_pro.snmp_helper import (
    _extract_manufacturer,
    _is_physical_interface,
    _is_virtual_interface,
    _pretty_value,
    async_snmp_walk,
    discover_physical_ports,
    is_valid_oid,
    normalize_oid,
    snmp_text,
)

STATUS = "1.3.6.1.2.1.2.2.1.8"


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        (STATUS, STATUS),
        (f".{STATUS}", STATUS),
        (f" {STATUS} ", STATUS),
        (f"{STATUS}.", STATUS),
        (f" .{STATUS}. ", STATUS),
        ("", ""),
        ("   ", ""),
        (None, ""),
    ],
)
def test_normalize_oid(raw, clean):
    assert normalize_oid(raw) == clean


@pytest.mark.parametrize(("oid", "valid"), [(STATUS, True), ("1", True), ("ifInOctets", False), ("1..3", False), ("1.3.x", False)])
def test_is_valid_oid(oid, valid):
    assert is_valid_oid(oid) is valid


@pytest.mark.parametrize(
    ("sys_descr", "vendor"),
    [
        ("CSS326-24G-2S+ SwOS v2.17", "MikroTik"),
        ("Cisco IOS Software [Gibraltar], Catalyst L3 Switch Software", "Cisco"),
        ("ZyXEL XGS1930-28", "Zyxel"),
        ("HP J9773A 2530-24G-PoEP Switch", "HPE"),
        ("JetStream 24-Port Gigabit L2+ Managed Switch", "TP-Link"),
        ("GS724Tv4 ProSafe 24-port Gigabit Ethernet Smart Switch", "Netgear"),
        ("Acme S3100-26C, Software Version 5.20", "Acme"),
        ("24-Port Gigabit Smart Switch", "Unknown"),
        ("Linux switch 5.10.0", "Unknown"),
        ("Pegasus 2000", "Pegasus"),  # not ASUS
        ("", "Unknown"),
        ("Unknown", "Unknown"),
    ],
)
def test_manufacturer_from_sysdescr(sys_descr, vendor):
    assert _extract_manufacturer(sys_descr) == vendor


@pytest.mark.parametrize(
    "descr",
    [
        # numbered Wi-Fi radios, bridges, bonds and container links (routers, access points)
        "wlan0", "wlan1-1", "ath0", "wl0.1", "wifi0", "br0", "bond0", "dummy0", "veth3f2a1b",
        # VLAN sub-interfaces of a physical port
        "eth0.100", "lan1.20",
        # these were rejected before and still are
        "lo", "br-lan", "vlan1", "Port-channel1", "tunl0",
    ],
)
def test_virtual_interfaces_are_not_ports(descr):
    assert _is_virtual_interface(descr.lower())


@pytest.mark.parametrize(
    "descr",
    [
        "eth0", "ether1", "lan1", "wan", "swp1", "GigabitEthernet1/0/1", "TenGigabitEthernet1/1/4",
        "ge.1.1", "port1.0.1", "Port 5", "Slot: 0 Port: 1 Gigabit - Level", "sfp-sfpplus1",
        "Broadcom NetXtreme Gigabit Ethernet",
    ],
)
def test_physical_ports_are_kept(descr):
    assert not _is_virtual_interface(descr.lower())
    assert _is_physical_interface(descr.lower(), descr, 5)


class _Value:
    def __init__(self, text):
        self._text = text

    def prettyPrint(self):
        return self._text


def _agent(rows, calls):
    """A fake pysnmp walk that yields the given (oid, value) rows, one response each."""

    def factory(kind):
        async def walk(*args, **kwargs):
            calls.append((kind, str(args[-1])))
            for oid, value in rows:
                yield None, None, None, [(oid, _Value(value))]

        return walk

    return factory


async def _walk(rows, oid=STATUS, **kwargs):
    calls: list[tuple[str, str]] = []
    agent = _agent(rows, calls)
    with (
        patch.object(snmp_helper, "_ensure_engine", AsyncMock(return_value=object())),
        patch.object(snmp_helper.UdpTransportTarget, "create", AsyncMock(return_value=AsyncMock())),
        patch.object(snmp_helper, "CommunityData", lambda *a, **k: None),
        patch.object(snmp_helper, "ContextData", lambda: None),
        patch.object(snmp_helper, "ObjectIdentity", lambda oid: oid),
        patch.object(snmp_helper, "ObjectType", lambda oid: oid),
        patch.object(snmp_helper, "walk_cmd", agent("getnext")),
        patch.object(snmp_helper, "bulk_walk_cmd", agent("getbulk")),
    ):
        result = await async_snmp_walk(None, "10.0.0.1", "public", 161, oid, **kwargs)
    return result, calls


ROWS = [(f"{STATUS}.1", "1"), (f"{STATUS}.2", "2")]


async def test_walk_accepts_an_oid_pasted_with_a_leading_dot(hass):
    """It used to return nothing, silently."""
    result, calls = await _walk(ROWS, oid=f".{STATUS} ")
    assert result == {f"{STATUS}.1": "1", f"{STATUS}.2": "2"}
    assert calls == [("getnext", STATUS)]


async def test_walk_stops_at_the_end_of_the_table(hass):
    result, _ = await _walk([*ROWS, ("1.3.6.1.2.1.2.2.1.80.1", "x"), (f"{STATUS}.3", "1")])
    assert list(result) == [f"{STATUS}.1", f"{STATUS}.2"]


async def test_walk_stops_when_the_agent_repeats_itself(hass):
    result, _ = await _walk([*ROWS, (f"{STATUS}.2", "2"), (f"{STATUS}.3", "1")])
    assert list(result) == [f"{STATUS}.1", f"{STATUS}.2"]


async def test_walk_uses_getbulk_only_when_asked_and_never_on_v1(hass):
    assert (await _walk(ROWS, bulk=True, mp_model=1))[1] == [("getbulk", STATUS)]
    assert (await _walk(ROWS, bulk=False, mp_model=1))[1] == [("getnext", STATUS)]
    assert (await _walk(ROWS, bulk=True, mp_model=0))[1] == [("getnext", STATUS)]


# --------------------------------------------------------------------------
# Texts ending in a NUL byte (issue #73, D-Link DGS-1100-08V2) or with accents
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (b"port1", "port1"),
        (b"port1\x00", "port1"),
        (b"port1\x00\x00", "port1"),
        (b"\x00", ""),
        (b"", ""),
        ("Büro-Süd".encode(), "Büro-Süd"),
        ("Büro-Süd".encode("latin-1"), "Büro-Süd"),
        ("Café".encode("latin-1") + b"\x00", "Café"),
        ("Přízemí".encode(), "Přízemí"),
        ("会议室".encode(), "会议室"),
        (b"V1.0\r\nBuild 7", "V1.0\r\nBuild 7"),
        # not text: as pysnmp prints it
        (b"\xb8\xe9\xeb\xc1\xf2\xa9", "0xb8e9ebc1f2a9"),
        (b"\x00\x1a\x2b\x3c\x4d\x00", "0x001a2b3c4d00"),
        (b"po\x00rt\x00", "0x706f00727400"),
        (b"\x01\x02", "0x0102"),
    ],
)
def test_snmp_text(raw, text):
    assert snmp_text(OctetString(raw).prettyPrint()) == text


def test_snmp_text_leaves_other_values_alone():
    assert snmp_text("SW-1\x00") == "SW-1"  # fields pysnmp has a MIB for keep the raw NUL
    for value in ("42", "10.0.0.0", "0x", "0xZZ00", "0x123"):
        assert snmp_text(value) == value


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (b"SW-1", "SW-1"),
        ("Büro".encode(), "Büro"),
        ("Büro".encode("latin-1"), "Büro"),
        (b"Cisco IOS\r\nVersion 1", "Cisco IOS\r\nVersion 1"),
    ],
)
def test_ascii_mib_fields_keep_their_accents(raw, text):
    """pysnmp drops them from sysName and sysDescr: "Büro" became "Bro"."""
    display_string, = MibBuilder().import_symbols("SNMPv2-TC", "DisplayString")
    assert _pretty_value(display_string(raw)) == text


def test_other_values_are_printed_by_pysnmp():
    assert _pretty_value(OctetString("Büro".encode())) == "0x42c3bc726f"
    assert _pretty_value(IpAddress("10.0.0.200")) == "10.0.0.200"
    assert _pretty_value(Integer32(5)) == "5"


@pytest.mark.parametrize("ending", [b"", b"\x00", b"\x00\x00"])
async def test_discovery_finds_ports_with_nul_terminated_descriptions(hass, ending):
    """A skipped port also shifted the number of every port after it."""
    descriptions = {
        f"{CONF_OID_IDESCR}.{i}": OctetString(b"port%d" % i + (ending if i in (1, 5) else b"")).prettyPrint()
        for i in range(1, 9)
    }

    async def walk(_hass, _host, _community, _port, oid, **_kwargs):
        return descriptions if oid == CONF_OID_IDESCR else {}

    with (
        patch.object(snmp_helper, "async_snmp_walk", side_effect=walk),
        patch.object(snmp_helper, "async_snmp_get", AsyncMock(return_value="D-Link DGS-1100\x00")),
    ):
        ports = await discover_physical_ports(hass, "10.0.0.1", "public", 161)

    assert {port: info["if_index"] for port, info in ports.items()} == {i: i for i in range(1, 9)}
    assert [info["if_descr"] for info in ports.values()] == [f"port{i}" for i in range(1, 9)]
    assert ports[1]["manufacturer"] == "D-Link"
