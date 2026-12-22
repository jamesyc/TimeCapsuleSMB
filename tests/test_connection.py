"""checks.connection: why this computer does not reach the device.

RuleTests walks decide() over every combination of what the probes can
return and checks what each verdict promises. DiagnoseTests runs the machine
on named situations, WordsTests reads what users see, and the rest covers ssh
as a second opinion and Checkup's SSH line.
"""
from __future__ import annotations

import ipaddress
import itertools
import os
import random
import stat
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest import mock

from timecapsulesmb.checks import connection
from timecapsulesmb.checks.connection import (
    Attempt,
    Evidence,
    Probe,
    SshAnswer,
    Verdict,
    ask_ssh,
    check_ssh_login,
    decide,
    diagnose,
    ssh_answer,
)
from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.network import SSH_PORT, LocalInterfaceNetwork, NetworkPlace, PlaceComparison
from timecapsulesmb.core.install import APP_CLIENT
from timecapsulesmb.core.net import RouteSelection
from timecapsulesmb.device.probe import SshCommandProbeResult
from timecapsulesmb.integrations.acp import ACP_PORT
from timecapsulesmb.transport.errors import (
    SshAlgorithmNegotiationError,
    SshAuthenticationError,
    SshCommandTimeout,
    SshConnectTimeout,
    SshError,
    SshLocalNetworkFilteredError,
    SshNetworkError,
)
from timecapsulesmb.transport.local import Router
from timecapsulesmb.transport.ssh import SshConnection

NO_ROUTE = "[Errno 65] No route to host"
TURNED_DOWN = f"{NO_ROUTE}, without looking for the device"
UNREACHABLE = "[Errno 51] Network is unreachable"
MISSING_NAME = "[Errno 8] nodename nor servname provided, or not known"
# What a connect can get.
OPEN = Attempt(None)
REFUSED = Attempt("[Errno 61] Connection refused")
TIMEOUT = Attempt("timed out")
DOWN = Attempt("[Errno 64] Host is down")
NOBODY = Attempt(NO_ROUTE)
HERE = Attempt(TURNED_DOWN)
UNCLEAR = Attempt(f"{NO_ROUTE}, for an unknown reason")
NAMELESS = Attempt(MISSING_NAME)
PARTLY_HERE = Attempt(f"{TURNED_DOWN}; {UNREACHABLE}")
NOT_PERMITTED = Attempt("[Errno 1] Operation not permitted")
KILLED = Attempt("[Errno 9] Bad file descriptor")
NO_NETWORK = Attempt(UNREACHABLE)
NO_ADDRESS = Attempt("[Errno 49] Can't assign requested address")
ODD = Attempt("[Errno 24] Too many open files")
ATTEMPTS = (OPEN, REFUSED, TIMEOUT, DOWN, NOBODY, HERE, UNCLEAR, NAMELESS, PARTLY_HERE, NOT_PERMITTED, KILLED, NO_NETWORK,
            NO_ADDRESS, ODD)
LATER = (OPEN, REFUSED, TIMEOUT, DOWN, NOBODY, HERE, NO_NETWORK)
HOME = PlaceComparison("same", "router")
NEW_ROUTER = PlaceComparison("moved", "router")
ELSEWHERE = PlaceComparison("moved", "subnet")
OFFLINE = PlaceComparison("offline", "no_address")
NOWHERE_KNOWN = PlaceComparison("unknown")
PLACES = ((HOME, False), (HOME, True), (NEW_ROUTER, False), (ELSEWHERE, False), (OFFLINE, False), (OFFLINE, True),
          (NOWHERE_KNOWN, False))


def walks(e: Evidence, answers, probes: tuple[Probe, ...] = ()):
    """Branch only when decide asks for a probe. Each reachable history
    runs once, even if many unused combinations would lead to it."""
    step = decide(e)
    if isinstance(step, Verdict):
        yield step, e, probes
        return
    assert step not in probes, f"{step} asked twice: {probes}"
    choices = answers[step]
    if step is Probe.LOOK_AGAIN and (e.ssh, e.acp) not in choices:
        choices = (*choices, (e.ssh, e.acp))
    for answer in choices:
        if step is Probe.TRY_SSH:
            child = replace(e, ssh=answer, seen=(answer, *e.seen))
        elif step is Probe.TRY_ACP:
            child = replace(e, acp=answer, seen=(*e.seen, answer), acp_seen=(*e.acp_seen, answer))
        elif step is Probe.READ_PLACE:
            child = replace(e, place=answer[0], vpn=answer[1])
        elif step is Probe.ASK_SSH:
            child = replace(e, asked=answer)
        else:
            child = replace(e, ssh=answer[0], acp=answer[1], looked_again=True,
                            seen=(*e.seen, *answer), acp_seen=(*e.acp_seen, answer[1]))
        yield from walks(child, answers, (*probes, step))


