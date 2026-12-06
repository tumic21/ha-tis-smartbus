# TIS SmartBus

TIS SmartBus is a community Home Assistant integration for reading digital contacts and controlling verified relays through a TIS IP gateway on your local network.

<!-- ha-marketplace:exclude-start -->
[![Open TIS SmartBus in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tumic21&repository=ha-tis-smartbus&category=integration)
<!-- ha-marketplace:exclude-end -->

## Supported features

- Digital input states from TIS-4DL-IN and Luna-TFT43 modules.
- On/off status for relay outputs and percentage levels for other outputs that report channel status.
- Native switches and a **TIS SmartBus: Set relay** action for individually approved relay channels. Each change is confirmed against the reported output level.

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
4. To control a relay, verify the physical load and its channel number. Open the integration options and select the channel under **Writable relay channels**. The picker shows the sensor name alongside the module address and channel number, for example **Kitchen lights · 1.3, channel 8**. After saving, open the module's device page and use the toggle under **Controls**.

Use one TIS SmartBus entry per Home Assistant instance. The gateway and Home Assistant need a route for UDP port `6000` requests and replies. A Linux Home Assistant Container can use host networking. Close any TIS diagnostic tool using port `6000` on the same host before loading the integration.

## Relay control and recovery

The switch and status sensor both use the state reported by the gateway. Automations can target the switch or run **TIS SmartBus: Set relay** (`tis_smartbus.set_relay`) against the sensor. Both commands send the requested on or off level and verify the result. If confirmation is missing, check the current state before issuing another command. Polling resumes state updates as soon as a valid reply is received.

To withdraw write access, deselect the channel in **Writable relay channels**. Home Assistant removes its switch and continues to report the channel's On/Off state via the sensor.

To stop polling, disable the entry in **Settings → Devices & services**. To uninstall, remove the entry and uninstall the repository from the Marketplace, then follow the restart prompt.

### Dashboard example

Edit your dashboard, add a **Tile** card, and select the relay's switch entity. Under **Features → Add feature**, select **Toggle** and save. The tile shows the relay's state next to its toggle.

For a **Manual** card, paste the following YAML and replace `switch.tis_relay_8` with your switch's entity ID.

```yaml
type: tile
entity: switch.tis_relay_8
features:
  - type: toggle
```

## License

[Apache License 2.0](LICENSE). This integration uses the [TIS SmartBus Python library](https://github.com/tiscontrol-smart/tis-smartbus).
