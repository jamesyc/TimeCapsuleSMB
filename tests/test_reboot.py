from __future__ import annotations

import random
import unittest
from itertools import chain, repeat
from unittest import mock

from timecapsulesmb.core.install import this_computer
from timecapsulesmb.core.keep_awake import keep_system_awake
from timecapsulesmb.device import acpd, dhcp6_release
from timecapsulesmb.device.dhcp6_release import ReleaseLook
from timecapsulesmb.device.processes import Process
from timecapsulesmb.integrations.acp import ACPAuthError, ACPConnectionError
from timecapsulesmb.services.home_wait import AWAY_LIMIT_SECONDS
from timecapsulesmb.services import reboot as reboot_service
from timecapsulesmb.services.deploy import UPDATE_STARTS_NOTE
from timecapsulesmb.services.reboot import (
    RESTART_STUCK_HINT,
    RebootFlowError,
    reboot_device,
    restart_stuck_message,
    restart_stuck_offline_hint,
    unplug_if_on_network_note,
)
from timecapsulesmb.transport.errors import SshCommandTimeout, SshError
from timecapsulesmb.transport.ssh import SshConnection
from tests.reboot_support import NETWORK_CONTEXT, FakeAcpDevice, RecordingCallbacks

UP_LIMIT = reboot_service.REBOOT_UP_TIMEOUT_SECONDS
SSH_LIMIT = reboot_service.REBOOT_SSH_TIMEOUT_SECONDS
# transport.local.connect_error_text of a connect this Mac refused itself.
TURNED_DOWN = "[Errno 65] No route to host, without looking for the device"
COMPUTER = this_computer().removeprefix("this ")


def run(device: FakeAcpDevice, **kwargs):
    recorder = RecordingCallbacks()
    kwargs.setdefault("wait", True)
    with device.patched():
        try:
            reboot_device("root@10.0.0.2", "pw", callbacks=recorder.callbacks(), **kwargs)
        except RebootFlowError as exc:
            return exc, recorder
    return None, recorder


class RebootDeviceTests(unittest.TestCase):
    def test_polls_acp_and_ssh_on_the_target_host_as_saved(self) -> None:
        for target, host in (("root@10.0.0.2", "10.0.0.2"), ("root@fe80::1%en0", "fe80::1%en0")):
            with self.subTest(target=target):
                device = FakeAcpDevice()
                seen: list[str] = []
                read_property, open_port = device.get_property_int, device.tcp_open

                def recording_read(polled: str, *args, **kwargs):
                    seen.append(polled)
                    return read_property(polled, *args, **kwargs)

                def recording_open(polled: str, *args, **kwargs):
                    seen.append(polled)
                    return open_port(polled, *args, **kwargs)

                device.get_property_int = recording_read
                device.tcp_open = recording_open
                with device.patched():
                    reboot_device(target, "pw", wait=True, callbacks=RecordingCallbacks().callbacks())

                self.assertTrue(seen)
                self.assertEqual(set(seen), {host})

    def test_normal_reboot_goes_down_comes_back_and_opens_ssh(self) -> None:
        device = FakeAcpDevice()
        error, recorder = run(device)

        self.assertIsNone(error)
        self.assertEqual(recorder.stages, ["reboot", "wait_for_reboot_down", "wait_for_reboot_up"])
        self.assertEqual(recorder.fields["reboot_was_attempted"], True)
        self.assertEqual(recorder.fields["device_came_back_after_reboot"], True)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "success")
        self.assertEqual(cycle["u0_sec"], 3600)
        self.assertEqual(cycle["start_timeout_sec"], 90)
        self.assertEqual(cycle["up_timeout_sec"], UP_LIMIT)
        self.assertEqual(cycle["ssh_timeout_sec"], SSH_LIMIT)
        self.assertTrue(cycle["expect_ssh"])
        # The first read after the new kernel's ACP came up, 45 s after the request.
        self.assertLess(cycle["uptime_at_return_sec"], 15)
        self.assertGreaterEqual(cycle["ssh_ready_after_sec"], 50)
        self.assertEqual(recorder.measurement("reboot_request")["strategy"], "network_acp")
        self.assertEqual(recorder.measurement("reboot_request")["result"], "success")

    def test_baseline_read_then_one_second_then_one_request(self) -> None:
        device = FakeAcpDevice()
        run(device)

        self.assertEqual(device.calls[:3], ["read", "sleep 1", "request"])
        self.assertEqual(device.calls.count("request"), 1)

    def test_shared_ssh_connection_closes_before_the_request(self) -> None:
        for wait in (True, False):
            with self.subTest(wait=wait):
                device = FakeAcpDevice()
                run(device, wait=wait)
                self.assertEqual(device.ssh_master_closes, [("10.0.0.2", False)])

    def test_unreadable_baseline_keeps_the_shared_ssh_connection(self) -> None:
        device = unanswered_baseline_device()
        error, _recorder = run(device)
        self.assertIsNotNone(error)
        self.assertEqual(device.ssh_master_closes, [])

    def test_fast_reboot_between_two_reads_still_succeeds(self) -> None:
        # ACP is down for less than one poll interval, so no read sees it down.
        device = FakeAcpDevice(shutdown_after=2.0, kernel_after=2.5, acp_up_after_boot=0.5, ssh_up_after_boot=1.0)
        error, recorder = run(device)

        self.assertIsNone(error)
        self.assertNotIn("down_seen_after_sec", recorder.measurement("reboot_cycle"))
        # The timeline still shows the device coming back.
        self.assertEqual(recorder.stages[-1], "wait_for_reboot_up")

    def test_lost_request_fails_as_not_started_at_the_start_timeout(self) -> None:
        device = FakeAcpDevice(reboots=False)
        started = device.now
        error, recorder = run(device, no_down_message="did not restart")

        self.assertIsInstance(error, RebootFlowError)
        self.assertEqual((error.code, str(error)), ("reboot_not_started", "did not restart"))
        waited = device.now - started
        self.assertGreaterEqual(waited, 90)
        self.assertLess(waited, 90 + reboot_service.REBOOT_POLL_SECONDS + 1)
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "did_not_go_down")
        self.assertNotIn("device_came_back_after_reboot", recorder.fields)

    def test_brief_acp_failure_without_a_reboot_is_not_a_reboot(self) -> None:
        # The old SSH down/up wait took exactly this for a finished reboot.
        device = FakeAcpDevice(reboots=False)
        device.flaky_acp_at = ((device.now + 5, device.now + 20),)
        error, _recorder = run(device)

        self.assertEqual(error.code, "reboot_not_started")

    def test_device_alternating_between_answering_and_not_ends_as_not_started(self) -> None:
        device = FakeAcpDevice(reboots=False)
        device.flaky_acp_at = tuple((device.now + start, device.now + start + 6) for start in range(5, 200, 12))
        error, recorder = run(device)

        self.assertEqual(error.code, "reboot_not_started")
        self.assertIn("last_read_error", recorder.measurement("reboot_cycle"))

    def test_up_limit_restarts_when_an_early_failure_was_transient(self) -> None:
        # A blip 5-12 s in must not start the up clock: the device really goes
        # down at 60 s and its new boot answers ACP inside the up limit of
        # that, but after the limit counted from the blip.
        device = FakeAcpDevice(shutdown_after=60.0, kernel_after=UP_LIMIT + 10)
        device.flaky_acp_at = ((device.now + 5, device.now + 12),)
        error, recorder = run(device)

        self.assertIsNone(error)
        self.assertGreaterEqual(recorder.measurement("reboot_cycle")["down_seen_after_sec"], 5)

    def test_device_that_never_comes_back_fails_up_timeout_after_going_down(self) -> None:
        device = FakeAcpDevice(kernel_after=10_000)
        started = device.now
        error, recorder = run(device, up_timeout_message="Timed out waiting for SSH after reboot.")

        self.assertEqual(error.code, "reboot_not_finished")
        # Nothing showed where this Mac is, so the unplug is only conditional.
        self.assertEqual(str(error), f"Timed out waiting for SSH after reboot. {unplug_if_on_network_note(None)}")
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "did_not_come_back_up")
        # The up limit counts from the first unanswered read, not the request.
        self.assertGreaterEqual(device.now - started, cycle["down_seen_after_sec"] + UP_LIMIT)
        self.assertIn("timed out", cycle["last_read_error"])
        self.assertEqual(recorder.stages, ["reboot", "wait_for_reboot_down", "wait_for_reboot_up"])

    def test_return_just_inside_and_just_outside_the_up_limit(self) -> None:
        # Down is seen at the 10 s read (ACP stops at 9 s), so the last read
        # allowed to find the new boot is at 10 s + the up limit. The new
        # boot's ACP answers at kernel + 5; SSH, with its own limit, at kernel + 10.
        for kernel_after, ok in ((UP_LIMIT - 5, True), (UP_LIMIT + 10, False)):
            with self.subTest(kernel_after=kernel_after):
                device = FakeAcpDevice(shutdown_after=9.0, kernel_after=kernel_after)
                error, _recorder = run(device)
                self.assertEqual(error is None, ok)

    def test_restart_with_ssh_that_never_opens(self) -> None:
        device = FakeAcpDevice(ssh_up_after_boot=None)
        started = device.now
        error, recorder = run(device, up_timeout_message="SSH did not open after enabling via ACP.")

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertEqual(str(error), "SSH did not open after enabling via ACP.")
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "ssh_not_open")
        self.assertEqual(cycle["ssh_timeout_sec"], SSH_LIMIT)
        # The SSH limit counts from the new boot, not from going down: a
        # device back in 45 s with SSH closed fails minutes before the up limit.
        waited = device.now - started
        self.assertGreaterEqual(waited, cycle["reset_seen_after_sec"] + SSH_LIMIT)
        self.assertLess(waited, cycle["reset_seen_after_sec"] + SSH_LIMIT + reboot_service.REBOOT_POLL_SECONDS)
        self.assertLess(waited, cycle["down_seen_after_sec"] + UP_LIMIT)

    def test_slow_ssh_after_enabling_it_is_waited_for(self) -> None:
        # The first boot with SSH on can take minutes before sshd listens.
        # The new boot is seen at kernel + 5; the SSH limit counts from there.
        for ssh_up_after_boot, ok in ((SSH_LIMIT - 10, True), (SSH_LIMIT + 20, False)):
            with self.subTest(ssh_up_after_boot=ssh_up_after_boot):
                device = FakeAcpDevice(ssh_open=False, ssh_up_after_boot=ssh_up_after_boot)
                error, _recorder = run(device)
                self.assertEqual(error is None, ok)

    def test_slow_restart_still_gets_the_whole_ssh_limit(self) -> None:
        # A new boot just inside the up limit, then SSH just inside its own
        # limit: together longer than the up limit from going down.
        device = FakeAcpDevice(kernel_after=UP_LIMIT - 50, ssh_up_after_boot=SSH_LIMIT - 30)
        error, recorder = run(device)

        self.assertIsNone(error)
        cycle = recorder.measurement("reboot_cycle")
        self.assertGreater(cycle["ssh_ready_after_sec"], cycle["down_seen_after_sec"] + UP_LIMIT)

    def test_ssh_kept_closed_passes_at_sixty_seconds_uptime(self) -> None:
        device = FakeAcpDevice(ssh_up_after_boot=None)
        error, recorder = run(device, expect_ssh=False)

        self.assertIsNone(error)
        # One refusal, once sshd would have started.
        self.assertEqual(device.calls.count("tcp 22"), 1)
        self.assertGreaterEqual(device.device_uptime(), 60)
        self.assertLess(device.device_uptime(), 61)
        self.assertFalse(recorder.measurement("reboot_cycle")["expect_ssh"])
        # Disabling never waits for SSH, so it has no SSH limit.
        self.assertNotIn("ssh_timeout_sec", recorder.measurement("reboot_cycle"))

    def test_one_missed_check_does_not_hide_ssh_that_stayed_open(self) -> None:
        # A lost connection attempt says nothing: the next check finds SSH open.
        device = FakeAcpDevice(ssh_up_after_boot=10.0)
        real_connect = device.tcp_connect_error
        checks: list[bool] = []

        def first_attempt_lost(host, port, timeout=2.0):
            error = real_connect(host, port, timeout)
            checks.append(error is None)
            return error if len(checks) > 1 else "timed out"

        device.tcp_connect_error = first_attempt_lost
        error, recorder = run(device, expect_ssh=False)

        self.assertEqual(checks, [True, True])
        self.assertEqual(error.code, "ssh_still_enabled")
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "ssh_still_open")

    def test_a_mac_off_the_network_cannot_say_that_ssh_is_off(self) -> None:
        # The device answered ACP, then this Mac lost its network, and SSH is
        # running. Back in time, the check finds it; otherwise nobody knows.
        for back_after, code, result in (((70.0,), "ssh_still_enabled", "ssh_still_open"),
                                         ((), "restart_not_checked", "ssh_not_checked")):
            with self.subTest(back_after=back_after):
                device = FakeAcpDevice(ssh_up_after_boot=10.0, mac_network_changes=(
                    (55.0, ()), *((at + 60.0, ("10.0.0.0/24",)) for at in back_after)))
                error, recorder = run(device, expect_ssh=False)

                self.assertEqual((error.code, error.result), (code, result))
                self.assertEqual(recorder.measurement("reboot_cycle")["result"], result)
        self.assertIn("whether its SSH is on could not be checked", error.message)
        self.assertIn("has no network connection", error.message)
        # Time away does not count toward the minute, up to a limit.
        waited = 60 + reboot_service.SSH_CLOSED_CHECK_TIMEOUT_SECONDS + AWAY_LIMIT_SECONDS
        self.assertLessEqual(abs(device.device_uptime() - waited), 20)

    def test_a_program_whose_port_22_is_blocked_asks_ssh_whether_it_stayed_off(self) -> None:
        from timecapsulesmb.checks.connection import SshAnswer

        for answer, code in ((SshAnswer.REFUSED, None), (SshAnswer.REACHED, "ssh_still_enabled"), (SshAnswer.NONE, "ssh_not_answering")):
            device = FakeAcpDevice(ssh_up_after_boot=None)
            device.tcp_connect_error = lambda *_args: "timed out"
            with self.subTest(answer=answer), \
                    mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(answer, "")):
                error, _recorder = run(device, expect_ssh=False)
                self.assertEqual(None if error is None else error.code, code)

    def test_ssh_that_opens_after_disabling_it_fails(self) -> None:
        device = FakeAcpDevice(ssh_up_after_boot=10.0)
        error, recorder = run(device, expect_ssh=False)

        self.assertEqual(error.code, "ssh_still_enabled")
        self.assertEqual(str(error), "SSH reopened after reboot. Disable did not persist.")
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "ssh_still_open")
        self.assertNotIn("device_came_back_after_reboot", recorder.fields)

    def test_an_unanswered_baseline_uptime_is_read_twice_then_requests_nothing(self) -> None:
        # Both reads unanswered: no restart is requested, and the error says
        # so rather than that the device cannot be reached (SSH just was).
        device = unanswered_baseline_device()
        error, recorder = run(device)
        self.assertEqual(error.code, "reboot_not_requested")
        self.assertIn("so the restart was not requested", str(error))
        self.assertNotIn("request", device.calls)
        self.assertEqual(device.calls.count("sleep 5"), 1)
        self.assertEqual(recorder.stages, [])

    def test_a_rejected_password_stops_at_the_first_read(self) -> None:
        device = FakeAcpDevice(first_read_error=ACPAuthError("ACP command failed (likely wrong AirPort admin password)"))
        error, recorder = run(device)
        self.assertEqual(error.code, "auth_failed")
        self.assertIn("before rebooting", str(error))
        self.assertNotIn("request", device.calls)
        self.assertNotIn("sleep 5", device.calls)
        self.assertEqual(recorder.stages, [])

    def test_one_missed_baseline_read_is_read_again_and_the_restart_goes_on(self) -> None:
        # A busy ACPd or a lossy link can miss one read.
        device = FakeAcpDevice(first_read_error=ACPConnectionError("Could not connect to ACP on 10.0.0.2:5009: timed out"))
        error, _recorder = run(device)
        self.assertIsNone(error)
        self.assertIn("request", device.calls)

    def test_request_error_after_the_device_acted_is_observed(self) -> None:
        device = FakeAcpDevice(request_error=ACPConnectionError("ACP connection closed while reading 128 bytes"))
        error, recorder = run(device)

        self.assertIsNone(error)
        self.assertEqual(recorder.debug["acp_reboot_succeeded"], False)
        self.assertEqual(recorder.measurement("reboot_request")["error_type"], "ACPConnectionError")
        self.assertIn("checking whether the device is restarting anyway", "\n".join(recorder.messages))

    def test_no_wait_sends_one_request_and_never_reads(self) -> None:
        device = FakeAcpDevice()
        error, recorder = run(device, wait=False)

        self.assertIsNone(error)
        self.assertEqual(device.calls, ["request"])
        self.assertEqual(recorder.stages, ["reboot"])
        self.assertEqual([kind for kind, _ in recorder.measurements], ["reboot_request"])

    # This Mac's own errors, one nothing explains, and silence: each with what
    # the error must say of it.
    NO_CONNECTION = (
        (TURNED_DOWN, "dropped the connection before it reached the device"),
        ("[Errno 1] Operation not permitted", "dropped the connection before it reached the device"),
        ("[Errno 65] No route to host, for an unknown reason", "reaches SSH on the device, but not AirPort ACP."),
        ("timed out", "its AirPort service does not"),
    )

    def test_a_request_that_could_not_connect_is_not_waited_for(self) -> None:
        # Nothing was sent, so no restart can follow, and the error must not
        # say that one was asked for.
        for port_error, cause in self.NO_CONNECTION:
            for wait in (True, False):
                device = FakeAcpDevice(down_read_error=port_error)
                # The uptime was read moments before.
                device.flaky_acp_at = ((device.now + (0.5 if wait else 0), float("inf")),)
                start = device.now
                with self.subTest(port_error=port_error, wait=wait):
                    error, recorder = run(device, wait=wait, ssh=self.SSH_CONNECTION, work_note=UPDATE_STARTS_NOTE)
                    self.assertEqual(error.code, "reboot_not_requested")
                    self.assertTrue(error.message.startswith("AirPort ACP could not be reached for the restart, so the restart was not requested."))
                    self.assertIn(cause, error.message)
                    self.assertTrue(error.message.endswith(UPDATE_STARTS_NOTE))
                    self.assertNotIn("request", device.calls)
                    self.assertLess(device.now - start, 10)
                    self.assertFalse([entry for entry in recorder.measurements if entry[0] == "reboot_cycle"])
                    self.assertFalse([line for line in recorder.messages if "restarting anyway" in line])

    def test_a_request_that_connects_a_moment_later_is_sent_once(self) -> None:
        for wait in (True, False):
            device = FakeAcpDevice()
            device.flaky_acp_at = ((device.now + (0.5 if wait else 0), device.now + 2),)
            with self.subTest(wait=wait):
                error, _recorder = run(device, wait=wait)
                self.assertIsNone(error)
                self.assertEqual([call for call in device.calls if "request" in call], ["unsent request", "request"])

    def test_a_request_is_tried_no_more_than_twice(self) -> None:
        from timecapsulesmb.checks.connection import Diagnosis, Evidence, Verdict

        device = FakeAcpDevice()
        # The diagnostic read works, but neither request connects.
        def fail_request(*args, **kwargs):
            device.calls.append("unsent request")
            raise reboot_service.acp.ACPConnectError("connection failed", error="timed out")

        device.reboot = fail_request
        device.diagnose = lambda host, _home, **_kwargs: Diagnosis(host, Verdict.WORKS_NOW, Evidence())
        error, _recorder = run(device)
        self.assertEqual(error.code, "reboot_not_requested")
        self.assertEqual(device.calls.count("unsent request"), 2)
        self.assertNotIn("answers now", error.message)

    def test_an_uptime_that_could_not_be_asked_for_names_the_cause(self) -> None:
        for port_error, cause in self.NO_CONNECTION:
            device = FakeAcpDevice(down_read_error=port_error)
            device.flaky_acp_at = ((device.now, float("inf")),)
            with self.subTest(port_error=port_error):
                error, _recorder = run(device, work_note=UPDATE_STARTS_NOTE)
                self.assertEqual(error.code, "reboot_not_requested")
                self.assertIn(cause, error.message)
                self.assertTrue(error.message.endswith(UPDATE_STARTS_NOTE))
                self.assertFalse([call for call in device.calls if "request" in call])

    def test_an_uptime_that_can_be_read_by_the_time_it_is_diagnosed_goes_on(self) -> None:
        device = FakeAcpDevice()
        # Both reads miss, 5 s apart; the diagnosis looks again 3 s later.
        device.flaky_acp_at = ((device.now, device.now + 7),)
        error, _recorder = run(device)
        self.assertIsNone(error)
        self.assertEqual(device.calls.count("request"), 1)

    def test_no_wait_raises_request_errors(self) -> None:
        for error_value, code in (
            (ACPConnectionError("refused"), "remote_error"),
            (ACPAuthError("wrong password"), "auth_failed"),
        ):
            with self.subTest(code=code):
                device = FakeAcpDevice(request_error=error_value)
                error, _recorder = run(device, wait=False)
                self.assertEqual(error.code, code)
                self.assertEqual(device.calls, ["request"])

    SSH_CONNECTION = SshConnection("root@10.0.0.2", "pw", "")

    def run_held(self, *, age: float, lasts: float | None = None, stubborn: bool = False, **kwargs):
        """reboot_device on a device whose ACPd has waited `age` seconds for a
        DHCPv6 release (README F25): the manager that would stop it is off by
        now. `lasts`: seconds it still runs by itself; None: for good."""
        device = FakeAcpDevice()
        start, end = device.now - age, [device.now + lasts if lasts is not None else float("inf")]
        self.stops: list[float] = []
        real_read = device.get_properties

        def read(*args, **options):
            if device.now < end[0] and device.requested_at is None:
                device.calls.append("read")
                device.now += 5
                raise ACPConnectionError("ACP receive failed: timed out")
            return real_read(*args, **options)

        def look(_connection) -> ReleaseLook:
            device.now += 1
            if device.now >= end[0] or device.requested_at is not None:
                return ReleaseLook(read=True)
            slept = int(device.now - start) % 30 if lasts is not None else min(127, int(device.now - start))
            return ReleaseLook(True, Process(277, 251, 16, "I", slept, "select", "0:00.00", "dhclient", dhcp6_release.RELEASE_ARGV))

        def stop(_connection) -> set[int]:
            self.stops.append(device.now - start)
            if not stubborn:
                end[0] = device.now
            return {277}

        kwargs.setdefault("ssh", self.SSH_CONNECTION)
        with mock.patch.object(device, "get_properties", read), \
                mock.patch("timecapsulesmb.device.dhcp6_release.find_release", side_effect=look), \
                mock.patch("timecapsulesmb.device.dhcp6_release.stop_stuck_release", side_effect=stop), \
                mock.patch("timecapsulesmb.device.acpd.pause", side_effect=lambda seconds: setattr(device, "now", device.now + seconds)), \
                mock.patch("timecapsulesmb.device.dhcp6_release.time.monotonic", side_effect=lambda: device.now):
            error, recorder = run(device, **kwargs)
        return error, recorder, device

    def test_a_release_at_the_restart_is_ended_and_the_restart_goes_on(self) -> None:
        # Without this the device stays up with file sharing off, until unplugged.
        for name, release, stops in (
            ("one that never ends", {"age": 10}, 1),
            ("one stuck for long", {"age": 300}, 1),
            ("one with a lease", {"age": 10, "lasts": 50}, 0),
            ("one that ends during the first reads", {"age": 60, "lasts": 12}, 0),
        ):
            for wait in (True, False):
                with self.subTest(name, wait=wait):
                    error, recorder, device = self.run_held(**release, wait=wait)
                    self.assertIsNone(error)
                    self.assertEqual(len(self.stops), stops)
                    # One request, as ever, and only once ACPd can take it.
                    self.assertEqual(device.calls.count("request"), 1)
                    if stops:
                        self.assertGreaterEqual(self.stops[0], dhcp6_release.RELEASE_STUCK_SECONDS)
                        measured = recorder.measurement("acpd_release_wait")
                        self.assertEqual((measured["step"], measured["stopped"]), ("restart", 1))

    def test_a_release_that_outlives_the_wait_requests_nothing(self) -> None:
        error, recorder, device = self.run_held(age=10, stubborn=True)
        self.assertEqual(error.code, "reboot_not_requested")
        self.assertNotIn("request", device.calls)
        self.assertEqual(recorder.measurement("acpd_release_wait")["ended"], "held")

    def test_an_app_that_went_away_does_not_stop_the_wait_at_the_restart(self) -> None:
        # File sharing is off by then: only the restart brings it back.
        def disconnected(_callbacks):
            if device_under_test.requested_at is None:
                raise AssertionError("the wait was given up")
        for wait in (True, False):
            device_under_test = FakeAcpDevice()
            with self.subTest(wait=wait), mock.patch(__name__ + ".FakeAcpDevice", return_value=device_under_test), \
                    mock.patch("timecapsulesmb.services.callbacks.OperationCallbacks.stop_if_disconnected", disconnected):
                error, _recorder, device = self.run_held(age=10, wait=wait)
                self.assertIsNone(error)
                self.assertIn("request", device.calls)

    def test_without_ssh_no_release_is_looked_for(self) -> None:
        error, recorder, device = self.run_held(age=10, ssh=None)
        self.assertEqual(error.code, "reboot_not_requested")
        self.assertEqual((self.stops, recorder.measurements), ([], []))

    def test_an_ssh_failure_looking_for_a_release_changes_no_outcome(self) -> None:
        for wait, code in ((True, "reboot_not_requested"), (False, None)):
            with self.subTest(wait=wait), \
                    mock.patch("timecapsulesmb.device.dhcp6_release.find_release", side_effect=SshCommandTimeout("timed out")):
                error, _recorder = run(unanswered_baseline_device() if wait else FakeAcpDevice(), wait=wait, ssh=self.SSH_CONNECTION)
                self.assertEqual(error and error.code, code)

    def test_a_password_rejected_after_the_release_is_said(self) -> None:
        device = FakeAcpDevice()
        answers = chain([ACPConnectionError("timed out")] * 2, repeat(ACPAuthError("wrong password")))
        with mock.patch.object(device, "get_properties", side_effect=lambda *_a, **_k: (_ for _ in ()).throw(next(answers))):
            error, _recorder = run(device, ssh=self.SSH_CONNECTION)
        self.assertEqual(error.code, "auth_failed")

    def test_uptime_margin_boundaries(self) -> None:
        # u0 = 100. After 1 s of sleep and the request, a reading below
        # u0 + elapsed - 2 is a new boot; anything at or above it is the old one.
        cases = (
            (100 + 6 - 2, False),  # exactly at the margin: same boot
            (100 + 6 - 3, True),  # one second inside it: new boot
        )
        for reading, rebooted in cases:
            with self.subTest(reading=reading):
                device = FakeAcpDevice(uptime=100, reboots=False)
                readings = iter([100, reading])

                def scripted(host, password, name, *, timeout=25.0):
                    device.calls.append("read")
                    return next(readings, 10_000)

                device.get_property_int = scripted
                error, _recorder = run(device, expect_ssh=True)
                self.assertEqual(error is None, rebooted)

    def test_slow_reads_do_not_turn_the_old_boot_into_a_new_one(self) -> None:
        device = FakeAcpDevice(reboots=False, read_latency=4.9)
        error, _recorder = run(device)

        self.assertEqual(error.code, "reboot_not_started")

    def test_device_clock_slightly_slower_than_the_host_is_not_a_reboot(self) -> None:
        device = FakeAcpDevice(reboots=False, device_rate=0.995)
        error, _recorder = run(device)

        self.assertEqual(error.code, "reboot_not_started")

    def test_reboot_shortly_after_a_previous_boot_is_still_detected(self) -> None:
        device = FakeAcpDevice(uptime=30)
        error, _recorder = run(device)

        self.assertIsNone(error)

    def sleep_after_the_request(self, device: FakeAcpDevice, seconds: float):
        """The Mac sleeps right after asking: time.monotonic() stands still
        while the device runs on."""
        original_reboot = device.reboot

        def reboot_then_sleep(host, password, *, timeout=25.0, **kwargs):
            original_reboot(host, password, timeout=timeout)
            device.pause_host_clock(seconds)

        device.reboot = reboot_then_sleep
        error, _recorder = run(device)
        return None if error is None else error.code

    def test_a_restart_the_mac_slept_through_is_seen(self) -> None:
        for uptime, slept in ((7200, 600), (30, 600), (600, 3600)):
            with self.subTest(uptime=uptime, slept=slept):
                self.assertIsNone(self.sleep_after_the_request(FakeAcpDevice(uptime=uptime), slept))

    def test_a_device_that_ran_on_while_the_mac_slept_did_not_restart(self) -> None:
        self.assertEqual(self.sleep_after_the_request(FakeAcpDevice(uptime=30, reboots=False), 3600), "reboot_not_started")

    def test_ssh_that_only_this_programs_connects_miss_counts_as_open(self) -> None:
        from timecapsulesmb.checks.connection import SshAnswer

        for answer, code in ((SshAnswer.REACHED, None), (SshAnswer.NONE, "reboot_not_finished"),
                             (SshAnswer.REFUSED, "reboot_not_finished"), (SshAnswer.FILTERED, "local_network_filtered")):
            device = FakeAcpDevice(ssh_up_after_boot=None)
            device.tcp_connect_error = lambda *_args: "timed out"
            with self.subTest(answer=answer), \
                    mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(answer, "")) as ask:
                error, recorder = run(device, work_note=UPDATE_STARTS_NOTE)
                self.assertEqual(None if error is None else error.code, code)
                ask.assert_called_once()
                if answer is SshAnswer.FILTERED:
                    self.assertEqual(recorder.measurement("reboot_cycle")["result"], "ssh_not_checked")
                    self.assertTrue(error.message.endswith(UPDATE_STARTS_NOTE))

    def blocked_device(self, port_error: str, **device) -> FakeAcpDevice:
        """A device whose port 22 this program alone cannot connect to: ssh
        gets what the device gives."""
        blocked = FakeAcpDevice(**device)
        self.ssh_gets, blocked.tcp_connect_error = blocked.tcp_connect_error, lambda *_args: port_error
        return blocked

    def ask_the_device(self, host: str, _seconds: int):
        from timecapsulesmb.checks.connection import SshAnswer

        return (SshAnswer.REACHED if self.ssh_gets(host, 22) is None else SshAnswer.REFUSED), ""

    def test_a_port_this_mac_blocks_does_not_make_the_wait_run_out(self) -> None:
        # Waiting does not open it, but ssh gets through: about as fast as on
        # a Mac that blocks nothing. sshd starts after ACPd, so ssh is refused
        # first, which must not end the wait for it.
        for port_error in (TURNED_DOWN, "[Errno 1] Operation not permitted"):
            free, blocked = FakeAcpDevice(ssh_up_after_boot=40.0), self.blocked_device(port_error, ssh_up_after_boot=40.0)
            with self.subTest(port_error=port_error), \
                    mock.patch("timecapsulesmb.checks.connection.ask_ssh", side_effect=self.ask_the_device):
                self.assertIsNone(run(free)[0])
                error, recorder = run(blocked)
                self.assertIsNone(error)
                self.assertEqual(recorder.measurement("reboot_cycle")["result"], "success")
                self.assertGreaterEqual(blocked.device_uptime(), 40)
                self.assertLessEqual(blocked.now - free.now, reboot_service.REBOOT_POLL_SECONDS)

    def test_ssh_turned_off_behind_a_port_this_mac_blocks_is_seen_at_once(self) -> None:
        for ssh_up, code in ((None, None), (10.0, "ssh_still_enabled")):
            free, blocked = (FakeAcpDevice(ssh_up_after_boot=ssh_up), self.blocked_device(TURNED_DOWN, ssh_up_after_boot=ssh_up))
            with self.subTest(ssh_up=ssh_up), \
                    mock.patch("timecapsulesmb.checks.connection.ask_ssh", side_effect=self.ask_the_device):
                run(free, expect_ssh=False)
                error, _recorder = run(blocked, expect_ssh=False)
                self.assertEqual(None if error is None else error.code, code)
                self.assertLessEqual(blocked.now - free.now, reboot_service.REBOOT_POLL_SECONDS)

    def test_an_error_nothing_explains_leaves_the_unplug_out_of_an_unfinished_restart(self) -> None:
        for port_error, unplug in (("timed out", True), ("[Errno 65] No route to host, for an unknown reason", False)):
            device = FakeAcpDevice(ssh_up_after_boot=None)
            device.tcp_connect_error = lambda *_args, error=port_error: error
            with self.subTest(port_error=port_error):
                error, _recorder = run(device)
                self.assertEqual((error.code, error.result), ("reboot_not_finished", "ssh_not_open"))
                self.assertIs(error.unplug_may_help, unplug)

    def test_only_a_refusal_says_that_ssh_stayed_off_after_turning_it_on(self) -> None:
        unclear = "[Errno 65] No route to host, for an unknown reason"
        for port_error, code, result, unplug in (
            (None, "ssh_closed_after_restart", "ssh_not_open", True),
            ("timed out", "ssh_not_answering", "ssh_not_checked", True),
            (unclear, "ssh_not_answering", "ssh_not_checked", False),
        ):
            device = FakeAcpDevice(ssh_open=False, ssh_up_after_boot=None)
            if port_error is not None:
                device.tcp_connect_error = lambda *_args, error=port_error: error
            with self.subTest(port_error=port_error), device.patched(), self.assertRaises(RebootFlowError) as raised:
                reboot_service.reboot_to_enable_ssh("10.0.0.2", "pw", wait=True)
            self.assertEqual((raised.exception.code, raised.exception.result), (code, result))
            self.assertIs(raised.exception.unplug_may_help, unplug)

    def test_ssh_the_device_refuses_after_the_restart_is_off_without_asking(self) -> None:
        with mock.patch("timecapsulesmb.checks.connection.ask_ssh", side_effect=AssertionError("asked")):
            error, recorder = run(FakeAcpDevice(ssh_up_after_boot=None))
        self.assertEqual(error.code, "reboot_not_finished")
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "ssh_not_open")

    def test_a_mac_that_lost_its_network_does_not_say_ssh_stayed_off(self) -> None:
        # ACP answered on the new boot, then this Mac went off the network, and
        # SSH opened out of its sight.
        device = FakeAcpDevice(ssh_open=False, ssh_up_after_boot=60.0, mac_network_changes=((50.0, ()),))
        with device.patched(), self.assertRaises(RebootFlowError) as raised:
            reboot_service.reboot_to_enable_ssh("10.0.0.2", "pw", wait=True)
        # Not client_left_network, whose card says nobody saw the restart.
        self.assertEqual((raised.exception.code, raised.exception.result), ("restart_not_checked", "ssh_not_checked"))
        self.assertIn("has no network connection", raised.exception.message)


