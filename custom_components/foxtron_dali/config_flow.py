"""Config flow: a network converter (Foxtron's UDP search, or a host by hand, then the bus
ports) or a serial one (DALIusb, DALI232: pick the port), then whether to scan control devices.
A NetBurner MAC seen on the network (DHCP discovery) starts the same flow once the unit answers
Foxtron's search. The options flow also sets up the installation: new devices (short addresses),
groups and scenes (D29, D30)."""
from __future__ import annotations

import asyncio
import copy
from typing import Any

import voluptuous as vol
import yaml

from homeassistant.components import network
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_DEVICE, CONF_HOST
from homeassistant.core import callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    SerialPortSelector,
    TextSelector,
    TextSelectorConfig,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .const import (
    CONF_BLINDS,
    CONF_BUSES,
    CONF_FORWARDING,
    CONF_FORWARDING_ENABLED,
    CONF_SCAN_DEVICES,
    CONF_SCENES,
    CONF_SWEEP_PERIOD,
    CONF_TOUCH_BINDINGS,
    DALIMIW_UNIT,
    DEFAULT_BUSES,
    DEFAULT_SWEEP_PERIOD,
    DOMAIN,
    INSTANCE_BUTTON,
    INSTANCE_OCCUPANCY,
    SERIAL_BUSES,
)
from .touch_bridge import TouchBinding, default_kind_for, panel_function_for
from foxdali import ConverterInfo, LinkDown, NoReply, SerialBus, commission, dali4sw, dalitouch, motion
from foxdali.banks import BankWriteError
from foxdali.discovery import Converter, discover
from foxdali.forwarding import RuleSet
from foxdali.gearconfig import GearConfigError

CONF_B0 = "b0_port"
CONF_B1 = "b1_port"
CONF_CONVERTER = "converter"
MANUAL = "manual"


