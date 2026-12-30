"""Phase 2 integration tests: DALI4sw presets wizard, DALImiw/DALImiwe motion control (wizard +
device config entities), DALItouch discovery/services/editor and HA-entity panel controls."""
import asyncio
from datetime import datetime
from pathlib import Path

import pytest

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from custom_components.foxtron_dali.const import CONF_TOUCH_BINDINGS, DOMAIN
from foxdali import dali4sw, dalitouch, motion
from foxdali.fake import FakeBus, FakeTouchPanel

from .conftest import NOTHING, bank2, dali4sw_bank
from .test_init import settle, setup
from .test_onboarding import options
from .test_transitions import frames


def bank0(fw: tuple[int, int], last_bank: int = 7) -> bytes:
    b = bytearray(21)
    b[0], b[2], b[9], b[10] = 20, last_bank, *fw
    return bytes(b)


def motion_bank(group: int = 3, level: int = 180, enabled: bool = True) -> bytes:
    b = bytearray(motion.BANK_SIZE)
    b[0] = motion.LAST_LOCATION
    b[2] = 0xFF
    b[5], b[6] = 0xFF, 0xFF
    b[motion.OFF_MODE] = (0x80 | motion.MODE_ENABLE) if enabled else motion.MODE_DISABLE
    b[motion.OFF_PRESENCE_LEVEL] = level
    b[motion.OFF_ABSENCE_LEVEL] = 80
    b[motion.OFF_FADE_ON] = 1
    b[motion.OFF_PRESENCE_TIME] = 4  # 120 s
    b[motion.OFF_FADE_TO_ABSENCE] = 1
    b[motion.OFF_ABSENCE_TIME] = 1  # 30 s
    b[motion.OFF_FADE_TO_OFF] = 1
    b[motion.OFF_DEAD_TIME] = 60
    b[motion.OFF_SENSITIVITY] = 30
    b[motion.OFF_LED] = motion.LED_AUTO
    b[motion.OFF_SCENES:motion.OFF_SCENES + 16] = b"\xff" * 16
    b[motion.OFF_GROUP] = group
    return bytes(b)


def sample_touch(fw: tuple[int, int, int, int] = (1, 0, 2, 5)) -> dalitouch.TouchConfig:
    raw = bytearray(75)
    raw[0] = 0x46
    raw[1:5] = bytes(fw)
    return dalitouch.TouchConfig(
        program_version=".".join(str(x) for x in fw),
        name="Test panel",
        version="1.0",
        password="",
        theme=0,
        screens=[
            dalitouch.Screen("Main", 2, 0x82, 0, [
                dalitouch.Control("Ceiling", 6, "G3", None, 0, 254, (0, 0), (1, 2), 0),
            ]),
        ],
        raw=bytes(raw),
    )


def touch_memory(cfg: dalitouch.TouchConfig) -> dict[int, bytes]:
    mem: dict[int, bytearray] = {}
    for block, data in cfg.blocks(datetime(2026, 1, 2, 3, 4)):
        mem.setdefault(block.bank, bytearray(256))[block.offset:block.offset + block.length] = data
    return {b: bytes(v) for b, v in mem.items()}


@pytest.fixture
async def phase2_bus(socket_enabled):
    """Invented bus with 2 lights, a DALI4sw (4.7), an unverified DALI4sw (3.0), a DALImiw (1.2),
    a DALImiwe (1.2), and a DALItouch panel at DT0."""
    custom_in1 = dali4sw_bank({4: 0}, [[0xC1, 0, 0x86, 144]])  # custom DAPC 144 -> G3
    fake = FakeBus(
        {1: 0, 2: 0},
        gear={1: {"groups": [3]}, 2: {"groups": [3]}},
        devices={10: [1, 1, 1, 1], 11: [1, 1, 1, 1], 20: [3, 4], 21: [3]},
        banks={
            10: {0: bank0((4, 7), 7), 2: bank2(b"DALI4sw", 5), 4: NOTHING, 5: custom_in1, 6: NOTHING, 7: NOTHING},
            11: {0: bank0((3, 0), 7), 2: bank2(b"DALI4sw", 5), 4: NOTHING, 5: NOTHING, 6: NOTHING, 7: NOTHING},
            20: {0: bank0((1, 2), 5), 2: bank2(b"DALImiw", 20), 4: motion_bank(group=3, level=180, enabled=True)},
            21: {0: bank0((1, 2), 4), 2: bank2(b"DALImiwe", 18), 4: motion_bank(group=5, level=254, enabled=False)},
        },
        filters={(10, 0): 0, (10, 1): 4, (20, 0): 7, (21, 0): 7},
        schemes={(10, 0): 2, (10, 1): 2, (20, 0): 2, (21, 0): 2},
        touch=[FakeTouchPanel(0, touch_memory(sample_touch()))],
    )
    await fake.start()
    yield fake
    await fake.stop()


