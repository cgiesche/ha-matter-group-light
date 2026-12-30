"""Writes group key, membership and permission to Matter lights, and removes them.

Everything a light holds for *other* groups, controllers or tools is read first
and written back unchanged. The access list is only written if this controller's
own administrator entry is in it, so it can never lock Home Assistant out.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import secrets
from typing import Any

from .members import Member, endpoints_by_node

_LOGGER = logging.getLogger(__name__)

PATH_ACL = "0/31/0"
PATH_ACL_MAX = "0/31/4"
PATH_FABRIC_INDEX = "0/62/5"
PATH_KEY_MAP = "0/63/0"

ADMINISTER, OPERATE = 5, 3
AUTH_CASE, AUTH_GROUP = 2, 3
FABRIC = "254"

STATUS_DUPLICATE = 0x8A
STATUS_NOT_FOUND = 0x8B
NODE_TIMEOUT = 45
PARALLEL_NODES = 2
# Group names are limited to 16 bytes (not characters) on the device.
MAX_NAME_BYTES = 16

ERROR_FULL = "no_free_slot"
ERROR_OFFLINE = "offline"
ERROR_UNEXPECTED = "unexpected"


class ProvisionError(Exception):
    """A light could not be set up."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason


@dataclass(frozen=True)
class Group:
    """What identifies a group on the lights."""

    group_id: int
    key_set_id: int
    epoch_key: bytes
    name: str


def device_name(name: str) -> str:
    """Name cut to 16 bytes without splitting a character."""
    return name.encode()[:MAX_NAME_BYTES].decode(errors="ignore")


def new_group(client: Any, name: str, taken: set[int]) -> Group:
    """A group with a fresh key and an id no known device uses."""
    used = set(taken)
    for node in client.get_nodes():
        for entry in node.node_data.attributes.get(PATH_KEY_MAP) or []:
            used |= {_field(entry, 1), _field(entry, 2)}
    while (number := 0x1000 + secrets.randbelow(0xE000)) in used:
        pass
    return Group(number, number, secrets.token_bytes(16), name)


def _field(entry: dict[str, Any], tag: int) -> Any:
    return entry.get(str(tag))


async def async_sync(
    client: Any, group: Group, wanted: set[Member], held: set[Member]
) -> tuple[set[Member], dict[int, ProvisionError]]:
    """Bring all lights from ``held`` to ``wanted``.

    Returns the members holding the group afterwards and the errors per node.
    Wanted members are always written again, which also repairs reset lights.
    """
    want, have = endpoints_by_node(wanted), endpoints_by_node(held)
    result: set[Member] = set()
    errors: dict[int, ProvisionError] = {}
    limit = asyncio.Semaphore(PARALLEL_NODES)

    async def sync(node_id: int) -> None:
        target, before = want.get(node_id, set()), have.get(node_id, set())
        async with limit:
            try:
                async with asyncio.timeout(NODE_TIMEOUT):
                    await async_sync_node(client, group, node_id, target, before)
            except Exception as err:  # noqa: BLE001 - reported per light
                errors[node_id] = _as_provision_error(err)
                _LOGGER.warning("Group %s on Matter node %s: %r", group.group_id, node_id, err)
                target = before
        result.update((node_id, endpoint) for endpoint in target)

    await asyncio.gather(*(sync(node_id) for node_id in sorted(want.keys() | have.keys())))
    return result, errors


def _as_provision_error(err: Exception) -> ProvisionError:
    if isinstance(err, ProvisionError):
        return err
    text = f"{type(err).__name__} {err}".lower()
    if "exhausted" in text or "0x89" in text or "code 137" in text:
        return ProvisionError(ERROR_FULL, str(err))
    if isinstance(err, TimeoutError) or "notready" in text or "not (yet) available" in text or "timeout" in text:
        return ProvisionError(ERROR_OFFLINE, str(err))
    return ProvisionError(ERROR_UNEXPECTED, str(err))


async def async_sync_node(client: Any, group: Group, node_id: int, wanted: set[int], held: set[int]) -> None:
    """Make exactly the ``wanted`` endpoints of one node members of the group."""
    from chip.clusters import Objects as clusters  # noqa: PLC0415 - slow import

    groups, keys = clusters.Groups.Commands, clusters.GroupKeyManagement.Commands
    state = await client.read_attribute(node_id, [PATH_ACL, PATH_ACL_MAX, PATH_FABRIC_INDEX, PATH_KEY_MAP])
    fabric = state.get(PATH_FABRIC_INDEX)
    if not fabric:
        raise ProvisionError(ERROR_UNEXPECTED, "fabric index unknown")
    acl = _new_acl(state, fabric, group.group_id, wanted)

    if not wanted:
        # Permission first: from then on the light ignores the group.
        await _write_acl(client, node_id, state, fabric, acl)
        for endpoint in held:
            await _group_command(client, node_id, endpoint, groups.RemoveGroup(groupID=group.group_id))
        await _write_key_map(client, node_id, state, fabric, group, present=False)
        await _remove_key_set(client, node_id, keys.KeySetRemove(groupKeySetID=group.key_set_id))
        return

    await client.send_device_command(node_id, 0, _key_set_write(clusters, group))
    await _write_key_map(client, node_id, state, fabric, group, present=True)
    for endpoint in wanted:
        await _group_command(
            client, node_id, endpoint, groups.AddGroup(groupID=group.group_id, groupName=device_name(group.name))
        )
    for endpoint in held - wanted:
        await _group_command(client, node_id, endpoint, groups.RemoveGroup(groupID=group.group_id))
    await _write_acl(client, node_id, state, fabric, acl)


