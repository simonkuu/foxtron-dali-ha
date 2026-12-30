# Foxtron DALI for Home Assistant

Home Assistant integration for DALI installations with a Foxtron converter: DALI2net or DALInet
on the network, DALIusb or DALI232 on a USB or serial port. It talks to the converter directly,
or through the optional foxdali gateway when FOXsoft or DALIconfig keep running next to Home
Assistant. Protocol library:
[foxtron-dali-lib](https://github.com/simonkuu/foxtron-dali-lib) (`foxdali`).

Needs Home Assistant 2026.10 or later. DALI2net and DALIusb are tested on real hardware; DALI232
uses the same serial protocol as DALIusb.

## Installation (HACS)

1. Open **HACS** in Home Assistant → menu (`⋮`) → **Custom repositories**.
2. Add `https://github.com/simonkuu/foxtron-dali-ha` with category **Integration**.
3. Find **Foxtron DALI** in HACS and click **Download**.
4. Restart Home Assistant, then go to **Settings → Devices & services → Add integration → Foxtron DALI**.

## What you get

The first setup scans each bus (queries only) and caches the result; the `foxtron_dali.rescan`
service scans again. Foxtron units show their model (DALIpwm15, DALI4sw, …), read from the unit's
memory; units from other makers show their DALI device type.

| Platform | From |
|---|---|
| `light` | control gear (brightness; DT8 colour lights as RGBW) and DALI groups |
| `switch` | relays (device type 7): on = DAPC 254, off = DAPC 0 |
| `cover` | relay-driven blinds, position worked out from run time (option **Blinds**) |
| `event` | push-button inputs (`short_press`, `double_press`, `long_press_start`, …) |
| `binary_sensor` | occupancy inputs; per bus, whether its link is up and whether the converter reports a bus power problem (diagnostic) |
| `sensor` | temperature inputs (DALI4sw); illuminance (`lx`) for enabled light-sensor instances (D15); per push-button input, what it does by itself; per occupancy sensor, its local motion-control state; per DALItouch panel, screen and control summary (diagnostic) |
| `switch` (config) | per push-button input: whether it reports presses |
| `button` (config) | per control device: read push-button or motion-control settings; per DALItouch panel: read panel configuration; per bus: export a configuration backup |
| `button` (diagnostic) | per light: identify (blinks it three times, then puts its level back); per control device: identify (IDENTIFY DEVICE) |
| `select`, `number` (config) | per DALIrel4 relay: mode (standard / blinds), run time and safe delay; per DALImiw / DALImiwe sensor: motion-control mode, luminaire group, presence/absence levels and times, dead time, LED mode, and radar sensitivity (DALImiw) |
| `scene` | DALI scenes named in **Scenes** (options) |

- State follows all traffic on the bus: wall buttons, sensors, other controllers. After step,
  scene and fade commands the lights are re-read; a slow sweep catches anything missed.
- Entities are unavailable while the link to the converter is down; commands fail at once and are
  never replayed later. The bus's *Connectivity* sensor stays available and shows the link state.
- The bus's *Bus power* sensor turns on when the converter reports no bus voltage (no supply, or
  a short), mains voltage on the bus, or a supply that cannot power a DALI bus. The converter's
  serial number and firmware and hardware versions show on the bus device (a DALI2net reports
  one serial number per bus; a DALIusb has only a firmware version).
- Identify blinks a light between off and max level (both without fade). Relays have no identify
  button: they may drive a blind motor or a fan.
- English and Czech.
- Push-button inputs: **Read input settings** (or `foxtron_dali.read_inputs` for all) reads what
  each DALI4sw input does by itself, from its memory bank, and which events it reports. The
  input's *function* sensor then says whether it acts by itself (and on which lights), needs a
  controller such as Home Assistant, or does nothing; its attributes list the commands per event.
  Inputs that follow lights ("Lighting based" in DALIconfig) list them in `lighting_based`.
  An input reports presses to Home Assistant only if *reports presses* is on (its IEC 62386-301
  event filter). On follows Foxtron's advice: a push button reports short press and long press
  start/repeat/stop, not double press, which would delay every short press; an input set up as a
  switch (on while closed) reports pressed and released. On also sets the device/instance event
  scheme, so that each event says which input sent it. Reading takes 7–10 s per input.
- Brightness is linear (DALI 0–254 ↔ HA 0–255). Turning on without a brightness restores the last
  level. Without a transition, lights fade with the fade time stored in them. With one, the
  integration writes the nearest DALI fade time (0.7–90.5 s) into the light (or group) first and
  puts the old value back at the next command without a transition, unless something else has
  changed it meanwhile. Off with a transition fades down (DAPC 0); plain off is instant.

