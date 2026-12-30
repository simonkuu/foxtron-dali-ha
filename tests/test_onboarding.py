"""Setting up an installation from HA: new devices, groups, scenes, address moves, relay
settings, backup export (foxtron-dali-lib D29-D31)."""
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.foxtron_dali.const import CONF_SCENES, DOMAIN
from foxdali import wire
from foxdali.dalitouch import TouchError
from foxdali.fake import FakeBus

from .conftest import bank2
from .test_init import settle, setup
from .test_transitions import frames


async def options(hass: HomeAssistant, entry, step: str, user_input: dict | None = None):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU and step in result["menu_options"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": step})
    if user_input is not None:
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    return result


async def test_new_gear_get_addresses_and_entities(hass: HomeAssistant, fake_bus: FakeBus) -> None:
    entry = await setup(hass, fake_bus)
    fake_bus.new_units.extend(FakeBus({}, new_gear=[{"device_type": 6}, {"device_type": 6}]).new_units)
    result = await options(hass, entry, "commission", {"kind": "gear"})
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "commission_done"
    assert result["description_placeholders"] == {"found": "A0, A3", "unverified": "–", "left": "0"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)  # reloaded: wait for the link
    assert sorted(fake_bus.gear) == [0, 1, 2, 3, 5]
    assert hass.states.get("light.b0_a0") is not None and hass.states.get("light.b0_a3") is not None
    entry = hass.config_entries.async_get_entry(entry.entry_id)
    assert [g.address for g in entry.runtime_data.scans["b0"].gear] == [0, 1, 2, 3, 5]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_group_members_written(hass: HomeAssistant, fake_bus: FakeBus) -> None:
    entry = await setup(hass, fake_bus)
    result = await options(hass, entry, "groups")
    assert result["step_id"] == "group_pick"  # one bus: no bus to pick
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"group": "3"})
    assert result["step_id"] == "group_members"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"members": ["1", "5"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)
    assert fake_bus.gear[2]["groups"] == [] and fake_bus.gear[5]["groups"] == [3]
    assert hass.states.get("light.dali_b0_g3").attributes["members"] == ["A1", "A5"]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_scene_stored_from_the_current_state_and_named(hass: HomeAssistant, fake_bus: FakeBus) -> None:
    entry = await setup(hass, fake_bus)
    fake_bus.levels[1], fake_bus.levels[2] = 120, 0
    result = await options(hass, entry, "scenes", {"scene": "4"})
    assert result["step_id"] == "scene_edit"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"lights": ["1", "2"], "action": "store", "name": "Evening"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)
    assert fake_bus.gear[1]["scenes"] == {4: 120} and fake_bus.gear[2]["scenes"] == {4: 0}
    entry = hass.config_entries.async_get_entry(entry.entry_id)
    assert entry.options[CONF_SCENES] == {"b0": {"4": "Evening"}}
    scene = next(s for s in hass.states.async_all("scene") if s.attributes.get("dali_scene") == 4)
    n = len(fake_bus.received)
    await hass.services.async_call("scene", "turn_on", {"entity_id": scene.entity_id}, blocking=True)
    assert frames(fake_bus, n) == [0xFF14]  # GO TO SCENE 4, broadcast
    result = await options(hass, entry, "scenes", {"scene": "4"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"lights": ["2"], "action": "remove", "name": "Evening"})
    await settle(hass)
    assert fake_bus.gear[2]["scenes"] == {} and fake_bus.gear[1]["scenes"] == {4: 120}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_change_address_keeps_names_and_entity_ids(hass: HomeAssistant, fake_bus: FakeBus) -> None:
    entry = await setup(hass, fake_bus)
    devs = dr.async_get(hass)
    device = devs.async_get_device_by_identifier((DOMAIN, f"{entry.unique_id}_b0_A5"), entry.entry_id)
    devs.async_update_device(device.id, name_by_user="Desk")
    await hass.services.async_call(DOMAIN, "change_address", {"bus": "b0", "from": 5, "to": 20}, blocking=True)
    await settle(hass)
    assert sorted(fake_bus.gear) == [1, 2, 20]
    moved = devs.async_get(device.id)
    assert (DOMAIN, f"{entry.unique_id}_b0_A20") in moved.identifiers and moved.name_by_user == "Desk"
    ent = er.async_get(hass).async_get("light.b0_a5")
    assert ent.unique_id == f"{entry.unique_id}_b0_A20"
    assert hass.states.get("light.b0_a5").state != "unavailable"
    from homeassistant.exceptions import ServiceValidationError
    with pytest.raises(ServiceValidationError, match="already in use"):
        await hass.services.async_call(DOMAIN, "change_address", {"bus": "b0", "from": 1, "to": 2}, blocking=True)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_replaced_unit_back_at_its_address_keeps_the_address_entities(
        hass: HomeAssistant, fake_bus: FakeBus) -> None:
    """A5 loses its address (replaced, or cleared), gets A0 from New devices, moves back to A5:
    light.b0_a5 stays and the temporary light.b0_a0 goes."""
    entry = await setup(hass, fake_bus)
    fake_bus._move("gear", 5, 0xFF)  # the unit at A5 has no address now
    result = await options(hass, entry, "commission", {"kind": "gear"})
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_configure(result["flow_id"])
    assert result["description_placeholders"]["found"] == "A0"
    await hass.config_entries.options.async_configure(result["flow_id"], {})
    await settle(hass)
    assert hass.states.get("light.b0_a0") is not None
    await hass.services.async_call(DOMAIN, "change_address", {"bus": "b0", "from": 0, "to": 5}, blocking=True)
    await settle(hass)
    reg = er.async_get(hass)
    assert reg.async_get("light.b0_a0") is None
    assert reg.async_get("light.b0_a5").unique_id == f"{entry.unique_id}_b0_A5"
    assert hass.states.get("light.b0_a5").state != "unavailable"
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert not any((DOMAIN, f"{entry.unique_id}_b0_A0") in d.identifiers for d in devices)
    await hass.config_entries.async_unload(entry.entry_id)


