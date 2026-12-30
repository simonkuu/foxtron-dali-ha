"""Foxtron DALI: lights, relays, buttons and sensors on Foxtron DALI2net/DALI232 buses.

Talks to the converter through the foxdali gateway add-on (or directly, if nothing else
uses the converter). Design notes: foxtron-dali-lib, docs/design.md.
"""
from __future__ import annotations

import copy
import voluptuous as vol
import yaml

from dali.command import Command
from dali.frame import ForwardFrame
from dali.gear import general as gear

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CONF_FORWARDING, CONF_FORWARDING_ENABLED, CONF_SCENES, CONF_TOUCH_BINDINGS, DOMAIN
from foxdali import LinkDown, NoReply, commission, dali4sw, dalitouch, motion
from foxdali.banks import BankWriteError
from foxdali.forwarding import RuleSet
from foxdali.gearconfig import GearConfigError
from .hub import FoxtronHub, parse_target
from .llm_api import async_register_llm_api

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.COVER, Platform.EVENT, Platform.LIGHT,
             Platform.NUMBER, Platform.SCENE, Platform.SELECT, Platform.SENSOR, Platform.SWITCH]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type FoxtronConfigEntry = ConfigEntry[FoxtronHub]

ATTR_BUS = "bus"
ATTR_TARGET = "target"
ATTR_SCENE = "scene"
ATTR_FRAME = "frame"
ATTR_BITS = "bits"
ATTR_ENTRY = "config_entry_id"
ATTR_COMMAND = "command"
ATTR_LEVEL = "level"
ATTR_RULES = "rules"
ATTR_DEVICE = "device"
ATTR_PANEL = "panel"
ATTR_CONFIG = "config"
ATTR_APPLY = "apply"
ATTR_SAVE = "save"

LIVE_OPTION_KEYS = {CONF_FORWARDING, CONF_FORWARDING_ENABLED, CONF_TOUCH_BINDINGS}

# gear_command names -> python-dali command classes (plain standard commands only)
GEAR_COMMANDS = {
    "off": gear.Off,
    "up": gear.Up,
    "down": gear.Down,
    "step_up": gear.StepUp,
    "step_down": gear.StepDown,
    "recall_max_level": gear.RecallMaxLevel,
    "recall_min_level": gear.RecallMinLevel,
    "step_down_and_off": gear.StepDownAndOff,
    "on_and_step_up": gear.OnAndStepUp,
    "go_to_last_active_level": gear.GoToLastActiveLevel,
}

