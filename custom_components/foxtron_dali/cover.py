"""Blinds: a cover per blind motor relay listed in the `blinds` option, with a time-based position.

The relay takes UP / DOWN / OFF; it reports no position. Every UP, DOWN and OFF on the bus moves the
position estimate (`foxdali.blinds.Travel`), whoever sent it (wall button, forwarding, scene, HA).
A partial move sends UP or DOWN and then OFF after the computed run time. Full open and close send
only UP or DOWN; the motor's end switch and the 39 s auto-stop scene take care of the rest.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from dali.address import GearShort
from dali.gear import general as gear

from homeassistant.components.cover import ATTR_POSITION, CoverDeviceClass, CoverEntity, CoverEntityFeature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity

from .const import CONF_BLINDS
from .entity import FoxtronEntity
from foxdali.blinds import DOWN, UP, Travel
from foxdali.monitor import BusCommand
from .hub import FoxtronHub
from .light import send

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    async_add_entities(DaliBlind(hub, b) for b in entry.options.get(CONF_BLINDS) or [] if b.get("bus") in hub.buses)


class DaliBlind(FoxtronEntity, CoverEntity, RestoreEntity):
    _attr_name = None  # the entity is the device: name the relay's device after the blind
    _attr_device_class = CoverDeviceClass.BLIND
    _attr_supported_features = (CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
                                | CoverEntityFeature.STOP | CoverEntityFeature.SET_POSITION)

    def __init__(self, hub: FoxtronHub, cfg: dict) -> None:
        super().__init__(hub, cfg["bus"])
        self.address = int(cfg["address"])
        self.target = GearShort(self.address)
        self.travel = Travel(float(cfg["up_time"]), float(cfg["down_time"]))
        self.label = cfg["name"]
        self._attr_unique_id = f"{hub.uid}_{cfg['bus']}_A{self.address}_blind"
        self._attr_device_info = hub.gear_device(cfg["bus"], self.address, "Relay (DT7)")
        self._stop_timer = None
        self._tick = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last and last.attributes.get("current_position") is not None:
            self.travel.position = float(last.attributes["current_position"])
        self.async_on_remove(self.state_.add_event_listener(self._bus_event))
        self.async_on_remove(self._cancel_timers)

    # --- state -------------------------------------------------------------------------------

    @property
    def current_cover_position(self) -> int:
        return round(self.travel.at(time.monotonic()))

    @property
    def is_closed(self) -> bool:
        return self.current_cover_position == 0

    @property
    def is_opening(self) -> bool:
        return self.travel.direction == UP and self.travel.at(time.monotonic()) < 100

    @property
    def is_closing(self) -> bool:
        return self.travel.direction == DOWN and self.travel.at(time.monotonic()) > 0

    @property
    def extra_state_attributes(self) -> dict:
        return {"up_time": self.travel.up_time, "down_time": self.travel.down_time,
                "dali_bus": self.bus_name, "dali_address": self.address}

    @callback
    def _bus_event(self, ev: Any) -> None:
        if not isinstance(ev, BusCommand):
            return
        cmd = ev.command
        if self.address not in self.state_.targets(getattr(cmd, "destination", None)):
            return
        now = time.monotonic()
        if isinstance(cmd, gear.Up):
            self.travel.start(UP, now)
        elif isinstance(cmd, gear.Down):
            self.travel.start(DOWN, now)
        elif isinstance(cmd, gear.Off) or (isinstance(cmd, gear.DAPC) and cmd.power == 0):
            self.travel.stop(now)
        else:
            return
        self._cancel_stop()  # someone else moved or stopped it: our partial move is over
        self._schedule_tick()
        self.async_write_ha_state()

    def _schedule_tick(self) -> None:
        if self._tick:
            self._tick()
            self._tick = None
        if self.travel.direction:
            self._tick = async_call_later(self.hass, 1, self._on_tick)

    @callback
    def _on_tick(self, _now) -> None:
        self._tick = None
        self.async_write_ha_state()
        if self.is_opening or self.is_closing:
            self._schedule_tick()

    def _cancel_stop(self) -> None:
        if self._stop_timer:
            self._stop_timer()
            self._stop_timer = None

    @callback
    def _cancel_timers(self) -> None:
        self._cancel_stop()
        if self._tick:
            self._tick()

    # --- commands ----------------------------------------------------------------------------

    async def async_open_cover(self, **kwargs: Any) -> None:
        await send(self.bus, gear.Up(self.target))

    async def async_close_cover(self, **kwargs: Any) -> None:
        await send(self.bus, gear.Down(self.target))

    async def async_stop_cover(self, **kwargs: Any) -> None:
        await send(self.bus, gear.Off(self.target))

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        target = float(kwargs[ATTR_POSITION])
        if target >= 100:
            return await self.async_open_cover()
        if target <= 0:
            return await self.async_close_cover()
        direction, seconds = self.travel.run_time(target, time.monotonic())
        if not direction:
            return
        await send(self.bus, gear.Up(self.target) if direction == UP else gear.Down(self.target))
        self._cancel_stop()
        self._stop_timer = async_call_later(self.hass, seconds, self._timed_stop)
        _LOGGER.debug("%s: %s for %.1f s to %d %%", self.label, "up" if direction == UP else "down", seconds, target)

    async def _timed_stop(self, _now) -> None:
        self._stop_timer = None
        await send(self.bus, gear.Off(self.target))
