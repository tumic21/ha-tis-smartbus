"""Switches for the TIS relay channels explicitly enabled in options."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import Module, TISConfigEntry, TISCoordinator
from .entity import TISChannelEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        TISRelaySwitch(coordinator, module, channel)
        for module, channel in coordinator.approved_relays()
    )


class TISRelaySwitch(TISChannelEntity[int], SwitchEntity):
    """Set one relay and show its reported state."""

    _attr_translation_key = "relay"

    def __init__(self, coordinator: TISCoordinator, module: Module, channel: int) -> None:
        super().__init__(coordinator, module, channel, "relay", lambda data: data.outputs)
        self._module = module
        self._channel = channel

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

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_relay(self._address, self._channel, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_relay(self._address, self._channel, False)