## Setting up an installation

A new installation can be put into service from Home Assistant alone, without Foxtron's
configuration software. **Configure** on the integration offers:

- **New devices**: searches a bus for units without a short address (new ones, or after a unit
  was replaced) and gives each a free address, then scans only those. Units that have an address
  are never touched. Control devices (buttons, sensors) are a separate search: it uses 24-bit
  frames, which the firmware of some dimmers misreads. Two units that happen to draw the same
  random address get the same short address; Identify shows it (two lights blink), and clearing
  that address and searching again separates them.
- Then per device: **Identify**, name and area on its device page; Foxtron units show their model.
- **Groups**: the members of each group 0–15, written into the gear, so wall buttons and sensors
  that send to a group work without Home Assistant.
- **Scenes**: set lights in Home Assistant, then store their current level (and colour) as a
  DALI scene 0–15 in each light, or take lights out of a scene. A named scene gets a scene entity.
- Relays: a DALIrel4's mode, run time and safe delay on its device page, written only for
  firmware the library allows (elsewhere the write is refused with a message). While a blinds
  pair is in standard mode its two relays are independent, so a group or broadcast "on" can
  drive the motor up and down at once: keep that time short. Blinds mode
  joins two relays (1+2 or 3+4) into one blind, so set it on the pair's first relay: the second
  relay's switch is unavailable while the pair drives a blind. Back in standard mode the second
  relay returns without an address and the integration gives it its old one again (or, for a
  pair set up in another tool, the next free address, with a notification).
