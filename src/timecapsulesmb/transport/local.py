from __future__ import annotations

import contextlib
import errno
import ipaddress
import os
import re
import selectors
import shutil
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

from timecapsulesmb.transport import deadline
from timecapsulesmb.core.net import ipv6_scope_index
from timecapsulesmb.core.process import SPAWN_LOCK, run_process


def find_command(name: str) -> str | None:
    return shutil.which(name)


def command_exists(name: str) -> bool:
    return find_command(name) is not None


# Substrings of connect errors, in the order they are tested. The texts are
# macOS's and Linux's strerror() and Python's socket timeout and gaierror.
_ERROR_KINDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("timeout", ("timed out",)),
    ("refused", ("connection refused",)),
    ("host_down", ("host is down",)),
    # A Mac's "no route", as connect_error_text tells them apart.
    ("turned_down", ("without looking for the device",)),
    ("no_route_unclear", ("for an unknown reason",)),
    ("no_route", ("no route to host",)),
    ("network_unreachable", ("network is unreachable", "network is down")),
    ("address_unavailable", ("assign requested address",)),
    ("name_lookup_failed", (
        "nodename nor servname",
        "name or service not known",
        "no address associated",
        "temporary failure in name resolution",
    )),
    ("not_permitted", ("operation not permitted", "permission denied")),
    # macOS killed the socket for a content filter or a VPN (SshLocalNetworkFilteredError).
    ("filtered", ("bad file descriptor",)),
)


def _error_kinds(error: str) -> list[str]:
    """One word per distinct error; tcp_connect_error joins several addresses' with "; "."""
    kinds: list[str] = []
    for part in error.split("; "):
        text = part.lower()
        kind = next((name for name, needles in _ERROR_KINDS if any(needle in text for needle in needles)), "other")
        if kind not in kinds:
            kinds.append(kind)
    return kinds


def connect_error_kind(error: str | None) -> str | None:
    """One word for a connect error; several addresses' errors are joined by '+'."""
    return None if error is None else "+".join(_error_kinds(error))


def connect_answered(error: str | None) -> bool:
    """Whether a host's TCP stack answered tcp_connect_error: it connected, or
    one of the host's addresses refused."""
    return error is None or "refused" in _error_kinds(error)


def connect_unanswered(error: str | None) -> bool:
    """Whether a connect timed out at one of the host's addresses and was
    refused at none. A host refuses a port nothing listens on, and its kernel
    completes the connections a listener has not accepted yet until that
    listener's queue is full: only a full queue, a filter, or a host that is
    not there drops them."""
    kinds = [] if error is None else _error_kinds(error)
    return "timeout" in kinds and "refused" not in kinds


ROUTE_LOOKUP_COMMAND = ("/sbin/route", "-n", "get")
_ROUTE_FLAGS = re.compile(r"flags: <([^>]*)>")


