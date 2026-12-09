"""Home Assistant integration for a local TIS-BUS gateway."""

from __future__ import annotations

from asyncio import CancelledError
from importlib import import_module
from typing import TYPE_CHECKING

from .const import CONF_MODULES, CONF_WRITABLE_RELAYS, DOMAIN, GATEWAY_NAME, SERVICE_SET_RELAY

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceEntry
    from homeassistant.helpers.typing import ConfigType

    from .coordinator import TISConfigEntry


PLATFORMS = ("binary_sensor", "sensor", "switch")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the single-relay and batch actions."""
    import probatio
    from homeassistant.const import STATE_OFF, STATE_ON
    from homeassistant.helpers import service

    from .relay_service import async_register_batch_action, async_set_relay_from_sensor

    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        SERVICE_SET_RELAY,
        entity_domain="sensor",
        entity_device_classes=("enum",),
        schema={probatio.Required("state"): probatio.In((STATE_ON, STATE_OFF))},
        func=async_set_relay_from_sensor,
    )
    async_register_batch_action(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: TISConfigEntry) -> bool:
    """Migrate legacy relay entities and the default gateway title."""
    from homeassistant.helpers import entity_registry

    if entry.version != 1:
        return False
    if entry.minor_version < 2:
        registry = entity_registry.async_get(hass)
        for legacy in entity_registry.async_entries_for_config_entry(registry, entry.entry_id):
            if legacy.platform != DOMAIN or legacy.domain != "switch":
                continue
            module_id, separator, channel = legacy.unique_id.rpartition(":relay:")
            if not separator:
                continue
            sensor_id = registry.async_get_entity_id("sensor", DOMAIN, f"{module_id}:output:{channel}")
            if legacy.name is not None and sensor_id is not None:
                sensor = registry.async_get(sensor_id)
                if sensor is not None and sensor.name is None:
                    registry.async_update_entity(sensor_id, name=legacy.name)
    if entry.minor_version < 3:
        title = GATEWAY_NAME if entry.title == "TIS Gateway" else entry.title
        hass.config_entries.async_update_entry(entry, minor_version=3, title=title)
    return True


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


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: TISConfigEntry, device_entry: DeviceEntry,
) -> bool:
    """Remove a module and its relay approvals before Home Assistant deletes the device."""
    coordinator = await hass.async_add_executor_job(import_module, ".coordinator", __package__)
    modules = entry.data[CONF_MODULES]
    for index, data in enumerate(modules):
        module = coordinator.Module(**data)
        if module.device_identifier(entry.entry_id) in device_entry.identifiers:
            break
    else:
        return False

    options = dict(entry.options)
    if CONF_WRITABLE_RELAYS in options:
        options[CONF_WRITABLE_RELAYS] = [
            key for key in options[CONF_WRITABLE_RELAYS] if key.rpartition(":")[0] != module.address_text
        ]
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_MODULES: modules[:index] + modules[index + 1:]}, options=options,
    )
    if not entry.disabled_by:
        hass.config_entries.async_schedule_reload(entry.entry_id)
    return True
