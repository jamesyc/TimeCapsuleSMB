"""Why this computer does not reach the device: one state machine for every
command, Checkup and the app.

A caller that could not use a port calls diagnose() with what it saw. The
machine keeps what is known in Evidence, and decide() returns the next probe
or the verdict. It holds no state between calls. Each probe fills in something
not known yet and runs at most once, so a look ends after five of them. It
contacts nothing but the device, and otherwise only reads this computer.

diagnose() runs a look between two reads of where this computer is
(checks.home). When they differ it moved, so the look's answers came from two
places and say nothing: the next look starts over, up to LOOKS of them, then
UNSETTLED. So what a verdict goes by was all seen from one place.

  1. Try both ports, and compare the place with home. On another network with
     the same addresses, what answers is another host: OTHER_NETWORK. Unless
     ACP opens, which only an AirPort does: then the router was replaced.
  2. The port the caller needs opens: WORKS_NOW.
  3. ACP opens, port 22 does not: is SSH off? configure and set-ssh restart the
     device on SSH_OFF, so only a refusal gives it. Otherwise ssh is asked,
     which waits longer and may get through where this program does not:
     WORKS_NOW, SSH_OFF, FILTERED or SSH_SILENT.
  4. Neither, and this computer has no network, or none the device's address
     is on: OFFLINE, OTHER_NETWORK.
  5. Did this computer turn the connects down itself? REFUSED_HERE for all of
     them, FILTERED for one port beside another that answers.
  6. Does anything answer? NOT_LISTENING, ACP_STUCK when seen twice, or
     ACP_PATH_BLOCKED when ACPd was seen healthy.
  7. The name has no address: NAME_NOT_FOUND.
  8. Nothing answers. On a Mac ssh is asked, for a firewall that drops only
     this program: WORKS_NOW. Then both ports are tried once more: FILTERED if
     only ssh got an answer, else SILENT or UNKNOWN.

What the verdicts promise (tests/test_connection.py checks these over every
combination of what the probes can return):

- ACP_STUCK and SILENT lead to unplugging the device, so each is seen twice.
  SILENT also needs this computer on the device's network, no answer to ssh on
  a Mac, and no error that may be this computer's own.
- SSH_OFF needs something that refused port 22.
- REFUSED_HERE is only said on a Mac, and never when a port answered. It
  names no cause: Local Network access, a firewall and a VPN all look alike.
- OFFLINE is never said when a port opened.
- On another network with the same addresses, no answer counts but ACP's.
- SSH_SILENT means that SSH may be on: whoever would restart the device to
  turn it on asks first.
- DEVICE_UNREACHABLE's card suggests an unplug only after silence or refusals
  (Diagnosis.unplug_may_help).
- No verdict uses the device's clock, which NTP moves after a boot.
"""
from __future__ import annotations

import os
import re
import sys
import time
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import Enum
from typing import Union

from timecapsulesmb.checks.home import HomeNetwork, Observation, home_of
from timecapsulesmb.checks.models import CheckResult
from timecapsulesmb.checks.network import (
    PORT_CHECK_TIMEOUT_SECONDS,
    SSH_PORT,
    NetworkPlace,
    PlaceComparison,
    interface_kind,
    link_local_interface_gone,
    local_interface_networks,
    reportable_network,
    ssh_login_failure_code,
)
from timecapsulesmb.core.config import DEFAULTS
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.install import running_in_app, this_computer
from timecapsulesmb.core.net import endpoint_host, ipv4_literal, ipv6_literal, select_route_to_address
from timecapsulesmb.device import acpd
from timecapsulesmb.device.held_up import HeldUp
from timecapsulesmb.device.probe import SshCommandProbeResult, probe_ssh_command_conn
from timecapsulesmb.integrations.acp import ACP_PORT
from timecapsulesmb.transport import deadline
from timecapsulesmb.transport.errors import (
    SshAlgorithmNegotiationError,
    SshAuthenticationError,
    SshCannotForkError,
    SshLocalNetworkFilteredError,
    local_network_filtered_message,
)
from timecapsulesmb.transport.local import connect_error_kind, tcp_connect_error
from timecapsulesmb.transport.ssh import SshConnection

# The second look comes this long after the first and gives each port longer,
# so lost packets, or a computer that has just woken up, do not decide.
LOOK_AGAIN_AFTER_SECONDS = 3.0
LOOK_AGAIN_TIMEOUT_SECONDS = 5.0
# How many looks a computer that keeps changing networks gets.
LOOKS = 3
# How long ssh gets to connect: as long as a slow link may need when ACP
# answers, less when nothing does.
SSH_ANSWER_CONNECT_SECONDS = 15
SSH_SILENCE_CONNECT_SECONDS = 5
# Apple's sshd looks the client up in DNS before it turns a login away, 15 s or
# more when no DNS server answers (transport.ssh.client_hosts_line_command).
SSH_REJECTION_SECONDS = 25


