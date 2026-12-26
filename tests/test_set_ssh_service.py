from __future__ import annotations

import ipaddress
import sys
import unittest
from pathlib import Path
from dataclasses import replace
from unittest import mock

from timecapsulesmb.app.stage_policy import stage_policy


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.services.reboot import unplug_if_on_network_note
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.integrations.acp import ACP_PORT, ACPConnectionError
from timecapsulesmb.checks import connection as machine
from timecapsulesmb.checks.connection import Diagnosis, Evidence, SshAnswer, Verdict
from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
from timecapsulesmb.services.acp_ssh import ACPUnreachableError, SshTurnedOn
from timecapsulesmb.transport.local import Router
from timecapsulesmb.services.reboot import SSH_ENABLE_NO_RETURN_MESSAGE, SSH_ENABLE_TIMEOUT_MESSAGE
from timecapsulesmb.services.reboot import RebootFlowError
from timecapsulesmb.services.set_ssh import (
    SettingRejected,
    settled_ssh_status,
    status_at_home,
    SSH_PORT,
    SetSshStatusResult,
    disable_set_ssh,
    enable_failure_code,
    enable_set_ssh,
    probe_set_ssh_status,
)
from timecapsulesmb.transport.errors import (
    SshCannotForkError,
    SshClientError,
    SshClientStoppedError,
    SshCommandTimeout,
    SshConnectTimeout,
    SshNetworkError,
)
from timecapsulesmb.transport.ssh import SshConnection
from tests.acp_replies import acp_ran
from tests.reboot_support import FakeAcpDevice, RecordingCallbacks


CONNECTION = SshConnection("root@10.0.0.2", "pw", "-o foo")
SSH_CLOSED = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False)
SSH_OPEN = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=True)


