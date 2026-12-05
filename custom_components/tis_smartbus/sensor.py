"""Read-only output level entities."""

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import Module, TISConfigEntry, TISCoordinator
from .entity import TISChannelEntity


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
    """Report the module's output level as a percentage."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_translation_key = "output_level"

    def __init__(self, coordinator: TISCoordinator, module: Module, channel: int) -> None:
        super().__init__(coordinator, module, channel, "output", lambda data: data.outputs)

    @property
    def native_value(self) -> int | None:
        return self.channel_value
