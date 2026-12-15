"""Export gateway health and counts without exposing the bus inventory."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntryState

from .const import (
    CONF_MODULES,
    CONF_POLL_INTERVAL,
    CONF_PRE_WRITE_CACHE_MAX_AGE,
    CONF_READ_RETRY_INTERVAL_MS,
    CONF_READ_TIMEOUT,
    CONF_RELAY_ACK_WINDOW_MS,
    CONF_STALE_AFTER,
    CONF_WRITABLE_RELAYS,
    POLL_INTERVAL,
    PRE_WRITE_CACHE_MAX_AGE,
    READ_RETRY_INTERVAL_MS,
    READ_TIMEOUT,
    RELAY_ACK_WINDOW_MS,
    STALE_AFTER,
)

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
        "poll_interval_seconds": entry.options.get(CONF_POLL_INTERVAL, POLL_INTERVAL.total_seconds()),
        "pre_write_cache_max_age_seconds": entry.options.get(CONF_PRE_WRITE_CACHE_MAX_AGE, PRE_WRITE_CACHE_MAX_AGE),
        "read_retry_interval_ms": entry.options.get(CONF_READ_RETRY_INTERVAL_MS, READ_RETRY_INTERVAL_MS),
        "read_timeout_seconds": entry.options.get(CONF_READ_TIMEOUT, READ_TIMEOUT),
        "relay_ack_window_ms": entry.options.get(CONF_RELAY_ACK_WINDOW_MS, RELAY_ACK_WINDOW_MS),
        "stale_after_seconds": entry.options.get(CONF_STALE_AFTER, STALE_AFTER),
        "module_count": len(modules),
        "input_channel_count": sum(module["input_count"] for module in modules),
        "output_channel_count": sum(module["output_count"] for module in modules),
        "approved_relay_count": len(entry.options.get(CONF_WRITABLE_RELAYS, ())),
        "last_poll_succeeded": coordinator.last_update_success if coordinator is not None else None,
        "cached_input_module_count": len(data.inputs) if data is not None else 0,
        "cached_output_module_count": len(data.outputs) if data is not None else 0,
    }
