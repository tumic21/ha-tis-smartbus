"""Read-only output level entities."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import PERCENTAGE, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RELAY_MODELS, Module, TISConfigEntry, TISCoordinator
from .entity import TISChannelEntity


PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        TISOutputLevel(coordinator, module, channel)
        for module in coordinator.modules
        for channel in range(1, module.output_count + 1)
    )


class TISOutputLevel(TISChannelEntity[int], SensorEntity):
    """Report the channel's output as a relay state or percentage."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_translation_key = "output_level"

    def __init__(self, coordinator: TISCoordinator, module: Module, channel: int) -> None:
        super().__init__(coordinator, module, channel, "output", lambda data: data.outputs)
        self._module = module
        self._channel = channel
        self._is_relay = module.model in RELAY_MODELS
        if self._is_relay:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_native_unit_of_measurement = None
            self._attr_options = [STATE_ON, STATE_OFF]
            self._attr_translation_key = "relay_output"

    @property
    def native_value(self) -> int | str | None:
        level = self.channel_value
        if level is None or not self._is_relay:
            return level
        return STATE_ON if level > 0 else STATE_OFF

    def _notification_value(self) -> int | str | None:
        return self.native_value

    @property
    def extra_state_attributes(self) -> dict[str, bool] | None:
        if self._is_relay:
            return {"writable": (
                self.coordinator.relay_is_approved(self._module, self._channel)
                and self.coordinator.is_relay_module(self._module)
            )}
        return None

    @property
    def relay_unique_id(self) -> str:
        """Return the registry key of the switch controlling this output."""
        return self._module.channel_unique_id(self.coordinator.entry_id, "relay", self._channel)

    async def async_set_relay(self, state: str) -> None:
        """Set the approved relay and publish its confirmed state."""
        await self.coordinator.async_set_relay(self._address, self._channel, state == STATE_ON)