class RebootFlowErrorTests(unittest.TestCase):
    def test_error_leaves_a_contextmanager_block_unchanged(self) -> None:
        # Every long CLI command runs inside keep_system_awake(), whose
        # contextmanager sets __traceback__ on the error passing through it.
        device = FakeAcpDevice(reboots=False)
        with mock.patch("timecapsulesmb.core.keep_awake.sys.platform", "linux"):
            with self.assertRaises(RebootFlowError) as raised:
                with keep_system_awake(), device.patched():
                    reboot_device("root@10.0.0.2", "pw", wait=True)

        self.assertEqual(raised.exception.code, "reboot_not_started")
        self.assertEqual(str(raised.exception), "Reboot was requested but the device did not restart.")
        # add_note() needs Python 3.11; __notes__ is the attribute it fills.
        raised.exception.__notes__ = ["notes and tracebacks can be attached"]


class RandomTimelineTests(unittest.TestCase):
    def test_random_timelines_never_claim_a_reboot_that_did_not_happen(self) -> None:
        rng = random.Random(20261003)
        for case in range(500):
            reboots = rng.random() < 0.7
            device = FakeAcpDevice(
                uptime=rng.choice([20, 60, 600, 86_400]),
                reboots=reboots,
                shutdown_after=rng.uniform(0.5, 30),
                kernel_after=rng.uniform(31, UP_LIMIT + 200),
                acp_up_after_boot=rng.uniform(1, 8),
                ssh_up_after_boot=rng.choice([None, rng.uniform(5, 300)]),
                read_latency=rng.choice([0.0, 0.5, 4.9]),
                device_rate=rng.uniform(0.995, 1.005),
            )
            start = device.now
            device.flaky_acp_at = tuple(
                (start + at, start + at + rng.uniform(1, 15)) for at in sorted(rng.uniform(0, 300) for _ in range(rng.randint(0, 3)))
            )
            expect_ssh = rng.random() < 0.8
            with self.subTest(case=case):
                error, _recorder = run(device, expect_ssh=expect_ssh)
                if error is not None and error.code == "reboot_not_requested":
                    # Two flaky baseline reads stop everything before the request.
                    self.assertNotIn("request", device.calls)
                    continue
                if not reboots:
                    self.assertIsNotNone(error)
                    self.assertEqual(error.code, "reboot_not_started")
                    continue
                if error is None:
                    # A success must be a real new boot, with SSH as expected.
                    self.assertTrue(device.served_new_boot)
                    self.assertEqual(device.tcp_open("10.0.0.2", 22), expect_ssh)
                else:
                    # A rebooting device is never reported as not started when
                    # it came back inside the start limit with time to spare.
                    if device.kernel_after + device.acp_up_after_boot + 15 < 90:
                        self.assertNotEqual(error.code, "reboot_not_started")


