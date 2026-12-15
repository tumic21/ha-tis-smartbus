"""Shared settings for the Home Assistant integration."""

from datetime import timedelta

DOMAIN = "tis_smartbus"
MANUFACTURER = "TIS Control"
GATEWAY_NAME = "TIS SmartBus Gateway"

CONF_MODULES = "modules"
CONF_MODULE_ADDRESSES = "module_addresses"
CONF_POLL_INTERVAL = "poll_interval"
CONF_PRE_WRITE_CACHE_MAX_AGE = "pre_write_cache_max_age"
CONF_READ_TIMEOUT = "read_timeout"
CONF_READ_RETRY_INTERVAL_MS = "read_retry_interval_ms"
CONF_RELAY_ACK_WINDOW_MS = "relay_ack_window_ms"
CONF_STALE_AFTER = "stale_after"
CONF_WRITABLE_RELAYS = "writable_relays"
SERVICE_SET_RELAY = "set_relay"
SERVICE_SET_RELAYS = "set_relays"

POLL_INTERVAL = timedelta(seconds=5)
PRE_WRITE_CACHE_MAX_AGE = 0.0
READ_TIMEOUT = 5.0
READ_RETRY_INTERVAL_MS = 75
RELAY_ACK_WINDOW_MS = 100
STALE_AFTER = 60.0
