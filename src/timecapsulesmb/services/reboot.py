from __future__ import annotations

import ipaddress
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from enum import Enum
from typing import Union

from timecapsulesmb.checks.connection import (
    Attempt,
    Diagnosis,
    Evidence,
    Verdict,
    all_turned_down,
    away_from_home,
    diagnose,
    interrupted,
)
from timecapsulesmb.checks.home import HomeNetwork, home_of, sleep_offset, Observation as NetworkObservation
from timecapsulesmb.checks.network import (
    PORT_CHECK_TIMEOUT_SECONDS,
    SSH_PORT,
    IpNetwork,
    PlaceComparison,
    reportable_network,
)
from timecapsulesmb.core.error_codes import CodedError, ErrorCode
from timecapsulesmb.core.install import this_computer
from timecapsulesmb.core.net import endpoint_host
from timecapsulesmb.device import acpd, dhcp6_release
from timecapsulesmb.discovery.models import normalize_airport_mac
from timecapsulesmb.integrations import acp
from timecapsulesmb.services import acp_diagnostics
from timecapsulesmb.services.acpd_release import clear_release_before_restart, settle_release_before_restart
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.home_wait import HomeWait, client_back_message
from timecapsulesmb.services.locate import LocateResult, locate_airport
from timecapsulesmb.transport import deadline
from timecapsulesmb.transport.errors import TransportError
from timecapsulesmb.transport.local import connect_answered, connect_error_kind, tcp_connect_error, tcp_open
from timecapsulesmb.transport.ssh import SshConnection, close_ssh_masters


# Every TimeCapsuleSMB reboot goes through Apple's ACPd over the network, as
# AirPort Utility does: ACPd saves ACPData.bin and only then runs shutdown
# (issue #177). The same connection proves the reboot happened: ACP property
# syUT is the device's uptime in seconds, so a reading smaller than the time
# since the request can only come from a new boot.
REBOOT_STRATEGY = "network_acp"
REBOOT_START_TIMEOUT_SECONDS = 90
# The new boot can take minutes to start: 122 network ACP reboots of
# TimeCapsule6,116 in v3.2.0-2 to v3.3.0 telemetry reached the new kernel
# 47-175 s after the request, but one device took 413 and 488 s, after ACP had
# stopped answering at 11 s. Counted from the first unanswered read.
REBOOT_UP_TIMEOUT_SECONDS = 600
# SSH gets its own limit from the new boot, so a slow restart does not use it
# up. In 456 network ACP reboots since v3.2.0-1, SSH was open within 1 s of the
# new boot being seen, but only one of them turned SSH on, which is slower: in
# v3.1.x telemetry, successful enable waits had a p99 of 163 s from the
# request, and 17 of 57 timeouts at 180 s found SSH open when the user retried
# 1.4-5.8 minutes later.
REBOOT_SSH_TIMEOUT_SECONDS = 240
# How long a restart not yet asked for is tried again, time away not counted
# (services.home_wait), and the failure it is tried again after.
ASK_AGAIN_SECONDS = 60
CLIENT_AWAY = "client_away"
REBOOT_POLL_SECONDS = 5
ACP_REQUEST_TIMEOUT_SECONDS = 25
# Of those, for one connection, so a second one has time left.
ACP_CONNECT_TIMEOUT_SECONDS = 10
UPTIME_READ_TIMEOUT_SECONDS = 5
# syUT counts whole seconds, and the device's clock may run a little slower
# than this host's. A new boot reads minutes below the old boot's count, so
# two seconds of margin costs nothing.
UPTIME_SLACK_SECONDS = 2
# sshd starts 7-10 s after the kernel on both device families, ACPd at 4-5 s.
# A device whose SSH is still closed at this uptime kept SSH off.
SSH_CLOSED_CHECK_UPTIME_SECONDS = 60
# How long port 22 gets to refuse a connection then, as a Mac may lose its
# network for a moment when the device's Wi-Fi comes back.
SSH_CLOSED_CHECK_TIMEOUT_SECONDS = 60
# A device that is down this long may have come back at another DHCP address
# (51 of 259 installs whose wait timed out since v3.0 later reached it at a new
# address), so it is looked for by its AirPort MAC from then on. The new kernel
# starts 47-175 s after the request, so earlier looks find nothing.
FOLLOW_AFTER_DOWN_SECONDS = 60
FOLLOW_INTERVAL_SECONDS = 30
# Apple's ACPd can take a reboot request, tear itself down and never restart
# the kernel (build/native/README.md, "Apple ACPd"): ACP goes quiet as in a
# reboot, but the old kernel and its sshd keep running. The restart marker
# written before the request tells (device.acpd.restart_verdict). The wait
# looks only once the marker is old enough to judge, while ACP is down and
# SSH answers: a real restart has closed SSH by then, or, if it started late,
# by the next look, so it takes two to call it a hang. A hang asks the user to
# unplug the device and the wait goes on, its limit (up_timeout_seconds)
# counted again from that request: the power-on is a new boot like any other,
# and a restart that was only slow ends the wait the same way.
HANG_CHECK_AFTER_REQUEST_SECONDS = acpd.RESTART_HANG_SECONDS
HANG_CHECK_INTERVAL_SECONDS = 15
UNPLUG_STEPS = (
    "Unplug the device, wait 10 seconds and plug it back in. TimeCapsuleSMB keeps waiting and carries on when it "
    "starts up."
)
UNPLUG_MESSAGE = f"Apple's AirPort service stopped without restarting the device. {UNPLUG_STEPS}"
# The device's restart drops this Mac's link to it, and macOS can then join
# another known network (a neighbour's Wi-Fi, an iPhone's hotspot) and stay
# there. Most Macs are back within about 70 s of the request and the slowest
# tenth after about 136 s, so the hint waits this long after the device went
# down, and for this many polls in a row on another network.
CLIENT_AWAY_HINT_AFTER_DOWN_SECONDS = 180
CLIENT_AWAY_POLLS = 2
# A device whose restart has not answered this long after it went down may
# have stopped partway through the restart, which only unplugging it ends; nearly every restart that finishes answers well before. The wait then
# asks for the unplug, when nothing at the device's address answers and this
# computer is still on the device's network, and goes on waiting.
RESTART_STUCK_AFTER_DOWN_SECONDS = 360
# Once the device has been down a while, this computer's routers are read at
# most this often (each read runs netstat and arp on macOS).
PLACE_READ_INTERVAL_SECONDS = 15
# Read failures that show something answers at the device's address: a
# refused port, a connection the device reset or closed, a rejected password
# (a device reset to factory settings), a reply ACP could not use, or another
# AirPort holding the address.
_ANSWER_KINDS = frozenset({"refused", "reset", "closed", "auth", "property", "protocol", "other_device"})
# Read errors that mean nothing at the address answered: a connect that timed
# out, a host that is down, no route (which a Mac gives when it looked for the
# device and nobody replied: transport.local.looked_for_device), a name that no
# longer resolves (a saved .local name while the device is off), an address
# this computer lost. Any other failure ("operation not permitted" from a
# firewall such as LuLu, an address this computer cannot use, a connection that
# was made but got no reply, an error with no known text) says nothing either
# way, so it is unclear: neither silence nor an answer. So is a connect this
# Mac turned down before looking for the device (DeviceSilence).
_SILENT_KINDS = frozenset({"timeout", "host_down", "network_unreachable", "name_lookup_failed", "no_route"})
# How many unanswered reads in a row make the device silent, and how many
# unclear reads in a row end that.
STUCK_QUIET_READS = 3
# iOS's Personal Hotspot gives its clients addresses in this network.
PERSONAL_HOTSPOT_NETWORK = ipaddress.ip_network("172.20.10.0/28")

