"""Bridge between DALItouch panel controls on empty virtual DALI addresses and HA entities.

A DALItouch control sends ordinary 16-bit DALI commands to its target address, and a "lighting
based" control (toggle function 5, dimming slider function 6) shows the target's state from
commands it hears on the bus. Pointing a control at an unused short address turns that address
into a two-way channel to any Home Assistant entity:

- Panel -> HA: commands on the virtual address (where `not ev.ours`) drive the bound HA entity.
  Slider levels follow the IEC 62386-102 logarithmic dimming curve (dalitouch.dali_curve_to_percent).
- HA -> Panel: state changes on the bound HA entity send the corresponding DALI frame back to the
  virtual address so the panel's button/slider stays in sync. Because `ev.ours` is True on HA's own
  frames, feedback never loops back.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from dali.address import GearShort
from dali.gear import general as gear

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event

from foxdali import LinkDown, NoReply, dalitouch
from foxdali.monitor import BusCommand

_LOGGER = logging.getLogger(__name__)

KIND_TOGGLE = "toggle"
KIND_SLIDER = "slider"
KIND_BUTTON = "button"
KINDS = (KIND_TOGGLE, KIND_SLIDER, KIND_BUTTON)

SLIDER_DEBOUNCE_SLOW = 0.4  # covers, AVR volume, fans: wait for drag to settle
SLIDER_DEBOUNCE_FAST = 0.05  # lights: responsive while coalescing bursts

ACTIVE_STATES = {STATE_ON, "open", "opening", "playing", "paused", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"}


@dataclass(frozen=True)
class TouchBinding:
    """One DALItouch control bound to an HA entity via an empty DALI short address."""
    id: str
    bus: str
    panel: int
    address: int
    entity_id: str
    kind: str  # KIND_TOGGLE, KIND_SLIDER or KIND_BUTTON
    name: str = ""
    min_value: float | None = None
    max_value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "bus": self.bus,
            "panel": self.panel,
            "address": self.address,
            "entity_id": self.entity_id,
            "kind": self.kind,
            "name": self.name,
        }
        if self.min_value is not None:
            out["min_value"] = self.min_value
        if self.max_value is not None:
            out["max_value"] = self.max_value
        return out

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TouchBinding:
        kind = str(d.get("kind", KIND_TOGGLE))
        if kind not in KINDS:
            raise ValueError(f"binding kind must be one of {KINDS}")
        address = int(d["address"])
        if not 0 <= address <= 63:
            raise ValueError("binding address must be 0-63")
        return cls(
            id=str(d.get("id") or f"{d['bus']}_A{address}"),
            bus=str(d["bus"]),
            panel=int(d.get("panel", 0)),
            address=address,
            entity_id=str(d["entity_id"]),
            kind=kind,
            name=str(d.get("name", "")),
            min_value=float(d["min_value"]) if d.get("min_value") is not None else None,
            max_value=float(d["max_value"]) if d.get("max_value") is not None else None,
        )


def default_kind_for(entity_id: str) -> str:
    """Suggest the most natural DALItouch control kind for an HA entity."""
    domain = entity_id.split(".", 1)[0]
    if domain in ("light", "cover", "fan", "number", "input_number"):
        return KIND_SLIDER
    if domain in ("script", "scene", "button", "input_button"):
        return KIND_BUTTON
    return KIND_TOGGLE


def panel_function_for(kind: str) -> int:
    """DALItouch Control.function code for a binding kind."""
    if kind == KIND_SLIDER:
        return 6  # dimming slider (lighting based)
    if kind == KIND_BUTTON:
        return 2  # push-button on
    return 5  # toggle off/on (lighting based)


def _domain(entity_id: str) -> str:
    return entity_id.split(".", 1)[0]


def _state_to_level(binding: TouchBinding, state: State | None) -> int | None:
    """Convert an HA entity's state to a DALI feedback level (0-254), or None if unknown/no feedback."""
    if binding.kind == KIND_BUTTON or state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    domain = _domain(binding.entity_id)
    if binding.kind == KIND_TOGGLE:
        if domain == "cover":
            pos = state.attributes.get("current_position")
            if pos is not None:
                return 254 if pos > 0 else 0
            return 254 if state.state in ("open", "opening") else 0
        return 254 if state.state in ACTIVE_STATES else 0
    # KIND_SLIDER
    if domain == "light":
        if state.state != STATE_ON:
            return 0
        bri = state.attributes.get("brightness")
        if bri is None:
            return 254
        return dalitouch.percent_to_dali_curve(float(bri) * 100.0 / 255.0)
    if domain == "cover":
        pos = state.attributes.get("current_position")
        if pos is None:
            return 254 if state.state == "open" else 0
        return dalitouch.percent_to_dali_curve(float(pos))
    if domain == "fan":
        if state.state != STATE_ON:
            return 0
        pct = state.attributes.get("percentage")
        return dalitouch.percent_to_dali_curve(100.0 if pct is None else float(pct))
    if domain == "media_player":
        if state.state == STATE_OFF:
            return 0
        vol = state.attributes.get("volume_level")
        if vol is None:
            return None
        lo = 0.0 if binding.min_value is None else binding.min_value
        hi = 1.0 if binding.max_value is None else binding.max_value
        span = hi - lo
        pct = 0.0 if span <= 0 else max(0.0, min(100.0, (float(vol) - lo) * 100.0 / span))
        return dalitouch.percent_to_dali_curve(pct)
    if domain in ("number", "input_number"):
        try:
            val = float(state.state)
        except ValueError:
            return None
        lo = float(state.attributes.get("min", 0.0)) if binding.min_value is None else binding.min_value
        hi = float(state.attributes.get("max", 100.0)) if binding.max_value is None else binding.max_value
        span = hi - lo
        pct = 0.0 if span <= 0 else max(0.0, min(100.0, (val - lo) * 100.0 / span))
        return dalitouch.percent_to_dali_curve(pct)
    return 254 if state.state in ACTIVE_STATES else 0


