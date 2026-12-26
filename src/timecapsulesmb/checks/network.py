from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal, Union

from timecapsulesmb.checks.models import CheckResult
from timecapsulesmb.core.config import AppConfig
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.net import (
    endpoint_host,
    ipv4_literal,
    ipv6_literal,
    ipv6_scope_index,
    is_link_local_ipv6,
    resolve_host_ips,
)
from timecapsulesmb.transport.errors import (
    SshAlgorithmNegotiationError,
    SshAuthenticationError,
    SshCannotForkError,
    SshClientError,
    SshLocalNetworkFilteredError,
    TransportError,
)
from timecapsulesmb.transport.local import (
    Router,
    lan_routers,
    normalize_hardware_address,
    tcp_connect_error,
)


def _adapter_ip_text(value: object) -> str | None:
    scope = ""
    if isinstance(value, tuple):
        if len(value) >= 3 and value[2]:
            scope = str(value[2])
        value = value[0] if value else ""
    if not isinstance(value, str):
        return None
    if "%" in value:
        value, explicit_scope = value.split("%", 1)
        scope = explicit_scope or scope
    try:
        parsed = ipaddress.ip_address(value)
    except ValueError:
        return None
    if parsed.version == 6 and parsed.is_link_local and scope:
        return f"{parsed}%{scope}"
    return str(parsed)


def local_interface_addresses() -> tuple[str, ...]:
    try:
        import ifaddr
        adapters = ifaddr.get_adapters()
    except Exception:
        return ()

    addresses: list[str] = []
    for adapter in adapters:
        adapter_name = str(getattr(adapter, "name", "") or getattr(adapter, "nice_name", ""))
        if adapter_name in {"lo", "lo0"}:
            continue
        for adapter_ip in getattr(adapter, "ips", []):
            ip_text = _adapter_ip_text(getattr(adapter_ip, "ip", None))
            if not ip_text:
                continue
            try:
                ip_obj = ipaddress.ip_address(ip_text.split("%", 1)[0])
            except ValueError:
                continue
            if ip_obj.is_loopback:
                continue
            if ip_obj.version == 6 and ip_obj.is_link_local and adapter_name:
                ip_text = f"{ip_obj}%{adapter_name}"
            if ip_text not in addresses:
                addresses.append(ip_text)
    return tuple(addresses)


@dataclass(frozen=True)
class LocalInterfaceNetwork:
    interface: str
    address: str
    network: ipaddress.IPv4Network | ipaddress.IPv6Network


def local_interface_networks(adapters: Iterable[object] | None = None) -> tuple[LocalInterfaceNetwork, ...]:
    """The networks this computer's interfaces are on, in both families.

    Loopback and link-local networks are left out: every interface has a
    link-local network, so they say nothing about which LAN it is on.
    """
    if adapters is None:
        try:
            import ifaddr
            adapters = ifaddr.get_adapters()
        except Exception:
            return ()

    networks: list[LocalInterfaceNetwork] = []
    for adapter in adapters:
        adapter_name = str(getattr(adapter, "name", "") or getattr(adapter, "nice_name", ""))
        for adapter_ip in getattr(adapter, "ips", []):
            ip_text = _adapter_ip_text(getattr(adapter_ip, "ip", None))
            prefix = getattr(adapter_ip, "network_prefix", None)
            if not ip_text or not isinstance(prefix, int):
                continue
            base = ip_text.split("%", 1)[0]
            try:
                interface = ipaddress.ip_interface(f"{base}/{prefix}")
            except ValueError:
                continue
            if interface.ip.is_loopback or interface.ip.is_link_local:
                continue
            entry = LocalInterfaceNetwork(adapter_name, str(interface.ip), interface.network)
            if entry not in networks:
                networks.append(entry)
    return tuple(networks)


def interface_kind(name: str) -> str:
    lowered = name.lower()
    if lowered.startswith(("utun", "ipsec", "ppp", "wg", "tun", "tap", "tailscale", "zt")):
        return "vpn"
    if lowered.startswith(("bridge", "vmnet", "vboxnet", "docker", "veth", "virbr", "br-")):
        return "virtual"
    if lowered.startswith(("en", "eth", "wl")):
        return "lan"
    return "other"


