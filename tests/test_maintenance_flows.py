"""The fsck, uninstall and activation steps the CLI and the app share."""
from __future__ import annotations

import re
import subprocess
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from timecapsulesmb.services.reboot import unplug_if_on_network_note
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.deploy.commands import REMOVAL_REFUSED_LINE
from timecapsulesmb.deploy.executor import FLUSH_REMOTE_FILESYSTEMS_COMMAND, remote_uninstall_payload, uninstall_files_left
from timecapsulesmb.deploy.verify import VerificationResult
from timecapsulesmb.device.disk_state import DiskState
from timecapsulesmb.device.errors import DeviceError, RsyncNotRunningError
from timecapsulesmb.device.storage import UNINSTALL_DRY_RUN_VOLUME_ROOT_PLACEHOLDER
from timecapsulesmb.app.recovery import cli_steps
from timecapsulesmb.services.storage import MountedVolumes
from timecapsulesmb.core.release import CLI_VERSION_CODE, RELEASE_TAG, release_major
from timecapsulesmb.device.probe import DISK_PAYLOAD_PROBLEMS, DeployedVersionProbeResult
from timecapsulesmb.services.activation import (
    MANUAL_START_AFTER_REBOOT_MESSAGE,
    OLDEST_ACTIVATABLE_RELEASE_TAG,
    OLDEST_ACTIVATABLE_VERSION_CODE,
    RUNTIME_RESTART_FAILURE_MESSAGE,
    ActivationInstallError,
    activate_runtime,
    installed_netbsd4_autostart,
)
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.maintenance import (
    FSCK_ALREADY_RUNNING_LINE,
    FSCK_ALREADY_RUNNING_MESSAGE,
    FSCK_DETAIL_LINE_LIMIT,
    FSCK_DID_NOT_RUN_MESSAGE,
    FsckOutcome,
    FSCK_PHASES,
    FSCK_NOT_UNMOUNTED_LINE,
    FSCK_CANNOT_START_MESSAGE,
    FSCK_NOT_UNMOUNTED_MESSAGE,
    FSCK_OUTPUT_TAIL_LINE_CHARS,
    FSCK_OUTPUT_TAIL_LINES,
    FSCK_REMOTE_COMMAND_TIMEOUT_SECONDS,
    FSCK_SESSION_DROPPED_MESSAGE,
    UNINSTALL_FILES_REMAIN_MESSAGE,
    UNINSTALL_REBOOT_NO_DOWN_MESSAGE,
    FsckTarget,
    UNINSTALL_DISKS_UNREAD,
    prepare_uninstall,
    reboot_after_uninstall,
    build_remote_fsck_script,
    fsck_crash_signal,
    fsck_failure_message,
    fsck_phase,
    run_fsck,
    select_fsck_target,
)
from timecapsulesmb.integrations.acp import ACPConnectionError
from timecapsulesmb.services.reboot import REBOOT_NO_DOWN_MESSAGE, REBOOT_UP_TIMEOUT_MESSAGE, REBOOT_UP_TIMEOUT_SECONDS, RebootFlowError
from timecapsulesmb.transport.errors import SshConnectionLostError, SshNetworkError, TransportError
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection
from tests.device_ps import stop_stuck_line, stuck_stop_output
from tests.reboot_support import FakeAcpDevice, FakeInstalledRuntime
from tests.test_summaries import LANGUAGES, catalog, placeholder_types


class RecordingCallbacks:
    def __init__(self) -> None:
        self.stages: list[str] = []
        self.messages: list[str] = []
        self.fields: dict[str, object] = {}
        self.debug: dict[str, object] = {}
        self.progress: list[tuple[str, dict[str, object]]] = []
        self.measurements: list[tuple[str, dict[str, object]]] = []
        self.callbacks = OperationCallbacks(
            set_stage=self.stages.append,
            log=self.messages.append,
            update_fields=self.fields.update,
            add_debug_fields=self.debug.update,
            report_progress=lambda stage, **fields: self.progress.append((stage, fields)),
            record_execution_measurement=lambda kind, **fields: self.measurements.append((kind, fields)),
        )


CONNECTION = SshConnection("root@10.0.0.2", "pw", "-o foo")
FSCK_TARGET = FsckTarget(device="/dev/dk2", mountpoint="/Volumes/dk2", name="Data", builtin=True)


class FsckHarness:
    """run_fsck against a fake SSH session and a simulated device.

    Only the transport is faked: the SSH session and the device's ACP, so the
    reboot decisions run as in production.
    """

    # The restart guard's side effect; None finds nothing in memory.
    in_memory = None

    def run_fsck(self, stdout: str, *, reboot: bool = True, wait: bool = True, returncode: int = 0,
                 device: FakeAcpDevice | None = None, runtime: FakeInstalledRuntime | None = None,
                 netbsd4_autostart: bool | None = None, seconds_per_line: float = 0.0,
                 transport_error: Exception | None = None, target: FsckTarget = FSCK_TARGET):
        """`seconds_per_line` passes before each line arrives; `transport_error`
        ends the session after the last line."""
        recorder = RecordingCallbacks()
        device = device or FakeAcpDevice()
        self.last_device = device
        runtime = runtime or FakeInstalledRuntime()
        proc = SimpleNamespace(stdout=stdout, returncode=returncode)
        clock = [0.0]

        def remote(*_args, on_line=None, **_kwargs):
            device.calls.append("run_ssh")
            # The transport passes each line on as it arrives.
            for line in stdout.splitlines():
                clock[0] += seconds_per_line
                on_line(line)
            if transport_error is not None:
                raise transport_error
            return proc

        # The restart guard has its own tests (tests/test_wipe_disk.py): here
        # it finds nothing unless a case says otherwise.
        with mock.patch("timecapsulesmb.services.maintenance.run_ssh", side_effect=remote) as run_ssh, \
                mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes",
                           side_effect=self.in_memory) as self.guard:
            with device.patched(), runtime.patched():
                try:
                    outcome = run_fsck(
                        CONNECTION, target, reboot=reboot, wait=wait, callbacks=recorder.callbacks,
                        netbsd4_autostart=netbsd4_autostart, now=lambda: clock[0],
                    )
                except (RebootFlowError, TransportError) as exc:
                    outcome = exc
        return outcome, recorder, run_ssh, device


