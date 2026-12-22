"""Whether this computer is on the network it reached the device on.

A command has one HomeNetwork. It goes with the command's SshConnection
(transport.ssh), copies of the connection share it, and everything that asks
where this computer is asks it:

  SAVED      as made: the router toward the device an earlier command saved
             (TC_LAN_ROUTER_MAC), or none
  CONFIRMED  confirm(), called when the device has just answered: this
             computer's networks and routers then. A router that was replaced
             since it was saved is among them, and a device reached through a
             router or a VPN counts as reached. What could not be read then (no
             network we count, no router's address) is no sign of a move later

It only ever reads this computer. The device keeps its address, so a computer
that lost its network, joined another one or woke up on another one is what a
change means. Another network can use the same addresses, and another host may
answer at the device's address there: only the router tells the two apart.
"""
from __future__ import annotations

import time
from time import monotonic
from dataclasses import dataclass, replace
from typing import Literal

from timecapsulesmb.checks.network import (
    IpNetwork,
    NetworkPlace,
    PlaceComparison,
    classify_network_link,
    compare_place,
    host_networks,
    local_lan_networks,
    read_network_place,
)
from timecapsulesmb.core.net import (
    endpoint_host,
    ipv4_literal,
    ipv6_literal,
    is_link_local_ipv6,
    resolve_host_ips,
    select_route_to_address,
)
from timecapsulesmb.transport.ssh import SshConnection


def device_addresses(host: str) -> tuple[IpNetwork, ...]:
    """The device's addresses, a name's looked up; () when it has none now."""
    try:
        return tuple(host_networks(host))
    except Exception:
        return ()


def _link_networks(host: str, place: NetworkPlace | None) -> tuple[IpNetwork, ...]:
    """What stands for a device at a link-local IPv6 address, which names an
    interface and no network: the networks this computer has there."""
    interface = host.strip("[]").partition("%")[2]
    if place is None or not interface:
        return ()
    return tuple(item.network for item in place.networks if item.interface == interface)


def sleep_offset() -> float:
    """Elapsed suspend time, independent of changes to the wall clock."""
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)) - monotonic()


@dataclass(frozen=True)
class Observation:
    place: NetworkPlace | None
    suspended: float

    def change(self, now: Observation) -> Literal["moved", "slept"] | None:
        """What happened to this computer since. A move is said first: it can
        wake up on another network."""
        if self.place is not None and now.place is not None:
            old, new = self.place.router_macs, now.place.router_macs
            before = {n.network for n in self.place.networks}
            after = {n.network for n in now.place.networks}
            if (old and new and old.isdisjoint(new)) or (before != after and before.isdisjoint(after)):
                return "moved"
        return "slept" if abs(now.suspended - self.suspended) > 1 else None