def relay_banks(firmware=(4, 10), position=0, serial=0x12) -> dict:
    b0 = bytearray(21)
    b0[0], b0[2], b0[9], b0[10], b0[18] = 20, 3, *firmware, serial
    return {0: bytes(b0), 2: bank2(b"DALIrel4", 7), 3: bytes([5, 0, 0xFF, position, 255, 255])}


def relay_fake(**gear) -> FakeBus:
    fake = FakeBus({a: 0 for a in gear}, gear={a: {"device_type": 7, "banks": b} for a, b in gear.items()})
    fake.relay_pairs[6] = 7
    fake.lockless |= {("gear", a, 3) for a in gear}
    return fake


@pytest.fixture
async def relay_bus(socket_enabled):
    """A6 and A7: the first pair of a DALIrel4 at 4.10; A8: a DALIrel4 at 2.0 (another unit)."""
    fake = relay_fake(**{"6": relay_banks(position=0), "7": relay_banks(position=1),
                         "8": relay_banks((2, 0), position=1, serial=0x34)})
    fake.levels = {int(a): v for a, v in fake.levels.items()}
    fake.gear = {int(a): v for a, v in fake.gear.items()}
    await fake.start()
    yield fake
    await fake.stop()


async def select_mode(hass: HomeAssistant, entity_id: str, option: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": entity_id, "option": option},
                                   blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_relay_pair_blinds_and_back(hass: HomeAssistant, relay_bus: FakeBus) -> None:
    from homeassistant.exceptions import HomeAssistantError
    entry = await setup(hass, relay_bus)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("select.b0_a6_relay_mode").state == "standard"
    assert hass.states.get("number.b0_a6_run_time").state == "unavailable"  # standard mode
    with pytest.raises(HomeAssistantError, match="second relay of its pair"):
        await select_mode(hass, "select.b0_a7_relay_mode", "blinds")
    await select_mode(hass, "select.b0_a6_relay_mode", "blinds")
    assert relay_bus.gear[6]["mode"] == 0x81 and 7 not in relay_bus.gear
    assert hass.states.get("switch.b0_a7").state == "unavailable"
    assert hass.states.get("select.b0_a7_relay_mode").state == "unavailable"
    await hass.services.async_call("number", "set_value", {"entity_id": "number.b0_a6_run_time", "value": 45},
                                   blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": "number.b0_a6_safe_delay", "value": 300},
                                   blocking=True)
    assert relay_bus.gear[6]["banks"][3][4:6] == bytearray([45, 30])
    assert hass.states.get("number.b0_a6_run_time").state == "45"

    # The pair is remembered across a restart, and standard mode gives A7 back its address.
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("switch.b0_a7").state == "unavailable"
    await select_mode(hass, "select.b0_a6_relay_mode", "standard")
    assert relay_bus.gear[6]["mode"] == 0 and relay_bus.gear[7]["banks"][3][3] == 1
    assert hass.states.get("switch.b0_a7").state != "unavailable"
    assert hass.states.get("select.b0_a7_relay_mode").state == "standard"
    assert entry.runtime_data.relay_pairs == {"b0": {}}

    with pytest.raises(HomeAssistantError, match="firmware 2.0 is not verified"):
        await select_mode(hass, "select.b0_a8_relay_mode", "blinds")
    assert "mode" not in relay_bus.gear[8]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_relay_pair_set_up_elsewhere_gets_the_next_address(hass: HomeAssistant, socket_enabled) -> None:
    """A6 was put in blinds mode by another tool: A7 is not on the bus and HA has never seen it."""
    from foxdali.fake import _Unit
    fake = relay_fake(**{"6": relay_banks(position=0)})
    fake.levels = {6: 0}
    fake.gear = {6: fake.gear["6"]}
    fake.gear[6]["mode"] = 0x81
    fake._silent[6] = (_Unit("gear", {"device_type": 7, "banks": {a: bytearray(b) for a, b in
                                                                  relay_banks(position=1).items()}}), 7)
    await fake.start()
    try:
        entry = await setup(hass, fake)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get("switch.b0_a7") is None
        with patch("custom_components.foxtron_dali.hub.persistent_notification.async_create") as note:
            await select_mode(hass, "select.b0_a6_relay_mode", "standard")
        await settle(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert fake.gear[7]["banks"][3][3] == 1
        assert hass.states.get("switch.b0_a7") is not None
        assert "now has A7" in note.call_args.args[1]
        await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await fake.stop()


async def test_export_config_and_identify_device(hass: HomeAssistant, fake_bus: FakeBus) -> None:
    entry = await setup(hass, fake_bus)
    with patch("foxdali.backup.dalitouch.read_config", AsyncMock(side_effect=TouchError("no panel"))):
        result = await hass.services.async_call(DOMAIN, "export_config", {}, blocking=True, return_response=True)
    path = Path(result["files"][0])
    assert path.parent == Path(hass.config.path("foxtron_dali")) and "-b0-" in path.name
    data = json.loads(path.read_text())
    assert [g["address"] for g in data["gear"]] == [1, 2, 5] and data["devices"][0]["address"] == 10
    assert data["gear"][0]["groups"] == [3]
    n = len(fake_bus.received)
    await hass.services.async_call("button", "press", {"entity_id": "button.b0_ca10_identify"}, blocking=True)
    sent = [f.payload for f in fake_bus.received[n:] if f.payload[0] in (wire.SEND, wire.SEND_SIGNED)]
    assert [int.from_bytes(p[3:6], "big") for p in sent if p[2] == 24] == [0x15FE00, 0x15FE00]  # cA10, sent twice
    await hass.config_entries.async_unload(entry.entry_id)
