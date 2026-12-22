"""checks.home and services.home_wait: whether this computer is on the
network it reached the device on, and waiting for it to come back.

DiagnosisMovesTests and RestartMovesTests move the computer at every step of a
diagnosis and throughout a restart, while the device stays healthy: whatever is
said must be true of the device or of where the computer is.
"""
from __future__ import annotations

import ipaddress
import itertools
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from timecapsulesmb.checks import connection as machine
from timecapsulesmb.checks import home as home_module
from timecapsulesmb.checks import network as network_module
from timecapsulesmb.checks.connection import Attempt, SshAnswer, Verdict, away_from_home, diagnose
from timecapsulesmb.checks.home import HomeNetwork, home_of
from timecapsulesmb.checks.network import SSH_PORT, LocalInterfaceNetwork, NetworkPlace, read_network_place
from timecapsulesmb.core.net import RouteSelection
from timecapsulesmb.integrations.acp import ACP_PORT
from timecapsulesmb.services.acp_ssh import enable_ssh_with_port_preflight
from timecapsulesmb.services import home_wait
from timecapsulesmb.services import reboot as reboot_module
from timecapsulesmb.services.home_wait import AWAY_HINT_SECONDS, AWAY_LIMIT_SECONDS, HomeWait
from timecapsulesmb.services.reboot import RebootFlowError, reboot_device, reboot_to_enable_ssh
from timecapsulesmb.transport.local import Router
from timecapsulesmb.transport.ssh import SshConnection

from tests.reboot_support import FakeAcpDevice, RecordingCallbacks, ssh_off_connect

HOME, OTHER = "aa:00:00:00:00:01", "bb:00:00:00:00:09"
DEVICE = "10.0.0.2"


def place(network: str | None, router: str | None = HOME, *, interface: str = "en0", also: NetworkPlace | None = None) -> NetworkPlace:
    if network is None:
        return NetworkPlace((), ())
    parsed = ipaddress.ip_network(network)
    here = NetworkPlace((LocalInterfaceNetwork(interface, str(parsed[5]), parsed),), (Router(interface, str(parsed[1]), router),))
    return here if also is None else NetworkPlace(here.networks + also.networks, here.routers + also.routers)


AT_HOME = place("10.0.0.0/24")
ELSEWHERE = place("192.168.50.0/24", OTHER)
LOOKS_LIKE_HOME = place("10.0.0.0/24", OTHER)
OFFLINE = place(None)


