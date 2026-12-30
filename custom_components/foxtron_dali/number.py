"""Number config entities: DALIrel4 blinds timing and DALImiw/DALImiwe motion settings (D30)."""
from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DALIMIW_UNIT
from .entity import MotionSetting, RelaySetting
from foxdali import relays
from .hub import FoxtronHub


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    hub: FoxtronHub = entry.runtime_data
    entities: list[NumberEntity] = [
        e for bus, address in hub.relay_addresses()
        for e in (RelayRunTime(hub, bus, address), RelaySafeDelay(hub, bus, address))
    ]
    for bus, address, instance, unit in hub.foxtron_motion_instances():
        entities += [
            MotionPresenceLevel(hub, bus, address, instance),
            MotionAbsenceLevel(hub, bus, address, instance),
            MotionPresenceTime(hub, bus, address, instance),
            MotionAbsenceTime(hub, bus, address, instance),
            MotionDeadTime(hub, bus, address, instance),
        ]
        if unit == DALIMIW_UNIT:
            entities.append(MotionSensitivity(hub, bus, address, instance))
    async_add_entities(entities)


class _BlindsNumber(RelaySetting, NumberEntity):
    """Only meaningful in blinds mode (Foxtron's own tool shows them only then)."""
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_device_class = NumberDeviceClass.DURATION

    @property
    def available(self) -> bool:
        return super().available and self.settings is not None and self.settings.mode == relays.BLINDS

    @property
    def native_value(self) -> float | None:
        return getattr(self.settings, self.field, None) if self.settings else None

    async def async_set_native_value(self, value: float) -> None:
        await self.write(round(value))


class RelayRunTime(_BlindsNumber):
    """The longest travel; the relay switches off after it."""
    _attr_translation_key = "relay_run_time"
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_native_min_value = 1
    _attr_native_max_value = 254
    _attr_native_step = 1
    field = "run_time"


class RelaySafeDelay(_BlindsNumber):
    """Pause before the motor reverses."""
    _attr_translation_key = "relay_safe_delay"
    _attr_native_unit_of_measurement = UnitOfTime.MILLISECONDS
    _attr_native_min_value = 200
    _attr_native_max_value = 2540
    _attr_native_step = 10
    field = "safe_delay"


class _MotionNumber(MotionSetting, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    async def async_set_native_value(self, value: float) -> None:
        await self.write(round(value))


class MotionPresenceLevel(_MotionNumber):
    _attr_translation_key = "motion_presence_level"
    _attr_native_min_value = 0
    _attr_native_max_value = 254
    _attr_native_step = 1
    field = "presence_level"

    @property
    def native_value(self) -> float | None:
        return self.settings.presence_level if self.settings else None


class MotionAbsenceLevel(_MotionNumber):
    _attr_translation_key = "motion_absence_level"
    _attr_native_min_value = 0
    _attr_native_max_value = 254
    _attr_native_step = 1
    field = "absence_level"

    @property
    def native_value(self) -> float | None:
        return self.settings.absence_level if self.settings else None


class MotionPresenceTime(_MotionNumber):
    _attr_translation_key = "motion_presence_time"
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_native_min_value = 5
    _attr_native_max_value = 3600
    _attr_native_step = 5
    field = "presence_time"

    @property
    def native_value(self) -> float | None:
        return self.settings.presence_time_seconds if self.settings else None


class MotionAbsenceTime(_MotionNumber):
    _attr_translation_key = "motion_absence_time"
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_native_min_value = 5
    _attr_native_max_value = 3600
    _attr_native_step = 5
    field = "absence_time"

    @property
    def native_value(self) -> float | None:
        return self.settings.absence_time_seconds if self.settings else None


class MotionDeadTime(_MotionNumber):
    _attr_translation_key = "motion_dead_time"
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_native_min_value = 0
    _attr_native_max_value = 64800
    _attr_native_step = 1
    field = "dead_time"

    @property
    def native_value(self) -> float | None:
        return self.settings.dead_time_sec if self.settings else None


class MotionSensitivity(_MotionNumber):
    _attr_translation_key = "motion_sensitivity"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    field = "sensitivity"

    @property
    def native_value(self) -> float | None:
        return self.settings.sensitivity if self.settings else None