def unanswered_baseline_device() -> FakeAcpDevice:
    """A device up all along whose ACP reads go unanswered for the first minute."""
    device = FakeAcpDevice()
    device.flaky_acp_at = ((device.now, device.now + 60),)
    return device


def run_returning(device: FakeAcpDevice, **kwargs):
    """Like run, but also returns what reboot_device returned."""
    recorder = RecordingCallbacks()
    kwargs.setdefault("wait", True)
    with device.patched():
        try:
            moved = reboot_device("root@10.0.0.2", "pw", callbacks=recorder.callbacks(), **kwargs)
        except RebootFlowError as exc:
            return exc, recorder
    return moved, recorder


class RebootFollowTests(unittest.TestCase):
    """A device whose new boot gets another DHCP address is found by its MAC."""

    def test_a_device_back_at_a_new_address_is_followed_there(self) -> None:
        device = FakeAcpDevice(new_address="10.0.0.9", kernel_after=40)
        moved, recorder = run_returning(device)

        self.assertEqual(moved, "root@10.0.0.9")
        self.assertIn("locate", device.calls)
        self.assertEqual(recorder.fields["current_host"], "root@10.0.0.9")
        self.assertEqual(recorder.fields["device_came_back_after_reboot"], True)
        self.assertIn("The device came back at 10.0.0.9; the saved address is out of date.", recorder.messages)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "success")
        self.assertTrue(cycle["followed"])
        # Looked for only after a minute down, and SSH is checked at the new address.
        self.assertGreaterEqual(cycle["follow_after_sec"] - cycle["down_seen_after_sec"], reboot_service.FOLLOW_AFTER_DOWN_SECONDS)
        self.assertTrue(device.tcp_open("10.0.0.9", 22))

    def test_a_device_back_within_a_minute_is_never_looked_for(self) -> None:
        device = FakeAcpDevice(kernel_after=40)
        moved, recorder = run_returning(device)

        self.assertIsNone(moved)
        self.assertNotIn("locate", device.calls)
        self.assertNotIn("current_host", recorder.fields)
        self.assertNotIn("followed", recorder.measurement("reboot_cycle"))

    def test_a_slow_device_back_at_its_address_stays_there(self) -> None:
        device = FakeAcpDevice(kernel_after=180)
        moved, recorder = run_returning(device)

        self.assertIsNone(moved)
        self.assertIn("locate", device.calls)
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "success")
        self.assertNotIn("current_host", recorder.fields)

    def test_looks_repeat_every_interval_until_the_device_answers(self) -> None:
        # The new boot answers 300 s after the request; looks at 60 s down and
        # then every 30 s find nothing until then.
        device = FakeAcpDevice(new_address="10.0.0.9", kernel_after=300)
        moved, _recorder = run_returning(device)

        self.assertEqual(moved, "root@10.0.0.9")
        self.assertGreaterEqual(device.calls.count("locate"), 7)

    def test_without_the_mac_the_device_is_not_followed(self) -> None:
        device = FakeAcpDevice(new_address="10.0.0.9", kernel_after=40)
        answer = device.get_properties
        device.get_properties = lambda *args, **kwargs: {"syUT": answer(*args, **kwargs)["syUT"]}
        error, _recorder = run_returning(device)

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertNotIn("locate", device.calls)

    def test_a_found_address_without_a_new_boot_is_not_followed(self) -> None:
        from timecapsulesmb.services.locate import LocateResult

        device = FakeAcpDevice(kernel_after=10_000)
        read = device.get_property_int
        # Something answers at .7 with the old boot's uptime.
        device.get_property_int = lambda host, *args, **kwargs: 999_999 if host == "10.0.0.7" else read(host, *args, **kwargs)
        device.locate_airport = lambda *_args, **_kwargs: LocateResult("found", host="root@10.0.0.7", address="10.0.0.7")
        error, recorder = run_returning(device)

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertNotIn("current_host", recorder.fields)

    def test_another_airport_at_the_old_address_does_not_prove_the_reboot(self) -> None:
        # The device came back at .9; another AirPort that just booted took .2.
        device = FakeAcpDevice(new_address="10.0.0.9", kernel_after=40)
        answer = device.get_properties

        def reads(host, *args, **kwargs):
            kernel = device.requested_at + device.kernel_after if device.requested_at is not None else None
            if host == "10.0.0.2" and kernel is not None and device.now >= kernel:
                device.calls.append("read")
                return {"syUT": (5).to_bytes(4, "big"), "waMA": bytes.fromhex("020000000002")}
            return answer(host, *args, **kwargs)

        device.get_properties = reads
        moved, recorder = run_returning(device)

        self.assertEqual(moved, "root@10.0.0.9")
        self.assertTrue(recorder.measurement("reboot_cycle")["other_device_at_address"])

    def test_a_device_back_with_another_password_is_named_in_the_timeout(self) -> None:
        from timecapsulesmb.services.locate import LocateResult

        device = FakeAcpDevice(kernel_after=10_000)
        device.locate_airport = lambda *_args, **_kwargs: LocateResult("password_rejected", address="10.0.1.1")
        error, _recorder = run_returning(device)

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertEqual(
            str(error),
            "Timed out waiting for SSH after reboot. An AirPort advertising this device's MAC answered at 10.0.1.1"
            " but rejected the AirPort admin password; it may have been reset.",
        )

    def test_ssh_kept_closed_is_checked_at_the_new_address(self) -> None:
        device = FakeAcpDevice(new_address="10.0.0.9", kernel_after=40, ssh_up_after_boot=None)
        moved, recorder = run_returning(device, expect_ssh=False)

        self.assertEqual(moved, "root@10.0.0.9")
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "success")

    def test_a_device_that_never_returns_records_what_failed_and_where(self) -> None:
        # Telemetry install 00094b92: ACP never answered again. The wait says how
        # each read failed, and how this computer reached the address at the end.
        device = FakeAcpDevice(kernel_after=10_000)
        error, recorder = run_returning(device)

        self.assertEqual(error.code, "reboot_not_finished")
        cycle = recorder.measurement("reboot_cycle")
        timeouts = cycle["read_errors"]["timeout"]
        self.assertEqual(set(cycle["read_errors"]), {"timeout"})
        self.assertGreater(timeouts["count"], 100)
        self.assertGreaterEqual(timeouts["first_sec"], 10)
        self.assertGreaterEqual(timeouts["last_sec"] - timeouts["first_sec"], UP_LIMIT - 5)
        self.assertEqual(cycle["local_networks"], NETWORK_CONTEXT["local_networks"])
        self.assertEqual(cycle["acp_target_addresses"], NETWORK_CONTEXT["acp_target_addresses"])
        self.assertEqual(cycle["context_host"], "10.0.0.2")

    def test_a_device_back_at_its_address_with_another_password_is_counted_as_such(self) -> None:
        device = FakeAcpDevice(kernel_after=40)
        answer = device.get_properties

        def reads(host, *args, **kwargs):
            values = answer(host, *args, **kwargs)
            if device.served_new_boot:
                raise ACPAuthError("ACP command failed with error_code -0x10 (likely wrong AirPort admin password)")
            return values

        device.get_properties = reads
        error, recorder = run_returning(device)

        self.assertEqual(error.code, "reboot_not_finished")
        read_errors = recorder.measurement("reboot_cycle")["read_errors"]
        self.assertGreater(read_errors["auth"]["count"], 0)
        self.assertLess(read_errors["timeout"]["first_sec"], read_errors["auth"]["first_sec"])

    def test_a_successful_wait_records_no_network_context(self) -> None:
        moved, recorder = run_returning(FakeAcpDevice(kernel_after=40))

        self.assertIsNone(moved)
        cycle = recorder.measurement("reboot_cycle")
        self.assertNotIn("local_networks", cycle)
        self.assertEqual(set(cycle["read_errors"]), {"timeout"})

    def test_followed_moves_only_a_moved_connection(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")

        self.assertIs(reboot_service.followed(connection, None), connection)
        self.assertEqual(reboot_service.followed(connection, "root@10.0.0.9"), SshConnection("root@10.0.0.9", "pw", "-o foo"))


if __name__ == "__main__":
    unittest.main()


class AcpdHangTests(unittest.TestCase):
    """Apple's ACPd takes the request, tears itself down and never restarts
    the device: ACP goes quiet as in a reboot, while the old kernel keeps
    running (build/native/README.md, "Apple ACPd"). The
    marker written on the RAM disk before the request outlives only a restart
    that never happened."""

    SSH = SshConnection("root@10.0.0.2", "pw", "")

    def test_a_kernel_that_never_restarted_is_reported_as_broken_acpd(self) -> None:
        for expect_ssh in (True, False):
            with self.subTest(expect_ssh=expect_ssh):
                device = FakeAcpDevice(acpd_hangs=True)
                started = device.now
                error, recorder = run(device, ssh=self.SSH, expect_ssh=expect_ssh)

                # Not "SSH still enabled": the marker shows the same kernel.
                self.assertEqual((error.code, str(error)), ("acpd_broken", reboot_service.ACPD_STOPPED_MESSAGE))
                cycle = recorder.measurement("reboot_cycle")
                self.assertEqual(cycle["result"], "acpd_stopped_without_reboot")
                # Two looks, the first once the marker is past the grace.
                self.assertEqual((cycle["restart_looks"], cycle["restart_look_last"]), (2, "hung"))
                self.assertGreaterEqual(cycle["restart_marker_age_sec"], acpd.RESTART_HANG_SECONDS)
                self.assertEqual(device.ssh_reads, [("mark", False), ("marker", True), ("marker", True)])
                self.assertEqual(cycle["restart_marker"], "written")
                # The user was asked to unplug it once the marker was past the
                # grace, and the wait went on until its usual limit.
                self.assertLess(
                    cycle["acpd_hang_seen_after_sec"],
                    acpd.RESTART_HANG_SECONDS + 2 * reboot_service.HANG_CHECK_INTERVAL_SECONDS,
                )
                self.assertEqual(recorder.stages[-1], "wait_for_reboot_up")
                self.assertEqual([(stage, fields) for _at, stage, fields in recorder.progress],
                                 [("wait_for_reboot_up", hint_state(acpd_hung=True))])
                self.assertIn(reboot_service.UNPLUG_MESSAGE, recorder.messages)
                # The whole limit again from the request to unplug.
                self.assertGreaterEqual(
                    device.now - started, cycle["acpd_hang_seen_after_sec"] + reboot_service.REBOOT_UP_TIMEOUT_SECONDS,
                )
                self.assertEqual(device.calls.count("request"), 1)
                self.assertNotIn("device_came_back_after_reboot", recorder.fields)

    def test_the_marker_is_written_after_the_uptime_read_and_before_the_request(self) -> None:
        device = FakeAcpDevice(acpd_hangs=True)
        mark = device.mark_restart
        seen: list[tuple[int, float | None]] = []

        def recording_mark(connection) -> bool:
            seen.append((device.reads, device.requested_at))
            return mark(connection)

        device.mark_restart = recording_mark
        run(device, ssh=self.SSH)

        # After the one uptime read, before the request.
        self.assertEqual(seen, [(1, None)])

    def test_a_failed_uptime_read_marks_nothing(self) -> None:
        device = unanswered_baseline_device()
        error, _recorder = run(device, ssh=self.SSH)

        self.assertEqual(error.code, "reboot_not_requested")
        # Read once, before a release would be looked for; never written.
        self.assertEqual(device.ssh_reads, [("marker", False)])
        self.assertIsNone(device.marked_at)

    def test_a_refused_request_to_an_acpd_that_stopped_is_the_hang(self) -> None:
        # ACPd went away with the request: it is refused, and ACP stays quiet.
        device = FakeAcpDevice(acpd_hangs=True, request_error=ACPConnectionError("[Errno 61] Connection refused"))
        error, recorder = run(device, ssh=self.SSH)

        self.assertEqual(error.code, "acpd_broken")
        self.assertEqual(recorder.debug["acp_reboot_succeeded"], False)
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "acpd_stopped_without_reboot")

    def test_an_old_kernel_that_stops_within_the_grace_is_never_looked_at(self) -> None:
        # A real restart closes SSH within seconds: no look reaches the device.
        device = FakeAcpDevice(old_ssh_until=acpd.RESTART_HANG_SECONDS - 5, kernel_after=200.0)
        error, recorder = run(device, ssh=self.SSH)

        self.assertIsNone(error)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "success")
        self.assertEqual(cycle["restart_look_last"], "ssh_closed")
        self.assertNotIn(("marker", True), device.ssh_reads)

    def test_an_old_kernel_alive_past_the_grace_gets_the_unplug_advice_and_still_succeeds(self) -> None:
        # Its teardown ran and its sshd still answers: the user is asked to
        # unplug it, and the wait goes on, so a restart that was only slow
        # ends it as any other.
        device = FakeAcpDevice(old_ssh_until=110.0, kernel_after=200.0)
        error, recorder = run(device, ssh=self.SSH)

        self.assertIsNone(error)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual((cycle["result"], cycle["restart_look_last"]), ("success", "hung"))
        self.assertIn("acpd_hang_seen_after_sec", cycle)
        # Asked once the hang was seen, and cleared when the device came back.
        self.assertEqual([(stage, fields) for _at, stage, fields in recorder.progress],
                         [("wait_for_reboot_up", hint_state(acpd_hung=True)), ("wait_for_reboot_up", hint_state())])

    def test_a_hung_device_unplugged_during_the_wait_comes_back_as_a_restart(self) -> None:
        device = FakeAcpDevice(acpd_hangs=True, unplugged_after=180.0)
        error, recorder = run(device, ssh=self.SSH)

        self.assertIsNone(error)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "success")
        # Two looks: once the hang is seen, only the new boot is waited for.
        self.assertEqual((cycle["restart_looks"], cycle["restart_look_last"]), (2, "hung"))
        self.assertLess(cycle["acpd_hang_seen_after_sec"], cycle["reset_seen_after_sec"])
        self.assertEqual(recorder.fields.get("device_came_back_after_reboot"), True)
        self.assertEqual([fields for _at, _stage, fields in recorder.progress], [hint_state(acpd_hung=True), hint_state()])
        # The look opened a shared connection to the old kernel, which the
        # power-off left dead.
        self.assertIn(("10.0.0.2", True), device.ssh_master_closes)

    def test_an_unplug_late_in_the_wait_still_ends_it_as_a_restart(self) -> None:
        # Past the limit counted from when the device went down, but within
        # the one counted again from the request to unplug.
        device = FakeAcpDevice(acpd_hangs=True, unplugged_after=640.0)
        started = device.now
        error, recorder = run(device, ssh=self.SSH)

        self.assertIsNone(error)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "success")
        self.assertGreater(cycle["reset_seen_after_sec"], cycle["down_seen_after_sec"] + reboot_service.REBOOT_UP_TIMEOUT_SECONDS)
        self.assertLess(device.now - started, cycle["acpd_hang_seen_after_sec"] + reboot_service.REBOOT_UP_TIMEOUT_SECONDS)

    def test_a_request_the_device_ignored_keeps_its_marker(self) -> None:
        # The next command finds the marker past the grace beside a healthy
        # ACPd: a request never taken, which blames nothing.
        device = FakeAcpDevice(reboots=False)
        error, recorder = run(device, ssh=self.SSH)

        self.assertEqual(error.code, "reboot_not_started")
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "did_not_go_down")
        self.assertEqual(device.restart_verdict(self.SSH).state, "not_taken")

    def test_a_failed_request_without_waiting_keeps_its_marker(self) -> None:
        device = FakeAcpDevice(request_error=ACPAuthError("wrong password"))
        error, recorder = run(device, wait=False, ssh=self.SSH)

        self.assertEqual(error.code, "auth_failed")
        self.assertEqual(recorder.debug["restart_marker"], "written")
        # Commands right after it wait for a restart; once past the grace,
        # the marker beside a healthy ACPd blames nothing.
        self.assertEqual(device.restart_verdict(self.SSH).state, "restarting")
        device.now += acpd.RESTART_HANG_SECONDS
        self.assertEqual(device.restart_verdict(self.SSH).state, "not_taken")

    def test_the_caller_names_what_the_unplug_finishes(self) -> None:
        device = FakeAcpDevice(acpd_hangs=True)
        error, _recorder = run(device, ssh=self.SSH, work_note="The update starts with it.")

        self.assertEqual(
            (error.code, str(error)), ("acpd_broken", f"{reboot_service.ACPD_STOPPED_MESSAGE} The update starts with it."),
        )

    def test_a_marker_that_could_not_be_written_leaves_the_usual_limit(self) -> None:
        for case, device in (
            ("RAM disk refused it", FakeAcpDevice(acpd_hangs=True, marker_writable=False)),
            ("SSH down before the request", FakeAcpDevice(acpd_hangs=True, ssh_open=False)),
        ):
            with self.subTest(case=case):
                error, recorder = run(device, ssh=self.SSH)

                self.assertEqual(error.code, "reboot_not_finished")
                cycle = recorder.measurement("reboot_cycle")
                self.assertEqual(cycle["result"], "did_not_come_back_up")
                self.assertNotIn("restart_looks", cycle)
                self.assertNotIn("restart_look_last", cycle)
                self.assertEqual(device.ssh_reads, [("mark", False)])
                # Recorded on every wait, so the share of unwritten markers is known.
                self.assertEqual(cycle["restart_marker"], "unwritten")
                self.assertEqual(device.calls.count("request"), 1)

    def test_without_ssh_the_hang_still_ends_at_the_up_limit(self) -> None:
        device = FakeAcpDevice(acpd_hangs=True)
        error, recorder = run(device)

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "did_not_come_back_up")
        self.assertEqual(device.ssh_reads, [])
        self.assertNotIn("restart_looks", recorder.measurement("reboot_cycle"))
        self.assertNotIn("restart_marker", recorder.measurement("reboot_cycle"))

    def test_an_ssh_failure_reading_the_marker_is_not_a_hang(self) -> None:
        device = FakeAcpDevice(acpd_hangs=True)

        def ssh_drops(connection) -> bool:
            raise SshError("Connection reset by peer")

        device.restart_verdict = ssh_drops
        error, recorder = run(device, ssh=self.SSH)

        self.assertEqual(error.code, "reboot_not_finished")
        cycle = recorder.measurement("reboot_cycle")
        self.assertGreater(cycle["restart_looks"], 1)
        self.assertEqual(cycle["restart_look_last"], "ssh_failed")

    def test_a_failed_read_is_looked_at_again(self) -> None:
        # The read shows nothing either way; the next two looks find the hang.
        device = FakeAcpDevice(acpd_hangs=True)
        read = device.restart_verdict
        answers: list[str] = []

        def first_read_fails(connection):
            if not answers:
                answers.append("failed")
                raise SshError("Connection reset by peer")
            answers.append("read")
            return read(connection)

        device.restart_verdict = first_read_fails
        error, recorder = run(device, ssh=self.SSH)

        self.assertEqual(error.code, "acpd_broken")
        self.assertEqual(answers, ["failed", "read", "read"])
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual((cycle["restart_looks"], cycle["restart_look_last"]), (3, "hung"))

    def test_an_acpd_that_still_serves_the_device_is_never_reported_as_a_hang(self) -> None:
        # This computer's reads go unanswered, but ACPd's teardown never ran.
        device = FakeAcpDevice(acpd_hangs=True, teardown_runs=False)
        error, recorder = run(device, ssh=self.SSH)

        self.assertEqual(error.code, "reboot_not_finished")
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual((cycle["result"], cycle["restart_look_last"]), ("did_not_come_back_up", "not_taken"))

    def run_with_held_request(self, *, acts: bool, answers_for: float = 4, ends_at_look: int = 1, stubborn: bool = False):
        """The wait on a device whose ACPd took the request but waits for a
        DHCPv6 release (README F25) that began beside it. Once the release is
        stopped, ACPd answers for `answers_for` seconds, then restarts
        (`acts`) or has dropped the request. `ends_at_look`: the first look
        that finds it stuck."""
        device = FakeAcpDevice(acpd_hangs=True, teardown_runs=False, shutdown_after=0.0)
        self.tries: list[float] = []

        def stop(_connection) -> set[int]:
            self.tries.append(device.now - device.requested_at)
            if len(self.tries) < ends_at_look:
                return set()
            if not stubborn:
                device.acpd_hangs = False
                if acts:
                    device.shutdown_after = self.tries[-1] + answers_for
                    device.kernel_after = device.shutdown_after + 40
                else:
                    device.reboots = False
            return {277}

        with mock.patch("timecapsulesmb.device.dhcp6_release.stop_stuck_release", side_effect=stop):
            error, recorder = run(device, ssh=self.SSH)
        self.assertEqual(device.calls.count("request"), 1)
        return error, recorder, recorder.measurement("reboot_cycle")

    def test_a_release_in_the_requests_way_is_stopped_and_the_restart_goes_on(self) -> None:
        # Without this the wait runs out its ten minutes with file sharing off.
        for answers_for in (4, 12):
            for look in (1, 3):
                with self.subTest(answers_for=answers_for, look=look):
                    error, recorder, cycle = self.run_with_held_request(acts=True, answers_for=answers_for, ends_at_look=look)
                    self.assertIsNone(error)
                    # Said once, at the look that stopped it, and nothing calls
                    # the restart that follows a hang.
                    self.assertEqual(recorder.messages.count(dhcp6_release.STOPPED_STUCK_RELEASE.text), 1)
                    self.assertNotIn(reboot_service.UNPLUG_MESSAGE, recorder.messages)
                    self.assertEqual(len(self.tries), look)
                    self.assertAlmostEqual(cycle["release_stopped_after_sec"], self.tries[-1], delta=2)
                    self.assertLess(cycle["total_wait_duration_sec"], self.tries[-1] + 90)

    def test_a_request_dropped_behind_a_release_ends_as_not_started(self) -> None:
        error, _recorder, cycle = self.run_with_held_request(acts=False)
        self.assertEqual((error.code, cycle["result"]), ("reboot_not_started", "did_not_go_down"))
        # The start limit counts from the stop, when ACPd could first act.
        self.assertGreaterEqual(cycle["total_wait_duration_sec"],
                                cycle["release_stopped_after_sec"] + reboot_service.REBOOT_START_TIMEOUT_SECONDS)
        self.assertLess(cycle["total_wait_duration_sec"], 180)

    def run_with_manager_freed_request(self, at: float, **device_fields: object):
        """The wait when the device's own manager stops the release `at`
        seconds after the request, unless a look did before it: one that began
        with the request is stuck 60 s later. ACPd then restarts the device as
        measured on NetBSD 4: it stops answering 4.3 s later, and the kernel
        ends at 7.5 s."""
        device = FakeAcpDevice(acpd_hangs=True, teardown_runs=False, shutdown_after=0.0)
        read, look = device.get_properties, device.restart_verdict

        def free(after: float) -> None:
            device.teardown_runs, device.shutdown_after = True, after + 4.3
            device.acpd_hangs, device.old_ssh_until, device.kernel_after = False, after + 7.5, after + 54
            for name, value in device_fields.items():
                setattr(device, name, value)

        def freed_by_now() -> None:
            if device.requested_at is not None and device.now - device.requested_at >= at and not device.teardown_runs:
                free(at)

        def stop(_connection) -> set[int]:
            after = device.now - device.requested_at
            if device.teardown_runs or after < dhcp6_release.RELEASE_STUCK_SECONDS:
                return set()
            free(after)
            return {277}

        def reads(*args, **kwargs):
            freed_by_now()
            return read(*args, **kwargs)

        def looks(connection):
            freed_by_now()
            return look(connection)

        device.restart_verdict = looks
        with mock.patch.object(device, "get_properties", reads), \
                mock.patch("timecapsulesmb.device.dhcp6_release.stop_stuck_release", side_effect=stop):
            error, recorder = run(device, ssh=self.SSH)
        return error, recorder, recorder.measurement("reboot_cycle")

    def test_a_restart_the_manager_freed_is_never_taken_for_a_hang(self) -> None:
        # A look can fall into ACPd's teardown, beside a marker over a minute old.
        for tenths in range(500, 960, 5):
            with self.subTest(at=tenths / 10):
                error, recorder, cycle = self.run_with_manager_freed_request(tenths / 10)
                self.assertIsNone(error)
                self.assertNotIn(reboot_service.UNPLUG_MESSAGE, recorder.messages)
                self.assertNotIn("acpd_hang_seen_after_sec", cycle)

    def test_a_restart_that_hangs_after_it_was_freed_is_still_reported(self) -> None:
        # ACPd tears itself down and the old kernel stays: the next look says so.
        error, recorder, cycle = self.run_with_manager_freed_request(55, acpd_hangs=True, old_ssh_until=None)
        self.assertEqual(error.code, "acpd_broken")
        self.assertEqual(recorder.messages.count(reboot_service.UNPLUG_MESSAGE), 1)
        self.assertLess(cycle["acpd_hang_seen_after_sec"],
                        reboot_service.HANG_CHECK_AFTER_REQUEST_SECONDS + 2 * reboot_service.HANG_CHECK_INTERVAL_SECONDS)

    def test_a_release_that_cannot_be_stopped_is_tried_once(self) -> None:
        error, recorder, cycle = self.run_with_held_request(acts=True, stubborn=True)
        self.assertEqual(error.code, "reboot_not_finished")
        self.assertEqual(len(self.tries), 1)
        self.assertEqual(recorder.messages.count(dhcp6_release.STOPPED_STUCK_RELEASE.text), 1)
        self.assertGreater(cycle["restart_looks"], 1)
        self.assertEqual(cycle["restart_look_last"], "not_taken")

    def test_nothing_is_stopped_while_a_restart_runs_or_hangs(self) -> None:
        for name, device in (
            ("a restart that goes well", FakeAcpDevice()),
            ("a slow teardown with SSH up", FakeAcpDevice(old_ssh_until=100.0, kernel_after=120.0)),
            ("a hang", FakeAcpDevice(acpd_hangs=True)),
            ("a request ignored by an ACPd that answers", FakeAcpDevice(reboots=False)),
        ):
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.device.dhcp6_release.stop_stuck_release", return_value={277}) as stop:
                run(device, ssh=self.SSH)
                stop.assert_not_called()

    def test_a_device_whose_ssh_is_down_is_not_asked(self) -> None:
        # A slow real reboot: the old sshd is gone and the new kernel is minutes away.
        device = FakeAcpDevice(kernel_after=480.0)
        error, recorder = run(device, ssh=self.SSH)

        self.assertIsNone(error)
        cycle = recorder.measurement("reboot_cycle")
        self.assertGreater(cycle["restart_looks"], 1)
        self.assertEqual(cycle["restart_look_last"], "ssh_closed")
        self.assertNotIn(("marker", True), device.ssh_reads)
        # No look reached sshd, so no connection was opened to close again.
        self.assertEqual(device.ssh_master_closes, [("10.0.0.2", False)])

    def test_a_slow_real_reboot_is_never_reported_as_a_hang(self) -> None:
        # The new kernel takes 8 minutes, and its sshd answers before its ACPd:
        # its RAM disk has no marker.
        device = FakeAcpDevice(kernel_after=480.0, acp_up_after_boot=60.0, ssh_up_after_boot=10.0)
        error, recorder = run(device, ssh=self.SSH)

        self.assertIsNone(error)
        self.assertEqual(recorder.measurement("reboot_cycle")["result"], "success")
        self.assertIn(("marker", True), device.ssh_reads)
        # The new kernel's RAM disk has no marker.
        self.assertEqual(recorder.measurement("reboot_cycle")["restart_look_last"], "none")

    def test_a_successful_wait_records_the_marker(self) -> None:
        moved, recorder = run_returning(FakeAcpDevice(), ssh=self.SSH)

        self.assertIsNone(moved)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual((cycle["result"], cycle["restart_marker"]), ("success", "written"))

    def test_a_reboot_without_waiting_still_marks_it(self) -> None:
        for ssh, reads, debug in ((self.SSH, [("marker", False), ("mark", False)], {"restart_marker": "written"}), (None, [], {})):
            with self.subTest(ssh=ssh):
                device = FakeAcpDevice()
                error, recorder = run(device, wait=False, ssh=ssh)

                self.assertIsNone(error)
                self.assertEqual(device.ssh_reads, reads)
                self.assertEqual(device.calls, ["request"])
                self.assertEqual({key: recorder.debug[key] for key in debug}, debug)
                if not debug:
                    self.assertNotIn("restart_marker", recorder.debug)


