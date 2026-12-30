"""Identify buttons, bus link sensors and entity names (English and Czech)."""
import json
from pathlib import Path

import pytest

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.foxtron_dali import button
from custom_components.foxtron_dali.const import DOMAIN
from foxdali import wire
from foxdali.fake import FakeBus

from .conftest import bank2
from .test_init import settle, setup
from .test_transitions import frames


@pytest.fixture
def no_blink_pause(monkeypatch):
    monkeypatch.setattr(button, "BLINK_SECONDS", 0)


async def test_identify_blinks_and_restores(hass: HomeAssistant, fake_bus, no_blink_pause) -> None:
    entry = await setup(hass, fake_bus)
    fake_bus.levels[1] = 100
    n = len(fake_bus.received)
    await hass.services.async_call("button", "press", {"entity_id": "button.b0_a1_identify"}, blocking=True)
    # QUERY ACTUAL LEVEL, OFF / RECALL MAX LEVEL three times, then DAPC 100 back
    assert frames(fake_bus, n) == [0x03A0, *[0x0300, 0x0305] * 3, 0x0264]
    assert fake_bus.levels[1] == 100
    n = len(fake_bus.received)
    await hass.services.async_call("button", "press", {"entity_id": "button.b0_a2_identify"}, blocking=True)
    assert frames(fake_bus, n) == [0x05A0, *[0x0505, 0x0500] * 3, 0x0500]  # an off light ends off
    await hass.config_entries.async_unload(entry.entry_id)


async def test_bus_connection_sensor(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    assert hass.states.get("binary_sensor.dali_b0_connectivity").state == STATE_ON
    await fake_bus.stop()
    await settle(hass)
    assert hass.states.get("binary_sensor.dali_b0_connectivity").state == STATE_OFF  # not unavailable
    await hass.config_entries.async_unload(entry.entry_id)


async def test_bus_power_sensor_and_converter_info(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    await settle(hass)
    state = hass.states.get("binary_sensor.dali_b0_bus_power")
    assert state.state == STATE_OFF and state.attributes["power_state"] == "ok"
    fake_bus.special(1)  # bus voltage lost
    await settle(hass)
    state = hass.states.get("binary_sensor.dali_b0_bus_power")
    assert state.state == STATE_ON and state.attributes["power_state"] == "lost"
    fake_bus.special(0)
    await settle(hass)
    assert hass.states.get("binary_sensor.dali_b0_bus_power").state == STATE_OFF
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, f"{entry.unique_id}_b0"), entry.entry_id)
    assert (device.serial_number, device.sw_version, device.hw_version) == ("4242", "4.5", "1.2")
    await hass.config_entries.async_unload(entry.entry_id)


async def test_converter_without_serial_number(hass: HomeAssistant, fake_bus) -> None:
    """A DALIusb reports only its firmware version."""
    fake_bus.info[wire.ITEM_SERIAL] = fake_bus.info[wire.ITEM_HARDWARE] = wire.NOT_AVAILABLE
    entry = await setup(hass, fake_bus)
    await settle(hass)
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, f"{entry.unique_id}_b0"), entry.entry_id)
    assert (device.serial_number, device.sw_version, device.hw_version) == (None, "4.5", None)
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.fixture
async def sensor_bus(socket_enabled):
    """A DALIpwm15, a light from another maker, a DALI4swT (four buttons and a temperature probe)
    and a DALImiw with two motion instances."""
    fake = FakeBus({1: 0, 2: 0}, gear={1: {"banks": {2: bank2(b"DALIpwm15", 29)}}},
                   devices={10: [1, 1, 1, 1, 0], 20: [3, 3]},
                   banks={10: {2: bank2(b"DALI4swT", 9)}, 20: {2: bank2(b"DALImiw", 20)}})
    await fake.start()
    yield fake
    await fake.stop()