def all_turned_down(kinds: Collection[str]) -> bool:
    """Whether this Mac refused a connect, by its addresses' kinds, before
    looking for the device. Not when it did look for one of them."""
    return "turned_down" in kinds and not {"refused", "host_down", "no_route"} & set(kinds)


@dataclass(frozen=True)
class Attempt:
    """One port's connect, all of a name's addresses together: `error` is
    transport.local.tcp_connect_error's, None for one that connected."""

    error: str | None

    @property
    def kinds(self) -> frozenset[str]:
        return frozenset() if self.error is None else frozenset((connect_error_kind(self.error) or "").split("+"))

    @property
    def opened(self) -> bool:
        return self.error is None

    @property
    def refused(self) -> bool:
        return "refused" in self.kinds

    @property
    def answered(self) -> bool:
        return self.opened or self.refused

    @property
    def timed_out(self) -> bool:
        """What a listener whose queue is full gives, as a stuck ACPd's is."""
        return "timeout" in self.kinds and not self.refused

    @property
    def unresolved(self) -> bool:
        return self.kinds == {"name_lookup_failed"}

    @property
    def turned_down(self) -> bool:
        return all_turned_down(self.kinds)

    @property
    def filtered(self) -> bool:
        return bool(self.kinds & {"not_permitted", "filtered"}) and not self.refused

    @property
    def silent(self) -> bool:
        """Nothing but silence. Every other error may be this computer's own."""
        return bool(self.kinds) and self.kinds <= {"timeout", "host_down", "no_route"}


class SshAnswer(Enum):
    """What ssh got at the address, meant to be turned away (ask_ssh)."""

    NONE = "none"
    REFUSED = "refused"
    REACHED = "reached"
    FILTERED = "filtered"


class Probe(Enum):
    TRY_SSH = "try_ssh"
    TRY_ACP = "try_acp"
    READ_PLACE = "read_place"
    ASK_SSH = "ask_ssh"
    LOOK_AGAIN = "look_again"


class Verdict(Enum):
    WORKS_NOW = "works_now"
    INTERFACE_GONE = "interface_gone"
    SSH_OFF = "ssh_off"
    SSH_SILENT = "ssh_silent"
    ACP_STUCK = "acp_stuck"
    ACP_PATH_BLOCKED = "acp_path_blocked"
    NOT_LISTENING = "not_listening"
    OTHER_NETWORK = "other_network"
    OFFLINE = "offline"
    REFUSED_HERE = "refused_here"
    FILTERED = "filtered"
    NAME_NOT_FOUND = "name_not_found"
    SILENT = "silent"
    UNKNOWN = "unknown"
    UNSETTLED = "unsettled"
    SLEPT = "slept"


@dataclass(frozen=True)
class Evidence:
    """What is known so far. `needs`: the port the caller's work uses.
    `acpd_healthy`: ACPd was just seen answering through SSH, so only the path
    from here can be to blame. `vpn`: this computer's route to the device goes
    into a VPN. `networks`: this computer's own, in words."""

    needs: int = SSH_PORT
    mac: bool = False
    acpd_healthy: bool = False
    interface_gone: str | None = None
    ssh: Attempt | None = None
    acp: Attempt | None = None
    place: PlaceComparison | None = None
    vpn: bool = False
    networks: str = ""
    asked: SshAnswer | None = None
    looked_again: bool = False
    seen: tuple[Attempt, ...] = ()
    acp_seen: tuple[Attempt, ...] = ()


