"""Async SNMP helper works perfectly with pysnmp-7"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    SnmpEngine,
    UdpTransportTarget,
    get_cmd,
    walk_cmd,
)
from pysnmp.proto.rfc1902 import OctetString

try:
    from pysnmp.hlapi.v3arch.asyncio import bulk_walk_cmd
except ImportError:  # very old pysnmp 7 builds
    bulk_walk_cmd = None

from .const import (
    CONF_OID_IDESCR,
    CONF_OID_IFHIGHSPEED,
    CONF_OID_IFSPEED,
    CONF_OID_IFTYPE,
    CONF_OID_SYSDESCR,
    CONF_OID_SYSUPTIME,
)

_LOGGER = logging.getLogger(__name__)

# Cisco Small Business rlInterfaces MIB
# swIfTransceiverType, indexed by ifIndex:
#   1 = regular
#   2 = fiberOptics
#   3 = comboRegular
#   4 = comboFiberOptics
CISCO_SB_TRANSCEIVER_TYPE_OID = "1.3.6.1.4.1.9.6.1.101.43.1.1.7"

# Rows asked for per GETBULK request. Small enough to fit one UDP packet on
# tables with long strings (ifAlias), large enough to read 48 ports in 3 requests.
BULK_MAX_REPETITIONS = 20

_OID_RE = re.compile(r"^\d+(\.\d+)*$")


def normalize_oid(oid: str | None) -> str:
    """Return an OID without surrounding spaces or dots ('' for none).

    OIDs are often pasted from snmpwalk output as '.1.3.6.1...' or with a
    trailing space; left as they are, the walk silently returns nothing.
    """
    return (oid or "").strip().strip(".").strip()


def is_valid_oid(oid: str) -> bool:
    """Return True for a numeric dotted OID (after normalize_oid)."""
    return bool(_OID_RE.match(oid))


_HEX_BYTES_RE = re.compile(r"0x(?:[0-9a-fA-F]{2})+")


def _decode_text(raw: bytes) -> str | None:
    """Decode the bytes of an SNMP text, or return None if they are not text.

    Trailing NUL bytes are dropped; some switches (e.g. D-Link DGS-1100) send
    them now and then. Text is UTF-8, or Latin-1 on older switches.
    """
    raw = raw.rstrip(b"\x00")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        # Any bytes are valid Latin-1, so only believe it for mostly plain text.
        if 2 * sum(byte > 126 for byte in raw) > len(raw):
            return None
        text = raw.decode("latin-1")
    return text if all(char.isprintable() or char in "\t\r\n" for char in text) else None


def snmp_text(value: str) -> str:
    """Return the readable form of an SNMP value that is known to be text.

    pysnmp prints a text with any byte outside printable ASCII as hex: "port1"
    with a trailing NUL byte becomes "0x706f72743100", and "Büro" becomes
    "0x42c3bc726f". Hex that does not decode to text is returned as it is.

    Only use this where a text is expected: binary data can look the same.
    """
    if _HEX_BYTES_RE.fullmatch(value):
        text = _decode_text(bytes.fromhex(value[2:]))
        if text is not None:
            return text
    return value.rstrip("\x00")


def _pretty_value(value: Any) -> str:
    """value.prettyPrint(), but without losing letters.

    For a field whose MIB says it is ASCII text (sysName, sysDescr), pysnmp
    drops every other byte: "Büro" becomes "Bro".
    """
    if isinstance(value, OctetString) and getattr(value, "displayHint", "") == "255a":
        raw = value.asOctets()
        if not raw.isascii() and (text := _decode_text(raw)) is not None:
            return text
    return value.prettyPrint()


# Global engine and lock for thread-safe initialization
_SNMP_ENGINE = None
_ENGINE_LOCK = asyncio.Lock()


def _iter_pysnmp_mib_module_names(mib_builder):
    """Yield bundled PySNMP MIB module names from file-backed MIB sources."""
    seen = set()

    for mib_source in mib_builder.get_mib_sources():
        source_dir = getattr(mib_source, "_srcName", None)
        if not source_dir or not os.path.isdir(source_dir):
            continue

        for root, _dirs, files in os.walk(source_dir):
            for filename in files:
                if not filename.endswith(".py") or filename == "__init__.py":
                    continue

                module_name = os.path.splitext(filename)[0]
                if module_name not in seen:
                    seen.add(module_name)
                    yield module_name


def _create_engine():
    """Create and warm PySNMP's engine before it is used on the event loop."""
    engine = SnmpEngine()

    # PySNMP lazily loads a few bundled MIB modules during the first request and
    # response. Home Assistant flags those file reads when they happen on the
    # event loop, so force the lazy work into the executor with engine creation.
    mib_builder = engine.get_mib_builder()
    module_names = [
        "SNMPv2-SMI",
        "SNMPv2-TC",
        "SNMPv2-CONF",
        "SNMPv2-TM",
        "SNMPv2-MIB",
        "PYSNMP-SOURCE-MIB",
        "__SNMPv2-MIB",
    ]
    module_names.extend(_iter_pysnmp_mib_module_names(mib_builder))

    for module_name in dict.fromkeys(module_names):
        try:
            mib_builder.load_modules(module_name)
        except Exception as err:  # noqa: BLE001 - MIB preload is best-effort
            _LOGGER.debug("Unable to preload PySNMP MIB module %s: %s", module_name, err)

    try:
        mib_builder.import_symbols("SNMPv2-MIB", "snmpInPkts", "snmpOutPkts")
    except Exception as err:  # noqa: BLE001 - MIB preload is best-effort
        _LOGGER.debug("Unable to preload PySNMP MIB symbols: %s", err)

    return engine