class SetSshServiceTests(unittest.TestCase):
    def test_probe_reports_likely_disabled_when_acp_open_and_ssh_closed(self) -> None:
        calls: list[tuple[str, int, float]] = []

        def tcp_error(host: str, port: int, timeout: float) -> str | None:
            calls.append((host, port, timeout))
            return None if port == ACP_PORT else "Connection refused"

        result = probe_set_ssh_status("root@10.0.0.2", timeout=1.5, tcp_connect_error_func=tcp_error)

        self.assertEqual(calls, [("10.0.0.2", ACP_PORT, 1.5), ("10.0.0.2", SSH_PORT, 1.5)])
        self.assertEqual(result.host, "10.0.0.2")
        self.assertTrue(result.acp_port_reachable)
        self.assertFalse(result.ssh_port_reachable)
        self.assertTrue(result.ssh_disabled_likely)
        self.assertEqual(result.summary, Summary("ssh.acp_reachable_ssh_closed", "AirPort ACP is reachable, but SSH is closed."))

    def test_probe_looks_a_missing_name_up_once(self) -> None:
        missing = "[Errno 8] nodename nor servname provided, or not known"
        look = mock.Mock(return_value=missing)
        result = probe_set_ssh_status("root@tc.local", tcp_connect_error_func=look)
        look.assert_called_once()
        self.assertEqual((result.acp_port_error, result.ssh_port_error), (missing, missing))

    def enable(self, device: FakeAcpDevice, *, no_wait: bool = False):
        recorder = RecordingCallbacks()
        with mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)) as enable:
            with device.patched():
                try:
                    result = enable_set_ssh(CONNECTION, no_wait=no_wait, callbacks=recorder.callbacks(), initial=SSH_CLOSED)
                except RebootFlowError as exc:
                    result = exc
        return result, recorder, enable

    def enable_against(self, connects: dict[int, list[str | None]], *, asked=SshAnswer.NONE):
        """enable_set_ssh after a first look where neither port opened;
        `connects` is what each port's later connects get, the last repeated."""
        ports: list[int] = []

        def connect(_host: str, port: int, _timeout: float) -> str | None:
            ports.append(port)
            answers = connects[port]
            return answers.pop(0) if len(answers) > 1 else answers[0]

        closed = SetSshStatusResult(
            host="10.0.0.2", acp_port_reachable=False, ssh_port_reachable=False, ssh_port_error="timed out",
        )
        with mock.patch.object(machine, "tcp_connect_error", side_effect=connect), \
                mock.patch.object(machine, "ask_ssh", return_value=(asked, "")), \
                mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug, \
                mock.patch("timecapsulesmb.services.reboot.reboot_device") as reboot:
            try:
                outcome: object = enable_set_ssh(CONNECTION, no_wait=False, initial=closed)
            except ACPUnreachableError as exc:
                outcome = exc
        return outcome, ports, set_dbug, reboot

    def test_ssh_that_opens_while_acp_is_tried_restarts_nothing(self) -> None:
        # A device still starting: port 22 opens before ACP's does.
        outcome, _ports, set_dbug, reboot = self.enable_against({ACP_PORT: ["timed out"], SSH_PORT: [None]})
        self.assertEqual((outcome.action, outcome.ssh_final_reachable), ("enable_noop", True))
        self.assertFalse(outcome.reboot_requested)
        set_dbug.assert_not_called()
        reboot.assert_not_called()

    def test_ssh_that_only_this_programs_connects_miss_restarts_nothing(self) -> None:
        # A slow link: port 22 timed out in 2 s, and ssh gets in.
        outcome, _ports, set_dbug, reboot = self.enable_against(
            {ACP_PORT: [None], SSH_PORT: ["timed out"]}, asked=SshAnswer.REACHED,
        )
        self.assertEqual(outcome.action, "enable_noop")
        set_dbug.assert_not_called()
        reboot.assert_not_called()

    def test_a_block_reported_only_by_ssh_stops_enable_before_the_write(self) -> None:
        outcome, _ports, set_dbug, reboot = self.enable_against(
            {ACP_PORT: [None], SSH_PORT: ["timed out"]}, asked=SshAnswer.FILTERED,
        )
        self.assertEqual(outcome.code, ErrorCode.LOCAL_NETWORK_FILTERED)
        set_dbug.assert_not_called()
        reboot.assert_not_called()

    def test_an_address_where_neither_port_answers_is_tried_again_before_giving_up(self) -> None:
        outcome, ports, set_dbug, _reboot = self.enable_against({ACP_PORT: ["timed out"], SSH_PORT: ["timed out"]})
        self.assertIsNone(outcome.code)
        self.assertEqual(outcome.message, "Could not connect to ACP.")
        self.assertEqual(ports.count(ACP_PORT), 3)
        set_dbug.assert_not_called()

    def test_enable_noops_when_ssh_is_already_open(self) -> None:
        with mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)) as enable:
            result = enable_set_ssh(CONNECTION, no_wait=False, initial=SSH_OPEN)

        enable.assert_not_called()
        self.assertEqual(result.action, "enable_noop")
        self.assertTrue(result.ssh_final_reachable)
        self.assertFalse(result.reboot_requested)
        self.assertEqual(result.summary.key, "ssh.already_enabled")

    def test_enable_sets_dbug_then_reboots_and_waits_for_ssh(self) -> None:
        device = FakeAcpDevice(ssh_open=False, ssh_up_after_boot=120.0)
        result, recorder, enable = self.enable(device)

        enable.assert_called_once()
        self.assertEqual(enable.call_args.args, ("10.0.0.2", "pw"))
        self.assertEqual(device.calls[:3], ["read", "sleep 1", "request"])
        self.assertEqual(recorder.stages, ["reboot", "wait_for_reboot_down", "wait_for_reboot_up"])
        self.assertTrue(recorder.measurement("reboot_cycle")["expect_ssh"])
        self.assertEqual(result.action, "enable_ssh")
        self.assertTrue(result.ssh_final_reachable)
        self.assertTrue(result.reboot_requested)
        self.assertEqual(result.summary.key, "ssh.configured")

    def test_enable_reports_the_address_the_device_came_back_at(self) -> None:
        result, _recorder, _enable = self.enable(FakeAcpDevice(ssh_open=False, new_address="10.0.0.9"))

        self.assertEqual(result.host, "10.0.0.9")
        self.assertTrue(result.ssh_final_reachable)

    def test_enable_no_wait_requests_the_reboot_and_skips_ssh_verification(self) -> None:
        device = FakeAcpDevice(ssh_open=False)
        result, _recorder, _enable = self.enable(device, no_wait=True)

        self.assertEqual(device.calls, ["request"])
        self.assertTrue(result.ssh_verification_skipped)
        self.assertFalse(result.ssh_final_reachable)
        self.assertEqual(result.summary, Summary("ssh.enable_requested", "SSH enable requested; not waiting for SSH to open."))

    def test_enable_fails_with_the_enable_message_and_says_whether_the_device_came_back(self) -> None:
        # Back on a new boot with SSH still closed, or no new boot at all
        # within the restart wait: each has its own code and next steps.
        # A device that never came back is not said to have SSH closed.
        for device, wait_result, code, message in (
            (FakeAcpDevice(ssh_open=False, ssh_up_after_boot=None), "ssh_not_open", "ssh_closed_after_restart",
             SSH_ENABLE_TIMEOUT_MESSAGE),
            # Nothing showed where this Mac was: the unplug is conditional.
            (FakeAcpDevice(ssh_open=False, kernel_after=10_000.0), "did_not_come_back_up", "ssh_enable_timeout",
             f"{SSH_ENABLE_NO_RETURN_MESSAGE} {unplug_if_on_network_note(None)}"),
        ):
            with self.subTest(wait_result=wait_result):
                result, recorder, _enable = self.enable(device)

                self.assertIsInstance(result, RebootFlowError)
                self.assertEqual(result.code, code)
                self.assertEqual(result.result, wait_result)
                self.assertEqual(str(result), message)
                # An unplug request restarts the wait's limit, so the message
                # names no length that could be wrong.
                self.assertNotIn("minutes", str(result))
                self.assertEqual(recorder.measurement("reboot_cycle")["result"], wait_result)

    def test_enable_passes_on_a_mac_that_left_the_devices_network(self) -> None:
        # Not ssh_enable_timeout, whose way out is an unplug: the device may
        # well be back, out of this Mac's sight.
        device = FakeAcpDevice(ssh_open=False, mac_network_changes=((20, ("172.20.10.0/28",)),))
        result, recorder, _enable = self.enable(device)

        self.assertIsInstance(result, RebootFlowError)
        self.assertEqual((result.code, result.result), ("client_left_network", "client_left_network"))
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "client_left_network")

    def test_enable_reports_a_device_that_never_restarted(self) -> None:
        result, _recorder, _enable = self.enable(FakeAcpDevice(ssh_open=False, reboots=False))

        self.assertEqual(result.code, "reboot_not_started")

    def disable(self, device: FakeAcpDevice, *, no_wait: bool = False, in_memory: BaseException | None = None):
        recorder = RecordingCallbacks()
        # The restart guard has its own tests (tests/test_wipe_disk.py).
        with mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh") as remove_dbug, \
                mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes",
                           side_effect=in_memory) as self.guard:
            with device.patched():
                try:
                    result = disable_set_ssh(CONNECTION, no_wait=no_wait, callbacks=recorder.callbacks(), initial=SSH_OPEN)
                except RebootFlowError as exc:
                    result = exc
        return result, recorder, remove_dbug

    def test_disable_stops_before_changing_anything_while_a_volume_is_in_memory(self) -> None:
        # Its restart would take the volume and what is saved on it.
        device = FakeAcpDevice()
        refused = DeviceError("in memory", code=ErrorCode.DISK_VOLUMES_IN_MEMORY)
        with self.assertRaises(DeviceError) as raised:
            self.disable(device, in_memory=refused)
        self.assertIs(raised.exception, refused)
        self.assertEqual(self.guard.call_args.args[0], CONNECTION)
        self.assertNotIn("request", device.calls)

    def test_disable_changes_nothing_once_this_computer_moved_or_slept(self) -> None:
        # The look at the disks before the change takes a while over SSH. What
        # answers after a move may be another AirPort.
        at_home, looks_like_home = (
            NetworkPlace((LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),),
                         (Router("en0", "10.0.0.1", mac),)) for mac in ("aa:00:00:00:00:01", "bb:00:00:00:00:09"))
        for name, now, slept, code in (
            ("stayed", at_home, 0, None),
            ("slept", at_home, 30, ErrorCode.CHECK_INTERRUPTED),
            ("moved", looks_like_home, 0, ErrorCode.DEVICE_OFF_NETWORK),
            ("lost its network", NetworkPlace((), ()), 0, ErrorCode.CLIENT_OFFLINE),
            # Away since before the command: nothing changes during it.
            ("was already away", None, 0, ErrorCode.DEVICE_OFF_NETWORK),
        ):
            here, asleep = [looks_like_home if now is None else at_home], [0]

            def look(*_args, now=now, slept=slept, here=here, asleep=asleep, **_kwargs) -> None:
                here[0], asleep[0] = now or here[0], slept

            # The router toward the device when it was last reached.
            connection = replace(CONNECTION, home=HomeNetwork("aa:00:00:00:00:01"))
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place", side_effect=lambda here=here: here[0]), \
                    mock.patch("timecapsulesmb.checks.home.sleep_offset", side_effect=lambda asleep=asleep: asleep[0]), \
                    mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes", side_effect=look), \
                    mock.patch("timecapsulesmb.services.set_ssh.reboot_device", return_value=None) as restart, \
                    mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh") as remove_dbug:
                if code is None:
                    disable_set_ssh(connection, no_wait=True, initial=SSH_OPEN)
                    remove_dbug.assert_called_once()
                    restart.assert_called_once()
                    continue
                with self.assertRaises(DeviceError) as raised:
                    disable_set_ssh(connection, no_wait=True, initial=SSH_OPEN)
                self.assertEqual(raised.exception.code, code)
                remove_dbug.assert_not_called()
                restart.assert_not_called()

    def test_disable_says_whether_the_device_may_have_taken_a_change_it_did_not_confirm(self) -> None:
        here = NetworkPlace((LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),),
                            (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))
        closed = SshNetworkError("Connecting to the device failed, SSH error: Connection to 10.0.0.2 closed by remote host.")
        timed_out = SshCommandTimeout("Timed out waiting for ssh command to finish: /usr/bin/acp remove dbug")
        unopened = SshConnectTimeout("Connecting to the device failed, SSH error: Operation timed out")
        no_program = SshClientError("Could not run ssh.")
        for name, answer, then, error, code, setting, said in (
            ("no answer in time", timed_out, here, DeviceError, "ssh_disable_unconfirmed", "uncertain", "Timed out waiting"),
            ("cut short", closed, here, DeviceError, "ssh_disable_unconfirmed", "uncertain", "closed by remote host"),
            ("ssh was stopped", SshClientStoppedError(15), here, DeviceError, "ssh_disable_unconfirmed", "uncertain", "stopped"),
            ("this Mac left meanwhile", closed, NetworkPlace((), ()), DeviceError, "ssh_disable_unconfirmed", "uncertain",
             "has no network connection"),
            # Nothing reached the device: the errors of any other command.
            ("never connected", unopened, here, SshConnectTimeout, None, "unsent", "Operation timed out"),
            ("no ssh to run", no_program, here, SshClientError, None, "unsent", "Could not run"),
            # The device's own answer.
            ("refused", acp_ran("nope", 22), here, SettingRejected, None, "rejected", "nope"),
            # acp was never run, so nothing was changed.
            ("no acp", acp_ran("sh: /usr/bin/acp: not found", 127), here, SettingRejected, None, "rejected", "not found"),
            ("no room for a program", SshCannotForkError("sh: Cannot fork"), here, SettingRejected, None, "rejected",
             "could not start a new program"),
        ):
            now = [here]

            def run(*_args, answer=answer, then=then, now=now, **_kwargs):
                now[0] = then
                if isinstance(answer, Exception):
                    raise answer
                return answer

            recorder = RecordingCallbacks()
            callbacks = recorder.callbacks()
            connection = replace(CONNECTION, home=HomeNetwork("aa:00:00:00:00:01"))
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place", side_effect=lambda now=now: now[0]), \
                    mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes"), \
                    mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=run), \
                    mock.patch("timecapsulesmb.services.set_ssh.reboot_device") as restart:
                with self.assertRaises(error) as raised:
                    disable_set_ssh(connection, no_wait=False, callbacks=callbacks, initial=SSH_OPEN)
                self.assertEqual(getattr(raised.exception, "code", None), code)
                self.assertIn(said, str(raised.exception))
                self.assertEqual(callbacks.work.setting, setting)
                # Never restarts a device whose setting is not known.
                restart.assert_not_called()

    def test_disable_that_finds_nothing_in_memory_removes_ssh_then_restarts(self) -> None:
        device = FakeAcpDevice(ssh_up_after_boot=None)
        _result, _recorder, remove_dbug = self.disable(device)
        self.guard.assert_called_once()
        remove_dbug.assert_called_once()

    def test_disable_noops_when_ssh_is_already_closed(self) -> None:
        with mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh") as remove_dbug:
            result = disable_set_ssh(CONNECTION, no_wait=False, initial=SSH_CLOSED)

        remove_dbug.assert_not_called()
        self.assertEqual(result.action, "disable_noop")
        self.assertEqual(result.summary.key, "ssh.already_disabled")

    def test_disable_proves_the_reboot_then_finds_ssh_still_closed(self) -> None:
        device = FakeAcpDevice(ssh_up_after_boot=None)
        result, recorder, remove_dbug = self.disable(device)

        remove_dbug.assert_called_once_with(CONNECTION, log=mock.ANY)
        self.assertEqual(device.calls[:3], ["read", "sleep 1", "request"])
        # Port 22 refuses once sshd would have started.
        self.assertEqual(device.calls.count("tcp 22"), 1)
        self.assertGreaterEqual(device.device_uptime(), 60)
        self.assertEqual(recorder.stages, ["check_in_memory_volumes", "disable_ssh", "reboot", "wait_for_reboot_down",
                                           "wait_for_reboot_up"])
        self.assertEqual([stage for stage in recorder.stages if stage_policy("set-ssh", stage) is None], [])
        self.assertFalse(recorder.measurement("reboot_cycle")["expect_ssh"])
        self.assertEqual(result.action, "disable_ssh")
        self.assertFalse(result.ssh_final_reachable)
        self.assertTrue(result.waited)
        self.assertEqual(result.summary.key, "ssh.disabled")

    def test_disable_never_claims_success_before_the_device_restarted(self) -> None:
        # The old check took a closed port 22 plus an open ACP port as a
        # finished reboot, which ACPd still answering during shutdown satisfied.
        device = FakeAcpDevice(reboots=False, ssh_open=False)
        result, _recorder, _remove = self.disable(device)

        self.assertEqual(result.code, "reboot_not_started")
        self.assertNotIn("tcp 22", device.calls)

    def test_disable_that_did_not_persist_fails(self) -> None:
        result, _recorder, _remove = self.disable(FakeAcpDevice(ssh_up_after_boot=10.0))

        self.assertEqual(result.code, "ssh_still_enabled")
        self.assertEqual(str(result), "SSH reopened after reboot. Disable did not persist.")

    def test_disable_device_that_never_comes_back(self) -> None:
        result, _recorder, _remove = self.disable(FakeAcpDevice(kernel_after=10_000))

        self.assertEqual(result.code, "reboot_not_finished")
        self.assertEqual(
            str(result),
            "Device went down after disable request but did not come back within timeout. "
            f"{unplug_if_on_network_note(None)}",
        )

    def test_disable_no_wait_requests_the_reboot_only(self) -> None:
        device = FakeAcpDevice()
        result, _recorder, remove_dbug = self.disable(device, no_wait=True)

        remove_dbug.assert_called_once()
        self.assertEqual(device.calls, ["request"])
        self.assertTrue(result.ssh_verification_skipped)
        self.assertEqual(result.summary.key, "ssh.disable_requested")


