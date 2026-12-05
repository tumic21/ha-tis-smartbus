"""Poll the gateway once for all configured Home Assistant entities."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.resources import files
import json
import logging
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from tis_smartbus import DEFAULT_PORT, Category, lookup

from .const import (
    CONF_MODULES,
    CONF_READ_TIMEOUT,
    CONF_STALE_AFTER,
    CONF_WRITABLE_RELAYS,
    DOMAIN,
    GATEWAY_NAME,
    MANUFACTURER,
    POLL_INTERVAL,
    READ_TIMEOUT,
    STALE_AFTER,
)
from .gateway import MAX_OUTPUT_CHANNEL, BusAddress, TISGatewayClient


_LOGGER = logging.getLogger(__name__)

# Stored module models let output sensors keep their type while a module is offline.
_DEVICE_TYPES = json.loads(files("tis_smartbus").joinpath("device_types.json").read_text(encoding="utf-8"))
RELAY_MODELS = frozenset(
    device.model for device in (lookup(int(code, 16)) for code in _DEVICE_TYPES)
    if device.category == Category.RELAY
)

type TISConfigEntry = ConfigEntry[TISCoordinator]


def format_module_name(
    address: str, name: str | None, model: str | None, *, include_details: bool = False,
) -> str:
    """Name a module from its SmartBus remark or hardware details."""
    name = (name or "").strip()
    model = (model or "").strip()
    if model.startswith("TIS 0x"):
        model = ""  # The library uses a hexadecimal device code for unknown models.
    if name:
        if include_details:
            details = f"{model}, {address}" if model and model != name else address
            return f"{name} ({details})"
        return name
    return f"{model} ({address})" if model else f"TIS Module {address}"


@dataclass(frozen=True, slots=True)
class Module:
    """Stored module information and its configured channel counts."""

    subnet: int
    device: int
    input_count: int
    output_count: int
    name: str | None = None
    model: str | None = None

    @property
    def address(self) -> BusAddress:
        return self.subnet, self.device

    @property
    def address_text(self) -> str:
        return f"{self.subnet}.{self.device}"

    def relay_key(self, channel: int) -> str:
        return f"{self.address_text}:{channel}"

    def channel_unique_id(self, entry_id: str, direction: str, channel: int) -> str:
        return f"{entry_id}:{self.address_text}:{direction}:{channel}"

    def output_channels(self) -> range:
        return range(1, min(self.output_count, MAX_OUTPUT_CHANNEL) + 1)


@dataclass(frozen=True, slots=True)
class Reading[T: (str, int)]:
    """The most recent valid channel list and a lower bound on its receipt time."""

    values: tuple[T, ...]
    observed_since: float
    stale_after: float

    @property
    def expires_at(self) -> float:
        return self.observed_since + self.stale_after


@dataclass(frozen=True, slots=True)
class GatewayData:
    inputs: dict[BusAddress, Reading[str]]
    outputs: dict[BusAddress, Reading[int]]


def merge_readings[T: (str, int)](
    previous: dict[BusAddress, Reading[T]],
    fresh: dict[BusAddress, list[T] | None],
    observed_since: float,
    stale_after: float,
) -> dict[BusAddress, Reading[T]]:
    return previous | {
        address: Reading(tuple(values), observed_since, stale_after)
        for address, values in fresh.items()
        if values is not None
    }


class TISCoordinator(DataUpdateCoordinator[GatewayData]):
    """Keep one gateway socket and retain healthy readings on a partial timeout."""

    def __init__(self, hass: HomeAssistant, entry: TISConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=POLL_INTERVAL)
        self.entry_id = entry.entry_id
        self.gateway_device_id: str | None = None
        self.host = entry.data[CONF_HOST]
        self.modules = tuple(Module(**data) for data in entry.data[CONF_MODULES])
        self._entry = entry
        self._read_timeout = entry.options.get(CONF_READ_TIMEOUT, READ_TIMEOUT)
        self._stale_after = entry.options.get(CONF_STALE_AFTER, STALE_AFTER)
        self._modules_by_address = {module.address: module for module in self.modules}
        self._input_addresses = [module.address for module in self.modules if module.input_count]
        self._output_addresses = [module.address for module in self.modules if module.output_count]
        self._gateway = TISGatewayClient(self.host)
        self._poll_lock = asyncio.Lock()
        self._expiry: asyncio.TimerHandle | None = None
        self._stopping = False

    def register_gateway(self) -> None:
        """Create the parent device before registering module entities."""
        gateway = device_registry.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry_id,
            identifiers={(DOMAIN, self.entry_id)},
            manufacturer=MANUFACTURER,
            name=GATEWAY_NAME,
        )
        self.gateway_device_id = gateway.id

    @asynccontextmanager
    async def async_gateway(self) -> AsyncIterator[TISGatewayClient]:
        """Borrow the active gateway socket for a read or discovery pass."""
        async with self._poll_lock:
            if self._stopping:
                raise OSError("TIS gateway is shutting down")
            try:
                await self._gateway.connect()
                yield self._gateway
            except OSError:
                await self._gateway.close()
                raise

    async def _async_update_data(self) -> GatewayData:
        try:
            async with self.async_gateway() as gateway:
                # A slow module must not extend the freshness of earlier replies.
                started_at = monotonic()
                inputs, outputs = await asyncio.gather(
                    gateway.read_inputs(self._input_addresses, self._read_timeout),
                    gateway.read_outputs(self._output_addresses, self._read_timeout),
                )
                previous = self.data or GatewayData({}, {})
                received_status = any(
                    values is not None for replies in (inputs, outputs) for values in replies.values()
                )
                if not received_status:
                    now = monotonic()
                    if not any(
                        reading.expires_at > now
                        for readings in (previous.inputs, previous.outputs)
                        for reading in readings.values()
                    ):
                        raise UpdateFailed(f"No module status replies from {self.host} over UDP/{DEFAULT_PORT}")
                return GatewayData(
                    merge_readings(previous.inputs, inputs, started_at, self._stale_after),
                    merge_readings(previous.outputs, outputs, started_at, self._stale_after),
                )
        except OSError as error:
            raise UpdateFailed(f"Could not read {self.host} over UDP/{DEFAULT_PORT}: {error}") from error

    @callback
    def async_update_listeners(self) -> None:
        """Publish freshness changes between polling updates."""
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        if self._stopping:
            return

        if self.data is not None:
            now = monotonic()
            next_expiry = min(
                (
                    reading.expires_at
                    for readings in (self.data.inputs, self.data.outputs)
                    for reading in readings.values()
                    if reading.expires_at > now
                ),
                default=None,
            )
            if next_expiry is not None:
                self._expiry = self.hass.loop.call_later(next_expiry - now, self.async_update_listeners)
        super().async_update_listeners()

    def relay_is_approved(self, module: Module, channel: int) -> bool:
        return (
            not self._stopping
            and self.host == self._entry.data[CONF_HOST]
            and channel in module.output_channels()
            and module.relay_key(channel) in self._entry.options.get(CONF_WRITABLE_RELAYS, ())
        )

    def is_relay_module(self, module: Module) -> bool:
        device_type = self._gateway.device_type_at(module.address)
        return (
            device_type is not None
            and device_type.category == Category.RELAY
            and device_type.model == module.model
        )

    def _publish_output_levels(self, address: BusAddress, levels: list[int] | None) -> None:
        previous = self.data or GatewayData({}, {})
        outputs = previous.outputs.copy()
        if levels is None:
            outputs.pop(address, None)
        else:
            outputs[address] = Reading(tuple(levels), monotonic(), self._stale_after)
        # A relay update must not postpone the next poll of the other modules.
        self.data = GatewayData(previous.inputs, outputs)
        self.async_update_listeners()

    async def async_set_relay(self, address: BusAddress, channel: int, on: bool) -> None:
        """Verify the approved target, write once, and publish the confirmed status."""
        module = self._modules_by_address.get(address)
        placeholders = {"address": f"{address[0]}.{address[1]}", "channel": str(channel)}
        level = 100 if on else 0
        async with self._poll_lock:
            if module is None or not self.relay_is_approved(module, channel):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="relay_not_enabled",
                    translation_placeholders=placeholders,
                )
            try:
                await self._gateway.connect()
                levels = (await self._gateway.read_outputs([address], self._read_timeout))[address]
            except OSError as error:
                await self._gateway.close()
                self._publish_output_levels(address, None)
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="relay_status_missing",
                    translation_placeholders=placeholders,
                ) from error
            if levels is None or len(levels) < channel:
                self._publish_output_levels(address, levels)
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="relay_status_missing",
                    translation_placeholders=placeholders,
                )
            if not self.is_relay_module(module):
                self._publish_output_levels(address, levels)
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="relay_module_changed",
                    translation_placeholders=placeholders,
                )
            if not self.relay_is_approved(module, channel):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="relay_not_enabled",
                    translation_placeholders=placeholders,
                )
            if levels[channel - 1] == level:
                self._publish_output_levels(address, levels)
                return

            try:
                levels = await self._gateway.write_output_and_read_levels(address, channel, level, self._read_timeout)
            except asyncio.CancelledError:
                if not self._stopping:
                    self._publish_output_levels(address, None)
                raise
            except OSError as error:
                await self._gateway.close()
                self._publish_output_levels(address, None)
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="relay_unconfirmed",
                    translation_placeholders=placeholders,
                ) from error

            self._publish_output_levels(address, levels)
            if levels is None or len(levels) < channel:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="relay_unconfirmed",
                    translation_placeholders=placeholders,
                )
            if not self.is_relay_module(module):
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="relay_module_changed",
                    translation_placeholders=placeholders,
                )
            if levels[channel - 1] != level:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="relay_mismatch",
                    translation_placeholders={
                        **placeholders, "reported": str(levels[channel - 1]), "requested": str(level),
                    },
                )

    async def async_shutdown(self) -> None:
        self._stopping = True
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
        await super().async_shutdown()
        # Closing wakes pending requests before we wait for the active operation to unwind.
        await self._gateway.close()
        async with self._poll_lock:
            pass