async def test_dali4sw_preset_wizard_and_custom_protection(hass: HomeAssistant, phase2_bus: FakeBus) -> None:
    entry = await setup(hass, phase2_bus)
    # 1. Write a 'dim' preset on cA10 IN0 (currently empty) with event reporting enabled.
    result = await options(hass, entry, "buttons_sensors")
    assert result["step_id"] == "device_pick"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"device": "10"})
    assert result["step_id"] == "button_input"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"instance": "0"})
    assert result["step_id"] == "button_edit"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"preset": "dim", "target": "G3", "scene": 0, "report_events": True})
    assert result["step_id"] == "button_confirm"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)
    cfg = dali4sw.decode(bytes(phase2_bus.banks[10][4]), 0)
    assert dali4sw.detect_preset(cfg) == dali4sw.Preset("dim", "G3")
    assert phase2_bus.filters[(10, 0)] == dali4sw.REPORT_PRESSES
    fn_state = hass.states.get("sensor.b0_ca10_in0_function")
    assert fn_state.state == "local" and fn_state.attributes["preset"] == "dim"

    # 2. Custom configuration on cA10 IN1 requires explicit overwrite confirmation.
    result = await options(hass, entry, "buttons_sensors")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"device": "10"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"instance": "1"})
    assert result["step_id"] == "button_edit"
    assert result["description_placeholders"]["custom_note"] == "custom"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"preset": "toggle", "target": "A1", "scene": 0, "report_events": False})
    assert result["step_id"] == "button_confirm"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"confirm_overwrite": False})
    assert result["errors"]["confirm_overwrite"] == "confirm_required"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"confirm_overwrite": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dali4sw.detect_preset(dali4sw.decode(bytes(phase2_bus.banks[10][5]), 1)) == dali4sw.Preset("toggle", "A1")
    assert phase2_bus.filters[(10, 1)] == 0

    # 3. Unverified firmware on cA11 is refused cleanly.
    result = await options(hass, entry, "buttons_sensors")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"device": "11"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"instance": "0"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"preset": "off", "target": "A1", "scene": 0, "report_events": True})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["errors"]["base"] == "write_failed"
    assert "not verified" in result["description_placeholders"]["error"]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_motion_entities_and_wizard(hass: HomeAssistant, phase2_bus: FakeBus) -> None:
    entry = await setup(hass, phase2_bus)
    await settle(hass)

    # DALImiw (cA20) has sensitivity; DALImiwe (cA21) does not.
    assert hass.states.get("select.b0_ca20_motion_control").state == "enabled"
    assert hass.states.get("select.b0_ca20_luminaire_group").state == "G3"
    assert hass.states.get("number.b0_ca20_presence_level").state == "180"
    assert hass.states.get("number.b0_ca20_sensitivity").state == "30"
    assert hass.states.get("sensor.b0_ca20_motion_control").state == "enabled"
    assert hass.states.get("select.b0_ca21_motion_control").state == "disabled"
    assert hass.states.get("number.b0_ca21_sensitivity") is None

    # Device-page config entities write straight to bank 4.
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.b0_ca20_motion_control", "option": "only_off"}, blocking=True)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.b0_ca20_presence_level", "value": 210}, blocking=True)
    await hass.services.async_call(
        "number", "set_value", {"entity_id": "number.b0_ca20_sensitivity", "value": 45}, blocking=True)
    await settle(hass)
    s = motion.decode(bytes(phase2_bus.banks[20][4]), 0)
    assert s.effective_mode == "only_off" and s.presence_level == 210 and s.sensitivity == 45
    assert hass.states.get("sensor.b0_ca20_motion_control").state == "only_off"

    # Options-flow wizard configures DALImiwe (cA21).
    result = await options(hass, entry, "buttons_sensors")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"device": "21"})
    assert result["step_id"] == "motion_edit"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "mode": "enabled", "luminaire_group": "G3", "presence_level": 200, "absence_level": 50,
        "presence_time": 180, "absence_mode": "absence_off", "absence_time": 30,
        "dead_time": 60, "dead_time_infinite": True, "led": "off", "report_events": True,
    })
    assert result["type"] is FlowResultType.CREATE_ENTRY
    s21 = motion.decode(bytes(phase2_bus.banks[21][4]), 0)
    assert s21.effective_mode == "enabled" and s21.luminaire_group == 3 and s21.presence_level == 200
    assert s21.presence_time_seconds == 180 and s21.absence_time == motion.ABSENCE_OFF
    assert s21.dead_time == motion.DEAD_TIME_INFINITE and s21.led == motion.LED_OFF
    assert hass.states.get("select.b0_ca21_motion_control").state == "enabled"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_dalitouch_services_find_and_editor(hass: HomeAssistant, phase2_bus: FakeBus) -> None:
    entry = await setup(hass, phase2_bus)

    # 1. touch_find discovers DT0, creates panel device + info sensor + read button.
    res = await hass.services.async_call(
        DOMAIN, "touch_find", {"bus": "b0", "max_panel": 2}, blocking=True, return_response=True)
    assert res == {"panels": {"b0": [0]}}
    await settle(hass)
    assert hass.states.get("sensor.b0_dalitouch_0_controls").state == "1"
    devs = dr.async_get(hass)
    assert devs.async_get_device_by_identifier((DOMAIN, f"{entry.unique_id}_b0_DT0"), entry.entry_id) is not None

    # 2. touch_read with save=True writes JSON under /config/foxtron_dali/.
    read_res = await hass.services.async_call(
        DOMAIN, "touch_read", {"bus": "b0", "panel": 0, "save": True}, blocking=True, return_response=True)
    assert read_res["config"]["name"] == "Test panel"
    assert Path(read_res["file"]).exists()

    # 3. touch_write defaults to dry_run (backup saved, diff returned, panel untouched).
    edited = read_res["config"]
    edited["screens"][0]["controls"][0]["name"] = "Living ceiling"
    dry = await hass.services.async_call(
        DOMAIN, "touch_write", {"bus": "b0", "panel": 0, "config": edited}, blocking=True, return_response=True)
    assert dry["dry_run"] is True and dry["written"] is False
    assert Path(dry["backup"]).exists()
    assert any("Living ceiling" in c for c in dry["changes"])
    assert phase2_bus.touch[0].writes == []

    # 4. touch_write with apply=True writes and reads back verified.
    applied = await hass.services.async_call(
        DOMAIN, "touch_write", {"bus": "b0", "panel": 0, "config": edited, "apply": True},
        blocking=True, return_response=True)
    assert applied["written"] is True and applied["verified"] is True
    assert len(phase2_bus.touch[0].writes) > 0

    # 5. Options-flow screen & control editor adds a control and writes it to the panel.
    result = await options(hass, entry, "touch")
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "touch_edit"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"panel": 0})
    assert result["step_id"] == "touch_screens"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"screen": "0"})
    assert result["step_id"] == "touch_screen_edit"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Main", "columns": 2, "icon": 0, "action": "add_control"})
    assert result["step_id"] == "touch_control_edit"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "name": "Lamp", "function": "5", "target": "A1", "scene": 0, "value": 0, "fade": "none",
        "row": 0, "col": 0, "rows": 0, "cols": 0, "icon": 255,
    })
    assert result["step_id"] == "touch_screen_edit"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "Main", "columns": 2, "icon": 0, "action": "write"})
    assert result["step_id"] == "touch_confirm"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)
    assert hass.states.get("sensor.b0_dalitouch_0_controls").state == "2"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_dalitouch_ha_entity_control_and_two_way_bridge(hass: HomeAssistant, phase2_bus: FakeBus) -> None:
    """Add a panel control for an HA cover + switch; verify Panel->HA DALI-curve commands,
    HA->Panel feedback, and binding removal."""
    entry = await setup(hass, phase2_bus)
    hass.states.async_set("cover.living_blind", "open", {"friendly_name": "Living blind", "current_position": 100})
    hass.states.async_set("switch.tv_power", "off", {"friendly_name": "TV"})

    cover_calls: list[ServiceCall] = []
    hass.services.async_register("cover", "set_cover_position", lambda c: cover_calls.append(c))
    ha_calls: list[ServiceCall] = []
    hass.services.async_register("homeassistant", "turn_on", lambda c: ha_calls.append(c))
    hass.services.async_register("homeassistant", "turn_off", lambda c: ha_calls.append(c))

    # Add slider control for cover.living_blind -> auto-picks free high address A63.
    result = await options(hass, entry, "touch")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "touch_entity"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"panel": 0})
    assert result["step_id"] == "touch_entity_config"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "screen": "0", "entity_id": "cover.living_blind", "kind": "auto", "address": 63, "icon": 6,
    })
    assert result["step_id"] == "touch_entity_confirm"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)

    assert len(entry.options[CONF_TOUCH_BINDINGS]) == 1
    assert entry.options[CONF_TOUCH_BINDINGS][0]["address"] == 63
    assert entry.options[CONF_TOUCH_BINDINGS][0]["kind"] == "slider"

    # Panel -> HA: DAPC 227 on A63 (48 % on the IEC 62386-102 DALI dimming curve).
    phase2_bus.inject(16, (63 << 9) | 227)
    await asyncio.sleep(0.55)  # wait past slow-slider debounce (0.4 s)
    await hass.async_block_till_done()
    assert len(cover_calls) == 1
    assert cover_calls[0].data == {"entity_id": "cover.living_blind", "position": 48}

    # HA -> Panel feedback: cover moves to 48 % -> HA sends DAPC 227 to A63 (ours=True, no loop!).
    n = len(phase2_bus.received)
    hass.states.async_set("cover.living_blind", "open", {"friendly_name": "Living blind", "current_position": 48})
    await settle(hass)
    assert ((63 << 9) | 227) in frames(phase2_bus, n)
    assert len(cover_calls) == 1  # feedback frame did NOT trigger cover service again

    # Add a toggle binding for switch.tv_power on A62, test toggle + remove_from_panel.
    result = await options(hass, entry, "touch")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "touch_entity"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"panel": 0})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {
        "screen": "0", "entity_id": "switch.tv_power", "kind": "toggle", "address": 62, "icon": 255,
    })
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)

    # Panel sends RecallMaxLevel to A62 -> homeassistant.turn_on(switch.tv_power).
    phase2_bus.inject(16, ((62 << 1) | 1) << 8 | 0x05)
    await settle(hass)
    assert any(c.service == "turn_on" and c.data["entity_id"] == "switch.tv_power" for c in ha_calls)

    # HA switch turns on -> RecallMaxLevel sent back to A62.
    n = len(phase2_bus.received)
    hass.states.async_set("switch.tv_power", "on", {"friendly_name": "TV"})
    await settle(hass)
    assert ((((62 << 1) | 1) << 8) | 0x05) in frames(phase2_bus, n)

    # Remove the A62 binding and delete its control from the panel.
    bid = next(b["id"] for b in entry.options[CONF_TOUCH_BINDINGS] if b["address"] == 62)
    result = await options(hass, entry, "touch")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "touch_bindings"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"binding": bid, "remove_from_panel": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)
    assert [b["address"] for b in entry.options[CONF_TOUCH_BINDINGS]] == [63]
    await hass.config_entries.async_unload(entry.entry_id)
