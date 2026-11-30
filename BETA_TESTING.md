# Multi-zone beta

This beta adds independent room thermostat entities for installations with
multiple Ferroli Connect thermostat child devices. Stable release `v0.2.2`
remains unchanged.

## Install

1. Download the `v0.3.0-beta.1` release archive.
2. Replace only `custom_components/ferroli_connect` in Home Assistant.
3. Restart Home Assistant and reload the Ferroli Connect integration.

## Verify

- Each heating zone has its own climate entity and room sensors.
- Room temperature and target values update independently.
- Heat/Off and target controls remain disabled unless explicitly enabled in
  the integration options.
- Test one zone at a time, then verify the other zone remains unchanged.
- Check the Home Assistant log for MQTT packets that are still reported as
  unrecognized.

If the beta misbehaves, restore the previous integration directory and restart
Home Assistant. Do not share usernames, passwords, access tokens, or complete
 MQTT payloads in issue reports.
