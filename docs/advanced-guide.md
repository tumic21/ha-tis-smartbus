# TIS SmartBus advanced guide

For the standard installation and gateway setup, see the [quick start](../README.md).

## Installation and updates

The Marketplace installs releases. Install available updates under **Settings → Updates**, then restart Home Assistant to apply them. [Home Assistant Marketplace updates](https://www.home-assistant.io/integrations/marketplace/#keeping-installations-up-to-date)

To install or update manually, copy this repository’s `custom_components/tis_smartbus` folder into the `custom_components` folder in your Home Assistant configuration directory. Replace the existing `tis_smartbus` folder if present. Check that `<config>/custom_components/tis_smartbus/manifest.json` exists, then restart Home Assistant. You can use these steps to install changes from the `main` branch before they appear in a release.

## Find or add modules

During setup, you can enter known `subnet.device` addresses in **Module addresses**, separated by commas or spaces. For example, enter `1.10, 1.11` to add two modules by address.

If a module is missing after a scan, enter its address or select **Run a deep scan** and submit to scan again. A deep scan can take a few minutes per bus subnet.

To add modules after setup, open **Reconfigure** from the gateway entry’s menu and choose **Add modules** or **Add by address**. To update the gateway’s IPv4 address, choose **Change gateway address**. Home Assistant verifies that a module responds at the new address before saving it and clearing relay approvals.

## Network setup and security

Use one TIS SmartBus entry per Home Assistant instance. The gateway and Home Assistant need a route for UDP port `6000` requests and replies. A Linux Home Assistant Container can use host networking. Close any TIS diagnostic tool using port `6000` on the same host before loading the integration.

The gateway protocol uses unauthenticated UDP. The gateway address and message checksum filter traffic, but a device impersonating the gateway can falsify input states, relay states, and relay command confirmations. Place the gateway on a trusted network segment and keep guest and untrusted devices off it. Restrict UDP port `6000` to the Home Assistant host and the gateway, allowing the gateway’s broadcast replies where needed. Keep this port closed to the internet. For automations with safety or security consequences, use an independently authenticated source to verify the physical state.

## Automate relays

The switch and status sensor both show the state reported by the gateway. For one relay, use the standard switch actions. Existing automations can also call the **TIS SmartBus: Set relay** action (`tis_smartbus.set_relay`) with the relay’s sensor as the target and `state` set to `on` or `off`. A Home Assistant user calling the sensor action needs control permission on both the switch and the sensor.

Use the **TIS SmartBus: Set relays** action (`tis_smartbus.set_relays`) to change multiple switches in one action. Put each switch entity ID in either `turn_on` or `turn_off`. Each switch must be enabled for relay control, and the caller needs control permission on each switch.

```yaml
action: tis_smartbus.set_relays
data:
  turn_on:
    - switch.tis_relay_1
  turn_off:
    - switch.tis_relay_2
```

The integration checks the reported state after sending commands. A batch can stop after some relays have already changed. If a command fails or the integration can’t confirm a change, check the current states before retrying. Polling resumes state updates as soon as the integration receives a valid reply.

## Add a relay to your dashboard

Edit your dashboard, add a **Tile** card, and select the relay’s switch entity. Under **Features → Add feature**, select **Toggle** and save. The tile shows the relay’s state next to its toggle.

For a **Manual** card, paste the following YAML and replace `switch.tis_relay_8` with your switch’s entity ID.

```yaml
type: tile
entity: switch.tis_relay_8
features:
  - type: toggle
```

## Remove relay control or uninstall

To withdraw control of a relay, open the gateway’s **Configure** form and deselect its channel under **Writable relay channels**. If you renamed the sensor, look for its module address and channel number next to its name, as in **Kitchen lights · 1.3, channel 8**. Home Assistant removes the switch and continues to report the relay’s on/off state under **Sensors**.

To stop the integration from polling the gateway, disable the entry in **Settings → Devices & services**. To uninstall, remove the entry and uninstall the repository from the Marketplace, then follow the restart prompt.
