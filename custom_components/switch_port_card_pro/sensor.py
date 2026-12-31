"""Async sensor platform for Switch Port Card Pro."""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    UnitOfDataRate,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import (
    CONF_OID_IFHIGHSPEED,
    CONF_OID_IFSPEED,
    DOMAIN,
    SNMP_VERSION_TO_MP_MODEL,
)
from .snmp_helper import (
    async_snmp_bulk,
    async_snmp_reachable,
    async_snmp_walk,
    bulk_walk_cmd,
    snmp_text,
)

_LOGGER = logging.getLogger(__name__)

# Cisco memory pools expose "used" and "free" as separate OIDs (no percentage).
# When the configured memory OID is one of these "used" OIDs, the matching
# "free" OID is read too and the sensor reports a percentage.
_MEMORY_USED_FREE_PAIRS = {
    "1.3.6.1.4.1.9.9.48.1.1.1.5.": "1.3.6.1.4.1.9.9.48.1.1.1.6.",          # ciscoMemoryPoolUsed / Free (bytes)
    "1.3.6.1.4.1.9.9.109.1.1.1.1.12.": "1.3.6.1.4.1.9.9.109.1.1.1.1.13.",  # cpmCPUMemoryUsed / Free (KB)
    "1.3.6.1.4.1.9.9.109.1.1.1.1.17.": "1.3.6.1.4.1.9.9.109.1.1.1.1.19.",  # cpmCPUMemoryHCUsed / HCFree (KB)
}

# ifSpeed (bps, Gauge32) cannot go above ~4.29 Gbps. RFC 2863: faster interfaces
# report the maximum there and their real speed in ifHighSpeed (Mbps); some
# agents (e.g. MikroTik SwOS on SFP+) report 0 instead.
_IFSPEED_MAX = 4294967295
# Link speeds rarely change; re-read ifHighSpeed at most this often (seconds)
# unless the set of ports that need it changes.
_HIGH_SPEED_REFRESH = 3600

# Traffic counters. The defaults (ifInOctets/ifOutOctets) are 32-bit and wrap
# every 4.29 GB - about every 34 s on a busy 1G port. Switches that have the
# 64-bit ifXTable counters are read from those instead (not possible on SNMPv1,
# which has no Counter64 type).
_IF_IN_OCTETS = "1.3.6.1.2.1.2.2.1.10"
_IF_OUT_OCTETS = "1.3.6.1.2.1.2.2.1.16"
_IF_HC_IN_OCTETS = "1.3.6.1.2.1.31.1.1.1.6"
_IF_HC_OUT_OCTETS = "1.3.6.1.2.1.31.1.1.1.10"
_COUNTER32_MOD = 2**32
# A rate above twice the port's speed (and above 20 Gbit/s) is a counter
# glitch, not traffic.
_MIN_RATE_CAP_BPS = 20_000_000_000


def _oid_is(oid: str, base: str) -> bool:
    """Return True if oid is base or a column/instance below it."""
    return oid == base or oid.startswith(base + ".")


# POWER-ETHERNET-MIB pethPsePortDetectionStatus: 3 = deliveringPower
_PETH_DETECTION_STATUS_OID = "1.3.6.1.2.1.105.1.1.1.6"


def _clean_snmp_text(val: Any) -> str:
    """An SNMP value as plain text, without surrounding quotes or spaces."""
    return snmp_text(str(val)).strip().strip('"').strip()


def _poe_power_mw(raw: dict[str, str]) -> dict[str, int]:
    """Read a PoE power table as {oid: milliwatts}.

    Most switches report integer milliwatts. Some (e.g. D-Link DGS-1210,
    poePortPower) report a text in watts with a decimal: "0.0", "4.4", "21.8".
    The unit is decided for the whole table, so a port reading "5" in a table
    that otherwise reads "4.4" is 5 W and not 5 mW. Values that are not a
    finite number are skipped.
    """
    texts = {oid: _clean_snmp_text(val) for oid, val in raw.items()}
    in_watts = any(re.fullmatch(r"-?\d*\.\d+", text) for text in texts.values())
    out: dict[str, int] = {}
    for oid, text in texts.items():
        try:
            number = float(text)
        except ValueError:
            continue
        if not math.isfinite(number):
            continue
        out[oid] = round(number * 1000) if in_watts else int(number)
    return out