def decide(e: Evidence) -> Union[Probe, Verdict]:
    """The next probe, or the verdict: the steps in the module's docstring."""
    if e.interface_gone is not None:
        return Verdict.INTERFACE_GONE
    if e.ssh is None:
        return Probe.TRY_SSH
    if e.acp is None:
        return Probe.TRY_ACP
    if e.place is None:
        return Probe.READ_PLACE
    ssh, acp, both = e.ssh, e.acp, (e.ssh, e.acp)
    moved = e.place.verdict == "moved"
    # 1. Another network with the same addresses. An ACPd seen healthy through
    #    SSH says that the device is here.
    if moved and e.place.evidence == "router" and not acp.opened and not e.acpd_healthy:
        return Verdict.OTHER_NETWORK
    # 2. The port the caller needs.
    if (ssh if e.needs == SSH_PORT else acp).opened:
        return Verdict.WORKS_NOW
    # 3. Is SSH off?
    if acp.opened:
        if ssh.refused or e.asked is SshAnswer.REFUSED:
            return Verdict.SSH_OFF
        if e.asked is None:
            return Probe.ASK_SSH
        if e.asked is SshAnswer.REACHED:
            return Verdict.WORKS_NOW
        return Verdict.FILTERED if ssh.filtered or ssh.turned_down or e.asked is SshAnswer.FILTERED else Verdict.SSH_SILENT
    # 4. Not on the device's network.
    if e.place.verdict == "offline" and not e.vpn and not ssh.opened:
        return Verdict.OFFLINE
    if moved and e.place.evidence != "router":
        return Verdict.OTHER_NETWORK
    # 5. This computer's own doing.
    if ssh.filtered or acp.filtered:
        return Verdict.FILTERED
    if not ssh.answered and not acp.answered:
        if ssh.turned_down or acp.turned_down:
            return Verdict.REFUSED_HERE
        if e.vpn:
            return Verdict.FILTERED
    elif any(attempt.turned_down and not attempt.timed_out for attempt in both):
        # The device is reached, so this Mac refuses one port alone. A timeout
        # beside that error, from another try or address, is judged below.
        return Verdict.FILTERED
    # 6. Something answers, but not what is needed.
    if e.acpd_healthy:
        return Verdict.ACP_PATH_BLOCKED
    if acp.refused:
        return Verdict.NOT_LISTENING
    if ssh.answered:
        if acp.timed_out and not e.looked_again:
            return Probe.LOOK_AGAIN
        if acp.timed_out and all(attempt.timed_out for attempt in e.acp_seen):
            return Verdict.ACP_STUCK
        return Verdict.NOT_LISTENING
    # 7. macOS does not hide a name from a program it refuses, and looking it
    #    up again takes seconds.
    if ssh.unresolved or acp.unresolved:
        return Verdict.NAME_NOT_FOUND
    # 8. Nothing answers.
    if e.mac and e.asked is None:
        return Probe.ASK_SSH
    if e.asked is SshAnswer.REACHED and e.needs == SSH_PORT:
        return Verdict.WORKS_NOW
    if e.asked is SshAnswer.FILTERED or (e.looked_again and e.asked not in (None, SshAnswer.NONE)):
        return Verdict.FILTERED
    at_home = e.place.verdict == "same"
    if not e.looked_again and (at_home or e.asked not in (None, SshAnswer.NONE) or not all(attempt.silent for attempt in both)):
        return Probe.LOOK_AGAIN
    return Verdict.SILENT if at_home and all(attempt.silent for attempt in e.seen) else Verdict.UNKNOWN


def on_a_mac() -> bool:
    return sys.platform == "darwin"


def has_local_network_setting() -> bool:
    """Whether this Mac has System Settings > Privacy & Security > Local
    Network: macOS 15, Darwin 24, and later. The kernel's release, because
    macOS can report an older version number to a program built for one."""
    return on_a_mac() and int(os.uname().release.split(".")[0]) >= 24


# What ssh says of a connection that was made and then ended or went silent
# before the login.
_SSH_CUT_SHORT = re.compile(r"kex_exchange_identification: |during banner exchange|Connection (?:closed|reset) by ")


def ssh_answer(result: SshCommandProbeResult) -> SshAnswer:
    """Whether ssh reached the device's TCP stack: it logged in, the device
    rejected the login or offered no algorithm both ends accept, or it cut the
    connection short (as when it cannot start a process for it)."""
    if result.ok or result.error is None:
        return SshAnswer.REACHED
    if isinstance(result.error, (SshAuthenticationError, SshAlgorithmNegotiationError, SshCannotForkError)):
        return SshAnswer.REACHED
    if isinstance(result.error, SshLocalNetworkFilteredError):
        return SshAnswer.FILTERED
    text = str(result.error)
    if re.fullmatch(r"(?:Connecting to the device failed, SSH error: )?(?:ssh: connect to host \S+ port 22: )?Connection refused", text, re.I):
        return SshAnswer.REFUSED
    return SshAnswer.REACHED if _SSH_CUT_SHORT.search(text) else SshAnswer.NONE


