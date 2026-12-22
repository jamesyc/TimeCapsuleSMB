from __future__ import annotations

import io
import ipaddress
import sys
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.probe import (
    ManagedRuntimeProbeResult,
    ProbeStepResult,
    ReadinessProbeResult,
)
from timecapsulesmb.services import home_wait
from timecapsulesmb.services.runtime_verification import verify_managed_runtime_ready
from timecapsulesmb.transport import deadline
from timecapsulesmb.transport.errors import SshAuthenticationError, SshError
from timecapsulesmb.transport.local import Router
from timecapsulesmb.transport.ssh import SshConnection

from tests.cli_support import FakeCommandContext, readiness_result


REBOOT_UP_TIMEOUT_MESSAGE = "Timed out waiting for SSH after reboot."


class CliFlowTests(unittest.TestCase):
    def make_connection(self) -> SshConnection:
        return SshConnection("root@10.0.0.2", "pw", "-o foo")

    def managed_runtime_probe(self, ready: bool) -> ManagedRuntimeProbeResult:
        status = "PASS" if ready else "FAIL"
        detail = "managed runtime is ready" if ready else "managed runtime is not ready"
        smbd = readiness_result(ready, detail, (f"{status}:managed smbd ready",))
        mdns = readiness_result(ready, detail, (f"{status}:managed mDNS registrant active",))
        return ManagedRuntimeProbeResult(
            ready=ready,
            detail=detail,
            smbd=smbd,
            mdns=mdns,
        )

    def verify_runtime(self, command_context: FakeCommandContext, *, timeout_seconds: int = 123, failure_message: str = "runtime failed"):
        return verify_managed_runtime_ready(
            self.make_connection(),
            callbacks=command_context.to_operation_callbacks(),
            stage="verify_runtime",
            timeout_seconds=timeout_seconds,
            heading="Checking runtime",
            failure_message=failure_message,
        )

    def test_verify_managed_runtime_ready_succeeds_when_runtime_ready(self) -> None:
        command_context = FakeCommandContext()
        with (
            mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn", return_value=self.managed_runtime_probe(True)) as verify_mock,
            mock.patch("timecapsulesmb.services.runtime_verification.read_runtime_log_tails_conn") as log_tail_mock,
        ):
            result = self.verify_runtime(command_context)

        self.assertTrue(result.ready)
        self.assertEqual(command_context.stages, ["verify_runtime"])
        self.assertEqual(verify_mock.call_args.kwargs["timeout_seconds"], 123)
        # The wait, and the minute that a pass under way at its end may take.
        wait = verify_mock.call_args.kwargs["wait"]
        self.assertEqual((wait.left(), wait.limit()), (123, 183))
        log_tail_mock.assert_not_called()

    def verify_through(self, answers, *, away: tuple[float, float] = (0, 0), taking: float = 0.0):
        """verify_managed_runtime_ready with `answers` in turn, the last one
        again after that, while this computer is on another network between
        two seconds. Each probe takes `taking` seconds. Returns the result or
        error, the probes' timeouts and what was said."""
        context, seconds, said = FakeCommandContext(), [], []
        left = list(answers)

        def probe(_connection, **kwargs):
            seconds.append(deadline.cap(None))
            home_wait.time.sleep(taking)
            answer = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(answer, Exception):
                raise answer
            return answer

        lan = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        started = home_wait.time.monotonic()

        def place() -> NetworkPlace:
            elsewhere = away[0] <= home_wait.time.monotonic() - started < away[1]
            return NetworkPlace(lan, (Router("en0", "10.0.0.1", "bb:00:00:00:00:09" if elsewhere else "aa:00:00:00:00:01"),))

        connection = SshConnection("root@10.0.0.2", "pw", "", home=HomeNetwork("aa:00:00:00:00:01"))
        with mock.patch("timecapsulesmb.checks.home.read_network_place", side_effect=place), \
                mock.patch("timecapsulesmb.device.probe.time", home_wait.time), \
                mock.patch("timecapsulesmb.device.probe.close_ssh_masters") as close, \
                mock.patch("timecapsulesmb.device.probe.probe_managed_runtime_once_conn", side_effect=probe), \
                mock.patch("timecapsulesmb.device.probe.read_manager_state", return_value=None), \
                mock.patch("timecapsulesmb.services.runtime_verification.read_runtime_log_tails_conn", return_value={}):
            callbacks = replace(context.to_operation_callbacks(), log=said.append)
            try:
                outcome: object = verify_managed_runtime_ready(
                    connection, callbacks=callbacks, stage="verify_runtime_reboot", timeout_seconds=100, heading="Checking",
                    failure_message="not ready")
            except Exception as exc:
                outcome = exc
        return SimpleNamespace(outcome=outcome, seconds=seconds, said="\n".join(map(str, said)), closed=close.call_count)

    @staticmethod
    def timed_out() -> ManagedRuntimeProbeResult:
        silent = ReadinessProbeResult(False, "no answer", (ProbeStepResult("smbd", "timeout", "no answer"),))
        return ManagedRuntimeProbeResult(ready=False, detail="no answer", smbd=silent, mdns=silent)

    def test_a_connection_lost_during_the_checks_is_made_again(self) -> None:
        lost, ready = SshError("Connection reset by peer"), self.managed_runtime_probe(True)
        got = self.verify_through([lost, lost, ready])
        self.assertTrue(got.outcome.ready)
        self.assertEqual(got.said.count("The connection to the device was lost. Trying again..."), 1)
        # What is left of the time, and no connection of the lost network.
        self.assertEqual((got.seconds, got.closed), ([160, 155, 150], 2))

    def test_a_connection_that_stays_lost_ends_the_checks(self) -> None:
        lost = SshError("Connection reset by peer")
        got = self.verify_through([lost])
        self.assertIs(got.outcome, lost)
        # Twenty scheduled polls and two final attempts share a single clock.
        self.assertEqual(len(got.seconds), 22)
        self.assertEqual(got.seconds[-2:], [60, 55])

    def test_time_away_does_not_count_toward_the_checks(self) -> None:
        # Away for longer than the checks' whole time, however they show it.
        ready = self.managed_runtime_probe(True)
        for answer in (SshError("Connection reset by peer"), self.timed_out()):
            with self.subTest(answer=type(answer).__name__):
                got = self.verify_through([answer, ready], away=(10, 300), taking=30)
                self.assertTrue(got.outcome.ready)
                self.assertEqual(got.seconds[0], 160)
                self.assertGreater(got.seconds[1], 50)
                self.assertIn("left the device's network", got.said)
                self.assertIn("is back on the device's network", got.said)

    def test_a_negative_result_never_restarts_the_verification_window(self) -> None:
        # Checks that answer nothing at home are a slow link or a device still
        # starting, which had their time.
        rejected = SshAuthenticationError("denied")
        for answer in (self.managed_runtime_probe(False), self.timed_out(), rejected):
            with self.subTest(answer=answer):
                got = self.verify_through([answer])
                if answer is rejected:
                    self.assertEqual(got.seconds, [160])
                else:
                    self.assertEqual(got.seconds, [*range(160, 60, -5), 60, 60])
                self.assertEqual(got.closed, 0)
                self.assertIsInstance(got.outcome, SshAuthenticationError if answer is rejected else DeviceError)

    def test_verify_managed_runtime_ready_fails_when_runtime_not_ready(self) -> None:
        command_context = FakeCommandContext()
        with (
            mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn", return_value=self.managed_runtime_probe(False)),
            mock.patch(
                "timecapsulesmb.services.runtime_verification.read_runtime_log_tails_conn",
                return_value={
                    "remote_rc_local_log_tail": "rc log",
                    "remote_discovery_log_tail": "mdns log",
                },
            ),
        ):
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(DeviceError) as raised:
                    self.verify_runtime(command_context)

        self.assertEqual(str(raised.exception), "runtime failed\nmanaged runtime is not ready")
        self.assertEqual(command_context.stages, ["verify_runtime"])
        self.assertEqual(command_context.debug_fields["remote_rc_local_log_tail"], "rc log")
        self.assertEqual(command_context.debug_fields["remote_discovery_log_tail"], "mdns log")

    def test_verify_managed_runtime_ready_keeps_original_failure_when_log_tail_fails(self) -> None:
        command_context = FakeCommandContext()
        with (
            mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn", return_value=self.managed_runtime_probe(False)),
            mock.patch("timecapsulesmb.services.runtime_verification.read_runtime_log_tails_conn", side_effect=RuntimeError("tail failed")),
        ):
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(DeviceError) as raised:
                    self.verify_runtime(command_context)

        self.assertEqual(str(raised.exception), "runtime failed\nmanaged runtime is not ready")
        self.assertEqual(command_context.debug_fields["remote_runtime_log_tail_error"], "tail failed")

    def test_verify_managed_runtime_ready_includes_runtime_timeout_detail(self) -> None:
        command_context = FakeCommandContext()
        smbd = readiness_result(False, "managed smbd readiness probe timed out", ("FAIL:managed smbd readiness probe timed out",))
        mdns = readiness_result(False, "managed mDNS takeover probe timed out", ("FAIL:managed mDNS takeover probe timed out",))
        result = ManagedRuntimeProbeResult(
            ready=False,
            detail="runtime verification timed out after 200s; managed smbd readiness probe timed out; managed mDNS takeover probe timed out",
            smbd=smbd,
            mdns=mdns,
            extra_steps=(ProbeStepResult("runtime_timeout", "fail", "runtime verification timed out after 200s"),),
        )
        output = io.StringIO()
        # A runtime that never got ready sends the device's logs with its error.
        logs = {"remote_runtime_log_tail": "runtime: waiting for the disk"}
        with mock.patch("timecapsulesmb.services.runtime_verification.probe_managed_runtime_conn", return_value=result), \
                mock.patch("timecapsulesmb.services.runtime_verification.read_runtime_log_tails_conn",
                           return_value=logs) as read_logs:
            with redirect_stdout(output):
                with self.assertRaises(DeviceError) as raised:
                    self.verify_runtime(command_context, timeout_seconds=200, failure_message="NetBSD 4 activation failed.")

        read_logs.assert_called_once()

        self.assertEqual(
            str(raised.exception),
            "NetBSD 4 activation failed.\nruntime verification timed out after 200s; managed smbd readiness probe timed out; managed mDNS takeover probe timed out",
        )
        self.assertIn("failed: runtime verification timed out after 200s", output.getvalue())

if __name__ == "__main__":
    unittest.main()
