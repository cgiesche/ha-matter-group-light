# Matter Group Light for Home Assistant

Switches several Matter lights with **one** group (multicast) command, so they all change at the same moment instead of one after the other. Everything is set up in the Home Assistant UI.

## Use

1. **Settings → Devices & services → Helpers → Create helper → Matter light group** (or *Add integration*).
2. Enter a name and choose the lights. The group is written to the lights, which takes a few seconds.
3. Use the new light like any other: on/off, brightness, colour temperature, transition (when switching on or dimming).

**Configure** changes the lights later. Saving also writes the group to all lights again, which repairs a light that was reset. **Delete** removes the group from the lights as well.

## How it works

- Setup stores a random group key, the membership and one access rule (*operate*, light endpoint only) in each light. Entries of other groups and controllers are kept. The access list is only written if Home Assistant's own administrator entry was found in it.
- A command is one encrypted UDP packet to the group's IPv6 multicast address. Commands without a transition are sent twice, because about 1 in 20 packets gets lost.
- Group commands are not acknowledged. After 2.5 s the lights are compared with the request, and any that missed it are corrected through the Matter integration.
- If group commands cannot be sent, or a light could not be set up, the lights are switched one by one.

## Limits

- Lights have few group slots. The IKEA KAJPLATS tested here hold **2 groups** (3 key sets, one is reserved).
- No colours, only colour temperature.
- Switching on with a new colour temperature needs two packets and takes about 0.35 s longer.
- The Thread border router must forward multicast. Tested with SLZB-MR1U, python-matter-server 8.1.0 and Home Assistant 2026.12.3.
- Home Assistant must be in the same network as the border router (container: `network_mode: host`).

## Install

Copy `custom_components/matter_group_light` to the `custom_components` folder of the Home Assistant configuration and restart Home Assistant.

## Test

The tests simulate the lights and need no hardware: `python3 -m pytest` with `pytest-homeassistant-custom-component` in the version matching Home Assistant.

## Origin

`protocol.py` is taken from [ha-matter-groupcast](https://github.com/vissermatthijs/ha-matter-groupcast) (MIT, see `LICENSE.protocol`).