class HomeNetworkTests(unittest.TestCase):
    def verdict(self, home: HomeNetwork, now: NetworkPlace | None, host: str = DEVICE) -> str:
        with mock.patch.object(home_module, "read_network_place", return_value=now):
            return home.now(host).verdict

    def confirmed(self, at: NetworkPlace, *, saved: str | None = None, host: str = DEVICE) -> HomeNetwork:
        home = HomeNetwork(saved)
        with mock.patch.object(home_module, "read_network_place", return_value=at):
            home.confirm(host)
        return home

    def test_a_saved_router_tells_home_from_everywhere_else(self) -> None:
        home = HomeNetwork(HOME)
        for now, verdict in ((AT_HOME, "same"), (ELSEWHERE, "moved"), (LOOKS_LIKE_HOME, "moved"), (OFFLINE, "offline"), (None, "unknown")):
            with self.subTest(now=now):
                self.assertEqual(self.verdict(home, now), verdict)

    def test_with_nothing_saved_the_same_addresses_say_nothing(self) -> None:
        self.assertEqual(self.verdict(HomeNetwork(), LOOKS_LIKE_HOME), "unknown")
        self.assertEqual(self.verdict(HomeNetwork(), ELSEWHERE), "moved")

    def test_a_device_that_answered_says_where_home_is(self) -> None:
        # The router was replaced since it was saved.
        home = self.confirmed(LOOKS_LIKE_HOME, saved=HOME)
        self.assertEqual(self.verdict(home, LOOKS_LIKE_HOME), "same")
        self.assertEqual(self.verdict(home, AT_HOME), "moved")

    def test_a_device_reached_through_a_vpn_or_a_router_is_not_away(self) -> None:
        home = self.confirmed(ELSEWHERE, saved=HOME)
        self.assertFalse(home.shared)
        self.assertEqual(self.verdict(home, ELSEWHERE), "unknown")
        # Another network than the one it was reached from.
        self.assertEqual(self.verdict(home, place("172.20.10.0/28", OTHER)), "moved")
        # That one still there beside a new one: nothing was left.
        self.assertEqual(self.verdict(home, place("192.168.50.0/24", OTHER, also=place("172.20.10.0/28", OTHER))), "unknown")

    def test_a_computer_left_on_a_network_it_already_had_went_nowhere(self) -> None:
        # On the device's Ethernet and on other Wi-Fi: the restart drops the
        # Ethernet link.
        home = self.confirmed(place("10.0.0.0/24", also=place("192.168.50.0/24", OTHER, interface="en1")))
        self.assertTrue(home.shared)
        self.assertEqual(self.verdict(home, place("192.168.50.0/24", OTHER, interface="en1")), "unknown")
        # Off the device's network and on a new one.
        self.assertEqual(self.verdict(home, place("192.168.50.0/24", OTHER, interface="en1", also=place("172.20.10.0/28", OTHER))), "moved")
        for local, joined in ((("192.168.50.0/24",), None), (("172.20.10.0/28",), ("172.20.10.0/28",)), (("10.0.0.0/24",), None), ((), None)):
            with self.subTest(local=local), mock.patch.object(
                home_module, "local_lan_networks",
                return_value=[SimpleNamespace(interface="en0", network=ipaddress.ip_network(item)) for item in local],
            ):
                got = home.joined()
                self.assertEqual(None if got is None else tuple(map(str, got)), joined)

    def test_a_device_that_is_the_router_is_home_while_it_is_down(self) -> None:
        router_mode = NetworkPlace(AT_HOME.networks, (Router("en0", DEVICE, HOME),))
        home = self.confirmed(router_mode)
        self.assertTrue(home.device_is_router)
        self.assertEqual(self.verdict(home, NetworkPlace(AT_HOME.networks, (Router("en0", DEVICE, None),))), "same")
        self.assertEqual(self.verdict(home, LOOKS_LIKE_HOME), "moved")
        self.assertFalse(self.confirmed(AT_HOME).device_is_router)
        self.assertIsNone(HomeNetwork().device_is_router)

    def test_a_router_that_could_not_be_read_keeps_the_saved_one(self) -> None:
        self.assertEqual(self.confirmed(place("10.0.0.0/24", None), saved=HOME).router_mac, HOME)

    def test_a_router_that_was_not_read_when_the_device_answered_shows_no_move(self) -> None:
        # Its address is not in the neighbour table yet, or there was none: the
        # saved router may have been replaced before.
        for then in (place("10.0.0.0/24", None), NetworkPlace(AT_HOME.networks, ())):
            with self.subTest(then=then):
                home = self.confirmed(then, saved=HOME)
                self.assertEqual(self.verdict(home, LOOKS_LIKE_HOME), "unknown")
                self.assertEqual(self.verdict(home, AT_HOME), "same")
                self.assertEqual(self.verdict(home, ELSEWHERE), "moved")


    def test_without_a_network_we_count_only_a_missing_route_is_offline(self) -> None:
        # A bridge to the device (local_lan_networks leaves those out), beside
        # another network that comes and goes or none.
        for before, now in itertools.product((OFFLINE, ELSEWHERE), repeat=2):
            home = self.confirmed(before, saved=HOME)
            for state in ("available", "unavailable", "unknown"):
                offline = now is OFFLINE and state != "available"
                with self.subTest(before=before, now=now, state=state), \
                        mock.patch.object(home_module, "select_route_to_address", return_value=RouteSelection(state)):
                    self.assertEqual(self.verdict(home, now), "offline" if offline else "unknown")

    def test_a_computer_with_only_a_bridge_is_not_offline(self) -> None:
        # The name has no address, so there is no route to look for either.
        bridge = place("10.0.0.0/24", interface="bridge0")
        for routers, verdict in ((bridge.routers, Verdict.NAME_NOT_FOUND), ((), Verdict.OFFLINE)):
            with self.subTest(routers=routers), \
                    mock.patch.object(network_module, "local_interface_networks", return_value=bridge.networks), \
                    mock.patch.object(network_module, "lan_routers", return_value=routers), \
                    mock.patch.object(home_module, "read_network_place", read_network_place), \
                    mock.patch.object(machine, "tcp_connect_error", return_value="[Errno -2] Name or service not known"), \
                    mock.patch.object(machine, "ask_ssh", return_value=(SshAnswer.NONE, "")), \
                    mock.patch.object(machine, "_pause"), mock.patch.object(home_module, "resolve_host_ips", return_value=()):
                self.assertIs(diagnose("office.local", HomeNetwork(HOME)).verdict, verdict)

    def test_a_pulled_direct_cable_is_offline(self) -> None:
        # Only link-local addresses, so no network to compare on either side.
        for host in ("169.254.5.6", "fe80::1%en0"):
            home = self.confirmed(OFFLINE, host=host)
            for state, away in (("available", False), ("unavailable", True)):
                wait = HomeWait(host, home, 60, RecordingCallbacks().callbacks(), "test")
                with self.subTest(host=host, state=state), \
                        mock.patch.object(home_module, "read_network_place", return_value=OFFLINE), \
                        mock.patch.object(home_module, "select_route_to_address", return_value=RouteSelection(state)) as route:
                    self.assertEqual(wait.away() is not None, away)
                    route.assert_called_with(host)

    def test_a_router_this_computer_already_had_is_no_other_network(self) -> None:
        # On the device's Ethernet and on Wi-Fi with the same addresses: the
        # restart leaves only the Wi-Fi, which says nothing of the device.
        home = self.confirmed(place("10.0.0.0/24", also=place("10.0.0.0/24", OTHER, interface="en1")))
        self.assertEqual(self.verdict(home, LOOKS_LIKE_HOME), "unknown")
        self.assertEqual(self.verdict(home, place("10.0.0.0/24", "cc:00:00:00:00:09")), "moved")

    def test_a_name_is_looked_up_while_the_device_answers(self) -> None:
        # A .local name has no address while the device is down.
        with mock.patch.object(home_module, "host_networks", return_value=[ipaddress.ip_network(f"{DEVICE}/32")]):
            home = self.confirmed(AT_HOME, host="root@office.local")
        with mock.patch.object(home_module, "host_networks", side_effect=OSError("no such name")):
            self.assertEqual(self.verdict(home, LOOKS_LIKE_HOME, "office.local"), "moved")
            self.assertEqual(self.verdict(home, AT_HOME, "root@office.local"), "same")
            self.assertEqual(self.verdict(HomeNetwork(HOME), AT_HOME, "office.local"), "unknown")

    def test_copies_of_a_connection_share_it(self) -> None:
        connection = SshConnection(f"root@{DEVICE}", "pw", "")
        home = home_of(connection)
        followed = replace(connection, host="root@10.0.0.9")
        with mock.patch.object(home_module, "read_network_place", return_value=AT_HOME):
            home_of(followed).confirm(followed.host)
        self.assertIs(home_of(connection), home)
        self.assertEqual(home.router_mac, HOME)
        # What a connection is does not depend on it.
        self.assertEqual(connection, SshConnection(f"root@{DEVICE}", "pw", ""))

    def test_a_caller_that_must_know_from_where_gets_only_this_computer_s_place(self) -> None:
        for now, verdict, message in (
            (AT_HOME, None, ""), (None, None, ""), (OFFLINE, Verdict.OFFLINE, "has no network connection."),
            (ELSEWHERE, Verdict.OTHER_NETWORK, "The device's address is not on"),
            (LOOKS_LIKE_HOME, Verdict.OTHER_NETWORK, "although the addresses look alike."),
        ):
            with self.subTest(verdict=verdict, message=message), \
                    mock.patch.object(home_module, "read_network_place", return_value=now), \
                    mock.patch.object(machine, "tcp_connect_error", side_effect=AssertionError("contacted the device")):
                away = away_from_home(f"root@{DEVICE}", HomeNetwork(HOME))
                self.assertIs(away and away.verdict, verdict)
                if away is not None:
                    self.assertIn(message, away.message)
                    self.assertFalse(away.unplug_may_help)
                    self.assertNotIn(away.message, away.detail)

    def test_an_answer_shows_the_device_is_here_until_home_is_known(self) -> None:
        # From a network the device's address is not on, what answers there is
        # reached through a router. Once the device answered somewhere else,
        # it is another host.
        with mock.patch.object(home_module, "read_network_place", return_value=ELSEWHERE):
            self.assertIsNone(away_from_home(DEVICE, HomeNetwork(HOME), answered=True))
            self.assertIs(away_from_home(DEVICE, HomeNetwork(HOME)).verdict, Verdict.OTHER_NETWORK)
            self.assertIs(away_from_home(DEVICE, self.confirmed(AT_HOME), answered=True).verdict, Verdict.OTHER_NETWORK)

    def test_a_vpn_to_the_device_s_network_is_not_away(self) -> None:
        with mock.patch.object(home_module, "read_network_place", return_value=ELSEWHERE), \
                mock.patch.object(machine, "_into_a_vpn", return_value=True):
            self.assertIsNone(away_from_home(DEVICE, HomeNetwork(HOME)))

    def test_link_local_only_connections_need_a_usable_route(self) -> None:
        for host, source in (("169.254.5.6", "169.254.5.7"), ("fe80::1%en0", "fe80::2%en0")):
            with self.subTest(host=host), mock.patch.object(home_module, "read_network_place", return_value=OFFLINE), \
                    mock.patch.object(home_module, "select_route_to_address") as route:
                home = HomeNetwork()
                route.return_value = RouteSelection("available", source=source)
                self.assertEqual(home.now(host).verdict, "unknown")
                self.assertIsNone(away_from_home(host, home))
                route.assert_called_with(host)
                route.return_value = RouteSelection("unavailable")
                self.assertIs(away_from_home(host, home).verdict, Verdict.OFFLINE)

    def test_a_link_local_device_is_home_on_the_networks_its_interface_had(self) -> None:
        # fe80:: is on every network: the interface it names says which one.
        host = "fe80::1%en0"
        elsewhere_too = place("192.168.50.0/24", "cc:00:00:00:00:05", interface="en1")
        home = self.confirmed(place("10.0.0.0/24", also=elsewhere_too), host=host)
        self.assertTrue(home.shared)
        self.assertEqual(home.router_mac, HOME)
        # Its own address could be the router's.
        self.assertIsNone(home.device_is_router)
        for now, verdict in (
            (AT_HOME, "same"), (LOOKS_LIKE_HOME, "moved"), (place("172.20.10.0/28", OTHER), "moved"), (elsewhere_too, "unknown"),
        ):
            with self.subTest(now=now):
                self.assertEqual(self.verdict(home, now, host), verdict)
        for local, joined in ((("10.0.0.0/24",), None), (("172.20.10.0/28",), ("172.20.10.0/28",)), ((), None)):
            with self.subTest(local=local), mock.patch.object(
                home_module, "local_lan_networks",
                return_value=[SimpleNamespace(interface="en0", network=ipaddress.ip_network(item)) for item in local],
            ):
                got = home.joined()
                self.assertEqual(None if got is None else tuple(map(str, got)), joined)

    def test_a_link_local_device_with_no_network_beside_it_says_nothing(self) -> None:
        # A cable with only link-local addresses, beside Wi-Fi; and a device
        # that has not answered yet.
        host, wifi = "fe80::1%en8", place("192.168.50.0/24", OTHER, interface="en1")
        for home in (self.confirmed(wifi, host=host), self.confirmed(OFFLINE, host=host), HomeNetwork(HOME)):
            with self.subTest(before=home.before):
                self.assertFalse(home.shared)
                self.assertEqual(self.verdict(home, wifi, host), "unknown")
                self.assertEqual(self.verdict(home, AT_HOME, host), "unknown")

    def test_a_name_can_reach_a_link_local_peer_without_a_lan_address(self) -> None:
        with mock.patch.object(home_module, "resolve_host_ips", return_value=("10.0.0.2", "fe80::1%en0")) as lookup, \
                mock.patch.object(home_module, "select_route_to_address", return_value=RouteSelection("available")) as route:
            home = HomeNetwork()
            self.assertEqual(home.compare(OFFLINE, "office.local", unresolved=True).verdict, "offline")
            lookup.assert_not_called()
            self.assertEqual(home.compare(OFFLINE, "office.local").verdict, "unknown")
            route.side_effect = lambda address: RouteSelection("available" if address == "fe80::1%en0" else "unavailable")
            self.assertEqual(home.compare(OFFLINE, "office.local").verdict, "unknown")

    def test_a_name_without_an_address_now_is_routed_by_the_one_the_device_answered_at(self) -> None:
        with mock.patch.object(home_module, "host_networks", return_value=[ipaddress.ip_network(f"{DEVICE}/32")]):
            home = self.confirmed(OFFLINE, host="root@office.local")
        with mock.patch.object(home_module, "resolve_host_ips", return_value=()), \
                mock.patch.object(home_module, "select_route_to_address", return_value=RouteSelection("available")) as route:
            self.assertEqual(home.compare(OFFLINE, "office.local", unresolved=True).verdict, "unknown")
            route.assert_called_once_with(DEVICE)

    def test_direct_ethernet_needs_no_other_lan_address_to_enable_ssh(self) -> None:
        for host, source in (("169.254.5.6", "169.254.5.7"), ("fe80::1%en0", "fe80::2%en0")):
            device = FakeAcpDevice(mac_networks_before=("169.254.0.0/16", "fe80::/64"), ssh_open=False)
            recorder = RecordingCallbacks()
            home = HomeNetwork()
            with self.subTest(host=host), device.patched(), \
                    mock.patch.object(home_module, "select_route_to_address", return_value=RouteSelection("available", source=source)), \
                    mock.patch.object(machine, "link_local_interface_gone", return_value=None), \
                    mock.patch.object(machine, "tcp_connect_error", side_effect=ssh_off_connect), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as write:
                enable_ssh_with_port_preflight(host, "pw", home=home)
                write.assert_called_once()
                reboot_to_enable_ssh(host, "pw", wait=True, home=home, callbacks=recorder.callbacks())
                self.assertLess(device.now - device.requested_at, AWAY_LIMIT_SECONDS)
                self.assertFalse(any(fields.get("client_away") for _, _, fields in recorder.progress))


