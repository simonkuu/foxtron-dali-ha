"""Push buttons: one event entity per button instance (IEC 62386-301), fired by any press."""
from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import INSTANCE_BUTTON
from .entity import FoxtronEntity
from foxdali.monitor import DeviceEvent
from .hub import FoxtronHub, event_type

BUTTON_EVENTS = [
    "short_press",
    "double_press",
    "long_press_start",
    "long_press_repeat",
    "long_press_stop",
    "button_pressed",
    "button_released",
    "button_stuck",
    "button_free",
]


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    async_add_entities(
        DaliButton(hub, bus, d.address, i)
        for bus, scan in hub.scans.items()
        for d in scan.devices
        for i, t in d.instance_types.items()
        if t == INSTANCE_BUTTON
    )


class DaliButton(FoxtronEntity, EventEntity):
    _attr_device_class = EventDeviceClass.BUTTON
    _attr_event_types = BUTTON_EVENTS
    _attr_translation_key = "input"

    def __init__(self, hub: FoxtronHub, bus: str, address: int, instance: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self.instance = instance
        self._attr_translation_placeholders = {"input": str(instance)}
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}_i{instance}"
        self._attr_device_info = hub.control_device(bus, address)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.state_.add_event_listener(self._event))

    @callback
    def _event(self, ev) -> None:
        if isinstance(ev, DeviceEvent) and ev.short_address == self.address and ev.instance_number == self.instance:
            kind = event_type(ev.event)
            if kind in BUTTON_EVENTS:
                self._trigger_event(kind)
                self.async_write_ha_state()
