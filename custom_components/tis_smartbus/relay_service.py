"""Home Assistant actions for controlling TIS relay switches."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, cast

import probatio

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import config_validation as cv, entity_registry

from .const import DOMAIN, SERVICE_SET_RELAYS

if TYPE_CHECKING:
    from .coordinator import TISConfigEntry
    from .gateway import BusAddress
    from .sensor import TISOutputLevel


async def _async_require_relay_control(call: ServiceCall, entity_ids: Iterable[str | None]) -> None:
    if not (user_id := call.context.user_id):
        return
    if (user := await call.hass.auth.async_get_user(user_id)) is None:
        raise UnknownUser(context=call.context)
    if user.is_admin:
        return
    for entity_id in entity_ids:
        if entity_id is None or not user.permissions.check_entity(entity_id, POLICY_CONTROL):
            raise Unauthorized(context=call.context, entity_id=entity_id, permission=POLICY_CONTROL)


async def async_set_relay_from_sensor(entity: TISOutputLevel, call: ServiceCall) -> None:
    """Preserve the legacy sensor target and enforce the relay switch's permissions."""
    registry = entity_registry.async_get(call.hass)
    switch_id = registry.async_get_entity_id("switch", DOMAIN, entity.relay_unique_id)
    switch = registry.async_get(switch_id) if switch_id is not None else None
    await _async_require_relay_control(call, (switch_id if switch is not None and not switch.disabled else None,))
    await entity.async_set_relay(call.data["state"])


@callback
def async_register_batch_action(hass: HomeAssistant) -> None:
    async def async_set_relays(call: ServiceCall) -> None:
        turn_on = dict.fromkeys(call.data["turn_on"], True)
        turn_off = dict.fromkeys(call.data["turn_off"], False)
        if not turn_on and not turn_off:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="relay_batch_empty")
        if conflicts := turn_on.keys() & turn_off.keys():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="relay_batch_conflict",
                translation_placeholders={"entities": ", ".join(sorted(conflicts))},
            )
        states = turn_on | turn_off

        await _async_require_relay_control(call, states)

        # TIS SmartBus supports a single gateway config entry.
        entry = next(
            (entry for entry in hass.config_entries.async_entries(DOMAIN) if entry.state is ConfigEntryState.LOADED),
            None,
        )
        if entry is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="relay_batch_gateway_unloaded")
        coordinator = cast("TISConfigEntry", entry).runtime_data
        targets = {
            module.channel_unique_id(entry.entry_id, "relay", channel): (module.address, channel)
            for module in coordinator.modules
            for channel in module.output_channels()
        }
        registry = entity_registry.async_get(hass)
        changes: dict[tuple[BusAddress, int], bool] = {}
        for entity_id, on in states.items():
            entity = registry.async_get(entity_id)
            if (
                entity is None or entity.domain != "switch" or entity.platform != DOMAIN
                or entity.disabled or entity.config_entry_id != entry.entry_id
                or (target := targets.get(entity.unique_id)) is None
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="relay_batch_invalid_target",
                    translation_placeholders={"entity": entity_id},
                )
            changes[target] = on

        await coordinator.async_set_relays(changes)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_RELAYS,
        async_set_relays,
        schema=probatio.Schema({
            probatio.Optional("turn_on", default=list): cv.entity_ids,
            probatio.Optional("turn_off", default=list): cv.entity_ids,
        }),
    )
