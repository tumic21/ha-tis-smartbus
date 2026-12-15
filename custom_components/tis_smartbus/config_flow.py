"""Discover and configure input and output channels on a TIS gateway."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, replace
from datetime import timedelta
from itertools import batched
from math import isfinite
from typing import Any

import probatio
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, UnitOfTime
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import entity_registry
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
)
from tis_smartbus import DEFAULT_PORT, Category, DiscoveredDevice

from .const import (
    CONF_MODULES,
    CONF_MODULE_ADDRESSES,
    CONF_POLL_INTERVAL,
    CONF_PRE_WRITE_CACHE_MAX_AGE,
    CONF_READ_RETRY_INTERVAL_MS,
    CONF_READ_TIMEOUT,
    CONF_RELAY_ACK_WINDOW_MS,
    CONF_STALE_AFTER,
    CONF_WRITABLE_RELAYS,
    DOMAIN,
    GATEWAY_NAME,
    POLL_INTERVAL,
    PRE_WRITE_CACHE_MAX_AGE,
    READ_RETRY_INTERVAL_MS,
    READ_TIMEOUT,
    RELAY_ACK_WINDOW_MS,
    STALE_AFTER,
)
from .coordinator import Module, TISConfigEntry, format_module_name
from .gateway import INPUT_COUNTS, BusAddress, TISGatewayClient, parse_bus_address, parse_gateway_host

_DISCOVERY_PASSES = 3
_DISCOVERY_TIMEOUT = 2.0
_OUTPUT_SCAN_BATCH_SIZE = 4
_OUTPUT_SCAN_TIMEOUT = 2.4
_SELECTED_MODULES = "discovered_modules"
_RESCAN = "rescan"
_DEEP_SCAN = "deep_scan"
_ADVANCED_TIMING = "advanced_timing"
_MAX_ACK_WINDOW_MS = 500


def _addresses(user_input: dict[str, Any]) -> list[BusAddress]:
    manual = user_input.get(CONF_MODULE_ADDRESSES, "").replace(",", " ").split()
    selected = user_input.get(_SELECTED_MODULES, ())
    return list(dict.fromkeys(parse_bus_address(value) for value in (*selected, *manual)))


def _configured_modules(entry: TISConfigEntry | None) -> dict[BusAddress, Module]:
    if entry is None:
        return {}
    modules = (Module(**data) for data in entry.data[CONF_MODULES])
    return {module.address: module for module in modules}


class TISConfigFlow(ConfigFlow, domain=DOMAIN):
    """Configure the gateway and add modules by discovery or bus address."""

    VERSION = 1
    MINOR_VERSION = 3

    _setup_host: str | None = None
    _discovery_host: str | None = None
    _discovered: dict[BusAddress, DiscoveredDevice] | None = None
    _discovered_outputs: set[BusAddress] | None = None
    _scan_task: asyncio.Task[None] | None = None
    _scan_failed = False
    _deep_scan = False
    _previous_selection: dict[str, Any] | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> TISOptionsFlow:
        return TISOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors = {}
        placeholders = {"port": str(DEFAULT_PORT)}
        if user_input is not None:
            try:
                host = parse_gateway_host(user_input[CONF_HOST])
            except ValueError:
                errors[CONF_HOST] = "invalid_host"
            try:
                addresses = _addresses(user_input)
            except ValueError:
                errors[CONF_MODULE_ADDRESSES] = "invalid_addresses"

            if not errors:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                if not addresses:
                    self._setup_host = host
                    return await self.async_step_select_modules()

                result = await self._save_modules(host, None, addresses, errors, placeholders)
                if result is not None:
                    return result

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({
                    probatio.Required(CONF_HOST): TextSelector(),
                    probatio.Optional(CONF_MODULE_ADDRESSES): TextSelector(),
                }),
                user_input,
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_reconfigure_menu()

    async def async_step_reconfigure_menu(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="reconfigure_menu",
            menu_options={
                "select_modules": "Add modules",
                "add_by_address": "Add by address",
                "gateway_address": "Change gateway address",
            },
        )

    async def async_step_gateway_address(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors = {}
        previous_host = entry.data[CONF_HOST]
        if user_input is not None:
            try:
                host = parse_gateway_host(user_input[CONF_HOST])
            except ValueError:
                errors[CONF_HOST] = "invalid_host"
            else:
                if host == previous_host:
                    return self.async_update_reload_and_abort(
                        entry, reload_even_if_entry_is_unchanged=False,
                    )
                try:
                    reachable = await self._verify_gateway_address(host, entry)
                except OSError:
                    reachable = False
                if entry.data[CONF_HOST] != previous_host:
                    errors["base"] = "gateway_changed"
                elif not reachable:
                    errors["base"] = "cannot_verify_gateway"
                else:
                    return self.async_update_reload_and_abort(
                        entry,
                        data_updates={CONF_HOST: host},
                        options={**entry.options, CONF_WRITABLE_RELAYS: []},
                        reason="gateway_address_updated",
                    )

        return self.async_show_form(
            step_id="gateway_address",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({probatio.Required(CONF_HOST): TextSelector()}),
                user_input or dict(entry.data),
            ),
            errors=errors,
        )

    async def _verify_gateway_address(self, host: str, entry: TISConfigEntry) -> bool:
        """Require valid status from an existing module before changing gateways."""
        async with entry.setup_lock, AsyncExitStack() as stack:
            if entry.state is ConfigEntryState.LOADED:
                active = await stack.enter_async_context(entry.runtime_data.async_gateway())
                # Unicast replies and broadcasts share the listening port.
                await active.close()
            gateway = await stack.enter_async_context(TISGatewayClient(host))
            modules = _configured_modules(entry).values()
            if not modules:
                return bool(await gateway.discover())
            read_timeout = entry.options.get(CONF_READ_TIMEOUT, READ_TIMEOUT)
            inputs, outputs = await asyncio.gather(
                gateway.read_inputs([module.address for module in modules if module.input_count], read_timeout),
                gateway.read_outputs([module.address for module in modules if module.output_count], read_timeout),
            )
            for module in modules:
                if inputs.get(module.address) or outputs.get(module.address):
                    if module.model is None:
                        return True
                    device_type = gateway.device_type_at(module.address)
                    if device_type is not None and device_type.model == module.model:
                        return True
            return False

    async def async_step_add_by_address(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Add known modules without waiting for a discovery scan."""
        entry = self._get_reconfigure_entry()
        errors = {}
        placeholders = {"port": str(DEFAULT_PORT)}
        if user_input is not None:
            try:
                addresses = _addresses(user_input)
            except ValueError:
                errors[CONF_MODULE_ADDRESSES] = "invalid_addresses"
            else:
                result = await self._save_modules(entry.data[CONF_HOST], entry, addresses, errors, placeholders)
                if result is not None:
                    return result

        return self.async_show_form(
            step_id="add_by_address",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({probatio.Required(CONF_MODULE_ADDRESSES): TextSelector()}),
                user_input,
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_select_modules(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show discovered modules and one manual address field."""
        entry = self._get_reconfigure_entry() if self.source == SOURCE_RECONFIGURE else None
        host = entry.data[CONF_HOST] if entry is not None else self._setup_host
        if host is None:
            return await self.async_step_user()
        if host != self._discovery_host:
            self._discovery_host = host
            self._discovered = None
            self._discovered_outputs = None

        deep_scan = bool(user_input and user_input.get(_DEEP_SCAN))
        if self._discovered is None or deep_scan or (user_input and user_input.get(_RESCAN)):
            self._deep_scan = deep_scan
            self._previous_selection = user_input
            return await self.async_step_scan_modules()

        choices = self._module_choices(_configured_modules(entry))
        choice_values = {choice["value"] for choice in choices}
        errors = {"base": "cannot_discover"} if self._scan_failed else {}
        placeholders = {"port": str(DEFAULT_PORT)}
        if user_input is not None:
            errors = {}
            if not set(user_input.get(_SELECTED_MODULES, ())) <= choice_values:
                errors[_SELECTED_MODULES] = "invalid_module_selection"
            try:
                addresses = _addresses(user_input)
            except ValueError:
                errors[CONF_MODULE_ADDRESSES] = "invalid_addresses"
            if not errors:
                result = await self._save_modules(host, entry, addresses, errors, placeholders)
                if result is not None:
                    return result

        schema: dict[Any, Any] = {}
        if choices:
            schema[probatio.Optional(_SELECTED_MODULES)] = SelectSelector(
                SelectSelectorConfig(options=choices, multiple=True),
            )
        schema[probatio.Optional(CONF_MODULE_ADDRESSES)] = TextSelector()
        schema[probatio.Optional(_RESCAN, default=False)] = BooleanSelector()
        schema[probatio.Optional(_DEEP_SCAN, default=False)] = BooleanSelector()
        suggested = dict(user_input if user_input is not None else self._previous_selection or {})
        self._previous_selection = None
        if _SELECTED_MODULES in suggested:
            suggested[_SELECTED_MODULES] = [
                value for value in suggested[_SELECTED_MODULES] if value in choice_values
            ]
        suggested.update({_RESCAN: False, _DEEP_SCAN: False})
        return self.async_show_form(
            step_id="select_modules",
            data_schema=self.add_suggested_values_to_schema(probatio.Schema(schema), suggested),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_scan_modules(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Report progress while looking up module identities and output levels."""
        if self._scan_task is None:
            entry = self._get_reconfigure_entry() if self.source == SOURCE_RECONFIGURE else None
            host = entry.data[CONF_HOST] if entry is not None else self._setup_host
            if host is None:
                return await self.async_step_user()
            self._scan_failed = False
            self._scan_task = self.hass.async_create_background_task(
                self._discover(host, entry, deep=self._deep_scan), "TIS module discovery", eager_start=False,
            )

        if not self._scan_task.done():
            return self.async_show_progress(
                step_id="scan_modules",
                progress_action="deep_scan_modules" if self._deep_scan else "discover_modules",
                progress_task=self._scan_task,
            )

        try:
            self._scan_task.result()
        except OSError:
            self._scan_failed = True
        finally:
            self._scan_task = None
        return self.async_show_progress_done(next_step_id="select_modules")

    @asynccontextmanager
    async def _gateway(self, host: str, entry: TISConfigEntry | None) -> AsyncIterator[TISGatewayClient]:
        if entry is None:
            async with TISGatewayClient(host) as gateway:
                yield gateway
            return

        async with entry.setup_lock:
            if entry.data[CONF_HOST] != host:
                raise OSError("The configured TIS gateway address changed")
            if entry.state is ConfigEntryState.LOADED and entry.runtime_data.host == host:
                async with entry.runtime_data.async_gateway() as gateway:
                    await gateway.connect()
                    yield gateway
            elif entry.state is ConfigEntryState.SETUP_RETRY:
                # The failed setup released the socket. Probe while the next retry waits.
                async with TISGatewayClient(host) as gateway:
                    yield gateway
            else:
                raise OSError("The configured TIS gateway is not running")

    async def _discover(self, host: str, entry: TISConfigEntry | None, *, deep: bool) -> None:
        discovered: dict[BusAddress, DiscoveredDevice] = {}
        discovered_outputs: set[BusAddress] = set()
        self._discovered = discovered
        self._discovered_outputs = discovered_outputs

        for _ in range(_DISCOVERY_PASSES):
            async with self._gateway(host, entry) as gateway:
                devices = await gateway.discover(timeout=_DISCOVERY_TIMEOUT)
            for device in devices:
                previous = discovered.get(device.address)
                if not device.name and previous is not None:
                    device = replace(device, name=previous.name)
                discovered[device.address] = device

        if not deep:
            return

        # Some relays answer directed status requests while ignoring bus-wide discovery.
        configured = _configured_modules(entry)
        known_outputs = {address for address, module in configured.items() if module.output_count}
        subnets = sorted({subnet for subnet, _ in discovered.keys() | configured.keys()} or {1})
        addresses = ((subnet, device) for subnet in subnets for device in range(1, 255))
        batches = list(batched(addresses, _OUTPUT_SCAN_BATCH_SIZE))
        for index, batch in enumerate(batches, 1):
            candidates = [address for address in batch if address not in known_outputs]
            if candidates:
                responding = await self._scan_outputs(host, entry, candidates, discovered, discovered_outputs)
                if responding or known_outputs.intersection(batch):
                    # Follow up individually where another relay may have masked a reply.
                    for address in candidates:
                        if address not in responding:
                            await self._scan_outputs(host, entry, [address], discovered, discovered_outputs)
            self.async_update_progress(index / len(batches))

    async def _scan_outputs(
        self,
        host: str,
        entry: TISConfigEntry | None,
        addresses: list[BusAddress],
        discovered: dict[BusAddress, DiscoveredDevice],
        discovered_outputs: set[BusAddress],
    ) -> set[BusAddress]:
        responding = set()
        async with self._gateway(host, entry) as gateway:
            readings = await gateway.read_outputs(addresses, _OUTPUT_SCAN_TIMEOUT)
            for address, levels in readings.items():
                if not levels:
                    continue
                device_type = gateway.device_type_at(address)
                if device_type is None:
                    continue
                previous = discovered.get(address)
                discovered[address] = DiscoveredDevice(
                    *address, device_type, previous.name if previous is not None else "",
                )
                discovered_outputs.add(address)
                responding.add(address)
        return responding

    def _module_choices(self, configured: dict[BusAddress, Module]) -> list[SelectOptionDict]:
        choices = []
        discovered = self._discovered or {}
        confirmed_outputs = self._discovered_outputs or set()
        for address in sorted(discovered.keys() | configured.keys()):
            device = discovered.get(address)
            module = configured.get(address)
            configured_inputs = module.input_count if module is not None else 0
            configured_outputs = module.output_count if module is not None else 0
            inputs = configured_inputs or (device is not None and device.device_type.code in INPUT_COUNTS)
            outputs = configured_outputs or address in confirmed_outputs or (
                device is not None and device.device_type.category in (Category.RELAY, Category.DIMMER)
            )
            if not inputs and not outputs:
                continue

            kinds = "Input and output" if inputs and outputs else "Input" if inputs else "Output"
            if module is not None and (not inputs or configured_inputs) and (not outputs or configured_outputs):
                kinds = f"{kinds}, already added"
            value = f"{address[0]}.{address[1]}"
            name = (module.name if module is not None else None) or (device.name if device is not None else None)
            model = device.device_type.model if device is not None else module.model
            label = format_module_name(value, name, model, include_details=True)
            choices.append(SelectOptionDict(value=value, label=f"{label} — {kinds}"))
        return choices

    async def _save_modules(
        self,
        host: str,
        entry: TISConfigEntry | None,
        addresses: list[BusAddress],
        errors: dict[str, str],
        placeholders: dict[str, str],
    ) -> ConfigFlowResult | None:
        if not addresses:
            errors["base"] = "no_modules"
            return None
        try:
            modules, missing = await self._probe(host, entry, addresses)
        except OSError:
            errors["base"] = "cannot_connect"
            return None
        if missing:
            errors["base"] = "no_channel_status"
            placeholders["addresses"] = ", ".join(missing)
            return None
        if entry is not None and entry.data[CONF_HOST] != host:
            errors["base"] = "gateway_changed"
            return None

        # Another flow may have added modules while status requests were in flight.
        configured = _configured_modules(entry)
        changed = False
        for module in modules:
            previous = configured.get(module.address)
            if previous is None:
                configured[module.address] = module
                changed = True
                continue
            if previous.model is not None and previous.model != module.model:
                errors["base"] = "module_changed"
                placeholders["address"] = module.address_text
                return None
            if (module.input_count and not previous.input_count) or (module.output_count and not previous.output_count):
                configured[module.address] = replace(
                    previous,
                    input_count=previous.input_count or module.input_count,
                    output_count=previous.output_count or module.output_count,
                    name=previous.name or module.name,
                    model=previous.model or module.model,
                )
                changed = True
        if not changed:
            errors["base"] = "no_new_modules"
            return None

        inventory = [asdict(module) for module in configured.values()]
        if entry is not None:
            return self.async_update_reload_and_abort(
                entry, data_updates={CONF_MODULES: inventory}, reason="modules_added",
            )
        return self.async_create_entry(title=GATEWAY_NAME, data={CONF_HOST: host, CONF_MODULES: inventory})

    async def _probe(
        self, host: str, entry: TISConfigEntry | None, addresses: list[BusAddress],
    ) -> tuple[list[Module], list[str]]:
        """Verify selected modules individually so their status replies do not compete."""
        configured = _configured_modules(entry)
        discovered = self._discovered
        read_timeout = entry.options.get(CONF_READ_TIMEOUT, READ_TIMEOUT) if entry is not None else READ_TIMEOUT
        modules = []
        missing = []
        for address in addresses:
            previous = configured.get(address)
            device = discovered.get(address) if discovered is not None else None
            input_supported = device is None or device.device_type.code in INPUT_COUNTS
            input_addresses = [address] if input_supported and (previous is None or not previous.input_count) else []
            output_addresses = [address] if previous is None or not previous.output_count else []
            if not input_addresses and not output_addresses:
                continue

            async with self._gateway(host, entry) as gateway:
                inputs, outputs = await asyncio.gather(
                    gateway.read_inputs(input_addresses, read_timeout),
                    gateway.read_outputs(output_addresses, read_timeout),
                )
                input_count = len(inputs.get(address) or ())
                output_count = len(outputs.get(address) or ())
                if not input_count and not output_count:
                    if previous is None:
                        missing.append(f"{address[0]}.{address[1]}")
                    continue

                device_type = gateway.device_type_at(address)
                if discovered is None:
                    discovered = {item.address: item for item in await gateway.discover()}
                    device = discovered.get(address)
                modules.append(Module(
                    *address,
                    input_count=input_count,
                    output_count=output_count,
                    name=(device.name or None) if device is not None else None,
                    model=device_type.model if device_type is not None else None,
                ))
        return modules, missing


class TISOptionsFlow(OptionsFlowWithReload):
    """Configure status timing and relay permissions."""

    _approval_host: str | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        host = entry.data[CONF_HOST]
        if self._approval_host is not None and self._approval_host != host:
            return self.async_abort(reason="gateway_changed")
        self._approval_host = host
        coordinator = entry.runtime_data if entry.state is ConfigEntryState.LOADED else None
        if user_input is None and coordinator is not None and coordinator.host == host:
            await coordinator.async_verify_unpolled_relays()
            if entry.data[CONF_HOST] != host:
                return self.async_abort(reason="gateway_changed")
        approved = entry.options.get(CONF_WRITABLE_RELAYS, ())
        registry = entity_registry.async_get(self.hass)
        choices = []
        for data in entry.data[CONF_MODULES]:
            module = Module(**data)
            can_enable = (
                coordinator is not None and coordinator.host == host and coordinator.is_relay_module(module)
            )
            module_name = format_module_name(module.address_text, module.name, module.model, include_details=True)
            for channel in module.output_channels():
                key = module.relay_key(channel)
                if can_enable or key in approved:
                    unique_id = module.channel_unique_id(entry.entry_id, "output", channel)
                    sensor_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
                    sensor = registry.async_get(sensor_id) if sensor_id is not None else None
                    if sensor is not None and sensor.name:
                        label = f"{sensor.name} · {module.address_text}, channel {channel}"
                    else:
                        original_name = sensor.original_name if sensor is not None else None
                        relay_name = original_name or f"Relay {channel}"
                        label = f"{module_name} · {relay_name}"
                    choices.append(SelectOptionDict(value=key, label=label))

        timing: dict[str, float] = {
            CONF_POLL_INTERVAL: entry.options.get(CONF_POLL_INTERVAL, POLL_INTERVAL.total_seconds()),
            CONF_READ_TIMEOUT: entry.options.get(CONF_READ_TIMEOUT, READ_TIMEOUT),
            CONF_STALE_AFTER: entry.options.get(CONF_STALE_AFTER, STALE_AFTER),
            CONF_PRE_WRITE_CACHE_MAX_AGE: entry.options.get(CONF_PRE_WRITE_CACHE_MAX_AGE, PRE_WRITE_CACHE_MAX_AGE),
        }
        advanced_timing = {
            CONF_READ_RETRY_INTERVAL_MS: entry.options.get(CONF_READ_RETRY_INTERVAL_MS, READ_RETRY_INTERVAL_MS),
            CONF_RELAY_ACK_WINDOW_MS: entry.options.get(CONF_RELAY_ACK_WINDOW_MS, RELAY_ACK_WINDOW_MS),
        }
        errors = {}
        if user_input is not None:
            updates: dict[str, Any] = {key: user_input.get(key, value) for key, value in timing.items()}
            errors = {
                key: "invalid_cache_age" if key == CONF_PRE_WRITE_CACHE_MAX_AGE else "invalid_timing"
                for key, seconds in updates.items()
                if not isfinite(seconds) or seconds < (0 if key == CONF_PRE_WRITE_CACHE_MAX_AGE else 1)
            }
            if CONF_POLL_INTERVAL not in errors and updates[CONF_POLL_INTERVAL] >= timedelta.max.total_seconds():
                errors[CONF_POLL_INTERVAL] = "invalid_poll_interval"
            advanced_input = user_input.get(_ADVANCED_TIMING, {})
            advanced_updates = {key: advanced_input.get(key, default) for key, default in advanced_timing.items()}
            retry = advanced_updates[CONF_READ_RETRY_INTERVAL_MS]
            ack_window = advanced_updates[CONF_RELAY_ACK_WINDOW_MS]
            if not isfinite(retry) or retry < 1 or not 0 <= ack_window <= _MAX_ACK_WINDOW_MS:
                errors["base"] = "invalid_advanced_timing"
            updates.update(advanced_updates)
            if CONF_WRITABLE_RELAYS in user_input:
                selected = list(dict.fromkeys(user_input[CONF_WRITABLE_RELAYS]))
                if not set(selected) <= {choice["value"] for choice in choices}:
                    errors[CONF_WRITABLE_RELAYS if choices else "base"] = "invalid_relay_channels"
                elif choices:
                    updates[CONF_WRITABLE_RELAYS] = selected
            if not errors:
                return self.async_create_entry(data={**entry.options, **updates})

        schema: dict[Any, Any] = {
            probatio.Required(key, default=value): NumberSelector(NumberSelectorConfig(
                min=0 if key == CONF_PRE_WRITE_CACHE_MAX_AGE else 1, step="any", unit_of_measurement=UnitOfTime.SECONDS,
            ))
            for key, value in timing.items()
        }
        if choices:
            schema[probatio.Optional(CONF_WRITABLE_RELAYS)] = SelectSelector(
                SelectSelectorConfig(options=choices, multiple=True),
            )
        schema[probatio.Optional(_ADVANCED_TIMING, default=dict)] = section(
            probatio.Schema({
                probatio.Required(CONF_READ_RETRY_INTERVAL_MS, default=advanced_timing[CONF_READ_RETRY_INTERVAL_MS]):
                    NumberSelector(NumberSelectorConfig(min=1, step="any", unit_of_measurement="ms")),
                probatio.Required(CONF_RELAY_ACK_WINDOW_MS, default=advanced_timing[CONF_RELAY_ACK_WINDOW_MS]):
                    NumberSelector(NumberSelectorConfig(
                        min=0, max=_MAX_ACK_WINDOW_MS, step="any", unit_of_measurement="ms",
                    )),
            }),
            {"collapsed": "base" not in errors},
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(schema),
                {**timing, CONF_WRITABLE_RELAYS: list(approved)} if user_input is None else user_input,
            ),
            errors=errors,
        )