class RuleTests(unittest.TestCase):
    """What each verdict promises, whatever the probes return."""

    @staticmethod
    def broken(verdict: Verdict, e: Evidence, probes: tuple[Probe, ...]) -> list[str]:
        needed = e.ssh if e.needs == SSH_PORT else e.acp
        port_answers = e.ssh.answered or e.acp.answered
        rules = {
            "a needed port that opens means carry on":
                not needed.opened or verdict is Verdict.WORKS_NOW or e.place is NEW_ROUTER,
            "carry on only then, or when ssh gets in for work that runs over ssh":
                verdict is not Verdict.WORKS_NOW or needed.opened
                or (e.needs == SSH_PORT and e.asked is SshAnswer.REACHED),
            "every verdict that leads to an unplug is seen twice":
                verdict not in (Verdict.ACP_STUCK, Verdict.SILENT) or e.looked_again,
            "silence: at home, nothing answered, ssh neither on a Mac, and no error of this computer's own":
                verdict is not Verdict.SILENT or (
                    e.place.verdict == "same" and all(attempt.silent for attempt in e.seen)
                    and (not e.mac or e.asked is SshAnswer.NONE)),
            "a stuck ACPd: its port timed out each time, another port answered, nobody saw it healthy":
                verdict is not Verdict.ACP_STUCK or (
                    all(attempt.timed_out for attempt in e.acp_seen) and e.ssh.answered and not e.acpd_healthy
                    and e.place.evidence != "subnet"),
            "a firewall that stops only this program is seen twice, unless an error or the route names it":
                verdict is not Verdict.FILTERED or e.looked_again or e.vpn or e.asked is SshAnswer.FILTERED or e.acp.opened
                or any(attempt.filtered or attempt.turned_down for attempt in e.seen),
            "no network here: never when a port opened":
                verdict is not Verdict.OFFLINE or not (e.ssh.opened or e.acp.opened),
            "another network with the same addresses: no answer counts but ACP's, or an ACPd seen through SSH":
                e.place is not NEW_ROUTER or e.acp.opened or e.acpd_healthy or verdict is Verdict.OTHER_NETWORK,
            "every verdict knows where this computer is": e.place is not None,
            "the path to ACP is to blame only when ACPd was seen healthy":
                verdict is not Verdict.ACP_PATH_BLOCKED or e.acpd_healthy,
            "SSH is off only after a refusal, with ACP open":
                verdict is not Verdict.SSH_OFF or (e.acp.opened and (e.ssh.refused or e.asked is SshAnswer.REFUSED)),
            "asking to turn SSH on without a refusal: ssh got no answer either":
                verdict is not Verdict.SSH_SILENT or e.asked is SshAnswer.NONE,
            "blaming this Mac: it turned a connect down, and no port answered":
                verdict is not Verdict.REFUSED_HERE or (
                    not port_answers and any(attempt.turned_down for attempt in (e.ssh, e.acp))),
            "another network, or none, never when ACP opens here":
                verdict not in (Verdict.OTHER_NETWORK, Verdict.OFFLINE) or not e.acp.opened,
            "no network connection only without a VPN either":
                verdict is not Verdict.OFFLINE or not e.vpn,
            "a name is not found only when a lookup failed":
                verdict is not Verdict.NAME_NOT_FOUND or e.ssh.unresolved or e.acp.unresolved,
            "elsewhere than on a Mac ssh is asked only when ACP opens":
                e.mac or Probe.ASK_SSH not in probes or e.acp.opened,
            "at most five probes": len(probes) <= 5,
        }
        return [rule for rule, holds in rules.items() if not holds]

    def test_every_combination_keeps_every_promise(self) -> None:
        seen: set[Verdict] = set()
        # The repeat may also give the very same pair, including errors
        # outside LATER. Add that pair at the branch that knows the first look.
        for needs, mac, healthy in ((SSH_PORT, True, False), (SSH_PORT, False, False), (ACP_PORT, True, False),
                                    (ACP_PORT, True, True)):
            start = Evidence(needs=needs, mac=mac, acpd_healthy=healthy)
            answers = {
                Probe.TRY_SSH: (OPEN,) if healthy else ATTEMPTS,
                Probe.TRY_ACP: ATTEMPTS,
                Probe.READ_PLACE: PLACES,
                Probe.ASK_SSH: SshAnswer,
                Probe.LOOK_AGAIN: tuple(itertools.product(LATER, LATER)),
            }
            for verdict, e, probes in walks(start, answers):
                self.assertEqual(self.broken(verdict, e, probes), [], (verdict, e))
                seen.add(verdict)
        # Those are for what came between looks, not a look's.
        self.assertEqual(seen, set(Verdict) - {Verdict.INTERFACE_GONE, Verdict.UNSETTLED, Verdict.SLEPT})

    def test_lost_packets_blame_neither_a_healthy_device_nor_this_mac(self) -> None:
        # Each connect needs one SYN and its answer to cross the link. A 2 s
        # connect gets two chances, the second look's 5 s one five. Before the
        # second look, 344 in 10,000 told the user to unplug.
        rng, loss, runs, wrong = random.Random(1), 0.1, 20000, 0

        def crosses(chances: int) -> bool:
            return any(rng.random() > loss and rng.random() > loss for _ in range(chances))

        # Five binary outcomes give only 32 different inputs to decide.
        # Keep every random draw and weight its verdict by its frequency.
        draws = Counter((
            REFUSED if crosses(2) else TIMEOUT, OPEN if crosses(2) else TIMEOUT,
            SshAnswer.REFUSED if crosses(5) else SshAnswer.NONE,
            (REFUSED if crosses(5) else TIMEOUT, OPEN if crosses(5) else TIMEOUT),
        ) for _ in range(runs))
        for (ssh, acp, asked, later), count in draws.items():
            answers = {
                Probe.TRY_SSH: (ssh,), Probe.TRY_ACP: (acp,), Probe.READ_PLACE: ((HOME, False),),
                Probe.ASK_SSH: (asked,), Probe.LOOK_AGAIN: (later,),
            }
            verdict, _e, _probes = next(walks(Evidence(mac=True), answers))
            if verdict in (Verdict.ACP_STUCK, Verdict.SILENT, Verdict.FILTERED):
                wrong += count
        self.assertLess(wrong * 10_000 / runs, 5)