- **Buttons and sensors**: configure DALI4sw push-button inputs from high-level presets (none,
  toggle, single-button dim, dim up, dim down, on, off, scene; fade byte 0 so lights keep their own
  fade; event reporting to HA on or off) with an explicit overwrite confirmation when an input holds
  a custom configuration; configure DALImiw / DALImiwe local DALI2+ motion control (also exposed as
  config entities on each sensor's device page). Both check verified firmware ranges in
  `foxdali.support`.
- **DALItouch panels**: find panels on a bus (addresses 0–15), edit screens and controls in a
  wizard, or add a panel control backed by any Home Assistant entity (automatically picks an empty
  virtual short address, writes a lighting-based toggle/slider or push-button, drives the HA entity
  on commands from the panel, and sends HA state back on the DALI dimming curve).
- **Export configuration** (button on the bus device, or `foxtron_dali.export_config`): one JSON
  file per bus under `/config/foxtron_dali/` with every unit's settings, groups, scenes and memory
  banks, and the DALItouch panel. Home Assistant's own backups include it. Reading only, one
  query per memory location: a push-button unit takes 1-2 minutes, a bus with ten of them half an
  hour. A location that does not answer is written as `--`.

Every write is read back from the device. Design: foxtron-dali-lib `docs/design.md`, D29-D35.

### Assist (AI-guided onboarding)

The integration registers an optional Home Assistant LLM API (**Foxtron DALI**, admin-only on HA
2026.11+) that can be enabled in any Home Assistant Assist conversation agent (OpenAI, Anthropic,
Google Gemini) or exposed through Home Assistant's built-in MCP Server. It walks through
identifying and naming lights, assigning rooms, groups, scenes, DALI4sw button presets, DALImiw
motion settings, and DALItouch HA-entity controls in natural language (text or voice, including the
Companion mobile app) without SSH or external tools. Every write goes through the same firmware
checks, read-back verification, custom-button overwrite confirmation, and DALItouch dry-run preview
as the UI.

## Services and events

- `foxtron_dali.recall_scene` (bus, target `A3` / `G2` / `broadcast`, scene)
- `foxtron_dali.gear_command` (bus, target, `off` / `up` / `down` / `recall_max_level` / … / `dapc` + level)
- `foxtron_dali.send_command` (bus, raw frame such as `0x07A0`, 16 or 24 bits): returns the answer
- `foxtron_dali.read_inputs` (optional bus, device): returns how many inputs were read
- `foxtron_dali.commission` (bus, `kind` `gear` / `device`): searches for unaddressed units, assigns free short addresses, and scans them
- `foxtron_dali.change_address` (bus, kind `gear` / `device`, from, to): moves one unit to a free
  short address; its entities and device follow it (names, areas and entity IDs stay)
- `foxtron_dali.set_group` (bus, group `0–15`, `members`): writes DALI group membership into the gear
- `foxtron_dali.store_scene` (bus, scene `0–15`, `lights`, optional `remove`, optional `name`): stores current levels/colours into a DALI scene (and optionally names it)
- `foxtron_dali.set_button_preset` (bus, device, instance, `preset`, optional `target`, `scene`, `report_events`, `confirm_overwrite`): writes a DALI4sw button preset (refuses to overwrite a custom configuration unless `confirm_overwrite: true`)
- `foxtron_dali.set_motion` (bus, device, optional `instance`, `mode`, `luminaire_group`, `presence_level`, `absence_level`, `presence_time`, `absence_time`, `manual_dead_time`, `led`, `sensitivity`): updates DALImiw / DALImiwe motion-control settings
- `foxtron_dali.export_config` (optional bus): writes the backup files and returns their paths
- `foxtron_dali.touch_find` (optional bus, `max_panel`): probes DALItouch panels 0–15 and reads those that answer
- `foxtron_dali.touch_read` (bus, panel, optional `save`): reads a panel live and optionally writes JSON to `/config/foxtron_dali/`
- `foxtron_dali.touch_write` (bus, panel, config, `apply` default `false`): dry-run by default (saves a backup and returns the diff); with `apply: true`, writes and reads back
- `foxtron_dali.add_touch_entity` (bus, `entity_id`, optional `panel`, `screen`, `label`, `kind`, `apply` default `false`): previews or writes a DALItouch control backed by any HA entity
- `foxtron_dali.remove_touch_binding` (`binding_id`, optional `remove_from_panel`): removes an HA-entity DALItouch bridge binding (and optionally clears the control on the panel)
- `foxtron_dali.rescan`, `foxtron_dali.export_rules`, `foxtron_dali.import_rules`
- Event `foxtron_dali_command`: every non-query command on the bus, whoever sent it (bus, command,
  target, param, power, frame, bits, ours)
- Event `foxtron_dali_input`: button and occupancy events and input values (bus, device, instance,
  event, …)

## Forwarding between buses

Repeats commands seen on one bus on another, like FOXsoft's forwarding rules: source bus and
address (`A50`, `G2`, `broadcast`), command range (-1 = direct arc power, 0–31 standard commands;
configuration commands and queries never), target bus and address. The echo of a forwarded
command is not forwarded back, so two-way pairs do not loop. Rules: Configure → Forwarding rules
(YAML). `switch.dali_forwarding` turns the engine on and off. Never run FOXsoft's forwarding at the
same time: every command would go out twice.

## Blueprints

`blueprints/automation/foxtron_dali/`:

| Blueprint | Use |
|---|---|
| DALI button action | any HA action from a wall-button event |
| DALI button countdown | button event → timer → action (for example ventilation boost off after 10 min) |
| DALI command countdown | an action some time after a bus command (for example blind auto-stop) |
| DALI motion lights | occupancy → lights with day/night brightness, off after vacancy |

## Setup

Settings → Devices & services → Add integration → Foxtron DALI, then pick how the converter is
connected.

- **Network** (DALI2net, DALInet): the integration searches the local network for converters
  (Foxtron's UDP search) and offers what it finds; pick one, check the bus ports (DALI2net: 23 and
  24) and finish. A DALI2net or DALInet that Home Assistant sees on the network (DHCP discovery,
  NetBurner MAC prefix) is offered by itself once it answers the search, except on installations
  that already go through the foxdali gateway. A converter in another network segment, or the foxdali gateway add-on
  (`127.0.0.1`), is entered by hand. Factory setting: static IP 192.168.1.241, changed with
  Foxtron's FOXnet Finder.
- **USB or serial port** (DALIusb, DALI232): pick the port. The converter must answer. One bus,
  `b0`. A converter that reports a serial number takes its entry along to another port; a
  DALIusb has none, so its entry is tied to the port and moving it to another port needs a new
  entry.
  - DALIusb: USB-C, appears as `/dev/ttyUSB0` (CH340 chip, driver built into Linux). It has its
    own switchable bus supply (128 mA), enough for a small bus.
  - DALI232: a 9-pin RS-232 port. Through a USB adapter, use one with real RS-232 levels and the
    DTR line wired: the DALI232 takes its power from DTR. Foxtron supplies a driver for the ATEN
    UC232A. The bus needs its own DALI supply.
  - One program per converter: Home Assistant holds the port while it runs.

## Planned

- Add to the HACS default repository (`home-assistant/brands` + `hacs/default`), later Home Assistant Core.
- Converter Modbus (DALI2net, DALInet and DALI232 also speak Modbus TCP/RTU) is not used.

## Development

Tests and a development Home Assistant on real buses: [docs/development.md](docs/development.md).

Design decisions (`Dn` in the code comments): foxtron-dali-lib, `docs/design.md`.

## Licence

Apache License 2.0, see [LICENSE](LICENSE). "Foxtron" and the product names are Foxtron's;
the licence gives no rights to them.
