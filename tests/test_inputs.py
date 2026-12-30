"""Push-button inputs: what each does by itself (DALI4sw banks) and event reporting."""
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant

from custom_components.foxtron_dali.const import DOMAIN

from .conftest import SWITCH_G6
from .test_init import settle, setup

FUNCTION = "sensor.b0_ca10_in{}_function"
REPORTING = "switch.b0_ca10_in{}_reports_presses"


async def test_read_and_show_input_functions(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    assert hass.states.get(FUNCTION.format(0)).state == STATE_UNKNOWN
    assert hass.states.get(REPORTING.format(0)).state == STATE_UNKNOWN

    await hass.services.async_call("button", "press", {"entity_id": "button.b0_ca10_read_input_settings"}, blocking=True)
    await hass.async_block_till_done()

    states = [hass.states.get(FUNCTION.format(i)).state for i in range(4)]
    assert states == ["local", "controller", "unused", "other_device"]
    attrs = hass.states.get(FUNCTION.format(0)).attributes
    assert attrs["targets"] == ["G6"] and attrs["sets_fade"] is False
    assert attrs["lighting_based"] == ["G6"]
    assert attrs["short_press"] == ["RecallMaxLevel → G6; next sequence 1", "Off → G6; next sequence 0"]
    assert hass.states.get(FUNCTION.format(1)).attributes["reports"] == ["short_press"]
    assert [hass.states.get(REPORTING.format(i)).state for i in range(4)] == [STATE_OFF, STATE_ON, STATE_OFF, STATE_OFF]

    # Kept across a reload without reading again.
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert hass.states.get(FUNCTION.format(0)).state == "local"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_turn_reporting_on_and_off(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    await hass.services.async_call("switch", "turn_on", {"entity_id": REPORTING.format(2)}, blocking=True)
    await settle(hass)
    assert fake_bus.filters[(10, 2)] == 4 | 16 | 32 | 64
    assert fake_bus.schemes[(10, 2)] == 2  # device/instance, so the events say which input
    state = hass.states.get(REPORTING.format(2))
    assert state.state == STATE_ON
    assert state.attributes["reports"] == ["short_press", "long_press_start", "long_press_repeat", "long_press_stop"]
    assert state.attributes["event_scheme"] == 2
    await hass.services.async_call("switch", "turn_off", {"entity_id": REPORTING.format(2)}, blocking=True)
    await settle(hass)
    assert fake_bus.filters[(10, 2)] == 0
    assert hass.states.get(REPORTING.format(2)).state == STATE_OFF
    await hass.config_entries.async_unload(entry.entry_id)


async def test_read_inputs_action(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    result = await hass.services.async_call(DOMAIN, "read_inputs", {"bus": "b0"}, blocking=True, return_response=True)
    assert result == {"inputs": 4, "dali4sw": 3}
    assert hass.states.get(FUNCTION.format(2)).state == "unused"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_switch_input_reports_pressed_and_released(hass: HomeAssistant, fake_bus) -> None:
    fake_bus.banks[10][6] = SWITCH_G6
    entry = await setup(hass, fake_bus)
    await hass.services.async_call(DOMAIN, "read_inputs", {"bus": "b0"}, blocking=True, return_response=True)
    assert hass.states.get(REPORTING.format(2)).attributes["event_scheme"] == 0
    await hass.services.async_call("switch", "turn_on", {"entity_id": REPORTING.format(2)}, blocking=True)
    await settle(hass)
    assert fake_bus.filters[(10, 2)] == 1 | 2
    assert hass.states.get(REPORTING.format(2)).attributes["reports"] == ["button_released", "button_pressed"]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_scheme_left_alone_when_right(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    await hass.services.async_call(DOMAIN, "read_inputs", {"bus": "b0"}, blocking=True, return_response=True)
    n = len(fake_bus.received)
    await hass.services.async_call("switch", "turn_on", {"entity_id": REPORTING.format(0)}, blocking=True)
    await settle(hass)
    assert fake_bus.filters[(10, 0)] == 4 | 16 | 32 | 64
    sent = [f.payload for f in fake_bus.received[n:] if f.payload[0] in (11, 1)]
    assert not any(p[2] == 24 and p[5] == 0x67 for p in sent)  # no SET EVENT SCHEME
    await hass.config_entries.async_unload(entry.entry_id)


async def test_factory_scheme_0_shows_off_until_turned_on(hass: HomeAssistant, fake_bus) -> None:
    """A factory-state DALI4sw has event_filter=244 but event_scheme=0 (no device address):
    HA cannot receive its presses, so the switch must show OFF until turned ON (scheme -> 2)."""
    fake_bus.filters[(10, 2)] = 244
    fake_bus.schemes[(10, 2)] = 0
    entry = await setup(hass, fake_bus)
    await hass.services.async_call(DOMAIN, "read_inputs", {"bus": "b0"}, blocking=True, return_response=True)
    state = hass.states.get(REPORTING.format(2))
    assert state.state == STATE_OFF
    assert state.attributes["event_filter"] == 244
    assert state.attributes["event_scheme"] == 0
    await hass.services.async_call("switch", "turn_on", {"entity_id": REPORTING.format(2)}, blocking=True)
    await settle(hass)
    assert fake_bus.schemes[(10, 2)] == 2
    assert hass.states.get(REPORTING.format(2)).state == STATE_ON
    await hass.config_entries.async_unload(entry.entry_id)

