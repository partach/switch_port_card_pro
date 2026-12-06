"""OID clean-up, vendor detection and the SNMP walk."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.switch_port_card_pro import snmp_helper
from custom_components.switch_port_card_pro.snmp_helper import (
    _extract_manufacturer,
    async_snmp_walk,
    is_valid_oid,
    normalize_oid,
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
