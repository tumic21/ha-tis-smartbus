"""Read-only digital input entities."""

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import Module, TISConfigEntry, TISCoordinator
from .entity import TISChannelEntity


PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        TISInput(coordinator, module, channel)
        for module in coordinator.modules
        for channel in range(1, module.input_count + 1)
    )


class TISInput(TISChannelEntity[str], BinarySensorEntity):
    """Report the physical contact state and the original input status."""

    _attr_device_class = BinarySensorDeviceClass.OPENING
    _attr_translation_key = "input"

    def __init__(self, coordinator: TISCoordinator, module: Module, channel: int) -> None:
        super().__init__(coordinator, module, channel, "input", lambda data: data.inputs)

    @property
    def is_on(self) -> bool | None:
        status = self.channel_value
        if status == "open":
            return True
        if status == "closed":
            return False
        return None

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        status = self.channel_value
        return {"input_status": status} if status is not None else None
