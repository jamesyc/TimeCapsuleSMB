from __future__ import annotations

import io
import ipaddress
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

from tests.reboot_support import ssh_off_connect


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
from timecapsulesmb.cli.context import CommandContext
from timecapsulesmb.cli.runtime import confirm, print_json
from timecapsulesmb.core.config import ConfigError
from timecapsulesmb.device.compat import DeviceCompatibility
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.probe import ProbedDeviceState, ProbeResult, SshAccessStatus
from timecapsulesmb.transport.errors import SshError
from timecapsulesmb.transport.local import Router
from timecapsulesmb.transport.ssh import SshConnection


class CommandContextHelperTests(unittest.TestCase):
    def make_context(self) -> CommandContext:
        return CommandContext(mock.Mock(), "test", "test_started", "test_finished")

    def make_connection(self) -> SshConnection:
        return SshConnection("root@10.0.0.2", "pw", "-o foo")

    def make_supported_compatibility(self) -> DeviceCompatibility:
        return DeviceCompatibility(
            os_name="NetBSD",
            os_release="6.0",
            arch="evbarm",
            elf_endianness="little",
            payload_family="netbsd6_samba4",
            device_generation="netbsd6",
            supported=True,
            reason_code="supported_netbsd6",
            syap_candidates=("119",),
            model_candidates=("TimeCapsule8,119",),
        )

    def make_probe_state(self, compatibility: DeviceCompatibility | None = None) -> ProbedDeviceState:
        return ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
                error=None,
                os_name="NetBSD",
                os_release="6.0",
                arch="evbarm",
                elf_endianness="little",
                airport_model="TimeCapsule8,119",
                airport_syap="119",
            ),
            compatibility=compatibility or self.make_supported_compatibility(),
        )

    def test_prompt_without_input_ends_the_command_with_its_message(self) -> None:
        telemetry = mock.Mock()
        with mock.patch("builtins.input", side_effect=EOFError("EOF when reading a line")):
            with self.assertRaises(SystemExit) as raised:
                with CommandContext(telemetry, "test", "test_started", "test_finished") as context:
                    context.set_stage("confirm_reboot")
                    confirm("Continue?", default=True, noninteractive_message="Use `test --yes` to skip the prompt.")

        self.assertEqual(raised.exception.code, "Use `test --yes` to skip the prompt.")
        finished = telemetry.emit.call_args_list[-1].kwargs
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["stage"], "confirm_reboot")
        self.assertTrue(finished["error"].startswith("Use `test --yes` to skip the prompt.\nCaused by: EOF when reading a line"))

    def test_to_operation_callbacks_updates_command_context(self) -> None:
        context = self.make_context()

        with mock.patch("builtins.print") as print_mock:
            callbacks = context.to_operation_callbacks()
            callbacks.set_stage("reboot")
            callbacks.update_fields(reboot_was_attempted=True)
            callbacks.add_debug_fields(reboot_request_strategy="native_acp")
            callbacks.log("reboot requested")

        self.assertEqual(context.debug_stage, "reboot")
        self.assertEqual(context.finish_fields["reboot_was_attempted"], True)
        self.assertEqual(context.debug_fields["reboot_request_strategy"], "native_acp")
        print_mock.assert_called_once_with("reboot requested")

    def test_a_device_found_at_another_address_moves_the_connection(self) -> None:
        context = self.make_context()
        context.connection = SshConnection("root@10.0.0.2", "pw", "-o foo")

        with redirect_stdout(io.StringIO()) as output:
            context.to_operation_callbacks().update_fields(current_host="root@10.0.0.9")

        self.assertEqual(context.connection, SshConnection("root@10.0.0.9", "pw", "-o foo"))
        self.assertEqual(context.finish_fields["current_host"], "root@10.0.0.9")
        self.assertIn("Run `tcapsule configure` to save the device's new address (root@10.0.0.9).", output.getvalue())

    def cli_context_with(self, values: dict[str, str]) -> CommandContext:
        from tests.cli_support import app_config

        context = CommandContext(mock.Mock(), "deploy", "deploy_started", "deploy_finished", config=app_config(values))
        return context

    def test_a_cli_command_reaches_the_device_where_it_moved_by_the_saved_mac(self) -> None:
        from tests.cli_support import app_config

        context = self.cli_context_with({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", "TC_AIRPORT_MAC": "02-00-00-00-00-0A"})
        moved = app_config({"TC_HOST": "root@10.0.0.9", "TC_PASSWORD": "pw", "TC_AIRPORT_MAC": "02-00-00-00-00-0A"})
        with mock.patch("timecapsulesmb.services.runtime.follow_saved_device", return_value=(moved, None)) as follow:
            first = context.resolve_env_connection()
            second = context.resolve_env_connection()

        # Looked for once, with the normalized MAC, before the first connection.
        follow.assert_called_once()
        self.assertEqual(follow.call_args.args[1], "02:00:00:00:00:0a")
        self.assertEqual((first.host, second.host), ("root@10.0.0.9", "root@10.0.0.9"))

    def test_the_preflight_check_reuses_the_read_that_found_the_device(self) -> None:
        # Without it a CLI command reads the password twice, and when ACP does
        # not answer waits out both reads' retries.
        from tests.cli_support import app_config
        from timecapsulesmb.device.probe import AirportAcpReading
        reading = AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:0a")
        context = self.cli_context_with({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", "TC_AIRPORT_MAC": "02:00:00:00:00:0a"})
        moved = app_config({"TC_HOST": "root@10.0.0.9", "TC_PASSWORD": "pw", "TC_AIRPORT_MAC": "02:00:00:00:00:0a"})
        with mock.patch("timecapsulesmb.services.runtime.follow_saved_device", return_value=(moved, ("root@10.0.0.9", reading))):
            connection = context.resolve_env_connection()
        self.assertIs(context.reading_at(connection), reading)
        self.assertIsNone(context.reading_at(SshConnection("root@10.0.0.2", "pw", "")))

    def test_a_cli_configuration_without_a_mac_is_not_looked_for(self) -> None:
        context = self.cli_context_with({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        with mock.patch("timecapsulesmb.services.runtime.follow_saved_device") as follow:
            connection = context.resolve_env_connection()
        follow.assert_not_called()
        self.assertEqual(connection.host, "root@10.0.0.2")

    def test_a_malformed_saved_mac_is_a_configuration_error(self) -> None:
        context = self.cli_context_with({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", "TC_AIRPORT_MAC": "80:ea"})
        with self.assertRaises(ConfigError) as raised:
            context.resolve_env_connection()
        self.assertIn("TC_AIRPORT_MAC", str(raised.exception))

    def test_a_device_that_does_not_answer_says_what_to_run_next(self) -> None:
        from timecapsulesmb.services.runtime import DeviceAccessError

        cases = {
            ("device_unreachable", ""): ("Run `tcapsule discover`", "has no AirPort MAC"),
            ("device_unreachable", "02:00:00:00:00:0a"): ("Run `tcapsule discover`", None),
            # Silent with this computer on the same network may be a device
            # DHCP moved: without a MAC, commands cannot follow it.
            ("device_silent", ""): ("Unplug the device", "has no AirPort MAC"),
            ("device_silent", "02:00:00:00:00:0a"): ("Unplug the device", None),
            ("ssh_disabled", ""): ("tcapsule set-ssh --enable", None),
            ("auth_failed", ""): ("Run `tcapsule configure` again and enter the AirPort admin password.", None),
        }
        for (code, mac), (expected, extra) in cases.items():
            with self.subTest(code=code, mac=mac):
                context = self.cli_context_with({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", "TC_AIRPORT_MAC": mac})
                with self.assertRaises(SystemExit) as raised:
                    with context:
                        raise DeviceAccessError("The device is not answering at 10.0.0.2.", code=code)
                message = str(raised.exception.code)
                self.assertTrue(message.startswith("The device is not answering at 10.0.0.2."))
                if expected is None:
                    self.assertEqual(message, "The device is not answering at 10.0.0.2.")
                else:
                    self.assertIn(expected, message)
                self.assertEqual(extra is not None and extra in message, extra is not None)
                # Telemetry keeps the error as it was, without the hint.
                error = context.telemetry.emit.call_args.kwargs["error"]
                self.assertTrue(error.startswith("The device is not answering at 10.0.0.2."))
                self.assertNotIn("tcapsule", error)

    def exit_text(self, error: BaseException, *, command: str = "deploy", stage: str | None = None) -> str:
        context = CommandContext(mock.Mock(), command, f"{command}_started", f"{command}_finished")
        if stage:
            context.set_stage(stage)
        with self.assertRaises(SystemExit) as raised:
            with context:
                raise error
        return str(raised.exception.code)

    def test_next_steps_follow_the_message_numbered_after_a_blank_line(self) -> None:
        from timecapsulesmb.services.runtime import DeviceAccessError

        text = self.exit_text(DeviceAccessError("SSH is turned off on 10.0.0.2.", code="ssh_disabled"), command="doctor")
        self.assertEqual(
            text,
            "SSH is turned off on 10.0.0.2.\n\nNext steps:\n  1. Run `tcapsule set-ssh --enable`, then try again.",
        )

    def test_a_mac_refusing_the_command_gets_the_causes_instead_of_the_app_s_steps(self) -> None:
        from timecapsulesmb.checks.connection import CLI_NO_ROUTE_CHECKS
        from timecapsulesmb.services.runtime import DeviceAccessError

        for command in ("deploy", "fsck"):
            with self.subTest(command=command):
                text = self.exit_text(DeviceAccessError("Refused.", code="acp_no_route"), command=command)
                self.assertEqual(text, f"Refused.\n\n{CLI_NO_ROUTE_CHECKS}")

    def test_a_diagnosis_s_connect_errors_reach_telemetry_and_not_the_terminal(self) -> None:
        # The words leave the errno out; telemetry finds these cases by it.
        from timecapsulesmb.checks.connection import Attempt, Diagnosis, Evidence, Verdict
        from timecapsulesmb.services.runtime import connection_error

        refused = Attempt("[Errno 65] No route to host, without looking for the device")
        found = Diagnosis("10.0.0.2", Verdict.REFUSED_HERE, Evidence(ssh=refused, acp=refused, seen=(refused, refused)))
        context = CommandContext(mock.Mock(), "deploy", "deploy_started", "deploy_finished")
        with self.assertRaises(SystemExit) as raised:
            with context:
                raise connection_error(found)
        self.assertNotIn("Errno", str(raised.exception.code))
        self.assertIn(
            "Caused by: refused_here, turned_down/turned_down ([Errno 65] No route to host, without looking for the device)",
            context.telemetry.emit.call_args.kwargs["error"],
        )

    def test_a_command_suggests_an_unplug_only_for_what_the_device_did(self) -> None:
        from timecapsulesmb.checks.connection import Attempt, Diagnosis, Evidence, Verdict
        from timecapsulesmb.services.acp_ssh import ACPUnreachableError
        from timecapsulesmb.services.runtime import connection_error

        for error, unplug in (("timed out", True), ("[Errno 65] No route to host, for an unknown reason", False)):
            seen = Attempt(error)
            found = Diagnosis("10.0.0.2", Verdict.UNKNOWN, Evidence(ssh=seen, acp=seen, seen=(seen, seen)))
            # set-ssh and configure word an ACP failure themselves.
            context = CommandContext(mock.Mock(), "set-ssh", "set_ssh_started", "set_ssh_finished")
            for name, text in (
                ("deploy", self.exit_text(connection_error(found))),
                ("set-ssh", context.with_next_steps("x", ACPUnreachableError(found), code=found.code)),
            ):
                with self.subTest(error=error, command=name):
                    self.assertIn("Next steps:", text)
                    self.assertIs("unplug the device" in text, unplug)

    def test_a_command_records_which_app_started_it_on_a_mac_only(self) -> None:
        environment = {"__CFBundleIdentifier": "com.googlecode.iterm2", "SSH_CONNECTION": "10.0.0.9 5 10.0.0.2 22"}
        # That it ran over SSH, never the addresses.
        recorded = {"terminal_over_ssh": True, "terminal_bundle_id": "com.googlecode.iterm2"}
        for platform, expected in (("darwin", recorded), ("linux", {})):
            with self.subTest(platform=platform), mock.patch.dict("os.environ", environment), \
                    mock.patch("timecapsulesmb.telemetry.operation.sys.platform", platform):
                context = CommandContext(mock.Mock(), "deploy", "deploy_started", "deploy_finished")
                with context:
                    context.succeed()
                sent = context.telemetry.emit.call_args.kwargs
                self.assertEqual({key: value for key, value in sent.items() if key.startswith("terminal_")}, expected)

    def test_an_error_a_command_turned_into_its_exit_still_gets_its_steps(self) -> None:
        from timecapsulesmb.services.runtime import DeviceAccessError

        def exit_from_coded_error() -> None:
            try:
                raise DeviceAccessError("The AirPort admin password did not work.", code="auth_failed")
            except DeviceAccessError as exc:
                raise SystemExit(str(exc)) from exc

        context = CommandContext(mock.Mock(), "fsck", "fsck_started", "fsck_finished")
        with self.assertRaises(SystemExit) as raised:
            with context:
                exit_from_coded_error()
        self.assertTrue(str(raised.exception.code).startswith("The AirPort admin password did not work.\n\nNext steps:\n"))
        self.assertIn("Run `tcapsule configure`", str(raised.exception.code))
        # Telemetry keeps the error without the steps.
        self.assertEqual(context.telemetry.emit.call_args.kwargs["error"].splitlines()[0],
                         "The AirPort admin password did not work.")

    def test_a_connection_failure_without_a_code_gets_its_stage_s_steps_as_in_the_app(self) -> None:
        from timecapsulesmb.transport.errors import SshError

        text = self.exit_text(SshError("Connection reset."), stage="verify_payload_upload")
        self.assertEqual(text.split("\n\nNext steps:\n")[1].splitlines()[0], "  1. Wake the disk, then try again.")

    def test_an_ssh_timeout_keeps_its_own_advice_and_gets_no_steps(self) -> None:
        from timecapsulesmb.transport.errors import SshCommandTimeout

        text = self.exit_text(SshCommandTimeout("ssh command timed out after 30s"))
        self.assertNotIn("Next steps:", text)

    TIMEOUT_TEXT = "Timed out waiting for ssh command to finish: /usr/bin/acp -q MaSt"

    def wrapped_timeout(self, wrapper: BaseException) -> None:
        from timecapsulesmb.transport.errors import SshCommandTimeout
        try:
            raise SshCommandTimeout(self.TIMEOUT_TEXT)
        except SshCommandTimeout as exc:
            raise wrapper from exc

    def run_in_context(self, body) -> tuple[str | int, CommandContext]:
        context = CommandContext(mock.Mock(), "deploy", "deploy_started", "deploy_finished")
        with self.assertRaises(SystemExit) as raised:
            with context:
                body()
        return raised.exception.code, context

    def test_a_device_error_that_wrapped_a_timeout_gets_the_timeout_advice(self) -> None:
        from timecapsulesmb.transport.errors import ssh_timeout_slow_device_message

        slow = ssh_timeout_slow_device_message(None)
        for code in (None, "remote_error"):
            with self.subTest(code=code):
                text, context = self.run_in_context(
                    lambda: self.wrapped_timeout(DeviceError("The disks could not be read.", code=code)))
                # The advice first, then the error's own line, and no steps:
                # the advice says what to do.
                self.assertIn(slow, text)
                self.assertLess(text.index(slow), text.index("The disks could not be read."))
                self.assertNotIn("Next steps:", text)
                # Telemetry keeps the cause, which says what timed out.
                error = context.telemetry.emit.call_args.kwargs["error"]
                self.assertTrue(error.startswith(slow))
                self.assertIn("The disks could not be read.", error)
                self.assertIn(f"Caused by: {self.TIMEOUT_TEXT}", error)

    def test_a_mac_that_left_is_said_before_the_error_that_came_of_it(self) -> None:
        lan = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        for router, came_back, lead in (
            ("bb:00:00:00:00:09", None, "is on a different network than when it last reached the device"),
            ("bb:00:00:00:00:09", True, "The device restarted, but its result could not be checked."),
            ("aa:00:00:00:00:01", True, None),
        ):
            context = CommandContext(mock.Mock(), "deploy", "deploy_started", "deploy_finished")
            context.connection = SshConnection("root@10.0.0.2", "pw", "", home=HomeNetwork("aa:00:00:00:00:01"))
            context.update_fields(device_came_back_after_reboot=came_back)
            with self.subTest(router=router, came_back=came_back), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place",
                               return_value=NetworkPlace(lan, (Router("en0", "10.0.0.1", router),))), \
                    self.assertRaises(SystemExit) as raised:
                with context:
                    raise SshError("Connecting to the device failed, SSH error: Connection reset by peer")
            text = str(raised.exception.code)
            self.assertIn("Connection reset by peer", text)
            if lead is None:
                self.assertNotIn("could not be checked", text)
                continue
            self.assertLess(text.index(lead), text.index("Connection reset by peer"))
            self.assertIn("onnect this computer to the device's network", text)
            self.assertNotIn("nplug", text)

    def test_a_raw_timeout_keeps_its_text_once_in_telemetry(self) -> None:
        from timecapsulesmb.transport.errors import SshCommandTimeout, ssh_timeout_slow_device_message

        _text, context = self.run_in_context(lambda: (_ for _ in ()).throw(SshCommandTimeout(self.TIMEOUT_TEXT)))
        error = context.telemetry.emit.call_args.kwargs["error"]
        self.assertTrue(error.startswith(f"{ssh_timeout_slow_device_message(None)}\n{self.TIMEOUT_TEXT}\n\n"))
        self.assertEqual(error.count(self.TIMEOUT_TEXT), 1)
        self.assertNotIn("Caused by:", error)

    def test_a_cause_found_while_handling_a_timeout_keeps_its_own_steps(self) -> None:
        from timecapsulesmb.transport.errors import ssh_timeout_slow_device_message

        text, _context = self.run_in_context(
            lambda: self.wrapped_timeout(DeviceError("The device's disk stopped responding.",
                                                     code="disk_not_responding")))
        self.assertNotIn(ssh_timeout_slow_device_message(None), text)
        self.assertIn("Next steps:", text)

    def test_an_exit_a_command_made_from_a_wrapped_timeout_gets_the_timeout_advice(self) -> None:
        from timecapsulesmb.transport.errors import ssh_timeout_slow_device_message

        slow = ssh_timeout_slow_device_message(None)
        text, context = self.run_in_context(lambda: self.wrapped_timeout(SystemExit("Disk Repair stopped.")))
        self.assertIn(slow, text)
        self.assertLess(text.index(slow), text.index("Disk Repair stopped."))
        self.assertNotIn("Next steps:", text)
        # Telemetry keeps the command's own line.
        self.assertTrue(context.telemetry.emit.call_args.kwargs["error"].startswith("Disk Repair stopped."))

    def test_an_exit_made_from_a_coded_cause_found_while_handling_a_timeout_gets_its_steps(self) -> None:
        from timecapsulesmb.transport.errors import ssh_timeout_slow_device_message

        def exit_from_verdict() -> None:
            try:
                self.wrapped_timeout(DeviceError("The device's disk stopped responding.", code="disk_not_responding"))
            except DeviceError as exc:
                raise SystemExit(str(exc)) from exc

        text, _context = self.run_in_context(exit_from_verdict)
        self.assertNotIn(ssh_timeout_slow_device_message(None), text)
        self.assertIn("Next steps:", text)

    def test_a_numeric_exit_while_handling_a_timeout_adds_nothing(self) -> None:
        code, _context = self.run_in_context(lambda: self.wrapped_timeout(SystemExit(2)))
        self.assertEqual(code, 2)

    def test_an_exit_raised_from_none_gets_no_steps_of_the_error_it_hid(self) -> None:
        from timecapsulesmb.services.runtime import DeviceAccessError

        def cancel_while_handling() -> None:
            try:
                raise DeviceAccessError("The device is not answering.", code="device_unreachable")
            except DeviceAccessError:
                raise SystemExit("Deployment cancelled.") from None

        context = CommandContext(mock.Mock(), "deploy", "deploy_started", "deploy_finished")
        with self.assertRaises(SystemExit) as raised:
            with context:
                cancel_while_handling()
        self.assertEqual(str(raised.exception.code), "Deployment cancelled.")

    def test_a_numeric_exit_while_handling_a_coded_error_prints_no_steps(self) -> None:
        from timecapsulesmb.services.runtime import DeviceAccessError

        def exit_with_status() -> None:
            try:
                raise DeviceAccessError("The device is not answering.", code="device_unreachable")
            except DeviceAccessError:
                raise SystemExit(1)

        context = CommandContext(mock.Mock(), "deploy", "deploy_started", "deploy_finished")
        with self.assertRaises(SystemExit) as raised:
            with context:
                exit_with_status()
        self.assertEqual(raised.exception.code, 1)

    def test_an_exit_with_no_device_error_behind_it_prints_no_steps(self) -> None:
        self.assertEqual(self.exit_text(SystemExit("Deployment needs --yes.")), "Deployment needs --yes.")

    def test_configure_saves_the_new_address_so_it_prints_no_hint(self) -> None:
        context = CommandContext(mock.Mock(), "configure", "configure_started", "configure_finished")
        with redirect_stdout(io.StringIO()) as output:
            context.update_fields(current_host="root@10.0.0.9")

        self.assertEqual(output.getvalue(), "")

    def test_to_operation_callbacks_updates_context(self) -> None:
        context = self.make_context()

        context.to_operation_callbacks().set_stage("reboot")

        self.assertEqual(context.debug_stage, "reboot")

    def test_require_compatibility_uses_probe_state_without_runtime_reexport(self) -> None:
        context = self.make_context()
        context.connection = self.make_connection()
        context.probe_state = self.make_probe_state()

        compatibility = context.require_compatibility()

        self.assertEqual(compatibility.payload_family, "netbsd6_samba4")
        self.assertEqual(context.finish_fields["device_syap"], "119")
        self.assertEqual(context.finish_fields["device_model"], "TimeCapsule8,119")
        self.assertEqual(context.finish_fields["device_os_version"], "NetBSD 6.0 (evbarm)")

    def test_require_compatibility_says_why_ssh_did_not_log_in(self) -> None:
        context = self.make_context()
        context.connection = self.make_connection()
        context.probe_state = ProbedDeviceState(
            probe_result=ProbeResult(SshAccessStatus.CLOSED, "SSH is not reachable yet.", "", "", "", "unknown",
                                     ssh_port_error="[Errno 61] Connection refused"),
            compatibility=None,
        )

        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
            with self.assertRaises(DeviceError) as raised:
                context.require_compatibility()

        self.assertEqual(raised.exception.code, "ssh_disabled")
        self.assertIn("SSH is turned off", str(raised.exception))
        self.assertIsNone(context.compatibility)


class RequireCompatibilityPasswordTests(unittest.TestCase):
    """A terminal command whose SSH login was refused: what the AirPort
    service says of the same password, from the read the command took."""

    def test_a_password_acp_took_is_one_the_device_has_not_applied(self) -> None:
        from tests.reboot_support import acp_reading

        context = CommandContext(mock.Mock(), "deploy", "deploy_started", "deploy_finished")
        context.connection = SshConnection("root@10.0.0.2", "pw", "")
        context.probe_state = ProbedDeviceState(
            probe_result=ProbeResult(SshAccessStatus.AUTH_REJECTED, "Permission denied", "", "", "", "unknown"),
            compatibility=None,
        )
        with mock.patch.object(CommandContext, "reading_at", return_value=acp_reading(True)), \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp") as read, \
                self.assertRaises(DeviceError) as raised:
            context.require_compatibility()

        read.assert_not_called()
        self.assertEqual(raised.exception.code, "ssh_password_not_applied")


class JsonModeStdoutTests(unittest.TestCase):
    def make_context(self, *, json_output: bool) -> CommandContext:
        return CommandContext(mock.Mock(), "test", "test_started", "test_finished", args=SimpleNamespace(json=json_output))

    def run_in_context(self, body, *, json_output: bool) -> tuple[str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            with self.make_context(json_output=json_output):
                body()
        return stdout.getvalue(), stderr.getvalue()

    def test_json_mode_keeps_stdout_for_the_document(self) -> None:
        def body() -> None:
            print("Resolving deployment target...")
            print_json({"ok": True})
            print("local tool ssh is missing")

        stdout, stderr = self.run_in_context(body, json_output=True)

        self.assertEqual(json.loads(stdout), {"ok": True})
        self.assertEqual(stderr, "Resolving deployment target...\nlocal tool ssh is missing\n")

    def test_json_mode_sends_prompts_to_stderr(self) -> None:
        answers: list[str] = []
        with mock.patch("sys.stdin", io.StringIO("yes\n")):
            stdout, stderr = self.run_in_context(lambda: answers.append(input("Continue? ")), json_output=True)

        self.assertEqual(answers, ["yes"])
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "Continue? ")

    def test_without_json_everything_stays_on_stdout(self) -> None:
        def body() -> None:
            print("progress")
            print_json({"ok": True})

        stdout, stderr = self.run_in_context(body, json_output=False)

        self.assertEqual(stdout, 'progress\n{\n  "ok": true\n}\n')
        self.assertEqual(stderr, "")

    def test_context_without_args_leaves_stdout_alone(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            with CommandContext(mock.Mock(), "test", "test_started", "test_finished"):
                print("progress")
        self.assertEqual(stdout.getvalue(), "progress\n")

    def test_json_mode_restores_stdout_when_the_command_fails(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                with self.make_context(json_output=True):
                    raise ConfigError("missing TC_HOST")
            self.assertIs(sys.stdout, stdout)
            print("after")
        self.assertEqual(stdout.getvalue(), "after\n")

    def test_nested_json_contexts_write_the_document_to_the_real_stdout(self) -> None:
        def body() -> None:
            with self.make_context(json_output=True):
                print("inner progress")
                print_json({"inner": 1})

        stdout, stderr = self.run_in_context(body, json_output=True)

        self.assertEqual(json.loads(stdout), {"inner": 1})
        self.assertEqual(stderr, "inner progress\n")


if __name__ == "__main__":
    unittest.main()
