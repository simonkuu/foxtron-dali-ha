"""One hub per config entry: a foxdali Bus and BusState per DALI bus, plus the cached scans.

Everything runs on HA's event loop. Entities subscribe to level changes and input events
through `BusState`; bus commands and input events are also fired on HA's event bus
(`foxtron_dali_command`, `foxtron_dali_input`) for automations and the forwarding engine.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from dali.address import DeviceShort, GearBroadcast, GearGroup, GearShort
from dali.device.general import IdentifyDevice
from dali.gear.general import DAPC, Off, QueryActualLevel, RecallMaxLevel

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util, slugify

from .const import (
    BACKUP_DIR,
    CONF_BLINDS,
    CONF_BUSES,
    CONF_FORWARDING,
    CONF_FORWARDING_ENABLED,
    CONF_SCAN_DEVICES,
    CONF_SWEEP_PERIOD,
    CONF_TOUCH_BINDINGS,
    DALIMIW_UNIT,
    DEFAULT_SWEEP_PERIOD,
    DOMAIN,
    DT_RELAY,
    EVENT_COMMAND,
    EVENT_INPUT,
    INSTANCE_BUTTON,
    INSTANCE_OCCUPANCY,
    MOTION_UNITS,
    RELAY_UNIT,
)
from foxdali import (
    Bus,
    LinkDown,
    NoReply,
    SerialBus,
    backup,
    banks,
    commission,
    dali4sw,
    dalitouch,
    gearconfig,
    motion,
    relays,
    support,
    wire,
)
from .fade import FadeKeeper
from .touch_bridge import TouchBinding, TouchBridge, default_kind_for, panel_function_for
from foxdali.forwarding import Forwarder, RuleSet
from foxdali.monitor import AbsoluteInput, BusCommand, DeviceEvent
from foxdali.scan import BusScan, scan_bus, scan_device, scan_gear
from foxdali.state import BusState

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
CONNECT_TIMEOUT = 15


def parse_target(target: str):
    """'A12' / 'G3' / 'broadcast' -> python-dali gear address."""
    t = target.strip().upper()
    if t in ("BC", "BROADCAST"):
        return GearBroadcast()
    if t[:1] == "A" and t[1:].isdigit() and int(t[1:]) < 64:
        return GearShort(int(t[1:]))
    if t[:1] == "G" and t[1:].isdigit() and int(t[1:]) < 16:
        return GearGroup(int(t[1:]))
    raise ValueError(f"Not a DALI target: {target!r} (use A0-A63, G0-G15 or broadcast)")


class FoxtronHub:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        # Network converters have a host (and a port per bus), serial ones a device path.
        self.serial_port: str | None = entry.data.get(CONF_DEVICE)
        self.host: str = self.serial_port or entry.data[CONF_HOST]
        self.uid = entry.unique_id or entry.entry_id
        self.buses: dict[str, Bus] = {}
        self.states: dict[str, BusState] = {}
        self.scans: dict[str, BusScan] = {}
        self.forwarder: Forwarder | None = None
        self.forwarding_listeners: list = []
        self.loaded_options: dict = {}
        self._store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.scan")
        self._unsubs: list = []
        # Push-button inputs: bus -> "address/instance" -> {"config": InputConfig dict, or None if
        # the device has no DALI4sw bank (key missing: not read yet), "filter": event filter}.
        self.inputs: dict[str, dict[str, dict]] = {}
        self.input_listeners: list[Callable[[], None]] = []
        self._inputs_store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.inputs")
        self._inputs_lock = asyncio.Lock()
        self.fade_keepers: dict[str, FadeKeeper] = {}
        self._fades_store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.fades")
        # Writes that set up the installation (addresses, groups, scenes, relays) go one at a time.
        self._config_lock = asyncio.Lock()
        # DALIrel4 settings, read after setup: bus -> address -> RelaySettings, firmware, unit id.
        self.relays: dict[str, dict[int, dict]] = {}
        self.relay_listeners: list[Callable[[], None]] = []
        # Relay pairs this integration put in blinds mode: bus -> first relay -> the second's
        # address, which no longer answers until the pair is back in standard mode.
        self._relays_store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.relays")
        self.relay_pairs: dict[str, dict[int, int]] = {}
        # DALImiw / DALImiwe motion-control settings: bus -> "address/instance" -> {"settings", "firmware", "filter", "scheme"}.
        self.motion: dict[str, dict[str, dict]] = {}
        self.motion_listeners: list[Callable[[], None]] = []
        self._motion_store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.motion")
        # Discovered DALItouch panels: bus -> panel_addr (int) -> TouchConfig dict.
        self.touch_panels: dict[str, dict[int, dict]] = {}
        self.touch_listeners: list[Callable[[], None]] = []
        self._touch_store = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.touch")
        self.touch_bridge: TouchBridge | None = None

    async def async_start(self) -> None:
        for name, port in self.entry.data[CONF_BUSES].items():
            bus = SerialBus(self.serial_port, name) if self.serial_port else Bus(self.host, int(port), name)
            self._unsubs.append(bus.add_power_listener(lambda _power, name=name: self._update_bus_device(name)))
            bus.start()
            self.buses[name] = bus
        self.inputs = await self._inputs_store.async_load() or {}
        pairs = (await self._relays_store.async_load() or {}).get("pairs", {})
        self.relay_pairs = {bus: {int(a): p for a, p in d.items()} for bus, d in pairs.items()}
        self.motion = await self._motion_store.async_load() or {}
        raw_touch = await self._touch_store.async_load() or {}
        self.touch_panels = {bus: {int(p): cfg for p, cfg in panels.items()} for bus, panels in raw_touch.items()}
        kept = await self._fades_store.async_load() or {}
        self.fade_keepers = {name: FadeKeeper(kept.get(name)) for name in self.buses}
        cached = await self._store.async_load() or {}
        for name, bus in self.buses.items():
            if name in cached:
                self.scans[name] = BusScan.from_json(json.dumps(cached[name]))
                continue
            try:
                self.scans[name] = await self._scan(name)
            except (LinkDown, NoReply) as err:  # the link broke during the scan: try again later
                await self.async_stop()
                raise ConfigEntryNotReady(f"{name}: scan interrupted: {err}") from err
        if any(name not in cached for name in self.buses):
            await self._save_scans()
        sweep = self.entry.options.get(CONF_SWEEP_PERIOD, DEFAULT_SWEEP_PERIOD)
        for name, bus in self.buses.items():
            state = BusState(bus, self.scans[name], sweep_period=sweep)
            self._unsubs.append(state.add_event_listener(self._fire))
            state.start()
            self.states[name] = state
        self.forwarder = Forwarder(self.buses)
        self.apply_forwarding()
        self.forwarder.start()
        self.touch_bridge = TouchBridge(self.hass, self)
        self.touch_bridge.start()
        self.apply_touch_bindings()
        for bus in self.buses.values():
            self._unsubs.append(bus.add_state_listener(self._relay_link))

    def apply_forwarding(self) -> None:
        """Load rules and the on/off switch from the entry options (no reconnect needed)."""
        options = self.entry.options
        self.forwarder.rules = RuleSet.from_dict(options.get(CONF_FORWARDING))
        self.forwarder.enabled = options.get(CONF_FORWARDING_ENABLED, False)
        _LOGGER.info("Forwarding %s, %d rules", "on" if self.forwarder.enabled else "off",
                     len(self.forwarder.rules.rules))

    def apply_touch_bindings(self) -> None:
        """Load DALItouch HA-entity bindings from the entry options (applied live)."""
        if self.touch_bridge:
            self.touch_bridge.apply(self.entry.options.get(CONF_TOUCH_BINDINGS))

    async def _scan(self, name: str) -> BusScan:
        bus = self.buses[name]
        try:
            await bus.wait_connected(CONNECT_TIMEOUT)
        except TimeoutError as err:
            await self.async_stop()
            where = self.host if self.serial_port else f"{self.host}:{bus.port}"
            raise ConfigEntryNotReady(f"{name}: no connection to {where}") from err
        devices = self.entry.data.get(CONF_SCAN_DEVICES, True)
        _LOGGER.info("%s: scanning (devices: %s), this takes about a minute", name, devices)
        scan = await scan_bus(bus, devices=devices)
        scan.bus = name
        _LOGGER.info("%s: %d control gear, %d control devices", name, len(scan.gear), len(scan.devices))
        return scan

    async def async_rescan(self) -> None:
        for name in self.buses:
            self.scans[name] = await self._scan(name)
        await self._save_scans()

    async def _save_scans(self) -> None:
        await self._store.async_save({n: json.loads(s.to_json()) for n, s in self.scans.items()})

    async def async_remove_store(self) -> None:
        await self._store.async_remove()
        await self._inputs_store.async_remove()
        await self._fades_store.async_remove()
        await self._relays_store.async_remove()
        await self._motion_store.async_remove()
        await self._touch_store.async_remove()

    def fade_writes(self, bus: str, address, members: list[int], transition: float | None) -> list:
        """Fade time writes to put before a command (fade.py, D25)."""
        writes = self.fade_keepers[bus].writes(self.states[bus].fades, address, members, transition)
        self._fades_store.async_delay_save(
            lambda: {n: k.to_dict() for n, k in self.fade_keepers.items()}, 1)
        return writes

    # --- push-button inputs (DALI4sw local functions, event filters) ------------------------

    def button_instances(self, bus: str | None = None, device: int | None = None) -> list[tuple[str, int, int]]:
        return [(name, d.address, i) for name, scan in self.scans.items() if bus in (None, name)
                for d in scan.devices if device in (None, d.address)
                for i, t in sorted(d.instance_types.items()) if t == INSTANCE_BUTTON]

    def input_info(self, bus: str, address: int, instance: int) -> dict:
        return self.inputs.get(bus, {}).get(f"{address}/{instance}", {})

    def _notify_inputs(self) -> None:
        for cb in list(self.input_listeners):
            cb()

    async def async_read_inputs(self, bus: str | None = None, device: int | None = None) -> dict[str, int]:
        """Read what each push-button input does by itself and its event filter (7-10 s per
        input through a gateway). Progress is kept if the link drops halfway."""
        found = {"inputs": 0, "dali4sw": 0}
        async with self._inputs_lock:
            try:
                for name, address, instance in self.button_instances(bus, device):
                    b = self.buses[name]
                    config = await dali4sw.read_input(b, address, instance)
                    event_filter = await dali4sw.query_event_filter(b, address, instance)
                    scheme = await dali4sw.query_event_scheme(b, address, instance)
                    self.inputs.setdefault(name, {})[f"{address}/{instance}"] = {
                        "config": config.to_dict() if config else None, "filter": event_filter,
                        "scheme": scheme}
                    found["inputs"] += 1
                    found["dali4sw"] += config is not None
                    self._notify_inputs()
            finally:
                await self._inputs_store.async_save(self.inputs)
        _LOGGER.info("Read %d push-button inputs, %d with a DALI4sw bank", found["inputs"], found["dali4sw"])
        return found

    async def async_set_event_filter(self, bus: str, address: int, instance: int, value: int,
                                     scheme: int | None = None) -> int | None:
        """Write an input's event filter (and, if given, its event scheme first); returns the
        filter read back."""
        async with self._inputs_lock:
            new = await self.buses[bus].send(dali4sw.set_event_filter(address, instance, value, scheme))
            info = self.inputs.setdefault(bus, {}).setdefault(f"{address}/{instance}", {})
            info["filter"] = new
            if scheme is not None:
                info["scheme"] = await dali4sw.query_event_scheme(self.buses[bus], address, instance)
            await self._inputs_store.async_save(self.inputs)
        self._notify_inputs()
        return new

    async def async_read_input_live(self, bus: str, address: int, instance: int) -> dict:
        """Read one push-button input's bank, event filter and scheme live and cache it."""
        b = self.buses[bus]
        async with self._inputs_lock:
            config = await dali4sw.read_input(b, address, instance)
            event_filter = await dali4sw.query_event_filter(b, address, instance)
            scheme = await dali4sw.query_event_scheme(b, address, instance)
            info = {"config": config.to_dict() if config else None, "filter": event_filter, "scheme": scheme}
            self.inputs.setdefault(bus, {})[f"{address}/{instance}"] = info
            await self._inputs_store.async_save(self.inputs)
        self._notify_inputs()
        return info

    async def async_write_input_preset(
        self, bus: str, address: int, instance: int, preset: str,
        target: str | None = None, scene: int | None = None, *, report_events: bool = True,
    ) -> dali4sw.InputConfig:
        """Write a DALI4sw preset to bank 4 + instance and update event reporting (D30)."""
        b = self.buses[bus]
        wanted = dali4sw.build_preset(instance, preset, target, scene)
        async with self._config_lock, self._inputs_lock:
            back = await dali4sw.write_input(b, address, wanted)
            if report_events:
                current_filter = await dali4sw.query_event_filter(b, address, instance) or 0
                current_scheme = await dali4sw.query_event_scheme(b, address, instance)
                want_filter = current_filter | dali4sw.presses_for(back)
                want_scheme = None if current_scheme == dali4sw.SCHEME_DEVICE_INSTANCE else dali4sw.SCHEME_DEVICE_INSTANCE
                new_filter = await b.send(dali4sw.set_event_filter(address, instance, want_filter, want_scheme))
            else:
                new_filter = await b.send(dali4sw.set_event_filter(address, instance, 0))
            new_scheme = await dali4sw.query_event_scheme(b, address, instance)
            self.inputs.setdefault(bus, {})[f"{address}/{instance}"] = {
                "config": back.to_dict(), "filter": new_filter, "scheme": new_scheme}
            await self._inputs_store.async_save(self.inputs)
        self._notify_inputs()
        return back

    # --- motion sensors (DALImiw / DALImiwe bank 4 motion control) --------------------------

    def motion_instances(self, bus: str | None = None, device: int | None = None) -> list[tuple[str, int, int]]:
        return [(name, d.address, i) for name, scan in self.scans.items() if bus in (None, name)
                for d in scan.devices if device in (None, d.address)
                for i, t in sorted(d.instance_types.items()) if t == INSTANCE_OCCUPANCY]

    def foxtron_motion_instances(self) -> list[tuple[str, int, int, str]]:
        """Occupancy instances on Foxtron DALImiw / DALImiwe units (for device config entities)."""
        return [(name, d.address, i, d.unit) for name, scan in self.scans.items()
                for d in scan.devices if d.unit in MOTION_UNITS
                for i, t in sorted(d.instance_types.items()) if t == INSTANCE_OCCUPANCY]

    def motion_info(self, bus: str, address: int, instance: int) -> dict:
        return self.motion.get(bus, {}).get(f"{address}/{instance}", {})

    def motion_settings(self, bus: str, address: int, instance: int) -> motion.MotionSettings | None:
        raw = self.motion_info(bus, address, instance).get("settings")
        return motion.MotionSettings.from_dict(raw) if raw else None

    def _notify_motion(self) -> None:
        for cb in list(self.motion_listeners):
            cb()

    async def async_load_motion(self, bus: str | None = None, device: int | None = None, *,
                                force: bool = False) -> int:
        """Read occupancy motion-control banks and event filters (queries only)."""
        count = 0
        changed = False
        for name, address, instance in self.motion_instances(bus, device):
            key = f"{address}/{instance}"
            if not force and key in self.motion.get(name, {}):
                continue
            b = self.buses[name]
            if not b.connected:
                continue
            try:
                settings = await motion.read_motion(b, address, instance)
                fw = await banks.firmware(b, banks.DEVICE, address)
                ev_filter = await dali4sw.query_event_filter(b, address, instance)
                scheme = await dali4sw.query_event_scheme(b, address, instance)
            except (LinkDown, NoReply) as err:
                _LOGGER.debug("%s cA%d IN%d: motion settings not read: %s", name, address, instance, err)
                continue
            self.motion.setdefault(name, {})[key] = {
                "settings": settings.to_dict() if settings else None,
                "firmware": fw, "filter": ev_filter, "scheme": scheme}
            count += 1
            changed = True
            self._notify_motion()
        if changed:
            await self._motion_store.async_save(self.motion)
        return count

    async def async_write_motion(
        self, bus: str, address: int, instance: int, settings: motion.MotionSettings, *,
        report_events: bool | None = None,
    ) -> motion.MotionSettings:
        """Write occupancy motion-control settings (and optionally event reporting) and read back."""
        b = self.buses[bus]
        async with self._config_lock:
            back = await motion.write_motion(b, address, settings)
            fw = await banks.firmware(b, banks.DEVICE, address)
            if report_events is not None:
                if report_events:
                    cur = await dali4sw.query_event_filter(b, address, instance) or 0
                    want = cur if (cur & (motion.REPORT_OCCUPANCY | motion.REPORT_MOVEMENT)) else motion.REPORT_OCCUPANCY
                    cur_scheme = await dali4sw.query_event_scheme(b, address, instance)
                    want_scheme = None if cur_scheme == dali4sw.SCHEME_DEVICE_INSTANCE else dali4sw.SCHEME_DEVICE_INSTANCE
                    ev_filter = await b.send(dali4sw.set_event_filter(address, instance, want, want_scheme))
                else:
                    ev_filter = await b.send(dali4sw.set_event_filter(address, instance, 0))
                scheme = await dali4sw.query_event_scheme(b, address, instance)
            else:
                info = self.motion_info(bus, address, instance)
                ev_filter, scheme = info.get("filter"), info.get("scheme")
            self.motion.setdefault(bus, {})[f"{address}/{instance}"] = {
                "settings": back.to_dict(), "firmware": fw, "filter": ev_filter, "scheme": scheme}
            await self._motion_store.async_save(self.motion)
        self._notify_motion()
        return back

    async def async_set_motion_field(self, bus: str, address: int, instance: int, field: str, value: Any) -> None:
        """Update one field of a DALImiw/DALImiwe occupancy bank (called by device config entities)."""
        b = self.buses[bus]
        current = await motion.read_motion(b, address, instance)
        if current is None:
            raise motion.MotionError(f"cA{address} IN{instance}: no Foxtron occupancy bank")
        if field == "mode":
            if value == "disabled":
                current.motion_control = False
                current.mode = motion.MODE_DISABLE
            elif value == "enabled":
                current.motion_control = True
                current.mode = motion.MODE_ENABLE
            elif value == "only_off":
                current.motion_control = True
                current.mode = motion.MODE_ENABLE_ONLY_OFF
            else:
                raise ValueError(f"unknown motion mode {value!r}")
        elif field == "luminaire_group":
            current.luminaire_group = None if value in (None, "none") else int(str(value).lstrip("Gg"))
        elif field == "led":
            current.led = {"auto": motion.LED_AUTO, "off": motion.LED_OFF, "on": motion.LED_ON}[value]
        elif field == "presence_level":
            current.presence_level = int(value)
        elif field == "absence_level":
            current.absence_level = int(value)
        elif field == "presence_time":
            current.presence_time = motion.presence_code(int(value))
        elif field == "absence_time":
            current.absence_time = motion.presence_code(int(value))
        elif field == "dead_time":
            current.dead_time = motion.dead_time_code(None if value is None else int(value))
        elif field == "sensitivity":
            current.sensitivity = int(value)
        else:
            raise ValueError(f"unknown motion field {field!r}")
        await self.async_write_motion(bus, address, instance, current)

    # --- DALItouch panels --------------------------------------------------------------------

    def _notify_touch(self) -> None:
        for cb in list(self.touch_listeners):
            cb()

    async def _save_touch(self) -> None:
        await self._touch_store.async_save(
            {bus: {str(p): cfg for p, cfg in panels.items()} for bus, panels in self.touch_panels.items()})

    async def async_find_touch_panels(self, bus: str | None = None, max_panel: int = 15) -> dict[str, list[int]]:
        """Probe DALItouch panels (0..max_panel) and read every panel that answers."""
        result: dict[str, list[int]] = {}
        new_found = False
        for name in [bus] if bus else list(self.buses):
            b = self.buses[name]
            async with self._config_lock:
                panels = await dalitouch.find_panels(b, range(max_panel + 1))
                result[name] = panels
                bus_panels = self.touch_panels.setdefault(name, {})
                for p in panels:
                    if p not in bus_panels:
                        new_found = True
                    try:
                        cfg = await dalitouch.read_config(b, p)
                    except dalitouch.TouchError as err:
                        _LOGGER.warning("%s DT%d: found panel but read failed: %s", name, p, err)
                        continue
                    bus_panels[p] = cfg.to_dict()
        await self._save_touch()
        self._notify_touch()
        if new_found:
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
        return result

    async def async_read_touch(self, bus: str, panel: int = 0, *,
                               save: bool = False, reload_if_new: bool = True) -> tuple[dalitouch.TouchConfig, str | None]:
        """Read a DALItouch panel's configuration live, cache it, and optionally save JSON to /config."""
        b = self.buses[bus]
        is_new = panel not in self.touch_panels.get(bus, {})
        async with self._config_lock:
            cfg = await dalitouch.read_config(b, panel)
        self.touch_panels.setdefault(bus, {})[panel] = cfg.to_dict()
        await self._save_touch()
        self._notify_touch()
        path_str: str | None = None
        if save:
            stamp = dt_util.now().strftime("%Y%m%d-%H%M%S")
            path = Path(self.hass.config.path(BACKUP_DIR)) / f"dalitouch-{bus}-p{panel}-{stamp}.json"
            text = json.dumps(cfg.to_dict(), ensure_ascii=False, indent=1) + "\n"
            await self.hass.async_add_executor_job(_write_text, path, text)
            path_str = str(path)
        if is_new and reload_if_new:
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
        return cfg, path_str

    async def async_write_touch(self, bus: str, panel: int, wanted: dalitouch.TouchConfig, *,
                                apply: bool = False) -> dict[str, Any]:
        """Dry-run (default) or write `wanted` to a DALItouch panel (D28).

        Always reads the panel first, saves a backup under /config/foxtron_dali/, validates block
        limits and computes the diff. When `apply=True`, checks firmware support, writes every block,
        reads back and compares."""
        wanted.blocks()  # validate screen/control/name limits before touching the bus
        b = self.buses[bus]
        stamp = dt_util.now().strftime("%Y%m%d-%H%M%S")
        backup_path = Path(self.hass.config.path(BACKUP_DIR)) / f"dalitouch-backup-{bus}-p{panel}-{stamp}.json"
        async with self._config_lock:
            current = await dalitouch.read_config(b, panel)
            text = json.dumps(current.to_dict(), ensure_ascii=False, indent=1) + "\n"
            await self.hass.async_add_executor_job(_write_text, backup_path, text)
            changes = dalitouch.diff(current, wanted)
            if not apply:
                return {
                    "dry_run": True,
                    "written": False,
                    "backup": str(backup_path),
                    "changes": changes,
                }
            if current.program_version and not support.can_write(
                    support.DALITOUCH, "DALItouch", current.program_version):
                raise dalitouch.TouchError(
                    f"DALItouch firmware {current.program_version} is not verified for writing")
            await dalitouch.write_config(b, wanted, panel)
            back = await dalitouch.read_config(b, panel)
        remaining = dalitouch.diff(wanted, back)
        self.touch_panels.setdefault(bus, {})[panel] = back.to_dict()
        await self._save_touch()
        self._notify_touch()
        return {
            "dry_run": False,
            "written": True,
            "backup": str(backup_path),
            "changes": changes,
            "verified": not remaining,
            "remaining_differences": remaining,
        }

    def free_virtual_address(self, bus: str) -> int | None:
        """Highest free short address (63 down to 0) on `bus` for a DALItouch -> HA channel.

        Skips gear addresses, silent relay-pair partners, existing HA entity bindings, and any
        short address already targeted by a control on a cached DALItouch panel on this bus."""
        used: set[int] = set()
        if scan := self.scans.get(bus):
            used.update(g.address for g in scan.gear)
        used.update(self.relay_pairs.get(bus, {}).values())
        for item in self.entry.options.get(CONF_TOUCH_BINDINGS, []):
            if item.get("bus") == bus and item.get("address") is not None:
                used.add(int(item["address"]))
        for cfg in self.touch_panels.get(bus, {}).values():
            for scr in cfg.get("screens", []):
                for ctrl in scr.get("controls", []):
                    t = str(ctrl.get("target", "")).upper()
                    if t.startswith("A") and t[1:].isdigit():
                        used.add(int(t[1:]))
        return next((a for a in range(63, -1, -1) if a not in used), None)

    async def async_identify_unit(self, bus: str, kind: str, address: int, *,
                                  blinks: int = 3, pause: float = 0.4) -> None:
        """Blink a light (not relays) or trigger IDENTIFY DEVICE on a control device."""
        b = self.buses[bus]
        if kind == commission.DEVICE:
            await b.send(IdentifyDevice(DeviceShort(address)))
            return
        g = next((x for x in self.scans[bus].gear if x.address == address), None)
        if g and DT_RELAY in g.device_types:
            raise ValueError(f"{bus} A{address} is a relay; identify is skipped for safety")
        a = GearShort(address)
        r = await b.send(QueryActualLevel(a))
        level = r.raw_value.as_integer if r is not None and r.raw_value is not None else None
        if level is None or level > 254:
            level = self.states[bus].levels.get(address)
        for _ in range(blinks):
            await b.send(Off(a) if level else RecallMaxLevel(a))
            await asyncio.sleep(pause)
            await b.send(RecallMaxLevel(a) if level else Off(a))
            await asyncio.sleep(pause)
        await b.send(DAPC(a, level) if level else Off(a))

    async def async_add_touch_entity(
        self, bus: str, panel: int, screen: int, entity_id: str, *,
        kind: str = "auto", name: str | None = None, address: int | None = None,
        icon: int = 255, min_value: float | None = None, max_value: float | None = None,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Dry-run (default) or add a DALItouch control bound to an HA entity."""
        cfg, _ = await self.async_read_touch(bus, panel, reload_if_new=False)
        if not 0 <= screen < len(cfg.screens):
            raise ValueError(f"panel DT{panel} has {len(cfg.screens)} screens (0-{len(cfg.screens) - 1})")
        if len(cfg.screens[screen].controls) >= dalitouch.MAX_CONTROLS:
            raise ValueError(f"screen {screen + 1} already has the maximum of {dalitouch.MAX_CONTROLS} controls")
        if address is None:
            address = self.free_virtual_address(bus)
            if address is None:
                raise ValueError(f"no free virtual DALI short address on {bus}")
        if any(g.address == address for g in self.scans[bus].gear):
            raise ValueError(f"{bus} A{address} is already used by a real light or relay")
        resolved_kind = default_kind_for(entity_id) if kind == "auto" else kind
        state = self.hass.states.get(entity_id)
        raw_name = (name or "").strip() or (
            (state.attributes.get("friendly_name") if state else None) or entity_id.split(".", 1)[-1]
        )
        encoded = raw_name.encode("utf-8")
        label = encoded[:dalitouch.NAME_BYTES - 1].decode("utf-8", "ignore").rstrip() if len(encoded) >= dalitouch.NAME_BYTES else raw_name
        wanted = dalitouch.TouchConfig.from_dict(cfg.to_dict())
        wanted.screens[screen].controls.append(dalitouch.Control(
            name=label, function=panel_function_for(resolved_kind), target=f"A{address}", icon=icon,
        ))
        binding = TouchBinding(
            id=f"{bus}_DT{panel}_A{address}", bus=bus, panel=panel, address=address,
            entity_id=entity_id, kind=resolved_kind, name=label,
            min_value=min_value, max_value=max_value,
        )
        res = await self.async_write_touch(bus, panel, wanted, apply=apply)
        if apply:
            bindings = [item for item in self.entry.options.get(CONF_TOUCH_BINDINGS, [])
                        if not (item.get("bus") == bus and int(item.get("address", -1)) == address)]
            bindings.append(binding.to_dict())
            self.hass.config_entries.async_update_entry(
                self.entry, options={**self.entry.options, CONF_TOUCH_BINDINGS: bindings})
        return {**res, "binding": binding.to_dict()}

    async def async_remove_touch_binding(
        self, binding_id: str, *, remove_from_panel: bool = False,
    ) -> dict[str, Any]:
        """Remove an HA-entity panel binding and optionally delete the control from the panel."""
        bindings = list(self.entry.options.get(CONF_TOUCH_BINDINGS, []))
        target = next((x for x in bindings if x.get("id") == binding_id), None)
        if target is None:
            raise ValueError(f"unknown binding {binding_id!r}")
        panel_res = None
        if remove_from_panel:
            bus, panel, addr = target["bus"], int(target.get("panel", 0)), int(target["address"])
            cfg, _ = await self.async_read_touch(bus, panel, reload_if_new=False)
            t_str = f"A{addr}"
            for scr in cfg.screens:
                scr.controls = [c for c in scr.controls if c.target.upper() != t_str]
            panel_res = await self.async_write_touch(bus, panel, cfg, apply=True)
        remaining = [x for x in bindings if x.get("id") != binding_id]
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_TOUCH_BINDINGS: remaining})
        return {"removed": target, "panel": panel_res}

    def device_label(self, bus: str, address: int) -> str:
        """'cA12' plus unit name and device name in HA, for choices in the options flow."""
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, f"{self.uid}_{bus}_cA{address}"), self.entry.entry_id)
        name = (device.name_by_user or device.name) if device else None
        unit = self._unit(bus, address, device=True)
        parts = [f"cA{address}"]
        if name and name != f"{bus} cA{address}":
            parts.append(name)
        if unit and (not name or unit not in name):
            parts.append(f"({unit})")
        return " – ".join(parts[:2]) + (f" {parts[2]}" if len(parts) > 2 else "")

    def touch_device(self, bus: str, panel: int) -> DeviceInfo:
        cfg = self.touch_panels.get(bus, {}).get(panel, {})
        ver = cfg.get("program_version")
        extra = {"sw_version": ver} if ver else {}
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.uid}_{bus}_DT{panel}")},
            name=f"{bus} DALItouch {panel}",
            manufacturer="Foxtron",
            model="DALItouch",
            **extra,
        )

    # --- setting up the installation (D29-D31) -----------------------------------------------

    def _put(self, bus: str, unit) -> None:
        """Put a freshly scanned gear or device into the cached scan, replacing its address."""
        scan = self.scans[bus]
        attr = "devices" if hasattr(unit, "instance_types") else "gear"
        units = [u for u in getattr(scan, attr) if u.address != unit.address] + [unit]
        setattr(scan, attr, sorted(units, key=lambda u: u.address))

    async def async_commission(self, bus: str, kind: str,
                               progress: Callable[[commission.Found], None] | None = None) -> list[commission.Found]:
        """Give the bus's unaddressed gear (or control devices) free short addresses and scan only
        them (D29). The caller reloads the entry for their entities."""
        b = self.buses[bus]
        async with self._config_lock:
            try:
                found = await commission.commission(b, kind, progress=progress)
                for f in found:
                    if f.address is None or not f.verified:
                        continue
                    unit = await (scan_gear(b, f.address) if kind == commission.GEAR else scan_device(b, f.address))
                    if unit:
                        self._put(bus, unit)
            finally:
                await self._save_scans()
        _LOGGER.info("%s: commissioning %s found %s", bus, kind, [(f.address, f.verified) for f in found])
        return found

    async def async_move_address(self, bus: str, kind: str, old: int, new: int) -> None:
        """Move one unit to another short address. Its entities and device follow it (unique IDs
        and device identifiers are rewritten), so names, areas and automations stay; where the
        new address already has entities (a replaced unit going back to its old address), those
        stay instead and the moving unit's are removed."""
        b = self.buses[bus]
        async with self._config_lock:
            await commission.move_address(b, kind, old, new)
            unit = await (scan_gear(b, new) if kind == commission.GEAR else scan_device(b, new))
            scan = self.scans[bus]
            if kind == commission.GEAR:
                scan.gear = [g for g in scan.gear if g.address != old]
            else:
                scan.devices = [d for d in scan.devices if d.address != old]
                if inputs := self.inputs.get(bus):
                    for key in [k for k in inputs if k.split("/")[0] == str(old)]:
                        inputs[f"{new}/{key.split('/')[1]}"] = inputs.pop(key)
                    await self._inputs_store.async_save(self.inputs)
                if mot := self.motion.get(bus):
                    for key in [k for k in mot if k.split("/")[0] == str(old)]:
                        mot[f"{new}/{key.split('/')[1]}"] = mot.pop(key)
                    await self._motion_store.async_save(self.motion)
            if unit:
                self._put(bus, unit)
            await self._save_scans()
        self._follow_address(bus, kind, old, new)
        if kind == commission.GEAR and any(c["bus"] == bus and c["address"] == old
                                           for c in self.entry.options.get(CONF_BLINDS, [])):
            blinds = [{**c, "address": new} if c["bus"] == bus and c["address"] == old else c
                      for c in self.entry.options[CONF_BLINDS]]
            self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, CONF_BLINDS: blinds})

    def _follow_address(self, bus: str, kind: str, old: int, new: int) -> None:
        tag = "A" if kind == commission.GEAR else "cA"
        old_id, new_id = f"{self.uid}_{bus}_{tag}{old}", f"{self.uid}_{bus}_{tag}{new}"
        ents, devs = er.async_get(self.hass), dr.async_get(self.hass)
        target = devs.async_get_device_by_identifier((DOMAIN, new_id), self.entry.entry_id)
        moving = devs.async_get_device_by_identifier((DOMAIN, old_id), self.entry.entry_id)
        for e in er.async_entries_for_config_entry(ents, self.entry.entry_id):
            if e.unique_id == old_id or e.unique_id.startswith(old_id + "_"):
                unique_id = new_id + e.unique_id[len(old_id):]
                if ents.async_get_entity_id(e.domain, DOMAIN, unique_id):
                    ents.async_remove(e.entity_id)
                elif target:
                    ents.async_update_entity(e.entity_id, new_unique_id=unique_id, device_id=target.id)
                else:
                    ents.async_update_entity(e.entity_id, new_unique_id=unique_id)
        if moving and target:
            devs.async_remove_device(moving.id)
        elif moving:
            devs.async_update_device(moving.id, new_identifiers={(DOMAIN, new_id)})

    async def async_set_group_members(self, bus: str, group: int, members: set[int]) -> int:
        """Make exactly `members` the gear of `group`; returns how many gear changed."""
        b, changed = self.buses[bus], 0
        async with self._config_lock:
            try:
                for g in self.scans[bus].gear:
                    want = set(g.groups) | {group} if g.address in members else set(g.groups) - {group}
                    if want != set(g.groups):
                        await gearconfig.set_groups(b, g.address, want)
                        g.groups = sorted(want)
                        changed += 1
            finally:
                await self._save_scans()
        return changed

    async def async_store_scene(self, bus: str, scene: int, addresses: list[int]) -> None:
        """Store each gear's current level (and colour) as its level in `scene`."""
        b = self.buses[bus]
        gear = {g.address: g for g in self.scans[bus].gear}
        async with self._config_lock:
            try:
                for a in addresses:
                    g = gear[a]
                    g.scenes[scene] = await gearconfig.store_current(
                        b, a, scene, g.colour_features if g.is_colour else None)
            finally:
                await self._save_scans()

    async def async_remove_from_scene(self, bus: str, scene: int, addresses: list[int]) -> None:
        b = self.buses[bus]
        gear = {g.address: g for g in self.scans[bus].gear}
        async with self._config_lock:
            try:
                for a in addresses:
                    await gearconfig.remove_from_scene(b, a, scene)
                    gear[a].scenes.pop(scene, None)
            finally:
                await self._save_scans()

    def relay_addresses(self) -> list[tuple[str, int]]:
        return [(bus, g.address) for bus, scan in self.scans.items() for g in scan.gear
                if DT_RELAY in g.device_types and g.unit == RELAY_UNIT]

    def paired(self, bus: str, address: int) -> bool:
        """The second relay of a pair in blinds mode: it does not answer."""
        return address in self.relay_pairs.get(bus, {}).values()

    async def async_load_relays(self) -> None:
        """Read the DALIrel4 settings (queries only); a bus that is down is read when it is back."""
        for bus, address in self.relay_addresses():
            if address in self.relays.get(bus, {}) or not self.buses[bus].connected or self.paired(bus, address):
                continue
            b = self.buses[bus]
            try:
                settings = await relays.read_relay(b, address)
                firmware = await banks.firmware(b, banks.GEAR, address)
                unit_id = await banks.identification(b, banks.GEAR, address)
            except (LinkDown, NoReply) as err:
                _LOGGER.debug("%s A%d: relay settings not read: %s", bus, address, err)
                continue
            self.relays.setdefault(bus, {})[address] = {"settings": settings, "firmware": firmware, "unit_id": unit_id}
            self._notify_relays()

    def _relay_partner(self, bus: str, address: int) -> int | None:
        """The pair's second relay: same unit (bank 0 identification number), position xor 1."""
        me = self.relays.get(bus, {}).get(address)
        if not me or me["settings"].position is None or not me.get("unit_id"):
            return None
        want = relays.partner_position(me["settings"].position)
        return next((a for a, r in self.relays[bus].items() if a != address
                     and r.get("unit_id") == me["unit_id"] and r["settings"].position == want), None)

    @callback
    def _relay_link(self, up: bool) -> None:
        if up and self.relay_addresses():
            self.entry.async_create_background_task(self.hass, self.async_load_relays(), "foxtron_dali relays")
        if up and self.motion_instances():
            self.entry.async_create_background_task(self.hass, self.async_load_motion(), "foxtron_dali motion")

    def _notify_relays(self) -> None:
        for cb in list(self.relay_listeners):
            cb()

    async def async_set_relay(self, bus: str, address: int, field: str, value: int | None) -> None:
        """Write the mode, run time or safe delay of a DALIrel4 relay and read it back."""
        if field == "mode":
            await self._set_relay_mode(bus, address, value)
            return
        b = self.buses[bus]
        setter = {"run_time": relays.set_run_time, "safe_delay": relays.set_safe_delay}[field]
        async with self._config_lock:
            await setter(b, address, value)
            settings = await relays.read_relay(b, address)
        self.relays.setdefault(bus, {}).setdefault(address, {})["settings"] = settings
        self._notify_relays()

    async def _set_relay_mode(self, bus: str, address: int, mode: int) -> None:
        """Blinds mode silences the pair's second relay; its address is kept (store) so standard
        mode can give it back. A pair put in blinds mode elsewhere has no stored address: the
        second relay then gets the next address if free, else the lowest free one."""
        b = self.buses[bus]
        pairs = self.relay_pairs.setdefault(bus, {})
        new_address = False
        async with self._config_lock:
            await relays.check(b, address, support.RELAY_MODE)
            if mode == relays.BLINDS:
                partner = self._relay_partner(bus, address)
                if partner is None:
                    raise relays.RelayError(f"A{address}: the pair's second relay was not found on {bus}")
                await relays.set_mode(b, address, mode, partner=partner, checked=True)
                pairs[address] = partner
                self.relays[bus].pop(partner, None)
            else:
                partner = pairs.get(address)
                if partner is None:
                    new_address = True
                    nxt = address + 1
                    partner = nxt if nxt < 64 and not await commission.present(b, commission.GEAR, nxt) else \
                        next(iter(await commission.free_addresses(b, commission.GEAR)), None)
                await relays.set_mode(b, address, mode, partner=partner, checked=True)
                pairs.pop(address, None)
            await self._relays_store.async_save(
                {"pairs": {n: {str(a): p for a, p in d.items()} for n, d in self.relay_pairs.items()}})
            self.relays[bus][address]["settings"] = await relays.read_relay(b, address)
            known = any(g.address == partner for g in self.scans[bus].gear)
            if mode == relays.STANDARD and not known and (unit := await scan_gear(b, partner)):
                self._put(bus, unit)
                await self._save_scans()
        self._notify_relays()
        if mode == relays.STANDARD:
            if known:
                await self.async_load_relays()
            else:  # entities for an address the integration has not seen
                self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
            if new_address:
                persistent_notification.async_create(
                    self.hass, f"{bus} A{address} is in standard mode again. The second relay of its pair "
                    f"came back without an address and now has A{partner}.",
                    title="Foxtron DALI", notification_id=f"{DOMAIN}_relay_{bus}_{partner}")

    async def async_export_config(self, bus: str | None = None) -> list[str]:
        """A backup of each bus (or one) as JSON under HA's config directory (D31); returns the
        paths. Queries only; minutes per bus with many push-button units."""
        stamp = dt_util.now().strftime("%Y%m%d-%H%M%S")
        folder = Path(self.hass.config.path(BACKUP_DIR))
        paths = []
        for name in [bus] if bus else list(self.buses):
            async with self._config_lock:
                snap = await backup.snapshot(self.buses[name], self.scans[name])
            path = folder / f"backup-{slugify(self.entry.title)}-{name}-{stamp}.json"
            await self.hass.async_add_executor_job(_write_text, path, backup.dumps(snap))
            _LOGGER.info("%s: configuration backup written to %s", name, path)
            paths.append(str(path))
        return paths

    def gear_label(self, bus: str, address: int) -> str:
        """"A12" plus the device's name in HA, for choices in the options flow."""
        device = dr.async_get(self.hass).async_get_device_by_identifier(
            (DOMAIN, f"{self.uid}_{bus}_A{address}"), self.entry.entry_id)
        name = (device.name_by_user or device.name) if device else None
        return f"A{address} – {name}" if name and name != f"{bus} A{address}" else f"A{address}"

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self.touch_bridge:
            await self.touch_bridge.stop()
        if self.forwarder:
            await self.forwarder.stop()
        for state in self.states.values():
            await state.stop()
        for bus in self.buses.values():
            await bus.stop()

    # --- HA events ---------------------------------------------------------------------------

    @callback
    def _fire(self, ev: Any) -> None:
        if isinstance(ev, BusCommand):
            cmd = ev.command
            dest = getattr(cmd, "destination", None)
            self.hass.bus.async_fire(EVENT_COMMAND, {
                "bus": ev.bus,
                "command": type(cmd).__name__,
                "target": _target_name(dest),
                "param": getattr(cmd, "param", None),
                "power": getattr(cmd, "power", None),
                "frame": cmd.frame.as_integer,
                "bits": len(cmd.frame),
                "ours": ev.ours,
            })
        elif isinstance(ev, DeviceEvent):
            self.hass.bus.async_fire(EVENT_INPUT, {
                "bus": ev.bus,
                "device": ev.short_address,
                "instance": ev.instance_number,
                "event": event_type(ev.event),
                "code": ev.event.frame.as_integer & 0x3FF,  # raw event info (FOXsoft EventNum)
                **_event_data(ev.event),
            })
        elif isinstance(ev, AbsoluteInput):
            self.hass.bus.async_fire(EVENT_INPUT, {
                "bus": ev.bus,
                "device": ev.short_address,
                "instance": ev.instance_number,
                "event": "value",
                "value": ev.value,
            })

    # --- device registry ---------------------------------------------------------------------
    # DeviceInfo carries no via_device: HA rejects that (deprecated) when it re-adds an entity
    # after an entity ID change. The bus -> hub and device -> bus links are set here instead.

    def link_devices(self) -> None:
        reg = dr.async_get(self.hass)
        devices = dr.async_entries_for_config_entry(reg, self.entry.entry_id)
        by_ident = {i[1]: d for d in devices for i in d.identifiers if i[0] == DOMAIN}
        for ident, device in by_ident.items():
            if ident == self.uid:
                continue
            bus = ident[len(self.uid) + 1:].split("_")[0]
            parent = by_ident.get(self.uid if ident == f"{self.uid}_{bus}" else f"{self.uid}_{bus}")
            if parent and device.via_device_id != parent.id:
                reg.async_update_device(device.id, via_device_id=parent.id)


    def hub_device(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.uid)},
            name="DALI",
            manufacturer="Foxtron",
            model=f"Serial converter {self.host}" if self.serial_port else f"Converter / gateway {self.host}",
        )

    def _converter_info(self, bus: str) -> dict[str, str]:
        """The serial number and versions the converter has reported for this bus; a DALIusb
        has only a firmware version."""
        c = self.buses[bus].info
        info = {"serial_number": None if c.serial is None else str(c.serial),
                "sw_version": c.firmware, "hw_version": c.hardware}
        return {k: v for k, v in info.items() if v is not None}

    def bus_device(self, bus: str) -> DeviceInfo:
        # Built in one call: HA 2026.11's DeviceInfo is no longer a plain dict.
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.uid}_{bus}")},
            name=f"DALI {bus}",
            manufacturer="Foxtron",
            model="DALI bus",
            **self._converter_info(bus),
        )

    @callback
    def _update_bus_device(self, bus: str) -> None:
        """Put the serial number and versions the converter reports for this bus (a DALI2net has
        one per port) on the bus device once they are known; they arrive just before the first
        bus power answer."""
        known = self._converter_info(bus)
        if not known:
            return
        reg = dr.async_get(self.hass)
        device = reg.async_get_device_by_identifier((DOMAIN, f"{self.uid}_{bus}"), self.entry.entry_id)
        if device and any(getattr(device, k) != v for k, v in known.items()):
            reg.async_update_device(device.id, **known)

    def _unit(self, bus: str, address: int, *, device: bool) -> str | None:
        """The Foxtron unit name the scan read from bank 2 ("DALIpwm15"), or None."""
        scan = self.scans.get(bus)
        units = (scan.devices if device else scan.gear) if scan else []
        return next((u.unit for u in units if u.address == address), None)

    def gear_device(self, bus: str, address: int, model: str) -> DeviceInfo:
        # Every platform builds this for the same device, so the model comes from the scan,
        # not from the caller, whenever the unit told it.
        unit = self._unit(bus, address, device=False)
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.uid}_{bus}_A{address}")},
            name=f"{bus} A{address}",
            manufacturer="Foxtron" if unit else "DALI",
            model=unit or model,
        )

    def control_device(self, bus: str, address: int) -> DeviceInfo:
        unit = self._unit(bus, address, device=True)
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.uid}_{bus}_cA{address}")},
            name=f"{bus} cA{address}",
            manufacturer="Foxtron" if unit else "DALI",
            model=unit or "Control device",
        )


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _target_name(dest) -> str | None:
    if isinstance(dest, GearShort):
        return f"A{dest.address}"
    if isinstance(dest, GearGroup):
        return f"G{dest.group}"
    if isinstance(dest, GearBroadcast):
        return "broadcast"
    return None if dest is None else str(dest)


def event_type(event) -> str:
    """python-dali event class -> snake_case HA event type (ShortPress -> short_press)."""
    name = type(event).__name__
    if name == "OccupancyEvent":
        return "occupancy"
    return "".join(f"_{c.lower()}" if c.isupper() else c for c in name).lstrip("_")


def _event_data(event) -> dict[str, Any]:
    if type(event).__name__ == "OccupancyEvent":
        return {"occupied": event.occupied, "movement": event.movement, "repeat": event.repeat}
    return {}
