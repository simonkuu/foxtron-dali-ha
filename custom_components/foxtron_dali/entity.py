"""Base entity: availability follows the bus link (design decision D10)."""
from __future__ import annotations

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import Entity

from foxdali import LinkDown, NoReply
from foxdali.banks import BankWriteError
from foxdali.motion import MotionError, MotionSettings
from foxdali.relays import RelayError, RelaySettings
from .hub import FoxtronHub


class FoxtronEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: FoxtronHub, bus: str) -> None:
        self.hub = hub
        self.bus_name = bus
        self.bus = hub.buses[bus]
        self.state_ = hub.states[bus]

    @property
    def available(self) -> bool:
        return self.bus.connected

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.bus.add_state_listener(self._link_changed))

    @callback
    def _link_changed(self, up: bool) -> None:
        self.async_write_ha_state()


class RelaySetting(FoxtronEntity):
    """A DALIrel4 setting (number.py, select.py): the hub reads them after setup; a write is
    refused for units and firmware the library has not verified (D30)."""
    field = ""

    def __init__(self, hub: FoxtronHub, bus: str, address: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self._attr_unique_id = f"{hub.uid}_{bus}_A{address}_{self.field}"
        self._attr_device_info = hub.gear_device(bus, address, "Relay (DT7)")

    @property
    def settings(self) -> RelaySettings | None:
        return self.hub.relays.get(self.bus_name, {}).get(self.address, {}).get("settings")

    @property
    def available(self) -> bool:
        return super().available and self.settings is not None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.hub.relay_listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.hub.relay_listeners.remove(self.async_write_ha_state))

    async def write(self, value: int | None) -> None:
        try:
            await self.hub.async_set_relay(self.bus_name, self.address, self.field, value)
        except (RelayError, BankWriteError, LinkDown, NoReply) as err:
            raise HomeAssistantError(f"{self.bus_name} A{self.address}: {err}") from err


class MotionSetting(FoxtronEntity):
    """A DALImiw / DALImiwe motion-control setting (number.py, select.py): the hub reads them
    after setup; a write is refused for units and firmware the library has not verified (D30)."""
    field = ""

    def __init__(self, hub: FoxtronHub, bus: str, address: int, instance: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self.instance = instance
        suffix = "" if instance == 0 else f"_i{instance}"
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}{suffix}_motion_{self.field}"
        self._attr_device_info = hub.control_device(bus, address)

    @property
    def settings(self) -> MotionSettings | None:
        return self.hub.motion_settings(self.bus_name, self.address, self.instance)

    @property
    def available(self) -> bool:
        return super().available and self.settings is not None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.hub.motion_listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.hub.motion_listeners.remove(self.async_write_ha_state))

    async def write(self, value) -> None:
        try:
            await self.hub.async_set_motion_field(self.bus_name, self.address, self.instance, self.field, value)
        except (MotionError, BankWriteError, ValueError, LinkDown, NoReply) as err:
            raise HomeAssistantError(f"{self.bus_name} cA{self.address}: {err}") from err


def gear_model(device_types: list[int]) -> str:
    names = {4: "Incandescent (DT4)", 6: "LED (DT6)", 7: "Relay (DT7)", 8: "Colour (DT8)"}
    found = [names[t] for t in device_types if t in names]
    return ", ".join(found) or f"DT {device_types}"