class TouchBridge:
    """Runs two-way command + feedback translation for all configured TouchBindings."""

    def __init__(self, hass: HomeAssistant, hub) -> None:
        self.hass = hass
        self.hub = hub
        self.bindings: list[TouchBinding] = []
        self._by_channel: dict[tuple[str, int], list[TouchBinding]] = {}
        self._by_entity: dict[str, list[TouchBinding]] = {}
        self._unsub_states = None
        self._bus_unsubs: list = []
        self._debounce: dict[str, asyncio.TimerHandle] = {}
        self._last_sent: dict[tuple[str, int], int] = {}

    def start(self) -> None:
        for name, state in self.hub.states.items():
            self._bus_unsubs.append(state.add_event_listener(self._on_bus_event))
        for name, bus in self.hub.buses.items():
            self._bus_unsubs.append(bus.add_state_listener(lambda up, n=name: self._on_link(n, up)))

    def apply(self, raw_bindings: list[dict] | None) -> None:
        """Load bindings from entry options and re-subscribe state listeners live."""
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        for handle in self._debounce.values():
            handle.cancel()
        self._debounce.clear()
        self._last_sent.clear()

        parsed: list[TouchBinding] = []
        for item in raw_bindings or []:
            try:
                parsed.append(TouchBinding.from_dict(item))
            except (KeyError, TypeError, ValueError) as err:
                _LOGGER.warning("Ignoring invalid DALItouch binding %r: %s", item, err)
        self.bindings = parsed
        self._by_channel = {}
        self._by_entity = {}
        for b in parsed:
            self._by_channel.setdefault((b.bus, b.address), []).append(b)
            self._by_entity.setdefault(b.entity_id, []).append(b)
        if self._by_entity:
            self._unsub_states = async_track_state_change_event(
                self.hass, list(self._by_entity), self._on_state_change)
        _LOGGER.info("DALItouch bridge: %d entity bindings active", len(self.bindings))

    async def stop(self) -> None:
        if self._unsub_states:
            self._unsub_states()
            self._unsub_states = None
        for unsub in self._bus_unsubs:
            unsub()
        self._bus_unsubs.clear()
        for handle in self._debounce.values():
            handle.cancel()
        self._debounce.clear()

    @callback
    def _on_link(self, bus_name: str, up: bool) -> None:
        if not up:
            return
        for b in self.bindings:
            if b.bus == bus_name and b.kind != KIND_BUTTON:
                self._last_sent.pop((b.bus, b.address), None)
                self._schedule_feedback(b, self.hass.states.get(b.entity_id))

    @callback
    def _on_state_change(self, event: Event) -> None:
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        for b in self._by_entity.get(entity_id, ()):
            self._schedule_feedback(b, new_state)

    def _schedule_feedback(self, binding: TouchBinding, state: State | None) -> None:
        level = _state_to_level(binding, state)
        if level is None:
            return
        bus = self.hub.buses.get(binding.bus)
        if not bus or not bus.connected:
            return
        key = (binding.bus, binding.address)
        if self._last_sent.get(key) == level:
            return
        self._last_sent[key] = level
        addr = GearShort(binding.address)
        if binding.kind == KIND_TOGGLE:
            cmd = gear.RecallMaxLevel(addr) if level > 0 else gear.Off(addr)
        else:
            cmd = gear.DAPC(addr, level)
        self.hass.async_create_task(self._send_feedback(bus, cmd, binding))

    async def _send_feedback(self, bus, cmd, binding: TouchBinding) -> None:
        try:
            await bus.send(cmd)
        except (LinkDown, NoReply) as err:
            _LOGGER.debug("DALItouch feedback %s A%d (%s) failed: %s", binding.bus, binding.address,
                          binding.entity_id, err)
            self._last_sent.pop((binding.bus, binding.address), None)

    @callback
    def _on_bus_event(self, ev: Any) -> None:
        if not isinstance(ev, BusCommand) or ev.ours:
            return
        dest = getattr(ev.command, "destination", None)
        if not isinstance(dest, GearShort):
            return
        bindings = self._by_channel.get((ev.bus, dest.address))
        if not bindings:
            return
        cmd = ev.command
        for b in bindings:
            if b.kind == KIND_BUTTON:
                if isinstance(cmd, (gear.RecallMaxLevel, gear.DAPC)):
                    self.hass.async_create_task(self._drive_button(b))
            elif b.kind == KIND_TOGGLE:
                if isinstance(cmd, gear.Off) or (isinstance(cmd, gear.DAPC) and cmd.power == 0):
                    self.hass.async_create_task(self._drive_toggle(b, False))
                elif isinstance(cmd, gear.RecallMaxLevel) or (isinstance(cmd, gear.DAPC) and cmd.power > 0):
                    self.hass.async_create_task(self._drive_toggle(b, True))
            elif b.kind == KIND_SLIDER:
                level: int | None = None
                if isinstance(cmd, gear.DAPC):
                    level = cmd.power
                elif isinstance(cmd, gear.Off):
                    level = 0
                elif isinstance(cmd, gear.RecallMaxLevel):
                    level = 254
                if level is not None:
                    self._debounce_slider(b, level)

    def _debounce_slider(self, binding: TouchBinding, level: int) -> None:
        if prev := self._debounce.pop(binding.id, None):
            prev.cancel()
        delay = SLIDER_DEBOUNCE_FAST if _domain(binding.entity_id) == "light" else SLIDER_DEBOUNCE_SLOW
        self._debounce[binding.id] = self.hass.loop.call_later(
            delay, lambda b=binding, lv=level: self.hass.async_create_task(self._drive_slider(b, lv)))

    async def _drive_button(self, binding: TouchBinding) -> None:
        domain = _domain(binding.entity_id)
        service = "press" if domain in ("button", "input_button") else "turn_on"
        target_domain = domain if domain in ("button", "input_button", "script", "scene") else "homeassistant"
        await self.hass.services.async_call(target_domain, service, {"entity_id": binding.entity_id}, blocking=False)

    async def _drive_toggle(self, binding: TouchBinding, on: bool) -> None:
        domain = _domain(binding.entity_id)
        if domain == "cover":
            service = "open_cover" if on else "close_cover"
            await self.hass.services.async_call("cover", service, {"entity_id": binding.entity_id}, blocking=False)
            return
        if domain in ("script", "scene"):
            if on:
                await self.hass.services.async_call(domain, "turn_on", {"entity_id": binding.entity_id}, blocking=False)
            return
        service = "turn_on" if on else "turn_off"
        await self.hass.services.async_call("homeassistant", service, {"entity_id": binding.entity_id}, blocking=False)

    async def _drive_slider(self, binding: TouchBinding, level: int) -> None:
        self._debounce.pop(binding.id, None)
        pct = dalitouch.dali_curve_to_percent(level)
        domain = _domain(binding.entity_id)
        if domain == "light":
            if level <= 0:
                await self.hass.services.async_call("light", "turn_off", {"entity_id": binding.entity_id}, blocking=False)
            else:
                bri = max(1, min(255, round(pct * 255.0 / 100.0)))
                await self.hass.services.async_call(
                    "light", "turn_on", {"entity_id": binding.entity_id, "brightness": bri}, blocking=False)
            return
        if domain == "cover":
            await self.hass.services.async_call(
                "cover", "set_cover_position", {"entity_id": binding.entity_id, "position": round(pct)}, blocking=False)
            return
        if domain == "fan":
            await self.hass.services.async_call(
                "fan", "set_percentage", {"entity_id": binding.entity_id, "percentage": round(pct)}, blocking=False)
            return
        if domain == "media_player":
            state = self.hass.states.get(binding.entity_id)
            if state is not None and state.state == STATE_OFF:
                return  # do not touch volume while off
            lo = 0.0 if binding.min_value is None else binding.min_value
            hi = 1.0 if binding.max_value is None else binding.max_value
            vol = round(lo + (hi - lo) * pct / 100.0, 3)
            await self.hass.services.async_call(
                "media_player", "volume_set", {"entity_id": binding.entity_id, "volume_level": vol}, blocking=False)
            return
        if domain in ("number", "input_number"):
            state = self.hass.states.get(binding.entity_id)
            attrs = state.attributes if state else {}
            lo = float(attrs.get("min", 0.0)) if binding.min_value is None else binding.min_value
            hi = float(attrs.get("max", 100.0)) if binding.max_value is None else binding.max_value
            val = lo + (hi - lo) * pct / 100.0
            await self.hass.services.async_call(
                domain, "set_value", {"entity_id": binding.entity_id, "value": val}, blocking=False)
            return
        await self._drive_toggle(binding, level > 0)