REBOOT_NO_DOWN_MESSAGE = "Reboot was requested but the device did not restart."
REBOOT_UP_TIMEOUT_MESSAGE = "Timed out waiting for SSH after reboot."
# Two ACP reads of the uptime just before the request did not answer, so
# nothing was requested: SSH worked moments before, and the work before the
# restart is done.
REBOOT_NOT_REQUESTED_MESSAGE = (
    "The device did not answer AirPort ACP just before the restart, so the restart was not requested."
)
# The same when the connection could not be made, which this computer may have
# caused: what follows says why (checks.connection).
REBOOT_NO_CONNECTION_MESSAGE = "AirPort ACP could not be reached for the restart, so the restart was not requested."
# The same when this computer left the device's network, or slept: what follows
# says which.
REBOOT_NOT_REQUESTED_FROM_HERE_MESSAGE = "The restart was not requested."
SSH_STILL_OPEN_MESSAGE = "SSH reopened after reboot. Disable did not persist."
SSH_NOT_CHECKED_MESSAGE = "The device restarted, but whether its SSH is on could not be checked."
# Silence is all the wait has seen, as for restart_stuck_message: the device
# may have stopped partway through the restart, which an unplug ends, or be
# back at an address only Bonjour could have shown. So the unplug is a
# suggestion.
RESTART_STUCK_HINT = (
    "The device has not come back on this network. Try unplugging the device, waiting 10 seconds and plugging it "
    "back in; TimeCapsuleSMB keeps waiting and carries on when it starts up. If the network blocks Bonjour, the "
    "device may be at a new address instead."
)
# The device's address stopped looking silent after RESTART_STUCK_HINT:
# something answered (the device starting up, which an unplug would
# interrupt, or another AirPort), or several reads in a row said nothing
# either way, such as the app's no route under macOS's Local Network block.
RESTART_STUCK_WITHDRAWN_MESSAGE = (
    "TimeCapsuleSMB no longer sees the device's address as silent, so leave the device plugged in for now. "
    "It keeps waiting."
)
# A terminal's last stuck line once the device has answered and fallen silent
# again twice: it stays true however the wait goes on.
RESTART_STUCK_FLAPPING_MESSAGE = (
    "The device keeps answering and then going quiet. TimeCapsuleSMB keeps waiting, and says what to do if the "
    "device does not come back."
)
ACPD_STOPPED_MESSAGE = acpd.acpd_broken_message(
    "the AirPort service on this device stopped but did not restart the device",
)
# The same hang inferred from refused reads, not seen through SSH: another
# host that took the address refuses too, and so does an old kernel whose
# restart is only slow. The words say what was seen, and their first sentence
# keeps these out of the telemetry dashboard's known ACPd bug, which the
# marker look's sightings stay in.
ACPD_REFUSED_MESSAGE = (
    f"The AirPort service at the device's address refused every connection for "
    f"{RESTART_STUCK_AFTER_DOWN_SECONDS // 60} minutes after the restart request: it may have stopped without "
    "restarting the device."
)
ACPD_REFUSED_UNPLUG_MESSAGE = f"{ACPD_REFUSED_MESSAGE} {UNPLUG_STEPS}"


def clock_counting_sleep() -> float:
    """Seconds on a clock that runs on while this computer sleeps, as the
    device's uptime does. time.monotonic() stands still then, so a restart
    slept through would look like none."""
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


@dataclass
class DeviceSilence:
    """Whether nothing has answered at the device's address lately, from the
    restart wait's reads once the device went down.

    Each read, the SSH port's look included, is an answer, unanswered
    (_SILENT_KINDS) or unclear. The device turns silent (`quiet`) after
    STUCK_QUIET_READS unanswered reads in a row, and stays silent until
    something answers or STUCK_QUIET_READS unclear reads come in a row. So one
    unclear read, such as a stray "No route to host" while the device is
    down, leaves a silent device silent, but delays one that is not silent
    yet; and after a run of unclear reads, silence needs a new unbroken run of
    unanswered ones. Unclear: any failure that says nothing about the
    device, such as this Mac turning the connect down before it looked for the
    device (Local Network access, a firewall). `refused_here`: the last
    STUCK_QUIET_READS reads all did that.
    """

    # Unanswered reads in a row.
    quiet_reads: int = 0
    # Unclear reads in a row.
    unclear_reads: int = 0
    # Reads in a row this Mac turned down.
    turned_down_reads: int = 0
    quiet: bool = False

    def observe_read(self, kind: str) -> None:
        """One failed read of the uptime, by _read_error_kind (or "other_device");
        a name's addresses give one kind each, joined by "+"."""
        kinds = set(kind.split("+"))
        self.turned_down_reads = self.turned_down_reads + 1 if all_turned_down(kinds) else 0
        if kinds & _ANSWER_KINDS:
            self.quiet = False
            self.quiet_reads = 0
            self.unclear_reads = 0
        elif kinds <= _SILENT_KINDS:
            self.quiet_reads += 1
            self.unclear_reads = 0
            if self.quiet_reads >= STUCK_QUIET_READS:
                self.quiet = True
        else:
            self.quiet_reads = 0
            self.unclear_reads += 1
            if self.unclear_reads >= STUCK_QUIET_READS:
                self.quiet = False

    def observe_ssh_port(self, error: str | None) -> None:
        """A connect to port 22 (tcp_connect_error's result). A device back on
        a new boot whose ACPd quit at once, or an old kernel whose sshd still
        takes connections, is up."""
        kind = "refused" if connect_answered(error) else connect_error_kind(error) or "other"
        self.observe_read(kind)

    @property
    def refused_here(self) -> bool:
        return self.turned_down_reads >= STUCK_QUIET_READS


class RebootFlowError(CodedError):
    """A reboot that failed or could not be proven; `code` is the app's error
    code, and `result` the restart wait's own outcome (its reboot_cycle
    measurement's result), when the wait raised it."""

    code: ErrorCode

    def __init__(
        self, message: str, *, code: ErrorCode | str, detail: str | None = None, result: str | None = None,
    ) -> None:
        super().__init__(message, code=code, detail=detail)
        self.result = result


# The restart that turns SSH on (reboot_to_enable_ssh). The dashboard groups
# enable timeouts by the first message's text.
SSH_ENABLE_TIMEOUT_MESSAGE = "SSH did not open after enabling via ACP."
# The wait's limit counts again from an unplug request (RESTART_STUCK_HINT,
# the hang's), so the message names no length.
SSH_ENABLE_NO_RETURN_MESSAGE = "After the restart that turns on SSH, the device did not answer before the wait ended."
SSH_ENABLE_FAILURE_CODES = frozenset({ErrorCode.SSH_CLOSED_AFTER_RESTART, ErrorCode.SSH_ENABLE_TIMEOUT})


def reboot_to_enable_ssh(
    host: str, password: str, *, wait: bool, callbacks: OperationCallbacks | None = None,
    wifi_name: str | None = None, home: HomeNetwork | None = None,
) -> str | None:
    """reboot_device for the restart that turns SSH on (configure, set-ssh).
    SSH that did not open in time raises RebootFlowError with a code that
    says whether the device came back at all, which decides what the user
    does next: ssh_closed_after_restart when it came back on a new boot and
    refused SSH for REBOOT_SSH_TIMEOUT_SECONDS (SSH that did not answer has
    the code of the diagnosis, checks.connection), ssh_enable_timeout
    when no new boot answered within the restart wait
    (REBOOT_UP_TIMEOUT_SECONDS), so nothing tried SSH yet."""
    try:
        return reboot_device(
            host, password, wait=wait, callbacks=callbacks, wifi_name=wifi_name, home=home,
            up_timeout_message=SSH_ENABLE_NO_RETURN_MESSAGE, ssh_closed_message=SSH_ENABLE_TIMEOUT_MESSAGE,
        )
    except RebootFlowError as exc:
        if exc.code != ErrorCode.REBOOT_NOT_FINISHED:
            raise
        code = ErrorCode.SSH_CLOSED_AFTER_RESTART if exc.result == "ssh_not_open" else ErrorCode.SSH_ENABLE_TIMEOUT
        error = RebootFlowError(str(exc), code=code, result=exc.result)
        error.unplug_may_help = exc.unplug_may_help
        raise error from exc


def _ask_to_restart(
    host: str, password: str, *, read_first: bool, wait: bool, callbacks: OperationCallbacks, work_note: str,
    ssh: SshConnection | None, home: HomeNetwork,
) -> tuple[int | None, float, str | None, float]:
    """Read what proves the restart later (its uptime and when, the marker),
    then ask for it once, at the time returned last. Without `read_first`
    nothing proves it, and the uptime is None. `wait`: the restart wait
    follows, which finds out what became of a request without a clear answer.
    A RebootFlowError with result CLIENT_AWAY says that this computer left, or
    slept, before anything was sent, so all of it can be done again."""
    # A device not reached yet on this network has no home to be away from.
    if home.before is not None and (away := away_from_home(host, home)) is not None:
        raise _not_requested(None, away, work_note)
    if not read_first:
        before = home.observe()
        if ssh is not None:
            # No uptime is read here that would show ACPd's listener held.
            with suppress(TransportError):
                clear_release_before_restart(ssh, callbacks)
        restart_marker = _mark(ssh)
        if restart_marker is not None:
            callbacks.debug(restart_marker=restart_marker)
        if ssh and endpoint_host(ssh.host) != host:
            close_ssh_masters(ssh.host)
        started = _request(host, password, callbacks, raise_errors=not wait, home=home, work_note=work_note, before=before)
        return None, started, restart_marker, started
    # Two reads, as the preflight's identity read makes: a busy ACPd or a
    # lossy link can miss one. Nothing is requested without the uptime that
    # proves the restart later.
    before = home.observe()
    u0, _, error = _read_uptime(host, password, home)
    if u0 is None and not isinstance(error, acp.ACPAuthError):
        time.sleep(REBOOT_POLL_SECONDS)
        u0, _, error = _read_uptime(host, password, home)
    if u0 is None and ssh is not None and not isinstance(error, acp.ACPAuthError):
        # The work before this stopped the manager, which would end a DHCPv6
        # release that holds ACPd's listener (README F25): end it from here,
        # or the device stays up without file sharing.
        def read_again() -> bool:
            nonlocal u0, error
            u0, _, error = _read_uptime(host, password, home)
            return u0 is not None or isinstance(error, acp.ACPAuthError)

        with suppress(TransportError):
            settle_release_before_restart(ssh, read_again, callbacks)
    found = _why_no_connection(host, home, error, callbacks)
    if found is not None and found.verdict is Verdict.WORKS_NOW:
        u0, _, error = _read_uptime(host, password, home)
        found = None
    if u0 is None:
        if isinstance(error, acp.ACPAuthError):
            raise RebootFlowError(
                f"Could not read the device's uptime through AirPort ACP before rebooting: {error}",
                code=ErrorCode.AUTH_FAILED,
            )
        if found is None and home.before is not None:
            # A read this computer slept or moved through says nothing.
            found = away_from_home(host, home) or interrupted(host, home, before)
        raise _not_requested(error, found, work_note)
    baseline_at = clock_counting_sleep()
    restart_marker = _mark(ssh)
    if ssh and endpoint_host(ssh.host) != host:
        close_ssh_masters(ssh.host)
    time.sleep(1)
    started = _request(host, password, callbacks, raise_errors=not wait, home=home, work_note=work_note,
                       before=before, baseline=(u0, baseline_at))
    return u0, baseline_at, restart_marker, started


