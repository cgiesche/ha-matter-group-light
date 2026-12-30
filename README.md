# Matter Group Light for Home Assistant

[![Validate](https://github.com/cgiesche/ha-matter-group-light/actions/workflows/validate.yml/badge.svg)](https://github.com/cgiesche/ha-matter-group-light/actions/workflows/validate.yml)
[![Test](https://github.com/cgiesche/ha-matter-group-light/actions/workflows/test.yml/badge.svg)](https://github.com/cgiesche/ha-matter-group-light/actions/workflows/test.yml)

Switches several Matter lights with **one** group (multicast) command, so they all change at the same moment instead of one after the other. Everything is set up in the Home Assistant UI.

## Requirements

- Home Assistant 2026.10.4 or newer with the Matter integration set up.
- Matter lights that support groups, and a free group slot in each of them (see [Limits](#limits)).
- For Matter over Thread, a border router that forwards multicast.
- Home Assistant in the same network as the lights or the border router (container: `network_mode: host`).

## Install

**HACS**

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=cgiesche&repository=ha-matter-group-light&category=integration)

Or in HACS: **⋮ → Custom repositories**, add `https://github.com/cgiesche/ha-matter-group-light` with type *Integration*, then download *Matter Group Light*. Restart Home Assistant afterwards.

**Manually:** copy `custom_components/matter_group_light` to the `custom_components` folder of the Home Assistant configuration and restart Home Assistant.

## Use

1. **Settings → Devices & services → Helpers → Create helper → Matter Group Light** (or *Add integration*).
2. Enter a name and choose the lights. The group is written to the lights, which takes a few seconds.
3. Use the new light like any other: on/off, brightness, colour temperature, transition (when switching on or dimming).

**Configure** changes the lights later. Saving also writes the group to all lights again, which repairs a light that was reset. **Delete** removes the group from the lights as well.

## Remove

Delete all Matter light groups first, while the lights are reachable. This takes the groups off the lights and frees their slots. Then remove the integration in HACS (or delete its folder) and restart Home Assistant.

## How it works

- Setup stores a random group key, the membership and one access rule (*operate*, light endpoint only) in each light. Entries of other groups and controllers are kept. The access list is only written if Home Assistant's own administrator entry was found in it.
- A command is one encrypted UDP packet to the group's IPv6 multicast address. Commands without a transition are sent twice, because about 1 in 20 packets gets lost.
- Group commands are not acknowledged. After 2.5 s the lights are compared with the request, and any that missed it are corrected through the Matter integration.
- If group commands cannot be sent, or a light could not be set up, the lights are switched one by one.

## Limits

- Lights have few group slots. The IKEA KAJPLATS tested here hold **2 groups** (3 key sets, one is reserved).
- No colours, only colour temperature.
- Switching on with a new colour temperature needs two packets and takes about 0.35 s longer.
- Tested on real hardware only with IKEA KAJPLATS lights, an SLZB-MR1U border router, python-matter-server 8.1.0 and Home Assistant 2026.12.3.

## If something does not work

- **Lights react one after the other:** group commands are not getting through. Open **Configure** and choose the network interface that leads to the lights. The log says when a group command could not be sent.
- **"No free group slot":** remove another group from that light, for example one made by another app.
- For [bug reports](https://github.com/cgiesche/ha-matter-group-light/issues), turn on *Enable debug logging* and name the lights and the border router. Never post `.storage/core.config_entries`: it contains the group key.

## Development

The tests simulate the lights and need no hardware (Python 3.14):

```sh
pip install -r requirements_test.txt
ruff check . && ruff format --check .
pytest
```

## License and origin

MIT, see [LICENSE](LICENSE).

`protocol.py` is taken from [ha-matter-groupcast](https://github.com/vissermatthijs/ha-matter-groupcast) (MIT, see `LICENSE.protocol`).
