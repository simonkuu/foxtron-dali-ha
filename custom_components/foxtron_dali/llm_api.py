"""Built-in Home Assistant LLM API for Foxtron DALI onboarding and diagnostics.

Registered with `homeassistant.helpers.llm.async_register_api` under id `"foxtron_dali"`, so
Home Assistant Assist (OpenAI, Anthropic, Google Gemini in the web UI and Companion mobile app,
text or voice) and Home Assistant's own MCP Server can help a user commission and configure a
DALI installation step by step without SSH or external tools.

Every hardware write goes through the same `FoxtronHub` methods and safety guards (verified
firmware ranges in `foxdali.support`, read-back verification, explicit confirmation before
overwriting custom DALI4sw banks, and dry-run previews for DALItouch writes).
"""
from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field as dc_field
from typing import Any, NamedTuple, override

import probatio as pb

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, device_registry as dr, llm

from .const import CONF_SCENES, CONF_TOUCH_BINDINGS, DOMAIN, DT_RELAY
from .hub import FoxtronHub
from foxdali import LinkDown, NoReply, commission, dali4sw, dalitouch, motion
from foxdali.banks import BankWriteError
from foxdali.gearconfig import GearConfigError

LLM_API_ID = DOMAIN
LLM_API_NAME = "Foxtron DALI"

API_PROMPT = (
    "Tools to commission, name, configure and diagnose a Foxtron DALI installation directly "
    "through Home Assistant. Bus notation: bus name (e.g. b0, b1), A0-A63 = control gear "
    "(lights/relays), G0-G15 = DALI groups, cA0-cA63 = control devices (buttons/sensors), "
    "IN0-IN3 = push-button inputs, DT0-DT15 = DALItouch panels.\n"
    "Onboarding workflow and safety rules:\n"
    "1. Call dali_list_installation first to see buses, units, existing HA names/areas, groups and panels.\n"
    "2. For a naming walkthrough, call dali_identify with next_unnamed=true (blinks one unnamed light "
    "at a time, never relays), wait for the user to tell you what blinked, then call dali_name_device.\n"
    "3. Before writing a DALI4sw push-button preset, read it with dali_read_button. If it is 'custom', "
    "describe its current commands to the user and ask for explicit confirmation before calling "
    "dali_set_button_preset with confirm_overwrite=true.\n"
    "4. For DALItouch panel changes (dali_add_touch_entity), ALWAYS call with apply=false first to "
    "preview the free virtual address, label and diff, show it to the user, and call with apply=true "
    "only after the user confirms.\n"
    "5. Searching for control devices (dali_commission kind='device') sends 24-bit frames, which some "
    "dimmer firmware misreads; warn the user first and use it only when new control devices were wired."
)

_READ_ONLY = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)
_BUS_PROBE = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=True, open_world=True)
_HA_WRITE = llm.ToolAnnotations(read_only=False, destructive=False, idempotent=True, open_world=False)
_BUS_WRITE = llm.ToolAnnotations(read_only=False, destructive=True, idempotent=False, open_world=True)

type _Handler = Callable[[HomeAssistant, FoxtronHub, dict[str, Any]], Awaitable[dict[str, Any]]]


class _ToolSpec(NamedTuple):
    name: str
    title: str
    description: str
    parameters: pb.Schema
    handler: _Handler
    annotations: llm.ToolAnnotations


def _get_hub(hass: HomeAssistant, entry_id: str | None = None) -> FoxtronHub:
    entries = [
        e for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED and entry_id in (None, e.entry_id)
    ]
    if not entries:
        raise HomeAssistantError("No loaded Foxtron DALI integration entry found")
    return entries[0].runtime_data


def _require_bus(hub: FoxtronHub, bus: str | None) -> str:
    if bus is None:
        if len(hub.buses) == 1:
            return next(iter(hub.buses))
        raise HomeAssistantError(f"Specify bus; available: {', '.join(hub.buses)}")
    if bus not in hub.buses:
        raise HomeAssistantError(f"Unknown bus {bus!r}; available: {', '.join(hub.buses)}")
    return bus