class HomeWaitTests(unittest.TestCase):
    """The wait's own clock; `away` lists when this computer is elsewhere."""

    def setUp(self) -> None:
        self.now = 0.0

        def sleep(seconds: float) -> None:
            self.now += seconds

        patcher = mock.patch.object(home_wait, "time", SimpleNamespace(monotonic=lambda: self.now, sleep=sleep))
        patcher.start()
        self.addCleanup(patcher.stop)

    def wait(self, seconds: float, *away: tuple[float, float], at: NetworkPlace = ELSEWHERE, **kwargs) -> tuple[HomeWait, RecordingCallbacks]:
        recorder = RecordingCallbacks()
        patcher = mock.patch.object(home_module, "read_network_place", side_effect=lambda: (
            at if any(start <= self.now < end for start, end in away) else AT_HOME))
        patcher.start()
        self.addCleanup(patcher.stop)
        return HomeWait(DEVICE, HomeNetwork(HOME), seconds, recorder.callbacks(), "verify_runtime_reboot", **kwargs), recorder

    def run_out(self, wait: HomeWait) -> float:
        while True:
            wait.away()
            if not wait.pause():
                return self.now

    def test_a_computer_that_stays_waits_as_long_as_it_was_told(self) -> None:
        wait, recorder = self.wait(60)
        self.assertEqual(self.run_out(wait), 60)
        self.assertEqual((recorder.messages, recorder.progress), ([], []))

    def test_time_away_does_not_count(self) -> None:
        for at in (ELSEWHERE, LOOKS_LIKE_HOME, OFFLINE):
            with self.subTest(at=at):
                self.now = 0.0
                wait, _recorder = self.wait(60, (10, 110), (130, 180), at=at)
                self.assertAlmostEqual(self.run_out(wait), 60 + 100 + 50, delta=2 * home_wait.POLL_SECONDS)

    def test_a_computer_that_never_comes_back_ends_it_too(self) -> None:
        wait, recorder = self.wait(60, (10, float("inf")))
        self.assertAlmostEqual(self.run_out(wait), 60 + AWAY_LIMIT_SECONDS, delta=home_wait.POLL_SECONDS)
        self.assertEqual(len(recorder.messages), 1)

    def test_the_limit_is_for_all_the_time_away_together(self) -> None:
        # Without it, a computer that keeps leaving could wait for hours.
        for away in (((10, 510), (520, 1020), (1030, 1530)), ((0, 645),)):
            with self.subTest(away=away):
                self.now = 0.0
                wait, _recorder = self.wait(60, *away)
                self.assertAlmostEqual(self.run_out(wait), 60 + AWAY_LIMIT_SECONDS, delta=home_wait.POLL_SECONDS)

    def test_leaving_just_before_the_deadline_keeps_the_normal_poll_interval(self) -> None:
        wait, _recorder = self.wait(60, (59.875, float("inf")))
        self.now = 59.875
        self.assertTrue(wait.away())
        self.assertTrue(wait.pause())
        self.assertEqual(self.now, 59.875 + home_wait.POLL_SECONDS)
        self.assertEqual(self.run_out(wait), 60 + AWAY_LIMIT_SECONDS)

    def test_returning_just_before_the_deadline_restores_the_fraction_left(self) -> None:
        wait, _recorder = self.wait(60, (59.875, 69.875))
        self.now = 59.875
        self.assertTrue(wait.away())
        self.assertTrue(wait.until_home())
        self.assertEqual(wait.left(), 0.125)
        self.assertEqual(self.run_out(wait), 70)

    def test_the_user_is_told_once_and_told_when_it_is_over(self) -> None:
        wait, recorder = self.wait(60, (0, 100), wifi_name="Office")
        self.run_out(wait)
        self.assertIn("left the device's network (its Wi-Fi network is \u201cOffice\u201d). Reconnect it", recorder.messages[0])
        self.assertIn("is back on the device's network", recorder.messages[1])
        self.assertEqual(len(recorder.messages), 2)
        self.assertEqual([(stage, fields) for _at, stage, fields in recorder.progress], [
            ("verify_runtime_reboot", {"client_away": True, "network_name": "Office"}),
            ("verify_runtime_reboot", {"client_away": False, "network_name": "Office"}),
        ])

    def test_a_moment_away_is_not_mentioned(self) -> None:
        # macOS leaves the device's Wi-Fi for a moment while its radio starts.
        wait, recorder = self.wait(60, (0, AWAY_HINT_SECONDS - 1))
        self.run_out(wait)
        self.assertEqual(recorder.messages, [])

    def test_until_home_ends_at_home_or_with_the_wait(self) -> None:
        wait, _recorder = self.wait(60, (0, 42))
        wait.away()
        self.assertTrue(wait.until_home())
        self.assertEqual(self.now, 45)
        self.now = 0.0
        wait, _recorder = self.wait(60, (0, float("inf")))
        wait.away()
        self.assertFalse(wait.until_home())


