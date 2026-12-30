"""Simulated Matter lights that behave like the real ones where it matters."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockModule, mock_integration

from custom_components.matter_group_light import light, sender

FABRIC = 2
ADMIN = {"1": 5, "2": 2, "3": [112233], "4": None, "254": FABRIC}
FOREIGN = {"254": 1}  # what a light shows of another controller's entry
CAPS = {"supported_color_modes": ["color_temp", "xy"], "min_color_temp_kelvin": 2202, "max_color_temp_kelvin": 6535}


class FakeLight:
    """One node with a light on endpoint 1."""

    def __init__(self, node_id: int) -> None:
        self.node_id = node_id
        self.online = True
        self.key_sets = {0}
        self.names: list[str] = []
        self.members: set[tuple[int, int]] = set()
        self.node_data = SimpleNamespace(
            attributes={
                "0/31/0": [dict(FOREIGN), dict(ADMIN)],
                "0/31/4": 4,
                "0/62/5": FABRIC,
                "0/63/0": [],
                "1/29/1": [3, 4, 6, 8, 29, 768],
            }
        )

    @property
    def attributes(self) -> dict:
        return self.node_data.attributes


class FakeClient:
    """The part of the Matter client that is used."""

    server_info = SimpleNamespace(fabric_id=1, compressed_fabric_id=0x1122334455667788)

    def __init__(self, lights: list[FakeLight]) -> None:
        self.lights = {light.node_id: light for light in lights}

    def get_nodes(self) -> list[FakeLight]:
        return list(self.lights.values())

    def _node(self, node_id: int) -> FakeLight:
        node = self.lights[node_id]
        if not node.online:
            raise RuntimeError(f"Node {node_id} is not (yet) available.")
        return node

    async def get_node_ip_addresses(self, node_id: int) -> list[str]:
        return ["fd00::1"]

    async def read_attribute(self, node_id: int, paths) -> dict:
        node = self._node(node_id)
        return {p: node.attributes[p] for p in ([paths] if isinstance(paths, str) else paths)}

    async def write_attribute(self, node_id: int, path: str, value: list) -> list:
        assert path == "0/63/0"
        self._node(node_id).attributes[path] = value
        return [{"Status": 0}]

    async def send_command(self, command: str, *, node_id: int, entry: list) -> list:
        assert command == "set_acl_entry"
        node = self._node(node_id)
        assert any(e["privilege"] == 5 for e in entry), "would lock us out"
        assert len(entry) <= node.attributes["0/31/4"]
        node.attributes["0/31/0"] = [dict(FOREIGN)] + [
            {
                "1": e["privilege"],
                "2": e["authMode"],
                "3": e["subjects"],
                "4": e["targets"]
                and [{"0": t["cluster"], "1": t["endpoint"], "2": t["deviceType"]} for t in e["targets"]],
                "254": e["fabricIndex"],
            }
            for e in entry
        ]
        return [{"Status": 0}]

    async def send_device_command(self, node_id: int, endpoint: int, command):
        node, name = self._node(node_id), type(command).__name__
        if name == "KeySetWrite":
            key_set = command.groupKeySet.groupKeySetID
            if key_set not in node.key_sets and len(node.key_sets) >= 3:
                raise RuntimeError("Resource exhausted (code 137)")
            node.key_sets.add(key_set)
        elif name == "KeySetRemove":
            node.key_sets.discard(command.groupKeySetID)
        elif name == "AddGroup":
            if len(command.groupName.encode()) > 16:
                return {"status": 0x87}
            if not any(e["1"] == command.groupID for e in node.attributes["0/63/0"]):
                return {"status": 0x7E}
            node.names.append(command.groupName)
            node.members.add((command.groupID, endpoint))
            return {"status": 0}
        elif name == "RemoveGroup":
            node.members.discard((command.groupID, endpoint))
            return {"status": 0}
        return None


def is_clean(node: FakeLight) -> bool:
    """Nothing of us left on a light."""
    return (
        node.attributes["0/31/0"] == [FOREIGN, ADMIN]
        and node.attributes["0/63/0"] == []
        and node.key_sets == {0}
        and not node.members
    )


def is_member(node: FakeLight, group_id: int) -> bool:
    """Key, mapping, membership and permission are all there."""
    acl = {"1": 3, "2": 3, "3": [group_id], "4": [{"0": None, "1": 1, "2": None}], "254": FABRIC}
    return (
        (group_id, 1) in node.members
        and group_id in node.key_sets
        and {"1": group_id, "2": group_id, "254": FABRIC} in node.attributes["0/63/0"]
        and ADMIN in node.attributes["0/31/0"]
        and acl in node.attributes["0/31/0"]
    )


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    with (
        patch.object(light, "VERIFY_DELAY", 0.1),
        patch.object(light, "SEND_AGAIN", False),
        patch.object(sender, "PACKET_GAP", 0.02),
    ):
        yield


@pytest.fixture
def lights() -> list[FakeLight]:
    return [FakeLight(20), FakeLight(21), FakeLight(22)]


@pytest.fixture
def client(hass, lights) -> FakeClient:
    """Matter integration with three lights."""
    mock_integration(hass, MockModule("matter"))
    fake = FakeClient(lights)
    entry = MockConfigEntry(domain="matter", state=ConfigEntryState.LOADED)
    entry.runtime_data = SimpleNamespace(adapter=SimpleNamespace(matter_client=fake))
    entry.add_to_hass(hass)
    for node in lights:
        registered = er.async_get(hass).async_get_or_create(
            "light",
            "matter",
            f"1122334455667788-{node.node_id:016X}-MatterNodeDevice-1-MatterLight-6-0",
            config_entry=entry,
            capabilities=CAPS,
        )
        er.async_get(hass).async_update_entity(registered.entity_id, new_entity_id=f"light.l{node.node_id}")
        hass.states.async_set(f"light.l{node.node_id}", "off", {"supported_color_modes": ["color_temp", "xy"]})
    return fake


@pytest.fixture
def sent():
    """Captured packets instead of network traffic."""
    packets: list[tuple[bytes, str, str]] = []
    with (
        patch.object(sender.GroupSender, "_transmit", side_effect=lambda *a: packets.append(a)),
        patch("custom_components.matter_group_light.find_interface", return_value="eth9"),
    ):
        yield packets