def reboot_device(
    host: str,
    password: str,
    *,
    wait: bool,
    callbacks: OperationCallbacks | None = None,
    expect_ssh: bool = True,
    start_timeout_seconds: int = REBOOT_START_TIMEOUT_SECONDS,
    up_timeout_seconds: int = REBOOT_UP_TIMEOUT_SECONDS,
    no_down_message: str = REBOOT_NO_DOWN_MESSAGE,
    up_timeout_message: str = REBOOT_UP_TIMEOUT_MESSAGE,
    ssh_closed_message: str | None = None,
    work_note: str = "",
    ssh: SshConnection | None = None,
    wifi_name: str | None = None,
    home: HomeNetwork | None = None,
) -> str | None:
    """Reboot the device through ACP and, with `wait`, prove it rebooted.

    The new boot must answer ACP within `up_timeout_seconds` of the first
    unanswered read. Then SSH must open within REBOOT_SSH_TIMEOUT_SECONDS of
    the new boot being seen (`expect_ssh`), or must stay closed.
    `ssh`, when SSH works before the request, marks the restart on the
    device (device.acpd.RESTART_MARKER), and the wait watches for a reboot
    that never happens: ACPd quiet while the marker is still there. It then
    asks the user to unplug the device (wait_for_reboot_up's progress,
    acpd_hung) and waits on for the new boot; one that never comes is
    reported as ACPd's hang.
    `up_timeout_message` ends a wait no new boot answered, and
    `ssh_closed_message` (by default the same) one whose new boot kept SSH
    closed.
    Returns the device's SSH target when the new boot came up at another
    address (see services.locate), else None. Raises RebootFlowError.
    `home` is the network the device is on, `ssh`'s by default. When this Mac
    shared it before the request, the wait also watches for it leaving
    (checks.home.HomeNetwork.joined, and a router toward the device other than
    the one before), and names `wifi_name`, the device's Wi-Fi network (its Bonjour raNm), in
    the hint. A device that stays silent past RESTART_STUCK_AFTER_DOWN_SECONDS
    while this Mac stays on that network is asked to be unplugged, and the
    wait goes on; one that never comes back ends as `restart_stuck`.
    """
    callbacks = callbacks or OperationCallbacks()
    host = endpoint_host(host)
    if home is None:
        home = home_of(ssh) if ssh is not None else HomeNetwork()
    if callbacks.work.setting == "accepted" and not work_note:
        work_note = "The SSH setting was changed. Complete the restart and verify SSH."
    callbacks.work.boot_observed = False
    callbacks.work.restart = "unsent"
    home_wait = None
    read_first = wait
    while True:
        try:
            u0, baseline_at, restart_marker, started = _ask_to_restart(
                host, password, read_first=read_first, wait=wait, callbacks=callbacks, work_note=work_note, ssh=ssh,
                home=home)
            break
        except RebootFlowError as exc:
            # Without a network the device answered on, nothing says when this
            # computer is back there.
            if exc.result != CLIENT_AWAY or home.before is None:
                raise
            # Nothing was sent. The work before this is done, and file sharing
            # may be stopped until the restart: wait for this computer, and
            # read everything again.
            callbacks.stage("reboot")
            home_wait = home_wait or HomeWait(host, home, ASK_AGAIN_SECONDS, callbacks, "reboot", wifi_name, password=password)
            if not home_wait.until_home():
                raise
            # The device answers as itself before it is asked again, which
            # the uptime read shows, with or without `wait`.
            read_first = True
    if not wait:
        return None
    assert u0 is not None
    return _wait(
        host,
        password,
        u0,
        started,
        baseline_at=baseline_at,
        airport_mac=home.airport_mac,
        callbacks=callbacks,
        expect_ssh=expect_ssh,
        start_timeout_seconds=start_timeout_seconds,
        up_timeout_seconds=up_timeout_seconds,
        no_down_message=no_down_message,
        up_timeout_message=up_timeout_message,
        ssh_closed_message=ssh_closed_message,
        work_note=work_note,
        ssh=ssh,
        restart_marker=restart_marker,
        home=home,
        wifi_name=wifi_name,
    )


def _network_names(networks: tuple[IpNetwork, ...]) -> str:
    return ", ".join(
        f"{network} (an iPhone's Personal Hotspot)" if network == PERSONAL_HOTSPOT_NETWORK
        else reportable_network(network, hide_hosts=True)
        for network in networks
    )


def _now_on(joined: tuple[IpNetwork, ...]) -> str:
    """The networks this computer joined. None are named when it joined one
    with the same addresses, which only its router tells apart."""
    return _network_names(joined) if joined else "another network"


def client_away_message(joined: tuple[IpNetwork, ...], wifi_name: str | None, *, platform: str | None = None) -> str:
    """The hint once this Mac has been on another network for a while: which
    one, and where to go back to. The device's Wi-Fi name fits a Mac on its
    Ethernet too, so it is given as the device's, not as this Mac's."""
    where = "the device's network" + (f" (its Wi-Fi network is \u201c{wifi_name}\u201d)" if wifi_name else "")
    return (
        f"{this_computer(platform, capitalized=True)} left the device's network and is now on "
        f"{_now_on(joined)}. Reconnect it to {where}; the device is still restarting."
    )


def client_left_message(joined: tuple[IpNetwork, ...], *, platform: str | None = None) -> str:
    return (
        f"{this_computer(platform, capitalized=True)} is on another network"
        f"{f' ({_network_names(joined)})' if joined else ''} and did not "
        "come back to the device's network while the device restarted, so TimeCapsuleSMB could not see the device "
        "come back."
    )


def restart_stuck_offline_hint(wifi_name: str | None, *, platform: str | None = None) -> str:
    """The unplug hint when this computer has no network at all: true when it
    reached the network through the device, by the device's own Wi-Fi or one
    of its LAN ports, whose link the restart takes down too."""
    wifi = f" network \u201c{wifi_name}\u201d" if wifi_name else ""
    return (
        f"{this_computer(platform, capitalized=True)} has no network connection, and the device has not come back. "
        f"If it reached the network through the device (its Wi-Fi{wifi} or one of its LAN ports), unplug the device, "
        "wait 10 seconds and plug it back in. TimeCapsuleSMB keeps waiting and carries on when it starts up."
    )


def restart_stuck_message(*, platform: str | None = None) -> str:
    """The error when the device stayed silent through the wait while this
    computer stayed on its network. The wait follows a device that moved
    only through Bonjour (services.locate), so on a network that drops
    multicast a device back at a new DHCP address looks the same. The steps
    (app.recovery) say what to do."""
    return (
        f"The device did not come back on this network after restarting, while {this_computer(platform)} stayed on "
        "it. The device may have stopped partway through the restart. If the network blocks Bonjour, it may "
        "instead be back at a new address."
    )


def unplug_if_on_network_note(wifi_name: str | None, *, platform: str | None = None) -> str:
    """What a wait that ended without knowing where this computer is adds:
    the unplug, only if it is on the device's network."""
    wifi = f" (its Wi-Fi network is \u201c{wifi_name}\u201d)" if wifi_name else ""
    return (
        f"If {this_computer(platform)} is on the device's network{wifi}, the device may have stopped partway through "
        "the restart: unplug it, wait 10 seconds and plug it back in."
    )


