"""Matter Group Light: several Matter lights switched with one group command."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.matter.helpers import get_matter
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from . import protocol
from .const import (
    CONF_EPOCH_KEY,
    CONF_GROUP_ID,
    CONF_GROUP_NAME,
    CONF_INTERFACE,
    CONF_KEY_SET_ID,
    CONF_MEMBERS,
    CONF_PROVISIONED,
    DOMAIN,
    INTERFACE_AUTO,
    ISSUE_CLEANUP,
    ISSUE_NOT_SET_UP,
)
from .members import Member, entities_of, load_members
from .provision import Group, async_sync
from .sender import SOURCE_NODE_ID, GroupSender, async_get_sender, find_interface

PLATFORMS = [Platform.LIGHT]


@dataclass
class GroupRuntime:
    """Everything the light entity needs."""

    client: Any
    sender: GroupSender
    session: protocol.GroupSession
    entities: dict[Member, er.RegistryEntry]
    ready: set[Member]  # members that react to group commands
    interface: str | None

    async def async_send(self, hass: HomeAssistant, payload: bytes) -> None:
        """Send a group packet; OSError if there is no way to do so."""
        if self.interface is None:
            for node_id in sorted({node for node, _ in self.ready}):
                try:
                    addresses = await self.client.get_node_ip_addresses(node_id)
                except Exception:  # noqa: BLE001 - try the next light
                    continue
                self.interface = await hass.async_add_executor_job(find_interface, addresses)
                if self.interface:
                    break
            else:
                raise OSError("no network interface leads to the lights")
        await self.sender.async_send(self.session, self.interface, payload)


type GroupConfigEntry = ConfigEntry[GroupRuntime]


@callback
def matter_client(hass: HomeAssistant) -> Any | None:
    """The Matter client, None while the Matter integration is not running."""
    if not hass.config_entries.async_loaded_entries("matter"):
        return None
    client = get_matter(hass).matter_client
    return client if client.server_info else None


def group_of(entry: ConfigEntry) -> Group:
    """The group stored in a config entry."""
    return Group(
        entry.data[CONF_GROUP_ID],
        entry.data[CONF_KEY_SET_ID],
        bytes.fromhex(entry.data[CONF_EPOCH_KEY]),
        entry.data[CONF_GROUP_NAME],
    )


async def async_setup_entry(hass: HomeAssistant, entry: GroupConfigEntry) -> bool:
    """Set up one group."""
    if (client := matter_client(hass)) is None:
        raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="matter_not_running")
    members = load_members(entry.options[CONF_MEMBERS])
    entities = entities_of(hass, members)
    if not entities:
        raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="lights_missing")

    group = group_of(entry)
    interface = entry.options.get(CONF_INTERFACE, INTERFACE_AUTO)
    entry.runtime_data = GroupRuntime(
        client=client,
        sender=await async_get_sender(hass),
        session=protocol.GroupSession(
            epoch_key=group.epoch_key,
            fabric_id=client.server_info.fabric_id,
            compressed_fabric_id=client.server_info.compressed_fabric_id,
            group_id=group.group_id,
            source_node_id=SOURCE_NODE_ID,
        ),
        entities=entities,
        ready=members & load_members(entry.data[CONF_PROVISIONED]),
        interface=None if interface == INTERFACE_AUTO else interface,
    )
    _update_issue(hass, entry, members)

    watched = {registry_entry.entity_id for registry_entry in entities.values()}

    @callback
    def _registry_updated(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        data = event.data
        renamed = data["action"] == "update" and data.get("old_entity_id") in watched
        toggled = (
            data["action"] == "update" and data["entity_id"] in watched and "disabled_by" in data.get("changes", {})
        )
        if renamed or toggled or (data["action"] == "remove" and data["entity_id"] in watched):
            hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _registry_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


@callback
def _update_issue(hass: HomeAssistant, entry: GroupConfigEntry, members: set[Member]) -> None:
    missing = members - entry.runtime_data.ready
    issue_id = f"{ISSUE_NOT_SET_UP}_{entry.entry_id}"
    if not missing:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_NOT_SET_UP,
        translation_placeholders={"name": entry.title, "count": str(len(missing))},
    )


async def async_unload_entry(hass: HomeAssistant, entry: GroupConfigEntry) -> bool:
    """Unload one group."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Take key, membership and permission off the lights again."""
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_NOT_SET_UP}_{entry.entry_id}")
    held = load_members(entry.data[CONF_PROVISIONED])
    if not held:
        return
    client = matter_client(hass)
    left = held if client is None else (await async_sync(client, group_of(entry), set(), held))[0]
    if left:
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{ISSUE_CLEANUP}_{entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_CLEANUP,
            translation_placeholders={"name": entry.title, "count": str(len(left))},
        )