def looked_for_device(address: str, *, run: Callable[..., subprocess.CompletedProcess[str]] = run_process) -> bool | None:
    """Right after a Mac's connect to `address` got "No route to host": whether
    the Mac looked for the device and nobody replied.

    The kernel marks an IPv4 address REJECT in its routing table for about 20
    s once its ARP requests go unanswered, and then gives that error. It
    drops a connect that policy refuses (Local Network access, a firewall)
    before any ARP request, so with the same error but no mark. IPv6 never
    gets the mark: a device that is down times out there. None: nothing tells,
    as for an address without a route or behind a router, or an IPv6
    link-local one that names no interface."""
    base, _, scope = address.partition("%")
    six = ":" in base
    if six and base.lower().startswith("fe80") and not scope:
        return None
    try:
        proc = run(
            [*ROUTE_LOOKUP_COMMAND, *(["-inet6"] if six else []), address], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=deadline.cap(ROUTE_TABLE_TIMEOUT_SECONDS), check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = _ROUTE_FLAGS.search(proc.stdout or "")
    if match is None:
        return None
    flags = match.group(1).split(",")
    if "REJECT" in flags:
        return True
    return None if "GATEWAY" in flags else False


def connect_error_text(exc: OSError, address: str | None) -> str:
    """A failed connect in words, `address` being the numeric one it went to
    (None when only a name is known). On a Mac, "No route to host" also says
    whether nobody replied (as it stands), this Mac turned the connect down
    itself, or neither can be told (looked_for_device)."""
    text = str(exc) or exc.__class__.__name__
    if exc.errno == errno.ECONNREFUSED:
        return f"[Errno {exc.errno}] Connection refused"
    if exc.errno != errno.EHOSTUNREACH or sys.platform != "darwin":
        return text
    looked = looked_for_device(address) if address else None
    if looked:
        return text
    return f"{text}, {'for an unknown reason' if looked is None else 'without looking for the device'}"


def numeric_address(sockaddr: tuple) -> str:
    address = str(sockaddr[0])
    if len(sockaddr) < 4 or not sockaddr[3] or "%" in address:
        return address
    try:
        return f"{address}%{socket.if_indextoname(sockaddr[3])}"
    except OSError:
        return f"{address}%{sockaddr[3]}"


def _connect_error(family: int, socktype: int, proto: int, sockaddr: tuple, timeout: float) -> str | None:
    try:
        with socket.socket(family, socktype, proto) as sock:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return None
    except OSError as exc:
        return connect_error_text(exc, numeric_address(sockaddr))


def tcp_connect_error(host: str, port: int, timeout: float = 2.0) -> str | None:
    return tcp_peer(host, port, timeout)[1]


def tcp_peer(host: str, port: int, timeout: float = 2.0) -> tuple[str | None, str | None]:
    """Return the winning address, including its scope, or all connect errors."""
    try:
        attempts = [(family, socktype, proto, sockaddr) for family, socktype, proto, _, sockaddr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except Exception as exc:
        return None, str(exc) or exc.__class__.__name__
    timeout = deadline.cap(timeout)
    if len(attempts) <= 1:
        errors = [_connect_error(*attempt, timeout) for attempt in attempts]
    else:
        # A name's addresses are tried at once, as smbclient does, so an AirPort
        # IPv4 address off this Mac's network does not delay its fe80 one.
        pool = ThreadPoolExecutor(max_workers=len(attempts))
        futures = {pool.submit(_connect_error, *attempt, timeout): attempt[3] for attempt in attempts}
        try:
            for future in as_completed(futures):
                if future.result() is None:
                    return numeric_address(futures[future]), None
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        errors = [future.result() for future in futures]
    if None in errors:
        return numeric_address(attempts[0][3]), None
    messages = list(dict.fromkeys(error for error in errors if error))
    return None, "; ".join(messages) if messages else "connection failed"


def tcp_open(host: str, port: int, timeout: float = 2.0) -> bool:
    return tcp_connect_error(host, port, timeout=timeout) is None


def scoped_tcp_connect_errors(hosts: Sequence[str], port: int, *, timeout: float = 2.0) -> dict[str, str | None]:
    """Probe IPv6 scope alternatives concurrently within one connection budget."""
    results: dict[str, str | None] = {}
    sockets: list[socket.socket] = []
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        try:
            for host in dict.fromkeys(hosts):
                base, _, scope = host.partition("%")
                index = ipv6_scope_index(scope)
                if index is None:
                    results[host] = "no usable local IPv6 scope"
                    continue
                try:
                    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                    sockets.append(sock)
                    sock.setblocking(False)
                    code = sock.connect_ex((base, port, 0, index))
                    if code in (0, errno.EISCONN):
                        results[host] = None
                    elif code in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR):
                        selector.register(sock, selectors.EVENT_WRITE, host)
                    else:
                        results[host] = os.strerror(code)
                except OSError as exc:
                    results[host] = str(exc)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                for key, _events in selector.select(remaining):
                    try:
                        code = key.fileobj.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        results[key.data] = os.strerror(code) if code else None
                    except OSError as exc:
                        results[key.data] = str(exc)
                    selector.unregister(key.fileobj)
            for key in selector.get_map().values():
                results[key.data] = "connection timed out"
        finally:
            for sock in sockets:
                sock.close()
    return results


# This computer's loopback addresses: an ssh forward with no bind address
# listens on each one it has.
LOOPBACK_HOSTS = ("127.0.0.1", "::1")
FREE_PORT_ATTEMPTS = 20
# What socket() or bind() says on a computer without that loopback address.
LOOPBACK_MISSING_ERRNOS = frozenset({errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT})


def find_free_local_port() -> int:
    """A port free on every loopback address this computer has, so whichever
    one a client reaches is the forward's and not another program's. Clients
    that connect to `localhost` pick the address themselves: Apple's SMB
    client does (checks/smb_macos.py's smb_url_host)."""
    for _ in range(FREE_PORT_ATTEMPTS):
        port = 0
        # A concurrent spawn must not inherit these sockets before close-on-exec is set.
        with SPAWN_LOCK, contextlib.ExitStack() as held:
            for host in LOOPBACK_HOSTS:
                family = socket.AF_INET6 if ":" in host else socket.AF_INET
                try:
                    sock = held.enter_context(socket.socket(family, socket.SOCK_STREAM))
                    sock.bind((host, port))
                except OSError as exc:
                    if exc.errno == errno.EADDRINUSE:
                        break  # Taken on this address: try another port.
                    if exc.errno in LOOPBACK_MISSING_ERRNOS:
                        continue  # This computer lacks this loopback; ssh skips it too.
                    raise
                port = int(sock.getsockname()[1])
            else:
                if port:
                    return port
                raise OSError(errno.EADDRNOTAVAIL, "this computer has no loopback address")
    raise OSError(errno.EADDRINUSE, "no local port is free on every loopback address")


def run_local_capture(
    cmd: list[str],
    timeout: int = 15,
    *,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return run_process(cmd, capture_output=True, text=True, timeout=timeout, env=env)


ROUTE_TABLE_COMMAND = ("/usr/sbin/netstat", "-rn", "-f", "inet")
NEIGHBOR_TABLE_COMMAND = ("/usr/sbin/arp", "-an")
ROUTE_TABLE_TIMEOUT_SECONDS = 5
LINUX_ROUTE_TABLE = "/proc/net/route"
LINUX_NEIGHBOR_TABLE = "/proc/net/arp"
# Linux route flags RTF_UP and RTF_GATEWAY, and ARP flag ATF_COM (resolved).
_RTF_UP = 0x1
_RTF_GATEWAY = 0x2
_ATF_COM = 0x2


@dataclass(frozen=True)
class Router:
    """A default route's router on one interface: its IPv4 address, and its
    hardware address from the neighbour table (None while unresolved)."""

    interface: str
    ip: str
    mac: str | None


def normalize_hardware_address(text: str) -> str | None:
    """A hardware address in one spelling: lowercase, two digits per octet
    (macOS's arp prints `0:1b:…`). None for anything else, and for the
    all-zero address Linux lists for an unresolved entry."""
    parts = text.strip().lower().split(":")
    if len(parts) != 6 or not all(re.fullmatch(r"[0-9a-f]{1,2}", part) for part in parts):
        return None
    value = ":".join(f"{int(part, 16):02x}" for part in parts)
    return None if value == "00:00:00:00:00:00" else value


def _ipv4_text(text: str) -> str | None:
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        return None


def parse_darwin_default_routes(output: str) -> list[tuple[str, str]]:
    """(interface, router) for each IPv4 default route in `netstat -rn -f
    inet`, scoped ones included. A route through a link (`link#27`, as a VPN
    tunnel's) has no router. The interface column is found by its `Netif`
    header: macOS before 10.13 printed `Refs` and `Use` columns before it,
    and the CLI still runs there."""
    routes: list[tuple[str, str]] = []
    netif = 3
    for line in output.splitlines():
        columns = line.split()
        if columns[:1] == ["Destination"] and "Netif" in columns:
            netif = columns.index("Netif")
            continue
        if len(columns) <= netif or columns[0] != "default":
            continue
        router = _ipv4_text(columns[1])
        if router is not None and (columns[netif], router) not in routes:
            routes.append((columns[netif], router))
    return routes


def parse_darwin_neighbors(output: str) -> dict[tuple[str, str], str]:
    """{(interface, address): hardware address} from `arp -an`. An
    `(incomplete)` entry is left out."""
    neighbors: dict[tuple[str, str], str] = {}
    for line in output.splitlines():
        match = re.match(r"^\S+ \((?P<ip>[0-9.]+)\) at (?P<mac>\S+) on (?P<iface>\S+)", line.strip())
        if match is None:
            continue
        mac = normalize_hardware_address(match.group("mac"))
        if mac is not None:
            neighbors[(match.group("iface"), match.group("ip"))] = mac
    return neighbors


def parse_linux_default_routes(text: str) -> list[tuple[str, str]]:
    """(interface, router) for each default route in /proc/net/route, whose
    addresses are little-endian hex."""
    routes: list[tuple[str, str]] = []
    for line in text.splitlines()[1:]:
        columns = line.split()
        if len(columns) < 8:
            continue
        try:
            destination, gateway, flags, mask = (int(columns[index], 16) for index in (1, 2, 3, 7))
        except ValueError:
            continue
        if destination or mask or not flags & _RTF_UP or not flags & _RTF_GATEWAY or not gateway:
            continue
        router = socket.inet_ntoa(struct.pack("<I", gateway))
        if (columns[0], router) not in routes:
            routes.append((columns[0], router))
    return routes


def parse_linux_neighbors(text: str) -> dict[tuple[str, str], str]:
    """{(interface, address): hardware address} from /proc/net/arp, resolved
    entries only."""
    neighbors: dict[tuple[str, str], str] = {}
    for line in text.splitlines()[1:]:
        columns = line.split()
        if len(columns) < 6:
            continue
        try:
            flags = int(columns[2], 16)
        except ValueError:
            continue
        mac = normalize_hardware_address(columns[3])
        if flags & _ATF_COM and mac is not None:
            neighbors[(columns[5], columns[0])] = mac
    return neighbors


def _read_text(path: str) -> str:
    with open(path, encoding="ascii", errors="replace") as handle:
        return handle.read()


def lan_routers(
    *,
    platform: str = sys.platform,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_process,
    read_text: Callable[[str], str] = _read_text,
) -> tuple[Router, ...]:
    """This computer's IPv4 default routers, one per interface that has a
    default route, each with its hardware address, None for one that is not
    in the neighbour table: nothing is sent to it, as on a campus or company
    network it is somebody else's. Empty on a system other than macOS or
    Linux, and when the tables cannot be read; the caller treats that as
    unknown."""
    if platform == "darwin":

        def command_output(command: tuple[str, ...]) -> str | None:
            try:
                proc = run(
                    list(command), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    timeout=deadline.cap(ROUTE_TABLE_TIMEOUT_SECONDS), check=False,
                )
            except (OSError, subprocess.SubprocessError):
                return None
            return proc.stdout if proc.returncode == 0 else None

        routes_text = command_output(ROUTE_TABLE_COMMAND)
        routes = parse_darwin_default_routes(routes_text) if routes_text is not None else []

        def neighbors() -> dict[tuple[str, str], str]:
            output = command_output(NEIGHBOR_TABLE_COMMAND)
            return parse_darwin_neighbors(output) if output is not None else {}

    elif platform.startswith("linux"):

        def file_text(path: str) -> str | None:
            try:
                return read_text(path)
            except OSError:
                return None

        routes_text = file_text(LINUX_ROUTE_TABLE)
        routes = parse_linux_default_routes(routes_text) if routes_text is not None else []

        def neighbors() -> dict[tuple[str, str], str]:
            text = file_text(LINUX_NEIGHBOR_TABLE)
            return parse_linux_neighbors(text) if text is not None else {}

    else:
        return ()
    if not routes:
        return ()
    table = neighbors()
    return tuple(Router(interface, router, table.get((interface, router))) for interface, router in routes)


SYSTEM_EXTENSIONS_COMMAND = ("/usr/bin/systemextensionsctl", "list")
VPN_SERVICES_COMMAND = ("/usr/sbin/scutil", "--nc", "list")
MAC_NETWORK_FILTERS_TIMEOUT_SECONDS = 5
_NETWORK_EXTENSION_CATEGORY = "--- com.apple.system_extension.network_extension"
# `* (Connected)  <UUID> VPN (io.tailscale.ipn.macos) "Tailscale"  [VPN:...]`
_VPN_SERVICE_RE = re.compile(r'^\s*\*?\s*\((?P<status>[^)]*)\)\s+\S+\s+(?P<kind>[^"]*?)\s*"')


def _network_extensions(output: str) -> list[str]:
    """`bundleID [state]` for each network extension (content filters, VPNs)."""
    extensions: list[str] = []
    in_category = False
    for line in output.splitlines():
        if line.startswith("---"):
            in_category = line.startswith(_NETWORK_EXTENSION_CATEGORY)
            continue
        columns = line.split("\t")
        # enabled, active, teamID, "bundleID (version)", name, [state]
        if not in_category or len(columns) < 6 or columns[0] == "enabled":
            continue
        extensions.append(f"{columns[3].split(' ', 1)[0]} {columns[5].strip()}")
    return extensions


def _vpn_services(output: str) -> list[str]:
    """`(status) type (provider)` for each VPN service, without its name or UUID."""
    services: list[str] = []
    for line in output.splitlines():
        match = _VPN_SERVICE_RE.match(line)
        if match is not None:
            services.append(f"({match.group('status')}) {match.group('kind')}")
    return services


def mac_network_filters(
    *,
    platform: str = sys.platform,
    run: Callable[..., subprocess.CompletedProcess[str]] = run_process,
) -> dict[str, object]:
    """Telemetry fields naming what on this Mac can filter or tunnel its connections.

    Collected when SSH fails with SshLocalNetworkFilteredError, a crashed ssh
    included, to learn which VPN, firewall or security apps cause it. Service
    names are left out: users name VPN services, sometimes after their employer.
    """
    if platform != "darwin":
        return {}
    fields: dict[str, object] = {}
    errors: list[str] = []
    for key, command, parse in (
        ("mac_network_extensions", SYSTEM_EXTENSIONS_COMMAND, _network_extensions),
        ("mac_vpn_services", VPN_SERVICES_COMMAND, _vpn_services),
    ):
        try:
            proc = run(
                list(command),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=MAC_NETWORK_FILTERS_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{command[0]}: {type(exc).__name__}")
            continue
        if proc.returncode != 0:
            errors.append(f"{command[0]}: rc={proc.returncode}")
            continue
        fields[key] = parse(proc.stdout)
    if errors:
        fields["mac_network_filters_error"] = "; ".join(errors)
    return fields