def _mark(ssh: SshConnection | None) -> str | None:
    """Mark the restart about to be requested: "written", or "unwritten",
    which only loses the hang check; None without SSH."""
    if ssh is None:
        return None
    return "written" if acpd.mark_restart(ssh) else "unwritten"


def followed(connection: SshConnection, moved: str | None) -> SshConnection:
    """`connection`, at the address reboot_device found the device at."""
    return connection if moved is None else replace(connection, host=moved)


def _read_uptime(
    host: str, password: str, home: HomeNetwork | None = None, *,
    following: bool = False, baseline: tuple[int, float] | None = None,
) -> tuple[int | None, str | None, acp.ACPError | None]:
    """The uptime and AirPort MAC at `host`, read in one request.

    The MAC is None when the device could not read waMA; the reboot is then
    proven at `host` only.
    """
    home = home or HomeNetwork()
    # A down device may be polled hundreds of times. While DOWN keep
    # WaitState's router cadence and sample the network only on an answer.
    before = NetworkObservation(None, sleep_offset()) if baseline else home.observe()
    sampled_at = clock_counting_sleep()
    try:
        end = time.monotonic() + UPTIME_READ_TIMEOUT_SECONDS
        with deadline.limit(lambda: end - time.monotonic()):
            values = acp.get_properties(host, password, ("syUT", "waMA"), timeout=UPTIME_READ_TIMEOUT_SECONDS)
        uptime = values.get("syUT")
        if isinstance(uptime, acp.ACPError):
            raise uptime
        if uptime is None:
            raise acp.ACPPropertyError("ACP property syUT was not returned")
        raw = values.get("waMA")
        mac = normalize_airport_mac(raw.hex(":")) if isinstance(raw, bytes) else None
        seconds = acp.property_uint32("syUT", uptime)
        if baseline and not _new_boot(seconds, sampled_at, baseline):
            return seconds, mac, None
        if not home.accept_read(host, mac, before, following=following, peer=getattr(values, "peer", None)):
            return None, mac, acp.ACPProtocolError("AirPort identity or network changed during the uptime read.")
        return seconds, mac, None
    except deadline.Expired:
        return None, None, acp.ACPConnectionError("ACP receive failed: timed out")
    except acp.ACPError as exc:
        return None, None, exc


_RESET_TEXTS = ("connection reset", "broken pipe")
# How integrations.acp words a failure after the connection was made, and an
# orderly close by the other end.
_AFTER_CONNECT_PREFIXES = ("ACP receive failed:", "ACP send failed:")
_CLOSED_PREFIX = "ACP connection closed while reading"


def _read_error_kind(error: acp.ACPError) -> str:
    if isinstance(error, acp.ACPAuthError):
        # A device reset to factory settings comes back with another password.
        return "auth"
    if isinstance(error, acp.ACPPropertyError):
        return "property"
    if isinstance(error, acp.ACPProtocolError):
        return "protocol"
    text = str(error)
    if any(needle in text.lower() for needle in _RESET_TEXTS):
        # The connection was made and then dropped by the other end, such as
        # ACPd closing it as it stops or starts: something answered.
        return "reset"
    if text.startswith(_CLOSED_PREFIX):
        # The same, closed in order (ACPd exiting closes its sockets).
        return "closed"
    if text.startswith(_AFTER_CONNECT_PREFIXES):
        # The device's TCP stack took the connection, so it is not silence,
        # but no reply came (a busy or stopping ACPd, a link that broke): no
        # answer either.
        return "no_reply"
    return connect_error_kind(text) or "other"


def _network_context(host: str) -> dict[str, object]:
    """How this computer reaches `host` when a wait fails.

    The computer's own networks can change during the reboot: telemetry
    install 00094b92 lost one of its two interfaces on the device's network,
    and nothing else showed whether the device or the computer went away.
    """
    try:
        return acp_diagnostics.probe_context_fields(host, None)
    except Exception as exc:
        return {"acp_diagnostics_error": f"{type(exc).__name__}: {exc}"[:200]}


def _why_no_connection(
    host: str, home: HomeNetwork, error: acp.ACPError | None, callbacks: OperationCallbacks,
) -> Diagnosis | None:
    """Why ACP's port could not be connected to, or None when it was, or when
    nothing failed."""
    if not isinstance(error, acp.ACPConnectError):
        return None
    found = diagnose(host, home, acp=Attempt(error.error), needs=acp.ACP_PORT, say=callbacks.message)
    callbacks.debug(reboot_connection=found.telemetry)
    return found


def _not_requested(error: acp.ACPError | None, found: Diagnosis | None, work_note: str) -> RebootFlowError:
    """The device was not asked to restart, though the work before it is done."""
    if found is None:
        cause = f"{REBOOT_NOT_REQUESTED_MESSAGE} ({error})"
    elif found.elsewhere:
        cause = f"{REBOOT_NOT_REQUESTED_FROM_HERE_MESSAGE} {found.message}"
    else:
        cause = f"{REBOOT_NO_CONNECTION_MESSAGE} {found.message}"
    failed = RebootFlowError(
        f"{cause} {work_note}".rstrip(), code=ErrorCode.REBOOT_NOT_REQUESTED, detail=None if found is None else found.detail,
        result=CLIENT_AWAY if found is not None and found.elsewhere else None,
    )
    failed.unplug_may_help = found is None or (found.unplug_may_help and not found.own_fault)
    return failed


def _new_boot(uptime: int, read_at: float, baseline: tuple[int, float]) -> bool:
    u0, sampled_at = baseline
    return uptime + UPTIME_SLACK_SECONDS < u0 + (read_at - sampled_at)


def _request(
    host: str, password: str, callbacks: OperationCallbacks, *, raise_errors: bool, home: HomeNetwork,
    before: NetworkObservation, work_note: str = "", baseline: tuple[int, float] | None = None,
) -> float:
    """One marker, one request. Only a failed connect permits a reconnect."""
    callbacks.stage("reboot")
    callbacks.update(reboot_was_attempted=True)
    callbacks.debug(reboot_request_strategy=REBOOT_STRATEGY)
    close_ssh_masters(host)
    peer = home.acp_peer or host
    started = time.monotonic()
    # For connecting, asking and the reply. Why a connect failed is found out
    # on top of it (deadline.outside).
    end = started + ACP_REQUEST_TIMEOUT_SECONDS
    progress = callbacks.work
    error = found = None
    dispatch = started

    def check_place() -> None:
        if (between := interrupted(host, home, before)) is not None:
            raise _not_requested(None, between, work_note)

    def sending() -> None:
        nonlocal dispatch
        check_place()
        deadline.cap(None)
        dispatch = time.monotonic()
        progress.restart = "uncertain"

    try:
        with deadline.limit(lambda: end - time.monotonic()):
            for attempt in range(2):
                # The reboot stage is protected once earlier work is done.
                check_place()
                try:
                    acp.reboot(peer, password, timeout=deadline.cap(ACP_CONNECT_TIMEOUT_SECONDS), on_sending=sending)
                except acp.ACPConnectError as exc:
                    progress.restart = "unsent"
                    error = exc
                    found = _why_no_connection(peer, home, exc, callbacks)
                    if found is None or found.verdict is not Verdict.WORKS_NOW:
                        break
                    found = None
                    if not attempt and baseline:
                        read_at = clock_counting_sleep()
                        uptime, _, issue = _read_uptime(peer, password, home)
                        if issue or uptime is None:
                            error = issue
                            break
                        if _new_boot(uptime, read_at, baseline):
                            return dispatch
                    continue
                except acp.ACPError as exc:
                    progress.restart = "uncertain"
                    error = exc
                    if isinstance(exc, (acp.ACPAuthError, acp.ACPPropertyError)):
                        progress.restart = "rejected"
                    break
                progress.restart = "accepted"
                error = None
                break
    except deadline.Expired:
        error = acp.ACPConnectionError("AirPort ACP request timed out.")
    finally:
        callbacks.debug(acp_reboot_succeeded=progress.restart == "accepted", restart_delivery=progress.restart,
                        acp_reboot_error=str(error) if error else None)
        callbacks.measurement("reboot_request", strategy=REBOOT_STRATEGY,
                              duration_sec=round(time.monotonic() - started, 3),
                              result="success" if progress.restart == "accepted" else "failure",
                              error_type=type(error).__name__ if error else None)
    if progress.restart == "unsent":
        raise _not_requested(error, found, work_note) from error
    if progress.restart == "accepted":
        callbacks.message("ACP reboot requested.")
    elif raise_errors or progress.restart == "rejected":
        code = ErrorCode.AUTH_FAILED if isinstance(error, acp.ACPAuthError) else ErrorCode.REMOTE_ERROR
        reason = "was rejected" if progress.restart == "rejected" else "could not be confirmed"
        raise RebootFlowError(f"ACP reboot request {reason}: {error} {work_note}".rstrip(), code=code) from error
    else:
        callbacks.message("ACP reboot request failed; checking whether the device is restarting anyway...")
    return dispatch