class RunFsckTests(FsckHarness, unittest.TestCase):
    def test_fsck_that_restarts_stops_before_running_while_a_volume_is_in_memory(self) -> None:
        refused = DeviceError("in memory", code=ErrorCode.DISK_VOLUMES_IN_MEMORY)
        self.in_memory = mock.Mock(side_effect=refused)
        with self.assertRaises(DeviceError) as raised:
            self.run_fsck("tcapsule-fsck: fsck_hfs exit status 0\n")
        self.assertIs(raised.exception, refused)
        # Neither fsck_hfs nor the restart ran.
        self.assertEqual(self.guard.call_args.args[0], CONNECTION)
        self.assertNotIn("run_ssh", self.last_device.calls)
        self.assertNotIn("request", self.last_device.calls)

    def test_fsck_without_a_restart_does_not_check_for_in_memory_volumes(self) -> None:
        outcome, recorder, _run_ssh, _device = self.run_fsck("tcapsule-fsck: fsck_hfs exit status 0\n", reboot=False)
        self.assertEqual(outcome.status, 0)
        self.guard.assert_not_called()
        self.assertNotIn("check_in_memory_volumes", recorder.stages)

    def stalled(self, *rows: str) -> mock._patch:
        from timecapsulesmb.device.processes import PS_LISTING_END

        return mock.patch("timecapsulesmb.device.acpd.read_processes", return_value="\n".join((*rows, PS_LISTING_END)))

    def test_a_process_stuck_on_the_disk_refuses_before_file_sharing_is_stopped(self) -> None:
        # The script's first step stops file sharing, and an smbd stuck on the
        # disk would not stop, leaving sharing half off (5996b0f8). A repair
        # without a restart has no other check.
        for reboot in (False, True):
            with self.subTest(reboot=reboot), self.stalled("  8115 1 8115 D 127 biowait 0:04.00 smbd"):
                with self.assertRaises(DeviceError) as raised:
                    self.run_fsck("tcapsule-fsck: fsck_hfs exit status 0\n", reboot=reboot)
                self.assertEqual(raised.exception.code, ErrorCode.DISK_NOT_RESPONDING)
                self.assertIn("Nothing was changed.", str(raised.exception))
                self.assertNotIn("run_ssh", self.last_device.calls)
                self.assertNotIn("request", self.last_device.calls)

    def test_a_process_waiting_for_kernel_memory_refuses_before_file_sharing_is_stopped(self) -> None:
        # No signal ends the wait: an smbd there would not stop, and a diskd
        # there holds up the disk. Refused under its own code, with or
        # without the restart.
        for row in ("  8115 1 8115 D 127 vmmapva 0:04.00 smbd", "  377 1 39 D 127 vmmapva 0:00.40 diskd"):
            for reboot in (False, True):
                with self.subTest(row=row, reboot=reboot), self.stalled(row):
                    with self.assertRaises(DeviceError) as raised:
                        self.run_fsck("tcapsule-fsck: fsck_hfs exit status 0\n", reboot=reboot)
                    self.assertEqual(raised.exception.code, ErrorCode.KERNEL_MEMORY_LOW)
                    self.assertTrue(str(raised.exception).startswith("The device has run short of memory"))
                    self.assertIn("Nothing was changed.", str(raised.exception))
                    self.assertNotIn("run_ssh", self.last_device.calls)
                    self.assertNotIn("request", self.last_device.calls)

    def test_a_stuck_disk_check_keeps_its_own_code(self) -> None:
        row = "  4211 4200 4200 D 127 biowait 1:12.04 fsck_hfs"
        with self.stalled(row), self.assertRaises(DeviceError) as raised:
            self.run_fsck("tcapsule-fsck: fsck_hfs exit status 0\n", reboot=False)
        self.assertEqual(raised.exception.code, ErrorCode.DISK_CHECK_NOT_RESPONDING)

    def test_a_device_that_cannot_start_a_process_is_refused_before_anything_stops(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value="sh: Cannot fork\n"), \
                self.assertRaises(DeviceError) as raised:
            self.run_fsck("tcapsule-fsck: fsck_hfs exit status 0\n", reboot=False)
        self.assertEqual(raised.exception.code, ErrorCode.DEVICE_CANNOT_START_PROGRAMS)
        self.assertIn("Nothing was changed.", str(raised.exception))
        self.assertNotIn("run_ssh", self.last_device.calls)

    def test_a_busy_disk_or_an_unread_process_list_goes_on_to_the_script(self) -> None:
        # A process waiting briefly on the disk is not stuck; a list that did
        # not come back is refused by the script's own check.
        for name, listing in (("brief wait", self.stalled("  8115 1 8115 D 3 biowait 0:04.00 smbd")),
                              ("unread", mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=""))):
            with self.subTest(name), listing:
                outcome, _recorder, _run_ssh, _device = self.run_fsck(
                    "tcapsule-fsck: fsck_hfs exit status 0\n", reboot=False)
                self.assertEqual(outcome.status, 0)

    def test_clean_fsck_then_requests_the_reboot_and_waits(self) -> None:
        outcome, recorder, run_ssh, device = self.run_fsck(
            "--- fsck_hfs /dev/dk2 ---\nOK\ntcapsule-fsck: fsck_hfs exit status 0\n")

        self.assertEqual((outcome.status, outcome.failure, outcome.reboot_requested, outcome.waited), (0, None, True, True))
        # Nothing to start afterwards (NetBSD6 starts file sharing at boot), so
        # nothing is asked of the device once SSH is back.
        self.assertEqual(recorder.stages, ["check_in_memory_volumes", "run_fsck", "reboot", "wait_for_reboot_down",
                                           "wait_for_reboot_up"])
        self.assertIsNone(outcome.runtime_restart_error)
        self.assertNotIn("runtime_restarted", recorder.fields)
        self.assertEqual(recorder.messages[:3], ["--- fsck_hfs /dev/dk2 ---", "OK", "tcapsule-fsck: fsck_hfs exit status 0"])
        self.assertEqual(recorder.fields["returncode"], 0)
        self.assertTrue(recorder.fields["reboot_was_attempted"])
        self.assertTrue(recorder.fields["device_came_back_after_reboot"])
        kwargs = dict(run_ssh.call_args.kwargs)
        self.assertTrue(callable(kwargs.pop("on_line")))
        # On a terminal, so that fsck_hfs writes each step as it starts.
        self.assertEqual(kwargs, {"check": False, "raise_no_answer": False, "timeout": FSCK_REMOTE_COMMAND_TIMEOUT_SECONDS, "tty": True})
        # The reboot is one ACP request from the host, after fsck has reported.
        self.assertEqual(device.calls[:4], ["run_ssh", "read", "sleep 1", "request"])
        self.assertEqual(device.calls.count("request"), 1)
        self.assertTrue(device.served_new_boot)

    def test_reboot_gets_two_minutes_to_start_and_the_default_limit_to_return(self) -> None:
        for kernel_after, ok in ((110.0, True), (10_000.0, False)):
            with self.subTest(kernel_after=kernel_after):
                device = FakeAcpDevice(shutdown_after=100.0, kernel_after=kernel_after)
                outcome, _recorder, _run_ssh, _device = self.run_fsck("tcapsule-fsck: fsck_hfs exit status 0\n", device=device)
                if ok:
                    # ACP kept answering for 100 s: past deploy's 90 s, inside fsck's 120 s.
                    self.assertTrue(outcome.waited)
                else:
                    self.assertEqual(outcome.code, "reboot_not_finished")
                    self.assertGreaterEqual(device.now - 1000.0, 100 + REBOOT_UP_TIMEOUT_SECONDS)

    def test_failed_fsck_still_reboots_and_reports_the_failure(self) -> None:
        outcome, recorder, _run_ssh, device = self.run_fsck("tcapsule-fsck: fsck_hfs exit status 8\n")

        self.assertEqual(outcome.status, 8)
        self.assertEqual(outcome.failure, "fsck_hfs exited with status 8; the disk may still need repair.")
        self.assertTrue(outcome.waited)
        self.assertEqual(recorder.fields["returncode"], 8)
        self.assertEqual(device.calls.count("request"), 1)
        # The app marks the last step failed and telemetry records it: that is
        # the repair, not the reboot that followed it.
        self.assertEqual(recorder.stages[-1], "run_fsck")

    # fsck_hfs's output on the field volume whose recheck crashed it.
    CRASHED_RUN = (
        "--- fsck_hfs /dev/dk2 ---\n"
        "** Checking Journaled HFS Plus volume.\n"
        "** Checking Catalog file.\n"
        "   Invalid node structure\n"
        "** Repairing volume.\n"
        "** Rechecking volume.\n"
        "** Checking Catalog file.\n"
        "tcapsule-fsck: fsck_hfs exit status 138\n"
    )

    def test_a_crashed_fsck_hfs_names_its_signal_and_still_reboots(self) -> None:
        outcome, recorder, _run_ssh, device = self.run_fsck(self.CRASHED_RUN)

        self.assertEqual(outcome.status, 138)
        self.assertEqual(
            outcome.failure,
            "fsck_hfs crashed with SIGBUS (exit status 138) before it finished. Apple's disk checker usually "
            "crashes the same way again on this volume, so repairing it again on the device will not get further. "
            "To repair the volume, take the disk out, connect it to a Mac with a SATA-to-USB adapter and run First "
            "Aid in Disk Utility.",
        )
        self.assertEqual(recorder.fields["returncode"], 138)
        # The reboot is what starts file sharing again, crash or not.
        self.assertTrue(outcome.waited)
        self.assertEqual(device.calls.count("request"), 1)
        self.assertEqual(recorder.stages[-1], "run_fsck")
        # Telemetry gets what fsck_hfs printed, without the script's own lines.
        self.assertEqual(recorder.debug["fsck_output_tail"], [
            "** Checking Journaled HFS Plus volume.",
            "** Checking Catalog file.",
            "   Invalid node structure",
            "** Repairing volume.",
            "** Rechecking volume.",
            "** Checking Catalog file.",
        ])

    def test_a_crash_on_a_usb_volume_says_to_connect_the_disk_as_it_is(self) -> None:
        # A USB disk needs no adapter and does not come out of the device.
        usb = FsckTarget(device="/dev/dk5", mountpoint="/Volumes/dk5", name="Backup", builtin=False)
        outcome, _recorder, _run_ssh, _device = self.run_fsck(self.CRASHED_RUN, target=usb)

        self.assertTrue(outcome.failure.startswith("fsck_hfs crashed with SIGBUS (exit status 138) before it finished."))
        self.assertTrue(outcome.failure.endswith(
            "To repair the volume, connect the disk to a Mac and run First Aid in Disk Utility."))
        self.assertNotIn("SATA", outcome.failure)
        self.assertIn("SATA-to-USB adapter", fsck_failure_message(138, builtin=True))

    def test_each_crash_signal_is_named_by_its_netbsd_number(self) -> None:
        # NetBSD numbers, not the host's: Linux's SIGBUS is 7.
        for status, name in ((132, "SIGILL"), (133, "SIGTRAP"), (134, "SIGABRT"), (135, "SIGEMT"), (136, "SIGFPE"),
                             (138, "SIGBUS"), (139, "SIGSEGV"), (140, "SIGSYS")):
            with self.subTest(status=status):
                failure = fsck_failure_message(status)
                self.assertTrue(failure.startswith(f"fsck_hfs crashed with {name} (exit status {status})"))
                self.assertEqual(fsck_crash_signal(status), name)

    def test_an_exit_status_that_is_no_crash_keeps_the_plain_failure(self) -> None:
        # Its own failure (8), a signal that ended it rather than a crash
        # (SIGKILL, SIGTERM), or no signal NetBSD crashes with.
        for status in (1, 8, 128, 137, 143, 168):
            with self.subTest(status=status):
                self.assertIsNone(fsck_crash_signal(status))
                self.assertEqual(fsck_failure_message(status),
                                 f"fsck_hfs exited with status {status}; the disk may still need repair.")
        self.assertIsNone(fsck_crash_signal(0))
        self.assertIsNone(fsck_failure_message(0))

    def test_only_a_failed_run_sends_its_last_lines_and_only_the_last_ones(self) -> None:
        clean_run = "--- fsck_hfs /dev/dk2 ---\n** Checking Catalog file.\ntcapsule-fsck: fsck_hfs exit status 0\n"
        _outcome, recorder, _run_ssh, _device = self.run_fsck(clean_run)
        self.assertNotIn("fsck_output_tail", recorder.debug)

        damaged = "".join(f"   Missing thread record (id = {n}) {'x' * 300}\n" for n in range(30))
        _outcome, recorder, _run_ssh, _device = self.run_fsck(
            f"--- fsck_hfs /dev/dk2 ---\n{damaged}tcapsule-fsck: fsck_hfs exit status 8\n")
        tail = recorder.debug["fsck_output_tail"]
        self.assertEqual(len(tail), FSCK_OUTPUT_TAIL_LINES)
        self.assertTrue(tail[0].startswith("   Missing thread record (id = 10) "))
        self.assertTrue(tail[-1].startswith("   Missing thread record (id = 29) "))
        self.assertTrue(all(len(line) == FSCK_OUTPUT_TAIL_LINE_CHARS for line in tail))

    def test_no_reboot_requests_nothing_and_does_not_wait(self) -> None:
        outcome, recorder, _run_ssh, device = self.run_fsck(
            "tcapsule-fsck: fsck_hfs exit status 0\n", reboot=False)

        self.assertEqual((outcome.reboot_requested, outcome.waited), (False, False))
        self.assertNotIn("reboot_was_attempted", recorder.fields)
        self.assertEqual(device.calls, ["run_ssh"])

    def test_no_wait_requests_the_reboot_without_observing_it(self) -> None:
        outcome, recorder, _run_ssh, device = self.run_fsck(
            "tcapsule-fsck: fsck_hfs exit status 0\n", wait=False)

        self.assertEqual((outcome.reboot_requested, outcome.waited), (True, False))
        self.assertTrue(recorder.fields["reboot_was_attempted"])
        self.assertEqual(device.calls, ["run_ssh", "request"])

    def test_no_wait_reports_a_rejected_reboot_request(self) -> None:
        outcome, _recorder, _run_ssh, device = self.run_fsck(
            "tcapsule-fsck: fsck_hfs exit status 0\n", wait=False,
            device=FakeAcpDevice(request_error=ACPConnectionError("refused")))

        self.assertIsInstance(outcome, RebootFlowError)
        self.assertEqual(outcome.code, "remote_error")
        # A clean repair has nothing to add to the reboot error.
        self.assertEqual(str(outcome), "ACP reboot request could not be confirmed: refused")
        self.assertEqual(device.calls, ["run_ssh", "request"])

    def test_rejected_no_wait_request_keeps_the_failed_repair(self) -> None:
        outcome, _recorder, _run_ssh, device = self.run_fsck(
            "tcapsule-fsck: fsck_hfs exit status 8\n", wait=False,
            device=FakeAcpDevice(request_error=ACPConnectionError("refused")))

        self.assertIsInstance(outcome, RebootFlowError)
        self.assertEqual(outcome.code, "remote_error")
        # The reboot error comes first; the repair failure is not lost behind it.
        self.assertEqual(
            str(outcome),
            "ACP reboot request could not be confirmed: refused\n"
            "fsck_hfs exited with status 8; the disk may still need repair.",
        )
        self.assertIsInstance(outcome.__cause__, RebootFlowError)
        self.assertEqual(device.calls.count("request"), 1)

    def test_waited_request_error_is_observed_without_a_second_request(self) -> None:
        outcome, _recorder, _run_ssh, device = self.run_fsck(
            "tcapsule-fsck: fsck_hfs exit status 0\n",
            device=FakeAcpDevice(request_error=ACPConnectionError("ACP receive failed: timed out")))

        self.assertEqual(outcome.status, 0)
        self.assertTrue(outcome.waited)
        self.assertEqual(device.calls.count("request"), 1)
        self.assertTrue(device.served_new_boot)

    def test_fsck_that_never_ran_does_not_reboot_and_keeps_the_ssh_status(self) -> None:
        outcome, recorder, _run_ssh, device = self.run_fsck("stopping file sharing failed\n", returncode=1)

        self.assertIsNone(outcome.status)
        self.assertEqual(outcome.failure, FSCK_DID_NOT_RUN_MESSAGE)
        self.assertIsNone(outcome.failure_code)
        self.assertEqual((outcome.reboot_requested, outcome.waited), (False, False))
        self.assertEqual(recorder.fields, {"returncode": 1})
        self.assertEqual(device.calls, ["run_ssh"])

    def test_an_outcomes_code_is_why_fsck_never_ran_else_why_sharing_did_not_restart(self) -> None:
        cases = (
            (FsckOutcome(None, "did not run", False, False), ErrorCode.REMOTE_ERROR),
            (FsckOutcome(None, "did not run", False, False, failure_code=ErrorCode.FSCK_ALREADY_RUNNING),
             ErrorCode.FSCK_ALREADY_RUNNING),
            (FsckOutcome(0, "no sharing", True, True, runtime_restart_error="no sharing"), ErrorCode.RUNTIME_NOT_RESTARTED),
            (FsckOutcome(0, "no payload", True, True, runtime_restart_error="no payload",
                         runtime_restart_code=ErrorCode.PAYLOAD_MISSING_FROM_DISK), ErrorCode.PAYLOAD_MISSING_FROM_DISK),
            # A plain fsck_hfs status: the message says it all.
            (FsckOutcome(8, "status 8", True, True), None),
            (FsckOutcome(0, None, True, True), None),
        )
        for outcome, code in cases:
            with self.subTest(outcome=outcome):
                self.assertEqual(outcome.error_code, code)

    def test_a_process_that_would_not_stop_is_named_and_nothing_restarts(self) -> None:
        # The preamble's stop: one it left asleep on the disk is a stuck
        # service, as deploy and uninstall report it; one still exiting, or
        # a stop that failed without saying what it left, says fsck did not run.
        from timecapsulesmb.services.maintenance import FSCK_STOP_TIMEOUT_MESSAGE

        unreadable = "process service did not show its command line (pid 41); retry after its active work finishes"
        cases = (
            (stuck_stop_output(), ErrorCode.MANAGER_STOP_TIMEOUT, FSCK_STOP_TIMEOUT_MESSAGE, "stop_stuck"),
            (f"{unreadable}\n{stop_stuck_line(41, 'service', wchan='biolock')}\n",
             ErrorCode.MANAGER_STOP_TIMEOUT, FSCK_STOP_TIMEOUT_MESSAGE, "stop_stuck"),
            (f"{unreadable}\n{stop_stuck_line(41, 'service', sl=3)}\n", None, FSCK_DID_NOT_RUN_MESSAGE, "stop_busy"),
            (stuck_stop_output("service", 33, stat="S", sl=4, wchan="wait"), None, FSCK_DID_NOT_RUN_MESSAGE, "stop_busy"),
            ("process smbd did not stop\n", None, FSCK_DID_NOT_RUN_MESSAGE, None),
            # sh ends there, so nothing after it ran; earlier it is only a log line.
            ("sh: Cannot fork\n", ErrorCode.DEVICE_CANNOT_START_PROGRAMS, FSCK_CANNOT_START_MESSAGE, None),
            ("sh: Cannot fork\nprocess smbd did not stop\n", None, FSCK_DID_NOT_RUN_MESSAGE, None),
        )
        for stdout, code, message, telemetry in cases:
            with self.subTest(stdout=stdout):
                outcome, recorder, _run_ssh, device = self.run_fsck(stdout, returncode=1)

                self.assertIsNone(outcome.status)
                self.assertEqual((outcome.failure, outcome.failure_code), (message, code))
                self.assertEqual((outcome.reboot_requested, outcome.waited), (False, False))
                self.assertEqual(device.calls, ["run_ssh"])
                self.assertEqual([key for key in recorder.debug if key.startswith("stop_")],
                                 [telemetry] if telemetry else [])

    def test_volume_still_mounted_explains_why_fsck_did_not_run(self) -> None:
        outcome, _recorder, _run_ssh, device = self.run_fsck(f"{FSCK_NOT_UNMOUNTED_LINE}\n", returncode=1)

        self.assertIsNone(outcome.status)
        self.assertEqual(outcome.failure, FSCK_NOT_UNMOUNTED_MESSAGE)
        self.assertNotIn("request", device.calls)

    def test_device_that_never_goes_down_fails_the_reboot(self) -> None:
        outcome, recorder, _run_ssh, device = self.run_fsck(
            "tcapsule-fsck: fsck_hfs exit status 0\n", device=FakeAcpDevice(reboots=False))

        self.assertIsInstance(outcome, RebootFlowError)
        self.assertEqual(outcome.code, "reboot_not_started")
        self.assertEqual(str(outcome), REBOOT_NO_DOWN_MESSAGE)
        self.assertTrue(recorder.fields["reboot_was_attempted"])
        self.assertEqual(device.calls.count("request"), 1)

    def test_device_that_never_goes_down_keeps_the_failed_repair(self) -> None:
        outcome, recorder, _run_ssh, _device = self.run_fsck(
            "tcapsule-fsck: fsck_hfs exit status 8\n", device=FakeAcpDevice(reboots=False))

        self.assertIsInstance(outcome, RebootFlowError)
        self.assertEqual(outcome.code, "reboot_not_started")
        self.assertEqual(
            str(outcome),
            f"{REBOOT_NO_DOWN_MESSAGE}\nfsck_hfs exited with status 8; the disk may still need repair.",
        )
        self.assertEqual(recorder.fields["returncode"], 8)

    def test_device_that_never_comes_back_keeps_the_failed_repair(self) -> None:
        outcome, _recorder, _run_ssh, _device = self.run_fsck(
            "tcapsule-fsck: fsck_hfs exit status 8\n", device=FakeAcpDevice(kernel_after=10_000))

        self.assertIsInstance(outcome, RebootFlowError)
        self.assertEqual(outcome.code, "reboot_not_finished")
        self.assertEqual(
            str(outcome),
            # Nothing showed where this Mac was, so the unplug is conditional.
            f"{REBOOT_UP_TIMEOUT_MESSAGE} {unplug_if_on_network_note(None)}\n"
            "fsck_hfs exited with status 8; the disk may still need repair.",
        )



