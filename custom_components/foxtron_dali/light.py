"""Lights: one per control gear (except relays) and one per DALI group.

Brightness is linear: HA 0-255 <-> DALI arc level 0-254, as the MQTT config did. A transition
is written into the light's fade time first and restored afterwards (fade.py, D25); off with a
transition is DAPC 0, which fades, while OFF is instant.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol
from dali.address import GearGroup, GearShort
from dali.gear import colour
from dali.gear.general import DAPC, DTR0, DTR1, DTR2, Off, QueryContentDTR0

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_RGBW_COLOR,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DT_RELAY
from .entity import FoxtronEntity, gear_model
from .fade import with_fades
from foxdali import LinkDown, NoReply
from foxdali.monitor import BusCommand
from foxdali.scan import Gear
from .hub import FoxtronHub

_LOGGER = logging.getLogger(__name__)

MASK = 255
COLOUR_REREAD_DELAY = 1.0
# QueryColourValue selectors for the RGBWAF dim levels (IEC 62386-209)
RED, GREEN, BLUE, WHITE = 9, 10, 11, 12
TC = 2


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    entities: list[LightEntity] = []
    for bus, scan in hub.scans.items():
        lights = [g for g in scan.gear if DT_RELAY not in g.device_types]
        entities += [DaliLight(hub, bus, g) for g in lights]
        for group in sorted({n for g in lights for n in g.groups}):
            entities.append(DaliGroupLight(hub, bus, group, [g.address for g in lights if group in g.groups]))
    async_add_entities(entities)
    entity_platform.async_get_current_platform().async_register_entity_service(
        "preset_colour",
        {vol.Exclusive(ATTR_RGBW_COLOR, "colour"): vol.All(vol.Coerce(tuple), vol.ExactSequence((cv.byte,) * 4)),
         vol.Exclusive(ATTR_RGB_COLOR, "colour"): vol.All(vol.Coerce(tuple), vol.ExactSequence((cv.byte,) * 3)),
         vol.Exclusive(ATTR_COLOR_TEMP_KELVIN, "colour"): cv.positive_int},
        "async_preset_colour",
    )


def to_level(brightness: int) -> int:
    return max(1, min(254, round(brightness * 254 / 255)))


def to_brightness(level: int) -> int:
    return round(level * 255 / 254)


def to_channel(value: int) -> int:
    """HA colour channel 0-255 -> DALI dim level 0-254; 255 is MASK (leave unchanged) on the bus."""
    return min(int(value), 254)


async def send(bus, msg):
    try:
        return await bus.send(msg)
    except (LinkDown, NoReply) as err:
        raise HomeAssistantError(str(err)) from err


def _set_rgbwaf(address, rgb: tuple[int, int, int], waf: tuple[int, int, int] | None):
    """Load temporary RGB(W) dim levels; they apply at the next DAPC or Activate."""
    yield DTR0(rgb[0])
    yield DTR1(rgb[1])
    yield DTR2(rgb[2])
    yield colour.SetTemporaryRGBDimLevel(address)
    if waf is not None:
        yield DTR0(waf[0])
        yield DTR1(waf[1])
        yield DTR2(waf[2])
        yield colour.SetTemporaryWAFDimLevel(address)


def _set_tc(address, kelvin: int):
    mirek = max(1, min(65534, round(1_000_000 / kelvin)))
    yield DTR0(mirek & 0xFF)
    yield DTR1(mirek >> 8)
    yield colour.SetTemporaryColourTemperature(address)


def _apply(address, colour_seq, level: int | None):
    yield from colour_seq
    yield DAPC(address, level) if level is not None else colour.Activate(address)


class DaliLight(FoxtronEntity, LightEntity):
    _attr_name = None
    _attr_supported_features = LightEntityFeature.TRANSITION

    def __init__(self, hub: FoxtronHub, bus: str, gear: Gear) -> None:
        super().__init__(hub, bus)
        self.gear = gear
        self.address = GearShort(gear.address)
        self._attr_unique_id = f"{hub.uid}_{bus}_A{gear.address}"
        self._attr_device_info = hub.gear_device(bus, gear.address, gear_model(gear.device_types))
        features = gear.colour_features or 0
        self._channels = features >> 5 & 0b111 if gear.is_colour else 0
        self._tc = gear.is_colour and bool(features & 0b10)
        if self._channels >= 4:
            mode = ColorMode.RGBW
        elif self._channels == 3:
            mode = ColorMode.RGB
        elif self._tc:
            mode = ColorMode.COLOR_TEMP
        else:
            mode = ColorMode.BRIGHTNESS
        self._attr_color_mode = mode
        self._attr_supported_color_modes = {mode}
        self._attr_min_color_temp_kelvin = 2000
        self._attr_max_color_temp_kelvin = 6500
        self._last_on = gear.max_level or 254
        self._colour_reread: asyncio.TimerHandle | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.state_.add_level_listener(self._level_changed))
        if self._attr_color_mode != ColorMode.BRIGHTNESS:
            self.async_on_remove(self.state_.add_event_listener(self._bus_event))
            if self.bus.connected:
                self._schedule_colour_read()

    @callback
    def _link_changed(self, up: bool) -> None:
        if up and self._attr_color_mode != ColorMode.BRIGHTNESS:
            self._schedule_colour_read()
        super()._link_changed(up)

    async def async_will_remove_from_hass(self) -> None:
        if self._colour_reread:
            self._colour_reread.cancel()

    @property
    def level(self) -> int | None:
        return self.state_.levels.get(self.gear.address)

    @property
    def is_on(self) -> bool | None:
        return None if self.level is None else self.level > 0

    @property
    def brightness(self) -> int | None:
        return None if self.level is None else to_brightness(self.level)

    @callback
    def _level_changed(self, address: int) -> None:
        if address == self.gear.address:
            if self.level:
                self._last_on = self.level
            self.async_write_ha_state()

    @callback
    def _bus_event(self, ev) -> None:
        """Re-read the colour after anyone's colour command to this light (FOXsoft scenes)."""
        if not isinstance(ev, BusCommand) or ev.command.devicetype != 8 or ev.ours:
            return
        if self.gear.address in self.state_.targets(getattr(ev.command, "destination", None)):
            self._schedule_colour_read()

    @callback
    def _schedule_colour_read(self) -> None:
        if self._colour_reread:
            self._colour_reread.cancel()
        self._colour_reread = self.hass.loop.call_later(
            COLOUR_REREAD_DELAY, lambda: self.hass.async_create_task(self._read_colour()))

    async def _read_colour(self) -> None:
        self._colour_reread = None
        if not self.bus.connected:
            return
        mode = self._attr_color_mode
        try:
            if mode == ColorMode.COLOR_TEMP:
                mirek = await self.bus.send(_query_tc(self.address))
                if mirek:
                    self._attr_color_temp_kelvin = round(1_000_000 / mirek)
            else:
                sels = [RED, GREEN, BLUE, WHITE][: 4 if mode == ColorMode.RGBW else 3]
                values = await self.bus.send(_query_levels(self.address, sels))
                if None not in values and MASK not in values:
                    if mode == ColorMode.RGBW:
                        self._attr_rgbw_color = tuple(values)
                    else:
                        self._attr_rgb_color = tuple(values)
        except (LinkDown, NoReply) as err:
            _LOGGER.debug("%s A%d: colour read failed: %s", self.bus_name, self.gear.address, err)
            return
        self.async_write_ha_state()

    def _colour_seq(self, kwargs: dict[str, Any]):
        """Temporary colour commands for the colour in kwargs (None if none); updates the state."""
        seq = None
        if ATTR_RGBW_COLOR in kwargs:
            r, g, b, w = map(to_channel, kwargs[ATTR_RGBW_COLOR])
            seq = _set_rgbwaf(self.address, (r, g, b), (w, MASK, MASK))
            self._attr_rgbw_color = (r, g, b, w)
        elif ATTR_RGB_COLOR in kwargs:
            seq = _set_rgbwaf(self.address, tuple(map(to_channel, kwargs[ATTR_RGB_COLOR])), None)
            self._attr_rgb_color = kwargs[ATTR_RGB_COLOR]
        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            seq = _set_tc(self.address, kwargs[ATTR_COLOR_TEMP_KELVIN])
            self._attr_color_temp_kelvin = kwargs[ATTR_COLOR_TEMP_KELVIN]
        return seq

    def _fades(self, kwargs: dict[str, Any]) -> list:
        return self.hub.fade_writes(self.bus_name, self.address, [self.gear.address], kwargs.get(ATTR_TRANSITION))

    async def async_turn_on(self, **kwargs: Any) -> None:
        level = to_level(kwargs[ATTR_BRIGHTNESS]) if ATTR_BRIGHTNESS in kwargs else None
        if level is None and not self.is_on:
            level = self._last_on
        seq = self._colour_seq(kwargs)
        if seq is not None:
            await send(self.bus, with_fades(self._fades(kwargs), _apply(self.address, seq, level)))
            self.async_write_ha_state()
        elif level is not None:
            await send(self.bus, with_fades(self._fades(kwargs), DAPC(self.address, level)))

    async def async_turn_off(self, **kwargs: Any) -> None:
        command = DAPC(self.address, 0) if ATTR_TRANSITION in kwargs else Off(self.address)
        await send(self.bus, with_fades(self._fades(kwargs), command))

    async def async_preset_colour(self, **kwargs: Any) -> None:
        """Set the colour without changing the level (Activate): an off light keeps it for the
        next switch-on, also by a wall button or sensor outside HA."""
        seq = self._colour_seq(kwargs)
        if seq is None:
            raise HomeAssistantError("preset_colour needs rgbw_color, rgb_color or color_temp_kelvin")
        await send(self.bus, _apply(self.address, seq, None))
        self.async_write_ha_state()


