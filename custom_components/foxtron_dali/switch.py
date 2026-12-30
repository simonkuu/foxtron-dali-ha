"""Switches: relay control gear (DT7): heating circuits, recuperation, AC, blind motors.

On is DAPC 254 and off is DAPC 0, the same as the MQTT config the Versatile Thermostat uses.
"""
from __future__ import annotations

from typing import Any

from dali.address import GearShort
from dali.gear.general import DAPC

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_FORWARDING_ENABLED, DT_RELAY
from .entity import FoxtronEntity, gear_model
from foxdali import LinkDown, NoReply, dali4sw
from foxdali.scan import Gear
from .hub import FoxtronHub
from .light import send


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    async_add_entities([
        ForwardingSwitch(hub),
        *(DaliRelay(hub, bus, g) for bus, scan in hub.scans.items() for g in scan.gear if DT_RELAY in g.device_types),
        *(DaliEventReporting(hub, bus, a, i) for bus, a, i in hub.button_instances()),
    ])


class DaliRelay(FoxtronEntity, SwitchEntity):
    _attr_name = None

    def __init__(self, hub: FoxtronHub, bus: str, gear: Gear) -> None:
        super().__init__(hub, bus)
        self.gear = gear
        self.address = GearShort(gear.address)
        self._attr_unique_id = f"{hub.uid}_{bus}_A{gear.address}"
        self._attr_device_info = hub.gear_device(bus, gear.address, gear_model(gear.device_types))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.state_.add_level_listener(self._level_changed))
        self.hub.relay_listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.hub.relay_listeners.remove(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        """Not while it is the silent second relay of a pair in blinds mode."""
        return super().available and not self.hub.paired(self.bus_name, self.gear.address)

    @property
    def is_on(self) -> bool | None:
        level = self.state_.levels.get(self.gear.address)
        return None if level is None else level > 0

    @callback
    def _level_changed(self, address: int) -> None:
        if address == self.gear.address:
            self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await send(self.bus, DAPC(self.address, 254))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await send(self.bus, DAPC(self.address, 0))


class ForwardingSwitch(SwitchEntity):
    """Turns the forwarding engine on and off (stored in the entry options, applied live)."""
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "forwarding"
    _attr_icon = "mdi:swap-horizontal"

    def __init__(self, hub: FoxtronHub) -> None:
        self.hub = hub
        self._attr_unique_id = f"{hub.uid}_forwarding"
        self._attr_device_info = hub.hub_device()

    async def async_added_to_hass(self) -> None:
        self.hub.forwarding_listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.hub.forwarding_listeners.remove(self.async_write_ha_state))
        self.hub.forwarder.listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.hub.forwarder.listeners.remove(self.async_write_ha_state))

    @property
    def is_on(self) -> bool:
        return self.hub.forwarder.enabled

    @property
    def extra_state_attributes(self) -> dict:
        fw = self.hub.forwarder
        return {"rules": len(fw.rules.rules), "enabled_rules": sum(r.enabled for r in fw.rules.rules),
                "forwarded": fw.forwarded, "failed": fw.failed}

    def _set(self, on: bool) -> None:
        entry = self.hub.entry
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_FORWARDING_ENABLED: on})

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set(False)


class DaliEventReporting(FoxtronEntity, SwitchEntity):
    """Whether a push-button input reports presses to the bus (its IEC 62386-301 event filter).

    An input that reports nothing never reaches Home Assistant, whatever it does by itself.
    On adds the events Foxtron advises to the filter (short press and long press start/repeat/stop,
    or pressed and released for an input set up as a switch) and sets the device/instance event
    scheme, so that the events say which input they come from; off clears the filter."""
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "event_reporting"

    def __init__(self, hub: FoxtronHub, bus: str, address: int, instance: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self.instance = instance
        self._attr_translation_placeholders = {"input": str(instance)}
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}_i{instance}_reporting"
        self._attr_device_info = hub.control_device(bus, address)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.hub.input_listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.hub.input_listeners.remove(self.async_write_ha_state))

    @property
    def _filter(self) -> int | None:
        return self.hub.input_info(self.bus_name, self.address, self.instance).get("filter")

    @property
    def is_on(self) -> bool | None:
        info = self.hub.input_info(self.bus_name, self.address, self.instance)
        f = info.get("filter")
        if f is None:
            return None
        scheme = info.get("scheme")
        if scheme is not None and scheme != dali4sw.SCHEME_DEVICE_INSTANCE:
            return False
        return bool(f & (dali4sw.REPORT_PRESSES | dali4sw.REPORT_SWITCH))

    @property
    def extra_state_attributes(self) -> dict:
        info = self.hub.input_info(self.bus_name, self.address, self.instance)
        f = info.get("filter")
        return {"event_filter": f, "reports": dali4sw.reported_events(f or 0), "event_scheme": info.get("scheme")}

    async def _write(self, value: int, scheme: int | None = None) -> None:
        try:
            new = await self.hub.async_set_event_filter(self.bus_name, self.address, self.instance, value, scheme)
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
        if new != value:
            raise HomeAssistantError(f"cA{self.address} IN{self.instance}: event filter reads back {new}, not {value}")

    async def async_turn_on(self, **kwargs: Any) -> None:
        info = self.hub.input_info(self.bus_name, self.address, self.instance)
        config = info.get("config")
        presses = dali4sw.presses_for(dali4sw.InputConfig.from_dict(config) if config else None)
        scheme = None if info.get("scheme") == dali4sw.SCHEME_DEVICE_INSTANCE else dali4sw.SCHEME_DEVICE_INSTANCE
        await self._write((self._filter or 0) | presses, scheme)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._write(0)
