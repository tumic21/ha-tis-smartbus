# TIS SmartBus

TIS SmartBus is a community Home Assistant integration for reading digital contacts and controlling verified relays through a TIS IP gateway on your local network.

<!-- ha-marketplace:exclude-start -->
[![Open TIS SmartBus in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tumic21&repository=ha-tis-smartbus&category=integration)
<!-- ha-marketplace:exclude-end -->

## Supported features

- Digital input states from TIS-4DL-IN and Luna-TFT43 modules.
- Read-only output levels from modules that return channel status.
- On/off switches for individually approved relay channels. Each change is confirmed against the reported output level.

Requires Home Assistant **2026.12.0** or later.

<!-- ha-marketplace:exclude-start -->
## Install

1. Open **Settings → Marketplace → Add from link** and enter `tumic21/ha-tis-smartbus`. Connect GitHub if prompted.
2. Open **TIS SmartBus** and select **Install**.

For manual installation, copy the `tis_smartbus` folder into `custom_components` in the Home Assistant configuration directory. Check that `<config>/custom_components/tis_smartbus/manifest.json` exists, then restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Set up a gateway

1. Open **Settings → Devices & services → Add integration** and select **TIS SmartBus**.
2. Enter the IPv4 address of your TIS IP gateway. Leave the module list blank to scan, or enter known `subnet.device` addresses separated by commas or spaces, for example `1.10, 1.11`.
3. Verify the displayed input states and output levels. To add modules or change the gateway address later, use **Reconfigure** on the existing entry.
4. To control a relay, verify the physical load and its channel number. Open the integration options and select the channel under **Writable relay channels**. Home Assistant adds a switch for each approved channel.

Use one TIS SmartBus entry per Home Assistant instance. The gateway and Home Assistant need a route for UDP port `6000` requests and replies. A Linux Home Assistant Container can use host networking. Close any TIS diagnostic tool using port `6000` on the same host before loading the integration.

## Relay control and recovery

Setup and polling read state from the gateway. A switch command sends an explicit on or off level and checks the result. If confirmation is missing, check the current state before issuing another command. Polling resumes state updates as soon as a valid reply is received.

To withdraw write access, clear the writable relay selection in the integration options. To stop polling, disable the entry in **Settings → Devices & services**. To uninstall, remove the entry and uninstall the repository from the Marketplace, then follow the restart prompt.

## License

[Apache License 2.0](LICENSE). This integration uses the [TIS SmartBus Python library](https://github.com/tiscontrol-smart/tis-smartbus).
