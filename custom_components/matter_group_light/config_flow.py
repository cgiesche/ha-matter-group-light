"""Create and change groups in the UI."""

from __future__ import annotations

import asyncio
from typing import Any

import ifaddr

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er, selector

from . import group_of, matter_client
from .const import (
    CONF_EPOCH_KEY,
    CONF_GROUP_ID,
    CONF_GROUP_NAME,
    CONF_INTERFACE,
    CONF_KEY_SET_ID,
    CONF_LIGHTS,
    CONF_MEMBERS,
    CONF_PROVISIONED,
    DOMAIN,
    INTERFACE_AUTO,
)
from .members import Member, cached_attribute, dump_members, entities_of, load_members, member_of
from .provision import Group, ProvisionError, async_sync, new_group

try:
    import probatio as vol
except ImportError:  # Home Assistant versions that still use voluptuous
    import voluptuous as vol

CLUSTER_GROUPS = 4

LIGHTS_SELECTOR = selector.EntitySelector(
    selector.EntitySelectorConfig(
        filter=selector.EntityFilterSelectorConfig(integration="matter", domain="light"), multiple=True
    )
)

REASONS = {
    "de": {
        "no_free_slot": "kein freier Gruppenplatz, bitte dort eine andere Gruppe entfernen",
        "offline": "nicht erreichbar",
        "unexpected": "unerwartete Antwort, Details im Protokoll",
    },
    "en": {
        "no_free_slot": "no free group slot, please remove another group from it",
        "offline": "not reachable",
        "unexpected": "unexpected answer, see the log for details",
    },
}