def ask_ssh(host: str, connect_seconds: int) -> tuple[SshAnswer, str]:
    """What ssh gets at `host`, and its words. Any answer will do, so it
    offers no password or key and is meant to be turned away: nothing is asked
    of the user, no saved password goes to a host that may have taken the
    address, and it works before a device is configured. It is the PATH's ssh,
    as for every login."""
    connection = SshConnection(
        f"root@{host}", "", f"-o PubkeyAuthentication=no -o ConnectTimeout={connect_seconds} {DEFAULTS['TC_SSH_OPTS']}",
    )
    result = probe_ssh_command_conn(
        connection, "/bin/echo ok", timeout=connect_seconds + SSH_REJECTION_SECONDS, logs_in=False,
    )
    return ssh_answer(result), result.detail


def _into_a_vpn(host: str) -> bool:
    """Whether this computer's route to the address goes into a VPN. A name's
    is not looked at: that would look it up again."""
    if not (ipv4_literal(host) or ipv6_literal(host)):
        return False
    source = (select_route_to_address(host).source or "").partition("%")[0]
    return any(
        str(item.address).partition("%")[0] == source and interface_kind(item.interface) == "vpn"
        for item in local_interface_networks()
    )


def _compare_place(host: str, home: HomeNetwork, now: NetworkPlace | None, *, unresolved: bool) -> dict[str, object]:
    """Evidence's `place`, this computer `now` against home, with `vpn` and
    `networks`. A name without an address (`unresolved`) is not looked up."""
    return {
        "place": home.compare(now, host, unresolved=unresolved),
        "vpn": _into_a_vpn(host),
        # Details reach telemetry, so public networks go by family and length.
        "networks": ", ".join(
            reportable_network(item.network, hide_hosts=True) for item in (now.networks if now is not None else ())
        ),
    }


def _pause(seconds: float) -> None:
    time.sleep(seconds)


# What a command says after REFUSED_HERE: what to check for each way it may
# have been started, as nothing here can tell which. Apple exempts Terminal,
# SSH sessions and their child processes (TN3179), so for those something else
# on this Mac refuses the connections.
CLI_NO_ROUTE_CHECKS = (
    "Things to check:\n"
    "1. On macOS 15 or later, if you did not run this in Apple's Terminal or over SSH: macOS may be blocking the app "
    "you used from your local network. If macOS is asking about it now, choose Allow, then run the command again. "
    "Otherwise run the command in Apple's Terminal, or turn that app on in System Settings > Privacy & Security > "
    "Local Network, then quit and reopen it.\n"
    "2. In any app: check for a firewall, VPN or security app on this Mac that may be blocking Python."
)