async def _reachable(host: str, port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


def _unique_id(c: Converter) -> str:
    """The MAC for NetBurner units, the serial number for newer ones, else the address (D26)."""
    return format_mac(c.mac) if c.mac else c.key


IDENTIFY_TIMEOUT = 1  # seconds for a converter typed in by hand to answer the search


async def _identify(host: str) -> str:
    """The unique ID of the converter at `host` from a search sent to it alone, or the host when
    nothing answers (the foxdali gateway add-on; UDP blocked on the way)."""
    try:
        found = await discover(IDENTIFY_TIMEOUT, broadcasts=(), hosts=[host], titles=False)
    except OSError:
        return host
    return _unique_id(found[0]) if found else host


PROBE_TIMEOUT = 2  # seconds for the converter to answer its firmware version after the port opens


async def _probe_serial(device: str) -> ConverterInfo | None:
    """Open the port as a Foxtron converter and return what it reports about itself, or None
    when the port does not open or nothing answers. Every converter has a firmware version; the
    serial number is asked first, so it is known by then unless the converter has none (DALIusb)."""
    bus = SerialBus(device, "probe", backoff=(60, 60))
    bus.start()
    try:
        await bus.wait_connected(PROBE_TIMEOUT)
        async with asyncio.timeout(PROBE_TIMEOUT):
            while bus.info.firmware is None:
                await asyncio.sleep(0.05)
        return bus.info
    except TimeoutError:
        return None
    finally:
        await bus.stop()



class FoxtronConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._found: dict[str, Converter] = {}
        self._host = ""
        self._picked = ""  # address of the converter picked from the search
        self._ports: dict[str, int] = dict(DEFAULT_BUSES)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["network", "serial"])

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """A NetBurner MAC on the network (manifest). The prefix is shared with other makers'
        products, so only a unit that answers Foxtron's search as a Foxtron converter goes on."""
        if any(e.unique_id == e.data.get(CONF_HOST) for e in self._async_current_entries()):
            # An entry keyed by its host came through the foxdali gateway (D26), maybe for this
            # very converter: offering it would invite a second, direct connection, which
            # displaces the gateway's. Such installations add converters from the menu.
            return self.async_abort(reason="gateway_in_use")
        try:
            found = await discover(IDENTIFY_TIMEOUT, broadcasts=(), hosts=[discovery_info.ip])
        except OSError:
            found = []
        c = next((c for c in found if c.is_foxtron), None)
        if c is None:
            return self.async_abort(reason="not_foxtron")
        await self.async_set_unique_id(_unique_id(c))
        self._abort_if_known(c.host)
        self._host = self._picked = c.host
        self._ports = c.bus_ports or {"b0": 23, "b1": 0}
        self.context["title_placeholders"] = {"name": f"{c.model or 'Foxtron'} {c.host}"}
        return await self.async_step_manual()

    async def async_step_serial(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A DALIusb or DALI232 on a serial port: one bus. The converter must answer. Its serial
        number is the entry's unique ID, so the entry follows it to another port; one without a
        serial number (DALIusb) has no unique ID and is known by its port alone (D26)."""
        errors: dict[str, str] = {}
        device = ""
        if user_input is not None:
            device = user_input[CONF_DEVICE].strip()
            self._async_abort_entries_match({CONF_DEVICE: device})
            info = await _probe_serial(device)
            if info is None:
                errors["base"] = "no_converter"
            else:
                if info.serial is not None:
                    await self.async_set_unique_id(f"serial_{info.serial}")
                    self._abort_if_unique_id_configured(updates={CONF_DEVICE: device})
                return self.async_create_entry(
                    title=f"Foxtron DALI ({device})",
                    data={CONF_DEVICE: device, CONF_BUSES: dict(SERIAL_BUSES),
                          CONF_SCAN_DEVICES: user_input[CONF_SCAN_DEVICES]},
                )
        schema = vol.Schema({
            vol.Required(CONF_DEVICE, default=device): SerialPortSelector(),
            vol.Required(CONF_SCAN_DEVICES, default=True): bool,
        })
        return self.async_show_form(step_id="serial", data_schema=schema, errors=errors)

    def _abort_if_known(self, host: str) -> None:
        """Abort when the converter already has an entry. A converter that moved to another
        address takes its entry along: the new host is saved and the entry reloads (D26)."""
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, self.unique_id)
        moved = entry is not None and entry.data.get(CONF_HOST) not in (None, host)
        if moved and entry.title == f"Foxtron DALI ({entry.data[CONF_HOST]})":
            self.hass.config_entries.async_update_entry(entry, title=f"Foxtron DALI ({host})")
        self._abort_if_unique_id_configured(updates={CONF_HOST: host},
                                            error="host_updated" if moved else "already_configured")

    async def async_step_network(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Offer the converters that answered the search, new ones and configured ones that answered
        from another address; none -> enter a host by hand."""
        if user_input is None:
            broadcasts = [str(a) for a in await network.async_get_ipv4_broadcast_addresses(self.hass)]
            entries = {e.unique_id: e for e in self._async_current_entries()}
            hosts = {e.data.get(CONF_HOST) for e in entries.values()}
            found = await discover(broadcasts=broadcasts or ["255.255.255.255"])
            self._found = {}
            options = []
            for c in found:
                key = _unique_id(c)
                if not c.is_foxtron or key in self._found:
                    continue
                label = f"{c.model or 'Foxtron'} {c.host}"
                if (entry := entries.get(key)) is not None:
                    if entry.data.get(CONF_HOST) in (None, c.host):
                        continue
                    label += f" – {entry.title}"  # moved: picking it saves the new address
                elif c.host in hosts:
                    continue
                self._found[key] = c
                options.append(SelectOptionDict(value=key, label=label))
            if not self._found:
                return await self.async_step_manual()
            options.append(SelectOptionDict(value=MANUAL, label=MANUAL))
            schema = vol.Schema({vol.Required(CONF_CONVERTER): SelectSelector(
                SelectSelectorConfig(options=options, translation_key=CONF_CONVERTER))})
            return self.async_show_form(step_id="network", data_schema=schema)
        key = user_input[CONF_CONVERTER]
        if key in self._found:
            c = self._found[key]
            await self.async_set_unique_id(key)
            self._abort_if_known(c.host)
            self._host = self._picked = c.host
            self._ports = c.bus_ports or {"b0": 23, "b1": 0}
        return await self.async_step_manual()

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            buses = {name: user_input[key] for name, key in (("b0", CONF_B0), ("b1", CONF_B1)) if user_input.get(key)}
            if not buses:
                errors["base"] = "no_buses"
            else:
                for name, port in buses.items():
                    if not await _reachable(host, port):
                        errors["base"] = "cannot_connect"
                        break
            if not errors:
                # A host typed over the picked converter's (a gateway, say) is a different way in
                # and gets its own ID; otherwise a later search would offer the converter as moved
                # and switch the entry around the gateway (D26).
                if self.unique_id is None or host != self._picked:
                    await self.async_set_unique_id(await _identify(host))
                    self._abort_if_known(host)
                return self.async_create_entry(
                    title=f"Foxtron DALI ({host})",
                    data={CONF_HOST: host, CONF_BUSES: buses,
                          CONF_SCAN_DEVICES: user_input[CONF_SCAN_DEVICES]},
                )
            self._host = host
        schema = vol.Schema({
            vol.Required(CONF_HOST, default=self._host): str,
            vol.Optional(CONF_B0, default=self._ports.get("b0", 0)): vol.All(vol.Coerce(int), vol.Range(0, 65535)),
            vol.Optional(CONF_B1, default=self._ports.get("b1", 0)): vol.All(vol.Coerce(int), vol.Range(0, 65535)),
            vol.Required(CONF_SCAN_DEVICES, default=True): bool,
        })
        return self.async_show_form(step_id="manual", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return FoxtronOptionsFlow()


CONF_BUS = "bus"
CONF_KIND = "kind"
CONF_GROUP = "group"
CONF_MEMBERS = "members"
CONF_SCENE = "scene"
CONF_LIGHTS = "lights"
CONF_ACTION = "action"
CONF_NAME = "name"
CONF_DEVICE_ADDR = "device"
CONF_INSTANCE = "instance"
CONF_PRESET = "preset"
CONF_TARGET = "target"
CONF_REPORT = "report_events"
CONF_PANEL = "panel"
CONF_SCREEN = "screen"
CONF_CONTROL = "control"

ENTITY_DOMAINS = [
    "light", "switch", "cover", "fan", "media_player", "climate",
    "script", "scene", "button", "input_boolean", "input_button", "number", "input_number",
]


def _truncate_utf8(text: str, max_bytes: int = dalitouch.NAME_BYTES - 1) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", "ignore").rstrip()


class FoxtronOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        self._bus = ""
        self._kind = commission.GEAR
        self._number = 0  # the group or scene being edited
        self._task: asyncio.Task | None = None
        self._found: list[commission.Found] = []
        self._error = ""
        # Phase 2: buttons & sensors
        self._device = 0
        self._instance = 0
        self._input_info: dict = {}
        self._preset_choice: dict[str, Any] = {}
        self._is_custom = False
        self._motion_settings: motion.MotionSettings | None = None
        self._motion_filter: int | None = None
        # Phase 2: DALItouch
        self._panel = 0
        self._touch_found: dict[str, list[int]] = {}
        self._touch_orig: dalitouch.TouchConfig | None = None
        self._touch_cfg: dalitouch.TouchConfig | None = None
        self._screen_idx = 0
        self._control_idx: int | None = None  # None = adding a new control
        self._pending_binding: TouchBinding | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        menu = []
        if self.config_entry.state is ConfigEntryState.LOADED:  # these need the scan and the hub
            menu += ["commission", "groups", "scenes", "buttons_sensors", "touch"]
        menu += ["settings", "forwarding", "blinds"]
        return self.async_show_menu(step_id="init", menu_options=menu)

    # --- setting up the installation ---------------------------------------------------------

    def _bus_field(self) -> dict:
        buses = list(self.config_entry.runtime_data.buses)
        if len(buses) == 1:
            return {}
        return {vol.Required(CONF_BUS, default=self._bus or buses[0]): SelectSelector(
            SelectSelectorConfig(options=buses))}

    def _pick_bus(self, user_input: dict[str, Any] | None) -> None:
        self._bus = (user_input or {}).get(CONF_BUS) or self._bus or next(iter(self.config_entry.runtime_data.buses))

    def _gear_choices(self) -> list[SelectOptionDict]:
        hub = self.config_entry.runtime_data
        return [SelectOptionDict(value=str(g.address), label=hub.gear_label(self._bus, g.address))
                for g in hub.scans[self._bus].gear]

    def _done(self, options: dict | None = None) -> ConfigFlowResult:
        """Finish after a write to the devices: the entry reloads, so entities follow the scan."""
        options = dict(self.config_entry.options) if options is None else options
        if options == dict(self.config_entry.options):  # otherwise the update listener reloads it
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        return self.async_create_entry(data=options)

    async def async_step_commission(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Search the bus for units without a short address and give them free ones (D29)."""
        if user_input is not None:
            self._pick_bus(user_input)
            self._kind = user_input[CONF_KIND]
            return await self.async_step_commission_run()
        schema = vol.Schema({
            **self._bus_field(),
            vol.Required(CONF_KIND, default=commission.GEAR): SelectSelector(SelectSelectorConfig(
                options=[commission.GEAR, commission.DEVICE], translation_key=CONF_KIND)),
        })
        return self.async_show_form(step_id="commission", data_schema=schema)

    async def async_step_commission_run(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(
                self.config_entry.runtime_data.async_commission(self._bus, self._kind))
        if not self._task.done():
            return self.async_show_progress(step_id="commission_run", progress_action="commission",
                                            progress_task=self._task)
        task, self._task = self._task, None
        try:
            self._found = task.result()
        except (LinkDown, NoReply, commission.AddressError) as err:
            self._error = str(err)
            return self.async_show_progress_done(next_step_id="commission_failed")
        return self.async_show_progress_done(next_step_id="commission_done")

    async def async_step_commission_failed(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_abort(reason="commission_failed", description_placeholders={"error": self._error})

    async def async_step_commission_done(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            if any(f.address is not None for f in self._found):
                return self._done()
            return self.async_create_entry(data=dict(self.config_entry.options))
        tag = "A" if self._kind == commission.GEAR else "cA"
        ok = [f"{tag}{f.address}" for f in self._found if f.address is not None and f.verified]
        bad = [f"{tag}{f.address}" for f in self._found if f.address is not None and not f.verified]
        return self.async_show_form(step_id="commission_done", data_schema=vol.Schema({}), description_placeholders={
            "found": ", ".join(ok) or "–", "unverified": ", ".join(bad) or "–",
            "left": str(sum(f.address is None for f in self._found))})

    async def async_step_groups(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a group; the next step sets its members, written into the gear."""
        hub = self.config_entry.runtime_data
        if user_input is not None and CONF_GROUP in user_input:
            self._pick_bus(user_input)
            self._number = int(user_input[CONF_GROUP])
            return await self.async_step_group_members()
        self._pick_bus(user_input)
        if self._bus_field() and user_input is None:
            return self.async_show_form(step_id="groups", data_schema=vol.Schema(self._bus_field()))
        options = []
        for n in range(16):
            members = ", ".join(f"A{g.address}" for g in hub.scans[self._bus].gear if n in g.groups)
            options.append(SelectOptionDict(value=str(n), label=f"G{n} ({members})" if members else f"G{n}"))
        schema = vol.Schema({vol.Required(CONF_GROUP): SelectSelector(SelectSelectorConfig(options=options))})
        return self.async_show_form(step_id="group_pick", data_schema=schema,
                                    description_placeholders={"bus": self._bus})

    async def async_step_group_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_groups(user_input)

    async def async_step_group_members(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        hub = self.config_entry.runtime_data
        errors: dict[str, str] = {}
        placeholders = {"bus": self._bus, "group": str(self._number), "error": ""}
        if user_input is not None:
            try:
                await hub.async_set_group_members(self._bus, self._number, {int(a) for a in user_input[CONF_MEMBERS]})
            except (GearConfigError, LinkDown, NoReply) as err:
                errors["base"] = "write_failed"
                placeholders["error"] = str(err)
            else:
                return self._done()
        current = [str(g.address) for g in hub.scans[self._bus].gear if self._number in g.groups]
        schema = vol.Schema({vol.Optional(CONF_MEMBERS, default=current): SelectSelector(SelectSelectorConfig(
            options=self._gear_choices(), multiple=True, mode=SelectSelectorMode.LIST))})
        return self.async_show_form(step_id="group_members", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_scenes(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a scene; the next step stores lights' current state in it or removes them."""
        hub = self.config_entry.runtime_data
        if user_input is not None and CONF_SCENE in user_input:
            self._pick_bus(user_input)
            self._number = int(user_input[CONF_SCENE])
            return await self.async_step_scene_edit()
        self._pick_bus(user_input)
        if self._bus_field() and user_input is None:
            return self.async_show_form(step_id="scenes", data_schema=vol.Schema(self._bus_field()))
        names = self.config_entry.options.get(CONF_SCENES, {}).get(self._bus, {})
        options = []
        for n in range(16):
            count = sum(n in g.scenes for g in hub.scans[self._bus].gear)
            label = f"{n}" + (f" {names[str(n)]}" if str(n) in names else "") + (f" ({count})" if count else "")
            options.append(SelectOptionDict(value=str(n), label=label))
        schema = vol.Schema({vol.Required(CONF_SCENE): SelectSelector(SelectSelectorConfig(options=options))})
        return self.async_show_form(step_id="scene_pick", data_schema=schema,
                                    description_placeholders={"bus": self._bus})

    async def async_step_scene_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_scenes(user_input)

    async def async_step_scene_edit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        hub = self.config_entry.runtime_data
        errors: dict[str, str] = {}
        placeholders = {"bus": self._bus, "scene": str(self._number), "error": ""}
        names = self.config_entry.options.get(CONF_SCENES, {}).get(self._bus, {})
        if user_input is not None:
            lights = [int(a) for a in user_input.get(CONF_LIGHTS, [])]
            try:
                if user_input[CONF_ACTION] == "store":
                    await hub.async_store_scene(self._bus, self._number, lights)
                else:
                    await hub.async_remove_from_scene(self._bus, self._number, lights)
            except (GearConfigError, LinkDown, NoReply) as err:
                errors["base"] = "write_failed"
                placeholders["error"] = str(err)
            else:
                scenes = copy.deepcopy(self.config_entry.options.get(CONF_SCENES, {}))
                bus_scenes = scenes.setdefault(self._bus, {})
                if name := (user_input.get(CONF_NAME) or "").strip():
                    bus_scenes[str(self._number)] = name
                else:
                    bus_scenes.pop(str(self._number), None)
                return self._done({**self.config_entry.options, CONF_SCENES: scenes})
        current = [str(g.address) for g in hub.scans[self._bus].gear if self._number in g.scenes]
        schema = vol.Schema({
            vol.Optional(CONF_LIGHTS, default=current): SelectSelector(SelectSelectorConfig(
                options=self._gear_choices(), multiple=True, mode=SelectSelectorMode.LIST)),
            vol.Required(CONF_ACTION, default="store"): SelectSelector(SelectSelectorConfig(
                options=["store", "remove"], translation_key="scene_action")),
            vol.Optional(CONF_NAME, description={"suggested_value": names.get(str(self._number), "")}): str,
        })
        return self.async_show_form(step_id="scene_edit", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)

    # --- Phase 2: buttons (DALI4sw) and motion sensors (DALImiw / DALImiwe) ------------------

    def _target_choices(self) -> list[SelectOptionDict]:
        hub = self.config_entry.runtime_data
        options = [SelectOptionDict(value=f"G{g}", label=f"G{g}") for g in range(16)]
        options += [SelectOptionDict(value=f"A{g.address}", label=hub.gear_label(self._bus, g.address))
                    for g in hub.scans[self._bus].gear]
        options.append(SelectOptionDict(value="broadcast", label="Broadcast"))
        return options

    async def async_step_buttons_sensors(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a bus and a push-button (DALI4sw) or motion-sensor (DALImiw/DALImiwe) device."""
        hub = self.config_entry.runtime_data
        if user_input is not None and CONF_DEVICE_ADDR in user_input:
            self._pick_bus(user_input)
            self._device = int(user_input[CONF_DEVICE_ADDR])
            dev = next(d for d in hub.scans[self._bus].devices if d.address == self._device)
            if any(t == INSTANCE_BUTTON for t in dev.instance_types.values()):
                return await self.async_step_button_input()
            self._instance = next(i for i, t in sorted(dev.instance_types.items()) if t == INSTANCE_OCCUPANCY)
            self._motion_settings = None
            return await self.async_step_motion_edit()
        self._pick_bus(user_input)
        if self._bus_field() and user_input is None:
            return self.async_show_form(step_id="buttons_sensors", data_schema=vol.Schema(self._bus_field()))
        devices = [d for d in hub.scans[self._bus].devices
                   if any(t in (INSTANCE_BUTTON, INSTANCE_OCCUPANCY) for t in d.instance_types.values())]
        if not devices:
            return self.async_abort(reason="no_control_devices")
        options = [SelectOptionDict(value=str(d.address), label=hub.device_label(self._bus, d.address))
                   for d in devices]
        schema = vol.Schema({vol.Required(CONF_DEVICE_ADDR): SelectSelector(SelectSelectorConfig(options=options))})
        return self.async_show_form(step_id="device_pick", data_schema=schema,
                                    description_placeholders={"bus": self._bus})

    async def async_step_device_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_buttons_sensors(user_input)

    async def async_step_button_input(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick one push-button input of the chosen control device, then read its bank live."""
        hub = self.config_entry.runtime_data
        errors: dict[str, str] = {}
        placeholders = {"bus": self._bus, "device": hub.device_label(self._bus, self._device), "error": ""}
        if user_input is not None:
            self._instance = int(user_input[CONF_INSTANCE])
            try:
                self._input_info = await hub.async_read_input_live(self._bus, self._device, self._instance)
            except (LinkDown, NoReply) as err:
                errors["base"] = "read_failed"
                placeholders["error"] = str(err)
            else:
                if self._input_info.get("config") is None:
                    errors["base"] = "not_dali4sw"
                else:
                    return await self.async_step_button_edit()
        dev = next(d for d in hub.scans[self._bus].devices if d.address == self._device)
        options = []
        for i, t in sorted(dev.instance_types.items()):
            if t != INSTANCE_BUTTON:
                continue
            cached = hub.input_info(self._bus, self._device, i)
            suffix = ""
            if raw_cfg := cached.get("config"):
                p = dali4sw.detect_preset(dali4sw.InputConfig.from_dict(raw_cfg))
                suffix = f" ({p.name}" + (f" → {p.target}" if p.target else "") + ")" if p else " (custom)"
            options.append(SelectOptionDict(value=str(i), label=f"IN{i}{suffix}"))
        schema = vol.Schema({vol.Required(CONF_INSTANCE): SelectSelector(SelectSelectorConfig(options=options))})
        return self.async_show_form(step_id="button_input", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_button_edit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose a preset, target and event reporting for one DALI4sw input."""
        hub = self.config_entry.runtime_data
        cfg = dali4sw.InputConfig.from_dict(self._input_info["config"])
        current_preset = dali4sw.detect_preset(cfg)
        self._is_custom = current_preset is None
        errors: dict[str, str] = {}
        if user_input is not None:
            preset = user_input[CONF_PRESET]
            target = user_input.get(CONF_TARGET) or None
            scene = int(user_input.get(CONF_SCENE, 0)) if preset == "scene" else None
            if preset != "none" and not target:
                errors[CONF_TARGET] = "target_required"
            else:
                self._preset_choice = {
                    CONF_PRESET: preset,
                    CONF_TARGET: target,
                    CONF_SCENE: scene,
                    CONF_REPORT: bool(user_input[CONF_REPORT]),
                }
                return await self.async_step_button_confirm()
        cur_desc = "; ".join(f"{e}: {', '.join(lines)}" for e, lines in cfg.describe().items()) or "none"
        default_preset = current_preset.name if current_preset else "toggle"
        default_target = (current_preset.target if current_preset and current_preset.target
                          else (cfg.targets[0] if cfg.targets else "G0"))
        default_scene = current_preset.scene if current_preset and current_preset.scene is not None else 0
        cur_filter = self._input_info.get("filter")
        default_report = bool(cur_filter) if cur_filter is not None else True
        schema = vol.Schema({
            vol.Required(CONF_PRESET, default=default_preset): SelectSelector(SelectSelectorConfig(
                options=list(dali4sw.PRESETS), translation_key="dali4sw_preset")),
            vol.Optional(CONF_TARGET, default=default_target): SelectSelector(SelectSelectorConfig(
                options=self._target_choices(), mode=SelectSelectorMode.DROPDOWN)),
            vol.Optional(CONF_SCENE, default=default_scene): NumberSelector(NumberSelectorConfig(
                min=0, max=15, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required(CONF_REPORT, default=default_report): bool,
        })
        return self.async_show_form(
            step_id="button_edit", data_schema=schema, errors=errors,
            description_placeholders={
                "bus": self._bus,
                "device": hub.device_label(self._bus, self._device),
                "input": str(self._instance),
                "current": cur_desc,
                "custom_note": "custom" if self._is_custom else current_preset.name,
            },
        )

    async def async_step_button_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Preview what will be written to the DALI4sw input; require confirmation when overwriting custom."""
        hub = self.config_entry.runtime_data
        errors: dict[str, str] = {}
        c = self._preset_choice
        preview_cfg = dali4sw.build_preset(self._instance, c[CONF_PRESET], c[CONF_TARGET], c[CONF_SCENE])
        preview = "\n".join(f"- {e}: {' | '.join(lines)}" for e, lines in preview_cfg.describe().items()) or "- (no local action)"
        if preview_cfg.lighting_based:
            preview += f"\n- Lighting based: {', '.join(preview_cfg.lighting_based)}"
        placeholders = {
            "bus": self._bus,
            "device": hub.device_label(self._bus, self._device),
            "input": str(self._instance),
            "preview": preview,
            "report": "yes" if c[CONF_REPORT] else "no",
            "warning": "Current configuration is custom and cannot be restored from a preset!" if self._is_custom else "",
            "error": "",
        }
        if user_input is not None:
            if self._is_custom and not user_input.get("confirm_overwrite"):
                errors["confirm_overwrite"] = "confirm_required"
            else:
                try:
                    await hub.async_write_input_preset(
                        self._bus, self._device, self._instance,
                        c[CONF_PRESET], c[CONF_TARGET], c[CONF_SCENE], report_events=c[CONF_REPORT])
                except (dali4sw.Dali4swError, BankWriteError, ValueError, LinkDown, NoReply) as err:
                    errors["base"] = "write_failed"
                    placeholders["error"] = str(err)
                else:
                    return self.async_create_entry(data=dict(self.config_entry.options))
        fields: dict = {}
        if self._is_custom:
            fields[vol.Required("confirm_overwrite", default=False)] = bool
        return self.async_show_form(step_id="button_confirm", data_schema=vol.Schema(fields), errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_motion_edit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Configure local DALI2+ motion control on a DALImiw / DALImiwe sensor."""
        hub = self.config_entry.runtime_data
        errors: dict[str, str] = {}
        unit = hub._unit(self._bus, self._device, device=True)
        placeholders = {"bus": self._bus, "device": hub.device_label(self._bus, self._device), "error": ""}
        if self._motion_settings is None:
            try:
                b = hub.buses[self._bus]
                self._motion_settings = await motion.read_motion(b, self._device, self._instance)
                self._motion_filter = await dali4sw.query_event_filter(b, self._device, self._instance)
            except (LinkDown, NoReply) as err:
                return self.async_abort(reason="read_failed", description_placeholders={"error": str(err)})
            if self._motion_settings is None:
                return self.async_abort(reason="not_motion_sensor")
        s = self._motion_settings
        if user_input is not None:
            updated = motion.MotionSettings.from_dict(s.to_dict())
            mode = user_input["mode"]
            if mode == "disabled":
                updated.motion_control = False
                updated.mode = motion.MODE_DISABLE
            elif mode == "only_off":
                updated.motion_control = True
                updated.mode = motion.MODE_ENABLE_ONLY_OFF
            else:
                updated.motion_control = True
                updated.mode = motion.MODE_ENABLE
            grp = user_input["luminaire_group"]
            updated.luminaire_group = None if grp == "none" else int(grp[1:])
            updated.presence_level = int(user_input["presence_level"])
            updated.absence_level = int(user_input["absence_level"])
            updated.presence_time = motion.presence_code(int(user_input["presence_time"]))
            abs_mode = user_input["absence_mode"]
            if abs_mode == "absence_off":
                updated.absence_time = motion.ABSENCE_OFF
            elif abs_mode == "never_off":
                updated.absence_time = motion.ABSENCE_NEVER_OFF
            else:
                updated.absence_time = motion.presence_code(int(user_input["absence_time"]))
            updated.dead_time = (motion.DEAD_TIME_INFINITE if user_input["dead_time_infinite"]
                                 else motion.dead_time_code(int(user_input["dead_time"])))
            if unit == DALIMIW_UNIT and "sensitivity" in user_input:
                updated.sensitivity = int(user_input["sensitivity"])
            updated.led = {"auto": motion.LED_AUTO, "off": motion.LED_OFF, "on": motion.LED_ON}[user_input["led"]]
            try:
                await hub.async_write_motion(
                    self._bus, self._device, self._instance, updated, report_events=bool(user_input[CONF_REPORT]))
            except (motion.MotionError, BankWriteError, ValueError, LinkDown, NoReply) as err:
                errors["base"] = "write_failed"
                placeholders["error"] = str(err)
            else:
                return self.async_create_entry(data=dict(self.config_entry.options))
        abs_mode_def = ("absence_off" if s.absence_time == motion.ABSENCE_OFF
                        else ("timed" if s.absence_time_seconds is not None else "never_off"))
        fields: dict = {
            vol.Required("mode", default=s.effective_mode): SelectSelector(SelectSelectorConfig(
                options=["disabled", "enabled", "only_off"], translation_key="motion_mode")),
            vol.Required("luminaire_group", default="none" if s.luminaire_group is None else f"G{s.luminaire_group}"):
                SelectSelector(SelectSelectorConfig(options=["none", *(f"G{g}" for g in range(16))])),
            vol.Required("presence_level", default=s.presence_level): NumberSelector(NumberSelectorConfig(
                min=0, max=254, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("absence_level", default=s.absence_level): NumberSelector(NumberSelectorConfig(
                min=0, max=254, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("presence_time", default=s.presence_time_seconds or 30): NumberSelector(NumberSelectorConfig(
                min=5, max=3600, step=5, mode=NumberSelectorMode.BOX, unit_of_measurement="s")),
            vol.Required("absence_mode", default=abs_mode_def): SelectSelector(SelectSelectorConfig(
                options=["timed", "absence_off", "never_off"], translation_key="absence_mode")),
            vol.Required("absence_time", default=s.absence_time_seconds or 30): NumberSelector(NumberSelectorConfig(
                min=5, max=3600, step=5, mode=NumberSelectorMode.BOX, unit_of_measurement="s")),
            vol.Required("dead_time", default=s.dead_time_sec if s.dead_time_sec is not None else 60): NumberSelector(
                NumberSelectorConfig(min=0, max=64800, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="s")),
            vol.Required("dead_time_infinite", default=s.dead_time_sec is None): bool,
        }
        if unit == DALIMIW_UNIT:
            fields[vol.Required("sensitivity", default=s.sensitivity)] = NumberSelector(NumberSelectorConfig(
                min=0, max=100, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="%"))
        fields[vol.Required("led", default=motion.LED_MODES.get(s.led, "auto"))] = SelectSelector(SelectSelectorConfig(
            options=["auto", "off", "on"], translation_key="motion_led"))
        fields[vol.Required(CONF_REPORT, default=bool(self._motion_filter) if self._motion_filter is not None else True)] = bool
        return self.async_show_form(step_id="motion_edit", data_schema=vol.Schema(fields), errors=errors,
                                    description_placeholders=placeholders)

    # --- Phase 2: DALItouch panels -----------------------------------------------------------

    async def async_step_touch(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        menu = ["touch_find", "touch_edit", "touch_entity"]
        if self.config_entry.options.get(CONF_TOUCH_BINDINGS):
            menu.append("touch_bindings")
        return self.async_show_menu(step_id="touch", menu_options=menu)

    async def async_step_touch_find(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None or not self._bus_field():
            self._pick_bus(user_input)
            return await self.async_step_touch_find_run()
        return self.async_show_form(step_id="touch_find", data_schema=vol.Schema(self._bus_field()))

    async def async_step_touch_find_run(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(
                self.config_entry.runtime_data.async_find_touch_panels(self._bus))
        if not self._task.done():
            return self.async_show_progress(step_id="touch_find_run", progress_action="touch_find",
                                            progress_task=self._task)
        task, self._task = self._task, None
        try:
            self._touch_found = task.result()
        except (dalitouch.TouchError, LinkDown, NoReply) as err:
            self._error = str(err)
            return self.async_show_progress_done(next_step_id="touch_find_failed")
        return self.async_show_progress_done(next_step_id="touch_find_done")

    async def async_step_touch_find_failed(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_abort(reason="touch_failed", description_placeholders={"error": self._error})

    async def async_step_touch_find_done(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=dict(self.config_entry.options))
        found = [f"{b} DT{p}" for b, panels in self._touch_found.items() for p in panels]
        return self.async_show_form(step_id="touch_find_done", data_schema=vol.Schema({}),
                                    description_placeholders={"found": ", ".join(found) or "–"})

    def _panel_schema(self) -> vol.Schema:
        hub = self.config_entry.runtime_data
        known = sorted({p for panels in hub.touch_panels.values() for p in panels}) or [0]
        return vol.Schema({
            **self._bus_field(),
            vol.Required(CONF_PANEL, default=known[0]): NumberSelector(NumberSelectorConfig(
                min=0, max=15, step=1, mode=NumberSelectorMode.BOX)),
        })

    async def async_step_touch_edit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a DALItouch panel and read it live before editing screens and controls."""
        hub = self.config_entry.runtime_data
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            self._pick_bus(user_input)
            self._panel = int(user_input[CONF_PANEL])
            try:
                cfg, _ = await hub.async_read_touch(self._bus, self._panel, reload_if_new=False)
            except (dalitouch.TouchError, LinkDown, NoReply) as err:
                errors["base"] = "read_failed"
                placeholders["error"] = str(err)
            else:
                self._touch_orig = cfg
                self._touch_cfg = dalitouch.TouchConfig.from_dict(cfg.to_dict())
                return await self.async_step_touch_screens()
        return self.async_show_form(step_id="touch_edit", data_schema=self._panel_schema(), errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_touch_screens(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """List screens on the panel, add a screen, or proceed to write changes."""
        assert self._touch_cfg is not None and self._touch_orig is not None
        if user_input is not None:
            choice = user_input[CONF_SCREEN]
            if choice == "add":
                self._touch_cfg.screens.append(dalitouch.Screen(name=f"Screen {len(self._touch_cfg.screens) + 1}", columns=2))
                self._screen_idx = len(self._touch_cfg.screens) - 1
                return await self.async_step_touch_screen_edit()
            if choice == "write":
                return await self.async_step_touch_confirm()
            self._screen_idx = int(choice)
            return await self.async_step_touch_screen_edit()
        options = [
            SelectOptionDict(value=str(i), label=f"{i + 1}. {s.name or '(unnamed)'} ({len(s.controls)} controls)")
            for i, s in enumerate(self._touch_cfg.screens)
        ]
        if len(self._touch_cfg.screens) < dalitouch.MAX_SCREENS:
            options.append(SelectOptionDict(value="add", label="add"))
        options.append(SelectOptionDict(value="write", label="write"))
        changes = dalitouch.diff(self._touch_orig, self._touch_cfg)
        schema = vol.Schema({vol.Required(CONF_SCREEN): SelectSelector(SelectSelectorConfig(
            options=options, translation_key="touch_screen_action"))})
        return self.async_show_form(
            step_id="touch_screens", data_schema=schema,
            description_placeholders={
                "bus": self._bus, "panel": str(self._panel),
                "name": self._touch_cfg.name or "DALItouch", "changes": str(len(changes)),
            },
        )

    async def async_step_touch_screen_edit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Edit one screen's properties and jump to adding/editing controls or writing."""
        assert self._touch_cfg is not None
        scr = self._touch_cfg.screens[self._screen_idx]
        errors: dict[str, str] = {}
        placeholders = {
            "screen": str(self._screen_idx + 1),
            "controls": ", ".join(f"{i + 1}. {c.name or '(unnamed)'} ({c.target})"
                                  for i, c in enumerate(scr.controls)) or "–",
            "error": "",
        }
        if user_input is not None:
            name = (user_input.get(CONF_NAME) or "").strip()
            if len(name.encode("utf-8")) > dalitouch.NAME_BYTES - 1:
                errors[CONF_NAME] = "name_too_long"
            else:
                scr.name = name
                scr.columns = int(user_input["columns"])
                scr.icon = int(user_input["icon"])
                act = user_input[CONF_ACTION]
                if act == "add_control":
                    self._control_idx = None
                    return await self.async_step_touch_control_edit()
                if act == "edit_control":
                    return await self.async_step_touch_control_pick()
                if act == "delete_screen" and len(self._touch_cfg.screens) > 1:
                    self._touch_cfg.screens.pop(self._screen_idx)
                    return await self.async_step_touch_screens()
                if act == "write":
                    return await self.async_step_touch_confirm()
                return await self.async_step_touch_screens()
        actions = ["back"]
        if len(scr.controls) < dalitouch.MAX_CONTROLS:
            actions.append("add_control")
        if scr.controls:
            actions.append("edit_control")
        if len(self._touch_cfg.screens) > 1:
            actions.append("delete_screen")
        actions.append("write")
        schema = vol.Schema({
            vol.Optional(CONF_NAME, default=scr.name): str,
            vol.Required("columns", default=max(1, min(4, scr.columns or 1))): NumberSelector(NumberSelectorConfig(
                min=1, max=4, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("icon", default=scr.icon): NumberSelector(NumberSelectorConfig(
                min=0, max=255, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required(CONF_ACTION, default="edit_control" if scr.controls else "add_control"): SelectSelector(
                SelectSelectorConfig(options=actions, translation_key="touch_screen_next")),
        })
        return self.async_show_form(step_id="touch_screen_edit", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_touch_control_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._touch_cfg is not None
        scr = self._touch_cfg.screens[self._screen_idx]
        if user_input is not None:
            self._control_idx = int(user_input[CONF_CONTROL])
            return await self.async_step_touch_control_edit()
        options = [
            SelectOptionDict(value=str(i), label=f"{i + 1}. {c.name or '(unnamed)'} – "
                             f"{dalitouch.FUNCTIONS.get(c.function, c.function)} ({c.target})")
            for i, c in enumerate(scr.controls)
        ]
        schema = vol.Schema({vol.Required(CONF_CONTROL): SelectSelector(SelectSelectorConfig(options=options))})
        return self.async_show_form(step_id="touch_control_pick", data_schema=schema,
                                    description_placeholders={"screen": scr.name or str(self._screen_idx + 1)})

    async def async_step_touch_control_edit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Add or edit one button/slider control on the active screen."""
        assert self._touch_cfg is not None
        scr = self._touch_cfg.screens[self._screen_idx]
        editing = self._control_idx is not None
        ctrl = scr.controls[self._control_idx] if editing else dalitouch.Control(function=5, target="G0")
        errors: dict[str, str] = {}
        placeholders = {"screen": scr.name or str(self._screen_idx + 1), "error": ""}
        if user_input is not None:
            if editing and user_input.get("delete"):
                scr.controls.pop(self._control_idx)
                return await self.async_step_touch_screen_edit()
            name = (user_input.get(CONF_NAME) or "").strip()
            target = (user_input.get(CONF_TARGET) or "").strip().upper()
            if len(name.encode("utf-8")) > dalitouch.NAME_BYTES - 1:
                errors[CONF_NAME] = "name_too_long"
            try:
                dalitouch.address_byte(target)
            except ValueError as err:
                errors[CONF_TARGET] = "invalid_target"
                placeholders["error"] = str(err)
            if not errors:
                fade_raw = user_input.get("fade", "none")
                fade = None if fade_raw == "none" else int(fade_raw)
                ctrl.name = name
                ctrl.function = int(user_input["function"])
                ctrl.target = target
                ctrl.scene = int(user_input[CONF_SCENE])
                ctrl.value = int(user_input["value"])
                ctrl.fade = fade
                ctrl.position = (int(user_input["row"]), int(user_input["col"]))
                ctrl.size = (int(user_input["rows"]), int(user_input["cols"]))
                ctrl.icon = int(user_input["icon"])
                if not editing:
                    scr.controls.append(ctrl)
                return await self.async_step_touch_screen_edit()
        fn_options = [SelectOptionDict(value=str(k), label=f"{k}: {v}") for k, v in dalitouch.FUNCTIONS.items()]
        fade_options = ["none", *(str(i) for i in range(16))]
        fields: dict = {
            vol.Optional(CONF_NAME, default=ctrl.name): str,
            vol.Required("function", default=str(ctrl.function)): SelectSelector(SelectSelectorConfig(options=fn_options)),
            vol.Required(CONF_TARGET, default=ctrl.target): str,
            vol.Required(CONF_SCENE, default=ctrl.scene): NumberSelector(NumberSelectorConfig(
                min=0, max=15, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("value", default=ctrl.value): NumberSelector(NumberSelectorConfig(
                min=0, max=254, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("fade", default="none" if ctrl.fade is None else str(ctrl.fade)): SelectSelector(
                SelectSelectorConfig(options=fade_options)),
            vol.Required("row", default=ctrl.position[0]): NumberSelector(NumberSelectorConfig(
                min=0, max=15, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("col", default=ctrl.position[1]): NumberSelector(NumberSelectorConfig(
                min=0, max=15, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("rows", default=ctrl.size[0]): NumberSelector(NumberSelectorConfig(
                min=0, max=15, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("cols", default=ctrl.size[1]): NumberSelector(NumberSelectorConfig(
                min=0, max=15, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("icon", default=ctrl.icon): NumberSelector(NumberSelectorConfig(
                min=0, max=255, step=1, mode=NumberSelectorMode.BOX)),
        }
        if editing:
            fields[vol.Optional("delete", default=False)] = bool
        return self.async_show_form(step_id="touch_control_edit", data_schema=vol.Schema(fields), errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_touch_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Preview diff and write the edited DALItouch configuration to the panel."""
        hub = self.config_entry.runtime_data
        assert self._touch_orig is not None and self._touch_cfg is not None
        errors: dict[str, str] = {}
        changes = dalitouch.diff(self._touch_orig, self._touch_cfg)
        placeholders = {
            "bus": self._bus,
            "panel": str(self._panel),
            "changes": "\n".join(f"- {c}" for c in changes) or "(no changes)",
            "error": "",
        }
        if user_input is not None:
            try:
                await hub.async_write_touch(self._bus, self._panel, self._touch_cfg, apply=True)
            except (dalitouch.TouchError, ValueError, LinkDown, NoReply, OSError) as err:
                errors["base"] = "write_failed"
                placeholders["error"] = str(err)
            else:
                return self.async_create_entry(data=dict(self.config_entry.options))
        return self.async_show_form(step_id="touch_confirm", data_schema=vol.Schema({}), errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_touch_entity(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Add a DALItouch control linked to any HA entity (empty virtual address + feedback)."""
        hub = self.config_entry.runtime_data
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            self._pick_bus(user_input)
            self._panel = int(user_input[CONF_PANEL])
            try:
                cfg, _ = await hub.async_read_touch(self._bus, self._panel, reload_if_new=False)
            except (dalitouch.TouchError, LinkDown, NoReply) as err:
                errors["base"] = "read_failed"
                placeholders["error"] = str(err)
            else:
                self._touch_orig = cfg
                self._touch_cfg = dalitouch.TouchConfig.from_dict(cfg.to_dict())
                return await self.async_step_touch_entity_config()
        return self.async_show_form(step_id="touch_entity", data_schema=self._panel_schema(), errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_touch_entity_config(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick screen, HA entity, control kind and virtual address for an HA-backed panel control."""
        hub = self.config_entry.runtime_data
        assert self._touch_cfg is not None
        errors: dict[str, str] = {}
        placeholders = {"bus": self._bus, "panel": str(self._panel), "error": ""}
        screen_opts = [
            SelectOptionDict(value=str(i), label=f"{i + 1}. {s.name or '(unnamed)'} ({len(s.controls)}/{dalitouch.MAX_CONTROLS})")
            for i, s in enumerate(self._touch_cfg.screens) if len(s.controls) < dalitouch.MAX_CONTROLS
        ]
        if not screen_opts:
            return self.async_abort(reason="touch_screens_full")
        free_addr = hub.free_virtual_address(self._bus)
        if free_addr is None:
            return self.async_abort(reason="no_free_address")
        if user_input is not None:
            scr_idx = int(user_input[CONF_SCREEN])
            entity_id = user_input["entity_id"]
            kind = user_input[CONF_KIND]
            if kind == "auto":
                kind = default_kind_for(entity_id)
            address = int(user_input["address"])
            gear_addrs = {g.address for g in hub.scans[self._bus].gear}
            if address in gear_addrs:
                errors["address"] = "address_in_use"
            else:
                state = self.hass.states.get(entity_id)
                default_name = (state.attributes.get("friendly_name") if state else None) or entity_id.split(".", 1)[-1]
                label = _truncate_utf8((user_input.get(CONF_NAME) or "").strip() or default_name)
                min_v = user_input.get("min_value")
                max_v = user_input.get("max_value")
                self._screen_idx = scr_idx
                self._touch_cfg = dalitouch.TouchConfig.from_dict(self._touch_orig.to_dict())
                self._touch_cfg.screens[scr_idx].controls.append(dalitouch.Control(
                    name=label, function=panel_function_for(kind), target=f"A{address}",
                    icon=int(user_input["icon"]),
                ))
                self._pending_binding = TouchBinding(
                    id=f"{self._bus}_DT{self._panel}_A{address}",
                    bus=self._bus, panel=self._panel, address=address,
                    entity_id=entity_id, kind=kind, name=label,
                    min_value=float(min_v) if min_v is not None else None,
                    max_value=float(max_v) if max_v is not None else None,
                )
                return await self.async_step_touch_entity_confirm()
        schema = vol.Schema({
            vol.Required(CONF_SCREEN, default=screen_opts[0]["value"]): SelectSelector(
                SelectSelectorConfig(options=screen_opts)),
            vol.Required("entity_id"): EntitySelector(EntitySelectorConfig(domain=ENTITY_DOMAINS)),
            vol.Required(CONF_KIND, default="auto"): SelectSelector(SelectSelectorConfig(
                options=["auto", "toggle", "slider", "button"], translation_key="touch_entity_kind")),
            vol.Optional(CONF_NAME): str,
            vol.Required("address", default=free_addr): NumberSelector(NumberSelectorConfig(
                min=0, max=63, step=1, mode=NumberSelectorMode.BOX)),
            vol.Required("icon", default=255): NumberSelector(NumberSelectorConfig(
                min=0, max=255, step=1, mode=NumberSelectorMode.BOX)),
            vol.Optional("min_value"): NumberSelector(NumberSelectorConfig(step="any", mode=NumberSelectorMode.BOX)),
            vol.Optional("max_value"): NumberSelector(NumberSelectorConfig(step="any", mode=NumberSelectorMode.BOX)),
        })
        return self.async_show_form(step_id="touch_entity_config", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_touch_entity_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Confirm and write both the DALItouch panel control and the live HA entity binding."""
        hub = self.config_entry.runtime_data
        assert self._touch_cfg is not None and self._pending_binding is not None
        b = self._pending_binding
        errors: dict[str, str] = {}
        placeholders = {
            "bus": b.bus, "panel": str(b.panel),
            "screen": self._touch_cfg.screens[self._screen_idx].name or str(self._screen_idx + 1),
            "name": b.name, "entity_id": b.entity_id, "kind": b.kind, "address": f"A{b.address}",
            "error": "",
        }
        if user_input is not None:
            try:
                await hub.async_write_touch(b.bus, b.panel, self._touch_cfg, apply=True)
            except (dalitouch.TouchError, ValueError, LinkDown, NoReply, OSError) as err:
                errors["base"] = "write_failed"
                placeholders["error"] = str(err)
            else:
                bindings = [item for item in self.config_entry.options.get(CONF_TOUCH_BINDINGS, [])
                            if not (item.get("bus") == b.bus and int(item.get("address", -1)) == b.address)]
                bindings.append(b.to_dict())
                return self.async_create_entry(data={**self.config_entry.options, CONF_TOUCH_BINDINGS: bindings})
        return self.async_show_form(step_id="touch_entity_confirm", data_schema=vol.Schema({}), errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_touch_bindings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Remove an existing DALItouch <-> HA entity binding (and optionally its control on the panel)."""
        hub = self.config_entry.runtime_data
        bindings = list(self.config_entry.options.get(CONF_TOUCH_BINDINGS, []))
        if not bindings:
            return self.async_abort(reason="no_touch_bindings")
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            bid = user_input["binding"]
            target_item = next((x for x in bindings if x.get("id") == bid), None)
            if target_item and user_input.get("remove_from_panel"):
                try:
                    cfg, _ = await hub.async_read_touch(
                        target_item["bus"], int(target_item.get("panel", 0)), reload_if_new=False)
                    t_str = f"A{int(target_item['address'])}"
                    for scr in cfg.screens:
                        scr.controls = [c for c in scr.controls if c.target.upper() != t_str]
                    await hub.async_write_touch(target_item["bus"], int(target_item.get("panel", 0)), cfg, apply=True)
                except (dalitouch.TouchError, ValueError, LinkDown, NoReply, OSError) as err:
                    errors["base"] = "write_failed"
                    placeholders["error"] = str(err)
            if not errors:
                remaining = [x for x in bindings if x.get("id") != bid]
                return self.async_create_entry(data={**self.config_entry.options, CONF_TOUCH_BINDINGS: remaining})
        options = [
            SelectOptionDict(
                value=str(x.get("id")),
                label=f"{x.get('bus')} DT{x.get('panel', 0)} A{x.get('address')} – "
                      f"{x.get('name') or x.get('entity_id')} ({x.get('entity_id')}, {x.get('kind')})",
            )
            for x in bindings
        ]
        schema = vol.Schema({
            vol.Required("binding"): SelectSelector(SelectSelectorConfig(options=options)),
            vol.Required("remove_from_panel", default=False): bool,
        })
        return self.async_show_form(step_id="touch_bindings", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        current = self.config_entry.options.get(CONF_SWEEP_PERIOD, DEFAULT_SWEEP_PERIOD)
        schema = vol.Schema({
            vol.Required(CONF_SWEEP_PERIOD, default=current): vol.All(vol.Coerce(int), vol.Range(30, 3600)),
        })
        return self.async_show_form(step_id="settings", data_schema=schema)

    async def async_step_forwarding(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Forwarding on/off and the rules as YAML (the same format as export/import)."""
        options = self.config_entry.options
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            try:
                data = yaml.safe_load(user_input.get("rules") or "") or {}
                rules = RuleSet.from_dict({"rules": data} if isinstance(data, list) else data)
            except (yaml.YAMLError, ValueError, TypeError) as err:
                errors["rules"] = "invalid_rules"
                placeholders["error"] = str(err)
            else:
                return self.async_create_entry(data={
                    **options,
                    CONF_FORWARDING_ENABLED: user_input[CONF_FORWARDING_ENABLED],
                    CONF_FORWARDING: rules.to_dict(),
                })
        text = yaml.safe_dump(RuleSet.from_dict(options.get(CONF_FORWARDING)).to_dict(),
                              sort_keys=False, allow_unicode=True)
        schema = vol.Schema({
            vol.Required(CONF_FORWARDING_ENABLED, default=options.get(CONF_FORWARDING_ENABLED, False)): bool,
            vol.Optional("rules", default=text): TextSelector(TextSelectorConfig(multiline=True)),
        })
        return self.async_show_form(step_id="forwarding", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_blinds(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Blind motor relays as covers with a time-based position (cover.py), as YAML."""
        options = self.config_entry.options
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            try:
                blinds = _parse_blinds(user_input.get("blinds") or "")
            except (yaml.YAMLError, ValueError, TypeError, KeyError) as err:
                errors["blinds"] = "invalid_blinds"
                placeholders["error"] = str(err)
            else:
                return self.async_create_entry(data={**options, CONF_BLINDS: blinds})
        text = yaml.safe_dump(options.get(CONF_BLINDS) or [], sort_keys=False, allow_unicode=True)
        schema = vol.Schema({vol.Optional("blinds", default=text): TextSelector(TextSelectorConfig(multiline=True))})
        return self.async_show_form(step_id="blinds", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)


def _parse_blinds(text: str) -> list[dict]:
    out = []
    for b in yaml.safe_load(text) or []:
        item = {"name": str(b["name"]), "bus": str(b["bus"]), "address": int(b["address"]),
                "up_time": float(b["up_time"]), "down_time": float(b["down_time"])}
        if not (0 <= item["address"] < 64 and item["up_time"] > 0 and item["down_time"] > 0):
            raise ValueError(f"{item['name']}: address 0-63 and positive times needed")
        out.append(item)
    return out