@dataclass
class HomeNetwork:
    """`router_mac`: this computer's router toward the device when it last
    reached it."""

    router_mac: str | None = None
    # From confirm(): where the device answered, its addresses (for a
    # link-local one, _link_networks), and what this computer had then.
    host: str | None = None
    device: tuple[IpNetwork, ...] = ()
    before: NetworkPlace | None = None

    airport_mac: str | None = None
    # Never replace the SSH name with the peer chosen by ACP.
    acp_peer: str | None = None

    def observe(self) -> Observation:
        return Observation(self.read(), sleep_offset())

    def accepts(self, mac: str | None, *, moved: bool = False) -> bool:
        """A replacement must identify itself. waMA is optional in place."""
        if moved:
            return self.airport_mac is not None and mac == self.airport_mac
        return not self.airport_mac or not mac or self.airport_mac == mac

    def accept_read(self, host: str, mac: str | None, started: Observation, *,
                    following: bool = False, peer: str | None = None) -> bool:
        """Only call with a successful, authenticated device reply."""
        now = self.observe()
        if started.change(now) is not None:
            return False
        moved = following or (self.before is not None and self.compare(now.place, host).verdict == "moved")
        if not self.accepts(mac, moved=moved):
            return False
        self.airport_mac = self.airport_mac or mac
        self.acp_peer = peer
        if moved or self.before is None:
            self._confirm(host, now.place)
        return True

    def confirm(self, host: str) -> None:
        """The device has just answered at `host`, so this is its network,
        whatever was saved."""
        self._confirm(host, self.read())

    def _confirm(self, host: str, place: NetworkPlace | None) -> None:
        self.host, self.before = endpoint_host(host), place
        self.device = device_addresses(self.host) or _link_networks(self.host, place)
        router = self.before.router_toward(self.device) if self.before is not None else None
        if router is not None and router.mac is not None:
            self.router_mac = router.mac

    def addresses(self, host: str) -> tuple[IpNetwork, ...]:
        """The device's addresses at `host`: those it was confirmed at, since
        a name may no longer have one, else looked up."""
        return self.device if self.host == endpoint_host(host) and self.device else device_addresses(endpoint_host(host))

    @property
    def shared(self) -> bool:
        """Whether the device answered on one of this computer's own networks.
        One reached through a router says nothing by them."""
        return self.before is not None and classify_network_link(
            self.device, [item.network for item in self.before.networks], source="home",
        ).verdict == "shared"

    @property
    def device_is_router(self) -> bool | None:
        """Whether the device was one of this computer's default routers, as a
        Time Capsule in router mode is: its restart takes this computer's
        whole connection. None when unknown, as for a link-local address."""
        if self.before is None or not self.before.routers or not self.device or is_link_local_ipv6(self.host or ""):
            return None
        return self.before.routes_through(self.device)

    def compare(self, now: NetworkPlace | None, host: str, *, unresolved: bool = False) -> PlaceComparison:
        """This computer's place `now` against home. Skip a failed name lookup."""
        host = endpoint_host(host)
        if now is not None and not now.networks and self._has_route(host, unresolved):
            # No network we count (read_network_place), but a way to the
            # device: a bridge with no router, or a cable with only
            # link-local addresses.
            return PlaceComparison("unknown", "no_lan_network", router_before=self.router_mac)
        device = self.addresses(host) if now is not None and now.networks and not unresolved else ()
        before = self.before
        through = before.routes_through(device) if before is not None else now is not None and now.routes_through(device)
        found = compare_place(
            now, device, router_mac=self.router_mac,
            known_router_macs=before.router_macs if before is not None else frozenset(),
            known_networks=[item.network for item in before.networks] if before is not None else None,
            device_is_router=through,
        )
        if found.verdict == "moved" and found.evidence == "router" and before is not None:
            router = before.router_toward(device)
            if router is None or router.mac is None:
                # The device answered with no router read, so nothing says the
                # saved one was still its router then.
                return replace(found, verdict="unknown", evidence="router_unread")
        if found.evidence == "subnet" and before is not None and not self.shared:
            # Reached through a router or a bridge: its address was never on
            # one of these networks. Only losing all of them is leaving.
            had, have = ({item.network for item in place.networks} for place in (before, now))
            if not had or had & have:
                return replace(found, verdict="unknown", evidence="not_shared")
        return found

    def _has_route(self, host: str, unresolved: bool) -> bool:
        """Whether this computer would send to the device at all. Keeps the
        interface on link-local IPv6 addresses, which `device` leaves out."""
        if ipv4_literal(host) or ipv6_literal(host):
            addresses = [host]
        elif self.host == host and self.device:
            addresses = [str(item.network_address) for item in self.device]
        else:
            addresses = [] if unresolved else resolve_host_ips(host)
        return any(select_route_to_address(address).state == "available" for address in addresses)

    @staticmethod
    def read() -> NetworkPlace | None:
        """This computer's networks and routers now, for compare()."""
        return read_network_place()

    def now(self, host: str) -> PlaceComparison:
        """Where this computer is now, with the device's address `host`."""
        return self.compare(self.read(), host)

    def joined(self) -> tuple[IpNetwork, ...] | None:
        """The networks this computer joined since confirm(), once it has
        addresses only on other networks than the device's: it left. None
        while it shares one; when it has nothing to compare (no address, or
        only link-local ones), which a restart's dropped link is; and when it
        is only on networks it already had, as a computer on the device's
        Ethernet and on another Wi-Fi network is once the restart drops the
        Ethernet link: it went nowhere, and the link comes back with the
        device."""
        try:
            local = [item.network for item in local_lan_networks()]
        except Exception:
            return None
        link = classify_network_link(self.device, local, source="home")
        if self.before is None or link.verdict != "separate":
            return None
        had = {item.network for item in self.before.networks}
        return tuple(network for network in link.compared()[0] if network not in had) or None


def home_of(connection: SshConnection) -> HomeNetwork:
    """The connection's HomeNetwork; one that knows nothing yet for a
    connection made without."""
    if connection.home is None:
        connection.home = HomeNetwork()
    return connection.home
