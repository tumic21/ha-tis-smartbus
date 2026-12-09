# TIS SmartBus

TIS SmartBus is a community Home Assistant integration for reading digital contacts and controlling verified relays through a TIS IP gateway on your local network.

<!-- ha-marketplace:exclude-start -->
[![Open TIS SmartBus in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tumic21&repository=ha-tis-smartbus&category=integration)
<!-- ha-marketplace:exclude-end -->

## Supported features

- Digital input states from TIS-4DL-IN and Luna-TFT43 modules.
- On/off status for relay outputs and percentage levels for other outputs that report channel status.
- Native switches and actions for controlling approved relay channels individually or in a batch. Changes are checked against the reported output levels.

Requires Home Assistant **2026.12.0** or later.

<!-- ha-marketplace:exclude-start -->
## Install

1. Open **Settings → Marketplace → Add from link** and enter `tumic21/ha-tis-smartbus`. Connect GitHub if prompted.
2. Select **Add**, open **TIS SmartBus**, and select **Install**. Continue in the integration setup form when it opens.

For a manual install or update, copy this repository's `custom_components/tis_smartbus` folder into the `custom_components` folder in your Home Assistant configuration directory. Replace the existing `tis_smartbus` folder if present. Check that `<config>/custom_components/tis_smartbus/manifest.json` exists, then restart Home Assistant.

The Marketplace installs releases. Install available updates under **Settings → Updates**, then restart Home Assistant to apply them. To use changes on the `main` branch before they appear in a release, use the manual installation steps. [Home Assistant Marketplace updates](https://www.home-assistant.io/integrations/marketplace/#keeping-installations-up-to-date)
<!-- ha-marketplace:exclude-end -->

## Set up a gateway

1. Open the **TIS SmartBus** setup form. You can also open it from **Settings → Devices & services → Add integration**.
2. Enter the IPv4 address of your TIS IP gateway. Enter known `subnet.device` addresses separated by commas or spaces, for example `1.10, 1.11`, or leave **Module addresses** blank to scan.
3. If you scanned, select the modules to add and submit. If a module is missing, enter its address or select **Run a deep scan** and submit to scan again. A deep scan can take a few minutes per bus subnet.
4. Verify the reported inputs and outputs on each module's device page.

To add modules later, open **Reconfigure** from the gateway entry's menu and choose **Add modules** or **Add by address**. Use **Change gateway address** to update the IPv4 address. Home Assistant verifies that a module responds at the new address before saving it and clearing relay approvals.

Use one TIS SmartBus entry per Home Assistant instance. The gateway and Home Assistant need a route for UDP port `6000` requests and replies. A Linux Home Assistant Container can use host networking. Close any TIS diagnostic tool using port `6000` on the same host before loading the integration.

### Network security

The SmartBus gateway protocol uses unauthenticated UDP. The gateway address and telegram checksum filter traffic, but another device that can impersonate the gateway can falsify reported input and relay states, including write confirmations. Place the gateway on a trusted network segment. Restrict UDP/6000 to the Home Assistant host and the gateway, including the gateway's broadcast replies where needed. Keep guest and untrusted devices off that segment and leave UDP/6000 closed to the internet. For automations with safety or security consequences, use an independently authenticated source to verify the physical state.

## Relay control and recovery

1. In **Settings → Devices & services**, open **TIS SmartBus** and select **Configure** (the cogwheel) on the gateway entry.
2. Verify the physical load, then select its channel under **Writable relay channels** and save. A renamed sensor appears with its module address and channel number, for example **Kitchen lights · 1.3, channel 8**.
3. Open the module's device page. Use the switch under **Controls**. The read-only On/Off entity appears under **Sensors**.

The switch and status sensor both use the state reported by the gateway. For one relay, use the standard switch actions. Existing automations can also call **TIS SmartBus: Set relay** (`tis_smartbus.set_relay`) with the relay's sensor as the target and `state` set to `on` or `off`. A Home Assistant user calling the sensor action needs control permission on both entities.

Use **TIS SmartBus: Set relays** (`tis_smartbus.set_relays`) to change multiple switches in one action. Put the switch entity IDs in `turn_on`, `turn_off`, or both. A switch can appear in only one list. Each switch must be enabled for relay control, and the caller needs control permission on each switch.

```yaml
action: tis_smartbus.set_relays
data:
  turn_on:
    - switch.tis_relay_1
  turn_off:
    - switch.tis_relay_2
```

The integration checks the resulting state after sending commands. A batch can stop after some relays have already changed. If a command reports a failure or lacks confirmation, check the current states before retrying. Polling resumes state updates as soon as a valid reply is received.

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