def _key_set_write(clusters: Any, group: Group) -> Any:
    from chip.clusters.Types import NullValue  # noqa: PLC0415

    return clusters.GroupKeyManagement.Commands.KeySetWrite(
        groupKeySet=clusters.GroupKeyManagement.Structs.GroupKeySetStruct(
            groupKeySetID=group.key_set_id,
            groupKeySecurityPolicy=clusters.GroupKeyManagement.Enums.GroupKeySecurityPolicyEnum.kTrustFirst,
            epochKey0=group.epoch_key,
            epochStartTime0=1,
            epochKey1=NullValue,
            epochStartTime1=NullValue,
            epochKey2=NullValue,
            epochStartTime2=NullValue,
        )
    )


async def _group_command(client: Any, node_id: int, endpoint: int, command: Any) -> None:
    response = await client.send_device_command(node_id, endpoint, command)
    status = response.get("status") if isinstance(response, dict) else getattr(response, "status", None)
    if status in (None, 0, STATUS_DUPLICATE, STATUS_NOT_FOUND):
        return
    reason = ERROR_FULL if status == 0x89 else ERROR_UNEXPECTED
    raise ProvisionError(reason, f"{type(command).__name__} answered status {status}")


async def _remove_key_set(client: Any, node_id: int, command: Any) -> None:
    try:
        await client.send_device_command(node_id, 0, command)
    except Exception as err:  # noqa: BLE001
        text = str(err).lower().replace("_", " ")
        if "not found" not in text and "notfound" not in text and "0x8b" not in text and "code 139" not in text:
            raise


def _own(entries: list[dict[str, Any]] | None, fabric: int) -> list[dict[str, Any]]:
    """Entries of our controller; other controllers' are invisible to writes."""
    return [entry for entry in entries or [] if entry.get(FABRIC) == fabric]


async def _write_key_map(
    client: Any, node_id: int, state: dict[str, Any], fabric: int, group: Group, *, present: bool
) -> None:
    def pairs(entries: list[dict[str, Any]] | None) -> list[tuple[int, int]]:
        return [(_field(e, 1), _field(e, 2)) for e in _own(entries, fabric)]

    before = pairs(state.get(PATH_KEY_MAP))
    after = [pair for pair in before if pair[0] != group.group_id]
    if present:
        after.append((group.group_id, group.key_set_id))
    if sorted(after) == sorted(before):
        return
    _check_write(
        await client.write_attribute(
            node_id, PATH_KEY_MAP, [{"1": group_id, "2": key_set, FABRIC: fabric} for group_id, key_set in after]
        )
    )
    now = pairs((await client.read_attribute(node_id, PATH_KEY_MAP)).get(PATH_KEY_MAP))
    if sorted(now) != sorted(after):
        raise ProvisionError(ERROR_UNEXPECTED, "group key map was not stored")


def _normal_acl(entry: dict[str, Any]) -> dict[str, Any]:
    targets = _field(entry, 4)
    return {
        "privilege": _field(entry, 1),
        "authMode": _field(entry, 2),
        "subjects": _field(entry, 3),
        "targets": None
        if targets is None
        else [{"cluster": _field(t, 0), "endpoint": _field(t, 1), "deviceType": _field(t, 2)} for t in targets],
    }


def _is_admin(entry: dict[str, Any]) -> bool:
    return entry["privilege"] == ADMINISTER and entry["authMode"] == AUTH_CASE and bool(entry["subjects"])


def _new_acl(state: dict[str, Any], fabric: int, group_id: int, wanted: set[int]) -> list[dict[str, Any]]:
    current = [_normal_acl(entry) for entry in _own(state.get(PATH_ACL), fabric)]
    if not any(_is_admin(entry) for entry in current):
        raise ProvisionError(ERROR_UNEXPECTED, "administrator entry not found, access list left alone")
    result = [e for e in current if not (e["authMode"] == AUTH_GROUP and e["subjects"] == [group_id])]
    if wanted:
        result.append(
            {
                "privilege": OPERATE,
                "authMode": AUTH_GROUP,
                "subjects": [group_id],
                "targets": [{"cluster": None, "endpoint": e, "deviceType": None} for e in sorted(wanted)],
            }
        )
        if len(result) > (state.get(PATH_ACL_MAX) or 4):
            raise ProvisionError(ERROR_FULL, "access list is full")
    return result


async def _write_acl(
    client: Any, node_id: int, state: dict[str, Any], fabric: int, wanted: list[dict[str, Any]]
) -> None:
    if [_normal_acl(entry) for entry in _own(state.get(PATH_ACL), fabric)] == wanted:
        return
    _check_write(
        await client.send_command(
            "set_acl_entry", node_id=node_id, entry=[{**entry, "fabricIndex": fabric} for entry in wanted]
        )
    )
    now = _own((await client.read_attribute(node_id, PATH_ACL)).get(PATH_ACL), fabric)
    if [_normal_acl(entry) for entry in now] != wanted:
        raise ProvisionError(ERROR_UNEXPECTED, "access list was not stored")


def _check_write(result: Any) -> None:
    for item in result if isinstance(result, list) else []:
        status = item.get("Status", item.get("status")) if isinstance(item, dict) else getattr(item, "Status", None)
        if status:
            raise ProvisionError(ERROR_FULL if status == 0x89 else ERROR_UNEXPECTED, f"write answered status {status}")