@dataclass(frozen=True)
class Diagnosis:
    """A verdict in words: `message` and `detail` for an error, `line` for
    Checkup, `code` for the card and `trace` for telemetry."""

    host: str
    verdict: Verdict
    evidence: Evidence
    probes: tuple[Probe, ...] = ()
    # What ssh said, when it was asked and got no answer.
    ssh_said: str = ""

    @property
    def _errors(self) -> str:
        last = (attempt.error for attempt in (self.evidence.ssh, self.evidence.acp) if attempt is not None)
        return "; ".join(dict.fromkeys(error for error in last if error))

    @property
    def code(self) -> ErrorCode:
        if self.verdict is Verdict.REFUSED_HERE:
            return ErrorCode.ACP_NO_ROUTE if has_local_network_setting() else ErrorCode.LOCAL_NETWORK_FILTERED
        return _CODES.get(self.verdict, ErrorCode.DEVICE_UNREACHABLE)

    @property
    def place_sentence(self) -> str:
        place = self.evidence.place
        if self.verdict is Verdict.SILENT:
            return f"{this_computer(capitalized=True)} is on the same network as when it last reached the device."
        if self.verdict is Verdict.OFFLINE:
            return f"{this_computer(capitalized=True)} has no network connection."
        if self.verdict is Verdict.OTHER_NETWORK and place is not None and place.evidence == "router":
            return (
                f"{this_computer(capitalized=True)} is on a different network than when it last reached the device, "
                "although the addresses look alike."
            )
        if self.verdict is Verdict.OTHER_NETWORK:
            return f"The device's address is not on {this_computer()}'s network."
        return ""

    @property
    def message(self) -> str:
        verdict = self.verdict
        if verdict is Verdict.INTERFACE_GONE:
            return (
                f"The address {self.host} is on a network connection {this_computer()} no longer has "
                f"({self.evidence.interface_gone})."
            )
        if verdict is Verdict.REFUSED_HERE:
            program = "TimeCapsuleSMB" if running_in_app() else "tcapsule"
            return f"{this_computer(capitalized=True)} did not let {program} connect to {self.host}."
        if verdict is Verdict.NOT_LISTENING and self.evidence.ssh is not None and self.evidence.ssh.opened:
            # Not that the AirPort service does not answer: the error may be
            # this computer's own.
            return f"{this_computer(capitalized=True)} reaches SSH on the device, but not AirPort ACP."
        if verdict is Verdict.FILTERED:
            if self.evidence.vpn:
                return f"{this_computer(capitalized=True)} sends its traffic for {self.host} into a VPN, and nothing answered there."
            return local_network_filtered_message()
        if verdict is Verdict.NAME_NOT_FOUND:
            return f"{this_computer(capitalized=True)} could not find an address for {self.host}."
        if verdict is Verdict.OTHER_NETWORK:
            return self.place_sentence
        if verdict is Verdict.OFFLINE:
            return self.place_sentence
        if verdict is Verdict.UNSETTLED:
            return f"{this_computer(capitalized=True)}'s network changed while the device was being checked."
        if verdict is Verdict.SLEPT:
            return f"{this_computer(capitalized=True)} was asleep while the device was being checked."
        return _MESSAGES.get(verdict, "The device is not answering.")

    @property
    def detail(self) -> str:
        """An error's facts."""
        host, errors, verdict = self.host, self._errors, self.verdict
        ssh_port, acp_port = f"SSH port {SSH_PORT}", f"AirPort ACP port {ACP_PORT}"
        if verdict is Verdict.INTERFACE_GONE:
            return (
                f"{self.evidence.interface_gone} is not one of {this_computer()}'s network interfaces with an IPv6 "
                "link-local address."
            )
        if verdict is Verdict.SSH_OFF:
            return f"AirPort ACP answers at {host} on port {ACP_PORT}, but {ssh_port} is closed."
        if verdict is Verdict.SSH_SILENT:
            return f"AirPort ACP answers at {host} on port {ACP_PORT}, but {ssh_port} does not ({errors})."
        if verdict is Verdict.ACP_STUCK:
            took = "accepted" if self.evidence.ssh is not None and self.evidence.ssh.opened else "refused"
            return f"{acp_port} does not answer at {host} ({_acp_error(self.evidence)}), while {ssh_port} {took} a connection."
        if verdict is Verdict.ACP_PATH_BLOCKED:
            return f"Device address {host}."
        if verdict is Verdict.REFUSED_HERE:
            return 'It got "No route to host" without looking for the device on the network.'
        if verdict is Verdict.NAME_NOT_FOUND:
            return (
                "The device may be off, or this network may not pass on its name."
                if host.rstrip(".").endswith(".local") else "Check the name, or use the device's IP address."
            )
        if verdict is Verdict.OTHER_NETWORK and self.evidence.place is not None and self.evidence.place.evidence != "router":
            return f"{host} is not on {this_computer()}'s network ({self.evidence.networks})."
        gave = [attempt for attempt in (self.evidence.ssh, self.evidence.acp) if attempt is not None]
        if not gave:
            # away_from_home: only this computer was looked at.
            return f"Device address {host}."
        if any(attempt.opened for attempt in gave) or len({attempt.refused for attempt in gave}) > 1:
            facts = f"At {host}, {' and '.join(f'{port} {_gave(attempt)}' for port, attempt in zip((ssh_port, acp_port), gave))}."
        else:
            facts = f"Neither {ssh_port} nor {acp_port} is reachable at {host} ({errors})."
        if self.ssh_said:
            facts = f"{facts} SSH from this computer did not reach it either ({self.ssh_said})."
        return facts if self.place_sentence == self.message else f"{facts} {self.place_sentence}".rstrip()

    @property
    def line(self) -> str:
        """Checkup's result line."""
        verdict, host = self.verdict, self.host
        if verdict is Verdict.INTERFACE_GONE:
            return (
                f"{self.message[:-1]}: reconnect the adapter or cable used when the device was added, or add the "
                "device again so its current address is saved"
            )
        if verdict is Verdict.SSH_OFF:
            return f"SSH is turned off on {host}: AirPort ACP answers on port {ACP_PORT}, but SSH port {SSH_PORT} is closed."
        if verdict is Verdict.ACP_STUCK:
            broken = acpd.acpd_broken_message("the AirPort service does not answer the network", note=self.detail)
            return f"{broken} {acpd.ACPD_FIX}, then check again"
        if verdict is Verdict.REFUSED_HERE:
            if not running_in_app():
                return f"{self.message}\n{self.detail}\n\n{CLI_NO_ROUTE_CHECKS}"
            if has_local_network_setting():
                return (
                    f"{self.message[:-1]} ({self._errors}). Turn TimeCapsuleSMB off and on in System Settings > Privacy "
                    "& Security > Local Network, then quit and reopen it. Also turn off any VPN or firewall that "
                    "filters local network traffic"
                )
        if verdict in (Verdict.UNKNOWN, Verdict.SILENT):
            return (
                f"The device is not answering at {host}: neither SSH port {SSH_PORT} nor AirPort ACP port {ACP_PORT} is "
                f"reachable ({self._errors}). {self.place_sentence}"
            ).rstrip()
        return f"{self.message} {self.detail.removesuffix(self.place_sentence).rstrip()}".rstrip()

    @property
    def telemetry(self) -> str:
        """What the words of an error leave out."""
        return f"{self.trace} ({self._errors})" if self._errors else self.trace

    @property
    def details(self) -> dict[str, object]:
        """The facts a Checkup result carries."""
        e = self.evidence
        fields: dict[str, object] = {"code": self.code, "connection": self.trace}
        if e.ssh is not None and e.ssh.error is not None:
            fields["ssh_port_error"] = e.ssh.error
        if e.acp is not None and e.acp.error is not None:
            fields["acp_port_error"] = e.acp.error
        if self.verdict is Verdict.ACP_STUCK:
            fields["acpd_problem"] = "acp_port_unanswered"
        if e.place is not None:
            fields.update(e.place.telemetry())
        return fields

    @property
    def trace(self) -> str:
        """The walk in one line, for telemetry: the verdict, then what each
        look got (22/5009, by kind), where this computer was and what ssh got."""
        e = self.evidence
        looks = [connect_error_kind(attempt.error) or "open" for attempt in e.seen]
        pairs = " then ".join("/".join(looks[i:i + 2]) for i in range(0, len(looks), 2))
        parts = [self.verdict.value, pairs]
        if e.place is not None:
            parts.append(f"place {e.place.verdict}{' ' + e.place.evidence if e.place.evidence else ''}")
        if e.vpn:
            parts.append("vpn")
        if e.asked is not None:
            parts.append(f"ssh {e.asked.value}")
        return ", ".join(part for part in parts if part)

    @property
    def own_fault(self) -> bool:
        """Whether this computer is the cause, so looking for the device at
        another address could not succeed either."""
        return self.verdict in (Verdict.REFUSED_HERE, Verdict.FILTERED, Verdict.OFFLINE, Verdict.UNSETTLED, Verdict.SLEPT)

    @property
    def elsewhere(self) -> bool:
        """Whether this computer was not on the device's network, or not
        there throughout, so what it saw says nothing of the device."""
        return self.verdict in (Verdict.OFFLINE, Verdict.OTHER_NETWORK, Verdict.UNSETTLED, Verdict.SLEPT)

    @property
    def unplug_may_help(self) -> bool:
        """Whether everything seen came from the device or its silence. Not a
        name without an address, a look from another network, or an error that
        may be this computer's own, such as a "No route to host" nothing
        explains."""
        return not self.elsewhere and all(attempt.silent or attempt.answered for attempt in self.evidence.seen)