class DiagnoseTests(unittest.TestCase):
    """The whole machine on one situation, with fake probes."""

    def diagnose(self, *, ssh=TIMEOUT, acp=TIMEOUT, later=None, place=(HOME, False), moves=(), asked=SshAnswer.NONE,
                 mac=True, host="10.0.0.2", gone=None, **kwargs):
        """`later` is what the ports give from the second connect on. `moves`:
        this computer's place after each look, the last one staying."""
        given = {name: kwargs.pop(f"given_{name}", None) for name in ("ssh", "acp")}
        connects = {SSH_PORT: int(given["ssh"] is not None), ACP_PORT: int(given["acp"] is not None)}

        def connect(_host: str, port: int, _timeout: float) -> str | None:
            connects[port] += 1
            first = connects[port] == 1
            attempt = {SSH_PORT: ssh, ACP_PORT: acp}[port] if first or later is None else later[port == ACP_PORT]
            return attempt.error

        self.connect = mock.Mock(side_effect=connect)
        self.asked = mock.Mock(return_value=(asked, "ssh: connect to host 10.0.0.2 port 22: Operation timed out"))
        # A look compares the place it began at, then the place after it.
        begin, reads = [place, *moves], []
        for number, start in enumerate(begin):
            reads += [start, begin[min(number + 1, len(begin) - 1)]]
        self.places = mock.Mock(side_effect=[{"place": now, "vpn": vpn} for now, vpn in reads])
        with mock.patch.object(connection, "on_a_mac", return_value=mac), \
                mock.patch.object(connection, "tcp_connect_error", self.connect), \
                mock.patch.object(connection, "ask_ssh", self.asked), \
                mock.patch.object(connection, "_compare_place", self.places), \
                mock.patch.object(connection, "link_local_interface_gone", return_value=gone):
            return diagnose(f"root@{host}", HomeNetwork(), **given, **kwargs)

    def verdicts(self, cases) -> None:
        for name, verdict, situation in cases:
            with self.subTest(name):
                self.assertIs(self.diagnose(**situation).verdict, verdict)

    def test_a_program_this_mac_refuses(self) -> None:
        self.verdicts((
            ("both ports turned down", Verdict.REFUSED_HERE, {"ssh": HERE, "acp": HERE}),
            ("over IPv4, with no IPv6 network", Verdict.REFUSED_HERE, {"ssh": PARTLY_HERE, "acp": PARTLY_HERE}),
            ("a device that went down gives no route too, but the Mac looked for it", Verdict.SILENT, {"ssh": NOBODY, "acp": NOBODY}),
            ("the same error on Linux is silence", Verdict.SILENT, {"ssh": NOBODY, "acp": NOBODY, "mac": False}),
            ("no route that cannot be explained is no silence", Verdict.UNKNOWN, {"ssh": UNCLEAR, "acp": UNCLEAR}),
            ("a rule for port 22 only, for work that runs over ssh", Verdict.WORKS_NOW,
             {"ssh": NOT_PERMITTED, "acp": OPEN, "asked": SshAnswer.REACHED}),
        ))
        # It is known at once: nothing else is contacted.
        self.diagnose(ssh=HERE, acp=HERE)
        self.asked.assert_not_called()
        self.assertEqual(self.connect.call_count, 2)

    def test_a_firewall_or_vpn_here(self) -> None:
        self.verdicts((
            ("not permitted", Verdict.FILTERED, {"ssh": NOT_PERMITTED, "acp": NOT_PERMITTED}),
            ("the socket killed", Verdict.FILTERED, {"ssh": KILLED, "acp": KILLED}),
            ("the route goes into a VPN", Verdict.FILTERED, {"place": (HOME, True)}),
            ("a VPN is the only network", Verdict.FILTERED, {"place": (OFFLINE, True)}),
            ("only this program's packets are dropped", Verdict.WORKS_NOW, {"asked": SshAnswer.REACHED}),
            ("the same for work that needs ACP", Verdict.FILTERED, {"asked": SshAnswer.REACHED, "needs": ACP_PORT}),
            ("ssh is filtered as well", Verdict.FILTERED, {"asked": SshAnswer.FILTERED}),
            ("only ACP's port turned down, and the device refuses the other", Verdict.FILTERED, {"ssh": REFUSED, "acp": HERE}),
            ("the same with SSH on", Verdict.FILTERED, {"ssh": OPEN, "acp": HERE, "needs": ACP_PORT}),
            ("turned down once, then timed out like a stuck ACPd", Verdict.ACP_STUCK,
             {"ssh": REFUSED, "acp": Attempt(f"{TURNED_DOWN}; timed out"), "later": (REFUSED, TIMEOUT)}),
            ("only ACP's port, with ACPd seen healthy", Verdict.ACP_PATH_BLOCKED,
             {"ssh": OPEN, "needs": ACP_PORT, "acpd_healthy": True}),
            # The healthy ACPd was seen through SSH, so the device is here.
            ("the same behind a new router", Verdict.ACP_PATH_BLOCKED,
             {"ssh": OPEN, "needs": ACP_PORT, "acpd_healthy": True, "place": (NEW_ROUTER, False)}),
        ))

    def test_a_device_that_is_down_or_elsewhere(self) -> None:
        self.verdicts((
            ("off", Verdict.SILENT, {"later": (DOWN, DOWN)}),
            ("off, on Linux", Verdict.SILENT, {"acp": NOBODY, "mac": False}),
            ("off, and nothing says this is its network", Verdict.UNKNOWN, {"place": (NOWHERE_KNOWN, False)}),
            ("this computer has no network", Verdict.OFFLINE, {"ssh": NO_NETWORK, "acp": NO_NETWORK, "place": (OFFLINE, False)}),
            ("this computer is on another network", Verdict.OTHER_NETWORK, {"place": (ELSEWHERE, False)}),
            ("another network with the same addresses", Verdict.OTHER_NETWORK, {"place": (NEW_ROUTER, False)}),
            ("where another host refuses", Verdict.OTHER_NETWORK, {"ssh": REFUSED, "place": (NEW_ROUTER, False)}),
            ("the name has no address", Verdict.NAME_NOT_FOUND, {"ssh": NAMELESS, "host": "tc.lan"}),
            ("an address on an adapter that is gone", Verdict.INTERFACE_GONE, {"gone": "en8"}),
        ))

    def test_a_device_that_is_partly_up(self) -> None:
        # configure and set-ssh meet these: SSH_OFF is their go-ahead.
        self.verdicts((
            ("SSH is off", Verdict.SSH_OFF, {"ssh": REFUSED, "acp": OPEN}),
            ("SSH is on behind a slow link", Verdict.WORKS_NOW, {"acp": OPEN, "asked": SshAnswer.REACHED}),
            ("SSH answers nobody", Verdict.SSH_SILENT, {"acp": OPEN}),
            ("SSH is off, seen only by ssh", Verdict.SSH_OFF, {"acp": OPEN, "ssh": HERE, "asked": SshAnswer.REFUSED}),
            ("ACPd is stuck", Verdict.ACP_STUCK, {"ssh": REFUSED}),
            ("one lost packet", Verdict.SSH_OFF, {"ssh": REFUSED, "later": (REFUSED, OPEN)}),
            ("both first connects lost, and ssh refused", Verdict.SSH_OFF, {"asked": SshAnswer.REFUSED, "later": (REFUSED, OPEN)}),
            ("nothing listens yet", Verdict.NOT_LISTENING, {"ssh": REFUSED, "acp": REFUSED}),
            ("only ACP refuses", Verdict.NOT_LISTENING, {"acp": REFUSED}),
        ))

    def test_a_mac_that_has_just_woken_up_gets_a_second_look(self) -> None:
        found = self.diagnose(ssh=NO_NETWORK, acp=NO_NETWORK, place=(NOWHERE_KNOWN, False), later=(OPEN, OPEN))
        self.assertIs(found.verdict, Verdict.WORKS_NOW)
        self.assertEqual({call.args[2] for call in self.connect.call_args_list[2:]}, {connection.LOOK_AGAIN_TIMEOUT_SECONDS})

    def test_a_look_that_ended_somewhere_else_starts_over(self) -> None:
        for name, situation, verdict in (
            ("slept, and woke up on another network", {"moves": [(ELSEWHERE, False)]}, Verdict.OTHER_NETWORK),
            ("lost its network after port 22 refused", {"ssh": REFUSED, "acp": NO_NETWORK, "moves": [(OFFLINE, False)],
                                                        "later": (NO_NETWORK, NO_NETWORK)}, Verdict.OFFLINE),
            ("came home after port 22 of another host refused",
             {"ssh": REFUSED, "acp": OPEN, "place": (NEW_ROUTER, False), "moves": [(HOME, False)], "later": (OPEN, OPEN)}, Verdict.WORKS_NOW),
            ("got its network back", {"ssh": NO_NETWORK, "acp": NO_NETWORK, "place": (OFFLINE, False), "moves": [(HOME, False)],
                                      "later": (REFUSED, OPEN)}, Verdict.SSH_OFF),
            ("went to another network and came home", {"moves": [(ELSEWHERE, False), (HOME, False)], "later": (OPEN, OPEN)}, Verdict.WORKS_NOW),
        ):
            with self.subTest(name):
                said: list[str] = []
                found = self.diagnose(say=said.append, **situation)
                self.assertIs(found.verdict, verdict)
                # Nothing of the look before the move is left.
                self.assertLessEqual(len(found.evidence.seen), 4)
                self.assertTrue([line for line in said if "network changed" in line])

    def test_a_computer_that_keeps_moving_gets_no_verdict_on_the_device(self) -> None:
        elsewhere = [(PlaceComparison("unknown", "known_router", router_now=f"aa:00:00:00:00:0{n}"), False) for n in range(3)]
        found = self.diagnose(moves=elsewhere)
        self.assertIs(found.verdict, Verdict.UNSETTLED)
        self.assertEqual((found.code, found.unplug_may_help, found.own_fault), ("check_interrupted", False, True))
        self.assertIn("network changed while the device was being checked", found.message)

    def test_only_a_silence_the_caller_saw_is_taken_over(self) -> None:
        # Another connect costs seconds for a silence, and nothing for an
        # answer, which may be from where this computer was.
        self.diagnose(given_ssh=TIMEOUT, given_acp=TIMEOUT)
        self.assertEqual(self.connect.call_count, 2)
        for given in (REFUSED, OPEN):
            self.assertIs(self.diagnose(given_ssh=given, acp=OPEN, later=(OPEN, OPEN)).verdict, Verdict.WORKS_NOW)
        # Nor is a silence once this computer is seen to have moved.
        found = self.diagnose(given_ssh=TIMEOUT, given_acp=TIMEOUT, place=(ELSEWHERE, False), moves=[(HOME, False)], later=(REFUSED, OPEN))
        self.assertIs(found.verdict, Verdict.SSH_OFF)
        self.assertEqual(found.evidence.seen, (REFUSED, OPEN))

    def test_a_missing_name_is_looked_up_once(self) -> None:
        self.assertIs(self.diagnose(given_ssh=NAMELESS, host="tc.local").verdict, Verdict.NAME_NOT_FOUND)
        self.connect.assert_not_called()
        self.asked.assert_not_called()

    def test_ssh_gets_longer_when_the_device_is_known_to_be_up(self) -> None:
        self.diagnose(acp=OPEN)
        self.asked.assert_called_once_with("10.0.0.2", connection.SSH_ANSWER_CONNECT_SECONDS)
        self.diagnose()
        self.asked.assert_called_once_with("10.0.0.2", connection.SSH_SILENCE_CONNECT_SECONDS)

    def test_the_user_hears_of_what_takes_seconds(self) -> None:
        said: list[str] = []
        self.diagnose(say=said.append)
        self.assertEqual(said, ["Checking whether ssh reaches the device...", "Checking the connection again..."])
        self.diagnose(ssh=HERE, acp=HERE, say=said.append)
        self.assertEqual(len(said), 2)


