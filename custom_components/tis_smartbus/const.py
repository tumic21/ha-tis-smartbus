"""Shared settings for the Home Assistant integration."""

from datetime import timedelta

DOMAIN = "tis_smartbus"
MANUFACTURER = "TIS Control"
GATEWAY_NAME = "TIS SmartBus Gateway"

CONF_MODULES = "modules"
CONF_MODULE_ADDRESSES = "module_addresses"
CONF_READ_TIMEOUT = "read_timeout"
CONF_STALE_AFTER = "stale_after"
CONF_WRITABLE_RELAYS = "writable_relays"
SERVICE_SET_RELAY = "set_relay"
SERVICE_SET_RELAYS = "set_relays"

POLL_INTERVAL = timedelta(seconds=5)
READ_TIMEOUT = 5.0
STALE_AFTER = 60.0
