"""Transitions: write the fade time into the lights before a command, restore it after (D25).

DALI lights fade with the fade time stored in them, so a transition means writing it first
(DTR0 + SET FADE TIME, in the same locked sequence as the command). The next command without a
transition puts back the value from before, but only on lights that still hold what was
written: a fade time someone else wrote since (DALIconfig, a DALI4sw input) is left alone.
Without transitions nothing is ever written.
"""
from __future__ import annotations

import math
from collections.abc import Iterable

from dali.address import GearShort
from dali.command import Command
from dali.gear.general import DTR0, SetFadeTime

# Fade time codes 1-15 in seconds (IEC 62386-102): 0.7 s ... 90.5 s.
FADE_TIMES = {n: 0.5 * 2 ** (n / 2) for n in range(1, 16)}


def fade_code(seconds: float) -> int:
    """Transition in seconds -> nearest fade time code (0 = no fade)."""
    if seconds < 0.35:
        return 0
    return min(FADE_TIMES, key=lambda n: abs(math.log(FADE_TIMES[n] / seconds)))


class FadeKeeper:
    """One bus: the fade times written for transitions and what to restore.

    `restore`: short address -> [fade time before the first transition, fade time written]."""

    def __init__(self, data: dict[str, list[int]] | None = None) -> None:
        self.restore: dict[int, list[int]] = {int(a): v for a, v in (data or {}).items()}

    def to_dict(self) -> dict[str, list[int]]:
        return {str(a): v for a, v in self.restore.items()}

    def writes(self, fades: dict[int, int | None], address, members: list[int],
               transition: float | None) -> list[tuple[int, object]]:
        """(fade time, address) pairs to write before a command to `address` (a light or a
        group whose lights are `members`); updates what is to be restored."""
        if transition is not None:
            want = fade_code(transition)
            for m in members:
                have, kept = fades.get(m), self.restore.get(m)
                before = kept[0] if kept and have == kept[1] else have
                if before is None:
                    self.restore.pop(m, None)
                else:
                    self.restore[m] = [before, want]
            return [(want, address)] if any(fades.get(m) != want for m in members) else []
        back: dict[int, list[int]] = {}
        for m in members:
            kept = self.restore.pop(m, None)
            if kept and fades.get(m) == kept[1] and kept[0] != kept[1]:
                back.setdefault(kept[0], []).append(m)
        if len(members) > 1 and len(back) == 1 and len(next(iter(back.values()))) == len(members):
            return [(next(iter(back)), address)]  # the whole group goes back to one value
        return [(value, GearShort(m)) for value, ms in back.items() for m in ms]


def with_fades(writes: Iterable[tuple[int, object]], command):
    """The command (a Command or a sequence), after the fade writes if there are any; without
    any it goes out as it is, so a plain command stays a single frame."""
    writes = list(writes)
    return _sequence(writes, command) if writes else command


def _sequence(writes: list[tuple[int, object]], command):
    for value, address in writes:
        yield DTR0(value)
        yield SetFadeTime(address)
    if isinstance(command, Command):
        return (yield command)
    return (yield from command)