class SettledStatusTests(unittest.TestCase):
    """set-ssh --status and --disable say whether SSH is on, or why that is not known."""

    HOME = "aa:00:00:00:00:01"

    @staticmethod
    def place(router: str | None) -> NetworkPlace | None:
        here = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)
        return NetworkPlace(here, (Router("en0", "10.0.0.1", router),)) if router else None

    def test_a_refusal_counts_only_where_it_is_the_device_s(self) -> None:
        # Another computer has the address on a network that looks the same.
        refused, other = "[Errno 61] Connection refused", "bb:00:00:00:00:09"
        turned_down = "[Errno 65] No route to host, without looking for the device"
        for name, acp_error, router, code in (
            ("another network, nothing listens for ACP", refused, other, "device_off_network"),
            ("another network, ACP silent", "timed out", other, "device_off_network"),
            ("at home, ACP refused too: starting up, or another host", refused, self.HOME, "device_unreachable"),
            ("at home, only ACP is stuck", "timed out", self.HOME, None),
            ("at home, this Mac blocks ACP alone", turned_down, self.HOME, None),
            ("ACP opens", None, other, None),
        ):
            with self.subTest(name):
                got, _asked = self.settle(refused, acp_error=acp_error, router=router)
                self.assertEqual(getattr(got, "code", None), code)
                if code is None:
                    self.assertFalse(got.ssh_port_reachable)

    def settle(self, ssh_error: str | None, *, acp_error: str | None = None, asked=SshAnswer.NONE, router: str | None = None):
        status = SetSshStatusResult(
            host="10.0.0.2", acp_port_reachable=acp_error is None, ssh_port_reachable=ssh_error is None,
            acp_port_error=acp_error, ssh_port_error=ssh_error,
        )
        with mock.patch.object(machine, "ask_ssh", return_value=(asked, "")) as ask, \
                mock.patch.object(machine, "tcp_connect_error",
                                  side_effect=lambda _host, port, _timeout: ssh_error if port == SSH_PORT else acp_error), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=self.place(router)), \
                mock.patch.object(machine, "on_a_mac", return_value=True):
            try:
                return settled_ssh_status(status, HomeNetwork(self.HOME)), ask.called
            except DeviceError as exc:
                return exc, ask.called

    def test_an_open_or_refusing_port_is_the_answer(self) -> None:
        for error, reachable in ((None, True), ("[Errno 61] Connection refused", False)):
            with self.subTest(error=error):
                status, asked = self.settle(error)
                self.assertEqual((status.ssh_port_reachable, asked), (reachable, False))

    def test_an_open_port_counts_only_on_the_device_s_network(self) -> None:
        # The same addresses elsewhere, and another host's SSH.
        for name, acp_error, router, code in (
            ("at home", "timed out", self.HOME, None),
            ("elsewhere", "timed out", "bb:00:00:00:00:09", "device_off_network"),
            # A device that answers ACP is taken for the saved one, as its
            # router may have been replaced.
            ("a new router", None, "bb:00:00:00:00:09", None),
        ):
            with self.subTest(name):
                got, _asked = self.settle(None, acp_error=acp_error, router=router)
                self.assertEqual(getattr(got, "code", None), code)

    def test_another_host_s_ssh_is_not_taken_for_ssh_that_is_already_on(self) -> None:
        open_port = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=False, ssh_port_reachable=True, acp_port_error="timed out")
        for router, already_on in ((self.HOME, True), ("bb:00:00:00:00:09", False)):
            with self.subTest(router=router), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=self.place(router)), \
                    mock.patch.object(machine, "tcp_connect_error",
                                      side_effect=lambda _host, port, _timeout: None if port == SSH_PORT else "timed out"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as write:
                connection = replace(CONNECTION, home=HomeNetwork(self.HOME))
                if already_on:
                    self.assertEqual(enable_set_ssh(connection, no_wait=False, initial=open_port).summary.key, "ssh.already_enabled")
                else:
                    with self.assertRaises(DeviceError) as raised:
                        enable_set_ssh(connection, no_wait=False, initial=open_port)
                    self.assertEqual(raised.exception.code, "device_off_network")
                write.assert_not_called()

    def test_a_background_look_says_nothing_of_another_host(self) -> None:
        # The app's check runs often, so it does not diagnose: with ACP
        # silent, SSH that answers on another network is not the device's.
        for name, ssh_error, acp_error, router, known in (
            ("at home", None, "timed out", self.HOME, True),
            ("SSH answers elsewhere", None, "timed out", "bb:00:00:00:00:09", False),
            ("SSH refuses elsewhere", "[Errno 61] Connection refused", "timed out", "bb:00:00:00:00:09", False),
            ("ACP answers behind a new router", None, None, "bb:00:00:00:00:09", True),
            ("nothing to compare", None, "timed out", None, True),
            ("nothing answered", "timed out", "timed out", "bb:00:00:00:00:09", True),
        ):
            status = SetSshStatusResult(
                host="10.0.0.2", acp_port_reachable=acp_error is None, ssh_port_reachable=ssh_error is None,
                acp_port_error=acp_error, ssh_port_error=ssh_error,
            )
            with self.subTest(name), mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=self.place(router)):
                got = status_at_home(status, HomeNetwork(self.HOME))
                self.assertEqual(got == status, known)
                if not known:
                    self.assertEqual((got.ssh_port_reachable, got.acp_port_reachable), (False, False))
                    self.assertIn("although the addresses look alike.", got.ssh_port_error)

    def test_a_port_that_did_not_answer_is_asked_about(self) -> None:
        for asked, reachable in ((SshAnswer.REACHED, True), (SshAnswer.REFUSED, False)):
            with self.subTest(asked=asked):
                self.assertEqual(self.settle("timed out", asked=asked)[0].ssh_port_reachable, reachable)

    def test_what_keeps_the_answer_from_being_known_is_said(self) -> None:
        turned_down = "[Errno 65] No route to host, without looking for the device"
        for name, errors, code in (
            ("this Mac refuses the connects", (turned_down, turned_down), "acp_no_route"),
            ("nothing answers", ("timed out", "timed out"), "device_unreachable"),
            ("port 22 answers nobody", ("timed out", None), "ssh_not_answering"),
        ):
            with self.subTest(name):
                error, _asked = self.settle(errors[0], acp_error=errors[1])
                self.assertEqual(error.code, code)
                self.assertNotIn("SSH disabled", str(error))


