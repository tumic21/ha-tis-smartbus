"""Native switches for approved TIS relay outputs."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import RELAY_MODELS, Module, TISConfigEntry, TISCoordinator
from .entity import TISChannelEntity


# The coordinator serializes writes after grouping targets from each HA action.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add switches for approved channels and remove revoked controls."""
    coordinator = entry.runtime_data
    registry = entity_registry.async_get(hass)
    switches = []
    for module in coordinator.modules:
        if module.model not in RELAY_MODELS:
            continue
        for channel in module.output_channels():
            if not coordinator.relay_is_approved(module, channel):
                continue
            sensor_id = registry.async_get_entity_id(
                "sensor", DOMAIN, module.channel_unique_id(entry.entry_id, "output", channel),
            )
            sensor = registry.async_get(sensor_id) if sensor_id is not None else None
            name = sensor.name if sensor is not None else None
            switches.append(TISRelaySwitch(coordinator, module, channel, name))

    approved_ids = {switch.unique_id for switch in switches}
    for entity in entity_registry.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain == "switch" and entity.platform == DOMAIN and entity.unique_id not in approved_ids:
            registry.async_remove(entity.entity_id)
    async_add_entities(switches)


class TISRelaySwitch(TISChannelEntity[int], SwitchEntity):
    """Control a relay and display the state confirmed by the gateway."""

    _attr_translation_key = "relay"

    def __init__(
        self, coordinator: TISCoordinator, module: Module, channel: int, sensor_name: str | None,
    ) -> None:
        super().__init__(coordinator, module, channel, "relay", lambda data: data.outputs)
        self._module = module
        self._channel = channel
        if sensor_name:
            self._attr_translation_key = "named_relay"
            self._attr_translation_placeholders = {"name": sensor_name, "channel": str(channel)}

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.relay_is_approved(self._module, self._channel)
            and self.coordinator.is_relay_module(self._module)
        )

    @property
    def is_on(self) -> bool | None:
        level = self.channel_value
        return level > 0 if level is not None else None

    def _notification_value(self) -> bool | None:
        return self.is_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_switch_relay(
            self._address, self._channel, True, self._context.id if self._context is not None else None,
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_switch_relay(
            self._address, self._channel, False, self._context.id if self._context is not None else None,
        )
