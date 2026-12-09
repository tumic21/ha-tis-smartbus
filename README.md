# TIS SmartBus

Connect your TIS IP gateway to Home Assistant to see the status of supported inputs and outputs. You can also choose which relays Home Assistant can switch on or off.

<!-- ha-marketplace:exclude-start -->
[![Open TIS SmartBus in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tumic21&repository=ha-tis-smartbus&category=integration)
<!-- ha-marketplace:exclude-end -->

## What you need

- Home Assistant **2026.12.0** or later.
- A TIS IP gateway on a trusted local network. Have its IP address handy and keep the gateway’s port closed to the internet.

You can see whether inputs are on or off on TIS-4DL-IN and Luna-TFT43 modules. Home Assistant also shows on/off status for relay outputs and percentage levels for outputs that report them.

<!-- ha-marketplace:exclude-start -->
## Install

1. Open **Settings → Marketplace → Add from link** and enter `tumic21/ha-tis-smartbus`. Connect GitHub if prompted.
2. Select **Add**, open **TIS SmartBus**, and select **Install**. Continue in the integration setup form when it opens.
<!-- ha-marketplace:exclude-end -->

## Connect your gateway

1. Open the **TIS SmartBus** setup form. You can find it under **Settings → Devices & services → Add integration**.
2. Enter your gateway’s IP address. Leave **Module addresses** blank to let Home Assistant look for modules.
3. Select the modules you want to add and submit. Open each module’s device page to check its reported inputs and outputs.

## Turn on relay control

1. Open **Settings → Devices & services → TIS SmartBus** and select **Configure** (the cogwheel) on the gateway entry.
2. Check what the relay physically controls. Then select the matching channel under **Writable relay channels** and save.
3. Open the module’s device page and use the new switch under **Controls**. You can also see the relay’s on/off status under **Sensors**.

If Home Assistant reports an error or can’t confirm a change, check the relay’s current state before trying again.

## Advanced setup and troubleshooting

Find a missing module, install manually, troubleshoot the network, or set up relay automations and dashboard controls. [Advanced guide](https://github.com/tumic21/ha-tis-smartbus/blob/main/docs/advanced-guide.md)

## License

[Apache License 2.0](LICENSE). This integration uses the [TIS SmartBus Python library](https://github.com/tiscontrol-smart/tis-smartbus).