# Asking for the restart (reboot_device drives it).
#
#   READING  _ask_to_restart reads the uptime (without `wait`, only after
#            AWAY) and writes the marker, then connects. This computer left or
#            slept (CLIENT_AWAY): AWAY.
#            Any other failure ends the restart as not requested.
#   AWAY     HomeWait pauses until this computer is back: READING, all of it
#            again. Its limit ends the restart as not requested.
#   SENT     from `sending`, just before the first byte: never asked again,
#            whatever the answer. The wait below takes over.
#
# The restart wait's state machine (_wait drives it).
#
# Every poll the wait reads the uptime and feeds step() what it saw, one
# observation at a time, in this order:
#
#   Answered      the old boot answered; nothing else this poll
#   Read          the read failed: its kind (_read_error_kind)
#   Surroundings  this Mac's place, when place_due (every
#                 PLACE_READ_INTERVAL_SECONDS once the device has been down
#                 CLIENT_AWAY_HINT_AFTER_DOWN_SECONDS), and the networks it
#                 joined (HomeNetwork.joined) when the wait watches it; refusals
#                 are judged here
#   Look          the restart marker's look over SSH, only when look_due; one
#                 that finds the request never started a restart also stops a
#                 DHCPv6 release stuck in ACPd's way, once a wait
#   StuckCheck    this poll's place again, and the SSH port's answer when
#                 stuck_candidate asked for it; the stuck hint is judged here
#   Located       a look for the device by its MAC that did not find it on a
#                 new boot, only when follow_due
#
# A new boot read at the address, or at one the look by MAC found, ends the
# wait outside the machine. verdict() decides every other ending: at the
# start limit while GOING_DOWN, and at the up limit once DOWN. _wait's show()
# says each transition: one progress event per hint that changes, in the
# order of the parts below, each carrying the parts said so far.
#
# The state has four parts that change on their own, so their hints can show
# together: AWAY beside STUCK or a hang, and STUCK beside a MARKER hang found
# by a later look.
#
#   phase   GOING_DOWN -Read-> DOWN -Answered-> GOING_DOWN
#           The start limit counts from `started`, the request, and the up
#           limit from the first unanswered read since the last answer
#           (down_since), or from a later request to unplug. A look that freed
#           ACPd (Look "freed") moves both to that moment: ACPd could take the
#           request only then.
#   client  HOME -(away)-> LEAVING -(CLIENT_AWAY_POLLS polls away, the device
#           down CLIENT_AWAY_HINT_AFTER_DOWN_SECONDS)-> AWAY, which shows its
#           hint; any poll back on the device's network -> HOME. Away: on
#           networks the device is not on, or behind another router toward
#           it for CLIENT_AWAY_POLLS readings in a row. An unwatched wait
#           stays HOME.
#   hang    NONE -(ACP refused RESTART_STUCK_AFTER_DOWN_SECONDS, all of it
#           HOME)-> REFUSED -(silent: DeviceSilence.quiet)-> NONE;
#           NONE -(Look "hung" twice in a row)-> MARKER, which stays. Both
#           ask for an unplug.
#   stuck   NONE -(silent, down RESTART_STUCK_AFTER_DOWN_SECONDS, place same
#           or offline, HOME, no hang, no rejected password, then the SSH
#           port silent too)-> SHOWN -(no longer silent)-> WITHDRAWN -(as from
#           NONE)-> SHOWN. stuck_offline is the showing hint's wording (this
#           Mac had no network): it follows the place while SHOWN and clears
#           on withdrawal.
#
# verdict() reads the parts as they are at the limit: AWAY ends as this Mac
# away, a hang as the hang, and the stuck ending needs the stuck hint SHOWN,
# the device still silent, and this Mac HOME with its latest place readings
# on the device's network: HOME alone also holds for a Mac that lost that
# network and kept another it already had.
#
# Beside them: whether a look freed ACPd (request_freed: it never stops a
# second release), what the last look saw, the silence record, polls away,
# router readings in a row and those that found this Mac on the device's
# network, since when ACP has refused, when the first hang and the first
# stuck hint asked for an unplug (the limit counts from those only, so a
# device that keeps changing cannot hold the wait open), a rejected password,
# and the look and follow timers.


class Phase(Enum):
    GOING_DOWN = "going_down"
    DOWN = "down"


class Client(Enum):
    HOME = "home"
    LEAVING = "leaving"
    AWAY = "away"


class Hang(Enum):
    NONE = "none"
    REFUSED = "acp_refused"
    MARKER = "marker"


class Stuck(Enum):
    NONE = "none"
    SHOWN = "shown"
    WITHDRAWN = "withdrawn"


@dataclass(frozen=True)
class Answered:
    """The old boot answered the read."""


@dataclass(frozen=True)
class Read:
    """The read failed, by _read_error_kind (or "other_device")."""

    kind: str | None


@dataclass(frozen=True)
class Surroundings:
    """This Mac's place, when it was read this poll (place_due), and the
    networks it joined (HomeNetwork.joined; None while it shares one, and always
    for a wait that does not watch it)."""

    place: PlaceComparison | None
    away: tuple[IpNetwork, ...] | None


@dataclass(frozen=True)
class Look:
    """The restart marker's look over SSH (look_due): "hung"; "freed", when
    the request had not started a restart and a DHCPv6 release that held ACPd
    was stopped; or what else it saw."""

    look: str


@dataclass(frozen=True)
class StuckCheck:
    """This poll's place, if read, and the SSH port's answer (tcp_connect_error)
    when stuck_candidate asked for it (`probed`)."""

    place: PlaceComparison | None
    probed: bool = False
    ssh_error: str | None = None


@dataclass(frozen=True)
class Located:
    """A look for the device by its MAC (follow_due) that did not find it on
    a new boot; `rejected` when an AirPort with its MAC rejected the password."""

    rejected: LocateResult | None


Observation = Union[Answered, Read, Surroundings, Look, StuckCheck, Located]


@dataclass(frozen=True)
class WaitState:
    """Where the restart wait is (see the comment above Phase)."""

    # When ACPd could take the request: when it was sent, or when a look freed
    # ACPd.
    started: float
    silence: DeviceSilence
    phase: Phase = Phase.GOING_DOWN
    # Whether the device has been seen down at all: the up stage began.
    went_down: bool = False
    # The first unanswered read since the last answer.
    down_since: float | None = None
    # The latest read's kind.
    read_kind: str | None = None
    client: Client = Client.HOME
    # Polls in a row on another network, and what this Mac joined.
    away_polls: int = 0
    joined: tuple[IpNetwork, ...] = ()
    # The latest place reading, and how many in a row put this Mac behind
    # another router toward the device, or on the device's network.
    place_read_at: float | None = None
    router_moved_reads: int = 0
    same_place_reads: int = 0
    hang: Hang = Hang.NONE
    # When the first hang asked for an unplug.
    hang_first_at: float | None = None
    # Since when every read has been refused while this Mac was HOME.
    refused_since: float | None = None
    next_hang_check: float = 0.0
    last_look: str = ""
    request_freed: bool = False
    stuck: Stuck = Stuck.NONE
    # When the stuck hint first showed, and whether its latest showing was
    # the one for this Mac without a network.
    stuck_at: float | None = None
    stuck_offline: bool = False
    next_follow: float = 0.0
    rejected: LocateResult | None = None

    @property
    def limit_from(self) -> float:
        """The up limit counts from here: going down, or the first request to
        unplug (a hang's, the stuck hint's), whichever came last."""
        return max(at for at in (self.down_since, self.hang_first_at, self.stuck_at) if at is not None)

    def place_due(self, now: float) -> bool:
        """Whether this poll reads this Mac's place (for a wait that has one to
        compare): once the device has been down a while, at most every
        PLACE_READ_INTERVAL_SECONDS."""
        return (
            self.down_since is not None and now - self.down_since >= CLIENT_AWAY_HINT_AFTER_DOWN_SECONDS
            and (self.place_read_at is None or now - self.place_read_at >= PLACE_READ_INTERVAL_SECONDS)
        )

    def look_due(self, now: float) -> bool:
        """Whether this poll looks at the restart marker (for a wait that
        wrote one and has SSH)."""
        return (
            self.hang is Hang.NONE and now - self.started >= HANG_CHECK_AFTER_REQUEST_SECONDS
            and now >= self.next_hang_check
        )

    def stuck_candidate(self, place: PlaceComparison | None, now: float) -> bool:
        """Whether the stuck hint would show if the SSH port is silent too."""
        return (
            place is not None and place.verdict in ("same", "offline")
            and self.stuck is not Stuck.SHOWN and self.hang is Hang.NONE and self.away_polls == 0
            and self.rejected is None and self.silence.quiet
            and self.down_since is not None and now - self.down_since >= RESTART_STUCK_AFTER_DOWN_SECONDS
        )

    def follow_due(self, now: float) -> bool:
        """Whether this poll looks for the device by its MAC (for a wait that knows it)."""
        return (
            self.down_since is not None and now - self.down_since >= FOLLOW_AFTER_DOWN_SECONDS
            and now >= self.next_follow
        )