class ComparePlaceTests(unittest.TestCase):
    def place(self, host="10.0.0.2", *, source="10.0.0.50", unresolved=False):
        lan = LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24"))
        tunnel = LocalInterfaceNetwork("utun4", "100.64.0.7", ipaddress.ip_network("100.64.0.7/32"))
        now = NetworkPlace((lan,), (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))
        with mock.patch.object(connection, "local_interface_networks", return_value=(lan, tunnel)), \
                mock.patch.object(connection, "select_route_to_address", return_value=RouteSelection("available", source=source)), \
                mock.patch("timecapsulesmb.checks.home.host_networks", side_effect=lambda name: [ipaddress.ip_network(name)]) as names:
            return connection._compare_place(host, HomeNetwork("aa:00:00:00:00:01"), now, unresolved=unresolved), names

    def test_the_network_and_the_route_are_compared(self) -> None:
        read, _names = self.place()
        self.assertEqual((read["place"].verdict, read["vpn"], read["networks"]), ("same", False, "10.0.0.0/24"))
        read, _names = self.place(source="100.64.0.7")
        self.assertTrue(read["vpn"])

    def test_a_name_without_an_address_is_not_looked_up_again(self) -> None:
        read, names = self.place("tc.local", unresolved=True)
        self.assertEqual((read["place"].verdict, read["vpn"]), ("unknown", False))
        names.assert_not_called()