def _poe_status_value(val: Any) -> int | None:
    """Read one PoE status value.

    Numbers are kept as they are (vendor codes, or pethPsePortDetectionStatus).
    Text (e.g. D-Link poePortStatus "POWER ON" / "POWER OFF") becomes 1 when the
    port is powering and 0 otherwise; 1 counts as enabled in _poe_enabled.
    """
    text = _clean_snmp_text(val)
    try:
        return int(text)
    except ValueError:
        pass
    words = re.findall(r"[a-z]+", text.lower())
    if not words:
        return None
    joined = "".join(words)
    powering = words[0] == "on" or joined.startswith(("poweron", "delivering"))
    return 1 if powering else 0

# Home Assistant limits entity states to 255 characters.
_MAX_STATE_LEN = 255


def _short_firmware(val: str | None) -> str | None:
    """Make a firmware string usable as an HA state without touching good values.

    A single line of at most 255 characters is returned unchanged (any vendor).
    Only multi-line or too long values (e.g. Cisco sysDescr text) are shortened:
    'Cisco IOS Software [...], Version 16.12.13, RELEASE ...' -> '16.12.13',
    otherwise the first line cut to 255 characters.
    """
    if not val:
        return val
    if "\n" not in val and "\r" not in val and len(val) <= _MAX_STATE_LEN:
        return val
    m = re.search(r"Version\s+([^\s,]+)", val)
    if m:
        return m.group(1)
    return val.strip().splitlines()[0][:_MAX_STATE_LEN]



@dataclass
class SwitchPortData:
    ports: dict[str, dict[str, Any]]
    bandwidth_mbps: float
    system: dict[str, Any]


