"""The group as one light.

Group commands are not acknowledged. After each change the members are compared
with the requested state and any that missed it are corrected one by one.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from . import GroupConfigEntry, protocol
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

VERIFY_DELAY = 2.5
# About one group packet in 20 gets lost (measured), so each is sent twice.
SEND_AGAIN = True
BRIGHTNESS_TOLERANCE = 3
MIRED_TOLERANCE = 6


async def async_setup_entry(
    hass: HomeAssistant, entry: GroupConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the group light."""
    async_add_entities([MatterGroupLight(entry)])


def _mireds(kelvin: float) -> int:
    return round(1_000_000 / kelvin)


class MatterGroupLight(LightEntity):
    """A Matter group as one light."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = LightEntityFeature.TRANSITION

    def __init__(self, entry: GroupConfigEntry) -> None:
        runtime = self._runtime = entry.runtime_data
        entities = sorted(runtime.entities.items(), key=lambda item: item[1].entity_id)
        self._members = [registry_entry.entity_id for _, registry_entry in entities]
        # Lights the group could not be written to are switched one by one.
        self._single = [registry_entry.entity_id for member, registry_entry in entities if member not in runtime.ready]
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title, entry_type=DeviceEntryType.SERVICE
        )
        self._attr_extra_state_attributes = {ATTR_ENTITY_ID: self._members}
        self._set_color_mode([registry_entry.capabilities or {} for _, registry_entry in entities])

        # Not sent yet, newest value wins.
        self._pending: dict[str, Any] | None = None
        # Requested, shown until the members were checked against it.
        self._target: dict[str, Any] | None = None
        self._worker: asyncio.Task | None = None
        self._cancel_verify = None

    def _set_color_mode(self, capabilities: list[dict[str, Any]]) -> None:
        """The best mode any member has, within the range all of them share."""
        warm = [c for c in capabilities if ColorMode.COLOR_TEMP in c.get("supported_color_modes", ())]
        if warm:
            mode = ColorMode.COLOR_TEMP
            low = max(c["min_color_temp_kelvin"] for c in warm)
            high = min(c["max_color_temp_kelvin"] for c in warm)
            if low < high:
                self._attr_min_color_temp_kelvin, self._attr_max_color_temp_kelvin = low, high
        elif any(set(c.get("supported_color_modes", ())) - {ColorMode.ONOFF} for c in capabilities):
            mode = ColorMode.BRIGHTNESS
        else:
            mode = ColorMode.ONOFF
        self._attr_color_mode = mode
        self._attr_supported_color_modes = {mode}

    async def async_added_to_hass(self) -> None:
        """Follow the members."""
        self.async_on_remove(
            async_track_state_change_event(self.hass, self._members, self._async_member_changed)
        )
        self._refresh()

    async def async_will_remove_from_hass(self) -> None:
        """Stop timers and the send task."""
        self._stop_verify()
        if self._worker:
            self._worker.cancel()

    @callback
    def _async_member_changed(self, _event) -> None:
        self._refresh()
        self.async_write_ha_state()

    def _states(self):
        states = (self.hass.states.get(entity_id) for entity_id in self._members)
        return [s for s in states if s and s.state in (STATE_ON, STATE_OFF)]

    @callback
    def _refresh(self) -> None:
        """Mean of the members, overridden by what was just requested."""
        states = self._states()
        self._attr_available = bool(states)
        lit = [s for s in states if s.state == STATE_ON]
        self._attr_is_on = bool(lit)

        def mean(attribute: str) -> int | None:
            values = [s.attributes[attribute] for s in lit if s.attributes.get(attribute) is not None]
            return round(sum(values) / len(values)) if values else None

        self._attr_brightness = mean(ATTR_BRIGHTNESS)
        self._attr_color_temp_kelvin = mean(ATTR_COLOR_TEMP_KELVIN)
        if self._target:
            self._attr_is_on = self._target["on"]
            self._attr_brightness = self._target.get(ATTR_BRIGHTNESS, self._attr_brightness)
            self._attr_color_temp_kelvin = self._target.get(ATTR_COLOR_TEMP_KELVIN, self._attr_color_temp_kelvin)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch on, dim or change the colour temperature."""
        wanted = {
            key: kwargs[key]
            for key in (ATTR_BRIGHTNESS, ATTR_COLOR_TEMP_KELVIN, ATTR_TRANSITION)
            if kwargs.get(key) is not None
        }
        self._request({"on": True, **wanted})

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch off."""
        self._request({"on": False})

    @callback
    def _request(self, wanted: dict[str, Any]) -> None:
        def merge(old: dict[str, Any] | None) -> dict[str, Any]:
            return {**old, **wanted} if old and old["on"] and wanted["on"] else dict(wanted)

        self._stop_verify()
        self._pending = merge(self._pending)
        self._target = merge(self._target)
        self._refresh()
        self.async_write_ha_state()
        if self._worker is None or self._worker.done():
            self._worker = self.hass.async_create_background_task(self._async_work(), "matter group light")

    def _packets(self, wanted: dict[str, Any]) -> list[bytes]:
        if not wanted["on"]:
            return [protocol.command_off()]
        transition = wanted.get(ATTR_TRANSITION, 0)
        packets = []
        # Colour first: it also applies while off, so the lights come on right.
        if ATTR_COLOR_TEMP_KELVIN in wanted:
            packets.append(protocol.command_color_temp(_mireds(wanted[ATTR_COLOR_TEMP_KELVIN]), transition))
        if ATTR_BRIGHTNESS in wanted:
            level = round(1 + wanted[ATTR_BRIGHTNESS] * 253 / 255)
            packets.append(protocol.command_level(level, transition))
        elif not packets or any(s.state == STATE_OFF for s in self._states()):
            packets.append(protocol.command_on())
        return packets

    async def _async_work(self) -> None:
        """Send whatever is pending."""
        again: list[bytes] = []
        while self._pending or again:
            # Wait first, then take the newest value (slider moves).
            await self._runtime.sender.async_wait_ready()
            if not self._pending:
                again = again if await self._async_send(again[:1]) else []
                again = again[1:]
                continue
            wanted, self._pending = self._pending, None
            packets = self._packets(wanted)
            # Not with a transition: that would start over.
            again = packets if SEND_AGAIN and self._runtime.ready and not wanted.get(ATTR_TRANSITION) else []
            sending = [self._async_send(packets)] if self._runtime.ready else []
            if self._single:
                sending.append(self._async_call(self._single, wanted))
            if False in await asyncio.gather(*sending):
                self._pending = None
                await self._async_verify()
                return
        delay = VERIFY_DELAY + (self._target or {}).get(ATTR_TRANSITION, 0)
        self._cancel_verify = async_call_later(self.hass, delay, self._async_verify)

    async def _async_send(self, packets: list[bytes]) -> bool:
        try:
            for packet in packets:
                await self._runtime.async_send(self.hass, packet)
        except OSError as err:
            _LOGGER.warning("Group command could not be sent, switching the lights one by one: %s", err)
            return False
        return True

    async def _async_call(self, entity_ids: list[str], wanted: dict[str, Any]) -> None:
        """Normal, acknowledged commands through the Matter integration."""
        try:
            await self.hass.services.async_call(
                "light",
                "turn_on" if wanted["on"] else "turn_off",
                {ATTR_ENTITY_ID: entity_ids, **{key: value for key, value in wanted.items() if key != "on"}},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001 - keep the group usable
            _LOGGER.warning("Could not switch %s: %s", ", ".join(entity_ids), err)

    @callback
    def _stop_verify(self) -> None:
        if self._cancel_verify:
            self._cancel_verify()
            self._cancel_verify = None

    @staticmethod
    def _matches(state, target: dict[str, Any]) -> bool:
        if (state.state == STATE_ON) != target["on"]:
            return False
        modes = set(state.attributes.get("supported_color_modes") or ())
        if ATTR_BRIGHTNESS in target and modes != {ColorMode.ONOFF}:
            value = state.attributes.get(ATTR_BRIGHTNESS)
            if value is None or abs(value - target[ATTR_BRIGHTNESS]) > BRIGHTNESS_TOLERANCE:
                return False
        if ATTR_COLOR_TEMP_KELVIN in target and ColorMode.COLOR_TEMP in modes:
            value = state.attributes.get(ATTR_COLOR_TEMP_KELVIN)
            if value is None or abs(_mireds(value) - _mireds(target[ATTR_COLOR_TEMP_KELVIN])) > MIRED_TOLERANCE:
                return False
        return True

    async def _async_verify(self, _now=None) -> None:
        """Correct members that missed the group command."""
        self._cancel_verify = None
        target = self._target
        if target is None:
            return
        missed = [s.entity_id for s in self._states() if not self._matches(s, target)]
        if missed:
            _LOGGER.info("Correcting %d of %d lights: %s", len(missed), len(self._members), ", ".join(missed))
            await self._async_call(missed, {k: v for k, v in target.items() if k != ATTR_TRANSITION})
        if self._target is target:  # no newer command meanwhile
            self._target = None
            self._refresh()
            self.async_write_ha_state()
