"""Buttons: identify a light (blink it) or a control device, read a control device's
push-button settings, export a configuration backup of a bus."""
from __future__ import annotations

import asyncio
import logging

from dali.address import DeviceShort, GearShort
from dali.device.general import IdentifyDevice
from dali.gear.general import DAPC, Off, QueryActualLevel, RecallMaxLevel

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DT_RELAY
from .entity import FoxtronEntity, gear_model
from foxdali import LinkDown, NoReply, dalitouch
from .hub import FoxtronHub

_LOGGER = logging.getLogger(__name__)

BLINKS = 3
BLINK_SECONDS = 0.4


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    entities: list[ButtonEntity] = [
        # Not relays: they may drive a blind motor or a fan.
        DaliIdentify(hub, bus, g.address, gear_model(g.device_types))
        for bus, scan in hub.scans.items() for g in scan.gear if DT_RELAY not in g.device_types]
    entities += [DaliReadInputs(hub, bus, a) for bus, a in sorted({(b, a) for b, a, _ in hub.button_instances()})]
    entities += [DaliReadMotion(hub, bus, a) for bus, a in sorted({(b, a) for b, a, _ in hub.motion_instances()})]
    entities += [DaliIdentifyDevice(hub, bus, d.address) for bus, scan in hub.scans.items() for d in scan.devices]
    entities += [
        DaliTouchRead(hub, bus, panel)
        for bus, panels in hub.touch_panels.items() for panel in sorted(panels)
    ]
    entities += [DaliExportConfig(hub, bus) for bus in hub.buses]
    async_add_entities(entities)


class DaliIdentify(FoxtronEntity, ButtonEntity):
    """Blinks the light between off and max level, then puts its level back. OFF and RECALL MAX
    LEVEL do not fade, so it blinks whatever fade time the light has."""
    _attr_device_class = ButtonDeviceClass.IDENTIFY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: FoxtronHub, bus: str, address: int, model: str) -> None:
        super().__init__(hub, bus)
        self.address = address
        self._attr_unique_id = f"{hub.uid}_{bus}_A{address}_identify"
        self._attr_device_info = hub.gear_device(bus, address, model)

    async def async_press(self) -> None:
        a = GearShort(self.address)
        try:
            r = await self.bus.send(QueryActualLevel(a))
            level = r.raw_value.as_integer if r is not None and r.raw_value is not None else None
            if level is None or level > 254:  # no answer, or MASK while the lamp has failed
                level = self.state_.levels.get(self.address)
            for _ in range(BLINKS):
                await self.bus.send(Off(a) if level else RecallMaxLevel(a))
                await asyncio.sleep(BLINK_SECONDS)
                await self.bus.send(RecallMaxLevel(a) if level else Off(a))
                await asyncio.sleep(BLINK_SECONDS)
            await self.bus.send(DAPC(a, level) if level else Off(a))
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err


class DaliReadInputs(FoxtronEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "read_inputs"

    def __init__(self, hub: FoxtronHub, bus: str, address: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}_read_inputs"
        self._attr_device_info = hub.control_device(bus, address)

    async def async_press(self) -> None:
        try:
            await self.hub.async_read_inputs(self.bus_name, self.address)
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err


class DaliReadMotion(FoxtronEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "read_motion"

    def __init__(self, hub: FoxtronHub, bus: str, address: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}_read_motion"
        self._attr_device_info = hub.control_device(bus, address)

    async def async_press(self) -> None:
        try:
            await self.hub.async_load_motion(self.bus_name, self.address, force=True)
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err


class DaliTouchRead(FoxtronEntity, ButtonEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "touch_read"

    def __init__(self, hub: FoxtronHub, bus: str, panel: int) -> None:
        super().__init__(hub, bus)
        self.panel = panel
        self._attr_unique_id = f"{hub.uid}_{bus}_DT{panel}_read"
        self._attr_device_info = hub.touch_device(bus, panel)

    async def async_press(self) -> None:
        try:
            await self.hub.async_read_touch(self.bus_name, self.panel)
        except (dalitouch.TouchError, LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err


class DaliIdentifyDevice(FoxtronEntity, ButtonEntity):
    """IDENTIFY DEVICE (IEC 62386-103): the unit shows itself for about 10 s, in its own way
    (what a Foxtron unit does is not documented)."""
    _attr_device_class = ButtonDeviceClass.IDENTIFY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: FoxtronHub, bus: str, address: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}_identify"
        self._attr_device_info = hub.control_device(bus, address)

    async def async_press(self) -> None:
        try:
            await self.bus.send(IdentifyDevice(DeviceShort(self.address)))
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err


class DaliExportConfig(FoxtronEntity, ButtonEntity):
    """Writes a backup of the bus (D31) in the background; a notification says where."""
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "export_config"

    def __init__(self, hub: FoxtronHub, bus: str) -> None:
        super().__init__(hub, bus)
        self._attr_unique_id = f"{hub.uid}_{bus}_export_config"
        self._attr_device_info = hub.bus_device(bus)
        self._task: asyncio.Task | None = None

    async def async_press(self) -> None:
        if self._task and not self._task.done():
            raise HomeAssistantError(f"{self.bus_name}: a backup is already being written")
        self._task = self.hub.entry.async_create_background_task(self.hass, self._export(), "foxtron_dali backup")

    async def _export(self) -> None:
        nid = f"foxtron_dali_backup_{self.hub.uid}_{self.bus_name}"
        try:
            paths = await self.hub.async_export_config(self.bus_name)
        except (LinkDown, NoReply, OSError) as err:
            _LOGGER.warning("%s: backup failed: %s", self.bus_name, err)
            persistent_notification.async_create(
                self.hass, f"DALI {self.bus_name}: the backup failed: {err}", "Foxtron DALI", nid)
            return
        persistent_notification.async_create(
            self.hass, f"DALI {self.bus_name}: configuration saved to `{paths[0]}`.", "Foxtron DALI", nid)