def local_lan_networks(adapters: Iterable[object] | None = None) -> tuple[LocalInterfaceNetwork, ...]:
    """This computer's networks without its VPN tunnels and virtual machine or
    container bridges.

    Their networks can overlap one of a device's (a VPN's 100.64.0.0/10 and a
    carrier-NAT WAN address, say) without putting this computer on it.
    Interfaces of unknown kind stay: Linux names a plain bridge `br0`, and
    Windows names every adapter by GUID.
    """
    return tuple(
        item for item in local_interface_networks(adapters)
        if interface_kind(item.interface) not in ("vpn", "virtual")
    )


IpNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]
NetworkLinkVerdict = Literal["shared", "separate", "unknown"]
_SHARED_IPV4 = ipaddress.ip_network("100.64.0.0/10")
_UNIQUE_LOCAL_IPV6 = ipaddress.ip_network("fc00::/7")


@dataclass(frozen=True)
class NetworkLinkResult:
    """Whether this computer is on any network the device is on.

    Bonjour (multicast DNS) and Apple's NBNS only reach clients on the
    device's own networks, unless a router relays them. `separate` means some
    address family has networks on both sides and no pair overlaps;
    `unknown` means no family could be compared.
    """

    verdict: NetworkLinkVerdict
    device_networks: tuple[IpNetwork, ...] = ()
    local_networks: tuple[IpNetwork, ...] = ()
    source: str = "none"
    detail: str | None = None

    @property
    def families(self) -> tuple[str, ...]:
        device = {network.version for network in self.device_networks}
        local = {network.version for network in self.local_networks}
        return tuple(f"ipv{version}" for version in sorted(device & local))

    def compared(self) -> tuple[tuple[IpNetwork, ...], tuple[IpNetwork, ...]]:
        """Both sides' networks in the families that were compared."""
        versions = {int(family[-1]) for family in self.families}
        return (
            tuple(network for network in self.local_networks if network.version in versions),
            tuple(network for network in self.device_networks if network.version in versions),
        )

    def telemetry(self) -> dict[str, object]:
        return {
            "verdict": self.verdict,
            "source": self.source,
            "families": list(self.families),
            "device_networks": [reportable_network(network) for network in self.device_networks],
            # A full-length local prefix is this computer's own address.
            "local_networks": [reportable_network(network, hide_hosts=True) for network in self.local_networks],
            "detail": self.detail,
        }


def reportable_network(network: IpNetwork, *, hide_hosts: bool = False) -> str:
    """A network as telemetry carries it: private, shared and unique local
    ranges in full, public ones by family and prefix length only."""
    address = network.network_address
    private = address in _UNIQUE_LOCAL_IPV6 if address.version == 6 else (address in _SHARED_IPV4 or address.is_private)
    if private and not (hide_hosts and network.prefixlen == network.max_prefixlen):
        return str(network)
    kind = "public" if not private else "host"
    return f"ipv{address.version}-{kind}/{network.prefixlen}"


def network_display(network: IpNetwork) -> str:
    return str(network.network_address) if network.prefixlen == network.max_prefixlen else str(network)


def host_networks(host: str) -> list[IpNetwork]:
    """A device address, or every address its hostname resolves to, as
    host-length networks. Link-local addresses are left out: every interface
    has a link-local network, so they cannot say which network a host is on."""
    text = host.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    literal = ipv4_literal(text) or ipv6_literal(text)
    addresses = [literal] if literal is not None else [address.partition("%")[0] for address in resolve_host_ips(host)]
    return [
        network for network in (ipaddress.ip_network(address) for address in addresses)
        if not network.network_address.is_link_local
    ]


def classify_network_link(
    device_networks: Iterable[IpNetwork],
    local_networks: Iterable[IpNetwork],
    *,
    source: str,
    detail: str | None = None,
) -> NetworkLinkResult:
    device = tuple(dict.fromkeys(device_networks))
    local = tuple(dict.fromkeys(local_networks))
    comparable = {network.version for network in device} & {network.version for network in local}
    verdict: NetworkLinkVerdict
    if any(left.version == right.version and left.overlaps(right) for left in device for right in local):
        verdict = "shared"
    else:
        verdict = "separate" if comparable else "unknown"
    return NetworkLinkResult(verdict, device, local, source, detail)


PlaceVerdict = Literal["same", "moved", "offline", "unknown"]


