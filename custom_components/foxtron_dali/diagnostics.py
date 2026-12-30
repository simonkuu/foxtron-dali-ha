"""Diagnostics: link state, scans and tracked levels per bus."""
from __future__ import annotations

import json
from typing import Any

from homeassistant.core import HomeAssistant

from . import FoxtronConfigEntry


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: FoxtronConfigEntry) -> dict[str, Any]:
    hub = entry.runtime_data
    return {
        "data": dict(entry.data),
        "options": dict(entry.options),
        "forwarding": {"enabled": hub.forwarder.enabled, "forwarded": hub.forwarder.forwarded,
                       "failed": hub.forwarder.failed},
        "inputs": hub.inputs,
        "buses": {
            name: {
                "connected": bus.connected,
                "levels": hub.states[name].levels,
                "scan": json.loads(hub.scans[name].to_json()),
            }
            for name, bus in hub.buses.items()
        },
    }