# What fsck_hfs printed repairing a damaged volume on a Time Capsule.
REPAIRED_FSCK_OUTPUT = """\
--- fsck_hfs /dev/dk2 ---
** /dev/rdk2
** Checking HFS Plus volume.
** Checking Extents Overflow file.
** Checking Catalog file.
   Incorrect size for file temp1
   (It should be 0 instead of 4096)
** Checking multi-linked files.
** Checking Catalog hierarchy.
** Checking Extended Attributes file.
** Checking volume bitmap.
** Checking volume information.
** Repairing volume.
** Rechecking volume.
** Checking HFS Plus volume.
** Checking Extents Overflow file.
** Checking Catalog file.
** Checking multi-linked files.
** Checking Catalog hierarchy.
** Checking Extended Attributes file.
** Checking volume bitmap.
** Checking volume information.
** The volume AirPort Disk was repaired successfully.
tcapsule-fsck: fsck_hfs exit status 0
"""


class FsckProgressTests(FsckHarness, unittest.TestCase):
    """fsck_hfs's steps as they arrive: progress, the log and telemetry."""

    def test_each_step_is_reported_once_with_the_recheck_pass_marked(self) -> None:
        _outcome, recorder, _run_ssh, _device = self.run_fsck(REPAIRED_FSCK_OUTPUT)

        checks = ["start", "extents", "catalog", "multilinked", "hierarchy", "attributes", "bitmap", "volume_info"]
        expected = (
            [{"phase": phase, "recheck": False} for phase in checks]
            + [{"phase": "repairing", "recheck": False}, {"phase": "rechecking", "recheck": False}]
            + [{"phase": phase, "recheck": True} for phase in checks]
        )
        self.assertEqual(recorder.progress, [("run_fsck", fields) for fields in expected])

    def test_a_clean_check_reports_no_repair_steps(self) -> None:
        clean = "--- fsck_hfs /dev/dk2 ---\n** Checking Journaled HFS Plus volume.\n** Checking Catalog file.\n" \
            "** The volume Data appears to be OK.\ntcapsule-fsck: fsck_hfs exit status 0\n"
        _outcome, recorder, _run_ssh, _device = self.run_fsck(clean)
        self.assertEqual([fields["phase"] for _stage, fields in recorder.progress], ["start", "catalog"])
        self.assertFalse(any(fields["recheck"] for _stage, fields in recorder.progress))

    def test_only_step_lines_start_a_phase(self) -> None:
        self.assertEqual(fsck_phase("** Checking catalog file."), "catalog")
        self.assertEqual(fsck_phase("** Checking multi-linked directories."), "multilinked")
        self.assertEqual(fsck_phase("** Checking HFSX volume."), "start")
        for line in ("** /dev/rdk2", "** The volume Data appears to be OK.", "Checking Catalog file.",
                     "   Incorrect size for file Checking Catalog file.", "** Checking Catalog file. extra"):
            with self.subTest(line=line):
                self.assertIsNone(fsck_phase(line))

    def test_telemetry_times_each_step_and_keeps_the_passes_apart(self) -> None:
        _outcome, recorder, _run_ssh, _device = self.run_fsck(REPAIRED_FSCK_OUTPUT, seconds_per_line=2.0)

        [(kind, run)] = [entry for entry in recorder.measurements if entry[0] == "fsck_run"]
        self.assertEqual(kind, "fsck_run")
        self.assertTrue(run["started"])
        self.assertFalse(run["session_dropped"])
        self.assertEqual(run["last_phase"], "recheck_volume_info")
        seconds = run["phase_seconds"]
        # The catalog step lasted until the next step line: its two detail lines and itself.
        self.assertEqual(seconds["catalog"], 6.0)
        self.assertEqual(seconds["recheck_catalog"], 2.0)
        self.assertEqual(seconds["repairing"], 2.0)
        # The last step ends when the session does, with the status line.
        self.assertEqual(seconds["recheck_volume_info"], 4.0)
        self.assertEqual(run["detail_lines"], 2)

    def test_a_session_lost_after_fsck_started_reports_the_repair_still_running(self) -> None:
        partial = REPAIRED_FSCK_OUTPUT.split("** Checking Catalog hierarchy.")[0]
        outcome, recorder, _run_ssh, device = self.run_fsck(
            partial, transport_error=SshNetworkError("Connection to the device was lost."))

        # fsck_hfs ignores the hangup and keeps repairing: not a connection
        # failure, and nothing restarts the device under it.
        self.assertIsNone(outcome.status)
        self.assertEqual((outcome.failure, outcome.failure_code), (FSCK_SESSION_DROPPED_MESSAGE, "fsck_session_dropped"))
        self.assertFalse(outcome.reboot_requested)
        self.assertEqual(recorder.debug["fsck_transport_error"], "Connection to the device was lost.")
        self.assertIsNone(recorder.fields["returncode"])
        [(_kind, run)] = recorder.measurements
        self.assertEqual(run["last_phase"], "multilinked")
        self.assertTrue(run["session_dropped"])
        # The lines that arrived before the drop are in the log.
        self.assertIn("** Checking multi-linked files.", recorder.messages)
        self.assertNotIn("request", device.calls)

    def test_a_session_that_ends_without_the_status_line_counts_as_dropped(self) -> None:
        partial = REPAIRED_FSCK_OUTPUT.split("** Repairing volume.")[0]
        outcome, recorder, _run_ssh, device = self.run_fsck(partial, returncode=255)

        self.assertIsNone(outcome.status)
        self.assertEqual((outcome.failure, outcome.failure_code), (FSCK_SESSION_DROPPED_MESSAGE, "fsck_session_dropped"))
        self.assertEqual(recorder.fields["returncode"], 255)
        [(_kind, run)] = recorder.measurements
        self.assertTrue(run["session_dropped"])
        self.assertEqual(run["last_phase"], "volume_info")
        self.assertNotIn("request", device.calls)

    def test_a_session_lost_before_fsck_started_is_a_connection_failure(self) -> None:
        outcome, recorder, _run_ssh, device = self.run_fsck(
            "process smbd stopped\n", transport_error=SshNetworkError("Connection to the device was lost."))

        self.assertIsInstance(outcome, SshNetworkError)
        [(_kind, run)] = recorder.measurements
        self.assertEqual((run["started"], run["session_dropped"]), (False, False))
        self.assertNotIn("request", device.calls)

    def test_an_earlier_repair_still_running_is_reported_and_nothing_restarts(self) -> None:
        outcome, recorder, _run_ssh, device = self.run_fsck(f"{FSCK_ALREADY_RUNNING_LINE}\n", returncode=1)

        self.assertIsNone(outcome.status)
        self.assertEqual((outcome.failure, outcome.failure_code), (FSCK_ALREADY_RUNNING_MESSAGE, "fsck_already_running"))
        self.assertEqual(recorder.measurements[0][1]["session_dropped"], False)
        self.assertEqual(device.calls, ["run_ssh"])

    def test_fsck_that_never_started_is_not_a_dropped_session(self) -> None:
        _outcome, recorder, _run_ssh, _device = self.run_fsck("process smbd did not stop\n", returncode=1)
        [(_kind, run)] = recorder.measurements
        self.assertEqual(
            run,
            {"started": False, "last_phase": None, "phase_seconds": {}, "session_dropped": False, "detail_lines": 0},
        )
        self.assertEqual(recorder.progress, [])
        # What the script printed before fsck_hfs is logged in full.
        self.assertEqual(recorder.messages[0], "process smbd did not stop")

    def test_a_badly_damaged_volume_logs_its_first_lines_and_every_step(self) -> None:
        damaged = "".join(f"   Incorrect size for file temp{index}\n" for index in range(FSCK_DETAIL_LINE_LIMIT + 50))
        output = REPAIRED_FSCK_OUTPUT.replace(
            "   Incorrect size for file temp1\n   (It should be 0 instead of 4096)\n", damaged)
        outcome, recorder, _run_ssh, _device = self.run_fsck(output)

        self.assertEqual(outcome.status, 0)
        detail = [line for line in recorder.messages if line.startswith("   Incorrect size")]
        self.assertEqual(len(detail), FSCK_DETAIL_LINE_LIMIT)
        self.assertEqual(detail[-1], f"   Incorrect size for file temp{FSCK_DETAIL_LINE_LIMIT - 1}")
        for line in ("** Checking volume bitmap.", "** Rechecking volume.",
                     "** The volume AirPort Disk was repaired successfully.",
                     "tcapsule-fsck: fsck_hfs exit status 0"):
            self.assertIn(line, recorder.messages)
        self.assertIn("50 more fsck_hfs lines were not logged.", recorder.messages)
        self.assertEqual(recorder.measurements[0][1]["detail_lines"], FSCK_DETAIL_LINE_LIMIT + 50)

    def test_the_app_can_show_every_step_the_helper_reports_in_every_language(self) -> None:
        phases = {phase for _pattern, phase in FSCK_PHASES}
        for language in LANGUAGES:
            strings = catalog(language)
            with self.subTest(language=language):
                for phase in phases:
                    self.assertTrue(strings.get(f"timeline.fsck.phase.{phase}"), phase)
                self.assertEqual(placeholder_types(strings["timeline.fsck.recheck"]), ("str",))
                self.assertEqual(placeholder_types(strings["timeline.fsck.elapsed"]), ("str",))

    def test_the_remote_script_ignores_the_terminal_hangup_before_anything_else(self) -> None:
        script = build_remote_fsck_script("/dev/dk2", "/Volumes/dk2")
        self.assertEqual(script.splitlines()[0], "trap '' HUP")