def _query_levels(address, selectors: list[int]):
    values = []
    for sel in selectors:
        yield DTR0(sel)
        r = yield colour.QueryColourValue(address)
        values.append(None if r.raw_value is None else r.raw_value.as_integer)
    return values


def _query_tc(address):
    """Colour temperature: the answer is the MSB, DTR0 then holds the LSB."""
    yield DTR0(TC)
    r = yield colour.QueryColourValue(address)
    if r.raw_value is None:
        return None
    lsb = yield QueryContentDTR0(address)
    if lsb.raw_value is None:
        return None
    return r.raw_value.as_integer << 8 | lsb.raw_value.as_integer


class DaliGroupLight(FoxtronEntity, LightEntity):
    """A DALI group: on if any member is on, brightness of the brightest member."""
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_supported_features = LightEntityFeature.TRANSITION

    def __init__(self, hub: FoxtronHub, bus: str, group: int, members: list[int]) -> None:
        super().__init__(hub, bus)
        self.dali_group = group  # not `group`: HA reserves that name for entity groups
        self.members = members
        self.address = GearGroup(group)
        self._attr_translation_key = "group"
        self._attr_translation_placeholders = {"group": str(group)}
        self._attr_unique_id = f"{hub.uid}_{bus}_G{group}"
        self._attr_device_info = hub.bus_device(bus)
        self._attr_extra_state_attributes = {"members": [f"A{a}" for a in members]}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.state_.add_level_listener(self._level_changed))

    def _levels(self) -> list[int]:
        return [lv for a in self.members if (lv := self.state_.levels.get(a)) is not None]

    @property
    def is_on(self) -> bool | None:
        levels = self._levels()
        return any(levels) if levels else None

    @property
    def brightness(self) -> int | None:
        levels = self._levels()
        return to_brightness(max(levels)) if levels else None

    @callback
    def _level_changed(self, address: int) -> None:
        if address in self.members:
            self.async_write_ha_state()

    def _fades(self, kwargs: dict[str, Any]) -> list:
        return self.hub.fade_writes(self.bus_name, self.address, self.members, kwargs.get(ATTR_TRANSITION))

    async def async_turn_on(self, **kwargs: Any) -> None:
        level = to_level(kwargs[ATTR_BRIGHTNESS]) if ATTR_BRIGHTNESS in kwargs else 254
        await send(self.bus, with_fades(self._fades(kwargs), DAPC(self.address, level)))

    async def async_turn_off(self, **kwargs: Any) -> None:
        command = DAPC(self.address, 0) if ATTR_TRANSITION in kwargs else Off(self.address)
        await send(self.bus, with_fades(self._fades(kwargs), command))