def _device_meta(hass: HomeAssistant, hub: FoxtronHub, ident_suffix: str) -> tuple[str | None, str | None, bool]:
    """Return (display_name, area_name, is_unnamed) for a DALI device in HA's registry."""
    dev_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)
    dev = dev_reg.async_get_device_by_identifier((DOMAIN, f"{hub.uid}_{ident_suffix}"), hub.entry.entry_id)
    if dev is None:
        return None, None, True
    name = dev.name_by_user or dev.name
    area = area_reg.async_get_area(dev.area_id).name if dev.area_id and area_reg.async_get_area(dev.area_id) else None
    is_unnamed = dev.name_by_user is None
    return name, area, is_unnamed


# --- tool handlers -----------------------------------------------------------------------------


async def _list_installation(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus_filter = args.get("bus")
    if bus_filter is not None:
        _require_bus(hub, bus_filter)
    buses_out: dict[str, Any] = {}
    for bus_name, scan in hub.scans.items():
        if bus_filter not in (None, bus_name):
            continue
        gear_list = []
        for g in scan.gear:
            name, area, unnamed = _device_meta(hass, hub, f"{bus_name}_A{g.address}")
            gear_list.append({
                "address": g.address,
                "label": f"A{g.address}",
                "kind": "relay" if DT_RELAY in g.device_types else "light",
                "unit": g.unit,
                "name": name,
                "area": area,
                "unnamed": unnamed,
                "groups": g.groups,
                "scenes": sorted(g.scenes),
                "colour": g.is_colour,
            })
        dev_list = []
        for d in scan.devices:
            name, area, unnamed = _device_meta(hass, hub, f"{bus_name}_cA{d.address}")
            dev_list.append({
                "address": d.address,
                "label": f"cA{d.address}",
                "unit": d.unit,
                "name": name,
                "area": area,
                "unnamed": unnamed,
                "instance_types": d.instance_types,
                "enabled_instances": d.enabled_instances,
            })
        panels = []
        for p, cfg in sorted(hub.touch_panels.get(bus_name, {}).items()):
            name, area, _ = _device_meta(hass, hub, f"{bus_name}_DT{p}")
            panels.append({
                "panel": p, "name": name, "area": area, "config_name": cfg.get("name"),
                "program_version": cfg.get("program_version"),
                "screens": len(cfg.get("screens", [])),
                "controls": sum(len(s.get("controls", [])) for s in cfg.get("screens", [])),
            })
        buses_out[bus_name] = {
            "connected": hub.buses[bus_name].connected,
            "gear": gear_list,
            "devices": dev_list,
            "touch_panels": panels,
            "named_scenes": hub.entry.options.get(CONF_SCENES, {}).get(bus_name, {}),
        }
    return {
        "buses": buses_out,
        "touch_bindings": list(hub.entry.options.get(CONF_TOUCH_BINDINGS, [])),
    }


async def _identify(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    kind = args.get("kind", commission.GEAR)
    address = args.get("address")
    if args.get("next_unnamed"):
        kind = commission.GEAR
        for g in hub.scans[bus].gear:
            if DT_RELAY in g.device_types:
                continue
            _, _, unnamed = _device_meta(hass, hub, f"{bus}_A{g.address}")
            if unnamed:
                address = g.address
                break
        if address is None:
            return {"bus": bus, "status": "all_lights_named"}
    if address is None:
        raise HomeAssistantError("Provide address (0-63) or next_unnamed=true")
    await hub.async_identify_unit(bus, kind, int(address))
    tag = "A" if kind == commission.GEAR else "cA"
    name, area, unnamed = _device_meta(hass, hub, f"{bus}_{tag}{address}")
    return {"bus": bus, "kind": kind, "address": address, "label": f"{tag}{address}",
            "name": name, "area": area, "unnamed": unnamed, "identified": True}


async def _name_device(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    kind = args.get("kind", commission.GEAR)
    address = int(args["address"])
    tag = {"gear": "A", "device": "cA", "touch": "DT"}[kind]
    dev_reg = dr.async_get(hass)
    dev = dev_reg.async_get_device_by_identifier((DOMAIN, f"{hub.uid}_{bus}_{tag}{address}"), hub.entry.entry_id)
    if dev is None:
        raise HomeAssistantError(f"No HA device found for {bus} {tag}{address}")
    updates: dict[str, Any] = {}
    if (new_name := args.get("name")) is not None:
        updates["name_by_user"] = new_name.strip() or None
    area_name: str | None = None
    if (wanted_area := args.get("area")) is not None:
        area_reg = ar.async_get(hass)
        if not wanted_area.strip():
            updates["area_id"] = None
        else:
            found = area_reg.async_get_area(wanted_area) or area_reg.async_get_area_by_name(wanted_area)
            if found is None:
                if args.get("create_area", True):
                    found = area_reg.async_create(wanted_area.strip())
                else:
                    raise HomeAssistantError(f"Unknown area {wanted_area!r}")
            updates["area_id"] = found.id
            area_name = found.name
    if updates:
        dev = dev_reg.async_update_device(dev.id, **updates)
    return {"bus": bus, "label": f"{tag}{address}", "name": dev.name_by_user or dev.name, "area": area_name}


async def _commission(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    kind = args.get("kind", commission.GEAR)
    found = await hub.async_commission(bus, kind)
    if any(f.address is not None for f in found):
        hass.config_entries.async_schedule_reload(hub.entry.entry_id)
    tag = "A" if kind == commission.GEAR else "cA"
    return {
        "bus": bus, "kind": kind,
        "found": [f"{tag}{f.address}" for f in found if f.address is not None and f.verified],
        "unverified": [f"{tag}{f.address}" for f in found if f.address is not None and not f.verified],
        "no_free_address": sum(f.address is None for f in found),
    }


async def _set_group(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    group = int(args["group"])
    members = {int(a) for a in args["members"]}
    known = {g.address for g in hub.scans[bus].gear}
    if unknown := sorted(members - known):
        raise HomeAssistantError(f"Unknown gear addresses on {bus}: {unknown}")
    changed = await hub.async_set_group_members(bus, group, members)
    if changed:
        hass.config_entries.async_schedule_reload(hub.entry.entry_id)
    return {"bus": bus, "group": group, "members": sorted(members), "changed": changed}


async def _store_scene(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    scene = int(args["scene"])
    lights = [int(a) for a in args["lights"]]
    action = args.get("action", "store")
    known = {g.address for g in hub.scans[bus].gear}
    if unknown := [a for a in lights if a not in known]:
        raise HomeAssistantError(f"Unknown gear addresses on {bus}: {unknown}")
    if action == "store":
        await hub.async_store_scene(bus, scene, lights)
    else:
        await hub.async_remove_from_scene(bus, scene, lights)
    name = args.get("name")
    if name is not None:
        scenes = copy.deepcopy(hub.entry.options.get(CONF_SCENES, {}))
        bus_scenes = scenes.setdefault(bus, {})
        if stripped := name.strip():
            bus_scenes[str(scene)] = stripped
        else:
            bus_scenes.pop(str(scene), None)
        hass.config_entries.async_update_entry(hub.entry, options={**hub.entry.options, CONF_SCENES: scenes})
    else:
        hass.config_entries.async_schedule_reload(hub.entry.entry_id)
    return {"bus": bus, "scene": scene, "action": action, "lights": lights, "name": name}


async def _read_button(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    device = int(args["device"])
    instances = [int(args["instance"])] if "instance" in args else [
        i for _, a, i in hub.button_instances(bus, device) if a == device
    ]
    if not instances:
        raise HomeAssistantError(f"No push-button instances found on {bus} cA{device}")
    out: dict[str, Any] = {}
    for inst in instances:
        info = await hub.async_read_input_live(bus, device, inst)
        raw_cfg = info.get("config")
        if raw_cfg is None:
            out[f"IN{inst}"] = {"dali4sw": False, "filter": info.get("filter"), "scheme": info.get("scheme")}
        else:
            cfg = dali4sw.InputConfig.from_dict(raw_cfg)
            preset = dali4sw.detect_preset(cfg)
            out[f"IN{inst}"] = {
                "dali4sw": True,
                "preset": preset.name if preset else "custom",
                "target": preset.target if preset else None,
                "scene": preset.scene if preset else None,
                "commands": cfg.describe(),
                "lighting_based": cfg.lighting_based,
                "reports": dali4sw.reported_events(info.get("filter") or 0),
                "scheme": info.get("scheme"),
            }
    return {"bus": bus, "device": device, "inputs": out}


async def _set_button_preset(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    device, instance = int(args["device"]), int(args["instance"])
    preset = args["preset"]
    target = args.get("target")
    scene = args.get("scene")
    report_events = bool(args.get("report_events", True))
    if preset != "none" and not target:
        raise HomeAssistantError(f"Preset {preset!r} requires target (A0-A63, G0-G15 or broadcast)")
    if preset == "scene" and scene is None:
        raise HomeAssistantError("Preset 'scene' requires scene (0-15)")
    info = await hub.async_read_input_live(bus, device, instance)
    if not info.get("config"):
        raise HomeAssistantError(f"{bus} cA{device} IN{instance} has no Foxtron DALI4sw memory bank")
    cur = dali4sw.InputConfig.from_dict(info["config"])
    if dali4sw.detect_preset(cur) is None and not args.get("confirm_overwrite", False):
        return {
            "written": False,
            "requires_confirmation": True,
            "reason": "custom_configuration",
            "current_commands": cur.describe(),
            "current_lighting_based": cur.lighting_based,
            "message": "This input has a custom configuration. Ask the user to confirm before calling again with confirm_overwrite=true.",
        }
    back = await hub.async_write_input_preset(bus, device, instance, preset, target, scene, report_events=report_events)
    return {
        "written": True, "bus": bus, "device": device, "instance": instance,
        "preset": preset, "target": target, "scene": scene, "report_events": report_events,
        "commands": back.describe(),
    }


async def _get_motion(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    device = int(args["device"])
    instance = int(args.get("instance", 0))
    settings = await motion.read_motion(hub.buses[bus], device, instance)
    if settings is None:
        raise HomeAssistantError(f"{bus} cA{device} IN{instance} has no Foxtron occupancy bank")
    ev_filter = await dali4sw.query_event_filter(hub.buses[bus], device, instance)
    return {"bus": bus, "device": device, "instance": instance, "event_filter": ev_filter,
            "settings": settings.describe()}


async def _set_motion(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    device, instance = int(args["device"]), int(args.get("instance", 0))
    current = await motion.read_motion(hub.buses[bus], device, instance)
    if current is None:
        raise HomeAssistantError(f"{bus} cA{device} IN{instance} has no Foxtron occupancy bank")
    if "mode" in args:
        m = args["mode"]
        current.motion_control = m != "disabled"
        current.mode = {"disabled": motion.MODE_DISABLE, "enabled": motion.MODE_ENABLE,
                        "only_off": motion.MODE_ENABLE_ONLY_OFF}[m]
    if "luminaire_group" in args:
        g = args["luminaire_group"]
        current.luminaire_group = None if g == "none" else int(str(g)[1:])
    if "presence_level" in args:
        current.presence_level = int(args["presence_level"])
    if "absence_level" in args:
        current.absence_level = int(args["absence_level"])
    if "presence_time" in args:
        current.presence_time = motion.presence_code(int(args["presence_time"]))
    if "absence_mode" in args:
        am = args["absence_mode"]
        if am == "absence_off":
            current.absence_time = motion.ABSENCE_OFF
        elif am == "never_off":
            current.absence_time = motion.ABSENCE_NEVER_OFF
        elif "absence_time" in args:
            current.absence_time = motion.presence_code(int(args["absence_time"]))
    elif "absence_time" in args:
        current.absence_time = motion.presence_code(int(args["absence_time"]))
    if args.get("dead_time_infinite"):
        current.dead_time = motion.DEAD_TIME_INFINITE
    elif "dead_time" in args:
        current.dead_time = motion.dead_time_code(int(args["dead_time"]))
    if "sensitivity" in args:
        current.sensitivity = int(args["sensitivity"])
    if "led" in args:
        current.led = {"auto": motion.LED_AUTO, "off": motion.LED_OFF, "on": motion.LED_ON}[args["led"]]
    back = await hub.async_write_motion(bus, device, instance, current, report_events=args.get("report_events"))
    return {"bus": bus, "device": device, "instance": instance, "settings": back.describe()}


async def _touch_read(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    if args.get("find"):
        bus = _require_bus(hub, args["bus"]) if "bus" in args else None
        panels = await hub.async_find_touch_panels(bus, int(args.get("max_panel", 15)))
        return {"panels": panels}
    bus = _require_bus(hub, args.get("bus"))
    panel = int(args.get("panel", 0))
    cfg, _ = await hub.async_read_touch(bus, panel, reload_if_new=False)
    return {
        "bus": bus, "panel": panel, "name": cfg.name, "program_version": cfg.program_version,
        "screens": [
            {
                "index": i, "name": s.name, "columns": s.columns, "icon": s.icon,
                "controls": [
                    {"index": j, "name": c.name, "function": c.function,
                     "function_name": dalitouch.FUNCTIONS.get(c.function, "?"),
                     "target": c.target, "scene": c.scene, "value": c.value, "icon": c.icon}
                    for j, c in enumerate(s.controls)
                ],
            }
            for i, s in enumerate(cfg.screens)
        ],
    }


async def _add_touch_entity(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args.get("bus"))
    return await hub.async_add_touch_entity(
        bus, int(args.get("panel", 0)), int(args.get("screen", 0)), str(args["entity_id"]),
        kind=args.get("kind", "auto"), name=args.get("name"),
        address=int(args["address"]) if "address" in args else None,
        icon=int(args.get("icon", 255)),
        min_value=float(args["min_value"]) if "min_value" in args else None,
        max_value=float(args["max_value"]) if "max_value" in args else None,
        apply=bool(args.get("apply", False)),
    )


async def _remove_touch_binding(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    return await hub.async_remove_touch_binding(
        str(args["binding_id"]), remove_from_panel=bool(args.get("remove_from_panel", False)))


async def _export_config(hass: HomeAssistant, hub: FoxtronHub, args: dict[str, Any]) -> dict[str, Any]:
    bus = _require_bus(hub, args["bus"]) if "bus" in args else None
    files = await hub.async_export_config(bus)
    return {"files": files}


# --- tool schemas ------------------------------------------------------------------------------


def _tool_specs() -> list[_ToolSpec]:
    bus_opt = pb.Optional("bus", description="Bus name (e.g. 'b0', 'b1'); optional when only one bus exists.")
    entry_opt = pb.Optional("config_entry_id", description="Config entry ID (only needed with multiple converters).")
    return [
        _ToolSpec(
            "dali_list_installation", "List DALI installation",
            "List buses, lights, relays, control devices (buttons/sensors), their HA names/areas, groups, scenes, "
            "DALItouch panels and HA-entity panel bindings.",
            pb.Schema({bus_opt: str, entry_opt: str}),
            _list_installation, _READ_ONLY,
        ),
        _ToolSpec(
            "dali_identify", "Identify DALI unit",
            "Blink a DALI light three times (never relays) or run IDENTIFY DEVICE on a control device. "
            "Set next_unnamed=true to blink the next light that has not been named yet.",
            pb.Schema({
                bus_opt: str,
                pb.Optional("kind", description="'gear' (light) or 'device' (button/sensor).", default="gear"):
                    pb.In(["gear", "device"]),
                pb.Optional("address", description="Short address 0-63 (omit when next_unnamed=true)."):
                    pb.All(int, pb.Range(min=0, max=63)),
                pb.Optional("next_unnamed", description="Blink the next unnamed light on the bus.", default=False): bool,
                entry_opt: str,
            }),
            _identify, _BUS_PROBE,
        ),
        _ToolSpec(
            "dali_name_device", "Name DALI device and set area",
            "Set a DALI device's display name and/or Home Assistant area in the device registry.",
            pb.Schema({
                bus_opt: str,
                pb.Optional("kind", description="'gear' (A n), 'device' (cA n) or 'touch' (DT n).", default="gear"):
                    pb.In(["gear", "device", "touch"]),
                pb.Required("address", description="Short address (0-63) or DALItouch panel address (0-15)."):
                    pb.All(int, pb.Range(min=0, max=63)),
                pb.Optional("name", description="New display name (empty string resets to default)."): str,
                pb.Optional("area", description="Area name or ID (empty string clears area)."): str,
                pb.Optional("create_area", description="Create the area if it does not exist yet.", default=True): bool,
                entry_opt: str,
            }),
            _name_device, _HA_WRITE,
        ),
        _ToolSpec(
            "dali_commission", "Address new DALI devices",
            "Search a bus for unaddressed units and assign free short addresses. Never touches addressed units. "
            "Warn the user before kind='device' (24-bit frames).",
            pb.Schema({
                bus_opt: str,
                pb.Optional("kind", description="'gear' (lights/relays) or 'device' (buttons/sensors).", default="gear"):
                    pb.In(["gear", "device"]),
                entry_opt: str,
            }),
            _commission, _BUS_WRITE,
        ),
        _ToolSpec(
            "dali_set_group", "Set DALI group members",
            "Write exact membership of DALI group 0-15 into every affected light/relay on the bus.",
            pb.Schema({
                bus_opt: str,
                pb.Required("group", description="DALI group number 0-15."): pb.All(int, pb.Range(min=0, max=15)),
                pb.Required("members", description="List of gear short addresses (0-63) that belong to this group."):
                    [pb.All(int, pb.Range(min=0, max=63))],
                entry_opt: str,
            }),
            _set_group, _BUS_WRITE,
        ),
        _ToolSpec(
            "dali_store_scene", "Store or remove DALI scene",
            "Store the chosen lights' current level/colour into DALI scene 0-15, or remove them from the scene, "
            "and optionally give the scene a name in Home Assistant.",
            pb.Schema({
                bus_opt: str,
                pb.Required("scene", description="DALI scene number 0-15."): pb.All(int, pb.Range(min=0, max=15)),
                pb.Required("lights", description="List of gear short addresses (0-63)."):
                    [pb.All(int, pb.Range(min=0, max=63))],
                pb.Optional("action", description="'store' current state or 'remove' from scene.", default="store"):
                    pb.In(["store", "remove"]),
                pb.Optional("name", description="Optional scene entity name in HA."): str,
                entry_opt: str,
            }),
            _store_scene, _BUS_WRITE,
        ),
        _ToolSpec(
            "dali_read_button", "Read DALI4sw button settings",
            "Read a DALI4sw push-button input (or all inputs of a device) live from the bus to inspect its "
            "local preset or custom commands and event reporting.",
            pb.Schema({
                bus_opt: str,
                pb.Required("device", description="Control device short address 0-63 (cA n)."):
                    pb.All(int, pb.Range(min=0, max=63)),
                pb.Optional("instance", description="Input number 0-3 (IN n); omit to read all inputs on the device."):
                    pb.All(int, pb.Range(min=0, max=3)),
                entry_opt: str,
            }),
            _read_button, _BUS_PROBE,
        ),
        _ToolSpec(
            "dali_set_button_preset", "Configure DALI4sw button preset",
            "Write a local preset (fade byte 0) and event reporting to a DALI4sw input. If the input currently holds "
            "a custom configuration, returns requires_confirmation=true unless confirm_overwrite=true.",
            pb.Schema({
                bus_opt: str,
                pb.Required("device", description="Control device short address 0-63."):
                    pb.All(int, pb.Range(min=0, max=63)),
                pb.Required("instance", description="Input number 0-3."): pb.All(int, pb.Range(min=0, max=3)),
                pb.Required("preset", description="Preset: none, toggle, dim, dim_up, dim_down, on, off, scene."):
                    pb.In(list(dali4sw.PRESETS)),
                pb.Optional("target", description="Target: A0-A63, G0-G15 or broadcast (required except for 'none')."):
                    str,
                pb.Optional("scene", description="Scene 0-15 (required when preset='scene')."):
                    pb.All(int, pb.Range(min=0, max=15)),
                pb.Optional("report_events", description="Report button presses to Home Assistant.", default=True): bool,
                pb.Optional("confirm_overwrite", description="Set true only after user confirms overwriting custom config.", default=False): bool,
                entry_opt: str,
            }),
            _set_button_preset, _BUS_WRITE,
        ),
        _ToolSpec(
            "dali_get_motion", "Read DALImiw motion settings",
            "Read local DALI2+ motion-control settings of a DALImiw or DALImiwe occupancy sensor.",
            pb.Schema({
                bus_opt: str,
                pb.Required("device", description="Sensor control-device short address 0-63."):
                    pb.All(int, pb.Range(min=0, max=63)),
                pb.Optional("instance", description="Occupancy instance number (default 0).", default=0):
                    pb.All(int, pb.Range(min=0, max=31)),
                entry_opt: str,
            }),
            _get_motion, _BUS_PROBE,
        ),
        _ToolSpec(
            "dali_set_motion", "Configure DALImiw motion control",
            "Update local DALI2+ motion-control settings on a DALImiw or DALImiwe sensor. Only supplied fields change.",
            pb.Schema({
                bus_opt: str,
                pb.Required("device", description="Sensor short address 0-63."): pb.All(int, pb.Range(min=0, max=63)),
                pb.Optional("instance", description="Occupancy instance (default 0).", default=0):
                    pb.All(int, pb.Range(min=0, max=31)),
                pb.Optional("mode", description="'disabled', 'enabled', or 'only_off'."):
                    pb.In(["disabled", "enabled", "only_off"]),
                pb.Optional("luminaire_group", description="'none' or 'G0'..'G15'."): str,
                pb.Optional("presence_level", description="DALI arc level 0-254 on presence."):
                    pb.All(int, pb.Range(min=0, max=254)),
                pb.Optional("absence_level", description="DALI arc level 0-254 on absence."):
                    pb.All(int, pb.Range(min=0, max=254)),
                pb.Optional("presence_time", description="Presence duration in seconds (5-3600)."):
                    pb.All(int, pb.Range(min=5, max=3600)),
                pb.Optional("absence_mode", description="'timed', 'absence_off', or 'never_off'."):
                    pb.In(["timed", "absence_off", "never_off"]),
                pb.Optional("absence_time", description="Absence duration in seconds (5-3600) when timed."):
                    pb.All(int, pb.Range(min=5, max=3600)),
                pb.Optional("dead_time", description="Manual-off dead time in seconds (0-64800)."):
                    pb.All(int, pb.Range(min=0, max=64800)),
                pb.Optional("dead_time_infinite", description="Set manual-off dead time to infinite."): bool,
                pb.Optional("sensitivity", description="Radar sensitivity 0-100 % (DALImiw only)."):
                    pb.All(int, pb.Range(min=0, max=100)),
                pb.Optional("led", description="Indicator LED: 'auto', 'off', or 'on'."):
                    pb.In(["auto", "off", "on"]),
                pb.Optional("report_events", description="Report occupancy events to Home Assistant."): bool,
                entry_opt: str,
            }),
            _set_motion, _BUS_WRITE,
        ),
        _ToolSpec(
            "dali_touch_read", "Find or read DALItouch panel",
            "Probe a bus for DALItouch panels (find=true) or read a panel's screens and controls live.",
            pb.Schema({
                bus_opt: str,
                pb.Optional("find", description="Probe addresses 0..max_panel instead of reading one panel.", default=False): bool,
                pb.Optional("panel", description="Panel address 0-15 (default 0).", default=0):
                    pb.All(int, pb.Range(min=0, max=15)),
                pb.Optional("max_panel", description="Highest panel address to probe when find=true.", default=15):
                    pb.All(int, pb.Range(min=0, max=15)),
                entry_opt: str,
            }),
            _touch_read, _BUS_PROBE,
        ),
        _ToolSpec(
            "dali_add_touch_entity", "Add HA entity control to DALItouch",
            "Add a DALItouch button or slider backed by any Home Assistant entity on a free virtual short address "
            "with live two-way feedback. Always run with apply=false first (dry run + backup + diff), then apply=true after user confirms.",
            pb.Schema({
                bus_opt: str,
                pb.Optional("panel", description="Panel address 0-15 (default 0).", default=0):
                    pb.All(int, pb.Range(min=0, max=15)),
                pb.Optional("screen", description="Zero-based screen index 0-3 (default 0).", default=0):
                    pb.All(int, pb.Range(min=0, max=3)),
                pb.Required("entity_id", description="Home Assistant entity_id to bind (e.g. cover.living_blind)."): str,
                pb.Optional("kind", description="'auto', 'toggle', 'slider', or 'button'.", default="auto"):
                    pb.In(["auto", "toggle", "slider", "button"]),
                pb.Optional("name", description="Label on panel (max 27 UTF-8 bytes; defaults to entity friendly name)."): str,
                pb.Optional("address", description="Empty virtual DALI address 0-63 (auto-picked from A63 down if omitted)."):
                    pb.All(int, pb.Range(min=0, max=63)),
                pb.Optional("icon", description="Panel icon index 0-255 (255 = none).", default=255):
                    pb.All(int, pb.Range(min=0, max=255)),
                pb.Optional("min_value", description="Optional slider minimum value (e.g. 0.0 for volume)."): float,
                pb.Optional("max_value", description="Optional slider maximum value (e.g. 0.7 for volume cap)."): float,
                pb.Optional("apply", description="False = dry run (default); True = write panel and activate sync.", default=False): bool,
                entry_opt: str,
            }),
            _add_touch_entity, _BUS_WRITE,
        ),
        _ToolSpec(
            "dali_remove_touch_binding", "Remove DALItouch HA entity control",
            "Remove an active DALItouch <-> HA entity binding, and optionally delete the control from the panel.",
            pb.Schema({
                pb.Required("binding_id", description="Binding ID from dali_list_installation (e.g. 'b1_DT0_A63')."): str,
                pb.Optional("remove_from_panel", description="Also remove the control from the DALItouch panel.", default=False): bool,
                entry_opt: str,
            }),
            _remove_touch_binding, _BUS_WRITE,
        ),
        _ToolSpec(
            "dali_export_config", "Export DALI bus backup",
            "Save a complete JSON backup of a bus (or all buses) under /config/foxtron_dali/. Read-only; takes up to ~30 min on large buses.",
            pb.Schema({bus_opt: str, entry_opt: str}),
            _export_config, _BUS_PROBE,
        ),
    ]


class FoxtronDaliTool(llm.Tool):
    """Adapts one `_ToolSpec` into an HA `llm.Tool` returning `llm.ToolResult`."""

    integration = DOMAIN

    def __init__(self, spec: _ToolSpec) -> None:
        self._spec = spec
        self.name = spec.name
        self.title = spec.title
        self.description = spec.description
        self.parameters = spec.parameters
        self.annotations = spec.annotations

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> llm.ToolResult:
        try:
            args = self.parameters(tool_input.tool_args)
            hub = _get_hub(hass, args.get("config_entry_id"))
            data = await self._spec.handler(hass, hub, args)
        except (
            HomeAssistantError,
            ValueError,
            pb.Invalid,
            commission.AddressError,
            GearConfigError,
            dali4sw.Dali4swError,
            motion.MotionError,
            dalitouch.TouchError,
            BankWriteError,
            LinkDown,
            NoReply,
            OSError,
        ) as err:
            return llm.ToolResult(data={"error": str(err)}, error=True)
        return llm.ToolResult(data=data)


@dataclass(kw_only=True)
class FoxtronDaliLLMAPI(llm.API):
    """Home Assistant LLM API exposing Foxtron DALI onboarding and diagnostic tools."""

    _tools: list[llm.Tool] = dc_field(init=False)

    def __post_init__(self) -> None:
        self._tools = [FoxtronDaliTool(spec) for spec in _tool_specs()]

    @override
    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=self._tools,
        )


@callback
def async_register_llm_api(hass: HomeAssistant) -> CALLBACK_TYPE:
    """Register the Foxtron DALI LLM API (admin-only on HA 2026.11+) and return unregister callback."""
    kwargs: dict[str, Any] = {"hass": hass, "id": LLM_API_ID, "name": LLM_API_NAME}
    if hasattr(llm.API, "requires_admin"):
        kwargs["requires_admin"] = True
    return llm.async_register_api(hass, FoxtronDaliLLMAPI(**kwargs))