HOTSPOT = ("172.20.10.0/28",)


class ClientLeftNetworkTests(unittest.TestCase):
    """macOS can join another known network (a neighbour's Wi-Fi, an iPhone's
    hotspot) while the device's restart drops its link, and stay there: the
    wait then hears nothing until its limit, through no fault of the device."""

    def wait(self, device: FakeAcpDevice, target: str = "root@10.0.0.2", **kwargs):
        recorder = RecordingCallbacks()
        recorder.clock = device.monotonic
        start = device.now
        with device.patched():
            try:
                reboot_device(target, "pw", wait=True, callbacks=recorder.callbacks(), **kwargs)
                error = None
            except RebootFlowError as exc:
                error = exc
        return error, recorder, start

    def test_a_mac_that_never_comes_back_ends_with_its_own_code_and_a_hint_after_three_minutes(self) -> None:
        device = FakeAcpDevice(mac_network_changes=((20, HOTSPOT),))
        error, recorder, start = self.wait(device, wifi_name="Apple Network 619b7d")

        self.assertEqual((error.code, error.result), ("client_left_network", "client_left_network"))
        self.assertIn("172.20.10.0/28 (an iPhone's Personal Hotspot)", error.message)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "client_left_network")
        self.assertTrue(cycle["client_watched"])
        self.assertTrue(cycle["client_hinted"])
        self.assertGreaterEqual(cycle["client_left_after_sec"], 20)
        self.assertNotIn("client_rejoined_after_sec", cycle)
        # One hint, no sooner than three minutes after the device went down,
        # naming the device's Wi-Fi in the app and the CLI.
        self.assertEqual(len(recorder.progress), 1)
        at, stage, fields = recorder.progress[0]
        self.assertEqual((stage, fields), ("wait_for_reboot_up", hint_state(client_away=True, network_name="Apple Network 619b7d")))
        self.assertGreaterEqual(at - start, cycle["down_seen_after_sec"] + reboot_service.CLIENT_AWAY_HINT_AFTER_DOWN_SECONDS)
        hint = [message for message in recorder.messages if " left the device's network and is now on " in message]
        self.assertEqual(len(hint), 1)
        self.assertIn("“Apple Network 619b7d”", hint[0])
        self.assertIn("172.20.10.0/28 (an iPhone's Personal Hotspot)", hint[0])

    def test_a_mac_back_before_three_minutes_gets_no_hint(self) -> None:
        # Most Macs are back within about 70 s: telemetry still records the leave.
        device = FakeAcpDevice(mac_network_changes=((20, HOTSPOT), (120, ("10.0.0.0/24",))))
        error, recorder, _start = self.wait(device)

        self.assertIsNone(error)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "success")
        self.assertGreaterEqual(cycle["client_left_after_sec"], 20)
        self.assertGreaterEqual(cycle["client_rejoined_after_sec"], 120)
        self.assertNotIn("client_hinted", cycle)
        self.assertEqual(recorder.progress, [])

    def test_the_hint_clears_when_the_mac_comes_back(self) -> None:
        for back in (300, reboot_service.REBOOT_UP_TIMEOUT_SECONDS - 60):
            with self.subTest(back=back):
                device = FakeAcpDevice(mac_network_changes=((20, HOTSPOT), (back, ("10.0.0.0/24",))))
                error, recorder, _start = self.wait(device)

                self.assertIsNone(error)
                self.assertEqual([fields["client_away"] for _at, _stage, fields in recorder.progress], [True, False])
                self.assertIn(reboot_service.client_back_message(), recorder.messages)
                self.assertEqual(recorder.measurement("reboot_cycle")["result"], "success")
                self.assertEqual(recorder.measurement("reboot_cycle")["client_leaves"], 1)

    def test_each_leave_is_counted_so_the_first_and_last_times_are_not_read_as_one(self) -> None:
        # Left, back, left again: the first-left and last-rejoined times span
        # both, and the count says so.
        device = FakeAcpDevice(
            kernel_after=10_000.0,
            mac_network_changes=((20, HOTSPOT), (60, ("10.0.0.0/24",)), (100, HOTSPOT), (300, ("10.0.0.0/24",))),
        )
        _error, recorder, _start = self.wait(device)

        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["client_leaves"], 2)
        self.assertLess(cycle["client_left_after_sec"], 60)
        self.assertGreaterEqual(cycle["client_rejoined_after_sec"], 300)

    def test_a_mac_back_on_the_network_while_the_device_stays_down_keeps_the_old_ending(self) -> None:
        # The Mac rejoined, so it would have seen the device: the device is the problem.
        device = FakeAcpDevice(kernel_after=10_000.0, mac_network_changes=((20, HOTSPOT), (300, ("10.0.0.0/24",))))
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "reboot_not_finished")
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "did_not_come_back_up")
        self.assertGreaterEqual(cycle["client_rejoined_after_sec"], 300)

    def test_a_device_reached_through_a_router_is_never_watched(self) -> None:
        # This Mac's own networks say nothing about reaching it.
        device = FakeAcpDevice(
            mac_networks_before=("192.168.9.0/24",), kernel_after=10_000.0,
            mac_network_changes=((20, HOTSPOT),),
        )
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "reboot_not_finished")
        cycle = recorder.measurement("reboot_cycle")
        self.assertFalse(cycle["client_watched"])
        self.assertNotIn("client_left_after_sec", cycle)
        self.assertEqual(recorder.progress, [])

    def test_no_address_or_nothing_to_compare_is_not_a_leave(self) -> None:
        # A restart drops the link: no address, a link-local one only, or
        # another family only is the usual wait, not this Mac on another network.
        for networks in ((), ("169.254.0.0/16",), ("2001:db8:1::/64",)):
            with self.subTest(networks=networks):
                device = FakeAcpDevice(kernel_after=10_000.0, mac_network_changes=((20, networks),))
                error, recorder, _start = self.wait(device)

                self.assertEqual(error.code, "reboot_not_finished")
                self.assertNotIn("client_left_after_sec", recorder.measurement("reboot_cycle"))
                self.assertNotIn(hint_state(client_away=True), [
                    fields for _at, _stage, fields in recorder.progress
                ])

    def test_one_interface_still_on_the_devices_network_is_not_a_leave(self) -> None:
        device = FakeAcpDevice(
            mac_networks_before=("10.0.0.0/24", "192.168.5.0/24"),
            mac_network_changes=((20, ("10.0.0.0/24", "172.20.10.0/28")),),
        )
        error, recorder, _start = self.wait(device)

        self.assertIsNone(error)
        self.assertNotIn("client_left_after_sec", recorder.measurement("reboot_cycle"))

    def test_a_mac_left_only_on_a_network_it_already_had_is_not_a_leave(self) -> None:
        # On the device's Ethernet and on another Wi-Fi network: the restart
        # drops the Ethernet link, and it comes back with the device.
        device = FakeAcpDevice(
            mac_networks_before=("10.0.0.0/24", "192.168.5.0/24"), kernel_after=10_000.0,
            mac_network_changes=((20, ("192.168.5.0/24",)),),
        )
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "reboot_not_finished")
        cycle = recorder.measurement("reboot_cycle")
        self.assertTrue(cycle["client_watched"])
        self.assertNotIn("client_left_after_sec", cycle)
        self.assertEqual(recorder.progress, [])

    def test_a_new_network_beside_one_it_already_had_is_a_leave_named_by_the_new_one(self) -> None:
        device = FakeAcpDevice(
            mac_networks_before=("10.0.0.0/24", "192.168.5.0/24"),
            mac_network_changes=((20, ("192.168.5.0/24", "172.20.10.0/28")),),
        )
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "client_left_network")
        self.assertIn("172.20.10.0/28", error.message)
        self.assertNotIn("192.168.5.0/24", error.message)
        self.assertEqual(recorder.measurement("reboot_cycle")["client_leaves"], 1)

    def test_a_hostname_target_is_resolved_once_before_the_request(self) -> None:
        # A .local name does not resolve while the device is down.
        import ipaddress

        device = FakeAcpDevice()
        with mock.patch("timecapsulesmb.checks.home.host_networks", return_value=[ipaddress.ip_network("10.0.0.2/32")]) as resolve:
            error, recorder, _start = self.wait(device, target="root@office.local")

        self.assertIsNone(error)
        resolve.assert_called_once_with("office.local")
        self.assertTrue(recorder.measurement("reboot_cycle")["client_watched"])

    def test_the_acpd_hang_check_does_not_fire_while_the_mac_is_away(self) -> None:
        # SSH to the device reads as closed from another network: a real
        # restart is never taken for ACPd's hang.
        device = FakeAcpDevice(mac_network_changes=((20, HOTSPOT), (400, ("10.0.0.0/24",))))
        ssh = SshConnection("root@10.0.0.2", "pw", "")
        error, recorder, _start = self.wait(device, ssh=ssh)

        self.assertIsNone(error)
        cycle = recorder.measurement("reboot_cycle")
        # A look over SSH on the wrong network could reach another router.
        self.assertGreaterEqual(cycle["client_leaves"], 1)
        self.assertNotIn("restart_looks", cycle)
        self.assertNotIn("acpd_hang_seen_after_sec", cycle)
        self.assertFalse(any(fields.get("acpd_hung") for _at, _stage, fields in recorder.progress))

    def test_a_mac_that_leaves_after_the_unplug_advice_keeps_it(self) -> None:
        # Unplugging a device that is this Mac's Wi-Fi sends the Mac to
        # another network: its hint says the device still needs the unplug.
        device = FakeAcpDevice(
            acpd_hangs=True, unplugged_after=300.0, mac_network_changes=((90, HOTSPOT), (420, ("10.0.0.0/24",))),
        )
        error, recorder, _start = self.wait(device, ssh=SshConnection("root@10.0.0.2", "pw", ""))

        self.assertIsNone(error)
        hints = [fields for _at, stage, fields in recorder.progress if stage == "wait_for_reboot_up"]
        self.assertEqual(hints[0], hint_state(acpd_hung=True))
        self.assertEqual(hints[1], hint_state(client_away=True, acpd_hung=True))

    def test_whether_the_device_is_this_macs_router_is_recorded_on_success(self) -> None:
        # Telemetry weighs how often a router-mode restart loses the Mac. It is
        # read before the request: a router-mode device's restart takes the
        # route away.
        for gateway, expected in (("10.0.0.2", True), ("10.0.0.1", False), (None, None)):
            with self.subTest(gateway=gateway):
                device = FakeAcpDevice(mac_gateway=gateway)
                recorder = RecordingCallbacks()
                with device.patched():
                    reboot_device("root@10.0.0.2", "pw", wait=True, callbacks=recorder.callbacks())

                # Read before the request, and around the last look at port 22,
                # whose answer counts only on the device's network.
                self.assertTrue(all(at >= device.kernel_after for at in device.router_reads), device.router_reads)
                self.assertLessEqual(len(device.router_reads), 6)
                self.assertEqual(recorder.measurement("reboot_cycle").get("device_is_gateway"), expected)

    def test_without_a_wifi_name_the_hint_names_the_devices_network(self) -> None:
        device = FakeAcpDevice(mac_network_changes=((20, ("192.168.50.0/24",)),))
        error, recorder, _start = self.wait(device)

        self.assertEqual(recorder.progress[0][2], hint_state(client_away=True))
        hint = next(message for message in recorder.messages if " left the device's network" in message)
        self.assertIn("Reconnect it to the device's network;", hint)
        self.assertIn("192.168.50.0/24", hint)
        # The ending's message reaches telemetry: never a Wi-Fi name.
        self.assertNotIn("“", error.message)



