"""Occupancy sensors (IEC 62386-303 instances), from their bus events; bus link and power state."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import INSTANCE_OCCUPANCY
from .entity import FoxtronEntity
from foxdali import wire
from foxdali.monitor import DeviceEvent
from .hub import FoxtronHub


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    async_add_entities([
        *(DaliBusConnection(hub, bus) for bus in hub.buses),
        *(DaliBusPower(hub, bus) for bus in hub.buses),
        *(DaliOccupancy(hub, bus, d.address, i)
          for bus, scan in hub.scans.items()
          for d in scan.devices
          for i, t in d.instance_types.items()
          if t == INSTANCE_OCCUPANCY),
    ])


class DaliBusConnection(FoxtronEntity, BinarySensorEntity):
    """Whether the bus link (converter or gateway port) is up; the one entity that stays available
    while it is down."""
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hub: FoxtronHub, bus: str) -> None:
        super().__init__(hub, bus)
        self._attr_unique_id = f"{hub.uid}_{bus}_connection"
        self._attr_device_info = hub.bus_device(bus)

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool:
        return self.bus.connected


POWER_STATES = {wire.POWER_OK: "ok", wire.POWER_LOST: "lost", wire.POWER_MAINS: "mains",
                wire.POWER_BAD_SUPPLY: "bad_supply"}


class DaliBusPower(FoxtronEntity, BinarySensorEntity):
    """On when the converter reports a bus power problem: no voltage or a short, mains on the bus,
    or a supply that cannot power a DALI bus. Unknown until the converter answers."""
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "bus_power"

    def __init__(self, hub: FoxtronHub, bus: str) -> None:
        super().__init__(hub, bus)
        self._attr_unique_id = f"{hub.uid}_{bus}_power"
        self._attr_device_info = hub.bus_device(bus)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.bus.add_power_listener(lambda _power: self.async_write_ha_state()))

    @property
    def is_on(self) -> bool | None:
        return None if self.bus.power is None else self.bus.power != wire.POWER_OK

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        return None if self.bus.power is None else {"power_state": POWER_STATES[self.bus.power]}


class DaliOccupancy(FoxtronEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY

    def __init__(self, hub: FoxtronHub, bus: str, address: int, instance: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self.instance = instance
        self._attr_translation_key = "motion" if instance == 0 else "motion_instance"
        self._attr_translation_placeholders = {"instance": str(instance)}
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}_i{instance}"
        self._attr_device_info = hub.control_device(bus, address)
        self._attr_is_on = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.state_.add_event_listener(self._event))

    @callback
    def _event(self, ev) -> None:
        if (isinstance(ev, DeviceEvent) and ev.short_address == self.address
                and ev.instance_number == self.instance and hasattr(ev.event, "occupied")):
            self._attr_is_on = ev.event.occupied
            self._attr_extra_state_attributes = {"movement": ev.event.movement}
            self.async_write_ha_state()
