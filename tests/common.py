"""Helpers shared by the tests: a fake switch and config entries."""
from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.switch_port_card_pro.const import DOMAIN
from custom_components.switch_port_card_pro.sensor import SwitchPortCoordinator

PKG = "custom_components.switch_port_card_pro"

RX = "1.3.6.1.2.1.2.2.1.10"
TX = "1.3.6.1.2.1.2.2.1.16"
STATUS = "1.3.6.1.2.1.2.2.1.8"
IFSPEED = "1.3.6.1.2.1.2.2.1.5"
IFHIGH = "1.3.6.1.2.1.31.1.1.1.15"
HC_RX = "1.3.6.1.2.1.31.1.1.1.6"
HC_TX = "1.3.6.1.2.1.31.1.1.1.10"
UPTIME = "1.3.6.1.2.1.1.3.0"
BASE_OIDS = {"rx": RX, "tx": TX, "status": STATUS, "speed": IFSPEED}


class FakeSwitch:
    """Answers the coordinator's SNMP calls from in-memory tables.

    tables: {table_oid: {ifIndex: value}}, system: {oid: value}.
    """

    def __init__(self, tables=None, system=None, reachable=True, bulk="ok"):
        self.tables = tables or {}
        self.system = system or {}
        self.reachable = reachable
        self.bulk = bulk  # "ok", "silent" (ignores GETBULK) or "short" (drops rows)
        self.walks: list[tuple[str, bool]] = []
        self.probes = 0

    def walked(self, oid: str) -> int:
        return sum(1 for walked, _bulk in self.walks if walked == oid)

    async def walk(self, hass, host, community, port, oid, **kwargs):
        bulk = kwargs.get("bulk", False)
        self.walks.append((oid, bulk))
        if not self.reachable or (bulk and self.bulk == "silent"):
            return {}
        rows = {f"{oid}.{i}": str(v) for i, v in self.tables.get(oid, {}).items()}
        if bulk and self.bulk == "short":
            rows = dict(list(rows.items())[:1])
        return rows

    async def get_many(self, hass, host, community, port, oids, **kwargs):
        return {oid: (self.system.get(oid) if self.reachable else None) for oid in oids}

    async def probe(self, *args, **kwargs):
        self.probes += 1
        return self.reachable

    @contextmanager
    def patched(self):
        with (
            patch(f"{PKG}.sensor.async_snmp_walk", side_effect=self.walk),
            patch(f"{PKG}.sensor.async_snmp_bulk", side_effect=self.get_many),
            patch(f"{PKG}.sensor.async_snmp_reachable", side_effect=self.probe),
            patch(f"{PKG}.async_snmp_reachable", side_effect=self.probe),
        ):
            yield self


def make_coordinator(hass, ports, version="v1", base=None, system=None, interval=20):
    """A coordinator outside a config entry, for polling tests."""
    return SwitchPortCoordinator(
        hass, "10.0.0.1", "public", 161, list(ports), dict(base or BASE_OIDS),
        dict(system or {}), version, False, interval,
    )


async def poll(coordinator, switch: FakeSwitch, seconds_later: float = 0):
    """Run one poll. seconds_later pretends the previous poll was that long ago."""
    if seconds_later and coordinator._prev_sample is not None:
        coordinator._prev_sample -= seconds_later
    with switch.patched():
        return await coordinator._async_update_data()


def make_entry(hass, host="10.0.0.1", port=161, minor_version=2, version=1, title=None, options=None, data=None):
    """A config entry for a switch, added to hass."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title or host,
        unique_id=host,
        version=version,
        minor_version=minor_version,
        data=data if data is not None else {"host": host, "community": "public", "snmp_port": port},
        options={"snmp_version": "v2c", "ports": [1, 2]} if options is None else options,
    )
    entry.add_to_hass(hass)
    return entry
