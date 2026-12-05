"""Home Assistant integration for a local TIS-BUS gateway."""

from __future__ import annotations

from asyncio import CancelledError
from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .coordinator import TISConfigEntry


PLATFORMS = ("binary_sensor", "sensor", "switch")


async def async_setup_entry(hass: HomeAssistant, entry: TISConfigEntry) -> bool:
    """Start polling and register the configured channels."""
    # Keep the shared gateway importable by the standalone CLI without Home Assistant.
    module = await hass.async_add_executor_job(import_module, ".coordinator", __package__)
    coordinator = module.TISCoordinator(hass, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
        coordinator.register_gateway()
        entry.runtime_data = coordinator
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except (Exception, CancelledError):
        await coordinator.async_shutdown()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TISConfigEntry) -> bool:
    """Unload the entities and release the UDP listener."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_shutdown()
    return True
