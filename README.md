# TIS SmartBus

TIS SmartBus is a community Home Assistant integration for reading digital contacts and controlling verified relays through a TIS IP gateway on your local network.

<!-- ha-marketplace:exclude-start -->
[![Open TIS SmartBus in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tumic21&repository=ha-tis-smartbus&category=integration)
<!-- ha-marketplace:exclude-end -->

## Supported features

- Digital input states from TIS-4DL-IN and Luna-TFT43 modules.
- On/off status for relay outputs and percentage levels for other outputs that report channel status.
- A **TIS SmartBus: Set relay** action for individually approved relay channels. Each change is confirmed against the reported output level.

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
4. To control a relay, verify the physical load and its channel number. Open the integration options and select the channel under **Writable relay channels**. The picker shows the sensor name alongside the module address and channel number, for example **Kitchen lights · 1.3, channel 8**.

Use one TIS SmartBus entry per Home Assistant instance. The gateway and Home Assistant need a route for UDP port `6000` requests and replies. A Linux Home Assistant Container can use host networking. Close any TIS diagnostic tool using port `6000` on the same host before loading the integration.

## Relay control and recovery

Setup and polling read state from the gateway. To control an approved channel, run **TIS SmartBus: Set relay** (`tis_smartbus.set_relay`) and target its sensor. The action sends the requested on or off level and checks the result. If confirmation is missing, check the current state before issuing another command. Polling resumes state updates as soon as a valid reply is received.

If you upgraded from a version that used switches, update switch actions in your automations to call `tis_smartbus.set_relay`. Relay sensors keep their entity IDs and now report `on` or `off`.

To withdraw write access, clear the writable relay selection in the integration options. To stop polling, disable the entry in **Settings → Devices & services**. To uninstall, remove the entry and uninstall the repository from the Marketplace, then follow the restart prompt.

### Dashboard example

Add a **Manual** card to your Home Assistant dashboard and paste this YAML. Replace `sensor.tis_relay_8` throughout with the relay sensor’s entity ID. The card shows the sensor’s current name and status. The buttons appear when the channel is writable and its state is available. Copy the card for each relay you want to display.

```yaml
type: vertical-stack
cards:
  - type: tile
    entity: sensor.tis_relay_8
  - type: conditional
    conditions:
      - condition: template
        value_template: >-
          {{ state_attr('sensor.tis_relay_8', 'writable') == true
             and has_value('sensor.tis_relay_8') }}
    card:
      type: horizontal-stack
      cards:
        - type: button
          name: Turn on
          icon: mdi:power-on
          tap_action:
            action: perform-action
            perform_action: tis_smartbus.set_relay
            target:
              entity_id: sensor.tis_relay_8
            data:
              state: "on"
        - type: button
          name: Turn off
          icon: mdi:power-off
          tap_action:
            action: perform-action
            perform_action: tis_smartbus.set_relay
            target:
              entity_id: sensor.tis_relay_8
            data:
              state: "off"
```

## License

[Apache License 2.0](LICENSE). This integration uses the [TIS SmartBus Python library](https://github.com/tiscontrol-smart/tis-smartbus).