def _gave(attempt: Attempt) -> str:
    """What a port did, after its name."""
    return "opens" if attempt.opened else "refuses connections" if attempt.refused else f"does not open ({attempt.error})"


def _acp_error(e: Evidence) -> str:
    return e.acp.error or "" if e.acp is not None else ""


_CODES = {
    Verdict.INTERFACE_GONE: ErrorCode.LINK_LOCAL_INTERFACE_GONE,
    Verdict.SSH_OFF: ErrorCode.SSH_DISABLED,
    Verdict.SSH_SILENT: ErrorCode.SSH_NOT_ANSWERING,
    Verdict.ACP_STUCK: ErrorCode.ACPD_BROKEN,
    Verdict.ACP_PATH_BLOCKED: ErrorCode.ACP_UNREACHABLE,
    Verdict.OTHER_NETWORK: ErrorCode.DEVICE_OFF_NETWORK,
    Verdict.OFFLINE: ErrorCode.CLIENT_OFFLINE,
    Verdict.FILTERED: ErrorCode.LOCAL_NETWORK_FILTERED,
    Verdict.SILENT: ErrorCode.DEVICE_SILENT,
    Verdict.UNSETTLED: ErrorCode.CHECK_INTERRUPTED,
    Verdict.SLEPT: ErrorCode.CHECK_INTERRUPTED,
}
ACP_UNREACHABLE_MESSAGE = (
    "This computer cannot reach AirPort ACP (port 5009) on the device, although the device's own ACP works. "
    "This command needs ACP from this computer, so nothing was changed."
)
_MESSAGES = {
    Verdict.WORKS_NOW: "The device answers now, although it did not a moment ago.",
    Verdict.SSH_OFF: "SSH is turned off on the device.",
    Verdict.SSH_SILENT: "The device answers on the network, but its SSH port does not.",
    Verdict.ACP_STUCK: "The device answers on the network, but its AirPort service does not.",
    Verdict.ACP_PATH_BLOCKED: ACP_UNREACHABLE_MESSAGE,
    Verdict.NOT_LISTENING: (
        "Something answers at the device's address, but neither SSH nor AirPort ACP does. The device may "
        "still be starting up, or another device may have its address."
    ),
    Verdict.SILENT: "The device is not answering on this network.",
}


