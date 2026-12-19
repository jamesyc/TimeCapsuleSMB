"""A command's ACP reads after its preflight (timecapsulesmb.services.acpd_release.settled_read)
on tests.release_world's simulated device, where a DHCPv6 release can begin at any time (README F25)."""
from __future__ import annotations

import unittest
from unittest import mock

from tests.release_world import SSH_TIMED_OUT, Release, ReleaseWorld
from timecapsulesmb.device import dhcp6_release
from timecapsulesmb.integrations.acp import ACPAuthError, ACPConnectionError, ACPPropertyError
from timecapsulesmb.services.acpd_release import settled_read
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.transport.ssh import SshConnection

CONNECTION = SshConnection("root@10.0.0.2", "pw", "")


class SettledReadTests(unittest.TestCase):
    def read(self, world: ReleaseWorld, read=None):
        """settled_read's value or error for a read that answers 113 whenever the device does."""
        self.messages, self.measured, self.reads = [], [], 0

        def answer() -> int:
            self.reads += 1
            if not world.read():
                raise ACPConnectionError(f"unanswered read {self.reads}")
            return 113

        # A read may be what verifies a firmware write: an app that went away does not end it.
        gone = mock.Mock(side_effect=AssertionError("the wait was given up"))
        callbacks = OperationCallbacks(
            log_summary=lambda summary: self.messages.append(summary.key), checkpoint=gone,
            record_execution_measurement=lambda kind, **fields: self.measured.append((kind, fields)),
        )
        with world.patched():
            try:
                return settled_read(CONNECTION, read or answer, callbacks)
            except Exception as exc:
                return exc

    def test_an_answer_is_taken_without_a_look_at_the_device(self) -> None:
        world = ReleaseWorld()
        self.assertEqual((self.read(world), self.reads, world.looks, self.measured), (113, 1, 0, []))

    def test_a_read_a_release_held_is_made_again_once_none_does(self) -> None:
        for name, release, stops, messages in (
            ("one with a lease", Release(-5, 62), [], ["acpd.waiting_for_network"]),
            ("one that never ends", Release(-5), [277], ["acpd.waiting_for_network", "acpd.stopped_stuck_release"]),
            ("one already stuck", Release(-300), [277], ["acpd.stopped_stuck_release"]),
            ("one that ended meanwhile", Release(-60, 5.1), [], []),
        ):
            with self.subTest(name):
                world = ReleaseWorld(release)
                self.assertEqual(self.read(world), 113)
                self.assertEqual((world.stops, self.messages), (stops, messages))
                (kind, fields), = self.measured
                self.assertEqual((kind, fields["step"], fields["answered"]), ("acpd_release_wait", "read", True))

    def test_a_silence_with_another_cause_keeps_the_reads_own_error(self) -> None:
        for name, world in (("a deaf port", ReleaseWorld(deaf=True)), ("a blocked path", ReleaseWorld(path_blocked=True)),
                            ("a release that cannot be stopped", ReleaseWorld(Release(-300, stubborn=True)))):
            with self.subTest(name):
                error = self.read(world)
                self.assertIsInstance(error, ACPConnectionError)
                self.assertEqual(str(error), f"unanswered read {self.reads}")
        self.assertLess(world.now, dhcp6_release.RELEASE_WAIT_SECONDS + 15)

    def test_an_ssh_failure_looking_for_a_release_leaves_the_acp_error(self) -> None:
        # Callers after a firmware write know what an ACP error means there.
        world = ReleaseWorld(Release(-300))
        world.look_answers = {1: SSH_TIMED_OUT}
        error = self.read(world)
        self.assertIsInstance(error, ACPConnectionError)
        self.assertEqual((self.reads, world.stops), (1, []))

    def test_an_error_acpd_answered_with_is_raised_at_once(self) -> None:
        for answer in (ACPAuthError("wrong password"), ACPPropertyError("no such property")):
            with self.subTest(type(answer).__name__):
                world, read = ReleaseWorld(Release(-300)), mock.Mock(side_effect=answer)
                self.assertIs(self.read(world, read), answer)
                self.assertEqual((read.call_count, world.looks), (1, 0))

    def test_an_error_acpd_answers_with_after_the_wait_is_raised(self) -> None:
        rejected = ACPAuthError("wrong password")
        read = mock.Mock(side_effect=[ACPConnectionError("timed out"), rejected])
        self.assertIs(self.read(ReleaseWorld(Release(-300)), read), rejected)
        self.assertEqual(len(self.measured), 1)
