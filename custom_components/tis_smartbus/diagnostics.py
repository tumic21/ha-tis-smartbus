"""Export gateway health and counts without exposing the bus inventory."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntryState

from .const import CONF_MODULES, CONF_READ_TIMEOUT, CONF_STALE_AFTER, CONF_WRITABLE_RELAYS, READ_TIMEOUT, STALE_AFTER

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import TISConfigEntry


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: TISConfigEntry) -> dict[str, Any]:
    """Report configuration and polling health without addresses, names, or channel states."""
    modules = entry.data[CONF_MODULES]
    coordinator = entry.runtime_data if entry.state is ConfigEntryState.LOADED else None
    data = coordinator.data if coordinator is not None else None
    return {
        "entry_state": entry.state.value,
        "read_timeout_seconds": entry.options.get(CONF_READ_TIMEOUT, READ_TIMEOUT),
        "stale_after_seconds": entry.options.get(CONF_STALE_AFTER, STALE_AFTER),
        "module_count": len(modules),
        "input_channel_count": sum(module["input_count"] for module in modules),
        "output_channel_count": sum(module["output_count"] for module in modules),
        "approved_relay_count": len(entry.options.get(CONF_WRITABLE_RELAYS, ())),
        "last_poll_succeeded": coordinator.last_update_success if coordinator is not None else None,
        "cached_input_module_count": len(data.inputs) if data is not None else 0,
        "cached_output_module_count": len(data.outputs) if data is not None else 0,
    }