@pytest.mark.parametrize(("language", "names"), [
    ("en", {"b0 cA10 Temperature", "b0 cA20 Motion", "b0 cA20 Motion 1", "b0 cA10 IN2",
            "b0 cA10 IN2 function", "b0 cA10 IN2 reports presses", "b0 cA10 Read input settings",
            "b0 A1 Identify", "DALI Forwarding", "DALI b0 Connectivity", "DALI b0 Bus power"}),
    ("cs", {"b0 cA10 Teplota", "b0 cA20 Pohyb", "b0 cA20 Pohyb 1", "b0 cA10 IN2",
            "b0 cA10 Funkce IN2", "b0 cA10 IN2 hlásí stisky", "b0 cA10 Načíst nastavení vstupů",
            "b0 A1 Identifikovat", "DALI Přeposílání", "DALI b0 Připojení", "DALI b0 Napájení sběrnice"}),
])
async def test_names(hass: HomeAssistant, sensor_bus, language, names) -> None:
    # Entity IDs follow the language too (HA derives them from the names), so compare names only.
    hass.config.language = language
    entry = await setup(hass, sensor_bus)
    assert names <= {s.name for s in hass.states.async_all()}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_device_models_from_bank_2(hass: HomeAssistant, sensor_bus) -> None:
    entry = await setup(hass, sensor_bus)
    reg = dr.async_get(hass)

    def model(key: str) -> tuple[str, str]:
        device = reg.async_get_device_by_identifier((DOMAIN, f"{entry.unique_id}_b0_{key}"), entry.entry_id)
        return device.manufacturer, device.model

    assert model("A1") == ("Foxtron", "DALIpwm15")
    assert model("A2") == ("DALI", "LED (DT6)")
    assert model("cA10") == ("Foxtron", "DALI4swT")
    assert model("cA20") == ("Foxtron", "DALImiw")
    await hass.config_entries.async_unload(entry.entry_id)


def test_translations_have_the_same_keys():
    folder = Path(__file__).parent.parent / "custom_components" / "foxtron_dali"

    def keys(d, path=""):
        return {k for key, v in d.items() for k in (keys(v, f"{path}.{key}") if isinstance(v, dict) else [f"{path}.{key}"])}
    en = json.loads((folder / "strings.json").read_text(encoding="utf-8"))
    assert json.loads((folder / "translations" / "en.json").read_text(encoding="utf-8")) == en
    assert keys(json.loads((folder / "translations" / "cs.json").read_text(encoding="utf-8"))) == keys(en)


async def test_lux_sensor_only_for_enabled_light_instances(hass: HomeAssistant, socket_enabled) -> None:
    """Design D15: illuminance entities exist only for enabled type-4 instances."""
    fake = FakeBus(
        {1: 0},
        devices={20: [3, 4], 21: [3, 4]},
        disabled_instances={(21, 1)},  # cA21's light sensor is disabled -> no entity
    )
    await fake.start()
    try:
        entry = await setup(hass, fake)
        assert hass.states.get("sensor.b0_ca20_illuminance") is not None
        assert hass.states.get("sensor.b0_ca21_illuminance") is None
        # Device/instance event from cA20 IN1: lux = 320 (0x140).
        fake.inject(24, (20 << 17) | (1 << 15) | (1 << 10) | 320)
        await settle(hass)
        st = hass.states.get("sensor.b0_ca20_illuminance")
        assert st.state == "320" and st.attributes["unit_of_measurement"] == "lx"
        await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_dalirsw_generic_instance_not_temperature(hass: HomeAssistant, socket_enabled) -> None:
    """DALIrsw exposes a generic (type 0) instance for its rotary control, not a temperature probe."""
    fake = FakeBus(
        {1: 0},
        devices={10: [1, 1, 1, 1, 0], 30: [0]},
        banks={10: {2: bank2(b"DALI4swT", 9)}, 30: {2: bank2(b"DALIrsw", 11)}},
    )
    await fake.start()
    try:
        entry = await setup(hass, fake)
        assert hass.states.get("sensor.b0_ca10_temperature") is not None
        assert hass.states.get("sensor.b0_ca30_temperature") is None
        await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()
