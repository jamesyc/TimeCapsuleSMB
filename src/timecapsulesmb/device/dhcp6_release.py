"""Apple's DHCPv6 release, which can hold ACPd's network listener for good
(build/native/README.md, F25): find it, wait for it, stop one that will never
end, and read the device again after it.

One mechanism for every caller. Commands use it through
services.acpd_release, which may stop a stuck release; Checkup only reads, so
it waits for one and stops none (ReleaseWait.may_stop). The device's manager
stops one by the same rule (service/inspect.h).
"""
from __future__ import annotations

import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.device import acpd, probe
from timecapsulesmb.device.probe import AirportAcpReading
from timecapsulesmb.device.processes import (
    PS_ROWS_FUNCTION,
    Process,
    listing_complete,
    parse_ps_rows,
    ps_rows_command,
)
from timecapsulesmb.transport.errors import TransportError
from timecapsulesmb.transport.ssh import SshConnection, run_ssh

# One cause of a silent listener, not the only one (build/native/README.md,
# F25): when an Ethernet port comes up, ACPd's main thread, which also takes
# its network connections, runs `dhclient -6 -r` and waits for it. With a
# DHCPv6 lease to release it ends within about 70 s, waking to send at least
# every 35 s or so; without one it sleeps in select() for good. The device's
# manager stops that one after RELEASE_STUCK_SECONDS, as its own audit counts
# them (service/inspect.h), 60 to 95 s after it started. An older manager, or
# none, leaves it, and then a command stops it from here by the same rule.
RELEASE_ARGV = ("/sbin/dhclient", "-6", "-r")
RELEASE_PS_COMMAND = ps_rows_command("dhclient")
RELEASE_STUCK_SECONDS = 60
RELEASE_WAIT_SECONDS = 120.0
# One with a lease has ended this long after it started (57-69 s measured).
RELEASE_LONGEST_SECONDS = 75.0
RELEASE_POLL_SECONDS = 5.0
# The device looks and signals in one shell, so no listing the Mac read before
# decides. The whole command line must match: the IPv4 client is `-q -d`, and
# without it the device loses its address. SIGTERM only. /bin/kill, not the
# shell's own, which the tests' fake device could not take.
STOP_STUCK_RELEASE_COMMAND = "/bin/sh -c " + shlex.quote(PS_ROWS_FUNCTION + f"""
ps_rows dhclient | while read -r pid ppid pgid stat sl wchan time ucomm command; do
    [ "$ucomm" = dhclient ] && [ "$wchan" = select ] && [ "$sl" -ge {RELEASE_STUCK_SECONDS} ] &&
        [ "$command" = "{' '.join(RELEASE_ARGV)}" ] && /bin/kill -TERM "$pid" && echo "stopped $pid"
done
""")
WAITING_FOR_AIRPORT_SERVICE = Summary(
    "acpd.waiting_for_network",
    "Apple's AirPort service does not answer over the network yet. Waiting up to 2 minutes for it...",
)
# Said in the middle of an install too, and before a refusal that says nothing
# was changed, so it says that itself.
STOPPED_STUCK_RELEASE = Summary(
    "acpd.stopped_stuck_release",
    "Stopped a stuck program of Apple's AirPort service. Stopping it changes no files or settings.",
)


@dataclass(frozen=True)
class ReleaseLook:
    """One listing: the release in it, if any, and whether it could tell."""

    read: bool
    release: Process | None = None


@dataclass
class ReleaseWait:
    """What a caller of settle_release allows and wants to hear, and what came
    of it."""

    # Commands may stop a stuck release; Checkup only waits.
    may_stop: bool = False
    # Called once, when there is a release to wait for; for each one stopped;
    # and before every pause, to let a caller that has gone away end the wait.
    on_start: Callable[[], None] | None = None
    on_stop: Callable[[], None] | None = None
    on_pause: Callable[[], None] | None = None
    # How it ended: "none" (no release ran), "ended" (one did, and none does
    # now) or "held" (one still ran when the wait was over).
    ended: str = "none"
    answered: bool = False
    announced: bool = False
    stopped: set[int] = field(default_factory=set)
    last_seen: str = ""
    waited_seconds: int = 0

    @property
    def seen(self) -> bool:
        return self.ended != "none"

    @property
    def held(self) -> bool:
        return self.ended == "held"

    def fields(self) -> dict[str, object]:
        """For telemetry, on runs that went well too: how often a release is
        behind the silence, and how often it is not."""
        seen = {"waited_sec": self.waited_seconds, "stopped": len(self.stopped), "last_seen": self.last_seen}
        return {"ended": self.ended, "answered": self.answered, **(seen if self.seen else {})}


def find_release(connection: SshConnection) -> ReleaseLook:
    """Look for ACPd's `dhclient -6 -r`. Read only for a listener already
    found silent: the command lines of a device with many dhclients take a ps
    each. A listing cut short, a ps that failed, or a dhclient whose command
    line could not be read cannot say that none runs. Raises TransportError."""
    output = run_ssh(connection, RELEASE_PS_COMMAND, check=False, timeout=acpd.ACPD_SSH_TIMEOUT_SECONDS).stdout or ""
    clients = [p for p in parse_ps_rows(output) if p.ucomm == "dhclient" and not p.zombie]
    release = next((p for p in clients if p.argv[:3] == RELEASE_ARGV), None)
    read = release is not None or (listing_complete(output) and not any(p.unreadable for p in clients))
    return ReleaseLook(read, release)