class RunFsckOnNetbsd4Tests(FsckHarness, unittest.TestCase):
    """fsck's reboot stops file sharing on NetBSD4 without the autostart patch;
    run_fsck starts it again, as Apple's own reboot brings sharing back.

    `netbsd4_autostart` is what installed_netbsd4_autostart read before the
    repair; after the reboot nothing is asked, only started and waited for.
    """

    def netbsd4(self, stdout: str = "tcapsule-fsck: fsck_hfs exit status 0\n", *, autostart: bool = False,
                runtime=None, **kwargs):
        runtime = runtime or FakeInstalledRuntime()
        outcome, recorder, _run_ssh, device = self.run_fsck(
            stdout, runtime=runtime, netbsd4_autostart=autostart, **kwargs)
        return outcome, recorder, device, runtime

    def test_repair_then_reboot_then_starts_file_sharing_again(self) -> None:
        outcome, recorder, device, runtime = self.netbsd4()

        self.assertIsNone(outcome.failure)
        self.assertIsNone(outcome.runtime_restart_error)
        self.assertTrue(device.served_new_boot)
        self.assertEqual(runtime.calls, ["run /mnt/Flash/rc.local", "verify 200s"])
        self.assertEqual(recorder.stages[-3:], [
            "wait_for_reboot_up", "post_reboot_activation", "verify_runtime_activation",
        ])
        self.assertTrue(recorder.fields["runtime_restarted"])
        self.assertEqual(recorder.debug["activation_decision"], "firmware_autostart_missing")
        self.assertIn("File sharing is running again after the reboot.", recorder.messages)

    def test_file_sharing_is_started_where_the_device_came_back(self) -> None:
        device = FakeAcpDevice(new_address="10.0.0.9")
        outcome, recorder, _device, runtime = self.netbsd4(device=device)

        self.assertIsNone(outcome.runtime_restart_error)
        self.assertEqual(runtime.hosts, ["root@10.0.0.9", "root@10.0.0.9"])
        self.assertEqual(recorder.fields["current_host"], "root@10.0.0.9")

    def test_firmware_autostart_only_waits_for_the_runtime(self) -> None:
        outcome, recorder, _device, runtime = self.netbsd4(autostart=True)

        self.assertIsNone(outcome.failure)
        self.assertEqual(runtime.calls, ["verify 200s"])
        self.assertEqual(recorder.debug["activation_decision"], "firmware_autostart_enabled")

    def test_runtime_that_does_not_start_fails_the_repair_after_saying_it_completed(self) -> None:
        outcome, recorder, _device, _runtime = self.netbsd4(runtime=FakeInstalledRuntime(becomes_ready=False))

        self.assertEqual(outcome.status, 0)
        error = f"{RUNTIME_RESTART_FAILURE_MESSAGE} {FakeInstalledRuntime.NOT_READY_DETAIL}"
        self.assertEqual(outcome.runtime_restart_error, error)
        # Activate is the way out: no code of its own.
        self.assertIsNone(outcome.runtime_restart_code)
        self.assertEqual(outcome.failure, f"Disk repair completed. {error}")
        self.assertFalse(recorder.fields["runtime_restarted"])

    def test_a_service_that_will_not_stop_for_the_start_keeps_its_code(self) -> None:
        # The start after the restart stops what the boot started: a process
        # still there is asleep in the kernel, which Activate alone would not
        # clear, so its code goes with the outcome.
        outcome, recorder, _device, runtime = self.netbsd4(runtime=FakeInstalledRuntime(stuck_stop=True))

        self.assertEqual(outcome.status, 0)
        self.assertEqual(outcome.runtime_restart_code, ErrorCode.MANAGER_STOP_TIMEOUT)
        self.assertIn("A service on the device is stuck", outcome.runtime_restart_error)
        self.assertFalse(recorder.fields["runtime_restarted"])
        self.assertNotIn("verify 200s", runtime.calls)

    def test_runtime_that_reports_a_payload_verdict_keeps_its_code(self) -> None:
        # The disk was erased, or a binary fails its checksum: only a
        # reinstall fixes it, so the outcome says so instead of "did not
        # restart". A damaged rsync leaves file sharing running, which the
        # outcome says too, and is no failed restart.
        for problem in DISK_PAYLOAD_PROBLEMS:
            with self.subTest(problem.token):
                outcome, recorder, _device, _runtime = self.netbsd4(runtime=FakeInstalledRuntime(payload_problem=problem))

                self.assertEqual(outcome.status, 0)
                self.assertEqual(outcome.runtime_restart_code, problem.code)
                self.assertIn(problem.error, outcome.failure)
                self.assertTrue(outcome.failure.startswith("Disk repair completed. "))
                self.assertEqual(recorder.fields["runtime_restarted"], not problem.samba_off)
                if not problem.samba_off:
                    self.assertNotIn("did not restart", outcome.failure)
                    self.assertNotIn("Activate", outcome.failure)

    def test_runtime_kept_off_by_a_failing_disk_keeps_its_code(self) -> None:
        # The repair finished; the disk's own errors say why file sharing did
        # not come back, rather than "run Activate".
        from timecapsulesmb.device.disk_errors import DiskFailingError

        errors = ("NetBSD IAL (ERROR)  [0 0] device error occured",)
        outcome, recorder, _device, _runtime = self.netbsd4(runtime=FakeInstalledRuntime(disk_errors=errors))

        self.assertEqual(outcome.status, 0)
        self.assertEqual(outcome.runtime_restart_code, "disk_failing")
        self.assertEqual(outcome.failure, f"Disk repair completed. {DiskFailingError(errors)}")
        self.assertTrue(outcome.failure.endswith(f"\n{errors[-1]}"))
        self.assertFalse(recorder.fields["runtime_restarted"])

    def test_runtime_kept_off_by_a_stuck_disk_keeps_its_code(self) -> None:
        # The repair finished, but a process stuck on the disk keeps the manager
        # from staging anything: that is why file sharing did not come back.
        from timecapsulesmb.device.held_up import DISK_NOT_RESPONDING_MESSAGE

        stalled = "  421 379 39 D 127 biolock 0:00.00 mount_hfs"
        outcome, recorder, _device, _runtime = self.netbsd4(runtime=FakeInstalledRuntime(disk_stall_listing=stalled))

        self.assertEqual(outcome.status, 0)
        self.assertEqual(outcome.runtime_restart_code, "disk_not_responding")
        self.assertTrue(outcome.failure.startswith(f"Disk repair completed. {DISK_NOT_RESPONDING_MESSAGE}"))
        self.assertTrue(outcome.failure.endswith("mount_hfs (pid 421) waiting on biolock for 127+ s."))
        self.assertNotIn("Activate", outcome.failure)
        self.assertFalse(recorder.fields["runtime_restarted"])

    def test_runtime_kept_off_by_an_acpd_that_quit_keeps_its_code(self) -> None:
        # A restart, not "run Activate" at once, is what brings ACPd back.
        outcome, recorder, _device, _runtime = self.netbsd4(runtime=FakeInstalledRuntime(acpd_quit=True))

        self.assertEqual(outcome.status, 0)
        self.assertEqual(outcome.runtime_restart_code, "acpd_quit")
        self.assertTrue(outcome.failure.startswith("Disk repair completed. File sharing did not restart"))
        self.assertIn("has quit", outcome.failure)
        self.assertFalse(recorder.fields["runtime_restarted"])

    def test_runtime_that_serves_without_rsync_restarted_file_sharing(self) -> None:
        outcome, recorder, _device, _runtime = self.netbsd4(runtime=FakeInstalledRuntime(rsync_not_running=True))

        self.assertEqual(outcome.runtime_restart_code, "rsync_not_running")
        self.assertTrue(recorder.fields["runtime_restarted"])
        self.assertNotIn("did not restart", outcome.failure)

    def test_runtime_that_does_not_start_has_no_code_of_its_own(self) -> None:
        outcome, _recorder, _device, _runtime = self.netbsd4(runtime=FakeInstalledRuntime(becomes_ready=False))

        self.assertIsNone(outcome.runtime_restart_code)

    def test_lost_ssh_after_the_reboot_is_reported_not_skipped(self) -> None:
        # The device was known to need starting before the reboot, so an SSH
        # failure afterwards cannot leave file sharing silently off.
        runtime = FakeInstalledRuntime()
        with mock.patch.object(runtime, "_run_actions", side_effect=SshNetworkError("Connection timed out")):
            outcome, _recorder, _device, _runtime = self.netbsd4(runtime=runtime)

        self.assertEqual(
            outcome.failure, f"Disk repair completed. {RUNTIME_RESTART_FAILURE_MESSAGE} Connection timed out")

    def test_failed_repair_still_starts_file_sharing_and_keeps_its_own_error(self) -> None:
        outcome, _recorder, _device, runtime = self.netbsd4("tcapsule-fsck: fsck_hfs exit status 8\n")

        self.assertEqual(outcome.failure, "fsck_hfs exited with status 8; the disk may still need repair.")
        self.assertIsNone(outcome.runtime_restart_error)
        self.assertIn("run /mnt/Flash/rc.local", runtime.calls)

    def test_failed_repair_and_failed_start_report_the_repair_first(self) -> None:
        outcome, _recorder, _device, _runtime = self.netbsd4(
            "tcapsule-fsck: fsck_hfs exit status 8\n", runtime=FakeInstalledRuntime(becomes_ready=False))

        self.assertEqual(
            outcome.failure,
            "fsck_hfs exited with status 8; the disk may still need repair.\n"
            f"{RUNTIME_RESTART_FAILURE_MESSAGE} {FakeInstalledRuntime.NOT_READY_DETAIL}",
        )

    def test_failed_repair_is_reported_at_the_repair_step_after_a_good_restart(self) -> None:
        # Not at "Verify SMB Startup", which worked.
        _outcome, recorder, _device, _runtime = self.netbsd4("tcapsule-fsck: fsck_hfs exit status 8\n")

        self.assertEqual(recorder.stages[-3:], ["post_reboot_activation", "verify_runtime_activation", "run_fsck"])

    def test_failed_repair_and_failed_start_stay_at_the_start_step(self) -> None:
        # The app offers Activate for this step; the error text leads with the repair.
        _outcome, recorder, _device, _runtime = self.netbsd4(
            "tcapsule-fsck: fsck_hfs exit status 8\n", runtime=FakeInstalledRuntime(becomes_ready=False))

        self.assertEqual(recorder.stages[-1], "verify_runtime_activation")

    def test_clean_repair_ends_at_the_start(self) -> None:
        _outcome, recorder, _device, _runtime = self.netbsd4()

        self.assertEqual(recorder.stages.count("run_fsck"), 1)

    def test_no_wait_on_stock_netbsd4_says_file_sharing_will_stay_off(self) -> None:
        outcome, recorder, device, runtime = self.netbsd4(wait=False)

        self.assertIn(MANUAL_START_AFTER_REBOOT_MESSAGE, recorder.messages)
        self.assertEqual(device.calls, ["run_ssh", "request"])
        self.assertEqual(runtime.calls, [])
        self.assertIsNone(outcome.runtime_restart_error)

    def test_no_wait_says_nothing_where_file_sharing_starts_by_itself(self) -> None:
        for autostart in (True, None):
            with self.subTest(autostart=autostart):
                _outcome, recorder, _run_ssh, _device = self.run_fsck(
                    "tcapsule-fsck: fsck_hfs exit status 0\n", wait=False, netbsd4_autostart=autostart)

                self.assertNotIn(MANUAL_START_AFTER_REBOOT_MESSAGE, recorder.messages)

    def test_no_reboot_and_failed_reboots_never_start_the_runtime(self) -> None:
        cases = {
            "no reboot": dict(reboot=False),
            "never restarts": dict(device=FakeAcpDevice(reboots=False)),
            "never returns": dict(device=FakeAcpDevice(kernel_after=10_000)),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                outcome, recorder, _device, runtime = self.netbsd4(**kwargs)

                self.assertEqual(runtime.calls, [])
                self.assertNotIn("post_reboot_activation", recorder.stages)
                if not isinstance(outcome, RebootFlowError):
                    self.assertIsNone(outcome.runtime_restart_error)

    def test_fsck_that_never_ran_never_touches_the_runtime(self) -> None:
        outcome, _recorder, _device, runtime = self.netbsd4("stopping file sharing failed\n", returncode=1)

        self.assertEqual(runtime.calls, [])
        self.assertFalse(outcome.reboot_requested)


class InstalledNetbsd4AutostartTests(unittest.TestCase):
    """What fsck learns before its reboot: does file sharing need starting after it?"""

    def plan(self, *, payload_family: str | None = "netbsd4le_samba4", autostart: bool = False,
             runtime: FakeInstalledRuntime | None = None):
        recorder = RecordingCallbacks()
        runtime = runtime or FakeInstalledRuntime()
        compatibility = None if payload_family is None else SimpleNamespace(payload_family=payload_family)
        state = SimpleNamespace(
            compatibility=compatibility,
            probe_result=SimpleNamespace(rc_local_autostart=autostart),
        )
        with runtime.patched():
            answer = installed_netbsd4_autostart(CONNECTION, state, recorder.callbacks)
        return answer, recorder, runtime

    def test_netbsd6_needs_nothing_and_is_not_asked_about_an_install(self) -> None:
        answer, recorder, runtime = self.plan(payload_family="netbsd6_samba4")

        self.assertIsNone(answer)
        self.assertEqual(runtime.calls, [])
        self.assertEqual(recorder.fields, {"runtime_start_after_reboot": "not_netbsd4"})

    def test_stock_netbsd4_with_an_install_needs_starting(self) -> None:
        for family in ("netbsd4le_samba4", "netbsd4be_samba4"):
            with self.subTest(family=family):
                answer, recorder, runtime = self.plan(payload_family=family)

                self.assertIs(answer, False)
                self.assertEqual(runtime.calls, ["read config", "read version"])
                self.assertEqual(recorder.fields["runtime_start_after_reboot"], "rc_local")

    def test_netbsd4_install_of_the_oldest_startable_release_is_started(self) -> None:
        answer, recorder, _runtime = self.plan(runtime=FakeInstalledRuntime(
            release_tag=OLDEST_ACTIVATABLE_RELEASE_TAG, version_code=OLDEST_ACTIVATABLE_VERSION_CODE))

        self.assertIs(answer, False)
        self.assertEqual(recorder.fields["runtime_start_after_reboot"], "rc_local")
        self.assertEqual(recorder.messages, [])

    def test_netbsd4_with_the_boot_hook_starts_by_itself(self) -> None:
        answer, recorder, _runtime = self.plan(autostart=True)

        self.assertIs(answer, True)
        self.assertEqual(recorder.fields["runtime_start_after_reboot"], "firmware_autostart")

    def test_netbsd4_without_an_install_needs_nothing_and_says_nothing(self) -> None:
        # fsck before the first deploy is normal; no install advice.
        answer, recorder, runtime = self.plan(runtime=FakeInstalledRuntime(installed=False))

        self.assertIsNone(answer)
        self.assertEqual(runtime.calls, ["read config"])
        self.assertEqual(recorder.messages, [])
        self.assertEqual(recorder.fields["runtime_start_after_reboot"], "runtime_not_installed")

    def test_netbsd4_install_this_version_cannot_start_is_left_off_with_the_reason(self) -> None:
        newer_major = (release_major(CLI_VERSION_CODE) + 1) * 10000
        cases = (
            ("v2.2.9", 20209, "runtime_outdated", "Installed v2.2.9; oldest startable release"),
            # No /sbin/diskd guard, which the readiness check requires: the
            # restart would time out, so it is not tried.
            ("v3.2.0", 30200, "runtime_outdated", f"Installed v3.2.0; oldest startable release {OLDEST_ACTIVATABLE_RELEASE_TAG}"),
            ("v9.0.0", newer_major, "client_outdated", "Installed v9.0.0; this version"),
        )
        for tag, code, reason, message in cases:
            with self.subTest(tag=tag):
                answer, recorder, _runtime = self.plan(runtime=FakeInstalledRuntime(release_tag=tag, version_code=code))

                self.assertIsNone(answer)
                self.assertEqual(recorder.fields["runtime_start_after_reboot"], reason)
                self.assertTrue(any(message in line for line in recorder.messages), recorder.messages)


class UninstallTests(unittest.TestCase):
    def prepare(self, *, dry_run: bool = False, reboot: bool = True, wait: bool = True, volume_roots=("/Volumes/dk2",),
                guard: BaseException | None = None, unmounted=(), internal_out=None):
        recorder = RecordingCallbacks()
        volumes = [SimpleNamespace(volume_root=root, name="") for root in volume_roots]
        calls = mock.Mock()
        calls.mount.return_value = MountedVolumes(tuple(volumes), unmounted, internal_out)
        calls.guard.side_effect = guard
        self.calls = calls
        with mock.patch("timecapsulesmb.services.storage.mount_mast_volumes_with_diagnostics", calls.mount) as mount, \
                mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes", calls.guard):
            plan = prepare_uninstall(
                CONNECTION, dry_run=dry_run, reboot=reboot, wait=wait, mount_wait=13, callbacks=recorder.callbacks,
            )
        return plan, recorder, mount

    def test_uninstall_that_restarts_checks_for_in_memory_volumes_before_mounting_anything(self) -> None:
        _plan, recorder, _mount = self.prepare()
        self.assertEqual([name for name, *_ in self.calls.mock_calls], ["guard", "mount"])
        self.assertEqual(recorder.stages, ["check_in_memory_volumes", "build_uninstall_plan"])
        refused = DeviceError("in memory", code=ErrorCode.USB_DISK_VOLUMES_IN_MEMORY)
        with self.assertRaises(DeviceError) as raised:
            self.prepare(guard=refused)
        self.assertIs(raised.exception, refused)
        self.calls.mount.assert_not_called()

    def test_uninstall_without_a_restart_or_as_a_dry_run_does_not_check(self) -> None:
        for changes in ({"reboot": False}, {"dry_run": True}):
            with self.subTest(**changes):
                self.prepare(**changes)
                self.calls.guard.assert_not_called()

    def test_prepare_mounts_the_volumes_and_plans_their_payload_dirs(self) -> None:
        plan, recorder, mount = self.prepare(volume_roots=("/Volumes/dk2", "/Volumes/dk3"))

        mount.assert_called_once()
        self.assertEqual(mount.call_args.kwargs["wait_seconds"], 13)
        self.assertEqual(plan.volume_roots, ["/Volumes/dk2", "/Volumes/dk3"])
        self.assertEqual(plan.payload_dirs, ["/Volumes/dk2/.samba4", "/Volumes/dk3/.samba4"])
        self.assertEqual(recorder.fields["payload_dirs"], plan.payload_dirs)
        self.assertEqual(recorder.stages, ["check_in_memory_volumes", "build_uninstall_plan"])
        self.assertTrue(plan.reboot_required)
        self.assertTrue(plan.wait_after_reboot)

    def test_prepare_dry_run_uses_placeholders_without_touching_the_disk(self) -> None:
        plan, _recorder, mount = self.prepare(dry_run=True)

        mount.assert_not_called()
        self.assertEqual(plan.volume_roots, [UNINSTALL_DRY_RUN_VOLUME_ROOT_PLACEHOLDER])

    def test_disks_the_uninstall_could_not_reach_are_named_and_it_goes_on(self) -> None:
        missing, blank = DiskState("not_listed"), DiskState("blank")
        dk2, dk5, dk6 = (SimpleNamespace(volume_root=f"/Volumes/{part}", name=name, builtin=part == "dk2")
                         for part, name in (("dk2", "Data"), ("dk5", ""), ("dk6", "Media")))
        cases = (
            ("internal disk not detected", missing, (), ["uninstall_internal_disk_missing"], ()),
            ("a volume did not mount", None, (dk5,), ["uninstall_disks_not_mounted"], ("/Volumes/dk5",)),
            # The volume's line names the disk already.
            ("the internal volume did not mount", DiskState("not_mounted"), (dk2,), ["uninstall_disks_not_mounted"], ("Data",)),
            ("an internal and a USB volume did not mount", DiskState("not_mounted"), (dk2, dk5),
             ["uninstall_disks_not_mounted"], ("Data, /Volumes/dk5",)),
            ("both", missing, (dk5, dk6), ["uninstall_internal_disk_missing", "uninstall_disks_not_mounted"],
             ("/Volumes/dk5, Media",)),
            # Listed only after the volumes were mounted: nothing else names it.
            ("the internal volume came too late", DiskState("not_mounted"), (), ["uninstall_internal_disk_missing"], ()),
            # Failing besides, or with a volume a restart would destroy, it
            # may hold them all the same.
            ("a failing internal disk", replace(missing, failing="smart"), (), ["uninstall_internal_disk_missing"], ()),
            ("a disk busy with a check", replace(missing, hold="busy"), (), ["uninstall_internal_disk_missing"], ()),
            # A disk without a volume holds no files of ours.
            ("a blank internal disk", blank, (), [], ()),
            ("a failed Seagate", DiskState("seagate_failed"), (), [], ()),
            ("everything mounted", None, (), [], ()),
        )
        for name, internal_out, unmounted, keys, args in cases:
            with self.subTest(name):
                plan, recorder, _mount = self.prepare(unmounted=unmounted, internal_out=internal_out)
                self.assertEqual([line.key for line in plan.unreached], keys)
                self.assertEqual([str(line) for line in recorder.messages], [line.text for line in plan.unreached])
                if args:
                    self.assertEqual(plan.unreached[-1].args, args)
                # What did mount is still uninstalled.
                self.assertEqual(plan.payload_dirs, ["/Volumes/dk2/.samba4"])

    def test_disk_repair_never_picks_a_lone_usb_volume_for_an_internal_disk_that_is_out(self) -> None:
        usb = FsckTarget("/dev/dk5", "/Volumes/dk5", "Backups", False)
        other = FsckTarget("/dev/dk6", "/Volumes/dk6", "Media", False)
        out = DiskState("not_listed")
        # What may help fits why it is out: unplugging does nothing for a blank
        # or a failed disk.
        for reason, advice in (("not_listed", "Unplugging the device for 10 seconds"),
                               ("blank", "`tcapsule wipe-internal-disk` formats it"),
                               ("seagate_failed", "needs to be replaced")):
            with self.subTest(reason), self.assertRaises(RuntimeError) as refused:
                select_fsck_target((usb,), None, DiskState(reason))
            self.assertIn(advice, str(refused.exception))
            self.assertEqual("Unplugging" in str(refused.exception), reason == "not_listed")
            self.assertIn("tcapsule fsck --volume dk5", str(refused.exception))
        # Naming it is the user's choice, and a device whose internal disk is
        # fine, or that has none, has nothing else to repair.
        self.assertIs(select_fsck_target((usb,), "dk5", out), usb)
        self.assertIs(select_fsck_target((usb,), None, None), usb)
        with self.assertRaisesRegex(RuntimeError, "--volume"):
            select_fsck_target((usb, other), None, out)

    def test_disk_repair_with_no_volume_says_why_the_internal_disk_has_none(self) -> None:
        for internal_out, client, message in (
            (None, "cli", "no HFS volumes found"),
            (DiskState("not_mounted"), "cli", "no HFS volumes found. TimeCapsuleSMB cannot use the device's "
             "internal disk right now. Unplugging the device for 10 seconds and plugging it back in may bring the disk back."),
            # The way out by its name in each client.
            (DiskState("blank"), "cli", "`tcapsule wipe-internal-disk` formats it."),
            (DiskState("blank"), "app", "“Wipe Internal Disk” formats it."),
        ):
            for selector in (None, "dk2"):
                with self.subTest(internal_out, client=client, selector=selector), self.assertRaises(RuntimeError) as failed:
                    select_fsck_target((), selector, internal_out, client=client)
                self.assertTrue(str(failed.exception).startswith("no HFS volumes found"))
                self.assertTrue(str(failed.exception).endswith(message), str(failed.exception))

    def test_an_unread_disk_list_warns_and_the_mounted_volumes_are_uninstalled(self) -> None:
        unread = DeviceError("no list", code=ErrorCode.DISKS_UNREADABLE)
        table = "/dev/md0a on / type ffs (local)\n/dev/dk2 on /Volumes/dk2 type hfs (local)\n"
        for mounts, payload_dirs in ((table, ["/Volumes/dk2/.samba4"]), ("", [])):
            recorder = RecordingCallbacks()
            with self.subTest(payload_dirs=payload_dirs), \
                    mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", side_effect=unread), \
                    mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes"), \
                    mock.patch("timecapsulesmb.device.storage.run_ssh",
                               return_value=subprocess.CompletedProcess([], 0, mounts, "")) as run:
                plan = prepare_uninstall(
                    CONNECTION, dry_run=False, reboot=True, wait=True, mount_wait=13, callbacks=recorder.callbacks)
                # Only the mount table: nothing asks ACPd to claim a volume.
                self.assertEqual([call.args[1] for call in run.call_args_list], ["/sbin/mount"])
                self.assertEqual(plan.payload_dirs, payload_dirs)
                self.assertIn("/mnt/Flash/rc.local", plan.verify_absent_targets)
                self.assertEqual(plan.unreached, (UNINSTALL_DISKS_UNREAD,))
                self.assertEqual([str(line) for line in recorder.messages], [UNINSTALL_DISKS_UNREAD.text])
                self.assertIs(recorder.fields["uninstall_disks_unread"], True)

    def test_a_session_lost_reading_the_mounted_volumes_costs_one_more_read(self) -> None:
        # Taken for a device with nothing mounted, it left the files on the
        # disks without a word.
        unread = DeviceError("no list", code=ErrorCode.DISKS_UNREADABLE)
        lost = SshConnectionLostError("closed")
        table = subprocess.CompletedProcess([], 0, "/dev/dk2 on /Volumes/dk2 type hfs (local)\n", "")
        for name, answers in (("once", [lost, table]), ("twice", [lost, lost])):
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", side_effect=unread), \
                    mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes"), \
                    mock.patch("timecapsulesmb.device.storage.run_ssh", side_effect=answers):
                def prepare():
                    return prepare_uninstall(CONNECTION, dry_run=False, reboot=True, wait=True, mount_wait=13,
                                             callbacks=RecordingCallbacks().callbacks)
                if name == "once":
                    self.assertEqual(prepare().payload_dirs, ["/Volumes/dk2/.samba4"])
                else:
                    # Without a plan nothing is removed, so it can run again.
                    with self.assertRaises(SshConnectionLostError):
                        prepare()

    def test_a_silent_acpd_or_a_stuck_disk_still_refuses_the_uninstall(self) -> None:
        for code in (ErrorCode.ACPD_BROKEN, ErrorCode.DISK_NOT_RESPONDING):
            refused = DeviceError("refused", code=code)
            with self.subTest(code=code), \
                    mock.patch("timecapsulesmb.services.storage.read_mast_list_conn", side_effect=refused), \
                    mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes"), \
                    self.assertRaises(DeviceError) as raised:
                prepare_uninstall(CONNECTION, dry_run=False, reboot=True, wait=True, mount_wait=13,
                                  callbacks=RecordingCallbacks().callbacks)
            self.assertIs(raised.exception, refused)

    def test_prepare_without_volumes_still_plans_the_flash_cleanup(self) -> None:
        plan, _recorder, _mount = self.prepare(volume_roots=())

        self.assertEqual(plan.payload_dirs, [])
        self.assertIn("/mnt/Flash/rc.local", plan.verify_absent_targets)
        # A list with no volumes was read: nothing to warn of.
        self.assertEqual(plan.unreached, ())

    def test_prepare_never_waits_without_a_reboot(self) -> None:
        plan, _recorder, _mount = self.prepare(reboot=False, wait=True)

        self.assertFalse(plan.reboot_required)
        self.assertFalse(plan.wait_after_reboot)

    def reboot(self, plan, *, verification=None, reboot_error=None, moved_to=None):
        recorder = RecordingCallbacks()
        with mock.patch("timecapsulesmb.services.maintenance.reboot_device", side_effect=reboot_error, return_value=moved_to) as reboot:
            with mock.patch("timecapsulesmb.services.maintenance.verify_post_uninstall", return_value=verification) as verify:
                try:
                    result = reboot_after_uninstall(CONNECTION, plan, callbacks=recorder.callbacks)
                except (RebootFlowError, DeviceError) as exc:
                    result = exc
        return result, recorder, reboot, verify

    def _uninstall_in_order(self, plan, *, sync_error: BaseException | None = None):
        """Every remote command of the removal, then the reboot request, in order."""
        events: list[tuple] = []

        def run_ssh(_connection, command, **_kwargs):
            events.append(("ssh", command))
            if command == FLUSH_REMOTE_FILESYSTEMS_COMMAND and sync_error is not None:
                raise sync_error
            return subprocess.CompletedProcess([], 0, "", "")

        with mock.patch("timecapsulesmb.deploy.executor.run_ssh", side_effect=run_ssh), \
                mock.patch("timecapsulesmb.services.maintenance.reboot_device",
                           side_effect=lambda *_args, **_kwargs: events.append(("reboot",))), \
                mock.patch("timecapsulesmb.services.maintenance.verify_post_uninstall",
                           return_value=VerificationResult(ok=True, lines=())):
            remote_uninstall_payload(CONNECTION, plan, callbacks=OperationCallbacks(
                record_execution_measurement=lambda kind, **fields: events.append((kind, fields["result"])),
            ))
            reboot_after_uninstall(CONNECTION, plan, callbacks=RecordingCallbacks().callbacks)
        return events

    def test_the_removal_is_synced_before_the_reboot(self) -> None:
        for wait in (True, False):
            with self.subTest(wait=wait):
                plan, _recorder, _mount = self.prepare(wait=wait)
                events = self._uninstall_in_order(plan)
                sync = events.index(("ssh", FLUSH_REMOTE_FILESYSTEMS_COMMAND))
                removal = max(
                    index for index, event in enumerate(events)
                    if event[0] == "ssh" and "/Volumes/dk2/.samba4" in event[1]
                )
                self.assertLess(removal, sync)
                self.assertEqual(events[sync + 1:], [("uninstall_sync", "ok"), ("reboot",)])

    def test_a_process_any_stop_leaves_on_the_disk_is_a_stuck_service_and_nothing_is_removed(self) -> None:
        # The manager, an old release's helper or a migrator: one left asleep
        # on the disk for minutes needs an unplug. One still exiting keeps the
        # stop's own error, which says to retry. Nothing is removed either way.
        from timecapsulesmb.core.error_codes import ErrorCode
        from timecapsulesmb.deploy.executor import UNINSTALL_STOP_TIMEOUT_MESSAGE
        from timecapsulesmb.transport.errors import SshError

        # Each stop by its own command: the named-process stop's (every name
        # in one), the service stop's and the migrator stop's.
        stops = [(("for stop_name in",), "smbd")]
        stops += [(("did not show its command line (pid $pid); retry",), "service"), (("job $comm",), "tc-xattr-hfs-mi")]
        for markers, comm in stops:
            for stuck in (True, False):
                with self.subTest(comm=comm, stuck=stuck):
                    plan, _recorder, _mount = self.prepare()
                    recorder = RecordingCallbacks()
                    commands: list[str] = []
                    row = {} if stuck else {"stat": "S", "sl": 1, "wchan": "wait"}
                    error = SshError(f"{comm} did not stop\n{stop_stuck_line(41, comm, **row)}")

                    def run_ssh(_connection, command, **_kwargs):
                        commands.append(command)
                        if all(marker in command for marker in markers):
                            raise error

                    with mock.patch("timecapsulesmb.deploy.executor.run_ssh", side_effect=run_ssh), \
                            self.assertRaises(SshError if not stuck else DeviceError) as raised:
                        remote_uninstall_payload(CONNECTION, plan, callbacks=recorder.callbacks)
                    if stuck:
                        self.assertEqual(raised.exception.code, ErrorCode.MANAGER_STOP_TIMEOUT)
                        self.assertEqual(str(raised.exception), UNINSTALL_STOP_TIMEOUT_MESSAGE)
                    else:
                        self.assertIs(raised.exception, error)
                    self.assertEqual(list(recorder.debug), ["stop_stuck" if stuck else "stop_busy"])
                    self.assertFalse(any("/Volumes/dk2/.samba4" in command and "rm" in command for command in commands))

    def _uninstall_with_a_failing_disk(self, *, refuses="/Volumes/dk3/.samba4", left=("/Volumes/dk3/.samba4",)):
        """Uninstall from two disks, one of which refuses to delete its files,
        and the check after the restart, which finds `left`."""
        plan, _recorder, _mount = self.prepare(volume_roots=("/Volumes/dk2", "/Volumes/dk3"))
        plan = replace(plan, disk_names={"/Volumes/dk2": "Data", "/Volumes/dk3": "Backup"})
        recorder = RecordingCallbacks()
        commands: list[str] = []

        def run_ssh(_connection, command, **_kwargs):
            commands.append(command)
            stdout = f"rm: {refuses}/smbd: Input/output error\n{REMOVAL_REFUSED_LINE}\n" if command.startswith(f"rm -rf {refuses}") else ""
            return subprocess.CompletedProcess([], 0, stdout, "")

        def probe(_connection, command, **_kwargs):
            asked = re.findall(r"echo PRESENT:([^;]+);", command)
            lines = [f"{'PRESENT' if target in left else 'ABSENT'}:{target}" for target in asked]
            return subprocess.CompletedProcess([], int(any(target in left for target in asked)), "\n".join(lines), "")

        with mock.patch("timecapsulesmb.deploy.executor.run_ssh", side_effect=run_ssh):
            remote_uninstall_payload(CONNECTION, plan, callbacks=recorder.callbacks)
        with mock.patch("timecapsulesmb.services.maintenance.reboot_device", return_value=None), \
                mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=probe):
            try:
                outcome = reboot_after_uninstall(CONNECTION, plan, callbacks=RecordingCallbacks().callbacks)
            except DeviceError as exc:
                outcome = exc
        return plan, recorder, commands, outcome

    def test_a_disk_that_refuses_keeps_neither_the_boot_hook_nor_the_other_disks_files(self) -> None:
        plan, recorder, commands, outcome = self._uninstall_with_a_failing_disk()
        removals = [command for command in commands if command.startswith("rm -rf ")]
        # The boot hook first: whatever a disk does after it, nothing starts.
        self.assertIn("/mnt/Flash/rc.local", removals[0])
        self.assertNotIn("/Volumes/", removals[0])
        self.assertEqual([command.split()[2] for command in removals[1:]], ["/Volumes/dk2/.samba4", "/Volumes/dk3/.samba4"])
        self.assertEqual(commands[-1], FLUSH_REMOTE_FILESYSTEMS_COMMAND)
        self.assertEqual(plan.refused_dirs, ["/Volumes/dk3/.samba4"])
        self.assertEqual(plan.refused_disks, ("Backup",))
        self.assertEqual([str(line) for line in recorder.messages], [uninstall_files_left(("Backup",)).text])
        self.assertEqual(recorder.fields["uninstall_refused_dirs"], ["/Volumes/dk3/.samba4"])
        self.assertIn("Input/output error", recorder.debug["uninstall_refused_error"])
        self.assertIs(outcome, True)

    def test_files_left_where_no_disk_refused_still_fail_the_uninstall(self) -> None:
        for left in ("/mnt/Flash/rc.local", "/Volumes/dk2/.samba4"):
            with self.subTest(left=left):
                *_rest, outcome = self._uninstall_with_a_failing_disk(left=("/Volumes/dk3/.samba4", left))
                self.assertIsInstance(outcome, DeviceError)
                self.assertIn(UNINSTALL_FILES_REMAIN_MESSAGE, str(outcome))

    def test_a_removal_no_disk_refused_warns_of_nothing(self) -> None:
        plan, recorder, _commands, outcome = self._uninstall_with_a_failing_disk(refuses="/Volumes/dk9/.samba4", left=())
        self.assertEqual((plan.refused_dirs, plan.refused_disks, recorder.messages), ([], (), []))
        self.assertNotIn("uninstall_refused_dirs", recorder.fields)
        self.assertIs(outcome, True)

    def test_another_failure_of_the_removal_keeps_its_own_error(self) -> None:
        from timecapsulesmb.transport.errors import SshError

        plan, _recorder, _mount = self.prepare()
        with mock.patch("timecapsulesmb.deploy.executor.run_ssh", side_effect=SshError("rm: Read-only file system")), \
                self.assertRaisesRegex(SshError, "Read-only file system"):
            remote_uninstall_payload(CONNECTION, plan, callbacks=RecordingCallbacks().callbacks)

    def test_a_sync_timeout_still_reboots(self) -> None:
        plan, _recorder, _mount = self.prepare()
        events = self._uninstall_in_order(plan, sync_error=SshCommandTimeout("sync timed out"))
        self.assertEqual(events[-2:], [("uninstall_sync", "timeout"), ("reboot",)])

    def test_no_reboot_does_nothing(self) -> None:
        plan, _recorder, _mount = self.prepare(reboot=False)
        result, _recorder, reboot, verify = self.reboot(plan)

        self.assertIs(result, False)
        reboot.assert_not_called()
        verify.assert_not_called()

    def test_no_wait_requests_the_reboot_and_skips_verification(self) -> None:
        plan, _recorder, _mount = self.prepare(wait=False)
        result, _recorder, reboot, verify = self.reboot(plan)

        self.assertIs(result, False)
        reboot.assert_called_once()
        self.assertEqual(reboot.call_args.args, ("root@10.0.0.2", "pw"))
        self.assertIs(reboot.call_args.kwargs["wait"], False)
        verify.assert_not_called()

    def test_waited_reboot_verifies_the_removal(self) -> None:
        plan, _recorder, _mount = self.prepare()
        verification = VerificationResult(ok=True, lines=("PASS:/Volumes/dk2/.samba4 absent",))
        result, recorder, reboot, verify = self.reboot(plan, verification=verification)

        self.assertIs(result, True)
        self.assertIs(reboot.call_args.kwargs["wait"], True)
        self.assertEqual(reboot.call_args.kwargs["no_down_message"], UNINSTALL_REBOOT_NO_DOWN_MESSAGE)
        verify.assert_called_once_with(CONNECTION, plan)
        self.assertEqual(recorder.stages, ["verify_post_uninstall"])
        self.assertTrue(recorder.messages)

    def test_the_removal_is_verified_where_the_device_came_back(self) -> None:
        plan, _recorder, _mount = self.prepare()
        verification = VerificationResult(ok=True, lines=("PASS:/Volumes/dk2/.samba4 absent",))
        result, _recorder, _reboot, verify = self.reboot(plan, verification=verification, moved_to="root@10.0.0.9")

        self.assertIs(result, True)
        verify.assert_called_once_with(SshConnection("root@10.0.0.9", "pw", "-o foo"), plan)

    def test_files_left_after_the_reboot_fail_the_uninstall(self) -> None:
        plan, _recorder, _mount = self.prepare()
        result, _recorder, _reboot, _verify = self.reboot(
            plan, verification=VerificationResult(ok=False, lines=("FAIL:/mnt/Flash/rc.local present",)),
        )

        self.assertIsInstance(result, DeviceError)
        self.assertEqual(str(result), UNINSTALL_FILES_REMAIN_MESSAGE)

    def test_failed_reboot_skips_verification(self) -> None:
        plan, _recorder, _mount = self.prepare()
        error = RebootFlowError(UNINSTALL_REBOOT_NO_DOWN_MESSAGE, code="reboot_not_started")
        result, _recorder, _reboot, verify = self.reboot(plan, reboot_error=error)

        self.assertIs(result, error)
        verify.assert_not_called()