@dataclass(frozen=True)
class NetworkPlace:
    """Where this computer is: its LAN networks and the default router on each
    LAN interface (transport.local.lan_routers), as read at one moment by
    read_network_place."""

    networks: tuple[LocalInterfaceNetwork, ...]
    routers: tuple[Router, ...]

    @property
    def router_macs(self) -> frozenset[str]:
        return frozenset(router.mac for router in self.routers if router.mac)

    def router_toward(self, device_networks: Iterable[IpNetwork]) -> Router | None:
        """The router on an interface whose network holds one of the device's
        addresses: the network this computer reaches the device on. A
        full-tunnel VPN takes the system default route, never this one."""
        device = tuple(device_networks)
        interfaces = [
            item.interface for item in self.networks
            if any(item.network.version == network.version and item.network.overlaps(network) for network in device)
        ]
        for interface in interfaces:
            for router in self.routers:
                if router.interface == interface:
                    return router
        return None

    def routes_through(self, device_networks: Iterable[IpNetwork]) -> bool:
        """Whether one of this computer's routers holds one of the device's
        addresses: a Time Capsule in router mode, whose restart takes the route
        toward it away."""
        addresses = {str(network.network_address) for network in device_networks}
        return any(router.ip in addresses for router in self.routers)


def read_network_place(
    *,
    networks: Callable[[], tuple[LocalInterfaceNetwork, ...]] | None = None,
    routers: Callable[[], tuple[Router, ...]] | None = None,
) -> NetworkPlace | None:
    """This computer's place now; None when its interfaces cannot be read.
    VPN interfaces are left out, and so are virtual ones (interface_kind),
    except one with a default router: a virtual machine's or container's
    bridge has none, so that one is the computer's own network, such as a
    Linux server's only bridge or a Mac's Thunderbolt Bridge."""
    try:
        lan = (networks or local_interface_networks)()
        found = tuple(router for router in (routers or lan_routers)() if interface_kind(router.interface) != "vpn")
    except Exception:
        return None
    routed = {router.interface for router in found}
    return NetworkPlace(
        tuple(item for item in lan if item.interface in routed or interface_kind(item.interface) not in ("vpn", "virtual")),
        found,
    )


@dataclass(frozen=True)
class PlaceComparison:
    """Whether this computer is on the network it reached the device on.

    `verdict`: `same`, the router toward the device is the one it was;
    `moved`, no network holds the device's address, or that network's router
    is another one this computer did not already have; `offline`, this
    computer has no LAN address at all; `unknown`, nothing settles it, such as
    an unreadable router. `evidence` names what decided it.
    """

    verdict: PlaceVerdict
    evidence: str | None = None
    router_before: str | None = None
    router_now: str | None = None

    def telemetry(self) -> dict[str, object]:
        fields: dict[str, object] = {"client_place": self.verdict}
        if self.evidence is not None:
            fields["place_evidence"] = self.evidence
        if self.router_before is not None:
            fields["router_mac_before"] = self.router_before
        if self.router_now is not None:
            fields["router_mac_now"] = self.router_now
        return fields


def compare_place(
    now: NetworkPlace | None,
    device_networks: Iterable[IpNetwork],
    *,
    router_mac: str | None,
    known_router_macs: frozenset[str] = frozenset(),
    known_networks: Iterable[IpNetwork] | None = None,
    device_is_router: bool = False,
) -> PlaceComparison:
    """Compare this computer's place `now` with where it reached the device:
    `router_mac`, the router toward the device then. `known_router_macs` and
    `known_networks` are every router and network it had then, when known:
    leaving for one of them is not moving, as a Mac on the device's Ethernet
    and on another Wi-Fi network is only left on that Wi-Fi when the restart
    drops the Ethernet link. `device_is_router`: the device was this
    computer's router (router mode), so while it is down there is no router
    toward it, and a computer that stayed has no other."""
    if now is None:
        return PlaceComparison("unknown", router_before=router_mac)
    if not now.networks:
        return PlaceComparison("offline", "no_address", router_before=router_mac)
    device = tuple(device_networks)
    if not device:
        # A saved name that no longer resolves, as a .local name does while
        # the device is off, and also while it is up on a network that drops
        # multicast: the router alone would tell a working device to be
        # unplugged.
        return PlaceComparison("unknown", "unresolved", router_before=router_mac)
    link = classify_network_link(device, [item.network for item in now.networks], source="place")
    if link.verdict == "separate":
        local, _device = link.compared()
        if known_networks is not None and set(local) <= set(known_networks):
            return PlaceComparison("unknown", "known_networks", router_before=router_mac)
        return PlaceComparison("moved", "subnet", router_before=router_mac)
    router = now.router_toward(device)
    current = router.mac if router is not None else None
    if device_is_router:
        if current is None:
            # Still routed through the device, which does not answer for its
            # address: this computer has no other router to have moved to.
            return PlaceComparison("same", "device_is_router", router_mac, current)
        if router_mac is None:
            # A router answers, and nothing says whether it is the device's.
            return PlaceComparison("unknown", "device_is_router", router_mac, current)
        if current == router_mac or current in known_router_macs:
            return PlaceComparison("same", "device_is_router", router_mac, current)
        return PlaceComparison("moved", "router", router_mac, current)
    if current is None or router_mac is None:
        return PlaceComparison("unknown", router_before=router_mac, router_now=current)
    if current == router_mac:
        return PlaceComparison("same", "router", router_mac, current)
    if current in known_router_macs:
        return PlaceComparison("unknown", "known_router", router_mac, current)
    return PlaceComparison("moved", "router", router_mac, current)