def hint_state(**shown: object) -> dict[str, object]:
    """A restart wait's progress event: every hint's state, as the app reads
    the latest event alone (services.reboot._wait's hints)."""
    return {
        "client_away": False, "network_name": "", "acpd_hung": False, "restart_stuck": False, "client_offline": False,
        **shown,
    }


ROUTER = "aa:bb:cc:00:00:01"
OTHER_ROUTER = "aa:bb:cc:00:00:02"
STUCK_AFTER = reboot_service.RESTART_STUCK_AFTER_DOWN_SECONDS


def stuck_device(**kwargs) -> FakeAcpDevice:
    """A device that took the request, went off the network and never starts
    again until it is unplugged (unplugged_after): ACP and SSH stay silent."""
    kwargs.setdefault("mac_router", ROUTER)
    kwargs.setdefault("old_ssh_until", 10.0)
    return FakeAcpDevice(acpd_hangs=True, **kwargs)


class RestartStuckTests(unittest.TestCase):
    """A device that stays silent long after it went down, while this Mac is
    still on its network (the same router toward it), may have stopped partway
    through the restart: the wait asks for an unplug and goes on."""

    def wait(self, device: FakeAcpDevice, **kwargs):
        recorder = RecordingCallbacks()
        recorder.clock = device.monotonic
        start = device.now
        with device.patched():
            try:
                reboot_device("root@10.0.0.2", "pw", wait=True, callbacks=recorder.callbacks(), **kwargs)
                error = None
            except RebootFlowError as exc:
                error = exc
        return error, recorder, start

    @staticmethod
    def hints(recorder: RecordingCallbacks) -> list[dict[str, object]]:
        return [fields for _at, stage, fields in recorder.progress if stage == "wait_for_reboot_up"]

    def test_silent_on_the_same_network_asks_for_an_unplug_then_ends_with_its_own_code(self) -> None:
        device = stuck_device()
        error, recorder, start = self.wait(device)

        self.assertEqual((error.code, error.result), ("restart_stuck", "restart_stuck"))
        self.assertEqual(error.message, restart_stuck_message())
        # Silence is all it saw: the device may be stuck, or back at a new
        # address that only Bonjour could have shown (services.locate). The
        # message states that, and the steps (app.recovery) say what to do.
        self.assertIn("may have stopped partway through the restart", error.message)
        self.assertIn("If the network blocks Bonjour, it may instead be back at a new address.", error.message)
        self.assertNotIn("nplug", error.message)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "restart_stuck")
        down = cycle["down_seen_after_sec"]
        stuck = cycle["stuck_hint_after_sec"]
        # Not before the threshold, and within one poll and a router read of it.
        self.assertGreaterEqual(stuck - down, STUCK_AFTER)
        self.assertLess(stuck - down, STUCK_AFTER + 2 * reboot_service.REBOOT_POLL_SECONDS)
        self.assertEqual(cycle["stuck_hint_place"], "same")
        # The whole limit again after the hint, for the unplug and the start-up.
        self.assertGreaterEqual(device.now - start, stuck + UP_LIMIT)
        self.assertEqual(self.hints(recorder), [hint_state(restart_stuck=True)])
        unplug_lines = [m for m in recorder.messages if "nplug" in m]
        self.assertEqual(unplug_lines, [RESTART_STUCK_HINT])
        # The same silence in the hint: the unplug is only something to try,
        # and the device may instead be back at an address Bonjour did not show.
        self.assertIn("Try unplugging the device, waiting 10 seconds and plugging it back in", unplug_lines[0])
        self.assertIn("If the network blocks Bonjour, the device may be at a new address instead.", unplug_lines[0])
        self.assertNotIn("Unplug the device", unplug_lines[0])
        # Telemetry carries the routers that decided it.
        self.assertEqual(cycle["routers_before"], [{"interface": "en0", "ip": "10.0.0.1", "mac": ROUTER}])
        self.assertEqual((cycle["client_place"], cycle["place_evidence"]), ("same", "router"))
        self.assertEqual((cycle["router_mac_before"], cycle["router_mac_now"]), (ROUTER, ROUTER))

    def test_an_unplug_after_the_hint_finishes_the_wait(self) -> None:
        device = stuck_device(unplugged_after=STUCK_AFTER + 120.0)
        error, recorder, _start = self.wait(device)

        self.assertIsNone(error)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "success")
        self.assertIn("stuck_hint_after_sec", cycle)
        self.assertEqual(
            self.hints(recorder), [hint_state(restart_stuck=True), hint_state()],
        )

    def test_a_restart_back_before_the_threshold_never_hints(self) -> None:
        device = FakeAcpDevice(kernel_after=STUCK_AFTER - 60.0, mac_router=ROUTER)
        error, recorder, _start = self.wait(device)

        self.assertIsNone(error)
        self.assertNotIn("stuck_hint_after_sec", recorder.measurement("reboot_cycle"))
        self.assertEqual(self.hints(recorder), [])

    def test_without_a_readable_router_the_ending_only_conditionally_asks_for_an_unplug(self) -> None:
        # Another Wi-Fi with the same addresses looks the same as this one:
        # only the router would tell them apart.
        device = stuck_device(mac_router=None)
        error, recorder, _start = self.wait(device, wifi_name="Home")

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertTrue(error.message.endswith(unplug_if_on_network_note("Home")))
        self.assertEqual(self.hints(recorder), [])
        self.assertEqual(recorder.measurement("reboot_cycle")["client_place"], "unknown")

    def test_another_router_on_the_same_addresses_is_another_network(self) -> None:
        device = stuck_device(mac_router_changes=((20.0, OTHER_ROUTER),))
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "client_left_network")
        self.assertIn("is on another network and did not come back", error.message)
        cycle = recorder.measurement("reboot_cycle")
        self.assertNotIn("stuck_hint_after_sec", cycle)
        self.assertEqual(cycle["router_mac_away"], OTHER_ROUTER)
        self.assertEqual((cycle["client_place"], cycle["place_evidence"]), ("moved", "router"))
        self.assertIn(hint_state(client_away=True), self.hints(recorder))
        hint = next(m for m in recorder.messages if " left the device's network" in m)
        self.assertIn("is now on another network.", hint)

    def test_one_reading_of_another_router_is_not_a_leave(self) -> None:
        # A roam can show another router for a moment; two readings in a row decide.
        device = stuck_device(mac_router_changes=((190.0, OTHER_ROUTER), (200.0, ROUTER)))
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "restart_stuck")
        self.assertNotIn("client_left_after_sec", recorder.measurement("reboot_cycle"))

    def test_an_unreadable_router_mid_wait_is_not_a_leave(self) -> None:
        device = stuck_device(mac_router_changes=((20.0, None),))
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertNotIn("client_left_after_sec", recorder.measurement("reboot_cycle"))
        self.assertEqual(recorder.measurement("reboot_cycle")["client_place"], "unknown")

    def test_acp_refused_all_along_is_an_acpd_hang_not_a_stuck_restart(self) -> None:
        # A refused port is a host that is up: never the stuck hint. Refused
        # for six minutes, the kernel is up with ACPd gone, the hang, and the
        # wait asks for the unplug as the marker look would.
        device = stuck_device(down_read_error="Connection refused")
        error, recorder, _start = self.wait(device, up_timeout_message="Timed out waiting for SSH after reboot.")

        self.assertEqual(error.code, "acpd_broken")
        self.assertEqual(self.hints(recorder), [hint_state(acpd_hung=True)])
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["acpd_hang_evidence"], "acp_refused")
        self.assertNotIn("stuck_hint_after_sec", cycle)
        # Inferred, not seen: the words say what was seen, never "Apple ACPd
        # is broken", which telemetry files as the known firmware bug.
        self.assertEqual(error.message, reboot_service.ACPD_REFUSED_MESSAGE)
        self.assertIn(reboot_service.ACPD_REFUSED_UNPLUG_MESSAGE, recorder.messages)
        self.assertNotIn(reboot_service.UNPLUG_MESSAGE, recorder.messages)

    def test_an_inferred_hang_keeps_what_the_caller_adds(self) -> None:
        # Deploy says what the hang means for the install.
        device = stuck_device(down_read_error="Connection refused")
        error, _recorder, _start = self.wait(device, work_note=UPDATE_STARTS_NOTE)

        self.assertEqual((error.code, error.message),
                         ("acpd_broken", f"{reboot_service.ACPD_REFUSED_MESSAGE} {UPDATE_STARTS_NOTE}"))

    def test_reads_this_mac_turned_down_are_not_a_stuck_device(self) -> None:
        # Local Network access, or a security app, fails every read at once
        # while the device is up: no unplug, not even a conditional one. The
        # user must still learn that the update is installed.
        for connection in (SshConnection("root@10.0.0.2", "pw", ""), None):
            device = stuck_device(down_read_error=TURNED_DOWN, ssh_port_error=TURNED_DOWN)
            with self.subTest(ssh=connection is not None):
                error, recorder, _start = self.wait(device, ssh=connection, work_note=UPDATE_STARTS_NOTE)

                self.assertEqual((error.code, error.result), ("acp_no_route", "local_network_blocked"))
                self.assertEqual(error.message, f"This {COMPUTER} did not let tcapsule connect to 10.0.0.2. {UPDATE_STARTS_NOTE}")
                self.assertIn("without looking for the device", error.detail)
                self.assertEqual(self.hints(recorder), [])
                self.assertFalse([line for line in [*recorder.messages, str(error)] if "nplug" in line])

    def test_no_route_after_looking_for_the_device_is_a_silent_device(self) -> None:
        # A Mac that looked for the device and got no reply reports no route
        # too, as Linux does for a host gone from its link.
        for no_route in ("[Errno 65] No route to host", "[Errno 113] No route to host"):
            with self.subTest(no_route=no_route):
                error, recorder, _start = self.wait(stuck_device(down_read_error=no_route, ssh_port_error=no_route))

                self.assertEqual(error.code, "restart_stuck")
                self.assertEqual(self.hints(recorder)[0], hint_state(restart_stuck=True))

    def test_a_stray_unclear_read_keeps_the_unplug_request(self) -> None:
        # A device that stopped partway (9b5781b4) gives host down with now
        # and then one no route; a firewall can refuse one read. Neither is an
        # answer: the request stays up, even for a stray read just before the
        # limit.
        down, no_route = "[Errno 64] Host is down", "[Errno 65] No route to host"
        refused_here = "[Errno 1] Operation not permitted"
        limit = STUCK_AFTER + reboot_service.REBOOT_UP_TIMEOUT_SECONDS
        device = stuck_device(down_read_error=down, ssh_port_error=down, down_read_error_changes=(
            (236.0, no_route), (241.0, down), (541.0, no_route), (546.0, down),
            (limit - 15.0, refused_here), (limit - 10.0, down),
        ))
        error, recorder, _start = self.wait(device)

        cycle = recorder.measurement("reboot_cycle")
        # One read in each window, so the case exercises what it names.
        self.assertEqual((cycle["read_errors"]["no_route"]["count"], cycle["read_errors"]["not_permitted"]["count"]),
                         (2, 1))
        self.assertEqual(self.hints(recorder), [hint_state(restart_stuck=True)])
        self.assertNotIn("stuck_hint_cleared_after_sec", cycle)
        self.assertNotIn(reboot_service.RESTART_STUCK_WITHDRAWN_MESSAGE, recorder.messages)
        self.assertEqual(error.code, "restart_stuck")

    def test_unclear_reads_in_a_row_take_the_unplug_request_back(self) -> None:
        # Reads that keep failing in a way that says nothing about the device
        # (a firewall that starts refusing) no longer show it silent: the
        # request goes, and comes back once reads find nothing again, as many
        # in a row as made it silent at first.
        down = "[Errno 64] Host is down"
        device = stuck_device(down_read_error=down, ssh_port_error=down, down_read_error_changes=(
            (STUCK_AFTER + 30.0, "[Errno 1] Operation not permitted"), (STUCK_AFTER + 45.0, down),
        ))
        error, recorder, _start = self.wait(device)

        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["read_errors"]["not_permitted"]["count"], reboot_service.STUCK_QUIET_READS)
        self.assertEqual(
            self.hints(recorder), [hint_state(restart_stuck=True), hint_state(), hint_state(restart_stuck=True)],
        )
        self.assertIn(reboot_service.RESTART_STUCK_WITHDRAWN_MESSAGE, recorder.messages)
        self.assertEqual(error.code, "restart_stuck")

    def test_an_answering_ssh_port_is_not_a_stuck_device(self) -> None:
        # A new boot whose ACPd quit at once, or an old kernel whose sshd still
        # takes connections: the device is up, so it did not go off the network.
        for name, device in (
            ("open", stuck_device(old_ssh_until=10_000.0)),
            ("refused", stuck_device(ssh_port_error="Connection refused")),
        ):
            with self.subTest(name):
                error, recorder, _start = self.wait(device, up_timeout_message="Timed out waiting for SSH after reboot.")
                self.assertEqual((error.code, error.message), ("reboot_not_finished", "Timed out waiting for SSH after reboot."))
                self.assertEqual(self.hints(recorder), [])
                self.assertEqual(recorder.measurement("reboot_cycle")["stuck_ssh_port"], name)

    def test_a_host_that_is_down_counts_as_silent(self) -> None:
        device = stuck_device(down_read_error="[Errno 64] Host is down")
        error, _recorder, _start = self.wait(device)

        self.assertEqual(error.code, "restart_stuck")

    def test_a_mac_left_without_a_network_gets_a_conditional_hint(self) -> None:
        # A Mac on the device's own Wi-Fi has no network while the device is
        # off; one that lost its Wi-Fi for another reason looks the same.
        device = stuck_device(mac_network_changes=((20.0, ()),))
        error, recorder, _start = self.wait(device, wifi_name="Home")

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertEqual(
            self.hints(recorder), [hint_state(network_name="Home", restart_stuck=True, client_offline=True)],
        )
        self.assertIn(restart_stuck_offline_hint("Home"), recorder.messages)
        # A Mac on one of the device's LAN ports loses its link the same way.
        self.assertIn(
            "If it reached the network through the device (its Wi-Fi network \u201cHome\u201d or one of its LAN ports), "
            "unplug the device",
            restart_stuck_offline_hint("Home"),
        )
        self.assertEqual(recorder.measurement("reboot_cycle")["stuck_hint_place"], "offline")

    def test_a_router_mode_device_that_takes_the_router_away_is_silent_on_the_same_network(self) -> None:
        # The device is this Mac's router: while it is down there is none toward
        # it, and a Mac that stayed has no other.
        device = stuck_device(mac_gateway="10.0.0.2", mac_router_changes=((15.0, None),))
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "restart_stuck")
        self.assertTrue(recorder.measurement("reboot_cycle")["device_is_gateway"])

    def test_the_routers_are_read_at_most_every_fifteen_seconds(self) -> None:
        device = stuck_device()
        _error, recorder, _start = self.wait(device)

        cycle = recorder.measurement("reboot_cycle")
        stuck = cycle["stuck_hint_after_sec"]
        # The readings while the device is down, before the hint and the
        # ending's own. Both clocks start at request dispatch.
        periodic = [at for at in device.router_reads if at < stuck]
        self.assertTrue(periodic)
        self.assertGreaterEqual(periodic[0], cycle["down_seen_after_sec"] + reboot_service.CLIENT_AWAY_HINT_AFTER_DOWN_SECONDS)
        gaps = [later - earlier for earlier, later in zip(periodic, periodic[1:])]
        self.assertTrue(all(gap >= reboot_service.PLACE_READ_INTERVAL_SECONDS for gap in gaps), gaps)

    def test_a_device_reached_through_a_router_is_not_judged(self) -> None:
        # This Mac's own networks say nothing about a device it reaches through
        # a router (another subnet, a VPN).
        device = stuck_device(mac_networks_before=("192.168.9.0/24",))
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertEqual(self.hints(recorder), [])
        self.assertNotIn("client_place", recorder.measurement("reboot_cycle"))

    def test_the_enable_ssh_restart_keeps_the_stuck_code(self) -> None:
        # Configure and set-ssh convert only reboot_not_finished.
        device = stuck_device()
        recorder = RecordingCallbacks()
        with device.patched(), self.assertRaises(RebootFlowError) as caught:
            reboot_service.reboot_to_enable_ssh("root@10.0.0.2", "pw", wait=True, callbacks=recorder.callbacks())

        self.assertEqual(caught.exception.code, "restart_stuck")

    def test_a_saved_name_that_stops_resolving_counts_as_silent(self) -> None:
        # A device saved by its .local name: once it is off nothing answers
        # for the name, and every read fails the lookup.
        device = stuck_device(down_read_error="[Errno 8] nodename nor servname provided, or not known")
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "restart_stuck")
        self.assertEqual(self.hints(recorder)[0], hint_state(restart_stuck=True))

    def test_with_an_unreadable_router_the_routers_are_still_read_every_fifteen_seconds(self) -> None:
        # No verdict to give, so the hint never shows: the check must not read
        # the routers on every poll meanwhile.
        device = stuck_device(mac_router=None, mac_gateway="10.0.0.1")
        error, _recorder, _start = self.wait(device)

        self.assertEqual(error.code, "reboot_not_finished")
        reads = [at for at in device.router_reads]
        gaps = [later - earlier for earlier, later in zip(reads, reads[1:-1])]
        self.assertTrue(gaps)
        self.assertTrue(all(gap >= reboot_service.PLACE_READ_INTERVAL_SECONDS for gap in gaps), gaps)

    def test_a_device_that_answers_after_the_hint_does_not_end_as_stuck(self) -> None:
        # Unplugged and back on a new boot whose ACPd refuses: it came back,
        # so not "did not come back on this network". The stuck hint goes at
        # the first refusal, as an unplug then would interrupt a device that is
        # starting up; six minutes of refusals are ACPd that never came up.
        device = stuck_device(down_read_error_changes=((STUCK_AFTER + 120.0, "Connection refused"),))
        error, recorder, _start = self.wait(device, up_timeout_message="Timed out waiting for SSH after reboot.")

        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(error.code, "acpd_broken")
        self.assertEqual(
            self.hints(recorder), [hint_state(restart_stuck=True), hint_state(), hint_state(acpd_hung=True)],
        )
        self.assertGreater(cycle["stuck_hint_cleared_after_sec"], cycle["stuck_hint_after_sec"])
        self.assertGreaterEqual(
            cycle["acpd_hang_seen_after_sec"] - cycle["stuck_hint_cleared_after_sec"], STUCK_AFTER,
        )
        # The CLI says each change: its last line would otherwise still ask for an unplug.
        unplug_lines = [m for m in recorder.messages if "nplug" in m or "plugged in" in m]
        self.assertEqual(
            unplug_lines,
            [RESTART_STUCK_HINT, reboot_service.RESTART_STUCK_WITHDRAWN_MESSAGE, reboot_service.ACPD_REFUSED_UNPLUG_MESSAGE],
        )

    def test_withdrawing_the_stuck_hint_keeps_the_away_hint(self) -> None:
        # The stuck hint shows, then this Mac roams to another network with
        # the same addresses, where some other host holds the device's address
        # and refuses ACP. The refusal withdraws the stuck hint; the event that
        # says so still carries the away hint, which the app shows on its own.
        device = stuck_device(
            mac_router_changes=((STUCK_AFTER + 30.0, OTHER_ROUTER),),
            down_read_error_changes=((STUCK_AFTER + 120.0, "Connection refused"),),
        )
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "client_left_network")
        hints = self.hints(recorder)
        self.assertEqual(
            hints, [hint_state(restart_stuck=True), hint_state(client_away=True, restart_stuck=True),
                    hint_state(client_away=True)],
        )
        # That host's refusals say nothing about ACPd on the device.
        self.assertNotIn("acpd_hang_evidence", recorder.measurement("reboot_cycle"))

    def test_a_device_that_keeps_answering_and_falling_silent_ends_the_terminal_lines_with_one_that_stays_true(self) -> None:
        # Refused and silent in turns, a minute each: the app's progress line
        # follows every turn. A terminal prints each change until the second
        # withdrawal, then one line that holds whichever way the device turns,
        # so neither a flood nor a last line that contradicts the wait.
        changes = tuple(
            (STUCK_AFTER + 60.0 * index, "Connection refused" if index % 2 else "timed out") for index in range(1, 9)
        )
        device = stuck_device(down_read_error_changes=changes)
        _error, recorder, _start = self.wait(device)

        hints = self.hints(recorder)
        self.assertGreaterEqual(hints.count(hint_state(restart_stuck=True)), 4)
        withdrawn = reboot_service.RESTART_STUCK_WITHDRAWN_MESSAGE
        stuck_lines = [
            message for message in recorder.messages
            if message in (RESTART_STUCK_HINT, withdrawn, reboot_service.RESTART_STUCK_FLAPPING_MESSAGE)
        ]
        self.assertEqual(
            stuck_lines,
            [RESTART_STUCK_HINT, withdrawn, RESTART_STUCK_HINT, withdrawn, reboot_service.RESTART_STUCK_FLAPPING_MESSAGE],
        )

    def test_a_device_that_answers_then_falls_silent_again_is_hinted_again_within_the_same_limit(self) -> None:
        # ACPd refused for a while, then nothing answers again: the unplug is
        # asked for again, but the limit still counts from the first hint, so
        # a device that keeps answering and falling silent cannot hold the wait open.
        device = stuck_device(down_read_error_changes=(
            (STUCK_AFTER + 60.0, "Connection refused"), (STUCK_AFTER + 120.0, "timed out"),
        ))
        error, recorder, start = self.wait(device)

        self.assertEqual(error.code, "restart_stuck")
        shown = hint_state(restart_stuck=True)
        self.assertEqual(self.hints(recorder), [shown, hint_state(), shown])
        # A terminal's last line asks for the unplug again, as the wait does.
        withdrawn = reboot_service.RESTART_STUCK_WITHDRAWN_MESSAGE
        self.assertEqual(
            [m for m in recorder.messages if m in (RESTART_STUCK_HINT, withdrawn)],
            [RESTART_STUCK_HINT, withdrawn, RESTART_STUCK_HINT],
        )
        first = recorder.measurement("reboot_cycle")["stuck_hint_after_sec"]
        self.assertLess(device.now - start, first + UP_LIMIT + 2 * reboot_service.REBOOT_POLL_SECONDS)

    def test_the_hint_follows_this_mac_getting_its_network_back(self) -> None:
        # Offline when the hint showed (its Wi-Fi was the device's), then back
        # on the same router while the device stays silent: the hint drops the
        # offline wording, and the wait ends as a stuck restart.
        device = stuck_device(mac_network_changes=((20.0, ()), (STUCK_AFTER + 60.0, ("10.0.0.0/24",))))
        error, recorder, _start = self.wait(device, wifi_name="Home")

        self.assertEqual(error.code, "restart_stuck")
        self.assertEqual(
            self.hints(recorder),
            [
                hint_state(network_name="Home", restart_stuck=True, client_offline=True),
                hint_state(network_name="Home", restart_stuck=True),
            ],
        )
        self.assertEqual(
            [m for m in recorder.messages if "unplug" in m.lower()],
            [restart_stuck_offline_hint("Home"), RESTART_STUCK_HINT],
        )

    def test_a_mac_that_lost_the_device_s_network_is_not_said_to_have_stayed(self) -> None:
        # It keeps a network it already had, so it joined none. The device is
        # healthy, back while this Mac cannot see it.
        both, other = ("10.0.0.0/24", "192.168.5.0/24"), ("192.168.5.0/24",)
        for lost, back in ((STUCK_AFTER + 30.0, None), (STUCK_AFTER + 30.0, STUCK_AFTER + 90.0)):
            changes = ((lost, other),) if back is None else ((lost, other), (back, both))
            device = FakeAcpDevice(
                kernel_after=STUCK_AFTER + 45.0, mac_router=ROUTER, mac_networks_before=both, mac_network_changes=changes,
            )
            with self.subTest(back=back):
                error, recorder, _start = self.wait(device, up_timeout_message="timed out")
                self.assertIn(RESTART_STUCK_HINT, recorder.messages)
                if back is not None:
                    self.assertIsNone(error)
                    continue
                self.assertEqual((error.code, error.message), ("reboot_not_finished", f"timed out {unplug_if_on_network_note(None)}"))

    def test_the_away_hint_clears_when_this_mac_is_back_behind_its_router(self) -> None:
        device = stuck_device(mac_router_changes=((20.0, OTHER_ROUTER), (300.0, ROUTER)))
        error, recorder, _start = self.wait(device)

        self.assertEqual(error.code, "restart_stuck")
        hints = self.hints(recorder)
        self.assertIn(hint_state(client_away=True), hints)
        self.assertIn(hint_state(), hints)
        self.assertIn(reboot_service.client_back_message(), recorder.messages)

    def test_off_macos_the_words_name_this_computer(self) -> None:
        self.assertIn("while this computer stayed on it", restart_stuck_message(platform="linux"))
        self.assertTrue(restart_stuck_offline_hint(None, platform="linux").startswith("This computer has no network"))
        self.assertIn("(its Wi-Fi or one of its LAN ports)", restart_stuck_offline_hint(None, platform="linux"))
        self.assertTrue(unplug_if_on_network_note(None, platform="linux").startswith("If this computer is on"))
        self.assertIn("(its Wi-Fi network is \u201cHome\u201d)", unplug_if_on_network_note("Home", platform="darwin"))

