"""ACPd's DHCPv6 release, which can hold its network listener (README F25,
timecapsulesmb.device.dhcp6_release): the looks and stops on the device, and
the waits on tests.release_world's simulated one."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests.device_ps import FakePs, process, ps_row
from tests.native.build import header_define
from tests.release_world import REAL_FIND_RELEASE, REAL_STOP_STUCK_RELEASE, SSH_TIMED_OUT, Release, ReleaseWorld
from timecapsulesmb.device import dhcp6_release
from timecapsulesmb.device.acpd import RestartVerdict
from timecapsulesmb.device.probe import AirportAcpReading
from timecapsulesmb.device.processes import PS_LISTING_END, parse_ps_rows
from timecapsulesmb.transport.errors import SshCommandTimeout
from timecapsulesmb.transport.ssh import SshConnection

CONNECTION = SshConnection("root@10.0.0.2", "pw", "")


def completed(stdout: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def release_row(sl: int, *, pid: int = 277, stat: str = "I", wchan: str = "select") -> str:
    return ps_row(pid, "dhclient", "/sbin/dhclient -6 -r", ppid=251, pgid=16, stat=stat, sl=sl, wchan=wchan)


# The clients beside it on real devices: the IPv4 one, and a DHCPv6 request.
OTHER_DHCLIENTS = "\n".join((
    ps_row(703, "dhclient", "/sbin/dhclient -q -d", ppid=251, pgid=16, stat="I", sl=127, wchan="select"),
    ps_row(705, "dhclient", "/sbin/dhclient -6 -S bridge0", ppid=704, pgid=16, stat="I", sl=20, wchan="select"),
))


class Dhcp6ReleaseTests(unittest.TestCase):
    """ACPd's `dhclient -6 -r`, which ACPd's network listener waits for: one
    cause of a silent listener (README F25)."""

    def look(self, output: str) -> dhcp6_release.ReleaseLook:
        with mock.patch("timecapsulesmb.device.dhcp6_release.run_ssh", return_value=completed(output)):
            return REAL_FIND_RELEASE(CONNECTION)

    def test_only_the_release_counts(self) -> None:
        look = self.look(f"{OTHER_DHCLIENTS}\n{release_row(40)}\n{PS_LISTING_END}")
        self.assertEqual((look.read, look.release.pid, look.release.sl), (True, 277, 40))
        for rows in (OTHER_DHCLIENTS, release_row(0, stat="Z"), ""):
            with self.subTest(rows[:40]):
                self.assertEqual(self.look(f"{rows}\n{PS_LISTING_END}"), dhcp6_release.ReleaseLook(read=True))

    def test_only_a_listing_that_could_tell_says_none_runs(self) -> None:
        unreadable = ps_row(277, "dhclient", "(unreadable)", ppid=251, pgid=16, stat="D", wchan="vnlock")
        for name, output in (
            ("cut short", OTHER_DHCLIENTS),
            ("ps failed", ""),
            ("a dhclient it could not read", f"{OTHER_DHCLIENTS}\n{unreadable}\n{PS_LISTING_END}"),
        ):
            with self.subTest(name):
                self.assertEqual(self.look(output), dhcp6_release.ReleaseLook(read=False))
        with mock.patch("timecapsulesmb.device.dhcp6_release.run_ssh", side_effect=SSH_TIMED_OUT), self.assertRaises(SshCommandTimeout):
            REAL_FIND_RELEASE(CONNECTION)
        # A release that is there counts whatever the rest of the listing lacks.
        self.assertEqual(self.look(f"{unreadable}\n{release_row(40, pid=278)}").release.pid, 278)

    def test_the_device_side_command_reads_only_dhclients_command_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = FakePs(Path(tmp), [
                process("251 Sa ACPd /sbin/ACPd -nofork"),
                process("277 I dhclient /sbin/dhclient -6 -r", sl=61, wchan="select"),
                process("703 I dhclient /sbin/dhclient -q -d"),
            ])
            result = subprocess.run(fake.install(dhcp6_release.RELEASE_PS_COMMAND), shell=True, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p.pid: p.argv for p in parse_ps_rows(result.stdout)}, {
            251: (), 277: ("/sbin/dhclient", "-6", "-r"), 703: ("/sbin/dhclient", "-q", "-d"),
        })
        self.assertEqual(self.look(result.stdout).release.pid, 277)


class StopStuckReleaseTests(unittest.TestCase):
    """The device-side command, run on the host against a fake ps and kill."""

    def stopped(self, *processes: dict[str, object]) -> list[int]:
        # A plain `kill` would miss the fake and signal a process of this computer.
        self.assertNotRegex(dhcp6_release.STOP_STUCK_RELEASE_COMMAND, r"(?<!/bin/)\bkill\b")
        for shell in ("/bin/sh", "/bin/dash"):
            if not Path(shell).exists():
                continue
            with tempfile.TemporaryDirectory() as tmp:
                fake = FakePs(Path(tmp), [*processes, process("251 S ACPd /sbin/ACPd")])
                command = fake.install(dhcp6_release.STOP_STUCK_RELEASE_COMMAND)
                result = subprocess.run([shell, "-c", command], capture_output=True, text=True)
                self.assertEqual(result.stderr, "")
                signals = fake.signals
        pids = [int(line.split()[1]) for line in result.stdout.splitlines()]
        self.assertEqual(signals, [["-TERM", str(pid)] for pid in pids])
        return pids

    def client(self, pid: int, command: str, sl: int = 127, wchan: str = "select", stat: str = "I", **extra: object):
        return process(f"{pid} {stat} dhclient {command}", sl=sl, wchan=wchan, **extra)

    def test_only_a_release_that_will_never_end_is_stopped(self) -> None:
        release = "/sbin/dhclient -6 -r"
        self.assertEqual(self.stopped(self.client(277, release, 60), self.client(703, "/sbin/dhclient -q -d")), [277])
        # NetBSD's ps ends the line with a space.
        self.assertEqual(self.stopped(self.client(277, f"{release} ")), [277])
        self.assertEqual(self.stopped(self.client(277, release), self.client(278, release)), [277, 278])
        for name, client in (
            ("one that may still end", self.client(277, release, 59)),
            ("one running its script", self.client(277, release, wchan="wait")),
            ("a zombie", self.client(277, release, stat="Z")),
            ("one whose command line cannot be read", self.client(277, release, argv="unreadable")),
            ("one that exits meanwhile", self.client(277, release, argv="vanish")),
            ("the IPv4 client", self.client(703, "/sbin/dhclient -q -d")),
            ("the exit call after a release", self.client(704, "/sbin/dhclient -6 -x")),
            ("a request", self.client(705, "/sbin/dhclient -6 -S bridge0")),
            ("another option", self.client(706, "/sbin/dhclient -6 -rx")),
            ("a release for one interface", self.client(707, "/sbin/dhclient -6 -r bridge0")),
            ("a glob", self.client(708, "/sbin/dhclient -6 *")),
            ("another program with that text", process("900 S sh sh -c /sbin/dhclient -6 -r", sl=127, wchan="select")),
        ):
            with self.subTest(name):
                self.assertEqual(self.stopped(client), [])

    def test_a_command_stops_one_at_the_age_the_device_s_manager_does(self) -> None:
        # Texts and waits here assume the two agree (service/inspect.h).
        self.assertEqual(dhcp6_release.RELEASE_STUCK_SECONDS,
                         header_define("service/inspect.h", "TC_RELEASE_STUCK_SECONDS"))

    def test_the_pids_signalled_are_read_back(self) -> None:
        for output, pids in (("stopped 277\nstopped 278\n", {277, 278}), ("", set()), ("kill: 277: No such process\n", set())):
            with self.subTest(output), mock.patch("timecapsulesmb.device.dhcp6_release.run_ssh", return_value=completed(output)):
                self.assertEqual(REAL_STOP_STUCK_RELEASE(CONNECTION), pids)
        with mock.patch("timecapsulesmb.device.dhcp6_release.run_ssh", side_effect=SSH_TIMED_OUT):
            self.assertEqual(REAL_STOP_STUCK_RELEASE(CONNECTION), set())


class SettleReleaseTests(unittest.TestCase):
    """A read of ACPd's listener that failed counts only when no release ran on
    either side of it."""

    def settle(self, world: ReleaseWorld, *, may_stop: bool = True, read=None) -> dhcp6_release.ReleaseWait:
        self.started, self.told, self.paused = mock.Mock(), mock.Mock(), mock.Mock()
        self.reads = mock.Mock(side_effect=read or world.read)
        wait = dhcp6_release.ReleaseWait(may_stop=may_stop, on_start=self.started, on_stop=self.told, on_pause=self.paused)
        with world.patched():
            self.answered = dhcp6_release.settle_release(CONNECTION, self.reads, wait)
        self.assertEqual(self.answered, wait.answered)
        return wait

    def test_a_release_that_ends_at_any_moment_is_never_taken_for_another_cause(self) -> None:
        for may_stop in (True, False):
            for end in range(0, 101):
                with self.subTest(end=end, may_stop=may_stop):
                    world = ReleaseWorld(Release(-20, end + 0.5))
                    self.settle(world, may_stop=may_stop)
                    self.assertTrue(self.answered)
                    self.assertEqual(world.stops, [])

    def test_a_second_release_right_after_the_first_is_waited_for_too(self) -> None:
        for end in range(0, 60, 4):
            for gap in (0.5, 2, 5, 9, 14):
                with self.subTest(end=end, gap=gap):
                    world = ReleaseWorld(Release(-20, end), Release(end + gap, end + gap + 60, pid=278))
                    self.settle(world)
                    self.assertTrue(self.answered)

    def test_one_still_young_when_the_wait_is_over_gets_the_time_to_end(self) -> None:
        # Two in a row, each ending by itself: never called stuck, by a caller
        # that may stop one or by one that only waits.
        for may_stop in (True, False):
            for start in (62, 90, 119):
                with self.subTest(start=start, may_stop=may_stop):
                    world = ReleaseWorld(Release(-5, start - 1), Release(start, start + 69, pid=278))
                    wait = self.settle(world, may_stop=may_stop)
                    self.assertEqual((self.answered, wait.ended, world.stops), (True, "ended", []))
        # One without a lease is stuck by then: stopped, or rightly called so.
        for may_stop in (True, False):
            with self.subTest("no lease", may_stop=may_stop):
                world = ReleaseWorld(Release(-5, 89), Release(90, pid=278))
                wait = self.settle(world, may_stop=may_stop)
                self.assertEqual((self.answered, wait.held), (may_stop, not may_stop))
                self.assertGreaterEqual(world.now, 90 + dhcp6_release.RELEASE_STUCK_SECONDS)

    def test_a_release_that_never_ends_is_stopped_where_allowed(self) -> None:
        for age in (0, 10, 59, 60, 300):
            with self.subTest(age=age):
                world = ReleaseWorld(Release(-age))
                wait = self.settle(world)
                self.assertTrue(self.answered)
                self.assertEqual((world.stops, wait.stopped, wait.ended), ([277], {277}, "ended"))
                self.assertLess(world.now, max(0, 60 - age) + 20)
                # One already stuck is stopped at once: nothing to wait for.
                self.assertEqual(self.started.call_count, 1 if age < 59 else 0)
                self.told.assert_called_once_with()

    def test_a_caller_that_only_reads_never_stops_one(self) -> None:
        for age in (0, 60, 119, 300):
            with self.subTest(age=age):
                world = ReleaseWorld(Release(-age))
                wait = self.settle(world, may_stop=False)
                self.assertEqual((self.answered, wait.ended, world.stops, wait.stopped), (False, "held", [], set()))
                self.assertLessEqual(world.now, dhcp6_release.RELEASE_WAIT_SECONDS + 10)
                self.reads.assert_not_called()
        # One that has slept as long as the wait is not waited for, nor said to be.
        self.assertLess(world.now, 5)
        self.started.assert_not_called()

    def test_one_that_cannot_be_stopped_ends_the_wait(self) -> None:
        world = ReleaseWorld(Release(-50, stubborn=True))
        wait = self.settle(world)
        self.assertEqual((self.answered, wait.ended, wait.stopped), (False, "held", {277}))
        self.assertLessEqual(world.now, dhcp6_release.RELEASE_WAIT_SECONDS + 10)
        self.told.assert_called_once_with()

    def test_one_stopped_at_the_end_of_the_wait_is_looked_at_once_more(self) -> None:
        # A second one gets stuck just as the wait runs out.
        world = ReleaseWorld(Release(-5, 62), Release(63, pid=278))
        wait = self.settle(world)
        self.assertEqual((self.answered, wait.stopped), (True, {278}))

    def test_without_a_release_the_caller_s_verdict_stands(self) -> None:
        for world in (ReleaseWorld(deaf=True), ReleaseWorld(path_blocked=True)):
            wait = self.settle(world)
            self.assertEqual((self.answered, wait.fields()), (False, {"ended": "none", "answered": False}))
            self.reads.assert_called_once_with()
            self.started.assert_not_called()
            self.assertEqual(world.looks, 2)

    def test_without_a_release_one_lucky_read_is_not_enough(self) -> None:
        self.settle(ReleaseWorld(), read=[True, False])
        self.assertFalse(self.answered)
        self.settle(ReleaseWorld(), read=[True, True])
        self.assertTrue(self.answered)

    def test_after_a_release_one_answer_is_enough(self) -> None:
        wait = self.settle(ReleaseWorld(Release(-20, 10)), read=[False, True])
        self.assertTrue(self.answered)
        self.assertEqual(wait.fields(), {
            "ended": "ended", "answered": True, "waited_sec": 14, "stopped": 0,
            "last_seen": "dhclient (pid 277) in select for 28 s",
        })

    def test_a_port_still_silent_after_the_release_has_another_cause_too(self) -> None:
        wait = self.settle(ReleaseWorld(Release(-20, 10), deaf=True))
        self.assertEqual((self.answered, wait.ended, wait.seen), (False, "ended", True))

    def test_releases_without_end_do_not_hold_it_past_the_wait(self) -> None:
        world = ReleaseWorld(*(Release(n * 20 - 10, n * 20 + 8, pid=300 + n) for n in range(40)), deaf=True)
        wait = self.settle(world)
        self.assertEqual((self.answered, wait.ended), (False, "held"))
        self.assertLess(world.now, dhcp6_release.RELEASE_WAIT_SECONDS + dhcp6_release.RELEASE_LONGEST_SECONDS + 15)

    def test_releases_seen_only_after_the_failed_reads_do_not_hold_it_past_the_wait(self) -> None:
        # Each one starts after the look before the read and is gone at the
        # next look, so no look before a read ever has one to wait for.
        world = ReleaseWorld(deaf=True)
        listing = f"{release_row(2)}\n{PS_LISTING_END}"
        world.look_answers = {look: listing for look in range(2, 400, 2)}
        wait = self.settle(world)
        self.assertEqual((self.answered, wait.ended), (False, "held"))
        self.assertLess(world.now, dhcp6_release.RELEASE_WAIT_SECONDS + dhcp6_release.RELEASE_LONGEST_SECONDS + 15)

    def test_a_look_that_cannot_tell_does_not_end_a_wait(self) -> None:
        for answer in ("", OTHER_DHCLIENTS, SSH_TIMED_OUT):
            with self.subTest(str(answer)[:20]):
                world = ReleaseWorld(Release(-20, 60))
                world.look_answers = {2: answer, 3: answer}
                self.settle(world)
                self.assertTrue(self.answered)

    def test_an_ssh_failure_before_any_release_was_seen_is_raised(self) -> None:
        world = ReleaseWorld(Release(-20, 60))
        world.look_answers = {1: SSH_TIMED_OUT}
        with self.assertRaises(SshCommandTimeout):
            self.settle(world)

    def test_the_wait_keeps_its_facts_when_the_last_look_fails(self) -> None:
        world = ReleaseWorld(Release(-20, 4), deaf=True)
        world.look_answers = {3: SSH_TIMED_OUT}
        wait = self.settle(world)
        self.assertEqual((self.answered, wait.ended), (False, "ended"))
        self.assertIn("pid 277", wait.fields()["last_seen"])

    def test_a_caller_that_went_away_ends_the_wait(self) -> None:
        world = ReleaseWorld(Release(-20))
        wait = dhcp6_release.ReleaseWait(may_stop=True, on_pause=mock.Mock(side_effect=KeyboardInterrupt))
        with world.patched(), self.assertRaises(KeyboardInterrupt):
            dhcp6_release.settle_release(CONNECTION, world.read, wait)
        self.assertEqual(world.stops, [])

    def test_a_restart_under_way_or_hung_comes_first(self) -> None:
        for state, waits in (("none", True), ("not_taken", True), ("restarting", False), ("hung", False)):
            with self.subTest(state), \
                    mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict(state)):
                world = ReleaseWorld(Release(-300))
                self.settle(world)
                self.assertEqual((self.answered, bool(world.stops)), (waits, waits))
                cleared = ReleaseWorld(Release(-300))
                with cleared.patched():
                    dhcp6_release.clear_release(CONNECTION, dhcp6_release.ReleaseWait(may_stop=True))
                self.assertEqual(bool(cleared.stops), waits)


class SettledReadingTests(unittest.TestCase):
    """The one read again that commands and Checkup share."""

    UNANSWERED = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out",
                                   listed_by_bonjour=True, saved_mac="02:00:00:00:00:01")

    def settled(self, world: ReleaseWorld, answer: AirportAcpReading | None = None, **wait: object) -> AirportAcpReading:
        """The reading a caller goes on with. The device answers `answer`."""
        answer = answer or AirportAcpReading(password_matches=True)
        later = AirportAcpReading(password_matches=None, error="a later read's own error")
        with world.patched(), mock.patch(
            "timecapsulesmb.device.probe.read_airport_acp", side_effect=lambda *_a, **_k: answer if world.read() else later,
        ) as self.reads:
            return dhcp6_release.settled_reading(CONNECTION, self.UNANSWERED, dhcp6_release.ReleaseWait(**wait))

    def test_an_answer_after_the_release_replaces_the_reading(self) -> None:
        for answer in (AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:01"),
                       AirportAcpReading(password_matches=False)):
            with self.subTest(answer=answer):
                self.assertIs(self.settled(ReleaseWorld(Release(-20, 10)), answer), answer)
                self.reads.assert_called_once_with("root@10.0.0.2", "pw", attempts=1)

    def test_a_release_that_held_to_the_end_marks_the_first_reading(self) -> None:
        for name, world, may_stop in (
            ("only waited for", ReleaseWorld(Release(-300)), False),
            ("not to be stopped", ReleaseWorld(Release(-300, stubborn=True)), True),
        ):
            with self.subTest(name):
                reading = self.settled(world, may_stop=may_stop)
                # What the command knew of the device stays with it.
                self.assertEqual(reading, replace(self.UNANSWERED, release_held=True))
                self.assertTrue(reading.unanswered)

    def test_a_silence_with_another_cause_keeps_the_first_reading(self) -> None:
        for name, world in (
            ("no release", ReleaseWorld(deaf=True)),
            ("a blocked path", ReleaseWorld(path_blocked=True)),
            ("a release that ended", ReleaseWorld(Release(-20, 10), deaf=True)),
        ):
            with self.subTest(name):
                self.assertEqual(self.settled(world), self.UNANSWERED)
