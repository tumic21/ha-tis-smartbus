"""Poll the gateway once for all configured Home Assistant entities."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib.resources import files
import json
import logging
from time import monotonic
from typing import Literal

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from tis_smartbus import DEFAULT_PORT, Category, lookup

from .const import (
    CONF_MODULES,
    CONF_POLL_INTERVAL,
    CONF_PRE_WRITE_CACHE_MAX_AGE,
    CONF_READ_RETRY_INTERVAL_MS,
    CONF_READ_TIMEOUT,
    CONF_RELAY_ACK_WINDOW_MS,
    CONF_STALE_AFTER,
    CONF_WRITABLE_RELAYS,
    DOMAIN,
    GATEWAY_NAME,
    MANUFACTURER,
    POLL_INTERVAL,
    PRE_WRITE_CACHE_MAX_AGE,
    READ_RETRY_INTERVAL_MS,
    READ_TIMEOUT,
    RELAY_ACK_WINDOW_MS,
    STALE_AFTER,
)
from .gateway import MAX_OUTPUT_CHANNEL, BusAddress, TISGatewayClient


_LOGGER = logging.getLogger(__name__)
_RETRY_DELAYS = (0.0, 15.0, 30.0, 60.0)
_WRITE_READ_REUSE_SECONDS = 1.0

# Stored module models let output sensors keep their type while a module is offline.
_DEVICE_TYPES = json.loads(files("tis_smartbus").joinpath("device_types.json").read_text(encoding="utf-8"))
RELAY_MODELS = frozenset(
    device.model for device in (lookup(int(code, 16)) for code in _DEVICE_TYPES)
    if device.category == Category.RELAY
)

type TISConfigEntry = ConfigEntry[TISCoordinator]
type ChannelGroup = tuple[BusAddress, Literal["input", "output"]]


@dataclass(frozen=True, slots=True)
class ChannelSubscription:
    group: ChannelGroup
    state: Callable[[], object]


@dataclass(slots=True)
class _SwitchBatch:
    context_id: str
    on: bool
    channels: Counter[int]
    task: asyncio.Task[None]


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

    def device_identifier(self, entry_id: str) -> tuple[str, str]:
        return DOMAIN, f"{entry_id}:{self.address_text}"

    def channel_unique_id(self, entry_id: str, direction: str, channel: int) -> str:
        return f"{entry_id}:{self.address_text}:{direction}:{channel}"

    def output_channels(self) -> range:
        return range(1, min(self.output_count, MAX_OUTPUT_CHANNEL) + 1)


@dataclass(frozen=True, slots=True)
class RelayPollObservation:
    module: Module
    received_at: float
    connection_generation: int


@dataclass(frozen=True, slots=True)
class Reading[T: (str, int)]:
    """The most recent valid channel list and a lower bound on its receipt time."""

    values: tuple[T, ...]
    observed_since: float
    stale_after: float
    write_confirmed_since: float | None = None
    relay_poll: RelayPollObservation | None = None

    @property
    def expires_at(self) -> float:
        return self.observed_since + self.stale_after


@dataclass(frozen=True, slots=True)
class GatewayData:
    inputs: dict[BusAddress, Reading[str]]
    outputs: dict[BusAddress, Reading[int]]


@dataclass(frozen=True, slots=True)
class PollRetry:
    misses: int
    retry_at: float


def _due_addresses(
    addresses: list[BusAddress], retries: dict[BusAddress, PollRetry], now: float,
) -> list[BusAddress]:
    """Forget inactive addresses and select those ready for a status request."""
    for address in retries.keys() - set(addresses):
        del retries[address]
    return [address for address in addresses if address not in retries or retries[address].retry_at <= now]


def _record_replies(
    retries: dict[BusAddress, PollRetry], replies: Mapping[BusAddress, object], finished_at: float,
) -> None:
    for address, reply in replies.items():
        if reply is not None:
            retries.pop(address, None)
        else:
            previous = retries.get(address)
            misses = min(previous.misses + 1, len(_RETRY_DELAYS)) if previous is not None else 1
            retries[address] = PollRetry(misses, finished_at + _RETRY_DELAYS[misses - 1])


def merge_readings[T: (str, int)](
    previous: dict[BusAddress, Reading[T]],
    fresh: dict[BusAddress, list[T] | None],
    observed_since: float,
    stale_after: float,
) -> dict[BusAddress, Reading[T]]:
    readings = {}
    for address, values in fresh.items():
        if values is not None:
            readings[address] = Reading(tuple(values), observed_since, stale_after)
        elif address in previous:
            readings[address] = previous[address]
    return readings


class TISCoordinator(DataUpdateCoordinator[GatewayData]):
    """Keep one gateway socket and retain healthy readings on a partial timeout."""

    def __init__(self, hass: HomeAssistant, entry: TISConfigEntry) -> None:
        self._poll_interval_seconds = entry.options.get(CONF_POLL_INTERVAL, POLL_INTERVAL.total_seconds())
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN,
            update_interval=timedelta(seconds=self._poll_interval_seconds),
        )
        self.entry_id = entry.entry_id
        self.gateway_device_id: str | None = None
        self.host = entry.data[CONF_HOST]
        self._entry = entry
        self._pre_write_cache_max_age = entry.options.get(CONF_PRE_WRITE_CACHE_MAX_AGE, PRE_WRITE_CACHE_MAX_AGE)
        self._read_timeout = entry.options.get(CONF_READ_TIMEOUT, READ_TIMEOUT)
        self._stale_after = entry.options.get(CONF_STALE_AFTER, STALE_AFTER)
        self._device_registry = device_registry.async_get(hass)
        self._entity_registry = entity_registry.async_get(hass)
        self._gateway = TISGatewayClient(
            self.host,
            retry_interval=entry.options.get(CONF_READ_RETRY_INTERVAL_MS, READ_RETRY_INTERVAL_MS) / 1000,
            ack_window=entry.options.get(CONF_RELAY_ACK_WINDOW_MS, RELAY_ACK_WINDOW_MS) / 1000,
        )
        self._poll_lock = asyncio.Lock()
        self._relay_waiters: Counter[BusAddress] = Counter()
        self._switch_batches: dict[BusAddress, _SwitchBatch] = {}
        self._input_retries: dict[BusAddress, PollRetry] = {}
        self._output_retries: dict[BusAddress, PollRetry] = {}
        self._scheduled_polls: set[asyncio.Task[object]] = set()
        self._expiry: asyncio.TimerHandle | None = None
        self._notifying_group: ChannelGroup | None = None
        self._stopping = False

    @property
    def modules(self) -> tuple[Module, ...]:
        """Read the saved inventory so deletions take effect before the reload."""
        return tuple(Module(**data) for data in self._entry.data[CONF_MODULES])

    def _module_is_disabled(self, module: Module) -> bool:
        device = self._device_registry.async_get_device_by_identifier(
            module.device_identifier(self.entry_id), self.entry_id,
        )
        return device is not None and device.disabled

    def _channel_is_enabled(self, module: Module, domain: str, direction: str, channel: int) -> bool:
        unique_id = module.channel_unique_id(self.entry_id, direction, channel)
        entity_id = self._entity_registry.async_get_entity_id(domain, DOMAIN, unique_id)
        entity = self._entity_registry.async_get(entity_id) if entity_id is not None else None
        # Setup polls before Home Assistant registers newly configured entities.
        return not entity.disabled if entity is not None else not self._entry.pref_disable_new_entities

    def _has_enabled_outputs(self, module: Module) -> bool:
        return any(
            self._channel_is_enabled(module, "sensor", "output", channel)
            for channel in range(1, module.output_count + 1)
        ) or (
            module.model in RELAY_MODELS
            and any(
                self.relay_is_approved(module, channel)
                and self._channel_is_enabled(module, "switch", "relay", channel)
                for channel in module.output_channels()
            )
        )

    def register_gateway(self) -> None:
        """Create the parent device before registering module entities."""
        gateway = self._device_registry.async_get_or_create(
            config_entry_id=self.entry_id,
            identifiers={(DOMAIN, self.entry_id)},
            manufacturer=MANUFACTURER,
            name=GATEWAY_NAME,
        )
        self.gateway_device_id = gateway.id

    @asynccontextmanager
    async def _prioritize_relays(self, addresses: Collection[BusAddress]) -> AsyncIterator[None]:
        self._relay_waiters.update(addresses)
        try:
            yield
        finally:
            for address in addresses:
                self._relay_waiters[address] -= 1
                if not self._relay_waiters[address]:
                    del self._relay_waiters[address]

    def _defer_input_poll(self, _address: BusAddress, _sent: bool) -> bool:
        return bool(self._relay_waiters)

    def _defer_output_poll(self, address: BusAddress, sent: bool) -> bool:
        # Finish an outstanding read of a relay that is about to be controlled.
        return bool(self._relay_waiters) and (not sent or address not in self._relay_waiters)

    @asynccontextmanager
    async def async_gateway(self) -> AsyncIterator[TISGatewayClient]:
        """Reserve the gateway while polling or probing modules."""
        async with self._poll_lock:
            if self._stopping:
                raise OSError("TIS gateway is shutting down")
            try:
                yield self._gateway
            except OSError:
                await self._gateway.close()
                raise

    async def _handle_refresh_interval(self, now: datetime | None = None) -> None:
        """Allow scheduled polls to reuse a verified write readback."""
        task = asyncio.current_task()
        assert task is not None
        self._scheduled_polls.add(task)
        try:
            await super()._handle_refresh_interval(now)
        finally:
            self._scheduled_polls.remove(task)

    def _has_recent_output_confirmation(self, address: BusAddress, now: float) -> bool:
        reading = self.data.outputs.get(address) if self.data is not None else None
        return (
            reading is not None
            and reading.write_confirmed_since is not None
            and now - reading.write_confirmed_since < _WRITE_READ_REUSE_SECONDS
            and reading.expires_at > now + self._poll_interval_seconds
        )

    async def _async_update_data(self) -> GatewayData:
        try:
            async with self.async_gateway() as gateway:
                modules = [module for module in self.modules if not self._module_is_disabled(module)]
                input_addresses = [
                    module.address for module in modules
                    if any(
                        self._channel_is_enabled(module, "binary_sensor", "input", channel)
                        for channel in range(1, module.input_count + 1)
                    )
                ]
                output_addresses = [module.address for module in modules if self._has_enabled_outputs(module)]
                started_at = monotonic()
                due_inputs = _due_addresses(input_addresses, self._input_retries, started_at)
                due_outputs = _due_addresses(output_addresses, self._output_retries, started_at)
                if asyncio.current_task() in self._scheduled_polls:
                    due_outputs = [
                        address for address in due_outputs
                        if not self._has_recent_output_confirmation(address, started_at)
                    ]
                if not input_addresses and not output_addresses:
                    return GatewayData({}, {})

                # Keep prior readings during backoff and let them expire normally.
                inputs: dict[BusAddress, list[str] | None] = dict.fromkeys(input_addresses)
                outputs: dict[BusAddress, list[int] | None] = dict.fromkeys(output_addresses)
                polled_outputs: dict[BusAddress, Reading[int]] = {}
                deferred = False
                if due_inputs or due_outputs:
                    await gateway.connect()
                    modules_by_address = {module.address: module for module in modules}
                    # A slow module must not extend the freshness of earlier replies.
                    started_at = monotonic()

                    def publish_input(address: BusAddress, values: list[str]) -> None:
                        previous = self.data or GatewayData({}, {})
                        reading = Reading(tuple(values), started_at, self._stale_after)
                        self.data = GatewayData(previous.inputs | {address: reading}, previous.outputs)
                        if self.last_update_success:
                            self.async_update_listeners(group=(address, "input"))

                    def publish_output(address: BusAddress, values: list[int]) -> None:
                        previous = self.data or GatewayData({}, {})
                        module = modules_by_address[address]
                        relay_poll = None
                        if (
                            self._pre_write_cache_max_age
                            and len(values) >= module.output_count
                            and self.is_relay_module(module)
                        ):
                            relay_poll = RelayPollObservation(module, monotonic(), gateway.connection_generation)
                        reading = Reading(tuple(values), started_at, self._stale_after, relay_poll=relay_poll)
                        polled_outputs[address] = reading
                        self.data = GatewayData(previous.inputs, previous.outputs | {address: reading})
                        if self.last_update_success:
                            self.async_update_listeners(group=(address, "output"))

                    input_replies, output_replies = await asyncio.gather(
                        gateway.read_inputs(
                            due_inputs, self._read_timeout, should_defer=self._defer_input_poll, on_reply=publish_input,
                        ),
                        gateway.read_outputs(
                            due_outputs, self._read_timeout, should_defer=self._defer_output_poll, on_reply=publish_output,
                        ),
                    )
                    deferred = len(input_replies) < len(due_inputs) or len(output_replies) < len(due_outputs)
                    finished_at = monotonic()
                    _record_replies(self._input_retries, input_replies, finished_at)
                    _record_replies(self._output_retries, output_replies, finished_at)
                    inputs.update(input_replies)
                    outputs.update(output_replies)

                previous = self.data or GatewayData({}, {})
                readings = GatewayData(
                    merge_readings(previous.inputs, inputs, started_at, self._stale_after),
                    merge_readings(previous.outputs, outputs, started_at, self._stale_after) | polled_outputs,
                )
                received_status = any(
                    values is not None for replies in (inputs, outputs) for values in replies.values()
                )
                if not received_status:
                    if deferred and self.last_update_success and self.data is not None:
                        return readings
                    now = monotonic()
                    if not any(
                        reading.expires_at > now
                        for channel_readings in (readings.inputs, readings.outputs)
                        for reading in channel_readings.values()
                    ):
                        raise UpdateFailed(f"No module status replies from {self.host} over UDP/{DEFAULT_PORT}")
                return readings
        except OSError as error:
            raise UpdateFailed(f"Could not read {self.host} over UDP/{DEFAULT_PORT}: {error}") from error

    @callback
    def async_add_listener(self, update_callback: Callable[[], None], context: object = None) -> Callable[[], None]:
        """Subscribe entities to changes in their published state."""
        if not isinstance(context, ChannelSubscription):
            return super().async_add_listener(update_callback, context)

        previous_state = context.state()

        @callback
        def notify_if_changed() -> None:
            nonlocal previous_state
            if self._notifying_group is not None and self._notifying_group != context.group:
                return
            state = context.state()
            if state != previous_state:
                update_callback()
                previous_state = state

        return super().async_add_listener(notify_if_changed, context)

    @callback
    def async_update_listeners(self, *, group: ChannelGroup | None = None) -> None:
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
        previous_group = self._notifying_group
        self._notifying_group = group
        try:
            super().async_update_listeners()
        finally:
            self._notifying_group = previous_group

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

    async def async_verify_unpolled_relays(self) -> None:
        """Check relay models on demand when the options form is opened."""
        addresses = [
            module.address for module in self.modules
            if module.model in RELAY_MODELS
            and module.output_count
            and not self._module_is_disabled(module)
            and not self._has_enabled_outputs(module)
            and self._gateway.device_type_at(module.address) is None
        ]
        if not addresses:
            return

        try:
            async with self.async_gateway() as gateway:
                await gateway.connect()
                await gateway.read_outputs(addresses, self._read_timeout)
        except OSError:
            _LOGGER.debug("Could not verify TIS relay models for options", exc_info=True)

    def _publish_output_levels(self, address: BusAddress, levels: list[int] | None) -> None:
        self._publish_outputs({address: levels})

    def _publish_outputs(
        self,
        replies: Mapping[BusAddress, list[int] | None],
        *,
        confirmed_since: Mapping[BusAddress, float] | None = None,
    ) -> None:
        previous = self.data or GatewayData({}, {})
        outputs = previous.outputs.copy()
        observed_at = monotonic()
        for address, levels in replies.items():
            if levels is None:
                outputs.pop(address, None)
            else:
                self._output_retries.pop(address, None)
                outputs[address] = Reading(
                    tuple(levels), observed_at, self._stale_after,
                    write_confirmed_since=confirmed_since.get(address) if confirmed_since is not None else None,
                )
        # A relay update must not postpone the next poll of the other modules.
        self.data = GatewayData(previous.inputs, outputs)
        self.async_update_listeners()

    def _require_writable_relay(self, module: Module | None, address: BusAddress, channel: int) -> None:
        if module is None or self._module_is_disabled(module) or not self.relay_is_approved(module, channel):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="relay_not_enabled",
                translation_placeholders={"address": f"{address[0]}.{address[1]}", "channel": str(channel)},
            )

    def _require_current_writable_relay(self, address: BusAddress, channel: int) -> None:
        module = next((module for module in self.modules if module.address == address), None)
        self._require_writable_relay(module, address, channel)

    def _cached_pre_write_levels(
        self, module: Module, targets: Mapping[int, int], now: float,
    ) -> list[int] | None:
        """Use a fresh poll only when every requested channel needs an explicit write."""
        if not self._pre_write_cache_max_age or self.data is None or module.address in self._output_retries:
            return None
        reading = self.data.outputs.get(module.address)
        if reading is None or (observation := reading.relay_poll) is None:
            return None
        if (
            now >= reading.expires_at
            or now - observation.received_at >= self._pre_write_cache_max_age
            or observation.connection_generation != self._gateway.connection_generation
            or observation.module != module
            or not self.is_relay_module(module)
            or any(reading.values[channel - 1] == level for channel, level in targets.items())
        ):
            return None
        return list(reading.values)

    async def _read_before_relay_batch(
        self, modules: Mapping[BusAddress, Module], requested: Mapping[BusAddress, dict[int, int]],
    ) -> tuple[dict[BusAddress, list[int] | None], dict[BusAddress, list[int]]]:
        """Read the modules that lack a usable cache entry before writes begin."""
        fresh: dict[BusAddress, list[int] | None] = {}
        while True:
            now = monotonic()
            cached = {
                address: levels for address, targets in requested.items()
                if address not in fresh
                and (levels := self._cached_pre_write_levels(modules[address], targets, now)) is not None
            }
            missing = [address for address in requested if address not in fresh and address not in cached]
            if not missing:
                return fresh, cached
            replies = await self._gateway.read_outputs(missing, self._read_timeout)
            fresh.update((address, replies.get(address)) for address in missing)
            # A cached observation can expire while another module is being read.

    async def async_set_relays(self, changes: dict[tuple[BusAddress, int], bool]) -> None:
        """Validate the batch and verify the final states once per module."""
        if not changes:
            return

        requested = {}
        attempted: set[BusAddress] = set()

        def before_send(address: BusAddress, channel: int) -> None:
            self._require_current_writable_relay(address, channel)
            attempted.add(address)

        try:
            async with self._prioritize_relays({address for address, _ in changes}), self.async_gateway() as gateway:
                modules = {module.address: module for module in self.modules}
                for (address, channel), on in changes.items():
                    self._require_writable_relay(modules.get(address), address, channel)
                    requested.setdefault(address, {})[channel] = 100 if on else 0

                await gateway.connect()
                fresh, cached = await self._read_before_relay_batch(modules, requested)
                before = fresh | cached
                pending = {}
                for address, channels in requested.items():
                    levels = before.get(address)
                    module = modules[address]
                    for channel, level in channels.items():
                        placeholders = {"address": module.address_text, "channel": str(channel)}
                        self._require_current_writable_relay(address, channel)
                        if levels is None or len(levels) < channel:
                            self._publish_outputs(fresh)
                            raise HomeAssistantError(
                                translation_domain=DOMAIN, translation_key="relay_status_missing",
                                translation_placeholders=placeholders,
                            )
                        if not self.is_relay_module(module):
                            self._publish_outputs(fresh)
                            raise HomeAssistantError(
                                translation_domain=DOMAIN, translation_key="relay_module_changed",
                                translation_placeholders=placeholders,
                            )
                        if levels[channel - 1] != level:
                            pending.setdefault(address, {})[channel] = level

                if not pending:
                    self._publish_outputs(fresh)
                    return

                # A delayed reply from one module must not make another readback look newer.
                confirmation_started = monotonic()
                after = await gateway.write_outputs_and_read_levels(
                    pending, self._read_timeout, before_send=before_send, expected=requested,
                )
                confirmations = {address: after.get(address) for address in pending}
                confirmed_since = {}
                failed = []
                for address, levels in confirmations.items():
                    module = modules[address]
                    matches_model = self.is_relay_module(module)
                    module_failures = [
                        f"{module.address_text}:{channel}"
                        for channel, level in requested[address].items()
                        if not matches_model or levels is None or len(levels) < channel or levels[channel - 1] != level
                    ]
                    failed.extend(module_failures)
                    if not module_failures and levels is not None and len(levels) >= module.output_count:
                        confirmed_since[address] = confirmation_started
                self._publish_outputs(fresh | confirmations, confirmed_since=confirmed_since)
                if failed:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="relay_batch_unconfirmed",
                        translation_placeholders={"relays": ", ".join(failed)},
                    )
        except ServiceValidationError as error:
            if not attempted:
                raise
            if not self._stopping:
                self._publish_outputs(dict.fromkeys(attempted))
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="relay_batch_approval_changed",
            ) from error
        except (OSError, asyncio.CancelledError) as error:
            if requested and not self._stopping:
                self._publish_outputs(dict.fromkeys(requested))
            if isinstance(error, asyncio.CancelledError):
                raise
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="relay_batch_communication_error",
            ) from error

    async def async_set_switch_relay(
        self, address: BusAddress, channel: int, on: bool, context_id: str | None,
    ) -> None:
        """Collect native switch calls for the same module and Home Assistant action."""
        if context_id is None:
            await self.async_set_relay(address, channel, on)
            return

        batch = self._switch_batches.get(address)
        if batch is None or batch.context_id != context_id or batch.on != on:
            channels = Counter({channel: 1})
            task = self.hass.async_create_task(
                self._async_flush_switch_batch(address, on, channels),
                f"TIS relay switches at {address[0]}.{address[1]}",
                eager_start=False,
            )
            batch = self._switch_batches[address] = _SwitchBatch(context_id, on, channels, task)
        else:
            batch.channels[channel] += 1

        try:
            await asyncio.shield(batch.task)
        except asyncio.CancelledError:
            batch.channels[channel] -= 1
            if not batch.channels[channel]:
                del batch.channels[channel]
            raise

    async def _async_flush_switch_batch(self, address: BusAddress, on: bool, channels: Counter[int]) -> None:
        current = self._switch_batches.get(address)
        if current is not None and current.channels is channels:
            del self._switch_batches[address]
        if len(channels) == 1:
            await self.async_set_relay(address, next(iter(channels)), on)
        elif channels:
            await self.async_set_relays({(address, channel): on for channel in channels})

    async def async_set_relay(self, address: BusAddress, channel: int, on: bool) -> None:
        """Verify the approved target, write once, and publish the confirmed status."""
        placeholders = {"address": f"{address[0]}.{address[1]}", "channel": str(channel)}
        level = 100 if on else 0
        async with self._prioritize_relays((address,)), self._poll_lock:
            module = next((module for module in self.modules if module.address == address), None)
            self._require_writable_relay(module, address, channel)
            assert module is not None
            try:
                await self._gateway.connect()
                levels = self._cached_pre_write_levels(module, {channel: level}, monotonic())
                if levels is None:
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
            self._require_current_writable_relay(address, channel)
            if levels[channel - 1] == level:
                self._publish_output_levels(address, levels)
                return

            confirmation_started = monotonic()
            try:
                levels = await self._gateway.write_output_and_read_levels(
                    address, channel, level, self._read_timeout, before_send=self._require_current_writable_relay,
                )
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

            matches_model = levels is not None and len(levels) >= channel and self.is_relay_module(module)
            confirmed_since = {}
            if (
                levels is not None and len(levels) >= module.output_count
                and matches_model and levels[channel - 1] == level
            ):
                confirmed_since[address] = confirmation_started
            self._publish_outputs({address: levels}, confirmed_since=confirmed_since)
            if levels is None or len(levels) < channel:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="relay_unconfirmed",
                    translation_placeholders=placeholders,
                )
            if not matches_model:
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
