"""Select config entities: DALIrel4 relay mode and DALImiw/DALImiwe motion-control settings (D30)."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import MotionSetting, RelaySetting
from foxdali import motion, relays
from .hub import FoxtronHub

MODES = {"standard": relays.STANDARD, "blinds": relays.BLINDS}
MOTION_MODES = ["disabled", "enabled", "only_off"]
MOTION_GROUPS = ["none", *(f"G{g}" for g in range(16))]
MOTION_LEDS = ["auto", "off", "on"]


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    entities: list[SelectEntity] = [RelayMode(hub, bus, address) for bus, address in hub.relay_addresses()]
    for bus, address, instance, _unit in hub.foxtron_motion_instances():
        entities += [
            MotionMode(hub, bus, address, instance),
            MotionGroup(hub, bus, address, instance),
            MotionLed(hub, bus, address, instance),
        ]
    async_add_entities(entities)


class RelayMode(RelaySetting, SelectEntity):
    """In blinds mode the relay pair drives a motor (UP, DOWN, OFF) and stops after its run time."""
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "relay_mode"
    _attr_options = list(MODES)
    field = "mode"

    @property
    def current_option(self) -> str | None:
        mode = self.settings.mode if self.settings else None
        return next((name for name, value in MODES.items() if value == mode), None)

    async def async_select_option(self, option: str) -> None:
        await self.write(MODES[option])


class MotionMode(MotionSetting, SelectEntity):
    """Local DALI2+ motion control mode of a DALImiw / DALImiwe occupancy sensor."""
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "motion_mode"
    _attr_options = MOTION_MODES
    field = "mode"

    @property
    def current_option(self) -> str | None:
        return self.settings.effective_mode if self.settings else None

    async def async_select_option(self, option: str) -> None:
        await self.write(option)


class MotionGroup(MotionSetting, SelectEntity):
    """Luminaire group controlled locally by a DALImiw / DALImiwe sensor."""
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "motion_group"
    _attr_options = MOTION_GROUPS
    field = "luminaire_group"

    @property
    def current_option(self) -> str | None:
        if not self.settings:
            return None
        return "none" if self.settings.luminaire_group is None else f"G{self.settings.luminaire_group}"

    async def async_select_option(self, option: str) -> None:
        await self.write(option)


class MotionLed(MotionSetting, SelectEntity):
    """Indicator LED mode of a DALImiw / DALImiwe sensor."""
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "motion_led"
    _attr_options = MOTION_LEDS
    field = "led"

    @property
    def current_option(self) -> str | None:
        return motion.LED_MODES.get(self.settings.led) if self.settings else None

    async def async_select_option(self, option: str) -> None:
        await self.write(option)