class EnableFailureCodeTests(unittest.TestCase):
    """The code a failed ACP enable reports, which the app and the CLI share
    and which picks the steps both show."""

    def test_a_cause_the_port_probe_named_is_kept(self) -> None:
        stuck = ACPUnreachableError(Diagnosis("10.0.0.2", Verdict.ACP_STUCK, Evidence()))
        self.assertEqual(stuck.code, "acpd_broken")
        for stage in ("acp_port_probe", "acp_enable_ssh", None):
            with self.subTest(stage=stage):
                self.assertEqual(enable_failure_code(stuck, stage), stuck.code)

    def test_a_silent_address_is_judged_by_the_router_saved_with_the_device(self) -> None:
        # Nothing answers on either port: the router this computer reached the
        # device through says whether to unplug the device or reconnect.
        here = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)
        saved = "aa:00:00:00:00:01"
        closed = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=False, ssh_port_reachable=False)
        for router_now, saved_router, code in (
            (saved, saved, ErrorCode.DEVICE_SILENT),
            ("aa:00:00:00:00:02", saved, ErrorCode.DEVICE_OFF_NETWORK),
            # Nothing saved to compare with: no verdict, and the stage's code.
            (saved, None, ErrorCode.DEVICE_UNREACHABLE),
        ):
            with self.subTest(router_now=router_now, saved=saved_router):
                place = NetworkPlace(here, (Router("en0", "10.0.0.1", router_now),))
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                        mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                        mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                        mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place):
                    with self.assertRaises(ACPUnreachableError) as raised:
                        enable_set_ssh(replace(CONNECTION, home=HomeNetwork(saved_router)), no_wait=False, initial=closed)
                self.assertEqual(enable_failure_code(raised.exception, "acp_port_probe"), code)

    def test_nothing_answering_at_the_saved_address_is_an_unreachable_device(self) -> None:
        # The port probe's stage: neither SSH nor ACP answered there.
        self.assertEqual(
            enable_failure_code(ACPConnectionError("Could not connect to ACP."), "acp_port_probe"), ErrorCode.DEVICE_UNREACHABLE,
        )

    def test_a_failure_after_the_port_answered_is_a_remote_error(self) -> None:
        for stage in ("acp_enable_ssh", None):
            with self.subTest(stage=stage):
                self.assertEqual(enable_failure_code(ACPConnectionError("ACP receive failed"), stage), ErrorCode.REMOTE_ERROR)


if __name__ == "__main__":
    unittest.main()