class SwitchPortCoordinator(DataUpdateCoordinator[SwitchPortData]):
    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        community: str,
        snmp_port,
        ports: list[int],
        base_oids: dict[str, str],
        system_oids: dict[str, str],
        snmp_version: str,
        include_vlans: bool,
        update_seconds: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{host}",
            update_interval=timedelta(seconds=update_seconds),
        )
        self.host = host
        self.community = community
        self.snmp_port = snmp_port
        self.ports = ports
        self.base_oids = base_oids
        self.system_oids = system_oids
        self.include_vlans = include_vlans
        self.mp_model = SNMP_VERSION_TO_MP_MODEL.get(snmp_version, 1)
        self.port_mapping = {}
        self.update_seconds = update_seconds
        self.manufacturer = "Unknown"
        # Traffic rate state: previous counters per ifIndex and when they were read.
        self._prev_counters: dict[int, tuple[int, int]] = {}
        self._prev_sample: float | None = None
        self._prev_uptime: int | None = None
        # None until decided: are the 64-bit counters used / is GETBULK usable?
        self._use_hc: bool | None = None
        self._bulk: bool | None = None
        # None until we know whether the switch serves ifHighSpeed (ifXTable);
        # old switches don't, and are then not asked again.
        self._high_speed_supported: bool | None = None
        self._high_speed: dict[int, int] = {}
        self._high_speed_ports: frozenset[int] = frozenset()
        self._high_speed_read_at = 0.0

    def _parse_poe(self, raw: dict[str, str], kind: str = "power") -> dict[int, int]:
        """Map PoE table values to ifIndex.

        kind "power" gives milliwatts, "status" a number (see _poe_status_value).

        Two candidate mappings are built:
        - legacy: last OID component used as ifIndex (previous behaviour);
        - group.port: POWER-ETHERNET-MIB / CISCO-POWER-ETHERNET-EXT-MIB tables are
          indexed by group.port (e.g. 1.5 = Gi1/0/5), resolved to the discovered
          ifIndex via interface names ending in x/0/y.
        The mapping that covers more discovered ports wins; on a tie the legacy
        mapping is kept so existing setups do not change.
        """
        if kind == "power":
            values = _poe_power_mw(raw)
        else:
            values = {
                oid: value for oid, value in ((oid, _poe_status_value(val)) for oid, val in raw.items())
                if value is not None
            }

        by_group_port: dict[tuple[int, int], int] = {}
        legacy: dict[int, int] = {}
        for oid, value in values.items():
            parts = oid.split(".")
            try:
                legacy[int(parts[-1])] = value
            except (ValueError, IndexError):
                continue
            try:
                by_group_port[(int(parts[-2]), int(parts[-1]))] = value
            except (ValueError, IndexError):
                continue

        discovered: set[int] = set()
        group_port: dict[int, int] = {}
        for info in (self.port_mapping or {}).values():
            if_index = info.get("if_index")
            if if_index is None:
                continue
            discovered.add(if_index)
            m = re.search(r"(\d+)/0/(\d+)$", str(info.get("if_descr") or ""))
            if m:
                key = (int(m.group(1)), int(m.group(2)))
                if key in by_group_port:
                    group_port[if_index] = by_group_port[key]

        legacy_coverage = len(discovered.intersection(legacy))
        if len(group_port) > legacy_coverage:
            return group_port
        return legacy

    async def _async_high_speed_fallback(
        self, speed_is_ifspeed: bool, speed: dict[int, int], status: dict[int, int]
    ) -> dict[int, int]:
        """Read ifHighSpeed (Mbps) when ifSpeed cannot give an up port's speed.

        Only when the speed OID is ifSpeed and a monitored port that is up
        reports 0 or the ifSpeed maximum. The values are kept and read again
        only when that set of ports changes or after _HIGH_SPEED_REFRESH, so
        slow agents (e.g. MikroTik SwOS) get no extra requests on most polls.
        A switch without ifHighSpeed is not asked again.
        """
        if not speed_is_ifspeed or self._high_speed_supported is False:
            return {}
        if_indexes = [
            (self.port_mapping.get(port) or {}).get("if_index", port) for port in self.ports
        ]
        needed = frozenset(
            i for i in if_indexes if status.get(i) == 1 and speed.get(i) in (0, _IFSPEED_MAX)
        )
        if not needed:
            return {}
        if (
            self._high_speed
            and needed == self._high_speed_ports
            and time.monotonic() - self._high_speed_read_at < _HIGH_SPEED_REFRESH
        ):
            return self._high_speed

        raw = await async_snmp_walk(
            self.hass, self.host, self.community, self.snmp_port,
            CONF_OID_IFHIGHSPEED, mp_model=self.mp_model,
        )
        high_speed: dict[int, int] = {}
        for oid, val in raw.items():
            try:
                high_speed[int(oid.split(".")[-1])] = int(val)
            except (ValueError, IndexError):
                continue

        if high_speed:
            self._high_speed_supported = True
            self._high_speed = high_speed
            self._high_speed_ports = needed
            self._high_speed_read_at = time.monotonic()
        elif self._high_speed_supported is None and status:
            # The switch answered the other walks, so an empty ifHighSpeed walk
            # means it has no ifXTable (old switch or SNMPv1 agent without it).
            self._high_speed_supported = False
            _LOGGER.debug("%s has no ifHighSpeed; using ifSpeed only", self.host)
        # A failed re-read keeps the last values; it is retried next poll.
        return self._high_speed

    async def _walk(self, oid: str, bulk: bool) -> dict[str, str]:
        return await async_snmp_walk(
            self.hass, self.host, self.community, self.snmp_port, oid,
            mp_model=self.mp_model, bulk=bulk,
        )

    async def _walk_tables(self, oids: dict[str, str], bulk: bool) -> dict[str, dict[str, str]]:
        """Walk every configured table at once. Returns {key: {oid: value}}."""
        keys = [key for key, oid in oids.items() if oid]
        results = await asyncio.gather(
            *(self._walk(oids[key], bulk) for key in keys), return_exceptions=True
        )
        walk_map: dict[str, dict[str, str]] = {}
        for key, result in zip(keys, results):
            if isinstance(result, Exception):
                _LOGGER.error("SNMP walk failed for %s: %s", key, result)
                walk_map[key] = {}
            else:
                walk_map[key] = result or {}
        return walk_map

    async def _async_read_tables(self, oids: dict[str, str]) -> dict[str, dict[str, str]]:
        """Read the port tables; raise UpdateFailed if the switch is silent.

        SNMPv2c switches are read with GETBULK (a dozen requests instead of one
        per row). The first time, the result is checked against a plain GETNEXT
        walk; an agent that mishandles GETBULK is read the old way from then on.
        """
        use_bulk = self.mp_model == 1 and self._bulk is not False and bulk_walk_cmd is not None
        walk_map = await self._walk_tables(oids, use_bulk)
        answered = any(walk_map.values())
        reachable_checked = False

        if use_bulk and self._bulk is None:
            if answered:
                # One classic read of every table (what each poll used to cost):
                # GETBULK is only trusted if it returned exactly the same rows.
                reference = await self._walk_tables(oids, False)
                differing = [
                    key for key in walk_map if walk_map[key].keys() != reference[key].keys()
                ]
                if not any(reference.values()):
                    pass  # the comparison itself failed; try again next poll
                elif not differing:
                    self._bulk = True
                else:
                    self._bulk = False
                    _LOGGER.info(
                        "%s: GETBULK and GETNEXT return different rows for %s; using GETNEXT",
                        self.host, ", ".join(differing),
                    )
                    walk_map = reference
            else:
                # Nothing at all: either the switch is down or it ignores GETBULK.
                if not await self._async_reachable():
                    raise UpdateFailed(f"No SNMP response from {self.host}:{self.snmp_port}")
                reachable_checked = True
                walk_map = await self._walk_tables(oids, False)
                if any(walk_map.values()):
                    self._bulk = False
                    _LOGGER.info("%s does not answer GETBULK; using GETNEXT", self.host)
            answered = any(walk_map.values())

        if not answered and not reachable_checked and not await self._async_reachable():
            raise UpdateFailed(f"No SNMP response from {self.host}:{self.snmp_port}")
        return walk_map

    async def _async_reachable(self) -> bool:
        return await async_snmp_reachable(
            self.hass, self.host, self.community, self.snmp_port, self.mp_model
        )

    def _hc_counters_usable(
        self,
        if_indexes: list[int],
        rx32: dict[int, int],
        tx32: dict[int, int],
        hc_rx: dict[int, int],
        hc_tx: dict[int, int],
    ) -> bool:
        """Return True if the 64-bit counters cover the ports and really count.

        Some agents list the ifXTable counters but leave them at 0; those keep
        the 32-bit counters.
        """
        covered = False
        for low, high in ((rx32, hc_rx), (tx32, hc_tx)):
            for idx in if_indexes:
                if idx not in low:
                    continue
                if idx not in high or (low[idx] > 0 and high[idx] <= 0):
                    return False
                covered = True
        return covered

    def _compute_rates(
        self,
        sample: float,
        counters: dict[int, tuple[int, int]],
        speeds: dict[int, int],
        uptime: int | None,
    ) -> dict[int, tuple[int, int]]:
        """Return {ifIndex: (rx_bps, tx_bps)} since the previous poll.

        Each port's counters are compared on their own, so one port's 32-bit
        counter wrapping does not disturb the others or the total.
        """
        prev, prev_sample, prev_uptime = self._prev_counters, self._prev_sample, self._prev_uptime
        self._prev_counters, self._prev_sample = counters, sample
        if uptime is not None:
            self._prev_uptime = uptime

        if not prev or prev_sample is None or sample <= prev_sample:
            return {}
        if uptime is not None and prev_uptime is not None and uptime < prev_uptime:
            return {}  # the switch restarted: its counters started again from 0
        elapsed = sample - prev_sample

        def rate(old: int, new: int, cap: float) -> int:
            delta = new - old
            if delta < 0:
                if self._use_hc or old >= _COUNTER32_MOD or new >= _COUNTER32_MOD:
                    return 0  # a 64-bit counter went backwards: it was reset
                delta += _COUNTER32_MOD  # a 32-bit counter wrapped
            bps = delta * 8 / elapsed
            return int(bps) if bps <= cap else 0

        rates: dict[int, tuple[int, int]] = {}
        for idx, (rx, tx) in counters.items():
            if idx not in prev:
                continue
            cap = max(2 * speeds.get(idx, 0), _MIN_RATE_CAP_BPS)
            rates[idx] = (rate(prev[idx][0], rx, cap), rate(prev[idx][1], tx, cap))
        return rates

    async def _memory_percent(self, used_raw: Any) -> Any:
        """Turn a Cisco 'memory used' value into a percentage using the matching 'free' OID."""
        oid = (self.system_oids.get("memory") or "").strip()
        for used_prefix, free_prefix in _MEMORY_USED_FREE_PAIRS.items():
            if oid.startswith(used_prefix):
                if used_raw is None:
                    return None
                free_oid = free_prefix + oid[len(used_prefix):]
                res = await async_snmp_bulk(
                    self.hass, self.host, self.community, self.snmp_port, [free_oid], mp_model=self.mp_model
                )
                try:
                    used, free = float(used_raw), float(res.get(free_oid))
                except (TypeError, ValueError):
                    return None
                return round(100 * used / (used + free), 1) if used + free > 0 else None
        return used_raw

    async def _async_update_data(self) -> SwitchPortData:
        try:
            return await self._async_poll()
        except UpdateFailed:
            raise  # the coordinator logs this once, and again when it recovers
        except Exception as err:
            _LOGGER.exception("Update failed for %s", self.host)
            raise UpdateFailed(str(err)) from err

    async def _async_poll(self) -> SwitchPortData:
        if not self.port_mapping:
            # Fallback if detection somehow failed in __init__
            self.port_mapping = {
                p: {"if_index": p, "name": f"Port {p}", "is_sfp": False, "is_copper": True}
                for p in self.ports
            }

        # After a poll that got no answer, ask once cheaply before sending a
        # full poll (which would wait on every table's timeout).
        if self.data is not None and not self.last_update_success and not await self._async_reachable():
            raise UpdateFailed(f"No SNMP response from {self.host}:{self.snmp_port}")

        if_indexes = [
            (self.port_mapping.get(port) or {}).get("if_index", port) for port in self.ports
        ]

        # === PORT WALKS ===
        table_keys = ["rx", "tx", "status", "speed", "name", "poe_power", "poe_status", "port_custom"]
        if self.include_vlans:
            table_keys.append("vlan")
        oids = {key: (self.base_oids.get(key) or "") for key in table_keys}

        hc_possible = (
            self.mp_model != 0
            and oids["rx"] == _IF_IN_OCTETS
            and oids["tx"] == _IF_OUT_OCTETS
        )
        if hc_possible and self._use_hc:
            oids["rx"], oids["tx"] = _IF_HC_IN_OCTETS, _IF_HC_OUT_OCTETS
        elif hc_possible and self._use_hc is None:
            oids["hc_rx"], oids["hc_tx"] = _IF_HC_IN_OCTETS, _IF_HC_OUT_OCTETS

        walk_map = await self._async_read_tables(oids)
        sample = time.monotonic()

        def parse(raw: dict[str, str], int_val: bool = True) -> dict[int, Any]:
            out = {}
            for oid, val in raw.items():
                try:
                    idx = int(oid.split(".")[-1])
                    out[idx] = int(val) if int_val else val
                except (ValueError, IndexError):
                    continue
            return out

        rx = parse(walk_map.get("rx", {}))
        tx = parse(walk_map.get("tx", {}))
        status = parse(walk_map.get("status", {}))
        speed = parse(walk_map.get("speed", {}))
        name = {
            idx: snmp_text(val) for idx, val in parse(walk_map.get("name", {}), int_val=False).items()
        }
        vlan = parse(walk_map.get("vlan", {}))
        poe_power = self._parse_poe(walk_map.get("poe_power", {}), "power")
        poe_status = self._parse_poe(walk_map.get("poe_status", {}), "status")
        port_custom = parse(walk_map.get("port_custom", {}))

        if "hc_rx" in oids and (rx or tx):
            hc_rx = parse(walk_map.get("hc_rx", {}))
            hc_tx = parse(walk_map.get("hc_tx", {}))
            self._use_hc = self._hc_counters_usable(if_indexes, rx, tx, hc_rx, hc_tx)
            if self._use_hc:
                rx, tx = hc_rx, hc_tx
                self._prev_counters = {}  # do not compare 64-bit with 32-bit values
            _LOGGER.debug(
                "%s: using %s traffic counters", self.host, "64-bit" if self._use_hc else "32-bit"
            )

        speed_oid = self.base_oids.get("speed") or ""
        speed_is_ifspeed = _oid_is(speed_oid, CONF_OID_IFSPEED)
        speed_is_mbps = _oid_is(speed_oid, CONF_OID_IFHIGHSPEED)
        high_speed = await self._async_high_speed_fallback(speed_is_ifspeed, speed, status)

        ports_data: dict[str, dict[str, Any]] = {}
        port_speeds: dict[int, int] = {}
        total_poe_mw = 0

        for port, if_index in zip(self.ports, if_indexes):
            p = str(port)

            ports_data[p] = {
                "status": "off",
                "speed": 0,
                "rx": 0,
                "tx": 0,
                "rx_bps_live": 0,
                "tx_bps_live": 0,
                "name": f"Port {port}",
                "vlan": None,
                "poe_power": 0,
                "poe_status": 0,
                "port_custom": 0,
            }

            # All per-port tables are keyed by the discovered SNMP ifIndex.
            if (
                any(if_index in table for table in (status, speed, rx, tx))
                or if_index in poe_power
                or if_index in poe_status
            ):
                HighLowSpeed = speed.get(if_index, 0)
                if speed_is_mbps:
                    HighLowSpeed = HighLowSpeed * 1000000  # ifHighSpeed is in Mbps
                elif (
                    speed_is_ifspeed
                    and HighLowSpeed in (0, _IFSPEED_MAX)
                    and high_speed.get(if_index, 0) > 0
                ):
                    HighLowSpeed = high_speed[if_index] * 1000000
                elif HighLowSpeed < 100000: # check if we use the 32 or 64 bit variant
                    HighLowSpeed = HighLowSpeed * 1000000 # convert to bps
                port_speeds[if_index] = HighLowSpeed
                ports_data[p].update({
                    "status": "on" if status.get(if_index, 2) == 1 else "off",
                    "speed": HighLowSpeed,
                    "rx": rx.get(if_index, 0),
                    "tx": tx.get(if_index, 0),
                    "name": name.get(if_index, f"Port {port}"),
                    "vlan": vlan.get(if_index),
                    "poe_power": poe_power.get(if_index, 0),
                    "poe_status": poe_status.get(if_index, 0),
                    "port_custom": port_custom.get(if_index, 0),
                })

            total_poe_mw += poe_power.get(if_index, 0)

        # === SYSTEM OIDs ===
        raw_system = await async_snmp_bulk(
            self.hass,
            self.host,
            self.community,
            self.snmp_port,
            [oid for oid in self.system_oids.values() if oid],
            mp_model=self.mp_model,
        )

        def get(oid_key: str) -> str | None:
            oid = self.system_oids.get(oid_key)
            value = raw_system.get(oid) if oid else None
            if value is None:
                return None
            # The custom value can be anything, so hex may really be binary data.
            return value.rstrip("\x00") if oid_key == "custom" else snmp_text(value)

        system = {
            "cpu": get("cpu"),
            "memory": get("memory"),
            "hostname": get("hostname"),
            "uptime": get("uptime"),
            "firmware": _short_firmware(get("firmware")),
            "poe_total_watts": round(total_poe_mw / 1000.0, 2) if total_poe_mw > 0 else None,
            "custom": get("custom"),
        }

        system["memory"] = await self._memory_percent(system["memory"])

        # === TRAFFIC RATES ===
        try:
            uptime_ticks = int(system["uptime"]) if system["uptime"] is not None else None
        except (TypeError, ValueError):
            uptime_ticks = None
        counters = {
            idx: (rx[idx], tx[idx]) for idx in dict.fromkeys(if_indexes) if idx in rx and idx in tx
        }
        rates = self._compute_rates(sample, counters, port_speeds, uptime_ticks)
        total_bps = 0
        for port, if_index in zip(self.ports, if_indexes):
            rx_bps, tx_bps = rates.get(if_index, (0, 0))
            ports_data[str(port)]["rx_bps_live"] = rx_bps
            ports_data[str(port)]["tx_bps_live"] = tx_bps
            total_bps += rx_bps + tx_bps
        # decimal megabits; the first poll has no baseline -> 0 instead of a spike
        bandwidth_mbps = round(total_bps / 1_000_000, 2)

        return SwitchPortData(ports=ports_data, bandwidth_mbps=bandwidth_mbps, system=system)

