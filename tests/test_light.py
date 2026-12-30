"""The light entity: packets, corrections, fallbacks."""

import asyncio

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.matter_group_light import light, protocol as p, sender
from custom_components.matter_group_light.const import DOMAIN

GROUP = "light.flur"
ALL = ["light.l20", "light.l21", "light.l22"]


@pytest.fixture
def payloads():
    """Plain payloads, before encryption."""
    result = []
    original = p.GroupSession.build

    def build(self, counter, payload, exchange_id=None):
        result.append(payload)
        return original(self, counter, payload, exchange_id)

    p.GroupSession.build = build
    yield result
    p.GroupSession.build = original


async def _setup(hass, provisioned=("20/1", "21/1", "22/1"), interface="auto"):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Flur",
        data={
            "group_id": 4660,
            "key_set_id": 4660,
            "epoch_key": "00" * 16,
            "group_name": "Flur",
            "provisioned": list(provisioned),
        },
        options={"members": ["20/1", "21/1", "22/1"], "interface": interface},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    calls = {name: async_mock_service_keep_group(hass, name) for name in ("turn_on", "turn_off")}
    return entry, calls


def async_mock_service_keep_group(hass, name):
    """Record calls to single lights, pass calls to the group on to the entity."""
    calls = []
    entity = hass.data["light"].get_entity(GROUP)

    async def handle(call):
        if call.data["entity_id"] == GROUP:
            await getattr(entity, f"async_{name}")(**{k: v for k, v in call.data.items() if k != "entity_id"})
        else:
            calls.append(dict(call.data))

    hass.services.async_register("light", name, handle)
    return calls


async def _call(hass, name, **data):
    await hass.services.async_call("light", name, {"entity_id": GROUP, **data}, blocking=True)


def _report(hass, on=True, skip=(), **attributes):
    for entity_id in ALL:
        if entity_id not in skip:
            hass.states.async_set(
                entity_id,
                "on" if on else "off",
                {"supported_color_modes": ["color_temp", "xy"], **(attributes if on else {})},
            )


async def _settle(hass):
    await asyncio.sleep(0.4)
    await hass.async_block_till_done()


def ct(kelvin):
    return p.command_color_temp(round(1_000_000 / kelvin))


def level(brightness, transition=0):
    return p.command_level(round(1 + brightness * 253 / 255), transition)


async def test_on_off(hass, client, sent, payloads):
    _, calls = await _setup(hass)
    await _call(hass, "turn_on")
    assert hass.states.get(GROUP).state == "on"  # shown at once
    await asyncio.sleep(0.05)
    _report(hass, brightness=200, color_temp_kelvin=2703)
    await _settle(hass)
    assert payloads == [p.command_on()]
    state = hass.states.get(GROUP)
    assert (state.attributes["brightness"], state.attributes["color_temp_kelvin"]) == (200, 2703)
    await _call(hass, "turn_off")
    await asyncio.sleep(0.05)
    _report(hass, on=False)
    await _settle(hass)
    assert payloads == [p.command_on(), p.command_off()]
    assert calls == {"turn_on": [], "turn_off": []}
    assert [(a, i) for _, a, i in sent] == [("ff35:40:fd00:0:0:0:100:1234", "eth9")] * 2


async def test_color_first_when_off(hass, client, sent, payloads):
    await _setup(hass)
    await _call(hass, "turn_on", color_temp_kelvin=4000)
    await asyncio.sleep(0.08)
    assert payloads == [ct(4000), p.command_on()]


async def test_transition(hass, client, sent, payloads):
    await _setup(hass)
    await _call(hass, "turn_on", brightness=100, transition=2)
    await asyncio.sleep(0.05)
    assert payloads == [level(100, 2)]


async def test_sent_twice(hass, client, sent, payloads, monkeypatch):
    monkeypatch.setattr(light, "SEND_AGAIN", True)
    await _setup(hass)
    await _call(hass, "turn_on", color_temp_kelvin=4000)
    await asyncio.sleep(0.12)
    assert payloads == [ct(4000), p.command_on()] * 2
    payloads.clear()
    await _call(hass, "turn_on", brightness=100, transition=1)
    await asyncio.sleep(0.1)
    assert payloads == [level(100, 1)]


async def test_newer_command_stops_the_repeat(hass, client, sent, payloads, monkeypatch):
    monkeypatch.setattr(light, "SEND_AGAIN", True)
    await _setup(hass)
    await _call(hass, "turn_on")
    await asyncio.sleep(0.005)
    await _call(hass, "turn_off")
    await asyncio.sleep(0.12)
    assert payloads == [p.command_on(), p.command_off(), p.command_off()]


async def test_slider_sends_only_newest(hass, client, sent, payloads):
    await _setup(hass)
    _report(hass, brightness=10)
    for value in (50, 60, 70, 80):
        await _call(hass, "turn_on", brightness=value)
        await asyncio.sleep(0.002)
    await asyncio.sleep(0.06)
    assert payloads == [level(50), level(80)]
    assert hass.states.get(GROUP).attributes["brightness"] == 80


async def test_missed_light_is_corrected(hass, client, sent):
    _, calls = await _setup(hass)
    await _call(hass, "turn_on", brightness=90)
    await asyncio.sleep(0.03)
    _report(hass, skip=["light.l21"], brightness=90)
    await _settle(hass)
    assert calls["turn_on"] == [{"entity_id": ["light.l21"], "brightness": 90}]


async def test_light_not_set_up_is_switched_directly(hass, client, sent, payloads):
    _, calls = await _setup(hass, provisioned=("20/1", "22/1"))
    await _call(hass, "turn_on", brightness=90)
    await asyncio.sleep(0.05)
    assert payloads == [level(90)]
    assert calls["turn_on"] == [{"entity_id": ["light.l21"], "brightness": 90}]


async def test_no_network_falls_back(hass, client, monkeypatch):
    monkeypatch.setattr("custom_components.matter_group_light.find_interface", lambda _: None)
    _report(hass)
    _, calls = await _setup(hass)
    await _call(hass, "turn_off")
    await _settle(hass)
    assert calls["turn_off"] == [{"entity_id": ALL}]


async def test_unavailable_lights(hass, client, sent):
    _, calls = await _setup(hass)
    for entity_id in ALL:
        hass.states.async_set(entity_id, "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(GROUP).state == "unavailable"


async def test_renamed_member(hass, client, sent):
    await _setup(hass)
    er.async_get(hass).async_update_entity("light.l20", new_entity_id="light.neu")
    await hass.async_block_till_done()
    assert "light.neu" in hass.states.get(GROUP).attributes["entity_id"]


async def test_counter_never_goes_back(hass, client, sent, hass_storage):
    entry, _ = await _setup(hass)
    await _call(hass, "turn_on")
    await _call(hass, "turn_off")
    await asyncio.sleep(0.1)
    counters = [int.from_bytes(packet[4:8], "little") for packet, _, _ in sent]
    assert counters == sorted(set(counters))
    reserved = hass_storage[f"{DOMAIN}.counter"]["data"]["reserved"]
    assert reserved > max(counters)
    hass.data.pop(sender.DATA_SENDER)
    again = await sender.async_get_sender(hass)
    assert again._counter >= reserved