def step(state: WaitState, observation: Observation, now: float) -> WaitState:
    """The restart wait's state after `observation` at `now`."""
    if isinstance(observation, Answered):
        return replace(state, phase=Phase.GOING_DOWN, down_since=None, refused_since=None, last_look=None)
    if isinstance(observation, Read):
        silence = replace(state.silence)
        if observation.kind is not None:
            silence.observe_read(observation.kind)
        return replace(
            state,
            phase=Phase.DOWN,
            went_down=True,
            down_since=now if state.down_since is None else state.down_since,
            read_kind=observation.kind,
            silence=silence,
        )
    if isinstance(observation, Surroundings):
        return _judge_refusals(_follow_client(state, observation.place, observation.away, now), now)
    if isinstance(observation, Look):
        # One look can fall into the teardown of a restart that started late,
        # once the device's manager freed ACPd, beside a marker as old as a
        # hang's. By the next look such a restart has closed SSH.
        hung_twice = observation.look == state.last_look == "hung"
        state = replace(state, next_hang_check=now + HANG_CHECK_INTERVAL_SECONDS, last_look=observation.look)
        if hung_twice:
            return _hang(state, Hang.MARKER, now)
        if observation.look == "freed":
            # ACPd acts on a request it had queued, or dropped it. Either way
            # it answers for some seconds first, and a look in the teardown
            # would take the old marker for a hang.
            return replace(state, started=now, down_since=now, request_freed=True)
        return state
    if isinstance(observation, StuckCheck):
        return _judge_stuck(state, observation, now)
    state = replace(state, next_follow=now + FOLLOW_INTERVAL_SECONDS)
    return state if observation.rejected is None else replace(state, rejected=observation.rejected)


def _follow_client(
    state: WaitState, place: PlaceComparison | None, away: tuple[IpNetwork, ...] | None, now: float,
) -> WaitState:
    if place is not None:
        moved = place.verdict == "moved" and place.evidence == "router"
        state = replace(
            state, place_read_at=now,
            router_moved_reads=state.router_moved_reads + 1 if moved else 0,
            same_place_reads=state.same_place_reads + 1 if place.verdict == "same" else 0,
        )
    if away is None and state.router_moved_reads >= CLIENT_AWAY_POLLS:
        # Another network with the same addresses: only its router tells it
        # apart, so no network is named.
        away = ()
    if away is None:
        return replace(state, client=Client.HOME, away_polls=0)
    # A look on each side of a network interruption is not two
    # consecutive observations of the same firmware state.
    state = replace(state, last_look=None)
    away_polls = state.away_polls + 1
    client = state.client
    if (
        client is not Client.AWAY and away_polls >= CLIENT_AWAY_POLLS
        and state.down_since is not None and now - state.down_since >= CLIENT_AWAY_HINT_AFTER_DOWN_SECONDS
    ):
        client = Client.AWAY
    elif client is Client.HOME:
        client = Client.LEAVING
    return replace(state, client=client, away_polls=away_polls, joined=away)


def _hang(state: WaitState, hang: Hang, now: float) -> WaitState:
    return replace(state, hang=hang, hang_first_at=now if state.hang_first_at is None else state.hang_first_at)


def _judge_refusals(state: WaitState, now: float) -> WaitState:
    # Refusals count only while this Mac is on the device's network: on
    # another one with the same addresses, another host refuses.
    if "refused" not in (state.read_kind or "").split("+") or state.away_polls:
        state = replace(state, refused_since=None)
    elif state.refused_since is None:
        state = replace(state, refused_since=now)
    if (
        state.hang is Hang.NONE and state.refused_since is not None
        and now - state.refused_since >= RESTART_STUCK_AFTER_DOWN_SECONDS
    ):
        # ACP refused for this long: the kernel is up and ACPd is gone, as
        # in the hang the marker look finds (a restart that finishes
        # listens again seconds after its network comes up). It also
        # covers the restart that turns SSH on, which has no SSH to look
        # with. Another host that took the address refuses too, but a
        # device that came back elsewhere is followed by its MAC first.
        return _hang(state, Hang.REFUSED, now)
    if state.hang is Hang.REFUSED and state.silence.quiet:
        # The refusals gave way to silence: the restart's teardown started
        # after all, or the device was unplugged. What comes next is
        # judged as any other restart's, and the limit still counts from
        # the first hang, so refusals and silence in turns cannot hold the
        # wait open.
        return replace(state, hang=Hang.NONE)
    return state


def _judge_stuck(state: WaitState, check: StuckCheck, now: float) -> WaitState:
    place = check.place
    if state.stuck is Stuck.SHOWN and not state.silence.quiet:
        # Something answers at the address again, such as ACPd refusing
        # while the device starts up: an unplug now would interrupt it.
        # Its wording goes with it, so no ending reads a hint that is gone.
        return replace(state, stuck=Stuck.WITHDRAWN, stuck_offline=False)
    if (
        state.stuck is Stuck.SHOWN and place is not None and place.verdict in ("same", "offline")
        and (place.verdict == "offline") != state.stuck_offline
    ):
        # This Mac lost or got back its network connection: the hint's
        # wording follows it.
        return replace(state, stuck_offline=place.verdict == "offline")
    if not check.probed or place is None:
        return state
    silence = replace(state.silence)
    silence.observe_ssh_port(check.ssh_error)
    state = replace(state, silence=silence)
    if not silence.quiet:
        return state
    # Shown again after the device answered, the hint does not restart the
    # limit: a device that keeps answering and falling silent cannot hold
    # the wait open.
    return replace(
        state, stuck=Stuck.SHOWN, stuck_offline=place.verdict == "offline",
        stuck_at=now if state.stuck_at is None else state.stuck_at,
    )


@dataclass(frozen=True)
class WaitEnding:
    """How a restart wait that did not see the new boot ends: its
    reboot_cycle result, error code, message and facts."""

    result: str
    code: ErrorCode
    message: str
    detail: str | None = None


@dataclass(frozen=True)
class WaitTerms:
    """The caller's limits and words for verdict."""

    start_timeout_seconds: int
    up_timeout_seconds: int
    no_down_message: str
    up_timeout_message: str
    wifi_name: str | None
    # How the caller's work stands, after an ending's cause: for deploy,
    # whether the update starts by itself.
    work_note: str = ""
    host: str = ""

    def with_note(self, cause: str) -> str:
        return f"{cause} {self.work_note}".rstrip()


def verdict(state: WaitState, now: float, words: WaitTerms) -> WaitEnding | None:
    """How the wait ends at `now`, or None while it goes on."""
    if state.phase is Phase.GOING_DOWN:
        if now - state.started >= words.start_timeout_seconds:
            return WaitEnding("did_not_go_down", ErrorCode.REBOOT_NOT_STARTED, words.no_down_message)
        return None
    # The user gets the whole limit to unplug the device and for it to start up.
    if now - state.limit_from < words.up_timeout_seconds:
        return None
    if state.client is Client.AWAY:
        # Nothing showed whether the device came back: this Mac was
        # not on its network to see it.
        return WaitEnding("client_left_network", ErrorCode.CLIENT_LEFT_NETWORK, client_left_message(state.joined))
    if state.hang is not Hang.NONE:
        cause = ACPD_REFUSED_MESSAGE if state.hang is Hang.REFUSED else ACPD_STOPPED_MESSAGE
        return WaitEnding("acpd_stopped_without_reboot", ErrorCode.ACPD_BROKEN, words.with_note(cause))
    silence = state.silence
    if (
        state.stuck is Stuck.SHOWN and state.client is Client.HOME and state.same_place_reads >= CLIENT_AWAY_POLLS
        and silence.quiet
    ):
        # The hint stands, the device is still silent and this Mac is on its
        # network, as the ending says. A Mac that has started leaving, lost
        # that network or only just came back to it, or a hint withdrawn,
        # gets the ending below, which does not say where this Mac stayed.
        return WaitEnding("restart_stuck", ErrorCode.RESTART_STUCK, words.with_note(restart_stuck_message()))
    if silence.refused_here:
        # The last reads never left this Mac: the device may well be back.
        refused = Attempt("No route to host, without looking for the device")
        found = Diagnosis(words.host, Verdict.REFUSED_HERE, Evidence(ssh=refused, acp=refused))
        return WaitEnding("local_network_blocked", found.code, words.with_note(found.message), found.detail)
    if state.rejected is not None:
        message = f"{words.up_timeout_message} {state.rejected.rejected_note}"
    elif silence.quiet:
        message = f"{words.up_timeout_message} {unplug_if_on_network_note(words.wifi_name)}"
    else:
        # Something answered at the address lately, or macOS may have
        # refused the reads: not a device known to be off.
        message = words.up_timeout_message
    return WaitEnding("did_not_come_back_up", ErrorCode.REBOOT_NOT_FINISHED, message)