class AcpRefusedHangTests(unittest.TestCase):
    """ACP refused for RESTART_STUCK_AFTER_DOWN_SECONDS: the kernel is up and
    ACPd is gone, the hang the marker look finds, also where there is no SSH
    to look with (the restart that turns SSH on)."""

    def enable_ssh(self, device: FakeAcpDevice):
        recorder = RecordingCallbacks()
        recorder.clock = device.monotonic
        with device.patched():
            try:
                reboot_service.reboot_to_enable_ssh("root@10.0.0.2", "pw", wait=True, callbacks=recorder.callbacks())
                error = None
            except RebootFlowError as exc:
                error = exc
        return error, recorder

    def test_the_enable_ssh_restart_tells_a_hang_from_a_timeout(self) -> None:
        # SSH is still off on the old kernel, so its port refuses too: before,
        # this ended as ssh_enable_timeout with only a conditional unplug.
        device = stuck_device(down_read_error="Connection refused", ssh_open=False, ssh_port_error="Connection refused")
        error, recorder = self.enable_ssh(device)

        self.assertEqual(error.code, "acpd_broken")
        self.assertEqual(error.message, reboot_service.ACPD_REFUSED_MESSAGE)
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["acpd_hang_evidence"], "acp_refused")
        self.assertGreaterEqual(cycle["acpd_hang_seen_after_sec"] - cycle["down_seen_after_sec"], STUCK_AFTER)
        self.assertIn(reboot_service.ACPD_REFUSED_UNPLUG_MESSAGE, recorder.messages)

    def test_an_unplug_after_the_inferred_hang_finishes_the_wait(self) -> None:
        device = stuck_device(
            down_read_error="Connection refused", ssh_open=False, ssh_port_error="Connection refused",
            unplugged_after=STUCK_AFTER + 120.0,
        )
        error, recorder = self.enable_ssh(device)

        self.assertIsNone(error)
        hints = [fields for _at, stage, fields in recorder.progress if stage == "wait_for_reboot_up"]
        self.assertEqual(hints, [hint_state(acpd_hung=True), hint_state()])

    def test_refusals_while_a_restart_starts_up_are_no_hang(self) -> None:
        # ACPd refuses until it listens on the new boot: minutes at most on a
        # slow start, never six.
        device = FakeAcpDevice(kernel_after=STUCK_AFTER - 60.0, down_read_error="Connection refused", mac_router=ROUTER)
        recorder = RecordingCallbacks()
        recorder.clock = device.monotonic
        with device.patched():
            reboot_device("root@10.0.0.2", "pw", wait=True, callbacks=recorder.callbacks())

        self.assertNotIn("acpd_hang_evidence", recorder.measurement("reboot_cycle"))
        self.assertEqual(recorder.progress, [])

    def test_a_break_in_the_refusals_starts_the_count_again(self) -> None:
        # Refused, then silent for a while, then refused again: no run of six
        # minutes before the limit, so no hang.
        device = stuck_device(down_read_error="Connection refused", down_read_error_changes=(
            (200.0, "timed out"), (300.0, "Connection refused"),
        ), ssh_port_error="Connection refused")
        recorder = RecordingCallbacks()
        recorder.clock = device.monotonic
        with device.patched(), self.assertRaises(RebootFlowError) as caught:
            reboot_device("root@10.0.0.2", "pw", wait=True, callbacks=recorder.callbacks())

        self.assertEqual(caught.exception.code, "reboot_not_finished")
        self.assertNotIn("acpd_hang_evidence", recorder.measurement("reboot_cycle"))


    def wait(self, device: FakeAcpDevice, **kwargs):
        recorder = RecordingCallbacks()
        recorder.clock = device.monotonic
        start = device.now
        with device.patched():
            try:
                reboot_device("root@10.0.0.2", "pw", wait=True, callbacks=recorder.callbacks(), **kwargs)
                error = None
            except RebootFlowError as exc:
                error = exc
        return error, recorder, start

    def test_refusals_that_give_way_to_silence_end_as_a_silent_restart(self) -> None:
        # ACP refused long enough to ask for the unplug, then nothing answers:
        # the restart started after all, or the device was unplugged and
        # never came back. The wait withdraws the hang and ends as any silent
        # restart, not with the refused message.
        silent_at = STUCK_AFTER + 60.0
        device = stuck_device(down_read_error="Connection refused", down_read_error_changes=((silent_at, "timed out"),))
        error, recorder, start = self.wait(device)

        self.assertEqual(error.code, "restart_stuck")
        self.assertNotIn(reboot_service.ACPD_REFUSED_MESSAGE, error.message)
        hints = [fields for _at, stage, fields in recorder.progress if stage == "wait_for_reboot_up"]
        self.assertEqual(hints, [hint_state(acpd_hung=True), hint_state(), hint_state(restart_stuck=True)])
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["acpd_hang_evidence"], "acp_refused")
        # Withdrawn once STUCK_QUIET_READS reads in a row went unanswered.
        self.assertGreaterEqual(
            cycle["acpd_hang_cleared_after_sec"] - silent_at,
            (reboot_service.STUCK_QUIET_READS - 1) * reboot_service.REBOOT_POLL_SECONDS,
        )
        self.assertLess(cycle["acpd_hang_cleared_after_sec"], cycle["stuck_hint_after_sec"] + 0.001)
        # The limit counts from the stuck hint, the latest request to unplug.
        self.assertGreaterEqual(device.now - start, cycle["stuck_hint_after_sec"] + UP_LIMIT)

    def test_without_the_stuck_hint_the_silent_ending_only_conditionally_asks_for_an_unplug(self) -> None:
        # No router to tell this network from another: the ordinary silent
        # ending, counted from the first request to unplug.
        device = stuck_device(
            mac_router=None, down_read_error="Connection refused",
            down_read_error_changes=((STUCK_AFTER + 60.0, "timed out"),),
        )
        error, recorder, start = self.wait(device, up_timeout_message="Timed out waiting for SSH after reboot.")

        self.assertEqual(error.code, "reboot_not_finished")
        self.assertEqual(error.message, f"Timed out waiting for SSH after reboot. {unplug_if_on_network_note(None)}")
        cycle = recorder.measurement("reboot_cycle")
        self.assertEqual(cycle["result"], "did_not_come_back_up")
        waited = device.now - start
        self.assertGreaterEqual(waited, cycle["acpd_hang_seen_after_sec"] + UP_LIMIT)
        self.assertLess(waited, cycle["acpd_hang_seen_after_sec"] + UP_LIMIT + 2 * reboot_service.REBOOT_POLL_SECONDS)

    def test_a_few_unanswered_reads_among_the_refusals_keep_the_hang(self) -> None:
        # Fewer than STUCK_QUIET_READS unanswered reads, then refused again
        # through the limit: still ACPd that never came back.
        blip = STUCK_AFTER + 60.0
        device = stuck_device(down_read_error="Connection refused", down_read_error_changes=(
            (blip, "timed out"), (blip + (reboot_service.STUCK_QUIET_READS - 1) * 5.0, "Connection refused"),
        ))
        error, recorder, _start = self.wait(device)

        self.assertEqual((error.code, error.message), ("acpd_broken", reboot_service.ACPD_REFUSED_MESSAGE))
        self.assertEqual(recorder.measurement("reboot_cycle")["read_errors"]["timeout"]["count"],
                         reboot_service.STUCK_QUIET_READS - 1)
        self.assertNotIn("acpd_hang_cleared_after_sec", recorder.measurement("reboot_cycle"))

    def test_refusals_and_silence_in_turns_cannot_hold_the_wait_open(self) -> None:
        # Refused six minutes, silent a while, refused six minutes again: the
        # second hang asks again, but the limit still counts from the first.
        first_silence = STUCK_AFTER + 60.0
        device = stuck_device(mac_router=None, down_read_error="Connection refused", down_read_error_changes=(
            (first_silence, "timed out"), (first_silence + 60.0, "Connection refused"),
        ))
        error, recorder, start = self.wait(device)

        hang_seen = [at - start for at, _stage, fields in recorder.progress if fields["acpd_hung"]]
        self.assertEqual(len(hang_seen), 2)
        self.assertEqual(error.code, "acpd_broken")
        self.assertLess(device.now - start, hang_seen[0] + UP_LIMIT + 2 * reboot_service.REBOOT_POLL_SECONDS)
        self.assertEqual(recorder.messages.count(reboot_service.ACPD_REFUSED_UNPLUG_MESSAGE), 2)

    def test_the_marker_hang_stays_through_silence(self) -> None:
        # The marker look saw the old kernel alive: reads that go unanswered
        # afterwards are that kernel's ACPd gone, not a restart.
        device = FakeAcpDevice(acpd_hangs=True)
        error, recorder, _start = self.wait(device, ssh=SshConnection("root@10.0.0.2", "pw", ""))

        self.assertEqual(error.code, "acpd_broken")
        self.assertNotIn("acpd_hang_cleared_after_sec", recorder.measurement("reboot_cycle"))


