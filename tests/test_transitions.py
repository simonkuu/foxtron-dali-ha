"""Transitions: fade time written before the command and restored after it (fade.py, D25)."""
from dali.address import GearGroup, GearShort

from homeassistant.core import HomeAssistant

from custom_components.foxtron_dali.fade import FadeKeeper, fade_code
from foxdali import wire

from .test_init import settle, setup


def test_fade_code():
    assert [fade_code(s) for s in (0, 0.3, 0.4, 0.7, 1, 2, 5, 60, 90, 1000)] == [0, 0, 1, 1, 2, 4, 7, 14, 15, 15]


def addr(writes):
    return [(v, type(a).__name__, getattr(a, "address", getattr(a, "group", None))) for v, a in writes]


def test_light_restores_its_fade():
    k = FadeKeeper()
    assert addr(k.writes({1: 0}, GearShort(1), [1], 2)) == [(4, "GearShort", 1)]
    assert k.restore == {1: [0, 4]}
    assert k.writes({1: 4}, GearShort(1), [1], 2) == []          # already 4
    assert addr(k.writes({1: 4}, GearShort(1), [1], 8)) == [(8, "GearShort", 1)]
    assert k.restore == {1: [0, 8]}                             # still back to 0 afterwards
    assert addr(k.writes({1: 8}, GearShort(1), [1], None)) == [(0, "GearShort", 1)]
    assert k.restore == {} and k.writes({1: 0}, GearShort(1), [1], None) == []


def test_someone_elses_fade_is_left_alone():
    k = FadeKeeper()
    k.writes({1: 0}, GearShort(1), [1], 2)
    assert k.writes({1: 6}, GearShort(1), [1], None) == []      # a DALI4sw input wrote 6 since
    assert k.restore == {}


def test_group():
    k = FadeKeeper()
    assert addr(k.writes({1: 0, 2: 3}, GearGroup(3), [1, 2], 1)) == [(2, "GearGroup", 3)]
    assert addr(k.writes({1: 2, 2: 2}, GearGroup(3), [1, 2], None)) == [(0, "GearShort", 1), (3, "GearShort", 2)]
    k.writes({1: 0, 2: 0}, GearGroup(3), [1, 2], 1)
    assert addr(k.writes({1: 2, 2: 2}, GearGroup(3), [1, 2], None)) == [(0, "GearGroup", 3)]
    # A light's own command restores what its group's transition wrote.
    k.writes({1: 0, 2: 0}, GearGroup(3), [1, 2], 1)
    assert addr(k.writes({1: 2, 2: 2}, GearShort(1), [1], None)) == [(0, "GearShort", 1)]
    assert k.restore == {2: [0, 2]}
    assert FadeKeeper(k.to_dict()).restore == k.restore


def frames(fake, since: int) -> list[int]:
    """16-bit frames the fake converter received after index `since`."""
    out = []
    for f in fake.received[since:]:
        p = f.payload
        if p[0] in (wire.SEND, wire.SEND_SIGNED) and p[2] == 16:
            out.append(int.from_bytes(p[3:5], "big"))
    return out


async def test_transition_on_the_bus(hass: HomeAssistant, fake_bus) -> None:
    entry = await setup(hass, fake_bus)
    n = len(fake_bus.received)
    await hass.services.async_call("light", "turn_on", {"entity_id": "light.b0_a1", "brightness": 255,
                                                        "transition": 2}, blocking=True)
    assert frames(fake_bus, n) == [0xA304, 0x032E, 0x032E, 0x02FE]  # DTR0 4, SET FADE TIME twice, DAPC 254
    await settle(hass)
    n = len(fake_bus.received)
    await hass.services.async_call("light", "turn_on", {"entity_id": "light.b0_a1", "brightness": 128}, blocking=True)
    assert frames(fake_bus, n) == [0xA300, 0x032E, 0x032E, 0x027F]  # back to fade 0, then DAPC 127
    await settle(hass)
    n = len(fake_bus.received)
    await hass.services.async_call("light", "turn_on", {"entity_id": "light.b0_a1", "brightness": 255}, blocking=True)
    assert frames(fake_bus, n) == [0x02FE]
    n = len(fake_bus.received)
    await hass.services.async_call("light", "turn_off", {"entity_id": "light.dali_b0_g3", "transition": 5}, blocking=True)
    assert frames(fake_bus, n) == [0xA307, 0x872E, 0x872E, 0x8600]  # G3: fade 7, DAPC 0 (fades out)
    await hass.config_entries.async_unload(entry.entry_id)
