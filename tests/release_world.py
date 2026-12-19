"""A simulated device whose ACPd waits for DHCPv6 releases (build/native/README.md,
F25), on a clock that only moves when something waits.

ACPd's network listener answers while no release runs. A release with a lease
ends by itself and wakes to send meanwhile; one without sleeps until it is
stopped. Reads and looks take the time they take on a device, so a test can put
the end of a release between any two of them.
"""
from __future__ import annotations

import subprocess
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from unittest import mock

from tests.device_ps import ps_row
from timecapsulesmb.device import acpd, dhcp6_release
from timecapsulesmb.device.processes import PS_LISTING_END
from timecapsulesmb.integrations.acp import ACPConnectionError
from timecapsulesmb.transport.errors import SshCommandTimeout

# tests/conftest.py replaces these on the module for every test.
REAL_FIND_RELEASE = dhcp6_release.find_release
REAL_STOP_STUCK_RELEASE = dhcp6_release.stop_stuck_release

LOOK_SECONDS = 1.5
IPV4_CLIENT = ps_row(703, "dhclient", "/sbin/dhclient -q -d", ppid=251, pgid=16, stat="I", sl=127, wchan="select")


@dataclass
class Release:
    start: float
    # None: no lease, so it never ends by itself.
    end: float | None = None
    pid: int = 277
    # A release the device cannot stop (a test of what follows).
    stubborn: bool = False

    def __post_init__(self) -> None:
        self.leased = self.end is not None

    def runs(self, now: float) -> bool:
        return self.start <= now and (self.end is None or now < self.end)

    def slept(self, now: float) -> int:
        """ps's seconds in this sleep: one with a lease wakes to send."""
        return min(127, int(now - self.start) % 30 if self.leased else int(now - self.start))


class ReleaseWorld:
    def __init__(self, *releases: Release, deaf: bool = False, path_blocked: bool = False) -> None:
        self.releases = list(releases)
        # Silent for another reason, or not reachable from this computer.
        self.deaf, self.path_blocked = deaf, path_blocked
        self.now = 0.0
        self.looks = 0
        self.stops: list[int] = []
        # What the looks at these counts (from 1) give instead: output, or an error.
        self.look_answers: dict[int, str | Exception] = {}

    def running(self) -> Release | None:
        return next((r for r in self.releases if r.runs(self.now)), None)

    def pause(self, seconds: float) -> None:
        self.now += seconds

    def answers(self, limit: float) -> bool:
        """Whether the listener answers within limit, as a queued connection does."""
        deadline = self.now + limit
        while self.now < deadline:
            if not self.deaf and self.running() is None:
                self.now += 0.2
                return True
            self.now += 0.25
        return False

    def read(self) -> bool:
        """One ACP read from this computer."""
        if self.path_blocked:
            self.now += 5
            return False
        return self.answers(5)

    def acp_read(self, read: Callable[..., object]) -> Callable[..., object]:
        """`read`, an ACP read of the device's fake, unanswered while the listener is."""
        def held(*args: object, **kwargs: object) -> object:
            if not self.read():
                raise ACPConnectionError("ACP receive failed: timed out")
            return read(*args, **kwargs)
        return held

    def answers_through_ssh(self, _connection: object = None) -> bool:
        return self.answers(acpd.ACPD_READ_DEADLINE_SECONDS)

    def run_ssh(self, _connection: object, command: str, **_options: object) -> subprocess.CompletedProcess[str]:
        self.now += LOOK_SECONDS
        release = self.running()
        if command == dhcp6_release.STOP_STUCK_RELEASE_COMMAND:
            if release is None or release.leased or release.slept(self.now) < dhcp6_release.RELEASE_STUCK_SECONDS:
                return self._output("")
            self.stops.append(release.pid)
            if not release.stubborn:
                release.end = self.now
            return self._output(f"stopped {release.pid}\n")
        assert command == dhcp6_release.RELEASE_PS_COMMAND, command
        self.looks += 1
        answer = self.look_answers.get(self.looks)
        if isinstance(answer, Exception):
            self.now += acpd.ACPD_SSH_TIMEOUT_SECONDS
            raise answer
        if answer is not None:
            return self._output(answer)
        rows = [IPV4_CLIENT]
        if release is not None:
            rows.append(ps_row(release.pid, "dhclient", "/sbin/dhclient -6 -r", ppid=251, pgid=16, stat="I",
                               sl=release.slept(self.now), wchan="select"))
        return self._output("\n".join((*rows, PS_LISTING_END)))

    @staticmethod
    def _output(text: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=text, stderr="")

    def patched(self) -> ExitStack:
        """The looks, stops, pauses and clock of device.dhcp6_release, and
        device.acpd's read through SSH, on this device."""
        stack = ExitStack()
        for name, value in (
            ("dhcp6_release.run_ssh", self.run_ssh), ("dhcp6_release.time.monotonic", lambda: self.now),
            ("dhcp6_release.find_release", REAL_FIND_RELEASE),
            ("dhcp6_release.stop_stuck_release", REAL_STOP_STUCK_RELEASE),
            ("acpd.pause", self.pause), ("acpd.acpd_answers_network", self.answers_through_ssh),
        ):
            stack.enter_context(mock.patch(f"timecapsulesmb.device.{name}", value))
        return stack


SSH_TIMED_OUT = SshCommandTimeout("Timed out waiting for ssh command to finish")
