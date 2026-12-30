from collections.abc import AsyncIterator

import pytest

from foxdali.fake import FakeBus


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def dali4sw_bank(events: dict[int, int], commands: list[list[int]], lighting_based: tuple[int, int] = (255, 255)) -> bytes:
    """A DALI4sw input bank (foxtron-dali-lib docs/dali4sw-banks.md)."""
    table = [255] * 12
    for event, first in events.items():
        table[event - 1] = first
    data = ([0xA5, 0, 255] + [0] * 7 + list(lighting_based) + table + [255] * 4 + [0] * 4
            + [b for c in commands for b in c])
    return bytes(data + [255] * (166 - len(data)))


def bank2(name: bytes, code: int) -> bytes:
    """Foxtron's identification bank (foxtron-dali-lib docs/devices.md, "Bank 2")."""
    return bytes([44, 0, 0xFF]) + b"Foxtron".ljust(10, b"\0") + name.ljust(10, b"\0") + bytes([code]) + bytes(21)


# cA10 IN0 toggles G6 by itself (and follows G6); IN1 and IN2 do nothing by themselves; IN3 has no bank.
TOGGLE_G6 = dali4sw_bank({4: 0}, [[1, 0, 0x8D, 0x05], [0x46, 0, 0, 1], [1, 0, 0x8D, 0x00], [0xC6, 0, 0, 0]],
                         lighting_based=(0x8C, 255))
NOTHING = dali4sw_bank({}, [])
# A switch: G6 on while the contact is closed (pressed), off when it opens (released).
SWITCH_G6 = dali4sw_bank({2: 0, 3: 1}, [[0xC1, 0, 0x8D, 0x05], [0xC1, 0, 0x8D, 0x00]])


@pytest.fixture
async def fake_bus(socket_enabled) -> AsyncIterator[FakeBus]:
    """A fake converter port on 127.0.0.1: two lights in group 3, a third light, a DALI4sw."""
    fake = FakeBus(
        {1: 0, 2: 0, 5: 0},
        gear={1: {"groups": [3]}, 2: {"groups": [3]}, 5: {"device_type": 6}},
        devices={10: [1, 1, 1, 1]},
        banks={10: {4: TOGGLE_G6, 5: NOTHING, 6: NOTHING}},
        filters={(10, 0): 0, (10, 1): 4, (10, 2): 0, (10, 3): 0},
        schemes={(10, 0): 2, (10, 1): 2, (10, 2): 0, (10, 3): 0},
    )
    await fake.start()
    yield fake
    await fake.stop()
