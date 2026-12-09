"""Common identity, grouping, and freshness for TIS channel entities."""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import MANUFACTURER
from .coordinator import ChannelSubscription, GatewayData, Module, Reading, TISCoordinator, format_module_name
from .gateway import BusAddress


class TISChannelEntity[T: (str, int)](CoordinatorEntity[TISCoordinator]):
    """Represent one channel with a stable installation-local identity."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: TISCoordinator,
        module: Module,
        channel: int,
        direction: str,
        readings: Callable[[GatewayData], dict[BusAddress, Reading[T]]],
    ) -> None:
        super().__init__(
            coordinator,
            context=ChannelSubscription(
                (module.address, "input" if direction == "input" else "output"), self._notification_state,
            ),
        )
        self._address = module.address
        self._channel_index = channel - 1
        self._readings = readings
        self._attr_unique_id = module.channel_unique_id(coordinator.entry_id, direction, channel)
        self._attr_translation_placeholders = {"channel": str(channel)}
        self._attr_device_info = DeviceInfo(
            identifiers={module.device_identifier(coordinator.entry_id)},
            name=format_module_name(module.address_text, module.name, module.model),
            manufacturer=MANUFACTURER,
            model=module.model,
            via_device_id=coordinator.gateway_device_id,
        )

    def _notification_state(self) -> object:
        return self.available, self._notification_value(), self.extra_state_attributes

    def _notification_value(self) -> object:
        return self.channel_value

    @property
    def channel_value(self) -> T | None:
        """Return the channel from a fresh reply, preserving zero and contact statuses."""
        if self.coordinator.data is None:
            return None
        reading = self._readings(self.coordinator.data).get(self._address)
        if reading is None or monotonic() >= reading.expires_at:
            return None
        if len(reading.values) <= self._channel_index:
            return None
        return reading.values[self._channel_index]

    @property
    def available(self) -> bool:
        return super().available and self.channel_value is not None
