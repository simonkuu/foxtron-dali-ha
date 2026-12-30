"""The whole integration against a fake converter port (foxdali.fake.FakeBus)."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_DEVICE, CONF_HOST, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.foxtron_dali.const import CONF_BUSES, CONF_SCAN_DEVICES, DOMAIN
from foxdali import NoReply
from foxdali.fake import FakeBus


async def setup(hass: HomeAssistant, fake) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id="127.0.0.1", data={
        CONF_HOST: "127.0.0.1", CONF_BUSES: {"b0": fake.port}, CONF_SCAN_DEVICES: True})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def settle(hass: HomeAssistant) -> None:
    await asyncio.sleep(0.2)
    await hass.async_block_till_done()


async def test_entities_from_the_scan(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    for entity_id in ("light.b0_a1", "light.b0_a2", "light.b0_a5", "light.dali_b0_g3",
                      "event.b0_ca10_in0", "event.b0_ca10_in3"):
        assert hass.states.get(entity_id) is not None, entity_id
    assert hass.states.get("light.b0_a1").state == STATE_OFF
    assert hass.states.get("light.dali_b0_g3").attributes["members"] == ["A1", "A2"]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_light_commands(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    await hass.services.async_call("light", "turn_on", {"entity_id": "light.b0_a1", "brightness": 255}, blocking=True)
    await settle(hass)
    assert fake_bus.levels[1] == 254
    state = hass.states.get("light.b0_a1")
    assert state.state == STATE_ON and state.attributes["brightness"] == 255
    await hass.services.async_call("light", "turn_off", {"entity_id": "light.dali_b0_g3"}, blocking=True)
    await settle(hass)
    assert hass.states.get("light.b0_a1").state == STATE_OFF
    await hass.config_entries.async_unload(entry.entry_id)


async def test_button_event_and_bus_events(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    inputs, commands = [], []
    hass.bus.async_listen(f"{DOMAIN}_input", lambda e: inputs.append(e.data))
    hass.bus.async_listen(f"{DOMAIN}_command", lambda e: commands.append(e.data))
    fake_bus.inject(24, 0x148802)  # cA10 IN2 short press
    fake_bus.inject(16, 0x8464)    # G2 DAPC 100, from a wall button
    await settle(hass)
    assert hass.states.get("event.b0_ca10_in2").attributes["event_type"] == "short_press"
    assert {k: inputs[0][k] for k in ("bus", "device", "instance", "event")} == {
        "bus": "b0", "device": 10, "instance": 2, "event": "short_press"}
    assert (commands[0]["command"], commands[0]["target"], commands[0]["ours"]) == ("DAPC", "G2", False)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_link_down_makes_entities_unavailable(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    await fake_bus.stop()
    await settle(hass)
    assert hass.states.get("light.b0_a1").state == STATE_UNAVAILABLE
    await hass.config_entries.async_unload(entry.entry_id)


async def test_scan_cut_off_retries_setup(hass: HomeAssistant, fake_bus) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id="127.0.0.1", data={
        CONF_HOST: "127.0.0.1", CONF_BUSES: {"b0": fake_bus.port}, CONF_SCAN_DEVICES: True})
    entry.add_to_hass(hass)
    with patch("custom_components.foxtron_dali.hub.scan_bus", AsyncMock(side_effect=NoReply("b0: no reply"))):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_rescan_cut_off_is_an_error(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    with patch("custom_components.foxtron_dali.hub.scan_bus", AsyncMock(side_effect=NoReply("b0: no reply"))), \
            pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "rescan", {}, blocking=True)
    assert entry.state is ConfigEntryState.LOADED
    await hass.config_entries.async_unload(entry.entry_id)


async def test_send_command_service(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    fake_bus.levels[5] = 77
    result = await hass.services.async_call(DOMAIN, "send_command", {"bus": "b0", "frame": "0x0BA0"},
                                            blocking=True, return_response=True)
    assert result["answer"] == 77 and result["command"].startswith("QueryActualLevel")
    await hass.config_entries.async_unload(entry.entry_id)


async def test_serial_converter_entry(hass: HomeAssistant) -> None:
    """A DALIusb or DALI232: one bus on a serial port (here a pseudo-terminal)."""
    fake = FakeBus({1: 0})
    entry = MockConfigEntry(domain=DOMAIN, unique_id="serial_4242", data={
        CONF_DEVICE: fake.start_pty(), CONF_BUSES: {"b0": 0}, CONF_SCAN_DEVICES: False})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call("light", "turn_on", {"entity_id": "light.b0_a1", "brightness": 255}, blocking=True)
    assert fake.levels[1] == 254
    await hass.config_entries.async_unload(entry.entry_id)
    await fake.stop()