# =============================================================================
# Entities
# =============================================================================
def _device_manufacturer(coordinator: SwitchPortCoordinator) -> str:
    manufacturer = getattr(coordinator, "manufacturer", None)
    return manufacturer if manufacturer and manufacturer != "Unknown" else "Generic SNMP"


def _to_float(value: Any) -> float | None:
    """Return value as a float, or None when there is no numeric value."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class SwitchPortBaseEntity(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        self.coordinator = coordinator
        self.entry_id = entry_id

        # STATIC DEVICE INFO (name and firmware are refreshed by
        # _async_update_device_info after each poll)
        sys_info = coordinator.data.system if coordinator.data else {}
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_{self.coordinator.host}")},
            connections=set(),
            name=f"Switch {self.coordinator.host}",  # temporary before SNMP poll
            manufacturer=_device_manufacturer(coordinator),
            sw_version=sys_info.get("firmware"),
        )

    @property
    def available(self) -> bool:
        """Return True only if we have data."""
        try: 
            return (
                self.coordinator.last_update_success
                and self.coordinator.data is not None
            )
        except Exception:  # noqa: BLE001 - an availability check must never raise
            _LOGGER.error("Entity not available")
            return False

    async def async_will_remove_from_hass(self) -> None:
        if hasattr(self, "_unsub_coordinator") and self._unsub_coordinator:
            self._unsub_coordinator()
            self._unsub_coordinator = None
        await super().async_will_remove_from_hass()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()

        # Auto update entity state when coordinator updates. Registered here (not in
        # __init__) so disabled entities, which are constructed but never added to
        # hass, don't leave a listener that fires async_write_ha_state with hass=None.
        self._unsub_coordinator = self.coordinator.async_add_listener(self.async_write_ha_state)


# --- Aggregate and Port Sensors ---
class TotalPoESensor(SwitchPortBaseEntity):
    _attr_name = "Total PoE Power"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_total_poe"

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.data:
            return 0
        try:
            val = self.coordinator.data.system.get("poe_total_watts")
            return float(val) if val is not None else None
        except (ValueError, TypeError):
            return 0
        
class BandwidthSensor(SwitchPortBaseEntity):
    """Total bandwidth sensor."""

    _attr_name = "Total Bandwidth"
    _attr_native_unit_of_measurement = UnitOfDataRate.MEGABITS_PER_SECOND
    _attr_device_class = SensorDeviceClass.DATA_RATE
    _attr_icon = "mdi:speedometer"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id_suffix = "total_bandwidth_mbps"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return 0
        try:
            val = self.coordinator.data.bandwidth_mbps
            return float(val) if val is not None else None
        except (ValueError, TypeError):
            return 0

class FirmwareSensor(SwitchPortBaseEntity):
    _attr_name = "Firmware"
    _attr_icon = "mdi:chip"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_firmware"

    @property
    def native_value(self) -> str | None:
        if not self.coordinator.data:
            return ""
        try:
            return self.coordinator.data.system.get("firmware")
        except (ValueError, TypeError):
            return ""
        
class PortStatusSensor(SwitchPortBaseEntity):
    """Port status (on/off) sensor, acting as the primary port entity."""
    _attr_has_entity_name = True
    _attr_should_poll = False
    # These change on every poll. The card reads them from the live state; they
    # are kept out of the recorder so the database does not store a new
    # attribute set per port per poll.
    _unrecorded_attributes = frozenset({"rx_bps", "tx_bps", "rx_bps_live", "tx_bps_live"})
    
    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str, port: int) -> None:
        super().__init__(coordinator, entry_id)
        self.port = str(port)
        self._attr_name = f"Port {port} Status"
        self._attr_unique_id = f"{entry_id}_{self.coordinator.host}_port_{port}_status"
        self._attr_icon = "mdi:lan"

    @property
    def native_value(self) -> str | None:
        """Return the state (on/off)."""
        if not self.coordinator.data:
            return ""
        try:
            return self.coordinator.data.ports.get(self.port, {}).get("status")
        except (ValueError, TypeError):
            return ""

    @property
    def icon(self) -> str | None:
        """Return the icon based on state."""
        return "mdi:lan-connect" if self.native_value == "on" else "mdi:lan-disconnect"

    def _poe_enabled(self, status: Any) -> bool:
        """Interpret the configured PoE status OID.

        POWER-ETHERNET-MIB pethPsePortDetectionStatus uses 1=disabled,
        2=searching, 3=deliveringPower, 4=fault; other vendor OIDs keep the
        previous interpretation.
        """
        oid = (self.coordinator.base_oids.get("poe_status") or "").strip().strip(".")
        if oid.startswith(_PETH_DETECTION_STATUS_OID):
            return status == 3
        return status in (1, 2, 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.coordinator.data:
            return {}
        try:    
            p = self.coordinator.data.ports.get(self.port, {})
    
            # === LIFETIME VALUES (always available) ===
            raw_rx_bytes = p.get("rx", 0)
            raw_tx_bytes = p.get("tx", 0)

            port_info = self.coordinator.port_mapping.get(int(self.port), {})
            has_poe = (
                p.get("poe_power", 0) > 0 or
                p.get("poe_status", 0) > 0 or
                self.coordinator.base_oids.get("poe_power") or
                self.coordinator.base_oids.get("poe_status")
            )
            attrs = {
                "port_name": p.get("name"),
                "speed_bps": p.get("speed"),
                # Legacy — kept for old cards / backward compatibility
                "rx_bps": raw_rx_bytes * 8,
                "tx_bps": raw_tx_bytes * 8,
                # Live rates, worked out once per poll by the coordinator
                "rx_bps_live": p.get("rx_bps_live", 0),
                "tx_bps_live": p.get("tx_bps_live", 0),
                # SFP / Copper detection (universal — works on Zyxel, TP-Link, QNAP, ASUS, etc.)
                "is_sfp": bool(port_info.get("is_sfp", False)),
                "is_copper": bool(port_info.get("is_copper", True)),
                "interface": port_info.get("if_descr"),  # e.g. "eth5"
                "custom": p.get("port_custom"),
            }
            if self.coordinator.include_vlans and p.get("vlan") is not None:
                attrs["vlan_id"] = p["vlan"]
            if has_poe:
                attrs.update({
                    "poe_power_watts": round(p.get("poe_power", 0) / 1000.0, 2),
                    "poe_enabled": self._poe_enabled(p.get("poe_status")),
                    "poe_class": p.get("poe_status"),
                })
            return attrs
        except Exception as e:  # noqa: BLE001 - attributes must never raise
          _LOGGER.debug("Error building attributes for port %s: %s", self.port, e)
        return {}

# --- System Sensors ---

class SystemCpuSensor(SwitchPortBaseEntity):
    """CPU usage sensor."""
    _attr_name = "CPU Usage"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = None
    _attr_icon = "mdi:cpu-64-bit"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id_suffix = "system_cpu"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return None
        return _to_float(self.coordinator.data.system.get("cpu"))
            
class CustomValueSensor(SwitchPortBaseEntity):
    _attr_name = "Custom Value"
    _attr_icon = "mdi:text-box-search"

    def __init__(self, coordinator, entry_id):
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_custom_value"

    @property
    def native_value(self):
        """Return the custom OID value safely."""
        if not self.coordinator.data:
            return ""
        try:
            return self.coordinator.data.system.get("custom")
        except (ValueError, TypeError):
            return ""

class SystemMemorySensor(SwitchPortBaseEntity):
    """Memory usage sensor."""
    _attr_name = "Memory Usage"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = None
    _attr_icon = "mdi:memory"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id_suffix = "system_memory"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return None
        return _to_float(self.coordinator.data.system.get("memory"))


class SystemUptimeSensor(SwitchPortBaseEntity):
    """System Uptime sensor."""
    _attr_name = "Uptime"
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_unique_id_suffix = "system_uptime"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> int | None:
        """Return the state of the sensor (in seconds)."""
        if not self.coordinator.data:
            return None
        # Uptime OID typically returns hundredths of a second. Convert to seconds.
        uptime_hsec = _to_float(self.coordinator.data.system.get("uptime"))
        return int(uptime_hsec / 100) if uptime_hsec is not None else None


class SystemHostnameSensor(SwitchPortBaseEntity):
    """System Hostname sensor (for device name info)."""
    _attr_name = "Hostname"
    _attr_icon = "mdi:dns"
    _attr_unique_id_suffix = "system_hostname"

    def __init__(self, coordinator: SwitchPortCoordinator, entry_id: str) -> None:
        super().__init__(coordinator, entry_id)
        self._attr_unique_id = f"{entry_id}_{self._attr_unique_id_suffix}"

    @property
    def native_value(self) -> str | None:
        """Return the state of the sensor."""
        if not self.coordinator.data:
            return ""
        try:
            return self.coordinator.data.system.get("hostname")
        except (ValueError, TypeError):
            return ""


# =============================================================================
# Setup
# =============================================================================
async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the platform from config_entry. vlans override always to true"""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    # Create entities
    entities = [
        BandwidthSensor(coordinator, entry.entry_id),
        TotalPoESensor(coordinator, entry.entry_id),
        SystemCpuSensor(coordinator, entry.entry_id),
        CustomValueSensor(coordinator, entry.entry_id),
        FirmwareSensor(coordinator, entry.entry_id),
        SystemMemorySensor(coordinator, entry.entry_id),
        SystemUptimeSensor(coordinator, entry.entry_id),
        SystemHostnameSensor(coordinator, entry.entry_id),
    ]

    # Per-port status sensors (traffic/speed data lives in attributes)
    for port in coordinator.ports:
        entities.append(PortStatusSensor(coordinator, entry.entry_id, port))

    async_add_entities(entities)

    @callback
    def _async_update_device_info() -> None:
        """Keep the device's name and firmware in step with the switch."""
        if not coordinator.data:
            return
        try:
            system = coordinator.data.system
            dev_reg = device_registry.async_get(hass)
            identifier = (DOMAIN, f"{entry.entry_id}_{coordinator.host}")
            if hasattr(dev_reg, "async_get_device_by_identifier"):
                # HA 2026.11+: async_get_device is deprecated (breaks in 2027.8)
                device_entry = dev_reg.async_get_device_by_identifier(identifier, entry.entry_id)
            else:
                device_entry = dev_reg.async_get_device(identifiers={identifier})
            if device_entry:
                dev_reg.async_update_device(
                    device_entry.id,
                    name=(system.get("hostname") or "").strip() or f"Switch {coordinator.host}",
                    manufacturer=_device_manufacturer(coordinator),
                    sw_version=system.get("firmware"),
                )
        except Exception as err:  # noqa: BLE001 - device-registry refresh must not break the update
            _LOGGER.error("Device info update failed for %s: %s", coordinator.host, err)

    # Once per poll for the whole switch (it used to run in every entity).
    entry.async_on_unload(coordinator.async_add_listener(_async_update_device_info))
    _async_update_device_info()