@deadline.outside()
def diagnose(
    host: str, home: HomeNetwork, *, ssh: Attempt | None = None, acp: Attempt | None = None, needs: int = SSH_PORT,
    acpd_healthy: bool = False, say: Callable[[str], None] | None = None,
) -> Diagnosis:
    """Why the port the caller `needs` could not be used at `host`. `home` is
    the network the device is on (checks.home.home_of a connection). `ssh` and
    `acp` are the caller's own failed connects, just now: a silence is taken
    over, as another costs seconds, and an answer is asked for again, as this
    computer may have been elsewhere. `say` gets a line before each step that
    takes seconds. A caller's time limit does not apply: what it explains may
    be what used the time up."""
    host = endpoint_host(host)
    silent_ssh, silent_acp = (attempt if attempt is not None and not attempt.answered else None for attempt in (ssh, acp))
    for look in range(LOOKS):
        before = home.read()
        found = _look(
            host, home, before, needs=needs, acpd_healthy=acpd_healthy, say=say,
            ssh=silent_ssh if look == 0 else None, acp=silent_acp if look == 0 else None,
        )
        place = found.evidence.place
        if place is None:
            return found
        after = _compare_place(
            host, home, home.read(), unresolved=any(attempt.unresolved for attempt in found.evidence.seen[-2:]),
        )
        moved = after["place"]
        if (place.verdict, place.evidence, place.router_now) == (moved.verdict, moved.evidence, moved.router_now):
            return found
        if say is not None:
            say(f"{this_computer(capitalized=True)}'s network changed. Checking the connection again...")
    return away_from_home(host, home) or replace(found, verdict=Verdict.UNSETTLED, evidence=replace(found.evidence, **after))


def away_from_home(
    host: str, home: HomeNetwork, *, observed: Observation | None = None, answered: bool = False,
) -> Diagnosis | None:
    """OFFLINE or OTHER_NETWORK when this computer is not on the device's
    network now, else None: for a caller that got an answer, or lost a
    connection, and must know from where. Nothing is sent. `answered`:
    something at the address just did, so only another router can show it was
    another host: this computer may reach the device through a router, or on a
    bridge."""
    now = home.read() if observed is None else observed.place
    e = Evidence(**_compare_place(endpoint_host(host), home, now, unresolved=False))
    if e.vpn or e.place.verdict not in ("moved", "offline"):
        return None
    if answered and home.before is None and e.place.evidence != "router":
        return None
    return Diagnosis(endpoint_host(host), Verdict.OFFLINE if e.place.verdict == "offline" else Verdict.OTHER_NETWORK, e)


def interrupted(
    host: str, home: HomeNetwork, started: Observation, *, refused: bool = False,
) -> Diagnosis | None:
    """What came between `started` and now: this computer is elsewhere, its
    network changed, or it slept. None when nothing did. For a caller about to
    act on what it saw since `started`; nothing is sent. `refused`: a read from
    then was not accepted (HomeNetwork.accept_read), so something did."""
    now = home.observe()
    change = started.change(now)
    if change is None and not refused:
        return None
    host = endpoint_host(host)
    return away_from_home(host, home, observed=now) or Diagnosis(
        host, Verdict.SLEPT if change == "slept" else Verdict.UNSETTLED,
        Evidence(**_compare_place(host, home, now.place, unresolved=False)),
    )