class ActivateRuntimeTests(unittest.TestCase):
    ACTIONS = [SimpleNamespace(name="start runtime")]

    def activate(
        self,
        *,
        ready: bool,
        samba_ready: bool = False,
        verify_error=None,
        config_present: bool = True,
        installed: tuple[str | None, int | None] = (RELEASE_TAG, CLI_VERSION_CODE),
        manager_present: bool | None = True,
    ):
        recorder = RecordingCallbacks()
        runtime = SimpleNamespace(
            ready=ready, samba_ready=ready or samba_ready, steps=(),
            detail="managed runtime is ready" if ready else
            "managed rsync process is not running" if samba_ready else "managed runtime is not ready",
            manager_present=manager_present,
        )
        version = DeployedVersionProbeResult(installed[0], installed[1], "ok")
        with mock.patch("timecapsulesmb.services.activation.flash_runtime_config_present_conn", return_value=config_present):
            with mock.patch("timecapsulesmb.services.activation.read_deployed_version_conn", return_value=version):
                with mock.patch(
                    "timecapsulesmb.services.activation.probe_managed_runtime_conn", return_value=runtime,
                ) as probe:
                    with mock.patch("timecapsulesmb.services.activation.run_remote_actions") as run_actions:
                        with mock.patch("time.sleep") as settle:
                            with mock.patch(
                                "timecapsulesmb.services.activation.verify_managed_runtime_ready", side_effect=verify_error,
                            ) as verify:
                                try:
                                    result = activate_runtime(CONNECTION, self.ACTIONS, callbacks=recorder.callbacks)
                                except DeviceError as exc:
                                    result = exc
        self.probe = probe
        return result, recorder, run_actions, settle, verify

    def test_running_runtime_is_left_alone(self) -> None:
        decision, recorder, run_actions, settle, verify = self.activate(ready=True)

        self.assertFalse(decision.run_actions)
        self.assertEqual(recorder.stages, ["probe_runtime"])
        self.assertEqual(recorder.messages, ["managed runtime is ready"])
        self.assertEqual(recorder.debug, {
            "deployed_config_present": True,
            "deployed_release_tag": RELEASE_TAG,
            "deployed_cli_version_code": CLI_VERSION_CODE,
            "activation_decision": "runtime_already_ready",
            "manual_activation_required": False,
        })
        run_actions.assert_not_called()
        settle.assert_not_called()
        verify.assert_not_called()

    def assert_refused_before_touching_the_runtime(self, result, run_actions, settle, verify, *, code: str) -> None:
        self.assertIsInstance(result, ActivationInstallError)
        self.assertEqual(result.code, code)
        self.probe.assert_not_called()
        run_actions.assert_not_called()
        settle.assert_not_called()
        verify.assert_not_called()

    def test_device_without_an_install_is_refused_before_running_rc_local(self) -> None:
        # v3.1.1 ran the missing /mnt/Flash/rc.local and failed with a raw
        # "Can't open /mnt/Flash/rc.local" from the device shell.
        result, recorder, run_actions, settle, verify = self.activate(ready=False, config_present=False)

        self.assert_refused_before_touching_the_runtime(result, run_actions, settle, verify, code="runtime_not_installed")
        self.assertIn("not installed", str(result))
        # The code's next step installs it; the message says only what is wrong.
        self.assertIn("Run `tcapsule deploy`.", cli_steps("activate", result.code))
        self.assertNotIn("tcapsule", str(result))
        self.assertEqual(recorder.debug, {"deployed_config_present": False})

    def test_install_without_version_information_is_refused_as_outdated(self) -> None:
        result, _recorder, run_actions, settle, verify = self.activate(ready=False, installed=(None, None))

        self.assert_refused_before_touching_the_runtime(result, run_actions, settle, verify, code="runtime_outdated")
        self.assertIn("has no version information", result.message)
        self.assertIn(f"Oldest startable release {OLDEST_ACTIVATABLE_RELEASE_TAG}", result.detail)

    def test_install_older_than_the_oldest_startable_release_is_refused(self) -> None:
        # These lack what this version verifies, so activation would wait the
        # full timeout and fail: v3.0.x stopped Apple's mDNSResponder, and
        # v3.1.x and v3.2.x have no boot.sh guard on /sbin/diskd.
        for tag, code in (("v2.2.9", 20215), ("v3.0.0", 30000), ("v3.1.0", 30100), ("v3.2.0", 30200),
                          ("v3.2.9", OLDEST_ACTIVATABLE_VERSION_CODE - 1)):
            with self.subTest(tag=tag):
                result, _recorder, run_actions, settle, verify = self.activate(ready=True, installed=(tag, code))

                self.assert_refused_before_touching_the_runtime(result, run_actions, settle, verify, code="runtime_outdated")
                self.assertIn(f"Installed {tag}; oldest startable release {OLDEST_ACTIVATABLE_RELEASE_TAG}", result.detail)
                self.assertIn("Run `tcapsule deploy`.", cli_steps("activate", result.code))

    def test_other_releases_of_this_major_version_are_started_and_verified(self) -> None:
        # Activation needs the same major version, not the same release: an
        # app update without a redeploy still starts the installed runtime.
        for tag, code in ((OLDEST_ACTIVATABLE_RELEASE_TAG, OLDEST_ACTIVATABLE_VERSION_CODE), ("v3.9.0", 30900)):
            with self.subTest(tag=tag):
                decision, recorder, run_actions, _settle, verify = self.activate(ready=False, installed=(tag, code))

                self.assertTrue(decision.run_actions)
                self.assertEqual(recorder.debug["deployed_release_tag"], tag)
                run_actions.assert_called_once_with(CONNECTION, self.ACTIONS)
                verify.assert_called_once()

    def test_running_install_of_an_older_release_is_left_alone(self) -> None:
        decision, _recorder, run_actions, _settle, verify = self.activate(
            ready=True, installed=(OLDEST_ACTIVATABLE_RELEASE_TAG, OLDEST_ACTIVATABLE_VERSION_CODE),
        )

        self.assertEqual(decision.reason, "runtime_already_ready")
        run_actions.assert_not_called()
        verify.assert_not_called()

    def test_install_from_a_newer_major_version_asks_for_an_update_of_this_tool(self) -> None:
        newer_major = (release_major(CLI_VERSION_CODE) + 1) * 10000
        result, _recorder, run_actions, settle, verify = self.activate(ready=False, installed=("v9.0.0", newer_major))

        self.assert_refused_before_touching_the_runtime(result, run_actions, settle, verify, code="client_outdated")
        self.assertIn("is from a newer major version", result.message)
        self.assertEqual(result.detail, f"Installed v9.0.0; this version {RELEASE_TAG}.")
        self.assertIn("Update TimeCapsuleSMB, then start it again.", cli_steps("activate", result.code))

    def test_oldest_startable_release_is_in_this_major_version(self) -> None:
        # A new major version must set its own floor; the gate compares majors
        # only above it.
        self.assertEqual(release_major(OLDEST_ACTIVATABLE_VERSION_CODE), release_major(CLI_VERSION_CODE))
        self.assertLessEqual(OLDEST_ACTIVATABLE_VERSION_CODE, CLI_VERSION_CODE)
        # The tag in the messages names the release the code gates on.
        code = OLDEST_ACTIVATABLE_VERSION_CODE
        self.assertEqual(OLDEST_ACTIVATABLE_RELEASE_TAG, f"v{code // 10000}.{code // 100 % 100}.{code % 100}")

    def test_stopped_runtime_is_started_then_verified(self) -> None:
        decision, recorder, run_actions, settle, verify = self.activate(ready=False)

        self.assertTrue(decision.run_actions)
        self.assertEqual(recorder.stages, ["probe_runtime", "run_activation"])
        self.assertEqual(recorder.debug["activation_decision"], "runtime_not_ready")
        self.assertIn("Activating NetBSD 4 payload without file transfer.", recorder.messages)
        run_actions.assert_called_once_with(CONNECTION, self.ACTIONS)
        # Verification starts right away and polls; nothing sleeps a fixed time.
        settle.assert_not_called()
        self.assertEqual(verify.call_args.kwargs["stage"], "verify_runtime_activation")
        self.assertEqual(verify.call_args.kwargs["timeout_seconds"], 200)
        self.assertEqual(verify.call_args.kwargs["failure_message"], "NetBSD 4 activation failed.")

    def test_serving_samba_without_rsync_is_verified_not_restarted(self) -> None:
        # Starting the runtime again would stop file sharing that works, and
        # the serving manager starts rsync itself: Activate only waits, with
        # the verification's full window, for how rsync ends up.
        decision, recorder, run_actions, _settle, verify = self.activate(ready=False, samba_ready=True)

        self.assertEqual(decision.reason, "samba_already_ready")
        self.assertFalse(decision.run_actions)
        run_actions.assert_not_called()
        verify.assert_called_once()
        self.assertEqual(verify.call_args.kwargs["stage"], "verify_runtime_activation")
        self.assertEqual(verify.call_args.kwargs["timeout_seconds"], 200)
        self.assertEqual(verify.call_args.kwargs["failure_message"], "NetBSD 4 activation failed.")
        self.assertNotIn("run_activation", recorder.stages)

    def test_serving_samba_whose_rsync_never_starts_reports_rsync_alone(self) -> None:
        error = RsyncNotRunningError("File sharing and Time Machine are running, but rsync is not: "
                                     "managed rsync process is not running.")
        result, _recorder, run_actions, _settle, _verify = self.activate(
            ready=False, samba_ready=True, verify_error=error)

        self.assertIs(result, error)
        run_actions.assert_not_called()

    def test_runtime_that_never_becomes_ready_fails_the_activation(self) -> None:
        error = DeviceError("NetBSD 4 activation failed. managed runtime is not ready")
        result, _recorder, run_actions, _settle, _verify = self.activate(ready=False, verify_error=error)

        self.assertIs(result, error)
        run_actions.assert_called_once()


if __name__ == "__main__":
    unittest.main()
