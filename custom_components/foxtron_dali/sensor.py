"""Value sensors: generic (type 0), absolute-input (type 2) and enabled light-sensor (type 4) instances.

The DALI4sw temperature probe reports as a generic instance with the value in tenths of a
degree, so generic instances are temperatures. Light sensors (Part 304) report lux; an
illuminance entity is created only when the instance is enabled in the scan (design D15), so
disabled sensors do not produce stuck entities.
The last value is restored across restarts, since the probes only report on change.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import LIGHT_LUX, EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import INSTANCE_ABSOLUTE, INSTANCE_GENERIC, INSTANCE_LIGHT, TEMPERATURE_UNITS
from .entity import FoxtronEntity
from foxdali.dali4sw import InputConfig, detect_preset, reported_events
from foxdali.monitor import AbsoluteInput
from .hub import FoxtronHub


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    entities: list[SensorEntity] = []
    for bus, scan in hub.scans.items():
        for d in scan.devices:
            enabled = set(d.enabled_instances) if d.enabled_instances is not None else set()
            for i, t in d.instance_types.items():
                if t == INSTANCE_GENERIC and (d.unit is None or d.unit in TEMPERATURE_UNITS):
                    entities.append(DaliTemperature(hub, bus, d.address, i))
                elif t == INSTANCE_ABSOLUTE:
                    entities.append(DaliValue(hub, bus, d.address, i))
                elif t == INSTANCE_LIGHT and i in enabled:
                    entities.append(DaliIlluminance(hub, bus, d.address, i))
    entities += [DaliInputFunction(hub, bus, a, i) for bus, a, i in hub.button_instances()]
    entities += [DaliMotionConfig(hub, bus, a, i) for bus, a, i in hub.motion_instances()]
    entities += [
        DaliTouchInfo(hub, bus, panel)
        for bus, panels in hub.touch_panels.items() for panel in sorted(panels)
    ]
    async_add_entities(entities)


class DaliValue(FoxtronEntity, RestoreSensor):
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "value"

    def __init__(self, hub: FoxtronHub, bus: str, address: int, instance: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self.instance = instance
        self._attr_translation_placeholders = {"instance": str(instance)}
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}_i{instance}"
        self._attr_device_info = hub.control_device(bus, address)

    def convert(self, raw: int) -> float:
        return raw

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = last.native_value
        self.async_on_remove(self.state_.add_event_listener(self._event))

    @callback
    def _event(self, ev) -> None:
        if isinstance(ev, AbsoluteInput) and ev.short_address == self.address and ev.instance_number == self.instance:
            self._attr_native_value = self.convert(ev.value)
            self.async_write_ha_state()


class DaliTemperature(DaliValue):
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1
    _attr_translation_key = None  # named by its device class

    def convert(self, raw: int) -> float:
        return raw / 10


class DaliIlluminance(DaliValue):
    """Enabled Part 304 light-sensor instance: plain 10-bit lux value (design D15)."""
    _attr_device_class = SensorDeviceClass.ILLUMINANCE
    _attr_native_unit_of_measurement = LIGHT_LUX
    _attr_translation_key = None  # named by its device class


class DaliInputFunction(FoxtronEntity, SensorEntity):
    """What a push-button input does by itself (DALI4sw bank) and whether it needs a controller.

    Unknown until read ("Read input settings" button or the read_inputs action)."""
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["local", "controller", "unused", "other_device"]
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "input_function"

    def __init__(self, hub: FoxtronHub, bus: str, address: int, instance: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self.instance = instance
        self._attr_translation_placeholders = {"input": str(instance)}
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}_i{instance}_function"
        self._attr_device_info = hub.control_device(bus, address)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.hub.input_listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.hub.input_listeners.remove(self.async_write_ha_state))

    def _config(self) -> InputConfig | None:
        raw = self.hub.input_info(self.bus_name, self.address, self.instance).get("config")
        return InputConfig.from_dict(raw) if raw else None

    @property
    def native_value(self) -> str | None:
        info = self.hub.input_info(self.bus_name, self.address, self.instance)
        if "config" not in info:
            return None
        config = self._config()
        if config is None:
            return "other_device"
        if config.acts_locally:
            return "local"
        return "controller" if info.get("filter") else "unused"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        info = self.hub.input_info(self.bus_name, self.address, self.instance)
        if not info:
            return None
        attrs: dict[str, Any] = {"reports": reported_events(info.get("filter") or 0)}
        if config := self._config():
            preset = detect_preset(config)
            attrs |= {"targets": config.targets, "sets_fade": config.sets_fade,
                      "preset": preset.name if preset else "custom", **config.describe()}
            if config.lighting_based:
                attrs["lighting_based"] = config.lighting_based
        return attrs


class DaliMotionConfig(FoxtronEntity, SensorEntity):
    """Diagnostic summary of a motion sensor's local DALI2+ motion control."""
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["enabled", "only_off", "disabled", "other_device"]
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "motion_config"

    def __init__(self, hub: FoxtronHub, bus: str, address: int, instance: int) -> None:
        super().__init__(hub, bus)
        self.address = address
        self.instance = instance
        suffix = "" if instance == 0 else f"_i{instance}"
        self._attr_unique_id = f"{hub.uid}_{bus}_cA{address}{suffix}_motion_config"
        self._attr_device_info = hub.control_device(bus, address)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.hub.motion_listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.hub.motion_listeners.remove(self.async_write_ha_state))

    @property
    def native_value(self) -> str | None:
        info = self.hub.motion_info(self.bus_name, self.address, self.instance)
        if "settings" not in info:
            return None
        settings = self.hub.motion_settings(self.bus_name, self.address, self.instance)
        if settings is None:
            return "other_device"
        return settings.effective_mode

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        info = self.hub.motion_info(self.bus_name, self.address, self.instance)
        if not info:
            return None
        attrs: dict[str, Any] = {"event_filter": info.get("filter"), "event_scheme": info.get("scheme")}
        if settings := self.hub.motion_settings(self.bus_name, self.address, self.instance):
            attrs |= settings.describe()
        return attrs


class DaliTouchInfo(FoxtronEntity, SensorEntity):
    """Diagnostic summary of a discovered DALItouch panel (screens and controls)."""
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "touch_info"
    _attr_icon = "mdi:tablet-dashboard"

    def __init__(self, hub: FoxtronHub, bus: str, panel: int) -> None:
        super().__init__(hub, bus)
        self.panel = panel
        self._attr_unique_id = f"{hub.uid}_{bus}_DT{panel}_info"
        self._attr_device_info = hub.touch_device(bus, panel)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.hub.touch_listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self.hub.touch_listeners.remove(self.async_write_ha_state))

    @property
    def native_value(self) -> int | None:
        cfg = self.hub.touch_panels.get(self.bus_name, {}).get(self.panel)
        if not cfg:
            return None
        return sum(len(s.get("controls", [])) for s in cfg.get("screens", []))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        cfg = self.hub.touch_panels.get(self.bus_name, {}).get(self.panel)
        if not cfg:
            return None
        return {
            "name": cfg.get("name"),
            "version": cfg.get("version"),
            "date": cfg.get("date"),
            "program_version": cfg.get("program_version"),
            "theme": cfg.get("theme"),
            "screens": [
                {"name": s.get("name"), "columns": s.get("columns"),
                 "controls": [f"{c.get('name')} ({c.get('function_name')} -> {c.get('target')})"
                              for c in s.get("controls", [])]}
                for s in cfg.get("screens", [])
            ],
        }
