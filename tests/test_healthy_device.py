"""A device that is up and answers is never refused because of the network this
computer is on, as long as the computer stays where it is: whatever that
network is, and whatever was saved about the last one."""
from __future__ import annotations

import itertools
from contextlib import contextmanager
from unittest import mock

import pytest

from timecapsulesmb.app.recovery import cli_steps
from timecapsulesmb.checks import connection as machine
from timecapsulesmb.checks import home as home_module
from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.network import NetworkPlace
from timecapsulesmb.core.net import RouteSelection
from timecapsulesmb.services import acp_ssh, reboot, runtime, set_ssh
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.transport.local import Router
from timecapsulesmb.transport.ssh import SshConnection
from tests.reboot_support import DEVICE_AIRPORT_MAC, FakeAcpDevice, RecordingCallbacks, acp_reading
from tests.test_home import AT_HOME, DEVICE, ELSEWHERE, HOME, LOOKS_LIKE_HOME, OFFLINE, place

REFUSED = "[Errno 61] Connection refused"
UNREAD = place("10.0.0.0/24", None)
# Where this computer is when the command starts, and from some later look on:
# only what it can read of the network changes.
NETWORKS = {
    "the one saved": (AT_HOME, AT_HOME),
    "a router replaced since": (LOOKS_LIKE_HOME, LOOKS_LIKE_HOME),
    "a router read only later": (UNREAD, LOOKS_LIKE_HOME),
    "a router that comes up later": (NetworkPlace(AT_HOME.networks, ()), LOOKS_LIKE_HOME),
    "no router": (NetworkPlace(AT_HOME.networks, ()),) * 2,
    "the device is the router": (NetworkPlace(AT_HOME.networks, (Router("en0", DEVICE, HOME),)),) * 2,
    "behind another router": (ELSEWHERE, ELSEWHERE),
    "only a bridge": (OFFLINE, OFFLINE),
    "unreadable": (None, None),
}


def connection(saved: str | None) -> SshConnection:
    return SshConnection("root@" + DEVICE, "pw", "", home=HomeNetwork(saved, airport_mac=DEVICE_AIRPORT_MAC))


@contextmanager
def ports(*, ssh: str | None, acp: str | None = None):
    with mock.patch.object(machine, "tcp_connect_error", lambda _host, port, *_a: ssh if port == 22 else acp):
        yield


def turn_ssh_on(target: SshConnection, _network) -> None:
    with ports(ssh=REFUSED), mock.patch.object(acp_ssh, "_record_port_probe_context"), \
            mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(True)), \
            mock.patch.object(acp_ssh, "set_dbug") as change:
        acp_ssh.enable_ssh_with_port_preflight(DEVICE, "pw", home=target.home, before_enable=lambda *_: None)
    change.assert_called_once()


def restart(target: SshConnection, network) -> None:
    device = FakeAcpDevice()
    with device.patched(), mock.patch.object(home_module, "read_network_place", network):
        target.home.confirm(DEVICE)
        reboot.reboot_device(DEVICE, "pw", wait=True, home=target.home, callbacks=RecordingCallbacks().callbacks())
    assert device.calls.count("request") == 1


def preflight(target: SshConnection, _network) -> None:
    with mock.patch.object(runtime, "read_admin_password", return_value=acp_reading(True)), \
            mock.patch.object(runtime, "ssh_port_error", return_value=None), \
            mock.patch.object(runtime, "acpd_problems_and_disk_stalls", return_value=([], [])):
        runtime.require_acpd_ready(target, OperationCallbacks())


def rejected_password(target: SshConnection, _network) -> None:
    # The AirPort service did not say what it thinks of the password.
    error = runtime.ssh_password_error(target, "Permission denied", reading=acp_reading(None))
    assert error.code == "auth_failed", str(error)


def ssh_status(target: SshConnection, _network) -> None:
    with ports(ssh=None):
        open_ports = set_ssh.SetSshStatusResult(DEVICE, True, True)
        assert set_ssh.settled_ssh_status(open_ports, target.home).ssh_port_reachable


def background_status(target: SshConnection, _network) -> None:
    only_ssh = set_ssh.SetSshStatusResult(DEVICE, False, True, acp_port_error="timed out")
    assert set_ssh.status_at_home(only_ssh, target.home).ssh_port_reachable


@pytest.fixture(autouse=True)
def a_route_to_the_device(monkeypatch):
    # Whatever the network, this computer reaches the device.
    monkeypatch.setattr(home_module, "select_route_to_address", lambda _host: RouteSelection("available"))


OPERATIONS = (turn_ssh_on, restart, preflight, rejected_password, ssh_status, background_status)
# With nothing confirmed yet and the AirPort service silent, a router that was
# replaced looks exactly like another network with the same addresses.
UNDECIDABLE = [("a router replaced since", HOME, rejected_password), ("a router replaced since", HOME, background_status)]


@pytest.mark.parametrize("network,saved,operation", [
    pytest.param(*case, id=f"{case[2].__name__}, {case[0]}, {'saved' if case[1] else 'nothing saved'}")
    for case in itertools.product(NETWORKS, (HOME, None), OPERATIONS) if case not in UNDECIDABLE
])
def test_a_healthy_device_is_never_refused(network, saved, operation):
    first, later = NETWORKS[network]
    for unread in range(1, 12 if first != later else 2):
        looks = itertools.count()

        def where(looks=looks, unread=unread) -> NetworkPlace | None:
            return first if next(looks) < unread else later

        with mock.patch.object(home_module, "read_network_place", where):
            operation(connection(saved), where)


@pytest.mark.parametrize("operation", OPERATIONS, ids=lambda operation: operation.__name__)
@pytest.mark.parametrize("way", ["a router", "a bridge", "its own network"])
def test_a_network_that_comes_and_goes_beside_the_device_s_is_no_move(way, operation):
    without = {"a router": ELSEWHERE, "a bridge": OFFLINE, "its own network": AT_HOME}[way]
    extra = place("172.20.10.0/28", "cc:00:00:00:00:09", interface="en5")
    beside = NetworkPlace(without.networks + extra.networks, without.routers + extra.routers)
    for changes in itertools.product((without, beside), repeat=6):
        looks = iter(changes)

        def where(looks=looks, last=changes[-1]) -> NetworkPlace:
            return next(looks, last)

        target = connection(HOME)
        with mock.patch.object(home_module, "read_network_place", where):
            target.home.confirm(DEVICE)
            try:
                operation(target, where)
            except (acp_ssh.ACPUnreachableError, runtime.DeviceAccessError) as error:
                # With no network counted beside it, the only one listed coming
                # or going looks like a move: asked to try again, never told
                # that this computer is away.
                assert (way, error.code) == ("a bridge", "check_interrupted"), str(error)


def test_a_replaced_router_is_said_to_look_like_another_network():
    with mock.patch.object(home_module, "read_network_place", return_value=LOOKS_LIKE_HOME):
        error = runtime.ssh_password_error(connection(HOME), "Permission denied", reading=acp_reading(None))
        status = set_ssh.status_at_home(set_ssh.SetSshStatusResult(DEVICE, False, True, acp_port_error="timed out"), HomeNetwork(HOME))
    assert error.code == "device_off_network"
    assert "although the addresses look alike" in str(error) and str(error).startswith(status.ssh_port_error)
    # The way out of it, in the app and for a command.
    assert any("configure" in step for step in cli_steps("deploy", error.code))
