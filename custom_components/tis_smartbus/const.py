"""Shared settings for the Home Assistant integration."""

from datetime import timedelta

DOMAIN = "tis_smartbus"
MANUFACTURER = "TIS Control"

CONF_MODULES = "modules"
CONF_MODULE_ADDRESSES = "module_addresses"
CONF_WRITABLE_RELAYS = "writable_relays"

POLL_INTERVAL = timedelta(seconds=5)
READ_TIMEOUT = 3.0
STALE_AFTER = 15.0