class DeviceSilenceTests(unittest.TestCase):
    """The restart wait's record of whether nothing answers at the device's
    address lately: answering, quiet, or unknown because this Mac turned the
    reads down."""

    def feed(self, events) -> reboot_service.DeviceSilence:
        silence = reboot_service.DeviceSilence()
        for event in events:
            if event[0] == "ssh":
                silence.observe_ssh_port(event[1])
            else:
                silence.observe_read(event[0])
        return silence

    def test_each_read_kind_and_ssh_port_moves_the_record(self) -> None:
        three = lambda kind: [(kind,)] * 3  # noqa: E731
        cases = (
            # (name, events, quiet, refused_here)
            ("timeouts", three("timeout"), True, False),
            ("host down", three("host_down"), True, False),
            ("a name that no longer resolves", three("name_lookup_failed"), True, False),
            ("this computer's network is down", three("network_unreachable"), True, False),
            ("each address silent its own way", three("timeout+host_down"), True, False),
            # Failures that say nothing about the device are unclear: neither
            # silence nor an answer. One leaves the count as it was; a run of
            # them ends the silence.
            ("an address this computer cannot use", three("address_unavailable"), False, False),
            ("a firewall on this computer", three("not_permitted"), False, False),
            ("an unknown failure", three("other"), False, False),
            # Silence takes STUCK_QUIET_READS unanswered reads in a row: an
            # unknown failure before then starts the count again.
            ("one unknown failure starts the count again", [("timeout",), ("timeout",), ("other",), ("timeout",)], False, False),
            ("then an unbroken run", [("timeout",), ("timeout",), ("other",), *three("timeout")], True, False),
            ("one unknown failure after silence", [*three("timeout"), ("other",)], True, False),
            ("two after silence", [*three("timeout"), ("other",), ("other",)], True, False),
            ("unknown failures in a row end the silence", [*three("timeout"), *three("other")], False, False),
            # A run of unknown failures ended the silence, so one unanswered
            # read after it is not silence again: it takes a new run.
            ("one unanswered read after a run of unknown failures", [*three("timeout"), *three("other"), ("timeout",)], False, False),
            ("a long run of unknown failures, then one unanswered read", [*three("timeout"), *[("other",)] * 20, ("timeout",)], False, False),
            ("a new run after the unknown failures", [*three("timeout"), *three("other"), *three("timeout")], True, False),
            ("a run turned down here, then one unanswered read", [*three("timeout"), *[("turned_down",)] * 10, ("timeout",)], False, False),
            ("a run turned down here, then a new run", [*three("timeout"), *[("turned_down",)] * 10, *three("timeout")], True, False),
            ("one turned down inside the first run", [("timeout",), ("turned_down",), ("timeout",), ("timeout",)], False, False),
            ("unclear reads that alternate with unanswered ones never make silence", [("timeout",), ("other",)] * 10, False, False),
            ("nor end a silence already seen", [*three("timeout"), *[("other",), ("timeout",)] * 10], True, False),
            ("silence after an unknown failure", [("other",), *three("timeout")], True, False),
            ("one address silent, one unknown", three("timeout+other"), False, False),
            ("one address refused", three("timeout+refused"), False, False),
            ("unknown after turned down", [*three("turned_down"), ("other",)], False, False),
            ("two reads are not enough", [("timeout",)] * 2, False, False),
            ("a refusal starts over", [("timeout",), ("timeout",), ("refused",), ("timeout",)], False, False),
            ("a rejected password starts over", [*three("timeout"), ("auth",)], False, False),
            ("a reset connection starts over", [*three("timeout"), ("reset",)], False, False),
            ("another AirPort at the address", [*three("timeout"), ("other_device",)], False, False),
            ("turned down by this Mac", three("turned_down"), False, True),
            ("no route, after looking for the device", three("no_route"), True, False),
            ("turned down over IPv4, no telling over IPv6", three("turned_down+no_route_unclear"), False, True),
            ("looked for at one of its addresses", three("turned_down+no_route"), False, False),
            ("turned down, then a timeout", [*three("turned_down"), ("timeout",)], False, False),
            ("one turned down after silence", [*three("timeout"), ("turned_down",)], True, False),
            ("turned down in a row after silence", [*three("timeout"), *three("turned_down")], False, True),
            ("turned down, not in a row", [("turned_down",), ("turned_down",), ("other",), ("turned_down",)], False, False),
            ("an open SSH port", [*three("timeout"), ("ssh", None)], False, False),
            ("a refused SSH port", [*three("timeout"), ("ssh", "Connection refused")], False, False),
            # An answer at an earlier look does not outlast later silence.
            ("SSH answered, then silent again", [*three("timeout"), ("ssh", None), *three("timeout")], True, False),
            ("SSH silent at its next look", [*three("timeout"), ("ssh", None), *three("timeout"), ("ssh", "timed out")], True, False),
            ("SSH no route", [*three("timeout"), ("ssh", "No route to host")], True, False),
            ("one SSH connect turned down", [*three("timeout"), ("ssh", TURNED_DOWN)], True, False),
        )
        for name, events, quiet, refused_here in cases:
            with self.subTest(name):
                silence = self.feed(events)
                self.assertEqual((silence.quiet, silence.refused_here), (quiet, refused_here))


class FakeAcpSocket:
    """A connected socket to ACP's port for integrations.acp, failing as told."""

    def __init__(self, *, send_error: OSError | None = None, recv_error: OSError | None = None) -> None:
        self.send_error = send_error
        self.recv_error = recv_error

    def settimeout(self, _timeout: float) -> None:
        pass

    def sendall(self, _data: bytes) -> None:
        if self.send_error is not None:
            raise self.send_error

    def recv(self, _size: int) -> bytes:
        if self.recv_error is not None:
            raise self.recv_error
        # The other end closed the connection in order.
        return b""

    def close(self) -> None:
        pass


class ReadErrorKindTests(unittest.TestCase):
    def read_kind(self, connect) -> str:
        """The kind of the restart wait's uptime read, through integrations.acp
        over a socket whose connect does `connect`."""
        import socket

        with mock.patch.object(socket, "create_connection", side_effect=connect):
            uptime, _mac, error = reboot_service._read_uptime("10.0.0.2", "pw")
        self.assertIsNone(uptime)
        return reboot_service._read_error_kind(error)

    def connected(self, **failures):
        return lambda *_args, **_kwargs: FakeAcpSocket(**failures)

    @staticmethod
    def not_connected(error: OSError):
        def connect(*_args, **_kwargs):
            raise error
        return connect

    def test_a_connection_the_other_end_reset_or_closed_is_an_answer(self) -> None:
        # ACPd closing a connection it had taken, as it stops or starts: the
        # device is there, so it is not silence.
        for name, connect in (
            ("reset", self.connected(recv_error=ConnectionResetError(54, "Connection reset by peer"))),
            ("broken pipe", self.connected(send_error=BrokenPipeError(32, "Broken pipe"))),
            ("closed in order", self.connected()),
        ):
            with self.subTest(name):
                kind = self.read_kind(connect)
                self.assertIn(kind, reboot_service._ANSWER_KINDS)
                silence = reboot_service.DeviceSilence()
                for _ in range(reboot_service.STUCK_QUIET_READS):
                    silence.observe_read("timeout")
                silence.observe_read(kind)
                self.assertFalse(silence.quiet)

    def test_a_connection_made_that_gets_no_reply_is_not_silence(self) -> None:
        # The device's TCP stack took the connection, so something is there,
        # but nothing replied: unclear, neither silence nor an answer.
        import socket

        for name, connect in (
            ("receive timed out", self.connected(recv_error=socket.timeout("timed out"))),
            ("send timed out", self.connected(send_error=socket.timeout("timed out"))),
            ("receive failed otherwise", self.connected(recv_error=OSError(64, "Host is down"))),
        ):
            with self.subTest(name):
                kind = self.read_kind(connect)
                self.assertEqual(kind, "no_reply")
                self.assertNotIn(kind, reboot_service._ANSWER_KINDS)
                self.assertNotIn(kind, reboot_service._SILENT_KINDS)
                silence = reboot_service.DeviceSilence()
                for _ in range(reboot_service.STUCK_QUIET_READS):
                    silence.observe_read(kind)
                self.assertFalse(silence.quiet)

    def test_a_connect_that_fails_is_judged_by_how(self) -> None:
        import socket

        for error, kind in (
            (socket.timeout("timed out"), "timeout"),
            (OSError(64, "Host is down"), "host_down"),
            (OSError(65, "No route to host"), "no_route"),
            (ConnectionRefusedError(61, "Connection refused"), "refused"),
            (ConnectionResetError(54, "Connection reset by peer"), "reset"),
            (OSError(1, "Operation not permitted"), "not_permitted"),
            (OSError(99, "something odd"), "other"),
        ):
            with self.subTest(kind):
                self.assertEqual(self.read_kind(self.not_connected(error)), kind)


class ClientAwayMessageTests(unittest.TestCase):
    def test_off_macos_the_messages_name_this_computer(self) -> None:
        # The detection works wherever the CLI runs.
        import ipaddress

        joined = (ipaddress.ip_network("192.168.50.0/24"),)
        self.assertTrue(reboot_service.client_away_message(joined, None, platform="linux").startswith("This computer left"))
        self.assertTrue(reboot_service.client_left_message(joined, platform="linux").startswith("This computer is on"))
        self.assertEqual(reboot_service.client_back_message(platform="linux"), "This computer is back on the device's network.")
        self.assertTrue(reboot_service.client_away_message(joined, None, platform="darwin").startswith("This Mac left"))

    def test_a_public_network_is_named_by_family_and_size_only(self) -> None:
        import ipaddress

        message = reboot_service.client_left_message((ipaddress.ip_network("8.8.8.0/24"),))
        self.assertIn("ipv4-public/24", message)
        self.assertNotIn("8.8.8", message)


STUCK_LINE = RESTART_STUCK_HINT
WITHDRAWN_LINE = reboot_service.RESTART_STUCK_WITHDRAWN_MESSAGE
FLAPPING_LINE = reboot_service.RESTART_STUCK_FLAPPING_MESSAGE
BACK_LINE = reboot_service.client_back_message()
ONLINE_LINE = "Device is back online."
TIMEOUT_MESSAGE = "Timed out waiting for SSH after reboot."


def _hotspot():
    import ipaddress

    return (ipaddress.ip_network(HOTSPOT[0]),)


class RestartWaitTranscriptTests(unittest.TestCase):
    """Whole restart waits over read sequences shaped like ones seen in the
    field, each pinned to its ending, how long it waited, and every hint it
    showed (seconds after the wait began, and which hints) and line it
    printed, on the simulated clock."""

    def transcript(self, device: FakeAcpDevice, **kwargs):
        recorder = RecordingCallbacks()
        recorder.clock = device.monotonic
        start = device.now
        moved = end = None
        with device.patched():
            try:
                moved = reboot_device("root@10.0.0.2", "pw", wait=True, callbacks=recorder.callbacks(),
                                      up_timeout_message=TIMEOUT_MESSAGE, **kwargs)
            except RebootFlowError as exc:
                end = (exc.code, exc.result, exc.message)
        names = ("client_away", "acpd_hung", "restart_stuck", "client_offline")
        hints = [
            (round(at - start), tuple(name for name in names if fields[name]))
            for at, stage, fields in recorder.progress if stage == "wait_for_reboot_up"
        ]
        skipped = {"Waiting for the device to restart...", "ACP reboot requested.",
                   "Device went down; waiting for it to come back up..."}
        lines = [message for message in recorder.messages if message not in skipped]
        return {"end": end, "moved": moved, "took": round(device.now - start), "hints": hints, "lines": lines}

    def assertTranscript(self, got, *, end, took, hints, lines, moved=None) -> None:
        self.assertEqual(got, {"end": end, "moved": moved, "took": took, "hints": hints, "lines": lines})

    STUCK_END = ("restart_stuck", "restart_stuck", restart_stuck_message())

    def test_bursts_of_reads_this_mac_turned_down_withdraw_the_stuck_hint_each_time(self) -> None:
        # They say nothing about the device either way.
        down = "[Errno 64] Host is down"
        device = stuck_device(down_read_error=down, ssh_port_error=down, down_read_error_changes=(
            (STUCK_AFTER + 40, TURNED_DOWN), (STUCK_AFTER + 60, down), (STUCK_AFTER + 200, TURNED_DOWN), (STUCK_AFTER + 215, down),
        ))
        self.assertTranscript(
            self.transcript(device), end=self.STUCK_END, took=971,
            hints=[(371, ("restart_stuck",)), (411, ()), (431, ("restart_stuck",)), (571, ()), (596, ("restart_stuck",))],
            lines=[STUCK_LINE, WITHDRAWN_LINE, STUCK_LINE, WITHDRAWN_LINE, FLAPPING_LINE],
        )

    def test_reads_this_mac_turned_down_to_the_end_say_so_with_no_unplug(self) -> None:
        down = "[Errno 64] Host is down"
        device = stuck_device(down_read_error=down, ssh_port_error=down, down_read_error_changes=(
            (STUCK_AFTER + UP_LIMIT - 30, TURNED_DOWN),
        ))
        self.assertTranscript(
            self.transcript(device), end=("acp_no_route", "local_network_blocked", f"This {COMPUTER} did not let tcapsule connect to 10.0.0.2."),
            took=971, hints=[(371, ("restart_stuck",)), (941, ())], lines=[STUCK_LINE, WITHDRAWN_LINE],
        )

    def test_refused_for_a_while_then_silent_is_a_stuck_restart(self) -> None:
        device = stuck_device(down_read_error="Connection refused", down_read_error_changes=((100.0, "timed out"),))
        self.assertTranscript(
            self.transcript(device), end=self.STUCK_END, took=971, hints=[(371, ("restart_stuck",))], lines=[STUCK_LINE],
        )

    def test_refused_hang_then_silent_then_stuck(self) -> None:
        device = stuck_device(down_read_error="Connection refused", down_read_error_changes=((STUCK_AFTER + 60.0, "timed out"),))
        self.assertTranscript(
            self.transcript(device), end=self.STUCK_END, took=1031,
            hints=[(371, ("acpd_hung",)), (431, ()), (431, ("restart_stuck",))],
            lines=[reboot_service.ACPD_REFUSED_UNPLUG_MESSAGE, STUCK_LINE],
        )

    def test_refused_hang_then_an_unplug(self) -> None:
        device = stuck_device(down_read_error="Connection refused", unplugged_after=STUCK_AFTER + 120.0)
        self.assertTranscript(
            self.transcript(device), end=None, took=491, hints=[(371, ("acpd_hung",)), (486, ())],
            lines=[reboot_service.ACPD_REFUSED_UNPLUG_MESSAGE, ONLINE_LINE],
        )

    def test_router_moved_then_back_and_the_device_returns(self) -> None:
        device = FakeAcpDevice(mac_router=ROUTER, kernel_after=420.0,
                               mac_router_changes=((30.0, OTHER_ROUTER), (300.0, ROUTER)))
        self.assertTranscript(
            self.transcript(device), end=None, took=431,
            hints=[(211, ("client_away",)), (311, ()), (371, ("restart_stuck",)), (426, ())],
            lines=[reboot_service.client_away_message((), None), BACK_LINE, STUCK_LINE, ONLINE_LINE],
        )

    def test_away_then_back_then_stuck(self) -> None:
        device = stuck_device(mac_network_changes=((20.0, HOTSPOT), (250.0, ("10.0.0.0/24",))))
        self.assertTranscript(
            self.transcript(device), end=self.STUCK_END, took=971,
            hints=[(191, ("client_away",)), (251, ()), (371, ("restart_stuck",))],
            lines=[reboot_service.client_away_message(_hotspot(), None), BACK_LINE, STUCK_LINE],
        )

    def test_away_to_the_end(self) -> None:
        device = stuck_device(mac_network_changes=((20.0, HOTSPOT),))
        self.assertTranscript(
            self.transcript(device, wifi_name="Home"),
            end=("client_left_network", "client_left_network", reboot_service.client_left_message(_hotspot())),
            took=611, hints=[(191, ("client_away",))],
            lines=[reboot_service.client_away_message(_hotspot(), "Home")],
        )

    def test_a_new_boot_at_the_same_address_after_the_stuck_hint(self) -> None:
        device = stuck_device(unplugged_after=STUCK_AFTER + 100.0)
        self.assertTranscript(
            self.transcript(device), end=None, took=471, hints=[(371, ("restart_stuck",)), (466, ())],
            lines=[STUCK_LINE, ONLINE_LINE],
        )

    def test_a_new_address_found_after_the_stuck_hint(self) -> None:
        device = stuck_device(unplugged_after=STUCK_AFTER + 100.0, new_address="10.0.0.9")
        self.assertTranscript(
            self.transcript(device), end=None, moved="root@10.0.0.9", took=491,
            hints=[(371, ("restart_stuck",)), (491, ())],
            lines=[STUCK_LINE, "The device came back at 10.0.0.9; the saved address is out of date.", ONLINE_LINE],
        )

    def test_a_rejected_password_found_by_mac_holds_back_the_stuck_hint(self) -> None:
        from timecapsulesmb.services.locate import LocateResult

        device = stuck_device()
        device.locate_airport = lambda *_args, **_kwargs: LocateResult("password_rejected", address="10.0.1.1")
        got = self.transcript(device)
        self.assertEqual(got["end"][:2], ("reboot_not_finished", "did_not_come_back_up"))
        self.assertTrue(got["end"][2].startswith(f"{TIMEOUT_MESSAGE} An AirPort advertising this device's MAC"))
        self.assertEqual((got["took"], got["hints"], got["lines"]), (611, [], []))

    def test_the_stuck_hint_withdrawn_by_a_refusal_then_shown_again(self) -> None:
        device = stuck_device(down_read_error_changes=(
            (STUCK_AFTER + 60.0, "Connection refused"), (STUCK_AFTER + 90.0, "timed out"),
        ))
        self.assertTranscript(
            self.transcript(device), end=self.STUCK_END, took=971,
            hints=[(371, ("restart_stuck",)), (421, ()), (461, ("restart_stuck",))],
            lines=[STUCK_LINE, WITHDRAWN_LINE, STUCK_LINE],
        )

    def test_the_marker_hang_never_unplugged(self) -> None:
        device = FakeAcpDevice(acpd_hangs=True, mac_router=ROUTER)
        self.assertTranscript(
            self.transcript(device, ssh=AcpdHangTests.SSH),
            end=("acpd_broken", "acpd_stopped_without_reboot", reboot_service.ACPD_STOPPED_MESSAGE),
            took=679, hints=[(79, ("acpd_hung",))], lines=[reboot_service.UNPLUG_MESSAGE],
        )

    def test_the_marker_hang_then_this_mac_leaves(self) -> None:
        # Leaving the network outranks the hang at the limit.
        device = FakeAcpDevice(acpd_hangs=True, mac_router=ROUTER, mac_network_changes=((200.0, HOTSPOT),))
        self.assertTranscript(
            self.transcript(device, ssh=AcpdHangTests.SSH),
            end=("client_left_network", "client_left_network", reboot_service.client_left_message(_hotspot())),
            took=679, hints=[(79, ("acpd_hung",)), (209, ("client_away", "acpd_hung"))],
            lines=[reboot_service.UNPLUG_MESSAGE, reboot_service.client_away_message(_hotspot(), None)],
        )

    def test_the_stuck_hint_then_another_router_shows_both_hints(self) -> None:
        device = stuck_device(mac_router_changes=((STUCK_AFTER + 30.0, OTHER_ROUTER),))
        self.assertTranscript(
            self.transcript(device),
            end=("client_left_network", "client_left_network", reboot_service.client_left_message(())),
            took=971, hints=[(371, ("restart_stuck",)), (421, ("client_away", "restart_stuck"))],
            lines=[STUCK_LINE, reboot_service.client_away_message((), None)],
        )

    def test_leaving_two_polls_before_the_limit_ends_as_left(self) -> None:
        device = stuck_device(mac_network_changes=((STUCK_AFTER + UP_LIMIT + 4.0, HOTSPOT),))
        self.assertTranscript(
            self.transcript(device),
            end=("client_left_network", "client_left_network", reboot_service.client_left_message(_hotspot())),
            took=971, hints=[(371, ("restart_stuck",)), (971, ("client_away", "restart_stuck"))],
            lines=[STUCK_LINE, reboot_service.client_away_message(_hotspot(), None)],
        )

    def test_leaving_one_poll_before_the_limit_ends_with_the_conditional_unplug(self) -> None:
        # One poll away is not yet a leave, but this Mac has started leaving:
        # the stuck ending, which says it stayed on the device's network,
        # would be false, so it gets the silent ending that does not say
        # where it is. Changed on purpose: it used to end as restart_stuck.
        device = stuck_device(mac_network_changes=((STUCK_AFTER + UP_LIMIT + 8.0, HOTSPOT),))
        self.assertTranscript(
            self.transcript(device),
            end=("reboot_not_finished", "did_not_come_back_up", f"{TIMEOUT_MESSAGE} {unplug_if_on_network_note(None)}"),
            took=971, hints=[(371, ("restart_stuck",))], lines=[STUCK_LINE],
        )

    def test_offline_stuck_hint_withdrawn_then_shown_again_online(self) -> None:
        device = stuck_device(
            mac_network_changes=((20.0, ()), (STUCK_AFTER + 80.0, ("10.0.0.0/24",))),
            down_read_error_changes=((STUCK_AFTER + 60.0, "Connection refused"), (STUCK_AFTER + 75.0, "timed out")),
        )
        self.assertTranscript(
            self.transcript(device, wifi_name="Home"), end=self.STUCK_END, took=971,
            hints=[(371, ("restart_stuck", "client_offline")), (421, ()), (446, ("restart_stuck",))],
            lines=[restart_stuck_offline_hint("Home"), WITHDRAWN_LINE, STUCK_LINE],
        )

    def test_withdrawn_stuck_hint_with_the_place_unknown_ends_with_the_conditional_unplug(self) -> None:
        # The router became unreadable, so the hint is not shown again. The
        # stuck ending needs the hint standing at the limit: a withdrawn one
        # rests on a place reading from before the router went. Changed on
        # purpose: it used to end as restart_stuck from the first hint.
        device = stuck_device(
            mac_router_changes=((STUCK_AFTER + 50.0, None),),
            down_read_error_changes=((STUCK_AFTER + 60.0, "Connection refused"), (STUCK_AFTER + 75.0, "timed out")),
        )
        self.assertTranscript(
            self.transcript(device),
            end=("reboot_not_finished", "did_not_come_back_up", f"{TIMEOUT_MESSAGE} {unplug_if_on_network_note(None)}"),
            took=971, hints=[(371, ("restart_stuck",)), (421, ())], lines=[STUCK_LINE, WITHDRAWN_LINE],
        )

    def test_withdrawn_offline_stuck_hint_with_the_place_unknown_ends_with_the_conditional_unplug(self) -> None:
        # As above, but the first hint was the offline one: the same ending
        # now, where before the leftover offline wording alone set it apart.
        device = stuck_device(
            mac_network_changes=((20.0, ()), (STUCK_AFTER + 80.0, ("10.0.0.0/24",))),
            mac_router_changes=((STUCK_AFTER + 79.0, None),),
            down_read_error_changes=((STUCK_AFTER + 60.0, "Connection refused"), (STUCK_AFTER + 75.0, "timed out")),
        )
        self.assertTranscript(
            self.transcript(device, wifi_name="Home"),
            end=("reboot_not_finished", "did_not_come_back_up", f"{TIMEOUT_MESSAGE} {unplug_if_on_network_note('Home')}"),
            took=971, hints=[(371, ("restart_stuck", "client_offline")), (421, ())],
            lines=[restart_stuck_offline_hint("Home"), WITHDRAWN_LINE],
        )