def stop_stuck_release(connection: SshConnection) -> set[int]:
    """Stop the releases that will never end (STOP_STUCK_RELEASE_COMMAND); the
    PIDs signalled. An SSH failure gives none: the next look shows what came
    of it."""
    try:
        output = run_ssh(connection, STOP_STUCK_RELEASE_COMMAND, check=False, timeout=acpd.ACPD_SSH_TIMEOUT_SECONDS).stdout or ""
    except TransportError:
        return set()
    return {int(line.split()[1]) for line in output.splitlines() if re.fullmatch(r"stopped \d+", line)}


def _wait_over(started: float, release: Process | None) -> bool:
    """RELEASE_WAIT_SECONDS have passed since `started`. A release that has
    not slept long enough to be stuck gets RELEASE_LONGEST_SECONDS more: by
    then it has ended or is stuck, which is what callers say of one that held."""
    young = release is not None and not (release.wchan == "select" and release.sl >= RELEASE_STUCK_SECONDS)
    return time.monotonic() - started >= RELEASE_WAIT_SECONDS + (RELEASE_LONGEST_SECONDS if young else 0)


def _clear_release(connection: SshConnection, wait: ReleaseWait, started: float) -> bool:
    """Wait until no release runs, stopping a stuck one where allowed; False
    when one still runs once the wait that began at `started` is over
    (_wait_over), or has already slept that long and may not be stopped. Once
    a release was seen, a look that could not be read says nothing and the
    wait goes on."""
    while True:
        try:
            look = find_release(connection)
        except TransportError:
            if not wait.seen:
                raise
            look = ReleaseLook(read=False)
        wait.waited_seconds = round(time.monotonic() - started)
        release = look.release
        if release is None and (look.read or not wait.seen):
            if wait.seen:
                wait.ended = "ended"
            return True
        over = _wait_over(started, release)
        if release is not None:
            wait.ended = "held"
            wait.last_seen = f"{release.describe()} in {release.wchan} for {release.sl} s"
            over = over or (not wait.may_stop and release.sl >= RELEASE_WAIT_SECONDS)
            new: set[int] = set()
            if wait.may_stop and release.sl >= RELEASE_STUCK_SECONDS:
                new = stop_stuck_release(connection) - wait.stopped
                wait.stopped |= new
                if new and wait.on_stop is not None:
                    wait.on_stop()
                # Look once more at what was only just stopped.
                over = over and not new
            # One stopped at once is nothing to wait for.
            if not (wait.announced or over or new):
                wait.announced = True
                if wait.on_start is not None:
                    wait.on_start()
        if over:
            return False
        if wait.on_pause is not None:
            wait.on_pause()
        acpd.pause(RELEASE_POLL_SECONDS)


def _restart_pending(connection: SshConnection) -> bool:
    """Whether the last restart asked for is under way or hung: what is said
    of that comes first, and no process of it is waited for or stopped."""
    return acpd.restart_verdict(connection).state not in ("none", "not_taken")


def clear_release(connection: SshConnection, wait: ReleaseWait) -> None:
    """Wait until no release holds ACPd's listener, for a caller about to use
    it that cannot read it first. Raises TransportError."""
    if not _restart_pending(connection):
        _clear_release(connection, wait, time.monotonic())


def settle_release(connection: SshConnection, read: Callable[[], bool], wait: ReleaseWait) -> bool:
    """For a read of ACPd's listener that went unanswered: whether `read`, the
    caller's own read of it, answers once no release holds the listener.

    A failed read counts only when no release ran on either side of it: the
    one before may have ended meanwhile, and another may have started. So:

        look: a release -> wait for it (_clear_release); held -> False
              none      -> read: answered -> True
                                 failed   -> look: a release -> again
                                                   none      -> False

    One answer is enough after a release, which explains the failed reads.
    With none seen a path that loses most reads must not pass by luck: two
    in a row must answer. Ends when the wait is over (_wait_over), plus the
    last reads. Raises TransportError, unless a release was seen before it.
    """
    if _restart_pending(connection):
        return False
    started = time.monotonic()
    while _clear_release(connection, wait, started):
        wait.answered = (read() or read()) if wait.seen else (read() and read())
        if wait.answered:
            return True
        try:
            release = find_release(connection).release
        except TransportError:
            return False
        if release is None:
            return False
        if _wait_over(started, release):
            wait.ended = "held"
            return False
    return False


def settled_reading(connection: SshConnection, unanswered: AirportAcpReading, wait: ReleaseWait) -> AirportAcpReading:
    """This computer's network read of the device, taken again once no release
    holds ACPd's listener. When the device still does not answer, `unanswered`
    itself, which then says whether a release held the listener to the end
    (AirportAcpReading.release_held). Raises TransportError."""
    latest = unanswered

    def read() -> bool:
        nonlocal latest
        latest = probe.read_airport_acp(connection.host, connection.password, attempts=1)
        return not latest.unanswered

    if settle_release(connection, read, wait):
        return latest
    return replace(unanswered, release_held=wait.held)
