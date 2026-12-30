"""Tests for shared onboarding HA services and the built-in HA Assist LLM API (llm_api.py)."""
from types import SimpleNamespace
from unittest.mock import patch
import sys

import probatio as pb
import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import area_registry as ar, device_registry as dr, llm

from custom_components.foxtron_dali.const import CONF_TOUCH_BINDINGS, DOMAIN
from foxdali import dali4sw, motion
from foxdali.fake import FakeBus

from .test_init import settle, setup
from .test_phase2 import phase2_bus  # noqa: F401 (pytest fixture)


def _llm_ctx() -> llm.LLMContext:
    return llm.LLMContext(
        platform="test",
        context=Context(),
        language="en",
        assistant="conversation",
        device_id=None,
    )


async def test_llm_api_registration_schemas_and_onboarding_walkthrough(
    hass: HomeAssistant, phase2_bus: FakeBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Register Foxtron DALI LLM API, validate OpenAPI schemas, walk through list -> identify
    next unnamed -> name + assign area -> groups -> scenes -> button preset (with custom guard)
    -> motion -> DALItouch dry-run & apply -> remove binding -> unregister on unload."""
    # `APIInstance.async_call_tool` imports `homeassistant.components.conversation` solely for
    # trace logging, which pulls in optional `hassil` not installed in minimal test venvs.
    if "homeassistant.components.conversation" not in sys.modules:
        monkeypatch.setitem(
            sys.modules,
            "homeassistant.components.conversation",
            SimpleNamespace(
                ConversationTraceEventType=SimpleNamespace(TOOL_CALL="tool_call"),
                async_conversation_trace_append=lambda *a, **kw: None,
            ),
        )

    entry = await setup(hass, phase2_bus)
    api = llm.async_get_api(hass, DOMAIN, _llm_ctx())
    api_inst = await api
    assert api_inst.api.name == "Foxtron DALI"
    tool_names = {t.name for t in api_inst.tools}
    assert {
        "dali_list_installation", "dali_identify", "dali_name_device", "dali_commission",
        "dali_set_group", "dali_store_scene", "dali_read_button", "dali_set_button_preset",
        "dali_get_motion", "dali_set_motion", "dali_touch_read", "dali_add_touch_entity",
        "dali_remove_touch_binding", "dali_export_config",
    } <= tool_names
    for tool in api_inst.tools:
        assert tool.integration == DOMAIN
        assert pb.to_openapi(tool.parameters)["type"] == "object"

    async def call(tool_name: str, /, **args) -> llm.ToolResult:
        res = await api_inst.async_call_tool(llm.ToolInput(tool_name=tool_name, tool_args=args))
        assert isinstance(res, llm.ToolResult)
        return res

    # 1. List installation.
    listed = await call("dali_list_installation")
    assert not listed.error
    assert [g["address"] for g in listed.data["buses"]["b0"]["gear"]] == [1, 2]

    # 2. Identify next unnamed light (blinks A1) and name + place it into a new area.
    with patch("asyncio.sleep", return_value=None):
        ident = await call("dali_identify", bus="b0", next_unnamed=True)
    assert not ident.error and ident.data["address"] == 1 and ident.data["identified"] is True
    named = await call("dali_name_device", bus="b0", kind="gear", address=1, name="Dining table", area="Living room")
    assert not named.error and named.data["name"] == "Dining table" and named.data["area"] == "Living room"
    dev = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, f"{entry.unique_id}_b0_A1"), entry.entry_id)
    assert dev.name_by_user == "Dining table"
    assert ar.async_get(hass).async_get_area(dev.area_id).name == "Living room"

    # Next unnamed light is now A2.
    with patch("asyncio.sleep", return_value=None):
        ident2 = await call("dali_identify", bus="b0", next_unnamed=True)
    assert ident2.data["address"] == 2

    # 2b. Assign a group and store a scene through the LLM tools.
    grp = await call("dali_set_group", bus="b0", group=4, members=[1, 2])
    assert not grp.error and grp.data["members"] == [1, 2]
    await settle(hass)
    assert 4 in phase2_bus.gear[1]["groups"] and 4 in phase2_bus.gear[2]["groups"]
    phase2_bus.levels[1] = 180
    scn = await call("dali_store_scene", bus="b0", scene=1, lights=[1], name="Dinner")
    assert not scn.error and scn.data["scene"] == 1 and scn.data["name"] == "Dinner"
    await settle(hass)
    assert phase2_bus.gear[1]["scenes"][1] == 180

    # 3. Read custom DALI4sw input cA10 IN1 -> set_button_preset asks confirmation -> confirm writes.
    btn = await call("dali_read_button", bus="b0", device=10, instance=1)
    assert not btn.error and btn.data["inputs"]["IN1"]["preset"] == "custom"
    blocked = await call("dali_set_button_preset", bus="b0", device=10, instance=1, preset="toggle", target="A1")
    assert not blocked.error and blocked.data["requires_confirmation"] is True and blocked.data["written"] is False
    ok = await call("dali_set_button_preset", bus="b0", device=10, instance=1, preset="toggle", target="A1",
                    confirm_overwrite=True)
    assert not ok.error and ok.data["written"] is True
    assert dali4sw.detect_preset(dali4sw.decode(bytes(phase2_bus.banks[10][5]), 1)) == dali4sw.Preset("toggle", "A1")

    # 4. Read and update DALImiw motion settings.
    mot = await call("dali_get_motion", bus="b0", device=20)
    assert not mot.error and mot.data["settings"]["luminaire_group"] == "G3"
    mot_set = await call("dali_set_motion", bus="b0", device=20, mode="only_off", presence_level=190, sensitivity=40)
    assert not mot_set.error and mot_set.data["settings"]["presence_level"] == 190
    s20 = motion.decode(bytes(phase2_bus.banks[20][4]), 0)
    assert s20.effective_mode == "only_off" and s20.presence_level == 190 and s20.sensitivity == 40

    # 5. DALItouch read + add HA entity control (dry run first, then apply) + remove binding.
    hass.states.async_set("cover.living_blind", "open", {"friendly_name": "Living blind", "current_position": 50})
    tr = await call("dali_touch_read", bus="b0", panel=0)
    assert not tr.error and tr.data["name"] == "Test panel"
    dry = await call("dali_add_touch_entity", bus="b0", panel=0, screen=0, entity_id="cover.living_blind", apply=False)
    assert not dry.error and dry.data["dry_run"] is True and dry.data["written"] is False
    assert dry.data["binding"]["address"] == 63 and dry.data["binding"]["kind"] == "slider"
    applied = await call("dali_add_touch_entity", bus="b0", panel=0, screen=0, entity_id="cover.living_blind", apply=True)
    assert not applied.error and applied.data["written"] is True
    await settle(hass)
    assert len(entry.options[CONF_TOUCH_BINDINGS]) == 1

    rem = await call("dali_remove_touch_binding", binding_id="b0_DT0_A63", remove_from_panel=True)
    assert not rem.error and rem.data["removed"]["address"] == 63
    await settle(hass)
    assert entry.options[CONF_TOUCH_BINDINGS] == []

    # 6. Unloading the last entry unregisters the LLM API.
    await hass.config_entries.async_unload(entry.entry_id)
    assert DOMAIN not in {a.id for a in llm.async_get_apis(hass)}


async def test_onboarding_services(hass: HomeAssistant, phase2_bus: FakeBus) -> None:
    """Verify the shared HA onboarding services: commission, set_group, store_scene,
    set_button_preset (custom guard), set_motion, add_touch_entity, remove_touch_binding."""
    entry = await setup(hass, phase2_bus)

    # set_group
    res = await hass.services.async_call(
        DOMAIN, "set_group", {"bus": "b0", "group": 5, "members": [1]}, blocking=True, return_response=True)
    assert res == {"bus": "b0", "group": 5, "members": [1], "changed": 1}
    await settle(hass)
    assert 5 in phase2_bus.gear[1]["groups"]

    # store_scene
    phase2_bus.levels[1] = 150
    res = await hass.services.async_call(
        DOMAIN, "store_scene", {"bus": "b0", "scene": 2, "lights": [1], "name": "Movie"},
        blocking=True, return_response=True)
    assert res["scene"] == 2 and res["name"] == "Movie"
    await settle(hass)
    assert phase2_bus.gear[1]["scenes"][2] == 150

    # set_button_preset refuses custom without confirm_overwrite
    with pytest.raises(ServiceValidationError, match="custom configuration"):
        await hass.services.async_call(
            DOMAIN, "set_button_preset",
            {"bus": "b0", "device": 10, "instance": 1, "preset": "off", "target": "A1"}, blocking=True)
    res = await hass.services.async_call(
        DOMAIN, "set_button_preset",
        {"bus": "b0", "device": 10, "instance": 0, "preset": "on", "target": "A1", "report_events": True},
        blocking=True, return_response=True)
    assert res["preset"] == "on"

    # set_motion
    res = await hass.services.async_call(
        DOMAIN, "set_motion", {"bus": "b0", "device": 20, "presence_level": 175, "led": "off"},
        blocking=True, return_response=True)
    assert res["settings"]["presence_level"] == 175 and res["settings"]["led"] == "off"

    # add_touch_entity (dry-run default) -> apply -> remove_touch_binding
    hass.states.async_set("switch.fan", "off", {"friendly_name": "Fan"})
    dry = await hass.services.async_call(
        DOMAIN, "add_touch_entity", {"bus": "b0", "entity_id": "switch.fan"}, blocking=True, return_response=True)
    assert dry["dry_run"] is True and dry["written"] is False
    applied = await hass.services.async_call(
        DOMAIN, "add_touch_entity", {"bus": "b0", "entity_id": "switch.fan", "apply": True},
        blocking=True, return_response=True)
    assert applied["written"] is True
    bid = applied["binding"]["id"]
    await hass.services.async_call(DOMAIN, "remove_touch_binding", {"binding_id": bid}, blocking=True)
    assert entry.options[CONF_TOUCH_BINDINGS] == []
    await hass.config_entries.async_unload(entry.entry_id)