class RestartWaitMachineTests(unittest.TestCase):
    """The restart wait's state machine on its own: step() and verdict()."""

    T0 = 1000.0

    def state(self, **changes) -> reboot_service.WaitState:
        from dataclasses import replace

        start = reboot_service.WaitState(started=self.T0, silence=reboot_service.DeviceSilence())
        return replace(start, **changes)

    @staticmethod
    def place(verdict: str, evidence: str | None = "router"):
        from timecapsulesmb.checks.network import PlaceComparison

        return PlaceComparison(verdict, evidence)

    def feed(self, state, observations):
        for now, observation in observations:
            state = reboot_service.step(state, observation, now)
        return state

    def terms(self, **changes):
        values = dict(
            start_timeout_seconds=90, up_timeout_seconds=UP_LIMIT, no_down_message="no down",
            up_timeout_message="timed out", wifi_name=None, host="10.0.0.2",
        )
        values.update(changes)
        return reboot_service.WaitTerms(**values)

    def test_going_down_and_answering_again(self) -> None:
        t = self.T0
        Read, Answered = reboot_service.Read, reboot_service.Answered
        state = self.feed(self.state(), [(t + 10, Read("timeout")), (t + 15, Read("timeout"))])
        self.assertEqual((state.phase, state.down_since, state.went_down), (reboot_service.Phase.DOWN, t + 10, True))
        # The old boot answers: the up limit will count from the next unanswered read.
        state = self.feed(state, [(t + 20, Answered()), (t + 25, Read("timeout"))])
        self.assertEqual((state.phase, state.down_since, state.went_down), (reboot_service.Phase.DOWN, t + 25, True))
        # The start limit applies only while the old boot answers.
        answered = reboot_service.step(state, Answered(), t + 95)
        self.assertEqual(reboot_service.verdict(answered, t + 95, self.terms()).result, "did_not_go_down")
        self.assertIsNone(reboot_service.verdict(answered, t + 85, self.terms()))
        self.assertIsNone(reboot_service.verdict(state, t + 95, self.terms()))

    def test_step_leaves_the_state_it_was_given_alone(self) -> None:
        state = self.state(phase=reboot_service.Phase.DOWN, down_since=self.T0)
        for _ in range(reboot_service.STUCK_QUIET_READS):
            after = reboot_service.step(state, reboot_service.Read("timeout"), self.T0 + 5)
            self.assertIsNot(after.silence, state.silence)
            state = after
        self.assertTrue(state.silence.quiet)
        before = state.silence.quiet_reads
        reboot_service.step(state, reboot_service.StuckCheck(self.place("same"), probed=True, ssh_error=None), self.T0 + 400)
        self.assertEqual((state.silence.quiet, state.silence.quiet_reads), (True, before))

    def test_this_mac_leaving_and_coming_back(self) -> None:
        Client, Surroundings = reboot_service.Client, reboot_service.Surroundings
        hotspot = _hotspot()
        state = self.state(phase=reboot_service.Phase.DOWN, down_since=self.T0)
        # Away early: leaving, with no hint before the device has been down a while.
        state = self.feed(state, [(self.T0 + 20, Surroundings(None, hotspot)), (self.T0 + 25, Surroundings(None, hotspot))])
        self.assertEqual((state.client, state.away_polls, state.joined), (Client.LEAVING, 2, hotspot))
        later = self.T0 + reboot_service.CLIENT_AWAY_HINT_AFTER_DOWN_SECONDS
        state = reboot_service.step(state, Surroundings(None, hotspot), later)
        self.assertIs(state.client, Client.AWAY)
        state = reboot_service.step(state, Surroundings(None, None), later + 5)
        self.assertEqual((state.client, state.away_polls), (Client.HOME, 0))
        # Behind another router twice in a row is away too, naming no network.
        moved = self.place("moved")
        state = self.feed(state, [(later + 20, Surroundings(moved, None)), (later + 35, Surroundings(moved, None))])
        self.assertEqual((state.client, state.away_polls, state.joined), (Client.LEAVING, 1, ()))

    def test_a_look_that_freed_acpd_counts_the_start_again_from_then(self) -> None:
        Look, freed_at = reboot_service.Look, self.T0 + 63
        down = reboot_service.step(self.state(), reboot_service.Read("timeout"), self.T0 + 5)
        self.assertFalse(down.request_freed)
        freed = reboot_service.step(down, Look("freed"), freed_at)
        self.assertEqual((freed.started, freed.request_freed, freed.phase), (freed_at, True, down.phase))
        # So do the up limit and the unplug hint: the device goes down now.
        self.assertEqual(freed.limit_from, freed_at)
        silent = self.feed(freed, [(freed_at + 5 * n, reboot_service.Read("timeout")) for n in range(1, 4)])
        place = self.place("same")
        self.assertFalse(silent.stuck_candidate(place, freed_at + STUCK_AFTER - 1))
        self.assertTrue(silent.stuck_candidate(place, freed_at + STUCK_AFTER))
        self.assertIs(freed.hang, reboot_service.Hang.NONE)
        # ACPd answers for some seconds before it goes down, and the marker is
        # as old as the request: no look before a new restart had its time.
        self.assertFalse(freed.look_due(freed_at + reboot_service.HANG_CHECK_AFTER_REQUEST_SECONDS - 1))
        self.assertTrue(freed.look_due(freed_at + reboot_service.HANG_CHECK_AFTER_REQUEST_SECONDS))
        answered = reboot_service.step(freed, reboot_service.Answered(), freed_at + 5)
        self.assertIsNone(reboot_service.verdict(answered, freed_at + 89, self.terms()))
        self.assertEqual(reboot_service.verdict(answered, freed_at + 90, self.terms()).result, "did_not_go_down")
        # ACPd's own hang can still follow, and any other look changes neither.
        hung = self.feed(freed, [(freed_at + 60, Look("hung")), (freed_at + 75, Look("hung"))])
        self.assertIs(hung.hang, reboot_service.Hang.MARKER)
        self.assertEqual(reboot_service.step(freed, Look("not_taken"), freed_at + 60).started, freed_at)

    def test_a_hang_needs_two_looks_in_a_row(self) -> None:
        Look, Hang = reboot_service.Look, reboot_service.Hang
        t = self.T0
        for looks, hang in (
            (("hung",), Hang.NONE),
            (("hung", "hung"), Hang.MARKER),
            (("not_taken", "hung"), Hang.NONE),
            (("hung", "ssh_closed"), Hang.NONE),
            (("hung", "ssh_failed", "hung"), Hang.NONE),
            (("freed", "hung", "hung"), Hang.MARKER),
        ):
            with self.subTest(looks=looks):
                state = self.feed(self.state(down_since=t), [(t + 60 + 15 * n, Look(look)) for n, look in enumerate(looks)])
                self.assertIs(state.hang, hang)

    def test_the_limit_counts_from_the_first_request_to_unplug_only(self) -> None:
        Hang = reboot_service.Hang
        state = self.state(phase=reboot_service.Phase.DOWN, down_since=self.T0, read_kind="refused",
                           refused_since=self.T0)
        hang_at = self.T0 + STUCK_AFTER
        state = reboot_service.step(state, reboot_service.Surroundings(None, None), hang_at)
        self.assertEqual((state.hang, state.limit_from), (Hang.REFUSED, hang_at))
        # Silence clears it, and a later hang does not move the limit.
        for index in range(reboot_service.STUCK_QUIET_READS):
            state = reboot_service.step(state, reboot_service.Read("timeout"), hang_at + 5 * index)
        state = reboot_service.step(state, reboot_service.Surroundings(None, None), hang_at + 15)
        self.assertIs(state.hang, Hang.NONE)
        state = self.feed(state, [(hang_at + 85, reboot_service.Look("hung")), (hang_at + 100, reboot_service.Look("hung"))])
        self.assertEqual((state.hang, state.limit_from), (Hang.MARKER, hang_at))
        self.assertIsNone(reboot_service.verdict(state, hang_at + UP_LIMIT - 1, self.terms()))
        self.assertEqual(reboot_service.verdict(state, hang_at + UP_LIMIT, self.terms()).code, "acpd_broken")

    def test_one_address_that_refuses_counts_beside_one_that_is_silent(self) -> None:
        # A name's addresses give one kind each.
        Hang = reboot_service.Hang
        for kind, hang in (("refused", Hang.REFUSED), ("refused+timeout", Hang.REFUSED), ("timeout+refused", Hang.REFUSED),
                           ("timeout", Hang.NONE), ("no_route+timeout", Hang.NONE), (None, Hang.NONE)):
            with self.subTest(kind=kind):
                state = self.state(phase=reboot_service.Phase.DOWN, down_since=self.T0, read_kind=kind)
                state = self.feed(state, [(at, reboot_service.Surroundings(None, None)) for at in (self.T0, self.T0 + STUCK_AFTER)])
                self.assertIs(state.hang, hang)

    def test_verdict_order_at_the_limit(self) -> None:
        Hang, Stuck, Client = reboot_service.Hang, reboot_service.Stuck, reboot_service.Client
        quiet = reboot_service.DeviceSilence(quiet=True)
        blocked = reboot_service.DeviceSilence(turned_down_reads=reboot_service.STUCK_QUIET_READS)
        down = dict(phase=reboot_service.Phase.DOWN, down_since=self.T0)
        at = self.T0 + UP_LIMIT
        for name, state, result in (
            ("away beats a hang", self.state(**down, client=Client.AWAY, away_polls=2, hang=Hang.MARKER),
             "client_left_network"),
            ("leaving is not away", self.state(**down, client=Client.LEAVING, away_polls=1, hang=Hang.MARKER),
             "acpd_stopped_without_reboot"),
            # The ending follows the client part, not the count of polls away.
            ("polls away without the away state", self.state(**down, client=Client.LEAVING, away_polls=5),
             "did_not_come_back_up"),
            ("a hang beats the stuck hint", self.state(**down, hang=Hang.REFUSED, stuck=Stuck.SHOWN, stuck_at=self.T0,
                                                         silence=quiet), "acpd_stopped_without_reboot"),
            ("stuck when still silent", self.state(**down, stuck=Stuck.SHOWN, stuck_at=self.T0, silence=quiet,
                                                   same_place_reads=2), "restart_stuck"),
            ("not stuck when no longer silent", self.state(**down, stuck=Stuck.WITHDRAWN, stuck_at=self.T0),
             "did_not_come_back_up"),
            ("reads this Mac turned down", self.state(**down, silence=blocked), "local_network_blocked"),
        ):
            with self.subTest(name):
                self.assertEqual(reboot_service.verdict(state, at, self.terms()).result, result)
        refused = reboot_service.verdict(self.state(**down, hang=Hang.REFUSED), at, self.terms())
        self.assertEqual(refused.message, reboot_service.ACPD_REFUSED_MESSAGE)

    def test_the_stuck_ending_needs_the_hint_standing_this_mac_home_and_silence(self) -> None:
        # Each part as it is at the limit decides; hints shown earlier do not.
        Stuck, Client = reboot_service.Stuck, reboot_service.Client
        quiet = reboot_service.DeviceSilence(quiet=True)
        down = dict(phase=reboot_service.Phase.DOWN, down_since=self.T0, stuck_at=self.T0, same_place_reads=2)
        at = self.T0 + STUCK_AFTER + UP_LIMIT
        conditional = f"timed out {unplug_if_on_network_note(None)}"
        for name, changes, ending in (
            ("shown, home and silent", dict(stuck=Stuck.SHOWN, silence=quiet), ("restart_stuck", restart_stuck_message())),
            ("shown but this Mac started leaving", dict(stuck=Stuck.SHOWN, silence=quiet, client=Client.LEAVING,
                                                         away_polls=1), ("did_not_come_back_up", conditional)),
            ("shown but no longer silent", dict(stuck=Stuck.SHOWN), ("did_not_come_back_up", "timed out")),
            ("shown offline", dict(stuck=Stuck.SHOWN, stuck_offline=True, silence=quiet, same_place_reads=0),
             ("did_not_come_back_up", conditional)),
            ("shown but this Mac only just came back", dict(stuck=Stuck.SHOWN, silence=quiet, same_place_reads=1),
             ("did_not_come_back_up", conditional)),
            ("withdrawn, silent again", dict(stuck=Stuck.WITHDRAWN, silence=quiet), ("did_not_come_back_up", conditional)),
            ("never shown", dict(stuck=Stuck.NONE, stuck_at=None, silence=quiet), ("did_not_come_back_up", conditional)),
        ):
            with self.subTest(name):
                got = reboot_service.verdict(self.state(**{**down, **changes}), at, self.terms())
                self.assertEqual((got.result, got.message), ending)

    def test_only_readings_in_a_row_put_this_mac_on_the_device_s_network(self) -> None:
        Surroundings = reboot_service.Surroundings
        state, counts = self.state(phase=reboot_service.Phase.DOWN, down_since=self.T0), []
        # A poll that did not read the place says nothing.
        for n, seen in enumerate(("same", None, "same", "unknown", "same", "offline", "same", "moved", "same", "same")):
            state = reboot_service.step(state, Surroundings(self.place(seen) if seen else None, None), self.T0 + 5 * n)
            counts.append(state.same_place_reads)
        self.assertEqual(counts, [1, 1, 2, 0, 1, 0, 1, 0, 1, 2])

    def test_withdrawing_the_stuck_hint_drops_its_offline_wording(self) -> None:
        Stuck = reboot_service.Stuck
        state = self.state(phase=reboot_service.Phase.DOWN, down_since=self.T0, stuck=Stuck.SHOWN, stuck_at=self.T0,
                           stuck_offline=True)
        state = reboot_service.step(state, reboot_service.StuckCheck(None), self.T0 + 400)
        self.assertEqual((state.stuck, state.stuck_offline), (Stuck.WITHDRAWN, False))
        # Shown again, it takes the wording of that showing.
        quiet = reboot_service.DeviceSilence(quiet=True)
        from dataclasses import replace

        state = replace(state, silence=quiet)
        shown = reboot_service.step(
            state, reboot_service.StuckCheck(self.place("offline"), probed=True, ssh_error="timed out"), self.T0 + 450,
        )
        self.assertEqual((shown.stuck, shown.stuck_offline, shown.stuck_at), (Stuck.SHOWN, True, self.T0))
