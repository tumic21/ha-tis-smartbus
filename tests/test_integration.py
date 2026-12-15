"""Exercise setup, polling, discovery, and relay control with a mocked gateway."""

from asyncio import Event, create_task, gather, timeout
from dataclasses import replace
from json import dumps
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import ANY, AsyncMock, Mock, create_autospec, patch

import probatio
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntries,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.components.switch import DATA_COMPONENT as SWITCH_COMPONENT, async_setup as async_setup_ha_switch
from homeassistant.const import CONF_HOST, PERCENTAGE
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import AbortFlow, FlowResultType
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation, device_registry, entity_registry
from homeassistant.helpers.storage import Store
from tis_smartbus import Category, DiscoveredDevice, OpCode, lookup

from custom_components.tis_smartbus import async_migrate_entry, async_remove_config_entry_device, async_setup
from custom_components.tis_smartbus.binary_sensor import TISInput
from custom_components.tis_smartbus.config_flow import TISConfigFlow, TISOptionsFlow
from custom_components.tis_smartbus.const import (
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
    SERVICE_SET_RELAY,
    SERVICE_SET_RELAYS,
    STALE_AFTER,
)
from custom_components.tis_smartbus.coordinator import TISCoordinator
from custom_components.tis_smartbus.diagnostics import async_get_config_entry_diagnostics
from custom_components.tis_smartbus.gateway import (
    INPUT_STATUS_REPLY,
    OUTPUT_STATUS_REPLY,
    READ_INPUT_STATUS,
    READ_OUTPUT_STATUS,
    TISGatewayClient,
)
from custom_components.tis_smartbus.sensor import TISOutputLevel
from custom_components.tis_smartbus.switch import async_setup_entry as async_setup_switches

HOST = "192.0.2.1"
NEW_HOST = "192.0.2.2"
INPUT = (1, 2)
RELAY = (1, 3)
RELAY_KEY = "1.3:1"
RELAY_MODEL = "VLC-12CH-10A"


class SmartBusTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        config_dir = self.enterContext(TemporaryDirectory())
        self.hass = HomeAssistant(config_dir)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        device_registry.async_setup(self.hass)
        with patch.object(Store, "async_load", return_value=None):
            await gather(
                self.hass.config_entries.async_initialize(),
                device_registry.async_load(self.hass),
                entity_registry.async_load(self.hass),
            )
        self.gateway = create_autospec(TISGatewayClient, instance=True)
        self.gateway.__aenter__.return_value = self.gateway
        self.gateway.read_inputs.return_value = {INPUT: ["closed"]}
        self.gateway.read_outputs.return_value = {RELAY: [0]}
        self.gateway.device_type_at.return_value = SimpleNamespace(
            category=Category.RELAY, code=0, model=RELAY_MODEL,
        )
        self.entry = ConfigEntry(
            data={
                CONF_HOST: HOST,
                CONF_MODULES: [
                    {"subnet": INPUT[0], "device": INPUT[1], "input_count": 1, "output_count": 0},
                    {
                        "subnet": RELAY[0], "device": RELAY[1], "input_count": 0,
                        "output_count": 1, "model": RELAY_MODEL,
                    },
                ],
            },
            discovery_keys=MappingProxyType({}),
            domain=DOMAIN,
            minor_version=1,
            options={CONF_WRITABLE_RELAYS: [RELAY_KEY], "other_option": True},
            source=SOURCE_USER,
            state=ConfigEntryState.SETUP_IN_PROGRESS,
            subentries_data=None,
            title="TIS Gateway",
            unique_id=DOMAIN,
            version=1,
        )
        self.enterContext(patch(
            "custom_components.tis_smartbus.coordinator.TISGatewayClient", return_value=self.gateway,
        ))
        self.coordinator = TISCoordinator(self.hass, self.entry)
        self.addAsyncCleanup(self.coordinator.async_shutdown)

    def config_flow(self, source: str = SOURCE_USER) -> TISConfigFlow:
        flow = TISConfigFlow()
        flow.hass = self.hass
        flow.handler = DOMAIN
        flow.flow_id = "config-flow"
        flow.context = {"source": source, "entry_id": self.entry.entry_id}
        return flow

    async def async_register_entry(self) -> None:
        with patch.object(self.hass.config_entries, "async_setup", return_value=True):
            await self.hass.config_entries.async_add(self.entry)

    async def test_setup_rejects_non_unicast_gateway_addresses(self) -> None:
        flow = self.config_flow()
        for host in ("0.0.0.0", "224.0.0.1", "255.255.255.255"):
            with self.subTest(host=host):
                result = await flow.async_step_user({CONF_HOST: host})
                self.assertEqual(result["errors"], {CONF_HOST: "invalid_host"})
                with self.assertRaises(ValueError):
                    TISGatewayClient(host)

    async def test_manual_setup_recovers_from_invalid_address_and_gateway_failures(self) -> None:
        flow = self.config_flow()
        form = await flow.async_step_user({CONF_HOST: HOST, CONF_MODULE_ADDRESSES: "1.0"})
        self.assertEqual(form["errors"], {CONF_MODULE_ADDRESSES: "invalid_addresses"})

        user_input = {CONF_HOST: HOST, CONF_MODULE_ADDRESSES: "1.3"}
        with patch("custom_components.tis_smartbus.config_flow.TISGatewayClient", return_value=self.gateway):
            self.gateway.__aenter__.side_effect = OSError("gateway unavailable")
            form = await flow.async_step_user(user_input)
            self.assertEqual(form["errors"], {"base": "cannot_connect"})

            self.gateway.__aenter__.side_effect = None
            self.gateway.read_outputs.return_value = {RELAY: None}
            form = await flow.async_step_user(user_input)
            self.assertEqual(form["errors"], {"base": "no_channel_status"})
            self.assertEqual(form["description_placeholders"]["addresses"], "1.3")

            self.gateway.read_outputs.return_value = {RELAY: [0]}
            self.gateway.discover.return_value = [
                DiscoveredDevice(*RELAY, self.gateway.device_type_at.return_value, "Relay module"),
            ]
            result = await flow.async_step_user(user_input)
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(flow.unique_id, DOMAIN)
        self.assertEqual(result["data"][CONF_HOST], HOST)
        self.assertEqual(result["data"][CONF_MODULES], [
            {"subnet": 1, "device": 3, "input_count": 0, "output_count": 1, "model": RELAY_MODEL,
             "name": "Relay module"},
        ])

    async def test_setup_aborts_if_the_gateway_entry_exists(self) -> None:
        await self.async_register_entry()
        with (
            patch("custom_components.tis_smartbus.config_flow.TISGatewayClient") as gateway,
            self.assertRaises(AbortFlow) as error,
        ):
            await self.config_flow().async_step_user({CONF_HOST: NEW_HOST, CONF_MODULE_ADDRESSES: "1.3"})
        self.assertEqual(error.exception.reason, "already_configured")
        gateway.assert_not_called()

    async def test_setup_recovers_after_discovery_fails(self) -> None:
        flow = self.config_flow()
        self.assertEqual((await flow.async_step_select_modules())["step_id"], "user")
        self.assertEqual((await flow.async_step_scan_modules())["step_id"], "user")
        with patch("custom_components.tis_smartbus.config_flow.TISGatewayClient", return_value=self.gateway):
            self.gateway.discover.side_effect = OSError("scan failed")
            result = await flow.async_step_user({CONF_HOST: HOST})
            with self.assertRaises(OSError):
                await result["progress_task"]
            self.assertEqual((await flow.async_step_scan_modules())["step_id"], "select_modules")
            self.assertEqual((await flow.async_step_select_modules())["errors"], {"base": "cannot_discover"})

            form = await flow.async_step_select_modules({
                "discovered_modules": ["1.99"], CONF_MODULE_ADDRESSES: "1.255",
            })
            self.assertEqual(form["errors"], {
                "discovered_modules": "invalid_module_selection", CONF_MODULE_ADDRESSES: "invalid_addresses",
            })
            form = await flow.async_step_select_modules({})
            self.assertEqual(form["errors"], {"base": "no_modules"})

            self.gateway.discover.side_effect = None
            self.gateway.discover.return_value = [
                DiscoveredDevice(*RELAY, self.gateway.device_type_at.return_value, "Discovered relay"),
            ]
            result = await flow.async_step_select_modules({"rescan": True})
            await self.finish_scan(flow, result)
            result = await flow.async_step_select_modules({"discovered_modules": ["1.3"]})
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(flow.unique_id, DOMAIN)
        self.assertEqual(result["data"][CONF_MODULES][0]["name"], "Discovered relay")

    async def test_disabled_modules_are_skipped_until_enabled(self) -> None:
        await self.async_register_entry()
        registry = device_registry.async_get(self.hass)
        input_device, relay_device = (
            registry.async_get_or_create(
                config_entry_id=self.entry.entry_id,
                identifiers={module.device_identifier(self.entry.entry_id)},
            )
            for module in self.coordinator.modules
        )
        await self.coordinator.async_config_entry_first_refresh()
        self.assertIn(RELAY, self.coordinator.data.outputs)

        registry.async_update_device(relay_device.id, disabled_by=device_registry.DeviceEntryDisabler.USER)
        self.gateway.read_outputs.reset_mock()
        self.gateway.read_outputs.return_value = {}
        await self.coordinator.async_refresh()
        self.gateway.read_outputs.assert_awaited_once_with([], 5.0, should_defer=ANY, on_reply=ANY)
        self.assertNotIn(RELAY, self.coordinator.data.outputs)
        self.assertIn(INPUT, self.coordinator.data.inputs)
        with self.assertRaises(ServiceValidationError):
            await self.coordinator.async_set_relay(RELAY, 1, True)
        self.gateway.read_outputs.assert_awaited_once()
        self.gateway.write_output_and_read_levels.assert_not_awaited()

        registry.async_update_device(input_device.id, disabled_by=device_registry.DeviceEntryDisabler.USER)
        self.gateway.reset_mock()
        await self.coordinator.async_refresh()
        self.assertTrue(self.coordinator.last_update_success)
        self.assertEqual(self.coordinator.data.inputs, {})
        self.assertEqual(self.coordinator.data.outputs, {})
        self.gateway.connect.assert_not_awaited()
        self.gateway.read_inputs.assert_not_awaited()
        self.gateway.read_outputs.assert_not_awaited()

        registry.async_update_device(relay_device.id, disabled_by=None)
        self.gateway.read_inputs.return_value = {}
        self.gateway.read_outputs.return_value = {RELAY: [100]}
        await self.coordinator.async_refresh()
        self.gateway.read_inputs.assert_awaited_once_with([], 5.0, should_defer=ANY, on_reply=ANY)
        self.gateway.read_outputs.assert_awaited_once_with([RELAY], 5.0, should_defer=ANY, on_reply=ANY)
        self.assertEqual(self.coordinator.data.outputs[RELAY].values, (100,))

    async def test_polling_follows_enabled_input_and_output_entities(self) -> None:
        await self.async_register_entry()
        input_module, relay_module = self.entry.data[CONF_MODULES]
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_MODULES: [input_module, {**relay_module, "input_count": 1}]},
        )
        module = self.coordinator.modules[1]
        registry = entity_registry.async_get(self.hass)
        input_entry, sensor_entry, switch_entry = (
            registry.async_get_or_create(
                domain, DOMAIN, module.channel_unique_id(self.entry.entry_id, direction, 1),
                config_entry=self.entry, disabled_by=disabled_by,
            )
            for domain, direction, disabled_by in (
                ("binary_sensor", "input", entity_registry.RegistryEntryDisabler.USER),
                ("sensor", "output", entity_registry.RegistryEntryDisabler.USER),
                ("switch", "relay", None),
            )
        )
        self.gateway.read_inputs.side_effect = lambda addresses, _, **kwargs: {address: ["closed"] for address in addresses}
        self.gateway.read_outputs.side_effect = lambda addresses, _, **kwargs: {address: [100] for address in addresses}
        await self.coordinator.async_config_entry_first_refresh()
        self.gateway.read_inputs.assert_awaited_once_with([INPUT], 5.0, should_defer=ANY, on_reply=ANY)
        self.gateway.read_outputs.assert_awaited_once_with([RELAY], 5.0, should_defer=ANY, on_reply=ANY)

        registry.async_update_entity(switch_entry.entity_id, disabled_by=entity_registry.RegistryEntryDisabler.USER)
        self.gateway.reset_mock()
        await self.coordinator.async_refresh()
        self.gateway.read_inputs.assert_awaited_once_with([INPUT], 5.0, should_defer=ANY, on_reply=ANY)
        self.gateway.read_outputs.assert_awaited_once_with([], 5.0, should_defer=ANY, on_reply=ANY)
        self.assertEqual(self.coordinator.data.outputs, {})

        registry.async_update_entity(input_entry.entity_id, disabled_by=None)
        registry.async_update_entity(sensor_entry.entity_id, disabled_by=None)
        self.gateway.reset_mock()
        await self.coordinator.async_refresh()
        self.gateway.read_inputs.assert_awaited_once_with([INPUT, RELAY], 5.0, should_defer=ANY, on_reply=ANY)
        self.gateway.read_outputs.assert_awaited_once_with([RELAY], 5.0, should_defer=ANY, on_reply=ANY)

    async def test_options_verify_relays_without_enabled_outputs(self) -> None:
        await self.async_register_entry()
        self.hass.config_entries.async_update_entry(self.entry, options={CONF_WRITABLE_RELAYS: []})
        module = self.coordinator.modules[1]
        entity_registry.async_get(self.hass).async_get_or_create(
            "sensor", DOMAIN, module.channel_unique_id(self.entry.entry_id, "output", 1),
            config_entry=self.entry, disabled_by=entity_registry.RegistryEntryDisabler.USER,
        )
        device_type = self.gateway.device_type_at.return_value
        self.gateway.device_type_at.return_value = None
        self.gateway.read_outputs.side_effect = lambda addresses, _, **kwargs: {address: [0] for address in addresses}
        await self.coordinator.async_config_entry_first_refresh()
        self.gateway.read_outputs.assert_awaited_once_with([], 5.0, should_defer=ANY, on_reply=ANY)
        self.entry.runtime_data = self.coordinator
        self.entry._async_set_state(self.hass, ConfigEntryState.LOADED, None)

        def read_relay(addresses, _):
            self.gateway.device_type_at.return_value = device_type
            return {address: [0] for address in addresses}

        self.gateway.read_outputs.reset_mock()
        self.gateway.read_outputs.side_effect = read_relay
        flow = TISOptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "options-flow"
        form = await flow.async_step_init()
        self.gateway.read_outputs.assert_awaited_once_with([RELAY], 5.0)
        selector = next(
            selector for key, selector in form["data_schema"].schema.items()
            if key.schema == CONF_WRITABLE_RELAYS
        )
        self.assertEqual([option["value"] for option in selector.config["options"]], [RELAY_KEY])

    async def test_delete_module_updates_inventory_and_revokes_relay_approval(self) -> None:
        await self.async_register_entry()
        self.coordinator.register_gateway()
        registry = device_registry.async_get(self.hass)
        input_device, relay_device = (
            registry.async_get_or_create(
                config_entry_id=self.entry.entry_id,
                identifiers={module.device_identifier(self.entry.entry_id)},
            )
            for module in self.coordinator.modules
        )
        registry.async_update_device(relay_device.id, disabled_by=device_registry.DeviceEntryDisabler.USER)
        relay_device = registry.async_get(relay_device.id)
        gateway_device = registry.async_get(self.coordinator.gateway_device_id)

        with patch.object(self.hass.config_entries, "async_schedule_reload") as reload_entry:
            self.assertFalse(await async_remove_config_entry_device(self.hass, self.entry, gateway_device))
            reload_entry.assert_not_called()
            self.assertTrue(await async_remove_config_entry_device(self.hass, self.entry, relay_device))
            reload_entry.assert_called_once_with(self.entry.entry_id)

        self.assertEqual([module.address for module in self.coordinator.modules], [INPUT])
        self.assertEqual(self.entry.options, {CONF_WRITABLE_RELAYS: [], "other_option": True})
        registry.async_remove_device(relay_device.id)
        self.gateway.read_outputs.return_value = {}
        await self.coordinator.async_config_entry_first_refresh()
        self.gateway.read_inputs.assert_awaited_once_with([INPUT], 5.0, should_defer=ANY, on_reply=ANY)
        self.gateway.read_outputs.assert_awaited_once_with([], 5.0, should_defer=ANY, on_reply=ANY)

        with patch.object(self.hass.config_entries, "async_schedule_reload") as reload_entry:
            self.assertTrue(await async_remove_config_entry_device(self.hass, self.entry, input_device))
            reload_entry.assert_called_once_with(self.entry.entry_id)
        self.assertEqual(self.entry.data[CONF_MODULES], [])
        coordinator = TISCoordinator(self.hass, self.entry)
        self.addAsyncCleanup(coordinator.async_shutdown)
        self.gateway.reset_mock()
        await coordinator.async_config_entry_first_refresh()
        self.assertTrue(coordinator.last_update_success)
        self.gateway.connect.assert_not_awaited()
        self.gateway.read_inputs.assert_not_awaited()
        self.gateway.read_outputs.assert_not_awaited()

    async def test_gateway_change_requires_reapproval(self) -> None:
        await self.async_register_entry()
        options_flow = TISOptionsFlow()
        options_flow.hass = self.hass
        options_flow.handler = self.entry.entry_id
        options_flow.flow_id = "options-flow"
        self.assertEqual((await options_flow.async_step_init())["type"], FlowResultType.FORM)

        flow = self.config_flow(SOURCE_RECONFIGURE)
        entry_id = self.entry.entry_id
        modules = self.entry.data[CONF_MODULES]
        self.entry.runtime_data = self.coordinator
        self.entry._async_set_state(self.hass, ConfigEntryState.LOADED, None)
        candidate = create_autospec(TISGatewayClient, instance=True)
        candidate.__aenter__.return_value = candidate
        candidate.read_inputs.return_value = {INPUT: None}
        candidate.read_outputs.return_value = {RELAY: None}
        candidate.device_type_at.return_value = SimpleNamespace(model="wrong model")
        with (
            patch.object(self.hass.config_entries, "async_schedule_reload") as reload_entry,
            patch("custom_components.tis_smartbus.config_flow.TISGatewayClient", return_value=candidate),
        ):
            await flow.async_step_gateway_address({CONF_HOST: HOST})
            self.assertEqual(self.entry.options[CONF_WRITABLE_RELAYS], [RELAY_KEY])
            reload_entry.assert_not_called()
            candidate.__aenter__.assert_not_awaited()

            result = await flow.async_step_gateway_address({CONF_HOST: NEW_HOST})
            self.assertEqual(result["errors"], {"base": "cannot_verify_gateway"})
            self.assertEqual(self.entry.data[CONF_HOST], HOST)
            self.assertEqual(self.entry.options[CONF_WRITABLE_RELAYS], [RELAY_KEY])
            reload_entry.assert_not_called()

            candidate.read_outputs.return_value = {RELAY: [0]}
            result = await flow.async_step_gateway_address({CONF_HOST: NEW_HOST})
            self.assertEqual(result["errors"], {"base": "cannot_verify_gateway"})
            reload_entry.assert_not_called()

            candidate.device_type_at.return_value = SimpleNamespace(model=RELAY_MODEL)
            result = await flow.async_step_gateway_address({CONF_HOST: NEW_HOST})
            self.assertEqual(result["reason"], "gateway_address_updated")
            reload_entry.assert_called_once_with(entry_id)
            self.assertEqual(candidate.__aexit__.await_count, 3)

        self.assertEqual(self.entry.entry_id, entry_id)
        self.assertEqual(self.entry.data[CONF_HOST], NEW_HOST)
        self.assertEqual(self.entry.data[CONF_MODULES], modules)
        self.assertEqual(self.entry.options, {CONF_WRITABLE_RELAYS: [], "other_option": True})
        result = await options_flow.async_step_init({CONF_WRITABLE_RELAYS: [RELAY_KEY]})
        self.assertEqual(result["reason"], "gateway_changed")

        new_coordinator = TISCoordinator(self.hass, self.entry)
        self.addAsyncCleanup(new_coordinator.async_shutdown)
        self.assertTrue(new_coordinator.is_relay_module(new_coordinator.modules[1]))
        with self.assertRaises(ServiceValidationError):
            await new_coordinator.async_set_relay(RELAY, 1, True)
        self.gateway.write_output_and_read_levels.assert_not_awaited()

    async def test_gateway_change_with_no_modules_recovers_after_connection_error(self) -> None:
        await self.async_register_entry()
        self.hass.config_entries.async_update_entry(self.entry, data={CONF_HOST: HOST, CONF_MODULES: []})
        flow = self.config_flow(SOURCE_RECONFIGURE)
        form = await flow.async_step_gateway_address({CONF_HOST: "not-an-address"})
        self.assertEqual(form["errors"], {CONF_HOST: "invalid_host"})
        with (
            patch.object(self.hass.config_entries, "async_schedule_reload") as reload_entry,
            patch("custom_components.tis_smartbus.config_flow.TISGatewayClient", return_value=self.gateway),
        ):
            self.gateway.__aenter__.side_effect = OSError("no route to gateway")
            form = await flow.async_step_gateway_address({CONF_HOST: NEW_HOST})
            self.assertEqual(form["errors"], {"base": "cannot_verify_gateway"})
            self.assertEqual(self.entry.data[CONF_HOST], HOST)
            reload_entry.assert_not_called()

            self.gateway.__aenter__.side_effect = None
            self.gateway.discover.return_value = [DiscoveredDevice(*RELAY, lookup(0xFFFF), "")]
            result = await flow.async_step_gateway_address({CONF_HOST: NEW_HOST})
        self.assertEqual(result["reason"], "gateway_address_updated")
        self.assertEqual(self.entry.data[CONF_HOST], NEW_HOST)
        reload_entry.assert_called_once_with(self.entry.entry_id)

    async def test_concurrent_gateway_change_preserves_the_other_flow(self) -> None:
        await self.async_register_entry()
        flow = self.config_flow(SOURCE_RECONFIGURE)
        other_host = "192.0.2.3"

        def change_host(*args):
            self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_HOST: other_host})
            return {INPUT: ["closed"]}

        self.gateway.read_inputs.side_effect = change_host
        with (
            patch.object(self.hass.config_entries, "async_schedule_reload") as reload_entry,
            patch("custom_components.tis_smartbus.config_flow.TISGatewayClient", return_value=self.gateway),
        ):
            form = await flow.async_step_gateway_address({CONF_HOST: NEW_HOST})
        self.assertEqual(form["errors"], {"base": "gateway_changed"})
        self.assertEqual(self.entry.data[CONF_HOST], other_host)
        reload_entry.assert_not_called()

    async def test_reconfigure_adds_missing_channels_after_module_verification(self) -> None:
        await self.async_register_entry()
        flow = self.config_flow(SOURCE_RECONFIGURE)
        menu = await flow.async_step_reconfigure()
        self.assertEqual(set(menu["menu_options"]), {"select_modules", "add_by_address", "gateway_address"})
        form = await flow.async_step_add_by_address({CONF_MODULE_ADDRESSES: "1.255"})
        self.assertEqual(form["errors"], {CONF_MODULE_ADDRESSES: "invalid_addresses"})

        user_input = {CONF_MODULE_ADDRESSES: "1.3"}
        form = await flow.async_step_add_by_address(user_input)
        self.assertEqual(form["errors"], {"base": "cannot_connect"})

        self.entry.runtime_data = self.coordinator
        self.entry._async_set_state(self.hass, ConfigEntryState.LOADED, None)
        self.gateway.read_inputs.return_value = {RELAY: None}
        self.gateway.read_outputs.return_value = {}
        form = await flow.async_step_add_by_address(user_input)
        self.assertEqual(form["errors"], {"base": "no_new_modules"})

        self.gateway.discover.return_value = []
        self.gateway.read_inputs.return_value = {RELAY: ["closed"]}
        self.gateway.device_type_at.return_value = SimpleNamespace(model="wrong model")
        form = await flow.async_step_add_by_address(user_input)
        self.assertEqual(form["errors"], {"base": "module_changed"})
        self.assertEqual(form["description_placeholders"]["address"], "1.3")

        self.gateway.device_type_at.return_value = SimpleNamespace(model=RELAY_MODEL)
        with patch.object(self.hass.config_entries, "async_schedule_reload") as reload_entry:
            result = await flow.async_step_add_by_address(user_input)
        self.assertEqual(result["reason"], "modules_added")
        reload_entry.assert_called_once_with(self.entry.entry_id)
        self.assertEqual(self.entry.data[CONF_MODULES][1]["input_count"], 1)
        self.assertEqual(self.entry.data[CONF_MODULES][1]["output_count"], 1)
        form = await flow.async_step_add_by_address(user_input)
        self.assertEqual(form["errors"], {"base": "no_new_modules"})
        result = await flow.async_step_select_modules()
        await self.finish_scan(flow, result)
        self.assertIn(
            {"value": "1.3", "label": f"{RELAY_MODEL} (1.3) — Input and output, already added"},
            flow._module_choices({module.address: module for module in self.coordinator.modules}),
        )

    async def test_adding_modules_aborts_if_gateway_changes_during_probes(self) -> None:
        await self.async_register_entry()
        self.entry.runtime_data = self.coordinator
        self.entry._async_set_state(self.hass, ConfigEntryState.LOADED, None)
        modules = self.entry.data[CONF_MODULES]

        def change_host(addresses, _timeout):
            self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_HOST: NEW_HOST})
            return dict.fromkeys(addresses, ["closed"])

        self.gateway.read_inputs.side_effect = change_host
        self.gateway.read_outputs.return_value = {}
        self.gateway.discover.return_value = []
        for addresses, error in (("1.8", "gateway_changed"), ("1.8 1.9", "cannot_connect")):
            with self.subTest(addresses=addresses):
                self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_HOST: HOST})
                flow = self.config_flow(SOURCE_RECONFIGURE)
                form = await flow.async_step_add_by_address({CONF_MODULE_ADDRESSES: addresses})
                self.assertEqual(form["errors"], {"base": error})
                self.assertEqual(self.entry.data[CONF_MODULES], modules)

    async def test_relay_commands_preserve_poll_schedule(self) -> None:
        await self.coordinator.async_config_entry_first_refresh()
        listener = Mock()
        self.addCleanup(self.coordinator.async_add_listener(listener))
        scheduled_poll = self.coordinator._unsub_refresh
        self.assertIsNotNone(scheduled_poll)
        self.gateway.read_outputs.side_effect = [{RELAY: [0]}, {RELAY: [100]}]
        self.gateway.write_output_and_read_levels.side_effect = [[100], [0]]

        for on, level in ((True, 100), (False, 0)):
            await self.coordinator.async_set_relay(RELAY, 1, on)
            self.assertIs(self.coordinator._unsub_refresh, scheduled_poll)
            self.assertEqual(self.coordinator.data.outputs[RELAY].values, (level,))
        self.assertEqual(listener.call_count, 2)
        self.assertEqual(self.gateway.write_output_and_read_levels.await_count, 2)

    async def test_scheduled_poll_reuses_recent_write_readback_for_one_module(self) -> None:
        await self.async_register_entry()
        other = (1, 4)
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={
                **self.entry.data,
                CONF_MODULES: [
                    *self.entry.data[CONF_MODULES],
                    {"subnet": 1, "device": 4, "input_count": 0, "output_count": 1, "model": RELAY_MODEL},
                ],
            },
        )
        levels = {RELAY: [0], other: [0]}
        self.gateway.read_outputs.side_effect = lambda addresses, _, **kwargs: {
            address: levels[address] for address in addresses
        }
        with patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock:
            await self.coordinator.async_config_entry_first_refresh()
            clock.return_value = 104.5
            self.gateway.write_output_and_read_levels.return_value = [100]
            await self.coordinator.async_set_relay(RELAY, 1, True)
            levels[RELAY] = [100]

            self.gateway.reset_mock()
            clock.return_value = 105
            await self.coordinator._handle_refresh_interval()
            self.gateway.read_inputs.assert_awaited_once_with([INPUT], 5.0, should_defer=ANY, on_reply=ANY)
            self.gateway.read_outputs.assert_awaited_once_with([other], 5.0, should_defer=ANY, on_reply=ANY)
            self.assertEqual(self.coordinator.data.outputs[RELAY].values, (100,))
            self.assertEqual(self.coordinator.data.outputs[RELAY].observed_since, 104.5)
            self.assertEqual(self.coordinator.data.outputs[other].observed_since, 105)
            self.assertEqual(self.coordinator._output_retries, {})

            self.gateway.reset_mock()
            clock.return_value = 110
            await self.coordinator._handle_refresh_interval()
            self.gateway.read_outputs.assert_awaited_once_with([RELAY, other], 5.0, should_defer=ANY, on_reply=ANY)

            clock.return_value = 114.5
            self.gateway.write_outputs_and_read_levels.return_value = {RELAY: [0]}
            await self.coordinator.async_set_relays({(RELAY, 1): False})
            levels[RELAY] = [0]
            self.gateway.reset_mock()
            clock.return_value = 115
            await self.coordinator._handle_refresh_interval()
            self.gateway.read_outputs.assert_awaited_once_with([other], 5.0, should_defer=ANY, on_reply=ANY)

            self.gateway.reset_mock()
            await self.coordinator.async_request_refresh()
            self.gateway.read_outputs.assert_awaited_once_with([RELAY, other], 5.0, should_defer=ANY, on_reply=ANY)

    async def test_scheduled_poll_reads_module_after_incomplete_write_readback(self) -> None:
        await self.async_register_entry()
        input_module, relay_module = self.entry.data[CONF_MODULES]
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_MODULES: [input_module, {**relay_module, "output_count": 2}]},
        )
        self.gateway.read_outputs.return_value = {RELAY: [0, 0]}
        self.gateway.write_output_and_read_levels.return_value = [100]
        with patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock:
            await self.coordinator.async_config_entry_first_refresh()
            clock.return_value = 104.5
            await self.coordinator.async_set_relay(RELAY, 1, True)
            self.gateway.read_outputs.reset_mock()
            clock.return_value = 105
            await self.coordinator._handle_refresh_interval()
            self.gateway.read_outputs.assert_awaited_once_with([RELAY], 5.0, should_defer=ANY, on_reply=ANY)

    async def test_relay_command_defers_poll_retries_without_counting_a_miss(self) -> None:
        await self.coordinator.async_config_entry_first_refresh()
        client = TISGatewayClient(HOST)
        self.coordinator._gateway = client
        input_requested = Event()
        sent = []
        output = 0

        def send(_socket, opcode, address, console, _source_ip, content=b""):
            nonlocal output
            sent.append((opcode, address))
            if opcode == READ_INPUT_STATUS:
                input_requested.set()
            elif opcode == OpCode.SINGLE_CHANNEL:
                output = content[1]
            else:
                self.assertEqual(opcode, READ_OUTPUT_STATUS)
                client._pending[OUTPUT_STATUS_REPLY, address](SimpleNamespace(
                    tgt_subnet=console[0], tgt_device=console[1], device_type=0, content=bytes((1, output)),
                ))

        with (
            patch.object(client, "connect"),
            patch.object(client, "_active_socket"),
            patch.object(client, "_send", side_effect=send),
            patch.object(client, "device_type_at", return_value=self.gateway.device_type_at.return_value),
        ):
            async with timeout(1):
                refresh = create_task(self.coordinator.async_refresh())
                await input_requested.wait()
                await self.coordinator.async_set_relays({(RELAY, 1): True})
                await refresh

        self.assertEqual(sent, [
            (READ_INPUT_STATUS, INPUT),
            (READ_OUTPUT_STATUS, RELAY),
            (OpCode.SINGLE_CHANNEL, RELAY),
            (READ_OUTPUT_STATUS, RELAY),
        ])
        self.assertEqual(self.coordinator.data.inputs[INPUT].values, ("closed",))
        self.assertEqual(self.coordinator.data.outputs[RELAY].values, (100,))
        self.assertEqual(self.coordinator._input_retries, {})

    async def test_poll_publishes_early_and_notifies_only_changed_channels(self) -> None:
        self.gateway.read_outputs.return_value = {RELAY: [0, 0]}
        client = TISGatewayClient(HOST)
        output_reply = Event()
        input_console = None
        channels = (
            TISInput(self.coordinator, self.coordinator.modules[0], 1),
            TISOutputLevel(self.coordinator, self.coordinator.modules[1], 1),
            TISOutputLevel(self.coordinator, self.coordinator.modules[1], 2),
        )

        def send(_socket, opcode, address, console, _source_ip, content=b""):
            nonlocal input_console
            if opcode == READ_INPUT_STATUS:
                input_console = console
            else:
                self.assertEqual(opcode, READ_OUTPUT_STATUS)
                client._pending[OUTPUT_STATUS_REPLY, address](SimpleNamespace(
                    tgt_subnet=console[0], tgt_device=console[1], device_type=0, content=bytes((2, 100, 0)),
                ))
                output_reply.set()

        with (
            patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock,
            patch("custom_components.tis_smartbus.entity.monotonic", side_effect=clock),
            patch.object(client, "connect"),
            patch.object(client, "_active_socket"),
            patch.object(client, "_send", side_effect=send),
            patch.object(client, "device_type_at", return_value=self.gateway.device_type_at.return_value),
        ):
            await self.coordinator.async_config_entry_first_refresh()
            self.coordinator._gateway = client
            notices = []
            for index, channel in enumerate(channels):
                channel.hass = self.hass
                channel.entity_id = f"sensor.test_{index}"
                notices.append(self.enterContext(patch.object(channel, "async_write_ha_state")))
                await channel.async_added_to_hass()
            input_notice, changed_notice, unchanged_notice = notices

            clock.return_value = 105
            async with timeout(1):
                refresh = create_task(self.coordinator.async_refresh())
                await output_reply.wait()
                self.assertFalse(refresh.done())
                self.assertEqual(self.coordinator.data.outputs[RELAY].values, (100, 0))
                changed_notice.assert_called_once()
                unchanged_notice.assert_not_called()
                input_notice.assert_not_called()

                self.assertIsNotNone(input_console)
                client._pending[INPUT_STATUS_REPLY, INPUT](SimpleNamespace(
                    tgt_subnet=input_console[0], tgt_device=input_console[1], device_type=0x0076,
                    content=bytes((0xF8, 4, 0, 0, 0, 0, 0, 0, 0, 0)),
                ))
                await refresh

            changed_notice.assert_called_once()
            unchanged_notice.assert_not_called()
            input_notice.assert_not_called()
            self.assertEqual(self.coordinator.data.inputs[INPUT].observed_since, 105)

            clock.return_value = 105 + STALE_AFTER
            self.coordinator.async_update_listeners()
            self.assertFalse(channels[1].available)
            self.assertEqual(changed_notice.call_count, 2)
            unchanged_notice.assert_called_once()
            input_notice.assert_called_once()

    async def test_native_switch_actions_batch_selected_relays_on_one_module(self) -> None:
        await self.async_register_entry()
        address = (1, 45)
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={
                **self.entry.data,
                CONF_MODULES: [
                    {"subnet": 1, "device": 45, "input_count": 0, "output_count": 12, "model": RELAY_MODEL},
                ],
            },
            options={CONF_WRITABLE_RELAYS: [f"1.45:{channel}" for channel in range(1, 13)]},
        )
        self.gateway.read_inputs.return_value = {}
        self.gateway.read_outputs.return_value = {address: [100] * 12}
        await self.coordinator.async_config_entry_first_refresh()
        self.entry.runtime_data = self.coordinator

        await async_setup_ha_switch(self.hass, {})
        add_switches = Mock()
        await async_setup_switches(self.hass, self.entry, add_switches)
        switches = add_switches.call_args.args[0]
        component = self.hass.data[SWITCH_COMPONENT]
        for channel, switch in enumerate(switches, 1):
            switch.hass = self.hass
            switch.entity_id = f"switch.relay_45_{channel}"
            component._entities[switch.entity_id] = switch

        target = {"entity_id": [switch.entity_id for switch in switches[:11]]}
        for action, level in (("turn_off", 0), ("turn_on", 100)):
            with self.subTest(action=action):
                self.gateway.reset_mock()
                final_levels = [level] * 11 + [100]
                self.gateway.write_outputs_and_read_levels.return_value = {address: final_levels}
                await self.hass.services.async_call("switch", action, target=target, blocking=True)

                self.gateway.read_outputs.assert_awaited_once_with([address], 5.0)
                self.gateway.write_outputs_and_read_levels.assert_awaited_once_with(
                    {address: dict.fromkeys(range(1, 12), level)}, 5.0, before_send=ANY,
                    expected={address: dict.fromkeys(range(1, 12), level)},
                )
                self.gateway.write_output_and_read_levels.assert_not_awaited()
                self.assertEqual(self.coordinator.data.outputs[address].values, tuple(final_levels))
                self.assertTrue(switches[-1].is_on)
                self.gateway.read_outputs.return_value = {address: final_levels}

    async def test_batch_relay_action_reads_each_module_once_per_phase(self) -> None:
        await self.async_register_entry()
        self.entry.runtime_data = self.coordinator
        self.entry._async_set_state(self.hass, ConfigEntryState.LOADED, None)
        await async_setup(self.hass, {})
        registry = entity_registry.async_get(self.hass)
        client = TISGatewayClient(HOST)
        self.coordinator._gateway = client
        for targets in (
            {((1, 45), 8): True, ((1, 45), 9): False, ((1, 45), 10): True, ((1, 46), 3): False, ((1, 46), 4): True},
            {((45, 8), 1): True, ((45, 9), 1): False, ((45, 10), 1): True, ((46, 3), 1): False, ((46, 4), 1): True},
        ):
            with self.subTest(targets=targets):
                addresses = list(dict.fromkeys(address for address, _ in targets))
                module_data = [
                    {"subnet": subnet, "device": device, "input_count": 0, "output_count": 12, "model": RELAY_MODEL}
                    for subnet, device in addresses
                ]
                self.hass.config_entries.async_update_entry(
                    self.entry,
                    data={**self.entry.data, CONF_MODULES: module_data},
                    options={CONF_WRITABLE_RELAYS: [f"{s}.{d}:{channel}" for ((s, d), channel) in targets]},
                )
                modules = {module.address: module for module in self.coordinator.modules}
                data = {"turn_on": [], "turn_off": []}
                levels = {address: [0] * 12 for address in addresses}
                traffic = []
                for (address, channel), on in targets.items():
                    levels[address][channel - 1] = 0 if on else 100
                    entity = registry.async_get_or_create(
                        "switch", DOMAIN, modules[address].channel_unique_id(self.entry.entry_id, "relay", channel),
                        config_entry=self.entry,
                    )
                    data["turn_on" if on else "turn_off"].append(entity.entity_id)

                def read_outputs(read_addresses, _timeout):
                    traffic.append("read")
                    return {address: levels[address].copy() for address in read_addresses}

                def send(_socket, opcode, address, _console, _source_ip, content):
                    self.assertEqual(opcode, OpCode.SINGLE_CHANNEL)
                    channel, level = content[:2]
                    traffic.append((address, channel))
                    levels[address][channel - 1] = level

                with (
                    patch.object(client, "connect"),
                    patch.object(client, "_active_socket"),
                    patch.object(client, "_send", side_effect=send) as writes,
                    patch.object(client, "read_outputs", side_effect=read_outputs) as reads,
                    patch.object(client, "device_type_at", return_value=self.gateway.device_type_at.return_value),
                ):
                    await self.hass.services.async_call(DOMAIN, SERVICE_SET_RELAYS, data, blocking=True)
                    self.assertEqual(reads.await_count, 2)
                    for read in reads.await_args_list:
                        self.assertCountEqual(read.args[0], addresses)
                        self.assertEqual(read.args[1], 5.0)
                    self.assertEqual((traffic[0], traffic[-1]), ("read", "read"))
                    self.assertCountEqual(traffic[1:-1], targets)
                    for (address, channel), on in targets.items():
                        self.assertEqual(self.coordinator.data.outputs[address].values[channel - 1], 100 if on else 0)

                    reads.reset_mock()
                    writes.reset_mock()
                    await self.hass.services.async_call(DOMAIN, SERVICE_SET_RELAYS, data, blocking=True)
                    reads.assert_awaited_once()
                    writes.assert_not_awaited()

    async def test_batch_requires_approved_relays_and_confirmed_states(self) -> None:
        with self.assertRaises(ServiceValidationError):
            await self.coordinator.async_set_relays({(RELAY, 2): True})
        self.gateway.read_outputs.assert_not_awaited()
        self.gateway.write_outputs_and_read_levels.assert_not_awaited()

        self.gateway.read_outputs.return_value = {RELAY: None}
        with self.assertRaises(HomeAssistantError) as error:
            await self.coordinator.async_set_relays({(RELAY, 1): True})
        self.assertEqual(error.exception.translation_key, "relay_status_missing")
        self.gateway.write_outputs_and_read_levels.assert_not_awaited()

        self.gateway.read_outputs.return_value = {RELAY: [0]}
        self.gateway.write_outputs_and_read_levels.return_value = {RELAY: [0]}
        with self.assertRaises(HomeAssistantError) as error:
            await self.coordinator.async_set_relays({(RELAY, 1): True})
        self.assertEqual(error.exception.translation_key, "relay_batch_unconfirmed")
        self.assertEqual(self.coordinator.data.outputs[RELAY].values, (0,))

    async def test_batch_stops_sending_when_approval_changes(self) -> None:
        await self.async_register_entry()
        modules = [self.entry.data[CONF_MODULES][0], {**self.entry.data[CONF_MODULES][1], "output_count": 2}]
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_MODULES: modules},
            options={**self.entry.options, CONF_WRITABLE_RELAYS: [RELAY_KEY, "1.3:2"]},
        )
        await self.coordinator.async_config_entry_first_refresh()
        client = TISGatewayClient(HOST)
        self.coordinator._gateway = client

        def revoke_approval(*args):
            self.hass.config_entries.async_update_entry(
                self.entry, options={**self.entry.options, CONF_WRITABLE_RELAYS: []},
            )

        with (
            patch.object(client, "connect"),
            patch.object(client, "_active_socket"),
            patch.object(client, "_send", side_effect=revoke_approval) as writes,
            patch.object(client, "read_outputs", return_value={RELAY: [0, 0]}),
            patch.object(client, "device_type_at", return_value=self.gateway.device_type_at.return_value),
            self.assertRaises(HomeAssistantError) as error,
        ):
            await self.coordinator.async_set_relays({(RELAY, 1): True, (RELAY, 2): True})

        self.assertEqual(error.exception.translation_key, "relay_batch_approval_changed")
        writes.assert_awaited_once()
        self.assertNotIn(RELAY, self.coordinator.data.outputs)

    async def test_relay_action_targets_the_same_sensor_after_permission_changes(self) -> None:
        await self.async_register_entry()
        await self.coordinator.async_config_entry_first_refresh()
        relay = TISOutputLevel(self.coordinator, self.coordinator.modules[1], 1)
        relay.hass = self.hass
        relay.entity_id = "sensor.relay_1"
        relay_unique_id = relay.unique_id
        self.assertEqual(relay.device_class, SensorDeviceClass.ENUM)
        self.assertIsNone(relay.native_unit_of_measurement)
        self.assertEqual(relay.native_value, "off")
        self.assertEqual(relay.extra_state_attributes, {"writable": True})

        dimmer_module = replace(self.coordinator.modules[1], model="DIM-6CH-2A")
        dimmer = TISOutputLevel(self.coordinator, dimmer_module, 1)
        self.assertEqual(dimmer.native_unit_of_measurement, PERCENTAGE)
        self.assertEqual(dimmer.native_value, 0)

        self.gateway.write_output_and_read_levels.return_value = [100]
        with patch("homeassistant.helpers.service._get_platform_entities", return_value={relay.entity_id: relay}):
            await async_setup(self.hass, {})
        target = {"entity_id": relay.entity_id}
        await self.hass.services.async_call(
            DOMAIN, SERVICE_SET_RELAY, {"state": "on"}, target=target, blocking=True,
        )
        self.assertEqual(relay.native_value, "on")

        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, CONF_WRITABLE_RELAYS: []})
        with self.assertRaises(ServiceValidationError):
            await self.hass.services.async_call(
                DOMAIN, SERVICE_SET_RELAY, {"state": "off"}, target=target, blocking=True,
            )
        self.gateway.write_output_and_read_levels.assert_awaited_once_with(RELAY, 1, 100, 5.0, before_send=ANY)
        self.assertEqual(relay.native_value, "on")
        self.assertEqual(relay.unique_id, relay_unique_id)
        self.assertEqual(relay.extra_state_attributes, {"writable": False})

    async def test_relay_actions_require_permission_on_the_switch(self) -> None:
        await self.async_register_entry()
        await self.coordinator.async_config_entry_first_refresh()
        relay = TISOutputLevel(self.coordinator, self.coordinator.modules[1], 1)
        relay.hass = self.hass
        relay.entity_id = "sensor.relay_1"
        registry = entity_registry.async_get(self.hass)
        switch = registry.async_get_or_create("switch", DOMAIN, relay.relay_unique_id, config_entry=self.entry)

        with patch("homeassistant.helpers.service._get_platform_entities", return_value={relay.entity_id: relay}):
            await async_setup(self.hass, {})
        permitted = {relay.entity_id}
        user = SimpleNamespace(is_admin=False, permissions=SimpleNamespace(
            check_entity=lambda entity_id, permission: permission == POLICY_CONTROL and entity_id in permitted,
        ))
        context = Context(user_id="relay-user")
        target = {"entity_id": relay.entity_id}
        auth = SimpleNamespace(async_get_user=AsyncMock(return_value=user))
        with patch.object(self.hass, "auth", auth, create=True):
            with self.assertRaises(Unauthorized):
                await self.hass.services.async_call(
                    DOMAIN, SERVICE_SET_RELAY, {"state": "on"}, target=target, context=context, blocking=True,
                )
            with self.assertRaises(Unauthorized):
                await self.hass.services.async_call(
                    DOMAIN, SERVICE_SET_RELAYS, {"turn_on": [switch.entity_id]}, context=context, blocking=True,
                )
            self.gateway.write_output_and_read_levels.assert_not_awaited()

            permitted.add(switch.entity_id)
            self.gateway.write_output_and_read_levels.return_value = [100]
            await self.hass.services.async_call(
                DOMAIN, SERVICE_SET_RELAY, {"state": "on"}, target=target, context=context, blocking=True,
            )
        self.gateway.write_output_and_read_levels.assert_awaited_once()

    async def test_disabled_module_keeps_approved_switch_on_reload(self) -> None:
        await self.async_register_entry()
        self.entry.runtime_data = self.coordinator
        module = self.coordinator.modules[1]
        devices = device_registry.async_get(self.hass)
        device = devices.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={module.device_identifier(self.entry.entry_id)},
        )
        registry = entity_registry.async_get(self.hass)
        switch_entry = registry.async_get_or_create(
            "switch", DOMAIN, module.channel_unique_id(self.entry.entry_id, "relay", 1),
            config_entry=self.entry, device_id=device.id,
        )
        registry.async_update_entity(switch_entry.entity_id, name="Kitchen lights")

        devices.async_update_device(device.id, disabled_by=device_registry.DeviceEntryDisabler.USER)
        add_switches = Mock()
        await async_setup_switches(self.hass, self.entry, add_switches)

        self.assertEqual(registry.async_get(switch_entry.entity_id).name, "Kitchen lights")
        (switch,) = add_switches.call_args.args[0]
        self.assertEqual(switch.unique_id, switch_entry.unique_id)
        with self.assertRaises(ServiceValidationError):
            await switch.async_turn_on()
        self.gateway.read_outputs.assert_not_awaited()
        self.gateway.write_output_and_read_levels.assert_not_awaited()

    async def test_native_switch_tracks_confirmed_state_and_is_removed_on_revoke(self) -> None:
        await self.async_register_entry()
        self.entry.runtime_data = self.coordinator
        await self.coordinator.async_config_entry_first_refresh()
        module = self.coordinator.modules[1]
        sensor = TISOutputLevel(self.coordinator, module, 1)
        registry = entity_registry.async_get(self.hass)
        sensor_entry = registry.async_get_or_create("sensor", DOMAIN, sensor.unique_id, config_entry=self.entry)
        registry.async_update_entity(sensor_entry.entity_id, name="Kitchen lights")

        add_switches = Mock()
        await async_setup_switches(self.hass, self.entry, add_switches)
        (switch,) = add_switches.call_args.args[0]
        switch_entry = registry.async_get_or_create("switch", DOMAIN, switch.unique_id, config_entry=self.entry)
        self.assertEqual(switch.translation_key, "named_relay")
        self.assertEqual(switch.translation_placeholders, {"name": "Kitchen lights", "channel": "1"})
        self.assertEqual(switch.device_info, sensor.device_info)
        self.assertTrue(switch.available)
        self.assertFalse(switch.is_on)

        self.gateway.write_output_and_read_levels.return_value = [100]
        await switch.async_toggle()
        self.assertTrue(switch.is_on)
        self.assertEqual(sensor.native_value, "on")
        self.gateway.write_output_and_read_levels.assert_awaited_once_with(RELAY, 1, 100, 5.0, before_send=ANY)

        self.gateway.read_outputs.return_value = {RELAY: [100]}
        self.gateway.write_output_and_read_levels.return_value = [0]
        await switch.async_toggle()
        self.assertFalse(switch.is_on)
        self.assertEqual(sensor.native_value, "off")
        self.gateway.write_output_and_read_levels.assert_awaited_with(RELAY, 1, 0, 5.0, before_send=ANY)
        self.assertEqual(self.gateway.write_output_and_read_levels.await_count, 2)

        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, CONF_WRITABLE_RELAYS: []})
        self.assertFalse(switch.available)
        with self.assertRaises(ServiceValidationError):
            await switch.async_turn_on()
        self.assertEqual(self.gateway.write_output_and_read_levels.await_count, 2)

        add_switches.reset_mock()
        await async_setup_switches(self.hass, self.entry, add_switches)
        add_switches.assert_called_once_with([])
        self.assertIsNone(registry.async_get(switch_entry.entity_id))
        self.assertEqual(registry.async_get(sensor_entry.entity_id).name, "Kitchen lights")
        self.assertEqual(sensor.native_value, "off")

        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_WRITABLE_RELAYS: [RELAY_KEY]},
        )
        await async_setup_switches(self.hass, self.entry, add_switches)
        (restored_switch,) = add_switches.call_args.args[0]
        restored_entry = registry.async_get_or_create(
            "switch", DOMAIN, restored_switch.unique_id, config_entry=self.entry,
        )
        self.assertEqual(restored_entry.entity_id, switch_entry.entity_id)

    async def test_migration_preserves_entity_ids_and_transfers_legacy_relay_name(self) -> None:
        await self.async_register_entry()
        registry = entity_registry.async_get(self.hass)
        module_id = f"{self.entry.entry_id}:1.3"
        sensor = registry.async_get_or_create("sensor", DOMAIN, f"{module_id}:output:1", config_entry=self.entry)
        switch = registry.async_get_or_create("switch", DOMAIN, f"{module_id}:relay:1", config_entry=self.entry)
        registry.async_update_entity(switch.entity_id, name="Kitchen lights")

        self.assertTrue(await async_migrate_entry(self.hass, self.entry))
        self.assertEqual(self.entry.minor_version, 3)
        self.assertEqual(self.entry.title, "TIS SmartBus Gateway")
        self.assertEqual(registry.async_get(switch.entity_id).name, "Kitchen lights")
        self.assertEqual(registry.async_get(sensor.entity_id).name, "Kitchen lights")
        self.assertEqual(self.entry.options[CONF_WRITABLE_RELAYS], [RELAY_KEY])

    async def test_gateway_rename_preserves_custom_entry_and_device_names(self) -> None:
        await self.async_register_entry()
        self.hass.config_entries.async_update_entry(self.entry, minor_version=2, title="Main gateway")
        registry = device_registry.async_get(self.hass)
        gateway = registry.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={(DOMAIN, self.entry.entry_id)},
            name="TIS Gateway",
        )
        registry.async_update_device(gateway.id, name_by_user="Utility gateway")

        self.assertTrue(await async_migrate_entry(self.hass, self.entry))
        self.coordinator.register_gateway()

        self.assertEqual(self.entry.minor_version, 3)
        self.assertEqual(self.entry.title, "Main gateway")
        self.assertEqual(self.coordinator.gateway_device_id, gateway.id)
        updated_gateway = registry.async_get(gateway.id)
        self.assertEqual(updated_gateway.name, "TIS SmartBus Gateway")
        self.assertEqual(updated_gateway.name_by_user, "Utility gateway")

    def test_module_device_name_uses_remark_then_model_then_address(self) -> None:
        module = self.coordinator.modules[1]
        relay = TISOutputLevel(self.coordinator, module, 1)
        self.assertEqual(relay.device_info.name, f"{RELAY_MODEL} (1.3)")

        named_relay = TISOutputLevel(self.coordinator, replace(module, name="Utility panel"), 1)
        self.assertEqual(named_relay.device_info.name, "Utility panel")

        unknown_model = lookup(0xFFFF).model
        unknown_module = TISOutputLevel(self.coordinator, replace(module, model=unknown_model), 1)
        self.assertEqual(unknown_module.device_info.name, "TIS Module 1.3")

    async def test_options_reject_unverified_relay_channels_and_recover(self) -> None:
        await self.async_register_entry()
        flow = TISConfigFlow.async_get_options_flow(self.entry)
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "options-flow"

        form = await flow.async_step_init({CONF_WRITABLE_RELAYS: ["1.3:2"]})
        self.assertEqual(form["errors"], {CONF_WRITABLE_RELAYS: "invalid_relay_channels"})
        result = await flow.async_step_init({CONF_WRITABLE_RELAYS: [RELAY_KEY, RELAY_KEY]})
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(result["data"][CONF_WRITABLE_RELAYS], [RELAY_KEY])

    async def test_options_abort_if_gateway_changes_during_verification(self) -> None:
        await self.async_register_entry()
        self.entry.runtime_data = self.coordinator
        self.entry._async_set_state(self.hass, ConfigEntryState.LOADED, None)
        flow = TISConfigFlow.async_get_options_flow(self.entry)
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "options-flow"

        def change_host():
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_HOST: NEW_HOST},
                options={**self.entry.options, CONF_WRITABLE_RELAYS: []},
            )

        with patch.object(self.coordinator, "async_verify_unpolled_relays", side_effect=change_host):
            result = await flow.async_step_init()
        self.assertEqual(result["reason"], "gateway_changed")
        self.assertEqual(self.entry.options[CONF_WRITABLE_RELAYS], [])

    async def test_timing_options_are_available_without_writable_relays(self) -> None:
        entries = self.hass.config_entries
        with patch.object(entries, "async_setup", return_value=True):
            await entries.async_add(self.entry)
        entries.async_update_entry(self.entry, options={"other_option": True})

        with (
            patch.object(entries.options, "async_create_flow", return_value=TISOptionsFlow()),
            patch.object(entries, "async_schedule_reload") as reload_entry,
        ):
            form = await entries.options.async_init(self.entry.entry_id)
            self.assertEqual(form["data_schema"]({}), {
                CONF_POLL_INTERVAL: 5.0, CONF_READ_TIMEOUT: 5.0, CONF_STALE_AFTER: 60.0,
                CONF_PRE_WRITE_CACHE_MAX_AGE: 0.0,
            })
            self.assertNotIn(CONF_WRITABLE_RELAYS, form["data_schema"].schema)

            invalid = await entries.options.async_configure(form["flow_id"], {CONF_READ_TIMEOUT: float("inf")})
            self.assertEqual(invalid["errors"], {CONF_READ_TIMEOUT: "invalid_timing"})
            invalid = await entries.options.async_configure(form["flow_id"], {
                "advanced_timing": {CONF_READ_RETRY_INTERVAL_MS: float("inf")},
            })
            self.assertEqual(invalid["errors"], {"base": "invalid_advanced_timing"})
            reload_entry.assert_not_called()

            result = await entries.options.async_configure(form["flow_id"], {
                CONF_READ_TIMEOUT: 7.5, CONF_STALE_AFTER: 90.0,
            })

        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(self.entry.options, {
            "other_option": True, CONF_READ_TIMEOUT: 7.5, CONF_STALE_AFTER: 90.0,
            CONF_POLL_INTERVAL: 5.0, CONF_PRE_WRITE_CACHE_MAX_AGE: 0.0,
            CONF_READ_RETRY_INTERVAL_MS: 75.0, CONF_RELAY_ACK_WINDOW_MS: 100.0,
        })
        reload_entry.assert_called_once_with(self.entry.entry_id)

    async def test_writable_relay_labels_use_current_sensor_names_and_physical_channels(self) -> None:
        await self.async_register_entry()
        flow = TISOptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "options-flow"

        form = await flow.async_step_init()
        selector = next(
            selector for key, selector in form["data_schema"].schema.items()
            if key.schema == CONF_WRITABLE_RELAYS
        )
        self.assertEqual(
            selector.config["options"], [{"value": RELAY_KEY, "label": f"{RELAY_MODEL} (1.3) · Relay 1"}],
        )

        relay = TISOutputLevel(self.coordinator, self.coordinator.modules[1], 1)
        registry = entity_registry.async_get(self.hass)
        sensor = registry.async_get_or_create(
            "sensor", DOMAIN, relay.unique_id, config_entry=self.entry, original_name="Relay 1",
        )
        registry.async_update_entity(sensor.entity_id, name="Kitchen lights", new_entity_id="sensor.kitchen_lights")
        form = await flow.async_step_init()
        selector = next(
            selector for key, selector in form["data_schema"].schema.items()
            if key.schema == CONF_WRITABLE_RELAYS
        )
        self.assertEqual(
            selector.config["options"], [{"value": RELAY_KEY, "label": "Kitchen lights · 1.3, channel 1"}],
        )

    async def test_advanced_timing_form_serializes_section_defaults(self) -> None:
        await self.async_register_entry()
        flow = TISOptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "options-flow"
        for saved, expected in (
            ({}, {CONF_READ_RETRY_INTERVAL_MS: 75, CONF_RELAY_ACK_WINDOW_MS: 100}),
            (
                {CONF_READ_RETRY_INTERVAL_MS: 150, CONF_RELAY_ACK_WINDOW_MS: 0},
                {CONF_READ_RETRY_INTERVAL_MS: 150, CONF_RELAY_ACK_WINDOW_MS: 0},
            ),
        ):
            with self.subTest(saved=saved):
                self.hass.config_entries.async_update_entry(self.entry, options=saved)
                form = await flow.async_step_init()
                fields = probatio.to_field_list(form["data_schema"], custom_serializer=config_validation.custom_serializer)
                advanced = next(field for field in fields if field["name"] == "advanced_timing")
                self.assertNotIn("default", advanced)
                self.assertEqual({field["name"]: field["default"] for field in advanced["schema"]}, expected)

    async def test_saved_timings_apply_to_polling_and_relay_status(self) -> None:
        await self.async_register_entry()
        entries = self.hass.config_entries
        with (
            patch.object(entries.options, "async_create_flow", return_value=TISOptionsFlow()),
            patch.object(entries, "async_schedule_reload"),
        ):
            form = await entries.options.async_init(self.entry.entry_id)
            await entries.options.async_configure(form["flow_id"], {
                CONF_READ_TIMEOUT: 7.5, CONF_STALE_AFTER: 90.0,
                CONF_POLL_INTERVAL: 3.0, CONF_PRE_WRITE_CACHE_MAX_AGE: 2.0,
                "advanced_timing": {CONF_READ_RETRY_INTERVAL_MS: 150, CONF_RELAY_ACK_WINDOW_MS: 0},
            })
        self.assertEqual(self.entry.options[CONF_WRITABLE_RELAYS], [RELAY_KEY])
        with patch("custom_components.tis_smartbus.coordinator.TISGatewayClient", return_value=self.gateway) as gateway:
            coordinator = TISCoordinator(self.hass, self.entry)
        gateway.assert_called_once_with(HOST, retry_interval=0.15, ack_window=0)
        self.assertEqual(coordinator.update_interval.total_seconds(), 3.0)
        self.addAsyncCleanup(coordinator.async_shutdown)
        channel = TISInput(coordinator, coordinator.modules[0], 1)
        with (
            patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock,
            patch("custom_components.tis_smartbus.entity.monotonic", side_effect=clock),
        ):
            await coordinator.async_config_entry_first_refresh()
            self.gateway.read_inputs.assert_awaited_once_with([INPUT], 7.5, should_defer=ANY, on_reply=ANY)
            self.gateway.read_outputs.assert_awaited_once_with([RELAY], 7.5, should_defer=ANY, on_reply=ANY)
            self.gateway.read_outputs.reset_mock()
            self.gateway.write_output_and_read_levels.return_value = [100]

            clock.return_value = 110
            await coordinator.async_set_relay(RELAY, 1, True)
            self.gateway.read_outputs.assert_awaited_once_with([RELAY], 7.5)
            self.gateway.write_output_and_read_levels.assert_awaited_once_with(RELAY, 1, 100, 7.5, before_send=ANY)
            self.assertEqual(coordinator.data.outputs[RELAY].expires_at, 200)

            clock.return_value = 189
            self.assertTrue(channel.available)
            clock.return_value = 190
            self.assertFalse(channel.available)

    async def test_pre_write_cache_uses_recent_poll_receipt(self) -> None:
        await self.async_register_entry()
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_PRE_WRITE_CACHE_MAX_AGE: 2.0},
        )
        coordinator = TISCoordinator(self.hass, self.entry)
        self.addAsyncCleanup(coordinator.async_shutdown)
        self.gateway.connection_generation = 1
        self.gateway.write_output_and_read_levels.return_value = [100]
        with patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock:
            def poll(_addresses, _timeout, *, on_reply, **_kwargs):
                clock.return_value = 101.6
                on_reply(RELAY, [0])
                return {RELAY: [0]}

            self.gateway.read_outputs.side_effect = poll
            await coordinator.async_config_entry_first_refresh()
            self.assertEqual(coordinator.data.outputs[RELAY].observed_since, 100)
            clock.return_value = 102.7
            self.gateway.read_outputs.reset_mock()
            await coordinator.async_set_relay(RELAY, 1, True)

        self.gateway.read_outputs.assert_not_awaited()
        self.gateway.write_output_and_read_levels.assert_awaited_once_with(RELAY, 1, 100, 5.0, before_send=ANY)
        self.assertEqual(coordinator.data.outputs[RELAY].values, (100,))

    async def test_pre_write_cache_falls_back_for_invalid_or_matching_snapshot(self) -> None:
        await self.async_register_entry()
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_PRE_WRITE_CACHE_MAX_AGE: 2.0},
        )
        coordinator = TISCoordinator(self.hass, self.entry)
        self.addAsyncCleanup(coordinator.async_shutdown)
        with patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock:
            for reason in ("expired", "reconnected", "missed", "at target"):
                with self.subTest(reason=reason):
                    clock.return_value = 100
                    self.gateway.connection_generation = 1
                    self.gateway.write_output_and_read_levels.reset_mock()
                    self.gateway.write_output_and_read_levels.return_value = [100]
                    polled_level = 100 if reason == "at target" else 0

                    def poll(_addresses, _timeout, *, on_reply, **_kwargs):
                        on_reply(RELAY, [polled_level])
                        return {RELAY: [polled_level]}

                    self.gateway.read_outputs.side_effect = poll
                    await coordinator.async_refresh()
                    self.gateway.read_outputs.side_effect = None
                    if reason == "missed":
                        self.gateway.read_outputs.return_value = {RELAY: None}
                        await coordinator.async_refresh()
                    elif reason == "reconnected":
                        self.gateway.connection_generation = 2
                    elif reason == "expired":
                        clock.return_value = 102
                    self.gateway.read_outputs.return_value = {RELAY: [0]}
                    self.gateway.read_outputs.reset_mock()
                    await coordinator.async_set_relay(RELAY, 1, True)
                    self.gateway.read_outputs.assert_awaited_once_with([RELAY], 5.0)
                    self.gateway.write_output_and_read_levels.assert_awaited_once_with(
                        RELAY, 1, 100, 5.0, before_send=ANY,
                    )

    async def test_relay_batch_rechecks_cache_after_reading_other_modules(self) -> None:
        await self.async_register_entry()
        other = (1, 4)
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, CONF_MODULES: [
                *self.entry.data[CONF_MODULES], {**self.entry.data[CONF_MODULES][1], "device": 4},
            ]},
            options={
                **self.entry.options, CONF_PRE_WRITE_CACHE_MAX_AGE: 2.0,
                CONF_WRITABLE_RELAYS: [RELAY_KEY, "1.4:1"],
            },
        )
        coordinator = TISCoordinator(self.hass, self.entry)
        self.addAsyncCleanup(coordinator.async_shutdown)
        self.gateway.connection_generation = 1
        self.gateway.write_outputs_and_read_levels.return_value = {RELAY: [100], other: [100]}

        with patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock:
            for delay in (0.5, 2.1):
                with self.subTest(delay=delay):
                    clock.return_value = 100

                    def read_outputs(addresses, _timeout, *, on_reply=None, **_kwargs):
                        if on_reply is not None:
                            on_reply(RELAY, [0])
                            return {RELAY: [0], other: None}
                        if other in addresses:
                            clock.return_value += delay
                        return {address: [0] for address in addresses}

                    self.gateway.read_outputs.side_effect = read_outputs
                    await coordinator.async_refresh()
                    self.gateway.read_outputs.reset_mock()
                    await coordinator.async_set_relays({(RELAY, 1): True, (other, 1): True})
                    read_addresses = [call.args[0] for call in self.gateway.read_outputs.await_args_list]
                    self.assertEqual(read_addresses, [[other]] if delay < 2 else [[other], [RELAY]])

    async def test_silent_bus_defers_setup(self) -> None:
        self.gateway.read_inputs.return_value = {INPUT: None}
        self.gateway.read_outputs.return_value = {RELAY: None}
        with self.assertRaises(ConfigEntryNotReady) as error:
            await self.coordinator.async_config_entry_first_refresh()
        self.assertIn("No module status replies", str(error.exception.__cause__))

    async def test_can_add_a_module_while_gateway_setup_retries(self) -> None:
        self.entry._async_set_state(self.hass, ConfigEntryState.SETUP_RETRY, None)
        with patch.object(self.hass.config_entries, "async_setup", return_value=True):
            await self.hass.config_entries.async_add(self.entry)
        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, CONF_READ_TIMEOUT: 8.0})
        self.gateway.read_inputs.return_value = {(1, 7): None}
        self.gateway.read_outputs.return_value = {(1, 7): [0]}
        self.gateway.discover.return_value = []
        flow = self.config_flow(SOURCE_RECONFIGURE)

        with (
            patch("custom_components.tis_smartbus.config_flow.TISGatewayClient", return_value=self.gateway),
            patch.object(self.hass.config_entries, "async_schedule_reload") as reload_entry,
        ):
            result = await flow.async_step_add_by_address({CONF_MODULE_ADDRESSES: "1.7"})

        self.assertEqual(result["reason"], "modules_added")
        self.assertEqual(self.entry.data[CONF_MODULES][-1]["device"], 7)
        self.gateway.read_outputs.assert_awaited_once_with([(1, 7)], 8.0)
        reload_entry.assert_called_once_with(self.entry.entry_id)

    async def test_sustained_silence_fails_poll_until_status_recovers(self) -> None:
        with patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock:
            await self.coordinator.async_config_entry_first_refresh()
            self.gateway.read_inputs.return_value = {INPUT: None}
            self.gateway.read_outputs.return_value = {RELAY: None}
            clock.return_value = 101
            await self.coordinator.async_refresh()
            self.assertTrue(self.coordinator.last_update_success)

            clock.return_value = 100 + STALE_AFTER
            with self.assertLogs("custom_components.tis_smartbus.coordinator", level="ERROR") as logs:
                await self.coordinator.async_refresh()
            self.assertFalse(self.coordinator.last_update_success)
            self.assertIn("No module status replies", logs.output[0])

            self.gateway.reset_mock()
            clock.return_value = 100 + STALE_AFTER + 1
            await self.coordinator.async_refresh()
            self.assertFalse(self.coordinator.last_update_success)
            self.gateway.connect.assert_not_awaited()
            self.gateway.read_inputs.assert_not_awaited()
            self.gateway.read_outputs.assert_not_awaited()

            clock.return_value = 100 + STALE_AFTER + 15
            self.gateway.read_outputs.return_value = {RELAY: [100]}
            await self.coordinator.async_refresh()
            self.assertTrue(self.coordinator.last_update_success)
            self.assertEqual(self.coordinator.data.inputs[INPUT].observed_since, 100)
            self.assertEqual(self.coordinator.data.outputs[RELAY].values, (100,))

    async def test_repeated_misses_back_off_independently_and_reset_on_reply(self) -> None:
        relay = TISOutputLevel(self.coordinator, self.coordinator.modules[1], 1)
        with (
            patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock,
            patch("custom_components.tis_smartbus.entity.monotonic", side_effect=clock),
        ):
            await self.coordinator.async_config_entry_first_refresh()
            for now, request_outputs, levels in (
                (105, True, None),
                (110, True, None),
                (115, False, None),
                (125, True, None),
                (140, False, None),
                (155, True, None),
                (160, False, None),
                (215, True, None),
                (274, False, None),
                (275, True, [100]),
                (280, True, None),
                (285, True, [100]),
            ):
                with self.subTest(now=now):
                    clock.return_value = now
                    self.gateway.reset_mock()
                    self.gateway.read_outputs.side_effect = (
                        lambda addresses, _, reply=levels, **kwargs: dict.fromkeys(addresses, reply)
                    )
                    await self.coordinator.async_refresh()
                    self.gateway.read_inputs.assert_awaited_once_with([INPUT], 5.0, should_defer=ANY, on_reply=ANY)
                    self.gateway.read_outputs.assert_awaited_once_with([RELAY] if request_outputs else [], 5.0, should_defer=ANY, on_reply=ANY)
                    self.assertEqual(self.coordinator.data.inputs[INPUT].observed_since, now)
                    self.assertEqual(relay.available, now < 100 + STALE_AFTER or now >= 275)

    async def test_partial_timeouts_preserve_other_channels(self) -> None:
        with patch("custom_components.tis_smartbus.coordinator.monotonic", return_value=100) as clock:
            await self.coordinator.async_config_entry_first_refresh()
            self.gateway.read_inputs.return_value = {INPUT: None}
            self.gateway.read_outputs.return_value = {RELAY: [100]}
            clock.return_value = 100 + STALE_AFTER + 1
            await self.coordinator.async_refresh()

        self.assertTrue(self.coordinator.last_update_success)
        self.assertEqual(self.coordinator.data.inputs[INPUT].observed_since, 100)
        self.assertEqual(self.coordinator.data.outputs[RELAY].values, (100,))

    async def test_diagnostics_omit_addresses_and_channel_states(self) -> None:
        await self.async_register_entry()
        result = await async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertIsNone(result["last_poll_succeeded"])
        self.assertEqual(result["module_count"], 2)
        self.assertEqual(result["poll_interval_seconds"], 5.0)
        self.assertEqual(result["pre_write_cache_max_age_seconds"], 0.0)
        self.assertEqual(result["read_retry_interval_ms"], 75)
        self.assertEqual(result["relay_ack_window_ms"], 100)

        await self.coordinator.async_config_entry_first_refresh()
        self.entry.runtime_data = self.coordinator
        self.entry._async_set_state(self.hass, ConfigEntryState.LOADED, None)
        result = await async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertTrue(result["last_poll_succeeded"])
        self.assertEqual(result["cached_input_module_count"], 1)
        self.assertEqual(result["cached_output_module_count"], 1)
        serialized = dumps(result)
        for value in (HOST, RELAY_KEY, RELAY_MODEL, "closed", "other_option", self.entry.entry_id):
            self.assertNotIn(value, serialized)

    async def test_unconfirmed_relay_write_is_sent_once(self) -> None:
        await self.coordinator.async_config_entry_first_refresh()
        self.gateway.write_output_and_read_levels.return_value = None
        with self.assertRaises(HomeAssistantError) as error:
            await self.coordinator.async_set_relay(RELAY, 1, True)
        self.assertEqual(error.exception.translation_key, "relay_unconfirmed")
        self.gateway.write_output_and_read_levels.assert_awaited_once()
        self.assertNotIn(RELAY, self.coordinator.data.outputs)
        self.assertEqual(self.coordinator.data.inputs[INPUT].values, ("closed",))

    async def test_discovery_rescan_and_opt_in_deep_scan(self) -> None:
        self.enterContext(patch(
            "custom_components.tis_smartbus.config_flow.TISGatewayClient", return_value=self.gateway,
        ))
        flow = self.config_flow()
        relay_type = self.gateway.device_type_at.return_value
        unnamed = DiscoveredDevice(*RELAY, relay_type, "")
        self.gateway.discover.side_effect = [
            [DiscoveredDevice(*RELAY, relay_type, "Broadcast relay"), DiscoveredDevice(1, 9, lookup(0xFFFF), "")],
            [unnamed],
            [unnamed],
        ]
        result = await flow.async_step_user({CONF_HOST: HOST})
        self.assertEqual(result["progress_action"], "discover_modules")
        await self.finish_scan(flow, result)
        self.assertEqual(flow._module_choices({}), [
            {"value": "1.3", "label": f"Broadcast relay ({RELAY_MODEL}, 1.3) — Output"},
        ])
        self.gateway.read_outputs.assert_not_awaited()

        directed_address = (1, 7)
        unknown_type_address = (1, 8)
        self.gateway.discover.side_effect = None
        self.gateway.discover.return_value = []
        self.gateway.read_outputs.side_effect = lambda addresses, _timeout: {
            address: [0] if address in (directed_address, unknown_type_address) else None for address in addresses
        }
        self.gateway.device_type_at.side_effect = lambda address: relay_type if address == directed_address else None
        result = await flow.async_step_select_modules({"deep_scan": True})
        self.assertEqual(result["progress_action"], "deep_scan_modules")
        await self.finish_scan(flow, result)
        self.assertEqual(flow._module_choices({}), [
            {"value": "1.7", "label": f"{RELAY_MODEL} (1.7) — Output"},
        ])
        self.gateway.read_outputs.assert_awaited()

        self.gateway.read_outputs.reset_mock()
        result = await flow.async_step_select_modules({
            "rescan": True, "discovered_modules": ["1.7"], CONF_MODULE_ADDRESSES: "1.8",
        })
        self.assertEqual(result["progress_action"], "discover_modules")
        form = await self.finish_scan(flow, result)
        self.assertEqual(flow._module_choices({}), [])
        self.assertNotIn("discovered_modules", form["data_schema"].schema)
        self.gateway.read_outputs.assert_not_awaited()

    async def finish_scan(self, flow: TISConfigFlow, result: ConfigFlowResult) -> ConfigFlowResult:
        await result["progress_task"]
        progress_done = await flow.async_step_scan_modules()
        self.assertEqual(progress_done["step_id"], "select_modules")
        return await flow.async_step_select_modules()