PORT_CHECK_TIMEOUT_SECONDS = 2.0
SSH_PORT = 22
def saved_router_mac(config: AppConfig | None) -> str | None:
    """This computer's router toward the device when it last reached it
    (TC_LAN_ROUTER_MAC: configure's, or the app's newer one), for telling a
    device that answers nothing from this computer being on another network.
    None without a config (a command that has not loaded one)."""
    value = config.get("TC_LAN_ROUTER_MAC") if config is not None else None
    return normalize_hardware_address(value) if value else None


def router_mac_toward(host: str, *, place: NetworkPlace | None = None) -> str | None:
    """The hardware address of this computer's router toward `host` now: the
    default router on the interface whose network holds it. None for a host
    on none of this computer's networks, or when the router cannot be read."""
    now = place if place is not None else read_network_place()
    if now is None:
        return None
    try:
        device = host_networks(host)
    except Exception:
        return None
    router = now.router_toward(device)
    return router.mac if router is not None else None


def link_local_interface_gone(host: str, addresses: Iterable[str] | None = None) -> str | None:
    """The interface a link-local IPv6 address names, when this computer no
    longer has it or it has no IPv6 link-local address of its own: a USB
    Ethernet adapter unplugged since the device was added, say. None for any other address, or when the interfaces cannot be read.
    `addresses` is local_interface_addresses()."""
    base, _, scope = endpoint_host(host).strip("[]").partition("%")
    if not scope or not is_link_local_ipv6(base):
        return None
    if scope.isdigit():
        try:
            scope = socket.if_indextoname(int(scope))
        except (OSError, ValueError, OverflowError):
            return scope
    if ipv6_scope_index(scope) is None:
        return scope
    addresses = local_interface_addresses() if addresses is None else tuple(addresses)
    if not addresses:
        return None
    for address in addresses:
        local_base, _, local_scope = address.partition("%")
        if local_scope == scope and is_link_local_ipv6(local_base):
            return None
    return scope


# What a command outside the app says when AirPort Utility may see a device it
# cannot reach. Terminal.app and SSH are exempt from Local Network access;
# another terminal app is not, and a command's connections count as that app's.
CLI_TERMINAL_APP_BLOCKED = (
    "If AirPort Utility can see the device but this command cannot, and it runs in a terminal app other than "
    "Terminal, such as iTerm2 or Visual Studio Code, macOS is blocking that app: turn it on in System Settings > "
    "Privacy & Security > Local Network"
)


def ssh_login_failure_code(error: TransportError | None) -> str:
    """Name who an SSH login failure points at, for Checkup and telemetry:
    a VPN or security app on this computer (a crashed ssh included), this
    computer's ssh itself, the saved password, no algorithm both ends accept,
    a device that logged in but could not start the command, or a device or
    network that did not answer. Without an error, ssh ran and the command
    failed.
    """
    if isinstance(error, SshLocalNetworkFilteredError):
        return "local_network_filtered"
    if isinstance(error, SshClientError):
        return "ssh_client_failed"
    if isinstance(error, SshAuthenticationError):
        return "ssh_auth_rejected"
    if isinstance(error, SshAlgorithmNegotiationError):
        return "ssh_algorithm_negotiation_failed"
    if isinstance(error, SshCannotForkError):
        return ErrorCode.DEVICE_CANNOT_START_PROGRAMS.value
    if error is not None:
        return "ssh_unreachable"
    return "ssh_command_failed"


def check_smb_port(host: str) -> CheckResult:
    connect_error = tcp_connect_error(host, 445)
    if connect_error is None:
        return CheckResult("PASS", f"SMB reachable at {host}:445")
    return CheckResult("WARN", f"SMB not reachable at {host}:445 ({connect_error})", {"error": connect_error})
