"""Mapping between light entities and Matter endpoints."""

from __future__ import annotations

from collections.abc import Iterable
import re
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

_UNIQUE_ID = re.compile(r"^[0-9A-F]{16}-([0-9A-F]{16})-(?:MatterNodeDevice|\d+)-(\d+)-MatterLight-")

# A member is (node id, endpoint id), stored as "node/endpoint".
type Member = tuple[int, int]


def dump_members(members: Iterable[Member]) -> list[str]:
    """Members as sorted strings for the config entry."""
    return [f"{node}/{endpoint}" for node, endpoint in sorted(members)]


def load_members(values: Iterable[str]) -> set[Member]:
    """Members from the config entry."""
    return {(int(node), int(endpoint)) for node, endpoint in (v.split("/") for v in values)}


def endpoints_by_node(members: Iterable[Member]) -> dict[int, set[int]]:
    """Group members by node."""
    result: dict[int, set[int]] = {}
    for node, endpoint in members:
        result.setdefault(node, set()).add(endpoint)
    return result


@callback
def member_of(entry: er.RegistryEntry | None) -> Member | None:
    """The Matter endpoint behind a registry entry, None if it is no Matter light."""
    if entry is None or entry.platform != "matter" or entry.domain != "light":
        return None
    match = _UNIQUE_ID.match(entry.unique_id)
    return (int(match[1], 16), int(match[2])) if match else None


@callback
def entities_of(hass: HomeAssistant, members: set[Member]) -> dict[Member, er.RegistryEntry]:
    """Enabled light entities of the given members."""
    result = {}
    for entry in er.async_get(hass).entities.values():
        if entry.disabled_by is None and (member := member_of(entry)) in members:
            result[member] = entry
    return result


def cached_attribute(client: Any, node_id: int, path: str) -> Any:
    """An attribute from the Matter client's node cache."""
    for node in client.get_nodes():
        if node.node_id == node_id:
            return node.node_data.attributes.get(path)
    return None
