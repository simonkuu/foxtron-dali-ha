"""Scene entities: DALI scenes named in the options flow (stored in the gear, recalled by broadcast)."""
from __future__ import annotations

from typing import Any

from dali.address import GearBroadcast
from dali.gear.general import GoToScene

from homeassistant.components.scene import Scene
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_SCENES
from .entity import FoxtronEntity
from foxdali import LinkDown, NoReply
from .hub import FoxtronHub


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    entities = [DaliScene(hub, bus, int(n), name)
                for bus, scenes in entry.options.get(CONF_SCENES, {}).items() if bus in hub.buses
                for n, name in scenes.items()]
    async_add_entities(entities)


class DaliScene(FoxtronEntity, Scene):
    """GO TO SCENE to the whole bus: each gear in the scene goes to its stored level, the rest
    ignore it. Works the same from a wall button that recalls the scene."""

    def __init__(self, hub: FoxtronHub, bus: str, scene: int, name: str) -> None:
        super().__init__(hub, bus)
        self.scene = scene
        self._attr_name = name
        self._attr_unique_id = f"{hub.uid}_{bus}_S{scene}"
        self._attr_device_info = hub.bus_device(bus)
        self._attr_extra_state_attributes = {"dali_scene": scene}

    async def async_activate(self, **kwargs: Any) -> None:
        try:
            await self.bus.send(GoToScene(GearBroadcast(), self.scene))
        except (LinkDown, NoReply) as err:
            raise HomeAssistantError(str(err)) from err
