# Switch Port Integration Pro
[![Home Assistant](https://img.shields.io/badge/Home_Assistant-00A1DF?style=flat-square&logo=home-assistant&logoColor=white)](https://www.home-assistant.io)
[![HACS](https://img.shields.io/badge/HACS-Default-41BDF5?style=flat-square)](https://hacs.xyz)
[![HACS Action](https://img.shields.io/github/actions/workflow/status/partach/switch_port_card_pro/validate-hacs.yml?label=HACS%20Action&style=flat-square)](https://github.com/partach/switch_port_card_pro/actions)
[![Installs](https://img.shields.io/github/downloads/partach/switch_port_card_pro/total?color=28A745&label=Installs&style=flat-square)](https://github.com/partach/switch_port_card_pro/releases)
[![License](https://img.shields.io/github/license/partach/switch_port_card_pro?color=ffca28&style=flat-square)](https://github.com/partach/switch_port_card_pro/blob/main/LICENSE)
[![HACS validated](https://img.shields.io/badge/HACS-validated-41BDF5?style=flat-square)](https://github.com/hacs/integration)

This Home Assistant integration shows the status of your switch ports and includes embedded SNMP integration (no need to setup SNMP seperately via configuration files).

Any remarks or questions? Please see our Discussion corner on GitHub

<p align="center">
  <img src="https://github.com/partach/switch_port_card_pro/blob/main/pro%20snmp%20integration%20success.png" width="600"/>
  <br>
  <em>Integration after installation</em>
</p>
<p align="center">
  <img src="https://github.com/partach/switch_port_card_pro/blob/main/pro%20card%20visual.png" width="600"/>
  <br>
  <em>Live port status per switch with color coding (can be configured in several ways)</em>
</p>

**IMPORTANT**: SNMP requires the right base-oid's for getting the required data.
This base oid can be manufacturer dependent and are sometimes hard to find. 
The integration uses baseoids that you can configure on the fly and has default some standard ones.

<p align="center">
  <img src="https://github.com/partach/switch_port_card_pro/blob/main/pro%20integration%20setting%20options.png" width="120"/>
  <br>
  <em>integration configuration option after install</em>
</p>

## Features (Integration + Card)
- No entities have to be set manually for SNMP!
- Supports multiple hubs (switch instances). You can monitor your whole switch farm from one dashboard
- Indication of `10M`, `100M`, `1G`, `2.5G`, `5G`, `10G`, `25G`, `40G`, `100G`, `DOWN`
- Fully configurable UI to show the information per port as you want it.
- Automatic detection of number of available ports (if standard oid is honored by network Switch)
- Visible vlan tagging (ports show to which VLAN they belong)
- Indication of port name, vlan id, Rx speed, Tx speed, POE power, POE status,  
- Cpu load and memory load indication as well as firmware version.
- Custom system OID possibility (monitor your specific need like temperature)
- Custom per port OID (will be 'walked' and information collected per port)
- Compact mode (for smaller dashboards)
- Hover Tooltip per port showing status details per port
- Integration (and card) configuration screen
- Dark / Light Mode

## Installation
Options:
1. Install via HACS
   * This integration including the card <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=partach&repository=switch_port_card_pro"><img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Open in HACS" width="150" height="75"></a>
    * After HA reboot (Needed for new integrations): choose 'add integration' (in devices and services) and choose `switch_port_card_pro` in the list.
    
2. Install manually:
   * The integration: In UI go to `HACS`--> `custom repositories` --> `Repo`: partach/switch_port_card_pro, `Type`: Integration
   * Reboot
     
Let the install config of the integration guide you as it asks you network switch IP and SNMP community string (make sure network switch is configured for SNMP).

Use the card: `Dashboard` --> `Edit` --> `Add Card` --> chose in the card list the ` switch_port_card_pro`.<br>
Don't forget to refresh the browser for the card to be visible. Much can be fixed with browser refresh and fixing browser caching...

## Preparing your network switch
You need to enable SNMP in your switch. This is different per manufacturer, please follow the switch manual.
What is important that you need:
 * SNMP option enabled (tricky to find on some switches)
 * Define the community string (per default this is named `public` but you can change for slightly better security). Info is needed by integration during setup
 * The example uses SNMP Version v2C that you should set both at switch side and during initial integration configuration
 * Set target IP trap desitnation (on your network switch) towards your HA IP
 * Some switches require different additional details settings (follow manufacturer manual)

## Configuration options
The card comes with a configuration dialog that guides the instalation in HA.
<p align="center">
  <img src="https://github.com/partach/switch_port_card_pro/blob/main/pro%20card%20configuration.png" width="600"/>
  <br>
  <em>configuration of the card</em>
</p>

| Setting | Result                          | 
|-------|---------------------------------------------|
| Title    | The title shown at the top of the card | 
| Device   | The entity that represents your switch  | 
| Fallback Entity  |  Optional if HA has issues with device recognition. Choose an entity belonging to the integration | 
|  Total Ports   |  The total number of ports to shown in the card | 
|  First SFP Port   |  At which index is the port an SFP port | 
|  Bandwidth   |  The maximum bandwidth the switch can handle (in Gbps) | 
|  Custom system value text   |  You can set your own system oid to monitor. This text is shown in the card to represent the retreived value | 
|  Custom port value text   |  You can set your own per port oid to monitor. This text is shown in the Hoover text to represent the retreived values | 
|  Port Size  | You can choose how big the port should be shown on the card. Mostly affects text size | 
|  Ports per Row   | You can tweak your card toward the number of ports per row that will be shown | 
|  Port 2 row display   | Choose which value to show in the second row to of the port display (can be none) | 
|  Port 3 row display   | Choose which value to show in the third row to of the port display (can be none) | 
|  Port name overrides   | YAML-only map for manually overriding displayed port names by port number | 
|  Port color scheme   |  Choose the dynamic port color scheme | 
|  Card Background Color   | Set any rgba value for the background of the card | 
|  Show Bandwidth gauge   | Toggle to show or not show the bandwidth gauge | 
|  Show System info   | Toggle to show or not show the system info tray | 
|  Show Port Selection Title   | Toggle to show or not show the title for the 2 port sections | 
|  Hide Unused Ports   |  If you have ports that are unused in your switch you can disable them showing up in the card | 
|  Inactive for (>hours)   |  Tied to hiding ports. Inactive ports keep being shown until after this setting. To ensure temporary inactive ports to show up in the card for the set amount of hours. | 

## Using the card example
The card has a configuration screen which can be used in stead...
```yaml
  type: custom:switch-port-card-pro
  device: sensor.switch_192_168_1_1
  name: XGS1935
  compact_mode: false
  show_total_bandwidth: false
  show_live_traffic: true
  total_ports: 28
  sfp_start_port: 25
  show_system_info: true
  show_port_type_labels: false
  custom_text: Temperature MAC
```

### Manual port name overrides
Some switches expose SNMP port status but do not publish custom port names. You can override the names shown by the card in YAML:
```yaml
  type: custom:switch-port-card-pro
  ...
  row2: name
  port_name_overrides:
    1: Router
    2: NAS
    3: Living room AP
    8: TV
```

### Turn PoE on/off from the card (optional)
If your switch has a Home Assistant `switch` entity per port for PoE (for example from the
[Netgear PoE Switch](https://github.com/brianegge/homeassistant-netgear-poe) integration), the card can use it.
Tell it where the entities are, and a tap on a port asks "are you sure?" (Home Assistant's own confirmation dialog) before it turns PoE on or off.
A long press still opens the port details.
```yaml
  type: custom:switch-port-card-pro
  ...
  poe_switch_entity: switch.my_switch_port_{port}_poe   # {port} = port number
  port_tap_action: poe-toggle                           # default: more-info (port details)
  poe_protected_ports: [22, 24]                         # tap never offers PoE toggle here (uplink, router, ...)
  row3: poe_power                                       # optional: show the PoE power (W) on the port
```
- Ports with a differently named entity can be set one by one with `poe_switches: { 5: switch.some_other_entity }`, this wins over the pattern.
- The green "P" badge follows the PoE switch (a red "OFF" chip and a dashed red border when PoE is off) and the port tooltip shows the PoE state and watts.
- Nothing changes unless `port_tap_action: poe-toggle` is set. The card does not need the PoE integration, any switch entity per port works.

## If auto port detection does not work
SNMP implementations vary a lot sadly. I will try to update with specific examples shared.
Per **default**, if the auto port detection does not work, the configuration will show **8 ports**.
See picture below how to set the number of ports to the desired amount via the port selection drop down selection list (if auto detect fails).
<p align="center">
  <img src="https://github.com/partach/switch_port_card_pro/blob/main/config%20setting.png" width="600"/>
  <br>
  <em>configuration of the integration</em>
</p>

## Verified oids for zyxel 1935
Example uses switch name 'switch 192.168.1.1'. The number 890 is the zyxel manufacturer code (oid's  with that number are manufacturer specific)

For the 'port oid's' the integration will walk these oid's (meaning the sw puts .1 for port 1 behind it, etc.)
| Port # | Entity ID Example                          | Attribute        | Description                          | SNMP OID (or note)                  |
|-------|---------------------------------------------|------------------------|--------------------------------------|-------------------------------------|
| –     | `sensor.switch_192_168_1_1_total_bandwidth` | `state`                | Total switch bandwidth (Mbps)        | Custom aggregate (SW calculates)     |
| –     | `sensor.switch_192_168_1_1_system_cpu`      | `state`                | CPU usage (%)                        | `1.3.6.1.4.1.890.1.15.3.2.8.0`  |
| –     | `sensor.switch_192_168_1_1_system_memory`   | `state`                | Memory usage (%)                     | `1.3.6.1.4.1.890.1.15.3.2.5.0`  |
| –     | `sensor.switch_192_168_1_1_firmware`     | `state`                | Firmware text                     | `1.3.6.1.4.1.890.1.15.3.1.6.0`  |
| –     | `sensor.switch_192_168_1_1_hostname`     | `state`                | The vendor name and type                     | `1.3.6.1.2.1.1.5.0`  |
| –     | `sensor.switch_192_168_1_1_uptime`     | `state`                | The up time of the switch                     | `1.3.6.1.2.1.1.3.0`  |
| x     | `sensor.switch_192_168_1_1_port_x_status`   | `port_name`            | Port description / name              | `1.3.6.1.2.1.31.1.1.1.18`        |
| x     | `sensor.switch_192_168_1_1_port_x_status`   | `status`               | Link state (up/down)                 | `1.3.6.1.2.1.2.2.1.8`             |
| x     | `sensor.switch_192_168_1_1_port_x_status`   | `speed_bps`            | Current link speed in bps (with ifSpeed, ifHighSpeed is read automatically for ports above ~4 Gbps) | `1.3.6.1.2.1.2.2.1.5`  (32 bit)  `1.3.6.1.2.1.31.1.1.1.15`  (64 bit) |  
| x     | `sensor.switch_192_168_1_1_port_x_status`   | `rx_bps_live`          | Real-time RX bandwidth (bps)         | Calculated from `1.3.6.1.2.1.2.2.1.10`; the 64-bit counter `1.3.6.1.2.1.31.1.1.1.6` is used automatically when the switch has it (SNMP v2c) |
| x     | `sensor.switch_192_168_1_1_port_x_status`   | `tx_bps_live`          | Real-time TX bandwidth (bps)         | Calculated from `1.3.6.1.2.1.2.2.1.16`; 64-bit `1.3.6.1.2.1.31.1.1.1.10` when available |
| x     | `sensor.switch_192_168_1_1_port_x_status`   | `poe_enabled`          | PoE enabled on port                  | `1.3.6.1.4.1.<vendor>.poe.x`       |
| x     | `sensor.switch_192_168_1_1_port_x_status`   | `vlan_id`              | Current VLAN (if supported)          | `1.3.6.1.2.1.17.7.1.4.5.1.1`     |

## Troubleshooting
- **A switch shows as unavailable / "No SNMP response"**: the integration gets no SNMP answer. Check the address, SNMP port and community with **Reconfigure** (⋮ menu of the switch entry), and the SNMP version in the options. Old switches and e.g. MikroTik SwOS only speak SNMP v1; this is detected when a switch is added.
- **Download diagnostics** (⋮ menu of the switch entry) gives a file with the detected ports, the OIDs in use and the last values read. The SNMP community is left out. Please attach it when reporting an issue.
- OIDs can be pasted as `.1.3.6.1...` or `1.3.6.1...`; spaces and leading/trailing dots are removed.

## Development
```
pip install -r requirements_test.txt
python -m pytest
```

## Discussion 
See [here](https://github.com/partach/switch_port_card_pro/discussions)

## Changelog
See [CHANGELOG.md](https://github.com/partach/switch_port_card_pro/blob/main/CHANGELOG.md)

## Issues
Report at GitHub [Issues](https://github.com/partach/switch_port_card_pro/issues)

## Support development
If you like it and find it usefull or want to support this and future developments it would be greatly appreciated :)

[![Donate](https://img.shields.io/badge/Donate-PayPal-green.svg?style=flat-square)](https://paypal.me/therealbean)