def _port_22_after_restart(
    host: str, wait: HomeWait, *, expect_ssh: bool, boot: tuple[int, float] | None = None,
) -> tuple[bool | None, Diagnosis | None]:
    """Whether port 22 is open on the new boot, None when that could not be
    told, and why. A refusal verifies disable only on a sufficiently old,
    continuous boot (`boot`, the uptime seen last and when)."""
    found = last = None
    unread: acp.ACPError | None = None

    def stayed_off() -> bool:
        """Whether SSH had the time to open on this boot, now that it refuses."""
        nonlocal boot, unread
        if boot is None:
            return True
        read_at = clock_counting_sleep()
        unread = acp.ACPConnectionError("timed out")  # Unless the wait runs out first.
        uptime, _, unread = _read_uptime(host, wait.password, wait.home)
        if uptime is None:
            return False
        if _new_boot(uptime, read_at, boot):
            boot = (uptime, clock_counting_sleep())
            return False
        return uptime >= SSH_CLOSED_CHECK_UPTIME_SECONDS

    while wait.remaining() > 0:
        start = wait.begin()
        if (away := wait.away(observed=start[1])) is not None:
            found, last = away, None
            if not wait.pause():
                break
            continue
        try:
            with deadline.limit(wait.remaining):
                last = Attempt(tcp_connect_error(host, SSH_PORT, deadline.cap(PORT_CHECK_TIMEOUT_SECONDS)))
                found = None
                opened, refused = last.opened, last.refused
                if last.turned_down or last.filtered or (not last.answered and wait.left() <= REBOOT_POLL_SECONDS):
                    found = diagnose(host, wait.home, ssh=last)
                    opened = found.verdict is Verdict.WORKS_NOW
                    refused = found.verdict is Verdict.SSH_OFF
                refused = refused and (expect_ssh or stayed_off())
        except deadline.Expired:
            opened = refused = False
        if wait.interrupted(start):
            last, found = None, interrupted(host, wait.home, start[1])
        else:
            if opened:
                return True, found
            if refused and not expect_ssh:
                return False, found
        if not wait.pause():
            break
    if (away := wait.away()) is not None:
        return None, away
    if found is None or (expect_ssh and found.elsewhere):
        # Nothing has said why yet, or this computer is back since: look.
        found = diagnose(host, wait.home, ssh=last)
        if found.verdict is Verdict.WORKS_NOW:
            return True, found
    if expect_ssh and found.evidence.ssh is not None and found.evidence.ssh.refused:
        return False, found
    if found.verdict is Verdict.SSH_OFF:
        if stayed_off():
            return False, found
        if unread is not None:
            # ACP's port opens, but nothing answers the read behind it.
            found = replace(found, verdict=Verdict.ACP_STUCK, evidence=replace(found.evidence, acp=Attempt(str(unread))))
    return None, found