def _look(
    host: str, home: HomeNetwork, now: NetworkPlace | None, *, ssh: Attempt | None, acp: Attempt | None, needs: int,
    acpd_healthy: bool, say: Callable[[str], None] | None,
) -> Diagnosis:
    """decide() to its verdict, with this computer at `now`."""
    given = tuple(attempt for attempt in (ssh, acp) if attempt is not None)
    e = Evidence(
        needs=needs, mac=on_a_mac(), acpd_healthy=acpd_healthy, interface_gone=link_local_interface_gone(host),
        ssh=ssh, acp=acp, seen=given, acp_seen=(acp,) if acp is not None else (),
    )
    started, probes, ssh_said = time.monotonic(), [], ""
    while isinstance(step := decide(e), Probe):
        probes.append(step)
        if step in (Probe.TRY_SSH, Probe.TRY_ACP):
            # A name without an address has none for the other port either.
            missing = next((attempt for attempt in e.seen if attempt.unresolved), None)
            port = SSH_PORT if step is Probe.TRY_SSH else ACP_PORT
            attempt = missing or Attempt(tcp_connect_error(host, port, PORT_CHECK_TIMEOUT_SECONDS))
            if step is Probe.TRY_SSH:
                e = replace(e, ssh=attempt, seen=(attempt, *e.seen))
            else:
                e = replace(e, acp=attempt, seen=(*e.seen, attempt), acp_seen=(*e.acp_seen, attempt))
        elif step is Probe.READ_PLACE:
            e = replace(e, **_compare_place(host, home, now, unresolved=any(attempt.unresolved for attempt in e.seen)))
        elif step is Probe.ASK_SSH:
            if say is not None:
                say("Checking whether ssh reaches the device...")
            answering = e.acp is not None and e.acp.opened
            asked, words = ask_ssh(host, SSH_ANSWER_CONNECT_SECONDS if answering else SSH_SILENCE_CONNECT_SECONDS)
            ssh_said = words if asked is SshAnswer.NONE else ""
            e = replace(e, asked=asked)
        else:
            if say is not None:
                say("Checking the connection again...")
            _pause(max(0.0, LOOK_AGAIN_AFTER_SECONDS - (time.monotonic() - started)))
            with ThreadPoolExecutor(2) as pool:
                looks = [pool.submit(tcp_connect_error, host, port, LOOK_AGAIN_TIMEOUT_SECONDS) for port in (SSH_PORT, ACP_PORT)]
                ssh_again, acp_again = (Attempt(again.result()) for again in looks)
            e = replace(
                e, ssh=ssh_again, acp=acp_again, looked_again=True, seen=(*e.seen, ssh_again, acp_again),
                acp_seen=(*e.acp_seen, acp_again),
            )
    return Diagnosis(host, step, e, tuple(probes), ssh_said)


def check_ssh_login(connection: SshConnection) -> CheckResult:
    """SSH logs in at `connection`. One that failed with port 22 open keeps
    ssh's own error: the session itself is what hung. Otherwise the connection
    is diagnosed, and one that works after all logs in once more. So does a
    device that could not start the command (acpd.reread_after_cannot_fork's
    wait), whose verdict is the process list's (held_up.HeldUp)."""
    result = _login(connection)
    if isinstance(result.error, SshCannotForkError):
        acpd.pause(acpd.CANNOT_FORK_RECHECK_SECONDS)
        result = _login(connection)
    if not result.ok and ssh_login_failure_code(result.error) == "ssh_unreachable":
        host = endpoint_host(connection.host)
        error = tcp_connect_error(host, SSH_PORT, PORT_CHECK_TIMEOUT_SECONDS)
        if error is not None:
            found = diagnose(host, home_of(connection), ssh=Attempt(error))
            if found.verdict is not Verdict.WORKS_NOW:
                details = found.details
                if found.verdict is Verdict.ACP_STUCK:
                    # The ACPd step's own code: that step needs SSH and does not run.
                    details["code"] = acpd.APPLE_ACPD_BROKEN_CODE
                return CheckResult("FAIL", found.line, details)
            result = _login(connection)
    if result.ok:
        home_of(connection).confirm(connection.host)
        return CheckResult("PASS", f"SSH command works for {connection.host}")
    if isinstance(result.error, SshCannotForkError):
        held = HeldUp(cannot_fork=result.detail.splitlines()[-1].strip())
        return CheckResult("FAIL", f"{held.message} {held.way_out}", {"code": held.code, **held.fields})
    details = {"code": ssh_login_failure_code(result.error)}
    if result.detail.startswith(("Connecting to the device failed, SSH error:", local_network_filtered_message())):
        return CheckResult("FAIL", result.detail, details)
    return CheckResult("FAIL", f"SSH command failed for {connection.host}: {result.detail}", details)


def _login(connection: SshConnection) -> SshCommandProbeResult:
    return probe_ssh_command_conn(connection, "/bin/echo ok", timeout=30, expected_stdout_suffix="ok")