async def _ensure_engine(hass):
    """Ensure SNMP engine is created (thread-safe)."""
    global _SNMP_ENGINE
    
    async with _ENGINE_LOCK:
        if _SNMP_ENGINE is None:
            _SNMP_ENGINE = await hass.async_add_executor_job(_create_engine)
            _LOGGER.debug("SNMP engine created")
    
    return _SNMP_ENGINE


async def async_snmp_get(
    hass,
    host: str,
    community: str,
    snmp_port: int,
    oid: str,
    timeout: int = 10,
    retries: int = 3,
    mp_model: int = 1,
) -> str | None:
    """Ultra-reliable async SNMP GET."""
    if not oid or not oid.strip():
        return None
    
    engine = await _ensure_engine(hass)
    transport = None
    
    try:
        transport = await UdpTransportTarget.create((host, snmp_port))
        transport.timeout = timeout
        transport.retries = retries
        obj_identity = ObjectIdentity(normalize_oid(oid))
        
        error_indication, error_status, _error_index, var_binds = await get_cmd(
            engine,
            CommunityData(community, mpModel=mp_model),
            transport,
            ContextData(),
            ObjectType(obj_identity),
        )

        if error_indication:
            if "timeout" in str(error_indication).lower():
                _LOGGER.debug("SNMP GET timeout: %s (oid=%s)", host, oid)
            else:
                _LOGGER.debug("SNMP GET error indication: %s", error_indication)
            return None

        if error_status:
            msg = error_status.prettyPrint()
            if "noSuchName" in msg or "noSuchObject" in msg:
                return None
            _LOGGER.debug("SNMP GET error status: %s", msg)
            return None

        return _pretty_value(var_binds[0][1]) if var_binds else None

    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - pysnmp raises many types; report as no value
        _LOGGER.debug("SNMP GET exception on %s (oid=%s): %s", host, oid, exc)
        return None