_BASE = {vol.Optional(ATTR_ENTRY): cv.string}
RECALL_SCENE_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Required(ATTR_TARGET): cv.string,
    vol.Required(ATTR_SCENE): vol.All(vol.Coerce(int), vol.Range(0, 15)),
})
SEND_COMMAND_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Required(ATTR_FRAME): vol.Any(cv.positive_int, cv.string),
    vol.Optional(ATTR_BITS, default=16): vol.All(vol.Coerce(int), vol.In([16, 24])),
})
GEAR_COMMAND_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Required(ATTR_TARGET): cv.string,
    vol.Required(ATTR_COMMAND): vol.In([*GEAR_COMMANDS, "dapc"]),
    vol.Optional(ATTR_LEVEL): vol.All(vol.Coerce(int), vol.Range(0, 255)),
})
RESCAN_SCHEMA = vol.Schema(_BASE)
READ_INPUTS_SCHEMA = vol.Schema({
    **_BASE,
    vol.Optional(ATTR_BUS): cv.string,
    vol.Optional(ATTR_DEVICE): vol.All(vol.Coerce(int), vol.Range(0, 63)),
})
IMPORT_RULES_SCHEMA = vol.Schema({**_BASE, vol.Required(ATTR_RULES): cv.string})
CHANGE_ADDRESS_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Optional("kind", default=commission.GEAR): vol.In([commission.GEAR, commission.DEVICE]),
    vol.Required("from"): vol.All(vol.Coerce(int), vol.Range(0, 63)),
    vol.Required("to"): vol.All(vol.Coerce(int), vol.Range(0, 63)),
})
EXPORT_CONFIG_SCHEMA = vol.Schema({**_BASE, vol.Optional(ATTR_BUS): cv.string})
TOUCH_FIND_SCHEMA = vol.Schema({
    **_BASE,
    vol.Optional(ATTR_BUS): cv.string,
    vol.Optional("max_panel", default=15): vol.All(vol.Coerce(int), vol.Range(0, 15)),
})
TOUCH_READ_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Optional(ATTR_PANEL, default=0): vol.All(vol.Coerce(int), vol.Range(0, 15)),
    vol.Optional(ATTR_SAVE, default=False): cv.boolean,
})
TOUCH_WRITE_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Optional(ATTR_PANEL, default=0): vol.All(vol.Coerce(int), vol.Range(0, 15)),
    vol.Required(ATTR_CONFIG): vol.Any(dict, cv.string),
    vol.Optional(ATTR_APPLY, default=False): cv.boolean,
})
COMMISSION_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Optional("kind", default=commission.GEAR): vol.In([commission.GEAR, commission.DEVICE]),
})
SET_GROUP_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Required("group"): vol.All(vol.Coerce(int), vol.Range(0, 15)),
    vol.Required("members"): [vol.All(vol.Coerce(int), vol.Range(0, 63))],
})
STORE_SCENE_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Required(ATTR_SCENE): vol.All(vol.Coerce(int), vol.Range(0, 15)),
    vol.Required("lights"): [vol.All(vol.Coerce(int), vol.Range(0, 63))],
    vol.Optional("action", default="store"): vol.In(["store", "remove"]),
    vol.Optional("name"): cv.string,
})
SET_BUTTON_PRESET_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Required(ATTR_DEVICE): vol.All(vol.Coerce(int), vol.Range(0, 63)),
    vol.Required("instance"): vol.All(vol.Coerce(int), vol.Range(0, 3)),
    vol.Required("preset"): vol.In(list(dali4sw.PRESETS)),
    vol.Optional(ATTR_TARGET): cv.string,
    vol.Optional(ATTR_SCENE): vol.All(vol.Coerce(int), vol.Range(0, 15)),
    vol.Optional("report_events", default=True): cv.boolean,
    vol.Optional("confirm_overwrite", default=False): cv.boolean,
})
SET_MOTION_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Required(ATTR_DEVICE): vol.All(vol.Coerce(int), vol.Range(0, 63)),
    vol.Optional("instance", default=0): vol.All(vol.Coerce(int), vol.Range(0, 31)),
    vol.Optional("mode"): vol.In(["disabled", "enabled", "only_off"]),
    vol.Optional("luminaire_group"): vol.Any("none", vol.Match(r"^[Gg](1[0-5]|[0-9])$")),
    vol.Optional("presence_level"): vol.All(vol.Coerce(int), vol.Range(0, 254)),
    vol.Optional("absence_level"): vol.All(vol.Coerce(int), vol.Range(0, 254)),
    vol.Optional("presence_time"): vol.All(vol.Coerce(int), vol.Range(5, 3600)),
    vol.Optional("absence_mode"): vol.In(["timed", "absence_off", "never_off"]),
    vol.Optional("absence_time"): vol.All(vol.Coerce(int), vol.Range(5, 3600)),
    vol.Optional("dead_time"): vol.All(vol.Coerce(int), vol.Range(0, 64800)),
    vol.Optional("dead_time_infinite"): cv.boolean,
    vol.Optional("sensitivity"): vol.All(vol.Coerce(int), vol.Range(0, 100)),
    vol.Optional("led"): vol.In(["auto", "off", "on"]),
    vol.Optional("report_events"): cv.boolean,
})
ADD_TOUCH_ENTITY_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required(ATTR_BUS): cv.string,
    vol.Optional(ATTR_PANEL, default=0): vol.All(vol.Coerce(int), vol.Range(0, 15)),
    vol.Optional("screen", default=0): vol.All(vol.Coerce(int), vol.Range(0, 3)),
    vol.Required("entity_id"): cv.entity_id,
    vol.Optional("kind", default="auto"): vol.In(["auto", "toggle", "slider", "button"]),
    vol.Optional("name"): cv.string,
    vol.Optional("address"): vol.All(vol.Coerce(int), vol.Range(0, 63)),
    vol.Optional("icon", default=255): vol.All(vol.Coerce(int), vol.Range(0, 255)),
    vol.Optional("min_value"): vol.Coerce(float),
    vol.Optional("max_value"): vol.Coerce(float),
    vol.Optional(ATTR_APPLY, default=False): cv.boolean,
})
REMOVE_TOUCH_BINDING_SCHEMA = vol.Schema({
    **_BASE,
    vol.Required("binding_id"): cv.string,
    vol.Optional("remove_from_panel", default=False): cv.boolean,
})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    def hub_for(call: ServiceCall) -> FoxtronHub:
        entries = [e for e in hass.config_entries.async_entries(DOMAIN)
                   if e.state is ConfigEntryState.LOADED
                   and call.data.get(ATTR_ENTRY) in (None, e.entry_id)]
        if not entries:
            raise ServiceValidationError("No loaded Foxtron DALI entry")
        return entries[0].runtime_data

    def bus_for(hub: FoxtronHub, call: ServiceCall):
        name = call.data[ATTR_BUS]
        if name not in hub.buses:
            raise ServiceValidationError(f"Unknown bus {name!r}; known: {', '.join(hub.buses)}")
        return hub.buses[name]

    async def send(bus, cmd):
        try:
            return await bus.send(cmd)
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err

    def target_for(call: ServiceCall):
        try:
            return parse_target(call.data[ATTR_TARGET])
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def recall_scene(call: ServiceCall) -> None:
        hub = hub_for(call)
        await send(bus_for(hub, call), gear.GoToScene(target_for(call), call.data[ATTR_SCENE]))

    async def gear_command(call: ServiceCall) -> None:
        hub = hub_for(call)
        name = call.data[ATTR_COMMAND]
        if name == "dapc":
            if ATTR_LEVEL not in call.data:
                raise ServiceValidationError("dapc needs a level (0-254, 255 = no change)")
            cmd = gear.DAPC(target_for(call), call.data[ATTR_LEVEL])
        else:
            cmd = GEAR_COMMANDS[name](target_for(call))
        await send(bus_for(hub, call), cmd)

    async def export_rules(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        return {"enabled": hub.forwarder.enabled,
                "yaml": yaml.safe_dump(hub.forwarder.rules.to_dict(), sort_keys=False, allow_unicode=True)}

    async def import_rules(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        rules = parse_rules(call.data[ATTR_RULES])
        hass.config_entries.async_update_entry(
            hub.entry, options={**hub.entry.options, CONF_FORWARDING: rules.to_dict()})
        return {"rules": len(rules.rules)}

    async def send_command(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        raw = call.data[ATTR_FRAME]
        try:
            value = raw if isinstance(raw, int) else int(str(raw), 0)
            cmd = Command.from_frame(ForwardFrame(call.data[ATTR_BITS], value))
        except (ValueError, TypeError) as err:
            raise ServiceValidationError(f"Bad frame {raw!r}: {err}") from err
        response = await send(bus_for(hub, call), cmd)
        answer = None if response is None or response.raw_value is None else response.raw_value.as_integer
        return {"command": str(cmd), "answer": answer}

    async def read_inputs(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        if ATTR_BUS in call.data:
            bus_for(hub, call)
        try:
            return await hub.async_read_inputs(call.data.get(ATTR_BUS), call.data.get(ATTR_DEVICE))
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err

    async def rescan(call: ServiceCall) -> None:
        hub = hub_for(call)
        try:
            await hub.async_rescan()
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        hass.config_entries.async_schedule_reload(hub.entry.entry_id)

    async def change_address(call: ServiceCall) -> None:
        hub = hub_for(call)
        bus_for(hub, call)
        try:
            await hub.async_move_address(call.data[ATTR_BUS], call.data["kind"], call.data["from"], call.data["to"])
        except commission.AddressError as err:
            raise ServiceValidationError(str(err)) from err
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        hass.config_entries.async_schedule_reload(hub.entry.entry_id)

    async def export_config(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        if ATTR_BUS in call.data:
            bus_for(hub, call)
        try:
            return {"files": await hub.async_export_config(call.data.get(ATTR_BUS))}
        except (LinkDown, NoReply, OSError) as err:
            raise HomeAssistantError(str(err)) from err

    async def touch_find(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        if ATTR_BUS in call.data:
            bus_for(hub, call)
        try:
            panels = await hub.async_find_touch_panels(call.data.get(ATTR_BUS), call.data["max_panel"])
            return {"panels": panels}
        except (dalitouch.TouchError, LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err

    async def touch_read(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        bus_for(hub, call)
        try:
            cfg, path = await hub.async_read_touch(call.data[ATTR_BUS], call.data[ATTR_PANEL],
                                                   save=call.data[ATTR_SAVE])
        except (dalitouch.TouchError, LinkDown, NoReply, OSError) as err:
            raise HomeAssistantError(str(err)) from err
        out: dict = {"bus": call.data[ATTR_BUS], "panel": call.data[ATTR_PANEL], "config": cfg.to_dict()}
        if path:
            out["file"] = path
        return out

    async def touch_write(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        bus_for(hub, call)
        raw = call.data[ATTR_CONFIG]
        try:
            data = yaml.safe_load(raw) if isinstance(raw, str) else raw
            if not isinstance(data, dict):
                raise ValueError("config must be a JSON/YAML object from touch_read")
            wanted = dalitouch.TouchConfig.from_dict(data)
            wanted.blocks()
        except (yaml.YAMLError, KeyError, TypeError, ValueError) as err:
            raise ServiceValidationError(f"Invalid DALItouch config: {err}") from err
        try:
            return await hub.async_write_touch(call.data[ATTR_BUS], call.data[ATTR_PANEL], wanted,
                                               apply=call.data[ATTR_APPLY])
        except (dalitouch.TouchError, ValueError, LinkDown, NoReply, OSError) as err:
            raise HomeAssistantError(str(err)) from err

    async def svc_commission(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        bus = call.data[ATTR_BUS]
        bus_for(hub, call)
        kind = call.data["kind"]
        try:
            found = await hub.async_commission(bus, kind)
        except (commission.AddressError, LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        if any(f.address is not None for f in found):
            hass.config_entries.async_schedule_reload(hub.entry.entry_id)
        tag = "A" if kind == commission.GEAR else "cA"
        return {
            "bus": bus,
            "kind": kind,
            "found": [f"{tag}{f.address}" for f in found if f.address is not None and f.verified],
            "unverified": [f"{tag}{f.address}" for f in found if f.address is not None and not f.verified],
            "no_free_address": sum(f.address is None for f in found),
        }

    async def svc_set_group(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        bus = call.data[ATTR_BUS]
        bus_for(hub, call)
        group = call.data["group"]
        members = set(call.data["members"])
        known = {g.address for g in hub.scans[bus].gear}
        if unknown := sorted(members - known):
            raise ServiceValidationError(f"Unknown gear addresses on {bus}: {unknown}")
        try:
            changed = await hub.async_set_group_members(bus, group, members)
        except (GearConfigError, LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        if changed:
            hass.config_entries.async_schedule_reload(hub.entry.entry_id)
        return {"bus": bus, "group": group, "members": sorted(members), "changed": changed}

    async def svc_store_scene(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        bus = call.data[ATTR_BUS]
        bus_for(hub, call)
        scene = call.data[ATTR_SCENE]
        lights = list(call.data["lights"])
        action = call.data["action"]
        known = {g.address for g in hub.scans[bus].gear}
        if unknown := [a for a in lights if a not in known]:
            raise ServiceValidationError(f"Unknown gear addresses on {bus}: {unknown}")
        try:
            if action == "store":
                await hub.async_store_scene(bus, scene, lights)
            else:
                await hub.async_remove_from_scene(bus, scene, lights)
        except (GearConfigError, LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        name = call.data.get("name")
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

    async def svc_set_button_preset(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        bus = call.data[ATTR_BUS]
        bus_for(hub, call)
        device, instance = call.data[ATTR_DEVICE], call.data["instance"]
        preset = call.data["preset"]
        target = call.data.get(ATTR_TARGET)
        scene = call.data.get(ATTR_SCENE)
        if preset != "none" and not target:
            raise ServiceValidationError(f"Preset {preset!r} requires a target (A0-A63, G0-G15 or broadcast)")
        if preset == "scene" and scene is None:
            raise ServiceValidationError("Preset 'scene' requires a scene number (0-15)")
        try:
            info = await hub.async_read_input_live(bus, device, instance)
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        if not info.get("config"):
            raise ServiceValidationError(f"{bus} cA{device} IN{instance} has no Foxtron DALI4sw memory bank")
        cur_cfg = dali4sw.InputConfig.from_dict(info["config"])
        if dali4sw.detect_preset(cur_cfg) is None and not call.data["confirm_overwrite"]:
            raise ServiceValidationError(
                f"{bus} cA{device} IN{instance} holds a custom configuration ({cur_cfg.describe()}); "
                "pass confirm_overwrite=true after asking the user to overwrite it"
            )
        try:
            back = await hub.async_write_input_preset(
                bus, device, instance, preset, target, scene, report_events=call.data["report_events"])
        except (dali4sw.Dali4swError, BankWriteError, ValueError, LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        return {
            "bus": bus, "device": device, "instance": instance, "preset": preset,
            "target": target, "scene": scene, "report_events": call.data["report_events"],
            "commands": back.describe(),
        }

    async def svc_set_motion(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        bus = call.data[ATTR_BUS]
        bus_for(hub, call)
        device, instance = call.data[ATTR_DEVICE], call.data["instance"]
        try:
            current = await motion.read_motion(hub.buses[bus], device, instance)
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        if current is None:
            raise ServiceValidationError(f"{bus} cA{device} IN{instance} has no Foxtron occupancy bank")
        if "mode" in call.data:
            m = call.data["mode"]
            current.motion_control = m != "disabled"
            current.mode = {"disabled": motion.MODE_DISABLE, "enabled": motion.MODE_ENABLE,
                            "only_off": motion.MODE_ENABLE_ONLY_OFF}[m]
        if "luminaire_group" in call.data:
            g = call.data["luminaire_group"]
            current.luminaire_group = None if g == "none" else int(str(g)[1:])
        if "presence_level" in call.data:
            current.presence_level = call.data["presence_level"]
        if "absence_level" in call.data:
            current.absence_level = call.data["absence_level"]
        if "presence_time" in call.data:
            current.presence_time = motion.presence_code(call.data["presence_time"])
        if "absence_mode" in call.data:
            am = call.data["absence_mode"]
            if am == "absence_off":
                current.absence_time = motion.ABSENCE_OFF
            elif am == "never_off":
                current.absence_time = motion.ABSENCE_NEVER_OFF
            elif "absence_time" in call.data:
                current.absence_time = motion.presence_code(call.data["absence_time"])
        elif "absence_time" in call.data:
            current.absence_time = motion.presence_code(call.data["absence_time"])
        if call.data.get("dead_time_infinite"):
            current.dead_time = motion.DEAD_TIME_INFINITE
        elif "dead_time" in call.data:
            current.dead_time = motion.dead_time_code(call.data["dead_time"])
        if "sensitivity" in call.data:
            current.sensitivity = call.data["sensitivity"]
        if "led" in call.data:
            current.led = {"auto": motion.LED_AUTO, "off": motion.LED_OFF, "on": motion.LED_ON}[call.data["led"]]
        try:
            back = await hub.async_write_motion(
                bus, device, instance, current, report_events=call.data.get("report_events"))
        except (motion.MotionError, BankWriteError, ValueError, LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        return {"bus": bus, "device": device, "instance": instance, "settings": back.describe()}

    async def svc_add_touch_entity(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        bus = call.data[ATTR_BUS]
        bus_for(hub, call)
        try:
            return await hub.async_add_touch_entity(
                bus, call.data[ATTR_PANEL], call.data["screen"], call.data["entity_id"],
                kind=call.data["kind"], name=call.data.get("name"), address=call.data.get("address"),
                icon=call.data["icon"], min_value=call.data.get("min_value"),
                max_value=call.data.get("max_value"), apply=call.data[ATTR_APPLY],
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except (dalitouch.TouchError, LinkDown, NoReply, OSError) as err:
            raise HomeAssistantError(str(err)) from err

    async def svc_remove_touch_binding(call: ServiceCall) -> ServiceResponse:
        hub = hub_for(call)
        try:
            return await hub.async_remove_touch_binding(
                call.data["binding_id"], remove_from_panel=call.data["remove_from_panel"])
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except (dalitouch.TouchError, LinkDown, NoReply, OSError) as err:
            raise HomeAssistantError(str(err)) from err

    hass.services.async_register(DOMAIN, "recall_scene", recall_scene, RECALL_SCENE_SCHEMA)
    hass.services.async_register(DOMAIN, "change_address", change_address, CHANGE_ADDRESS_SCHEMA)
    hass.services.async_register(DOMAIN, "commission", svc_commission, COMMISSION_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "set_group", svc_set_group, SET_GROUP_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "store_scene", svc_store_scene, STORE_SCENE_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "set_button_preset", svc_set_button_preset, SET_BUTTON_PRESET_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "set_motion", svc_set_motion, SET_MOTION_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "add_touch_entity", svc_add_touch_entity, ADD_TOUCH_ENTITY_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "remove_touch_binding", svc_remove_touch_binding, REMOVE_TOUCH_BINDING_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "export_config", export_config, EXPORT_CONFIG_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "touch_find", touch_find, TOUCH_FIND_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "touch_read", touch_read, TOUCH_READ_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "touch_write", touch_write, TOUCH_WRITE_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "send_command", send_command, SEND_COMMAND_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "rescan", rescan, RESCAN_SCHEMA)
    hass.services.async_register(DOMAIN, "read_inputs", read_inputs, READ_INPUTS_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "gear_command", gear_command, GEAR_COMMAND_SCHEMA)
    hass.services.async_register(DOMAIN, "export_rules", export_rules, RESCAN_SCHEMA,
                                 supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "import_rules", import_rules, IMPORT_RULES_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    return True


def parse_rules(text: str) -> RuleSet:
    """Forwarding rules YAML (the export format) -> RuleSet; raises ServiceValidationError."""
    try:
        data = yaml.safe_load(text) or {}
        if isinstance(data, list):
            data = {"rules": data}
        return RuleSet.from_dict(data)
    except (yaml.YAMLError, ValueError, TypeError) as err:
        raise ServiceValidationError(f"Invalid forwarding rules: {err}") from err


async def async_setup_entry(hass: HomeAssistant, entry: FoxtronConfigEntry) -> bool:
    hub = FoxtronHub(hass, entry)
    await hub.async_start()
    entry.runtime_data = hub
    hub.loaded_options = dict(entry.options)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    hub.link_devices()
    if hub.relay_addresses():
        entry.async_create_background_task(hass, hub.async_load_relays(), "foxtron_dali relays")
    if hub.motion_instances():
        entry.async_create_background_task(hass, hub.async_load_motion(), "foxtron_dali motion")
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    domain_data = hass.data.setdefault(DOMAIN, {})
    if "llm_unsub" not in domain_data:
        domain_data["llm_unsub"] = async_register_llm_api(hass)
    return True


async def _async_reload(hass: HomeAssistant, entry: FoxtronConfigEntry) -> None:
    """Forwarding and DALItouch binding changes apply live; anything else reloads the entry."""
    hub = entry.runtime_data
    old = {k: v for k, v in hub.loaded_options.items() if k not in LIVE_OPTION_KEYS}
    new = {k: v for k, v in entry.options.items() if k not in LIVE_OPTION_KEYS}
    if old != new:
        await hass.config_entries.async_reload(entry.entry_id)
        return
    hub.loaded_options = dict(entry.options)
    hub.apply_forwarding()
    hub.apply_touch_bindings()
    for cb in list(hub.forwarding_listeners):
        cb()


async def async_unload_entry(hass: HomeAssistant, entry: FoxtronConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await entry.runtime_data.async_stop()
        other_loaded = [
            e for e in hass.config_entries.async_entries(DOMAIN)
            if e.entry_id != entry.entry_id and e.state is ConfigEntryState.LOADED
        ]
        if not other_loaded and (unsub := hass.data.get(DOMAIN, {}).pop("llm_unsub", None)):
            unsub()
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: FoxtronConfigEntry) -> None:
    await FoxtronHub(hass, entry).async_remove_store()
