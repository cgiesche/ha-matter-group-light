"""Sends group packets. One sender is shared by all groups.

Lights remember the last message counter per sending node, across all groups, so
there is one counter for everything. It is also kept when a group is deleted.
"""

from __future__ import annotations

import asyncio
import socket
import time

import ifaddr

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey

from . import protocol
from .const import DOMAIN

SOURCE_NODE_ID = 990005
# A second group packet right after the first is often dropped for all lights at
# once (measured with an SLZB-MR1U border router: 50-250 ms unreliable, 300 ms fine).
PACKET_GAP = 0.35
COUNTER_RESERVE = 1000
COUNTER_EPOCH = 1_767_225_600  # 2026-01-01

DATA_SENDER: HassKey[asyncio.Future[GroupSender]] = HassKey(DOMAIN)


async def async_get_sender(hass: HomeAssistant) -> GroupSender:
    """The shared sender, created on first use."""
    if (future := hass.data.get(DATA_SENDER)) is None:
        future = hass.data[DATA_SENDER] = hass.loop.create_future()
        try:
            sender = GroupSender(hass)
            await sender.async_load()
        except BaseException as err:
            hass.data.pop(DATA_SENDER)
            future.set_exception(err)
            future.exception()  # mark as retrieved
            raise
        future.set_result(sender)
    return await asyncio.shield(future)


def find_interface(addresses: list[str]) -> str | None:
    """Network interface the system uses to reach one of the addresses."""
    own = {ip.ip[0]: adapter.name for adapter in ifaddr.get_adapters() for ip in adapter.ips if ip.is_IPv6}
    for address in addresses:
        if ":" not in address or address.lower().startswith("fe80"):
            continue
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
            try:
                sock.connect((address, protocol.MATTER_PORT))
            except OSError:
                continue
            if name := own.get(sock.getsockname()[0]):
                return name
    return None


class GroupSender:
    """Message counter, packet spacing and socket."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._loop = hass.loop
        self._store: Store[dict[str, int]] = Store(hass, 1, f"{DOMAIN}.counter")
        self._lock = asyncio.Lock()
        self._counter = 0
        self._reserved = 0
        self._last_sent = 0.0

    async def async_load(self) -> None:
        """Continue above every counter used before, even if the store was lost."""
        stored = ((await self._store.async_load()) or {}).get("reserved", 0)
        self._counter = max(stored, int(time.time()) - COUNTER_EPOCH)
        await self._async_reserve()

    async def _async_reserve(self) -> None:
        self._reserved = self._counter + COUNTER_RESERVE
        await self._store.async_save({"reserved": self._reserved})

    async def async_wait_ready(self) -> None:
        """Wait until the next packet may be sent."""
        await asyncio.sleep(max(0, self._last_sent + PACKET_GAP - self._loop.time()))

    async def async_send(self, session: protocol.GroupSession, interface: str, payload: bytes) -> None:
        """Send one packet to the group's multicast address."""
        async with self._lock:
            await self.async_wait_ready()
            if self._counter >= self._reserved:
                await self._async_reserve()
            packet = session.build(self._counter, payload)
            self._counter += 1
            self._transmit(packet, session.multicast_address, interface)
            self._last_sent = self._loop.time()

    @staticmethod
    def _transmit(packet: bytes, address: str, interface: str) -> None:
        index = socket.if_nametoindex(interface)
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, index)
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 64)
            sock.sendto(packet, (address, protocol.MATTER_PORT, 0, index))