async def async_snmp_reachable(
    hass,
    host: str,
    community: str,
    snmp_port: int,
    mp_model: int = 1,
    oid: str = CONF_OID_SYSUPTIME,
    timeout: int = 3,
    retries: int = 2,
) -> bool:
    """Return True if the agent answers at all, False if it stays silent.

    Any SNMP response counts, an error status included (e.g. an SNMP view that
    hides sysUpTime): only a timeout or a send failure means unreachable. A
    wrong community also times out, as agents drop those requests.
    """
    engine = await _ensure_engine(hass)
    try:
        transport = await UdpTransportTarget.create((host, snmp_port))
        transport.timeout = timeout
        transport.retries = retries
        error_indication, _status, _index, _binds = await get_cmd(
            engine,
            CommunityData(community, mpModel=mp_model),
            transport,
            ContextData(),
            ObjectType(ObjectIdentity(oid)),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - pysnmp raises many types; treat as unreachable
        _LOGGER.debug("SNMP probe of %s:%s failed: %s", host, snmp_port, exc)
        return False
    if error_indication:
        _LOGGER.debug("SNMP probe of %s:%s: %s", host, snmp_port, error_indication)
        return False
    return True


async def async_snmp_walk(
    hass,
    host: str,
    community: str,
    snmp_port: int,
    base_oid: str,
    timeout: int = 10,
    retries: int = 3,
    mp_model: int = 1,
    bulk: bool = False,
) -> dict[str, str]:
    """
    Async SNMP WALK of the subtree under base_oid.
    Returns {full_oid: value} for all OIDs under base_oid.

    bulk=True uses GETBULK (several rows per request) instead of GETNEXT (one
    row per request). GETBULK does not exist in SNMPv1, so it is only used with
    v2c; callers should verify an agent handles it before relying on it.
    """
    base_oid = normalize_oid(base_oid)
    if not base_oid:
        return {}

    use_bulk = bulk and mp_model != 0 and bulk_walk_cmd is not None
    engine = await _ensure_engine(hass)
    results: dict[str, str] = {}
    transport = None
    subtree = base_oid + "."

    try:
        # Create and configure transport
        transport = await UdpTransportTarget.create((host, snmp_port))
        transport.timeout = timeout
        transport.retries = retries

        obj_identity = ObjectIdentity(base_oid)
        if use_bulk:
            iterator = bulk_walk_cmd(
                engine,
                CommunityData(community, mpModel=mp_model),
                transport,
                ContextData(),
                0,
                BULK_MAX_REPETITIONS,
                ObjectType(obj_identity),
                lexicographicMode=False,
                ignoreNonIncreasingOid=True,
            )
        else:
            iterator = walk_cmd(
                engine,
                CommunityData(community, mpModel=mp_model),
                transport,
                ContextData(),
                ObjectType(obj_identity),
                lexicographicMode=False,
                ignoreNonIncreasingOid=True,
            )
        
        try:
            async for error_indication, error_status, error_index, var_binds in iterator:
                if error_indication:
                    _LOGGER.debug("SNMP WALK error: %s", error_indication)
                    break
                
                if error_status:
                    _LOGGER.debug("SNMP WALK error status: %s", error_status.prettyPrint())
                    break
    
                for var_bind in var_binds:
                    oid, value = var_bind
                    oid_str = str(oid)
                    # Double-check we are still in the tree
                    if not oid_str.startswith(subtree):
                        return results
                    # With ignoreNonIncreasingOid an agent that hands back an OID
                    # it already sent would keep the walk going forever.
                    if oid_str in results:
                        _LOGGER.debug(
                            "SNMP WALK on %s (oid=%s) returned %s again; stopping",
                            host, base_oid, oid_str,
                        )
                        return results
                    results[oid_str] = value.prettyPrint()
        except asyncio.CancelledError:
            raise
        except Exception as iter_err:  # noqa: BLE001 - pysnmp raises many types; keep partial results
            _LOGGER.debug("SNMP WALK iterator failed on %s (oid=%s): %s", host, base_oid, iter_err)
    
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - pysnmp raises many types; keep partial results
        _LOGGER.debug("SNMP WALK failed on %s (%s): %s", host, base_oid, exc)
    
    return results


async def async_snmp_bulk(
    hass,
    host: str,
    community: str,
    snmp_port: int,
    oid_list: list[str],
    timeout: int = 8,
    retries: int = 2,
    mp_model: int = 1,
) -> dict[str, str | None]:
    """Fast parallel GET for system OIDs. Skips empty/blank OIDs."""
    if not oid_list:
        return {}

    # Filter out empty or whitespace-only OIDs
    filtered_oids = []
    results_template = {}
    for oid in oid_list:
        stripped = oid.strip() if oid else ""
        if stripped:
            filtered_oids.append(stripped)
            results_template[stripped] = None
        else:
            results_template[oid] = None

    if not filtered_oids:
        return results_template

    # Perform parallel GET only on valid OIDs
    async def _get_one(oid: str):
        return await async_snmp_get(
            hass, host, community, snmp_port, oid,
            timeout=timeout, retries=retries, mp_model=mp_model
        )

    valid_results = await asyncio.gather(*[_get_one(oid) for oid in filtered_oids])

    # Combine results back
    for oid, result in zip(filtered_oids, valid_results):
        results_template[oid] = result

    # Preserve original oid_list order
    final_results = {}
    for oid in oid_list:
        stripped = oid.strip() if oid else ""
        final_results[oid] = results_template.get(stripped)

    return final_results


async def discover_physical_ports(
    hass,
    host: str,
    community: str,
    snmp_port,
    mp_model: int = 1,
) -> dict[int, dict[str, Any]]:
    """
    Auto-discover real physical ports and perfectly classify copper vs SFP/SFP+.
    Works on: Zyxel, TP-Link, QNAP, Ubiquiti, Cisco, ASUS, MikroTik, Netgear, D-Link, etc.
    """
    mapping: dict[int, dict[str, Any]] = {}
    logical_port = 1

    try:
        # Step 1: Get interface descriptions
        descr_data = await async_snmp_walk(
            hass, host, community, snmp_port, CONF_OID_IDESCR, mp_model=mp_model
        )
        if not descr_data:
            _LOGGER.debug("discover_physical_ports: no ifDescr data from %s", host)
            return {}
        
        _LOGGER.debug("ifDescr data from %s: %d interfaces found", host, len(descr_data))
        
        # Step 2: Get interface types (for reliable SFP detection)
        type_data = await async_snmp_walk(
            hass, host, community, snmp_port, CONF_OID_IFTYPE, mp_model=mp_model
        )
        _LOGGER.debug("ifType data from %s: %d types found", host, len(type_data))
        
        # Step 3: Get speed data
        speed_data = await async_snmp_walk(
            hass, host, community, snmp_port, CONF_OID_IFSPEED, mp_model=mp_model
        )
        high_speed_data = await async_snmp_walk(
            hass, host, community, snmp_port, CONF_OID_IFHIGHSPEED, mp_model=mp_model
        )
        
        # Step 4: Get sysDescr for manufacturer info
        # sysDescr.0 is a single value: a walk of it returns nothing, so GET it.
        sys_descr = await async_snmp_get(
            hass, host, community, snmp_port, CONF_OID_SYSDESCR,
            timeout=5, retries=1, mp_model=mp_model,
        )
        sys_descr = snmp_text(sys_descr or "") or "Unknown"
        _LOGGER.debug("sysDescr from %s: %s", host, sys_descr)
        
        # Extract manufacturer from sysDescr
        manufacturer = _extract_manufacturer(sys_descr)

        # Cisco Small Business switches expose the active transceiver/media
        # type through rlInterfaces::swIfTransceiverType. Standard IF-MIB
        # reports both copper and SFP ports as ethernetCsmacd(6), so it cannot
        # reliably distinguish the active side of combo ports. Probe the
        # vendor-specific table directly instead of relying on sysDescr:
        # unsupported devices simply return no usable table data.
        cisco_transceiver_data = await async_snmp_walk(
            hass,
            host,
            community,
            snmp_port,
            CISCO_SB_TRANSCEIVER_TYPE_OID,
            mp_model=mp_model,
        )
        _LOGGER.debug(
            "Cisco transceiver probe from %s: %d interfaces found",
            host,
            len(cisco_transceiver_data),
        )

        sorted_oids = sorted(descr_data.keys(), key=lambda x: int(x.split('.')[-1]))
        for oid_str in sorted_oids:
            descr_raw = descr_data[oid_str]
            try:
                # Extract ifIndex from the end of the OID
                if_index = int(oid_str.split(".")[-1])
                descr_clean = snmp_text(descr_raw).strip()
                descr_lower = descr_clean.lower()
            except (ValueError, IndexError, AttributeError):
                continue
            
            # === STEP 1: Reject obvious virtual/junk interfaces ===
            if _is_virtual_interface(descr_lower):
                continue
            
            # === STEP 2: Accept anything that looks like a real port ===
            is_likely_physical = _is_physical_interface(descr_lower, descr_clean, if_index)
            
            if not is_likely_physical:
                continue
            
            # === STEP 3: SFP vs Copper detection ===
            if_type = _get_interface_type(type_data, if_index)
            is_sfp, detection = _detect_sfp_port(if_type, descr_lower)

            # Cisco Small Business switches provide a more authoritative
            # media type than the generic IF-MIB data. Only override the
            # generic detection when the vendor-specific value is known.
            raw_transceiver_type = cisco_transceiver_data.get(
                f"{CISCO_SB_TRANSCEIVER_TYPE_OID}.{if_index}"
            )
            if raw_transceiver_type is not None:
                try:
                    transceiver_type = int(raw_transceiver_type)
                    if transceiver_type in (2, 4):
                        is_sfp = True
                        detection = "cisco_transceiver_type"
                    elif transceiver_type in (1, 3):
                        is_sfp = False
                        detection = "cisco_transceiver_type"
                except (ValueError, TypeError):
                    pass

            is_copper = not is_sfp
            
            # === STEP 4: Port speed ===
            speed_mbps = _get_port_speed(speed_data, high_speed_data, if_index)
            
            # === STEP 5: Friendly name generation ===
            name = _generate_port_name(descr_clean, descr_lower, logical_port)
            
            mapping[logical_port] = {
                "if_index": if_index,
                "name": name,
                "if_descr": descr_clean,
                "is_sfp": is_sfp,
                "is_copper": is_copper,
                "detection": detection,
                "speed_mbps": speed_mbps,
                "manufacturer": manufacturer,
            }
            logical_port += 1
        
        copper_count = sum(1 for p in mapping.values() if p["is_copper"])
        sfp_count = len(mapping) - copper_count
        _LOGGER.info(
            "Auto-discovered %d physical ports on %s → %d copper, %d SFP/SFP+ | Manufacturer: %s",
            len(mapping), host, copper_count, sfp_count, manufacturer
        )
        return mapping
        
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.exception("Failed to auto-discover ports on %s", host)
        return {}


# sysDescr keyword -> vendor, checked in order (case-insensitive).
_VENDOR_KEYWORDS = (
    ("mikrotik", "MikroTik"), ("routeros", "MikroTik"), ("swos", "MikroTik"),
    ("cisco", "Cisco"), ("catalyst", "Cisco"),
    ("zyxel", "Zyxel"),
    ("tp-link", "TP-Link"), ("jetstream", "TP-Link"), ("omada", "TP-Link"),
    ("netgear", "Netgear"), ("prosafe", "Netgear"),
    ("d-link", "D-Link"),
    ("ubiquiti", "Ubiquiti"), ("edgeswitch", "Ubiquiti"), ("unifi", "Ubiquiti"),
    ("aruba", "Aruba"), ("procurve", "HPE"), ("officeconnect", "HPE"),
    ("hewlett", "HPE"), ("hpe ", "HPE"), ("hp ", "HPE"),
    ("juniper", "Juniper"), ("junos", "Juniper"),
    ("h3c", "H3C"), ("huawei", "Huawei"), ("qnap", "QNAP"), ("asus", "ASUS"),
    ("dell", "Dell"), ("extreme", "Extreme Networks"), ("fortiswitch", "Fortinet"),
    ("fortinet", "Fortinet"), ("linksys", "Linksys"), ("trendnet", "TRENDnet"),
    ("arista", "Arista"), ("ruckus", "Ruckus"), ("brocade", "Brocade"),
    ("allied tele", "Allied Telesis"), ("edgecore", "Edgecore"),
    ("edge-core", "Edgecore"), ("planet", "PLANET"), ("engenius", "EnGenius"),
    ("synology", "Synology"), ("zte", "ZTE"), ("lancom", "LANCOM"),
)
_NOT_A_VENDOR = {
    "version", "software", "hardware", "release", "build", "linux", "switch",
    "gigabit", "managed", "smart", "ethernet", "layer", "the", "unknown", "snmp",
    "fast", "web", "port", "poe",
}


def _extract_manufacturer(sys_descr: str) -> str:
    """Extract manufacturer name from sysDescr string."""
    if not sys_descr or sys_descr == "Unknown":
        return "Unknown"

    lowered = sys_descr.lower() + " "
    for keyword, vendor in _VENDOR_KEYWORDS:
        # at the start of a word, so "asus" does not match "pegasus"
        if re.search(rf"(?<![a-z]){re.escape(keyword)}", lowered):
            return vendor

    # Otherwise the first word, if it looks like a name rather than a model
    # number or a generic word: "Acme S3100-26C, Software Version..." -> "Acme"
    first_word = sys_descr.split(" ")[0].strip(",;:")
    if len(first_word) >= 3 and first_word.isalpha() and first_word.lower() not in _NOT_A_VENDOR:
        return first_word
    return "Unknown"


def _is_virtual_interface(descr_lower: str) -> bool:
    """Check if interface description indicates a virtual interface."""
    # Quick rejections first
    if any(x in descr_lower for x in ["cpu interface", "link aggregate", "logical-int", "port-channel", "stackport", "stacksub"]):
        return True
    
    # Patterns that should match at word start
    word_start_bad = [
        r'\bvlan', r'\btun', r'\bgre', r'\bimq', r'\bifb',
        r'\berspan', r'\bip_vti', r'\bip6_vti', r'\bip6tnl',
        r'\bip6gre', r'\bwds', r'\bloopback', r'\bpo\d+'
    ]
    if any(re.search(pattern, descr_lower) for pattern in word_start_bad):
        return True
    
    # Patterns that need exact word match
    exact_word_bad = [
        r'\blo\b', r'\bbr\b', r'\bdummy\b', r'\bwlan\b',
        r'\bath\b', r'\bwifi\b', r'\bwl\b', r'\bbond\b',
        r'\bveth\b', r'\bbridge\b', r'\bvirtual\b', r'\bnull\b',
        r'\bsit\b', r'\bipip\b', r'\bbcmsw\b', r'\bspu\b'
    ]
    if any(re.search(pattern, descr_lower) for pattern in exact_word_bad):
        return True

    # The same Linux names with a number, which the exact-word patterns above
    # miss: Wi-Fi radios (wlan0, ath0, wl0.1), bridges, bonds, container links.
    if re.search(r'\b(?:wlan|ath|wifi|wl|br|bond|dummy)\d', descr_lower) or re.search(r'\bveth', descr_lower):
        return True

    # VLAN sub-interface of a physical port (eth0.100, lan1.20), not a port itself
    return bool(re.match(r'^(?:eth|lan|wan)\d+\.\d+$', descr_lower))


def _is_physical_interface(descr_lower: str, descr_clean: str, if_index: int) -> bool:
    """Check if interface description indicates a physical interface."""
    # Universal exclusion of management/console ports
    if any(k in descr_lower for k in ["mgmt", "management", "console"]):
        return False
        
    # Specifically catch Cisco/Standard management ports like GigabitEthernet0/0
    if re.search(r'ethernet0/0$', descr_lower):
        return False
    
    # Check for common physical port indicators
    is_likely_physical = (
        any(k in descr_lower for k in [
            "port", "eth", "ge.", "swp", "xe.", "lan", "wan", "sfp",
            "gigabit", "fasteth", "10g", "slot:", "level",
        ]) or
        re.match(r'^gigabitethernet\d+', descr_lower) or
        re.match(r'^[pg]\d+$', descr_lower) or
        (descr_lower.startswith("slot:") and "port:" in descr_lower)
    )
    
    # Special case: single-digit descriptions
    if descr_clean.isdigit():
        return if_index < 1000
    
    return is_likely_physical


def _get_interface_type(type_data: dict, if_index: int) -> int:
    """Extract interface type from SNMP data."""
    raw_type = "0"
    
    for t_oid, t_val in type_data.items():
        if t_oid.endswith(f".{if_index}"):
            raw_type = t_val
            break
    
    try:
        # Handle types like "ethernetCsmacd(6)"
        if '(' in str(raw_type):
            match_type = re.search(r'\((\d+)\)', str(raw_type))
            return int(match_type.group(1)) if match_type else 0
        return int(raw_type)
    except (ValueError, TypeError):
        return 0

def _detect_sfp_port(if_type: int, descr_lower: str) -> tuple[bool, str]:
    """Detect if port is SFP/fiber based on type and name."""
    # Netgear 10G special case
    if "10g - level" in descr_lower:
        return True, "netgear_10g_sfp"

    # Cisco stack/modular slot logic
    cisco_slot_match = re.search(r'gigabitethernet(\d+)/(\d+)/(\d+)', descr_lower)
    if cisco_slot_match:
        module_slot = int(cisco_slot_match.group(2))
        if module_slot > 0:
            return True, "cisco_module_sfp"
        return False, "cisco_fixed_copper"

    # Standard SNMP types for fiber
    if if_type in (56, 161, 171, 172):
        return True, "type_match"
    
    # Common keyword matching
    is_sfp_by_name = any(k in descr_lower for k in [
        "sfp", "fiber", "fibre", "optical", "1000base-x", "10gbase-", 
        "mini-gbic", "sfp+", "sfp28", "25g", "40g", "100g", "qsfp"
    ])
    
    if is_sfp_by_name or "fortygigabit" in descr_lower:
        return True, "name_keyword"

    return False, "default_copper"

def _get_port_speed(speed_data: dict, high_speed_data: dict, if_index: int) -> int:
    """Get port speed in Mbps."""
    # Try high-speed first (ifHighSpeed)
    raw_high = high_speed_data.get(f"{CONF_OID_IFHIGHSPEED}.{if_index}")
    if raw_high:
        try:
            return int(raw_high)
        except (ValueError, TypeError):
            pass
    
    # Fall back to regular speed (ifSpeed)
    raw_speed = speed_data.get(f"{CONF_OID_IFSPEED}.{if_index}")
    if raw_speed:
        try:
            return int(raw_speed) // 1_000_000
        except (ValueError, TypeError):
            pass
    
    return 0


def _generate_port_name(descr_clean: str, descr_lower: str, logical_port: int) -> str:
    """Generate a friendly port name."""
    # Slot:X Port:Y format
    if "slot:" in descr_lower and "port:" in descr_lower:
        match = re.search(r"port:\s*(\d+)", descr_lower, re.IGNORECASE)
        if match:
            return f"Port {match.group(1)}"
    
    # Pure numeric description
    if descr_clean.isdigit():
        return f"Port {descr_clean}"
    
    # Cisco GigabitEthernet format
    if "gigabitethernet" in descr_lower:
        match = re.search(r'(\d+)$', descr_lower)
        if match:
            return f"Port {match.group(1)}"
        return descr_clean
    
    # Already has "port" in name
    if "port " in descr_lower:
        return descr_clean
    
    # Standard interface names
    if descr_lower.startswith(("eth", "ge.", "swp", "xe.")):
        return descr_clean
    
    # Fallback
    return f"Port {logical_port}"