REFUSED, TIMEOUT, NO_ROUTE = "[Errno 61] Connection refused", "timed out", "[Errno 65] No route to host"
# Where the computer goes: its place, and what ports 22 and 5009 and ssh give
# there at the device's address.
AWAY = {
    "no network": (OFFLINE, "[Errno 51] Network is unreachable", "[Errno 51] Network is unreachable", SshAnswer.NONE),
    "another network": (ELSEWHERE, TIMEOUT, TIMEOUT, SshAnswer.NONE),
    "the same addresses, nobody there": (LOOKS_LIKE_HOME, NO_ROUTE, NO_ROUTE, SshAnswer.NONE),
    "the same addresses, a host refuses": (LOOKS_LIKE_HOME, REFUSED, REFUSED, SshAnswer.REFUSED),
    "the same addresses, a host has SSH": (LOOKS_LIKE_HOME, None, REFUSED, SshAnswer.REACHED),
}


class DiagnosisMovesTests(unittest.TestCase):
    """diagnose() while the computer goes along `path`, one place further after
    each count of connects in `moves`."""

    def setUp(self) -> None:
        self.path: tuple[str, ...] = ("home",)
        self.moves: tuple[int, ...] = ()
        self.steps, self.seen, self.ssh_on = 0, set[str](), True
        # One connect after the other, so a move falls between them too.
        pool = mock.MagicMock()
        pool.return_value.__enter__.return_value.submit = lambda run, *args: SimpleNamespace(result=lambda got=run(*args): got)
        for target, name, value in (
            (machine, "tcp_connect_error", self.connect), (machine, "ask_ssh", self.ask), (machine, "ThreadPoolExecutor", pool),
            (machine, "on_a_mac", lambda: True),
            (home_module, "read_network_place", lambda: AT_HOME if self.here() == "home" else AWAY[self.here()][0]),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def here(self) -> str:
        return self.path[sum(self.steps > move for move in self.moves)]

    def contact(self) -> str:
        self.steps += 1
        self.seen.add(self.here())
        return self.here()

    def connect(self, _host: str, port: int, _timeout: float) -> str | None:
        here = self.contact()
        if here == "home":
            return REFUSED if port == SSH_PORT and not self.ssh_on else None
        return AWAY[here][1 if port == SSH_PORT else 2]

    def ask(self, _host: str, _seconds: int) -> tuple[SshAnswer, str]:
        here = self.contact()
        return (AWAY[here][3] if here != "home" else SshAnswer.REACHED if self.ssh_on else SshAnswer.REFUSED), ""

    def check(self, away: str) -> None:
        elsewhere = {Verdict.OFFLINE, Verdict.OTHER_NETWORK, Verdict.UNKNOWN, Verdict.UNSETTLED}
        paths = ((away,), ("home", away), (away, "home"), ("home", "no network", away), (away, "no network", "home"))
        for self.ssh_on, needs, given, self.path in itertools.product(
            (True, False), (SSH_PORT, ACP_PORT), ((), (SSH_PORT,), (SSH_PORT, ACP_PORT)), paths,
        ):
            truth = Verdict.WORKS_NOW if self.ssh_on or needs == ACP_PORT else Verdict.SSH_OFF
            for self.moves in itertools.combinations_with_replacement(range(7), len(self.path) - 1):
                self.steps, self.seen = 0, set()
                attempts = {name: Attempt(self.connect("", port, 0)) for name, port in (("ssh", SSH_PORT), ("acp", ACP_PORT)) if port in given}
                found = diagnose(DEVICE, HomeNetwork(HOME), needs=needs, **attempts)
                allowed = ({truth} if "home" in self.seen else set()) | (elsewhere if self.seen - {"home"} else set())
                self.assertIn(found.verdict, allowed, (self.path, self.moves, needs, given, found.trace))

    def test_no_network(self) -> None:
        self.check("no network")

    def test_another_network(self) -> None:
        self.check("another network")

    def test_the_same_addresses_with_nobody_there(self) -> None:
        self.check("the same addresses, nobody there")

    def test_the_same_addresses_with_a_host_that_refuses(self) -> None:
        self.check("the same addresses, a host refuses")

    def test_the_same_addresses_with_a_host_that_has_ssh(self) -> None:
        self.check("the same addresses, a host has SSH")


class RestartMovesTests(unittest.TestCase):
    def test_another_airport_cannot_verify_ssh_after_the_mac_leaves(self) -> None:
        # The new boot answered ACP here. Then the Mac joined another LAN
        # where an AirPort at the same address has the requested SSH setting.
        for enable in (True, False):
            device = FakeAcpDevice(ssh_open=not enable, ssh_up_after_boot=None if enable else 10.0)
            recorder = RecordingCallbacks()
            original = device.tcp_connect_error
            moved = False

            def connect(host, port, timeout=2.0):
                nonlocal moved
                if device.served_new_boot:
                    moved = True
                    return None if enable else REFUSED
                return original(host, port, timeout)

            device.tcp_connect_error = connect
            # Leave after the boot proof. The other AirPort answers ACP too,
            # with its own MAC, so it cannot establish the replacement LAN.
            original_read = device.get_properties
            def read(*args, **kwargs):
                if moved:
                    return {"waMA": bytes.fromhex("020000000009")}
                return original_read(*args, **kwargs)

            device.get_properties = read
            device.network_place = lambda: LOOKS_LIKE_HOME if moved else AT_HOME
            with self.subTest(enable=enable), device.patched():
                with self.assertRaises(RebootFlowError) as raised:
                    reboot_device(DEVICE, "pw", wait=True, expect_ssh=enable, callbacks=recorder.callbacks())
                self.assertEqual(raised.exception.code, "restart_not_checked")
                self.assertEqual(recorder.measurement("reboot_cycle")["result"], "ssh_not_checked")

    def test_no_answer_counts_when_the_computer_left_while_it_came(self) -> None:
        turned_down = "[Errno 65] No route to host, without looking for the device"
        for error, expect_ssh, elsewhere in ((None, True, Verdict.WORKS_NOW), (REFUSED, False, Verdict.SSH_OFF),
                                             (turned_down, True, Verdict.WORKS_NOW), (turned_down, False, Verdict.SSH_OFF)):
            now = [AT_HOME]

            def leave(answer, now=now):
                now[0] = LOOKS_LIKE_HOME
                return answer

            other = machine.Diagnosis(DEVICE, elsewhere, machine.Evidence())
            with self.subTest(error=error, expect_ssh=expect_ssh), \
                    mock.patch.object(home_module, "read_network_place", side_effect=lambda now=now: now[0]), \
                    mock.patch.object(reboot_module, "tcp_connect_error", side_effect=lambda *_args, error=error: leave(error)), \
                    mock.patch.object(reboot_module, "diagnose", side_effect=lambda *_args, other=other, **_kwargs: leave(other)):
                wait = HomeWait(DEVICE, HomeNetwork(HOME), 60, RecordingCallbacks().callbacks(), "wait_for_reboot_up")
                ssh_on, found = reboot_module._port_22_after_restart(DEVICE, wait, expect_ssh=expect_ssh)
                self.assertIsNone(ssh_on)
                self.assertIs(found.verdict, Verdict.OTHER_NETWORK)

    def restart(self, kind: str, leaves: float, back: float | None, mode: str):
        """A restart the device finishes, with the computer away from `leaves`
        to `back` seconds after the request."""
        now, port_22, port_5009, _asked = AWAY[kind]
        device = FakeAcpDevice(ssh_open=mode != "enable", ssh_up_after_boot=None if mode == "disable" else 10.0)

        def away() -> bool:
            at = device.now - device.requested_at if device.requested_at is not None else -1
            return at >= leaves and (back is None or at < back)

        real_22, real_acp = device.tcp_connect_error, device.acp_connect_error
        device.tcp_connect_error = lambda host, port, timeout=2.0: port_22 if away() else real_22(host, port, timeout)
        device.tcp_open = lambda host, port, timeout=2.0, inner=device.tcp_open: port_22 is None if away() else inner(host, port, timeout)
        device.acp_connect_error = lambda host: (port_5009 or TIMEOUT) if away() else real_acp(host)
        device.network_place = lambda: now if away() else AT_HOME
        device.local_lan_networks = lambda: (now if away() else AT_HOME).networks
        ask = mock.Mock(side_effect=lambda host, _seconds: (
            {None: SshAnswer.REACHED, REFUSED: SshAnswer.REFUSED}.get(device.tcp_connect_error(host, 22), SshAnswer.NONE), ""))
        recorder = RecordingCallbacks()
        with device.patched(), mock.patch.object(machine, "ask_ssh", ask), mock.patch.object(machine, "on_a_mac", return_value=True):
            try:
                if mode == "enable":
                    reboot_to_enable_ssh(DEVICE, "pw", wait=True, callbacks=recorder.callbacks())
                else:
                    reboot_device(DEVICE, "pw", wait=True, callbacks=recorder.callbacks(), expect_ssh=mode != "disable")
            except RebootFlowError as exc:
                return exc, recorder
        return None, recorder

    def check_coming_back(self, mode: str) -> None:
        for kind, leaves in itertools.product(AWAY, range(1, 120, 9)):
            for back in (leaves + 20, leaves + 150):
                with self.subTest(kind=kind, leaves=leaves, back=back):
                    error, _recorder = self.restart(kind, leaves, back, mode)
                    self.assertIsNone(error)

    def check_staying_away(self, mode: str) -> None:
        for kind, leaves in itertools.product(AWAY, range(1, 120, 9)):
            if kind == "no network" and leaves < 46:
                # The device may be this computer's only way to a network, so
                # its restart looks the same: services.reboot says only "if".
                continue
            with self.subTest(kind=kind, leaves=leaves):
                error, _recorder = self.restart(kind, leaves, None, mode)
                if error is None:
                    # The device was seen to finish before the computer left.
                    self.assertGreater(leaves, 46)
                    continue
                self.assertIn(error.code, ("client_left_network", "restart_not_checked"))
                self.assertNotIn("nplug", str(error))

    def test_a_restart_goes_on_when_the_computer_comes_back(self) -> None:
        self.check_coming_back("restart")

    def test_turning_ssh_on_goes_on_when_the_computer_comes_back(self) -> None:
        self.check_coming_back("enable")

    def test_turning_ssh_off_goes_on_when_the_computer_comes_back(self) -> None:
        self.check_coming_back("disable")

    def test_a_restart_the_computer_left_for_good_says_so(self) -> None:
        self.check_staying_away("restart")

    def test_turning_ssh_on_says_that_the_computer_left_for_good(self) -> None:
        self.check_staying_away("enable")

    def test_turning_ssh_off_says_that_the_computer_left_for_good(self) -> None:
        self.check_staying_away("disable")


if __name__ == "__main__":
    unittest.main()