def _wait(
    host: str,
    password: str,
    u0: int,
    started: float,
    *,
    baseline_at: float,
    airport_mac: str | None,
    callbacks: OperationCallbacks,
    expect_ssh: bool,
    start_timeout_seconds: int,
    up_timeout_seconds: int,
    no_down_message: str,
    up_timeout_message: str,
    ssh_closed_message: str | None,
    work_note: str,
    ssh: SshConnection | None,
    restart_marker: str | None,
    home: HomeNetwork,
    wifi_name: str | None = None,
) -> str | None:
    """Wait for the new boot: gather each poll's observations for the state
    machine (step), say what its transitions show, and end as verdict says."""
    # A device reached through a router, or with nothing to compare, is not
    # watched: this Mac's own networks say nothing about reaching it.
    watched = home.shared
    fields: dict[str, object] = {
        "start_timeout_sec": start_timeout_seconds,
        "up_timeout_sec": up_timeout_seconds,
        "expect_ssh": expect_ssh,
        "u0_sec": u0,
        "client_watched": watched,
    }
    if home.device_is_router is not None:
        fields["device_is_gateway"] = home.device_is_router
    if restart_marker is not None:
        fields["restart_marker"] = restart_marker
    if watched:
        fields["routers_before"] = [
            {"interface": router.interface, "ip": router.ip, "mac": router.mac} for router in home.before.routers
        ]
    terms = WaitTerms(
        start_timeout_seconds=start_timeout_seconds,
        up_timeout_seconds=up_timeout_seconds,
        no_down_message=no_down_message,
        up_timeout_message=up_timeout_message,
        work_note=work_note,
        wifi_name=wifi_name,
        host=host,
    )
    moved: str | None = None
    # Each kind of failed read, and when it was first and last seen: refused
    # means something answers at the address but not ACPd, host down or no
    # route that nothing answers there at all.
    read_errors: dict[str, dict[str, object]] = {}

    def finish(
        result: str, code: str | None = None, message: str = "", detail: str | None = None, *, unplug_may_help: bool = True,
    ) -> None:
        fields["total_wait_duration_sec"] = round(time.monotonic() - started, 3)
        if read_errors:
            fields["read_errors"] = read_errors
        if code is not None:
            # A failure is reported at the address the wait began with: a
            # follow changes `host` only when it succeeds.
            fields.update(_network_context(host))
            if watched:
                fields.update(home.now(host).telemetry())
        callbacks.measurement("reboot_cycle", result=result, **fields)
        if code is not None:
            error = RebootFlowError(message, code=code, detail=detail, result=result)
            error.unplug_may_help = unplug_may_help
            raise error

    def end(ending: WaitEnding | None) -> None:
        if ending is not None:
            finish(ending.result, ending.code, ending.message, ending.detail)

    def not_checked(found: Diagnosis) -> None:
        """Ends a wait that saw the new boot but could not look at its SSH."""
        code, why = ErrorCode.RESTART_NOT_CHECKED if found.elsewhere else found.code, found.message
        if found.verdict is Verdict.SSH_OFF:
            # SSH was to stay off, and refuses, but on a boot newer still.
            code, why = ErrorCode.REBOOT_NOT_FINISHED, "It restarted again during the check."
        finish(
            "ssh_not_checked", code, terms.with_note(f"{SSH_NOT_CHECKED_MESSAGE} {why}"), found.detail,
            unplug_may_help=found.unplug_may_help,
        )

    def is_new_boot(uptime: int | None, read_at: float) -> bool:
        return uptime is not None and _new_boot(uptime, read_at, (u0, baseline_at))

    def hints(state: WaitState, *, cleared: bool = False) -> None:
        """Every hint's state in one progress event. The app shows the latest
        event of the step on its own, so one that left a hint out would hide
        it. `cleared`: the device came back, and no hint stands."""
        stuck = state.stuck is Stuck.SHOWN and not cleared
        callbacks.progress(
            "wait_for_reboot_up",
            client_away=state.client is Client.AWAY and not cleared,
            network_name=wifi_name or "",
            acpd_hung=state.hang is not Hang.NONE and not cleared,
            restart_stuck=stuck,
            client_offline=stuck and state.stuck_offline,
        )

    # The stuck hint's lines printed so far. A device that keeps answering and
    # falling silent shows and withdraws the hint again and again: the app's
    # one progress line follows it, and a terminal prints each change until
    # the second withdrawal, then one line that holds whatever comes next, so
    # its last line never contradicts the wait.
    told: list[str] = []

    def tell(message: str) -> None:
        if told.count(RESTART_STUCK_WITHDRAWN_MESSAGE) >= 2:
            message = RESTART_STUCK_FLAPPING_MESSAGE
        if not told or told[-1] != message:
            told.append(message)
            callbacks.message(message)

    def show(before: WaitState, after: WaitState, now: float) -> None:
        """Say what changed from `before` to `after`, one part of the state
        at a time, each hint event showing the parts said so far."""
        if after.down_since is not None and before.down_since is None:
            fields.setdefault("down_seen_after_sec", round(now - started, 3))
        if after.went_down and not before.went_down:
            callbacks.message("Device went down; waiting for it to come back up...")
            callbacks.stage("wait_for_reboot_up")
        if after.away_polls and not before.away_polls:
            fields["client_leaves"] = int(fields.get("client_leaves", 0)) + 1
            fields.setdefault("client_left_after_sec", round(now - started, 3))
        elif before.away_polls and not after.away_polls:
            fields["client_rejoined_after_sec"] = round(now - started, 3)
        if after.request_freed and not before.request_freed:
            fields["release_stopped_after_sec"] = round(now - started, 3)
            callbacks.message(dhcp6_release.STOPPED_STUCK_RELEASE)
        view = replace(before, client=after.client, joined=after.joined)
        if (after.client is Client.AWAY) != (before.client is Client.AWAY):
            hints(view)
            if after.client is Client.AWAY:
                fields["client_hinted"] = True
                callbacks.message(client_away_message(after.joined, wifi_name))
            else:
                callbacks.message(client_back_message())
        view = replace(view, hang=after.hang)
        if after.hang is not before.hang:
            if after.hang is Hang.NONE:
                fields["acpd_hang_cleared_after_sec"] = round(now - started, 3)
                hints(view)
            else:
                fields["acpd_hang_seen_after_sec"] = round(now - started, 3)
                fields["acpd_hang_evidence"] = after.hang.value
                hints(view)
                callbacks.message(ACPD_REFUSED_UNPLUG_MESSAGE if after.hang is Hang.REFUSED else UNPLUG_MESSAGE)
        view = replace(view, stuck=after.stuck, stuck_offline=after.stuck_offline)
        stuck_line = restart_stuck_offline_hint(wifi_name) if after.stuck_offline else RESTART_STUCK_HINT
        if before.stuck is Stuck.SHOWN and after.stuck is Stuck.WITHDRAWN:
            fields["stuck_hint_cleared_after_sec"] = round(now - started, 3)
            hints(view)
            tell(RESTART_STUCK_WITHDRAWN_MESSAGE)
        elif after.stuck is Stuck.SHOWN and before.stuck is not Stuck.SHOWN:
            if before.stuck_at is None:
                fields["stuck_hint_after_sec"] = round(now - started, 3)
                fields["stuck_hint_place"] = "offline" if after.stuck_offline else "same"
            hints(view)
            tell(stuck_line)
        elif after.stuck is Stuck.SHOWN and after.stuck_offline != before.stuck_offline:
            hints(view)
            tell(stuck_line)

    callbacks.message("Waiting for the device to restart...")
    callbacks.stage("wait_for_reboot_down")
    state = WaitState(started=started, silence=DeviceSilence())
    can_look = ssh is not None and restart_marker == "written"
    asked_ssh = False

    def advance(observation: Observation, now: float) -> None:
        nonlocal state
        before, state = state, step(state, observation, now)
        show(before, state, now)

    while True:
        time.sleep(REBOOT_POLL_SECONDS)
        read_started, read_at = time.monotonic(), clock_counting_sleep()
        uptime, mac, error = _read_uptime(host, password, home, baseline=(u0, baseline_at))
        now = time.monotonic()
        read_kind: str | None = None
        if error is not None:
            read_kind = _read_error_kind(error)
            fields["last_read_error"] = str(error)
            seen = read_errors.setdefault(read_kind, {"count": 0, "first_sec": round(read_started - started, 3)})
            seen["count"] = int(seen["count"]) + 1
            seen["last_sec"] = round(read_started - started, 3)
        if airport_mac and mac and mac != airport_mac:
            # Another AirPort took this address: the device itself is not here.
            uptime = None
            read_kind = "other_device"
            fields["other_device_at_address"] = True
        if is_new_boot(uptime, read_at):
            break
        if uptime is not None:
            advance(Answered(), now)
            end(verdict(state, now, terms))
            continue
        advance(Read(read_kind), now)
        # This poll's place, when it is one of the regular readings.
        place: PlaceComparison | None = None
        if watched and state.place_due(now):
            place = home.now(host)
            if place.verdict == "moved" and place.evidence == "router":
                fields["router_mac_away"] = place.router_now
        advance(Surroundings(place, home.joined() if watched else None), now)
        if can_look and state.look_due(now) and state.client is Client.HOME:
            fields["restart_looks"] = int(fields.get("restart_looks", 0)) + 1
            # The port check ends at once where SSH to a device that is off would
            # wait out the marker read's timeout. A read that fails with the port
            # open shows nothing either way.
            if not tcp_open(host, SSH_PORT):
                look = "ssh_closed"
            else:
                asked_ssh = True
                try:
                    restart = acpd.restart_verdict(ssh)
                except TransportError:
                    look = "ssh_failed"
                else:
                    look = restart.state
                    # What the latest look saw, for a restart that outlives the grace.
                    fields.update(restart.details)
                    # ACPd answers its own acp but never started the restart:
                    # a DHCPv6 release that began beside the request may hold
                    # it (README F25). The request is never sent again.
                    if look == "not_taken" and not state.request_freed and dhcp6_release.stop_stuck_release(ssh):
                        look = "freed"
            fields["restart_look_last"] = look
            advance(Look(look), now)
        # Judged on the regular place readings only, so the routers are read no
        # more often than PLACE_READ_INTERVAL_SECONDS.
        if state.stuck_candidate(place, now):
            ssh_error = tcp_connect_error(host, SSH_PORT, PORT_CHECK_TIMEOUT_SECONDS)
            if connect_answered(ssh_error):
                fields["stuck_ssh_port"] = "open" if ssh_error is None else "refused"
            advance(StuckCheck(place, probed=True, ssh_error=ssh_error), now)
        else:
            advance(StuckCheck(place), now)
        if airport_mac and state.follow_due(now):
            # One read per candidate: a device still booting fails every read,
            # and the next look is FOLLOW_INTERVAL_SECONDS away.
            located = locate_airport(
                airport_mac, password, current_host=host, trigger="reboot_wait", callbacks=callbacks, attempts=1,
            )
            if located.host is not None and located.outcome != "password_rejected":
                candidate = endpoint_host(located.host)
                read_at = clock_counting_sleep()
                uptime, _mac, _error = _read_uptime(candidate, password, home, following=True)
                if is_new_boot(uptime, read_at):
                    host, moved = candidate, located.host
                    now = time.monotonic()
                    fields["followed"] = True
                    fields["follow_after_sec"] = round(now - started, 3)
                    callbacks.message(f"The device came back at {candidate}; the saved address is out of date.")
                    callbacks.update(current_host=located.host)
                    break
            advance(Located(located if located.outcome == "password_rejected" else None), now)
        end(verdict(state, now, terms))

    callbacks.work.boot_observed = True
    callbacks.debug(boot_observed=True)
    boot_reference = (uptime, clock_counting_sleep())
    fields["reset_seen_after_sec"] = round(now - started, 3)
    if state.away_polls:
        # The device answered, so this Mac is back on its network.
        fields["client_rejoined_after_sec"] = round(now - started, 3)
    if state.client is Client.AWAY or state.stuck is Stuck.SHOWN or state.hang is not Hang.NONE:
        # The device came back, after an unplug or by itself, and this Mac is
        # on its network: no hint stands.
        hints(state, cleared=True)
    if state.client is Client.AWAY:
        callbacks.message(client_back_message())
    if asked_ssh:
        # A look may have opened a shared SSH connection to the old kernel,
        # which the restart left dead: the next command logs in afresh.
        close_ssh_masters(endpoint_host(ssh.host))
    fields["uptime_at_return_sec"] = uptime
    if not state.went_down:
        callbacks.stage("wait_for_reboot_up")

    def port_22(seconds: float) -> tuple[bool | None, Diagnosis | None]:
        wait = HomeWait(host, home, seconds, callbacks, "wait_for_reboot_up", wifi_name, password=password)
        try:
            return _port_22_after_restart(host, wait, expect_ssh=expect_ssh, boot=boot_reference)
        finally:
            wait.clear()

    if expect_ssh:
        fields["ssh_timeout_sec"] = REBOOT_SSH_TIMEOUT_SECONDS
        ssh_on, found = port_22(REBOOT_SSH_TIMEOUT_SECONDS)
        if not ssh_on:
            # A caller with an `ssh_closed_message` says that SSH stayed off,
            # which only a refusal shows.
            if ssh_on is None and (ssh_closed_message is not None or found.own_fault or found.elsewhere):
                not_checked(found)
            finish(
                "ssh_not_open", ErrorCode.REBOOT_NOT_FINISHED, ssh_closed_message or up_timeout_message,
                unplug_may_help=found.unplug_may_help,
            )
    else:
        # The device's uptime now is the reading plus the time since it.
        time.sleep(max(0.0, SSH_CLOSED_CHECK_UPTIME_SECONDS - uptime - (time.monotonic() - now)))
        # Only a refusal shows that SSH is off. Another failure may be a lost
        # packet, or this computer off the network.
        ssh_on, found = port_22(SSH_CLOSED_CHECK_TIMEOUT_SECONDS)
        if ssh_on:
            finish("ssh_still_open", ErrorCode.SSH_STILL_ENABLED, SSH_STILL_OPEN_MESSAGE)
        if ssh_on is None:
            not_checked(found)
    fields["ssh_ready_after_sec"] = round(time.monotonic() - started, 3)
    callbacks.update(device_came_back_after_reboot=True)
    callbacks.message("Device is back online.")
    finish("success")
    return moved