class _SetUpLights:
    """Steps shared by creating and changing a group: write to the lights, report failures."""

    _group: Group
    _wanted: set[Member]
    _initial: set[Member] = frozenset()  # what the lights held before this dialog
    _held: set[Member] = frozenset()  # what they hold now
    _errors: dict[int, ProvisionError]
    _task: asyncio.Task[None] | None = None
    _finished = False

    async def _async_write(self) -> None:
        client = matter_client(self.hass)
        if client is None:
            self._errors = {node: ProvisionError("offline") for node, _ in self._wanted}
            return
        self._held, self._errors = await async_sync(client, self._group, self._wanted, set(self._held))

    async def async_step_provision(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Write to the lights while showing progress."""
        if self._task is None:
            self._task = self.hass.async_create_task(self._async_write(), "matter group setup")
        if not self._task.done():
            return self.async_show_progress(
                step_id="provision",
                progress_action="provision",
                description_placeholders={"count": str(len(self._wanted))},
                progress_task=self._task,
            )
        await self._task
        self._task = None
        return self.async_show_progress_done(next_step_id="failed" if self._errors else "finish")

    async def async_step_failed(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Some lights failed: try again or go on."""
        reasons = REASONS["de" if self.hass.config.language.startswith("de") else "en"]
        entities = entities_of(self.hass, self._wanted | set(self._held))
        lines = []
        for node_id, error in sorted(self._errors.items()):
            names = [
                self.hass.states.get(e.entity_id).name if self.hass.states.get(e.entity_id) else e.entity_id
                for (node, _), e in sorted(entities.items())
                if node == node_id
            ]
            lines.append(f"- {', '.join(names) or f'Matter {node_id}'}: {reasons[error.reason]}")
        options = ["retry"]
        if self._held & self._wanted:
            options.append("finish")
        return self.async_show_menu(
            step_id="failed", menu_options=options, description_placeholders={"lights": "\n".join(lines)}
        )

    async def async_step_retry(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Try again."""
        return await self.async_step_provision()

    @callback
    def async_remove(self) -> None:
        """Dialog closed. If it was not finished, undo what was written."""
        if self._finished or not hasattr(self, "_wanted"):
            return
        task, self._task = self._task, None

        async def undo() -> None:
            if task:  # let it finish, so the lights are in a known state
                await asyncio.wait([task])
            if set(self._held) != set(self._initial) and (client := matter_client(self.hass)):
                await async_sync(client, self._group, set(self._initial), set(self._held))

        self.hass.async_create_task(undo(), "matter group undo")

    def _parse_lights(self, entity_ids: list[str]) -> tuple[set[Member], dict[str, str]]:
        """Members for the chosen entities, or form errors."""
        client = matter_client(self.hass)
        registry = er.async_get(self.hass)
        members = {member_of(registry.async_get(entity_id)) for entity_id in entity_ids}
        if not members:
            return set(), {CONF_LIGHTS: "no_lights"}
        if None in members:
            return set(), {CONF_LIGHTS: "not_matter"}
        for node_id, endpoint in members:
            if CLUSTER_GROUPS not in (cached_attribute(client, node_id, f"{endpoint}/29/1") or []):
                return set(), {CONF_LIGHTS: "no_groups"}
        return members, {}


class MatterGroupLightConfigFlow(_SetUpLights, ConfigFlow, domain=DOMAIN):
    """Create a group."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Change a group."""
        return MatterGroupLightOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Name and lights."""
        if (client := matter_client(self.hass)) is None:
            return self.async_abort(reason="matter_not_running")
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            self._wanted, errors = self._parse_lights(user_input[CONF_LIGHTS])
            if not name:
                errors[CONF_NAME] = "no_name"
            if not errors:
                taken = {
                    entry.data[key]
                    for entry in self._async_current_entries()
                    for key in (CONF_GROUP_ID, CONF_KEY_SET_ID)
                }
                self._group = new_group(client, name, taken)
                return await self.async_step_provision()
        schema = vol.Schema(
            {vol.Required(CONF_NAME): selector.TextSelector(), vol.Required(CONF_LIGHTS): LIGHTS_SELECTOR}
        )
        return self.async_show_form(
            step_id="user", data_schema=self.add_suggested_values_to_schema(schema, user_input), errors=errors
        )

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Create the light."""
        self._finished = True
        return self.async_create_entry(
            title=self._group.name,
            data={
                CONF_GROUP_ID: self._group.group_id,
                CONF_KEY_SET_ID: self._group.key_set_id,
                CONF_EPOCH_KEY: self._group.epoch_key.hex(),
                CONF_GROUP_NAME: self._group.name,
                CONF_PROVISIONED: dump_members(self._held),
            },
            options={CONF_MEMBERS: dump_members(self._wanted), CONF_INTERFACE: INTERFACE_AUTO},
        )


class MatterGroupLightOptionsFlow(_SetUpLights, OptionsFlow):
    """Change lights or network interface. Saving also repairs lights that were reset."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Lights and network interface."""
        if matter_client(self.hass) is None:
            return self.async_abort(reason="matter_not_running")
        errors: dict[str, str] = {}
        if user_input is not None:
            wanted, errors = self._parse_lights(user_input[CONF_LIGHTS])
            if not errors:
                self._wanted = wanted
                self._interface = user_input[CONF_INTERFACE]
                self._group = group_of(self.config_entry)
                self._initial = self._held = load_members(self.config_entry.data[CONF_PROVISIONED])
                return await self.async_step_provision()

        adapters = await self.hass.async_add_executor_job(ifaddr.get_adapters)
        current = self.config_entry.options.get(CONF_INTERFACE, INTERFACE_AUTO)
        names = {a.name for a in adapters if any(ip.is_IPv6 for ip in a.ips)}
        names = {n for n in names if not n.startswith(("veth", "br-", "docker", "lo"))} | {current}
        schema = vol.Schema(
            {
                vol.Required(CONF_LIGHTS): LIGHTS_SELECTOR,
                vol.Required(CONF_INTERFACE): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[INTERFACE_AUTO, *sorted(names - {INTERFACE_AUTO})],
                        translation_key=CONF_INTERFACE,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        members = entities_of(self.hass, load_members(self.config_entry.options[CONF_MEMBERS]))
        values = user_input or {
            CONF_LIGHTS: [entry.entity_id for _, entry in sorted(members.items())],
            CONF_INTERFACE: current,
        }
        return self.async_show_form(
            step_id="init", data_schema=self.add_suggested_values_to_schema(schema, values), errors=errors
        )

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Save and reload."""
        self._finished = True
        entry = self.config_entry
        options = {CONF_MEMBERS: dump_members(self._wanted), CONF_INTERFACE: self._interface}
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PROVISIONED: dump_members(self._held)}, options=options
        )
        self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(data=options)