def found(verdict: Verdict, *, host="10.0.0.2", ssh=TIMEOUT, acp=TIMEOUT, place=HOME, vpn=False, asked=None, ssh_said="", gone=None):
    e = Evidence(ssh=ssh, acp=acp, place=place, vpn=vpn, networks="192.168.1.0/24", asked=asked, seen=(ssh, acp), acp_seen=(acp,), interface_gone=gone)
    return connection.Diagnosis(host, verdict, e, ssh_said=ssh_said)


class WordsTests(unittest.TestCase):
    """What users read."""

    def setUp(self) -> None:
        for patcher in (mock.patch("timecapsulesmb.core.install.sys.platform", "darwin"),
                        mock.patch("timecapsulesmb.transport.errors.sys.platform", "darwin"),
                        mock.patch.object(connection, "has_local_network_setting", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_command_this_mac_refuses_says_what_it_saw(self) -> None:
        block = found(Verdict.REFUSED_HERE, ssh=HERE, acp=HERE)
        for client in ({}, {"TCAPSULE_CLIENT": "homebrew"}):
            with self.subTest(client=client), mock.patch.dict(os.environ, client):
                self.assertEqual(block.code, "acp_no_route")
                self.assertEqual(block.message, "This Mac did not let tcapsule connect to 10.0.0.2.")
                self.assertEqual(block.detail, 'It got "No route to host" without looking for the device on the network.')
                self.assertEqual(block.line, f"{block.message}\n{block.detail}\n\n{connection.CLI_NO_ROUTE_CHECKS}")
        # Nothing here knows which app started the command, and macOS may be asking.
        self.assertIn("if you did not run this in Apple's Terminal or over SSH", connection.CLI_NO_ROUTE_CHECKS)
        self.assertIn("If macOS is asking about it now, choose Allow", connection.CLI_NO_ROUTE_CHECKS)

    def test_the_app_names_its_setting_only_where_macos_has_it(self) -> None:
        block = found(Verdict.REFUSED_HERE, ssh=HERE, acp=HERE)
        with mock.patch.dict(os.environ, {"TCAPSULE_CLIENT": APP_CLIENT}):
            # A firewall or a VPN looks the same, so nothing says which it was.
            self.assertEqual(block.message, "This Mac did not let TimeCapsuleSMB connect to 10.0.0.2.")
            self.assertIn("System Settings > Privacy & Security > Local Network", block.line)
            self.assertIn("Also turn off any VPN or firewall", block.line)
            with mock.patch.object(connection, "has_local_network_setting", return_value=False):
                self.assertEqual(block.code, "local_network_filtered")
                self.assertEqual(block.message, "This Mac did not let TimeCapsuleSMB connect to 10.0.0.2.")
                self.assertNotIn("Local Network", f"{block.message} {block.detail} {block.line}")

    def test_which_macs_have_the_setting(self) -> None:
        for platform, release, has in (("darwin", "24.0.0", True), ("darwin", "26.1.0", True), ("darwin", "23.6.0", False),
                                       ("darwin", "21.6.0", False), ("linux", "6.12.25-v8+", False)):
            with self.subTest(platform=platform, release=release), \
                    mock.patch.object(connection, "on_a_mac", return_value=platform == "darwin"), \
                    mock.patch.object(connection.os, "uname", return_value=mock.Mock(release=release)):
                self.assertEqual(self._real_setting(), has)

    _real_setting = staticmethod(connection.has_local_network_setting)

    def test_each_verdict_says_only_what_was_seen(self) -> None:
        for diagnosis, code, message, fact in (
            (found(Verdict.SSH_OFF, ssh=REFUSED, acp=OPEN), "ssh_disabled", "SSH is turned off on the device.", "SSH port 22 is closed"),
            (found(Verdict.SSH_SILENT, acp=OPEN), "ssh_not_answering", "its SSH port does not", "SSH port 22 does not (timed out)"),
            (found(Verdict.ACP_STUCK, ssh=REFUSED), "acpd_broken", "its AirPort service does not", "(timed out), while SSH port 22 refused"),
            (found(Verdict.ACP_STUCK, ssh=OPEN), "acpd_broken", "its AirPort service does not", "SSH port 22 accepted a connection"),
            (found(Verdict.ACP_PATH_BLOCKED, ssh=OPEN), "acp_unreachable", "although the device's own ACP works", "10.0.0.2"),
            (found(Verdict.NOT_LISTENING, ssh=REFUSED, acp=REFUSED), "device_unreachable", "Something answers at the device's address",
             "Neither SSH port 22 nor AirPort ACP port 5009 is reachable at 10.0.0.2 ([Errno 61] Connection refused)."),
            (found(Verdict.NOT_LISTENING, ssh=OPEN, acp=REFUSED), "device_unreachable", "This Mac reaches SSH on the device, but not AirPort ACP.",
             "At 10.0.0.2, SSH port 22 opens and AirPort ACP port 5009 refuses connections."),
            (found(Verdict.NOT_LISTENING, ssh=OPEN, acp=UNCLEAR), "device_unreachable", "This Mac reaches SSH on the device, but not AirPort ACP.",
             "AirPort ACP port 5009 does not open ([Errno 65] No route to host, for an unknown reason)."),
            (found(Verdict.WORKS_NOW, ssh=OPEN, acp=OPEN), "device_unreachable", "The device answers now, although it did not a moment ago.", ""),
            (found(Verdict.OTHER_NETWORK, place=ELSEWHERE), "device_off_network", "The device's address is not on this Mac's network.",
             "10.0.0.2 is not on this Mac's network (192.168.1.0/24)."),
            (found(Verdict.OTHER_NETWORK, place=NEW_ROUTER), "device_off_network", "although the addresses look alike", ""),
            (found(Verdict.OFFLINE, place=OFFLINE), "client_offline", "This Mac has no network connection.", ""),
            (found(Verdict.FILTERED, ssh=NOT_PERMITTED), "local_network_filtered", "A VPN, firewall or security app",
             "Neither SSH port 22 nor AirPort ACP port 5009 is reachable at 10.0.0.2 ([Errno 1] Operation not permitted; timed out)."),
            # One port answered: never "neither is reachable".
            (found(Verdict.FILTERED, ssh=NOT_PERMITTED, acp=OPEN), "local_network_filtered", "A VPN, firewall or security app",
             "At 10.0.0.2, SSH port 22 does not open ([Errno 1] Operation not permitted) and AirPort ACP port 5009 opens."),
            (found(Verdict.FILTERED, ssh=REFUSED, acp=HERE), "local_network_filtered", "A VPN, firewall or security app",
             "At 10.0.0.2, SSH port 22 refuses connections and AirPort ACP port 5009 does not open ("),
            (found(Verdict.FILTERED, vpn=True), "local_network_filtered", "sends its traffic for 10.0.0.2 into a VPN", ""),
            (found(Verdict.NAME_NOT_FOUND, host="tc.lan", ssh=NAMELESS, acp=NAMELESS), "device_unreachable",
             "This Mac could not find an address for tc.lan.", "Check the name"),
            (found(Verdict.NAME_NOT_FOUND, host="tc.local", ssh=NAMELESS, acp=NAMELESS), "device_unreachable",
             "This Mac could not find an address for tc.local.", "The device may be off"),
            (found(Verdict.INTERFACE_GONE, host="fe80::1%en8", gone="en8"), "link_local_interface_gone", "no longer has (en8)", "en8 is not one of"),
            (found(Verdict.SILENT), "device_silent", "The device is not answering on this network.", "same network as when it last reached"),
            (found(Verdict.UNKNOWN, ssh_said="Operation timed out"), "device_unreachable", "The device is not answering.",
             "SSH from this computer did not reach it either (Operation timed out)"),
        ):
            with self.subTest(verdict=diagnosis.verdict, message=message):
                self.assertEqual(diagnosis.code, code)
                self.assertIn(message, diagnosis.message)
                self.assertIn(fact, diagnosis.detail)
                self.assertTrue(diagnosis.line)
                self.assertNotIn("  ", f"{diagnosis.message}{diagnosis.detail}{diagnosis.line}")

    def test_an_unplug_is_suggested_only_for_what_the_device_did(self) -> None:
        for name, diagnosis, may_help in (
            ("silence, place unknown", found(Verdict.UNKNOWN), True),
            ("looked for, nobody replied", found(Verdict.UNKNOWN, ssh=NOBODY, acp=NOBODY), True),
            ("nothing listens", found(Verdict.NOT_LISTENING, ssh=REFUSED, acp=REFUSED), True),
            ("no route that nothing explains", found(Verdict.UNKNOWN, ssh=UNCLEAR, acp=UNCLEAR), False),
            ("one odd error beside silence", found(Verdict.UNKNOWN, acp=ODD), False),
            ("a name without an address", found(Verdict.NAME_NOT_FOUND, ssh=NAMELESS, acp=NAMELESS), False),
        ):
            with self.subTest(name):
                self.assertEqual(diagnosis.code, "device_unreachable")
                self.assertIs(diagnosis.unplug_may_help, may_help)
        self.assertFalse(found(Verdict.OFFLINE, place=OFFLINE).unplug_may_help)
        # Its card's restart comes without the unplug then.
        self.assertTrue(found(Verdict.SSH_SILENT, acp=OPEN).unplug_may_help)
        self.assertFalse(found(Verdict.SSH_SILENT, ssh=UNCLEAR, acp=OPEN).unplug_may_help)

    def test_checkup_s_line_for_a_silent_device_names_its_address(self) -> None:
        self.assertEqual(
            found(Verdict.SILENT).line,
            "The device is not answering at 10.0.0.2: neither SSH port 22 nor AirPort ACP port 5009 is reachable "
            "(timed out). This Mac is on the same network as when it last reached the device.",
        )

    def test_checkup_s_line_on_a_mac_without_a_network_starts_with_that(self) -> None:
        self.assertTrue(found(Verdict.OFFLINE, place=OFFLINE).line.startswith(
            "This Mac has no network connection. Neither SSH port 22 nor AirPort ACP port 5009 is reachable at 10.0.0.2"))

    def test_telemetry_gets_the_walk_in_one_line(self) -> None:
        self.assertEqual(found(Verdict.REFUSED_HERE, ssh=HERE, acp=HERE).trace, "refused_here, turned_down/turned_down, place same router")
        self.assertEqual(found(Verdict.SSH_OFF, ssh=REFUSED, acp=OPEN, place=None).trace, "ssh_off, refused/open")
        self.assertEqual(found(Verdict.UNKNOWN, asked=SshAnswer.NONE, place=NOWHERE_KNOWN).trace,
                         "unknown, timeout/timeout, place unknown, ssh none")


class SshAnswerTests(unittest.TestCase):
    def test_what_ssh_got(self) -> None:
        for error, answer in (
            (None, SshAnswer.REACHED),
            (SshAuthenticationError("Permission denied"), SshAnswer.REACHED),
            (SshAlgorithmNegotiationError("no matching key exchange", algorithm="kex", offered=("x",)), SshAnswer.REACHED),
            # Connected, then cut short: a device that cannot start a process
            # for sshd, or whose sshd is too busy to greet.
            (SshNetworkError("kex_exchange_identification: Connection closed by remote host"), SshAnswer.REACHED),
            (SshConnectTimeout("Connection timed out during banner exchange"), SshAnswer.REACHED),
            (SshError("Connection reset by 10.0.0.2 port 22"), SshAnswer.REACHED),
            (SshNetworkError("ssh: connect to host 10.0.0.2 port 22: Connection refused"), SshAnswer.REFUSED),
            (SshLocalNetworkFilteredError("ssh: connect to host 10.0.0.2 port 22: Bad file descriptor"), SshAnswer.FILTERED),
            (SshNetworkError("ssh: connect to host 10.0.0.2 port 22: No route to host"), SshAnswer.NONE),
            (SshCommandTimeout("Timed out waiting for ssh command"), SshAnswer.NONE),
        ):
            with self.subTest(error=error):
                self.assertIs(ssh_answer(SshCommandProbeResult(ok=False, detail="x", error=error)), answer)
        self.assertIs(ssh_answer(SshCommandProbeResult(ok=True, detail="ok")), SshAnswer.REACHED)


FAKE_SSH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_SSH_CALLS"
env | sed -n 's/^SSH_ASKPASS.*/askpass/p' >> "$FAKE_SSH_CALLS"
log=
while [ $# -gt 0 ]; do [ "$1" = -E ] && log=$2; shift; done
[ -n "$log" ] || exit 0
echo "$FAKE_SSH_SAYS" > "$log"
exit 255
"""


class AskSshTests(unittest.TestCase):
    """Through the real transport: the PATH's ssh, turned away before any login."""

    # tests/conftest.py stubs the module's name; this is the function itself.
    ask = staticmethod(ask_ssh)

    def test_it_runs_the_path_s_ssh_with_nothing_to_log_in_with(self) -> None:
        from timecapsulesmb.transport import ssh as transport

        with tempfile.TemporaryDirectory() as tmp:
            program = Path(tmp) / "ssh"
            program.write_text(FAKE_SSH)
            program.chmod(program.stat().st_mode | stat.S_IXUSR)
            calls = Path(tmp) / "calls"
            # What the fake says of its options must not outlive it.
            for cached in (transport._ssh_option_supported, transport._local_ssh_macs):
                cached.cache_clear()
                self.addCleanup(cached.cache_clear)
            with mock.patch.dict(os.environ, {
                "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}", "FAKE_SSH_CALLS": str(calls),
                "FAKE_SSH_SAYS": "ssh: connect to host 10.0.0.2 port 22: Connection refused",
            }), mock.patch.object(transport, "run_process", wraps=transport.run_process) as ran:
                answer, words = self.ask("10.0.0.2", 5)
            said = calls.read_text()
        self.assertIs(answer, SshAnswer.REFUSED)
        self.assertIn("Connection refused", words)
        login = next(line for line in said.splitlines() if "root@10.0.0.2" in line)
        for option in ("BatchMode=yes", "PubkeyAuthentication=no", "ConnectTimeout=5"):
            self.assertIn(option, login)
        self.assertNotIn("askpass", said)
        # Meant to be turned away, so without a login's extra minute.
        run = next(call for call in ran.call_args_list if "root@10.0.0.2" in call.args[0])
        self.assertEqual(run.kwargs["timeout"], 5 + connection.SSH_REJECTION_SECONDS)

    def test_a_computer_without_ssh_gets_no_answer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"PATH": tmp}):
            self.assertIs(self.ask("10.0.0.2", 5)[0], SshAnswer.NONE)


class CheckSshLoginTests(unittest.TestCase):
    """Checkup's SSH line."""

    CONNECTION = SshConnection("root@10.0.0.2", "pw", "")
    FAILED = SshCommandProbeResult(ok=False, detail="ssh: connect to host 10.0.0.2 port 22: Operation timed out",
                                   error=SshNetworkError("ssh: connect to host 10.0.0.2 port 22: Operation timed out"))
    WORKED = SshCommandProbeResult(ok=True, detail="ok")

    def check(self, *logins, port22: str | None, verdict: Verdict = Verdict.UNKNOWN, **evidence):
        with mock.patch.object(connection, "probe_ssh_command_conn", side_effect=logins) as self.login, \
                mock.patch.object(connection, "tcp_connect_error", return_value=port22), \
                mock.patch.object(connection, "diagnose", return_value=found(verdict, **evidence)) as self.diagnosed:
            return check_ssh_login(self.CONNECTION)

    def test_a_login_that_works_asks_nothing(self) -> None:
        self.assertEqual(self.check(self.WORKED, port22=None).status, "PASS")
        self.diagnosed.assert_not_called()

    def test_only_a_login_that_works_says_where_home_is(self) -> None:
        for logins, confirmed in (((self.WORKED,), 1), ((self.FAILED,), 0), ((self.FAILED, self.WORKED), 1)):
            with self.subTest(logins=len(logins), confirmed=confirmed), mock.patch.object(HomeNetwork, "confirm") as confirm:
                verdict = Verdict.WORKS_NOW if len(logins) == 2 else Verdict.UNKNOWN
                self.check(*logins, port22="timed out", verdict=verdict)
                self.assertEqual(confirm.call_count, confirmed)

    def test_a_login_that_failed_with_port_22_open_keeps_ssh_s_error(self) -> None:
        # A full process table, a hung sshd, a crawling link.
        result = self.check(self.FAILED, port22=None)
        self.assertEqual((result.status, result.details["code"]), ("FAIL", "ssh_unreachable"))
        self.assertIn("Operation timed out", result.message)
        self.diagnosed.assert_not_called()

    def test_a_closed_port_is_diagnosed(self) -> None:
        result = self.check(self.FAILED, port22=TURNED_DOWN, verdict=Verdict.REFUSED_HERE, ssh=HERE, acp=HERE)
        self.assertEqual(result.status, "FAIL")
        self.assertEqual(result.details["code"], found(Verdict.REFUSED_HERE).code)
        self.assertEqual(result.details["ssh_port_error"], TURNED_DOWN)
        self.diagnosed.assert_called_once_with("10.0.0.2", self.CONNECTION.home, ssh=HERE)

    def test_a_stuck_acpd_gets_the_acpd_step_s_code(self) -> None:
        result = self.check(self.FAILED, port22="[Errno 61] Connection refused", verdict=Verdict.ACP_STUCK, ssh=REFUSED)
        self.assertEqual(result.details["code"], "apple_acpd_broken")
        self.assertEqual(result.details["acpd_problem"], "acp_port_unanswered")

    def test_a_connection_that_works_after_all_logs_in_once_more(self) -> None:
        self.assertEqual(self.check(self.FAILED, self.WORKED, port22="timed out", verdict=Verdict.WORKS_NOW).status, "PASS")
        result = self.check(self.FAILED, self.FAILED, port22="timed out", verdict=Verdict.WORKS_NOW)
        self.assertEqual((result.status, result.details["code"]), ("FAIL", "ssh_unreachable"))
        self.assertEqual(self.login.call_count, 2)


if __name__ == "__main__":
    unittest.main()
