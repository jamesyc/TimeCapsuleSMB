"""The set-ssh command."""
from __future__ import annotations

import io
import ipaddress
import unittest
from contextlib import redirect_stdout
from unittest import mock
import timecapsulesmb.cli.main as cli_main_module
from timecapsulesmb.app.recovery import cli_steps
from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
from timecapsulesmb.cli import set_ssh
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.integrations.acp import ACPConnectionError
from timecapsulesmb.services.acp_ssh import SshTurnedOn
from timecapsulesmb.services.runtime import AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE
from timecapsulesmb.transport.errors import SshCommandTimeout
from timecapsulesmb.transport.ssh import SshConnection
from timecapsulesmb.cli.util import ANSI_RED, ANSI_RESET

from tests.cli_support import AUTH_FAILED_CLI_STEPS, CliTestCase
from tests.reboot_support import acp_password_answer, acp_reading, ssh_off_connect

# transport.local.connect_error_text of a connect this Mac refused itself.
TURNED_DOWN = "[Errno 65] No route to host, without looking for the device"


class CliSetSshTests(CliTestCase):
    def test_set_ssh_command_replaces_prep_device(self) -> None:
        self.assertIs(cli_main_module.COMMANDS["set-ssh"], set_ssh.main)
        self.assertNotIn("prep-device", cli_main_module.COMMANDS)

    def test_set_ssh_returns_error_when_env_missing(self) -> None:
        output = io.StringIO()
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config({}, exists=False)):
            with redirect_stdout(output):
                rc = set_ssh.main([])
        self.assertEqual(rc, 1)
        self.assertIn("Please run the `configure` command before running `set-ssh`.", output.getvalue())
        started = self.telemetry_payload("set_ssh_started")
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(started["command_id"], finished["command_id"])
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["set_ssh_action"], "missing_config")
        self.assertIn("stage=load_config", finished["error"])
        self.assertNotIn("TC_PASSWORD", finished["error"])

    def test_set_ssh_action_selection_covers_cli_modes(self) -> None:
        cases = [
            (False, False, False, set_ssh.SetSshAction.ENABLE),
            (False, False, True, set_ssh.SetSshAction.PROMPT_DISABLE),
            (True, False, False, set_ssh.SetSshAction.ENABLE),
            (True, False, True, set_ssh.SetSshAction.ENABLE_NOOP),
            (False, True, False, set_ssh.SetSshAction.DISABLE_NOOP),
            (False, True, True, set_ssh.SetSshAction.DISABLE),
        ]
        for explicit_enable, explicit_disable, ssh_open, expected in cases:
            with self.subTest(
                explicit_enable=explicit_enable,
                explicit_disable=explicit_disable,
                ssh_open=ssh_open,
            ):
                self.assertIs(
                    set_ssh.select_set_ssh_action(
                        explicit_enable=explicit_enable,
                        explicit_disable=explicit_disable,
                        ssh_open=ssh_open,
                    ),
                    expected,
                )

    def test_a_mac_that_refuses_the_look_is_not_told_ssh_is_off(self) -> None:
        # The look at port 22 failed here, not on the device.
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        for argv in (["--status"], ["--disable"]):
            output = io.StringIO()
            with self.subTest(argv=argv), \
                    mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)), \
                    mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=TURNED_DOWN), \
                    redirect_stdout(output), self.assertRaises(SystemExit) as raised:
                set_ssh.main(argv)
            self.assertNotIn("disabled", output.getvalue())
            self.assertIn("did not let tcapsule connect to 10.0.0.2.", str(raised.exception.code))
            self.assertIn("Things to check:", str(raised.exception.code))
            self.assertIn("[Errno 65]", self.telemetry_payload("set_ssh_finished")["error"])

    def test_turning_ssh_on_leaves_that_question_to_the_port_probe(self) -> None:
        # Asked twice, a device that is off and saved by name costs seconds more.
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        for argv in (["--enable"], []):
            with self.subTest(argv=argv), \
                    mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)), \
                    mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=TURNED_DOWN), \
                    mock.patch("timecapsulesmb.cli.set_ssh.settled_ssh_status") as settled, \
                    mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight",
                               side_effect=ACPConnectionError("Could not connect to ACP.")) as enable, \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(set_ssh.main(argv), 1)
            enable.assert_called_once()
            # What the look got goes along, so it is not made again.
            self.assertEqual(enable.call_args.kwargs["ssh_error"], TURNED_DOWN)
            settled.assert_not_called()

    def run_with_silent_ssh(self, argv: list[str], *, answer: str | None):
        """set-ssh where ACP opens and SSH answers nobody, not even ssh;
        `answer` is typed at a question, None for no question expected."""
        output, typed = io.StringIO(), mock.Mock(side_effect=[answer] if answer is not None else AssertionError("asked"))
        connect = mock.Mock(side_effect=lambda _host, port, _timeout: "timed out" if port == 22 else None)
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)), \
                mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", connect), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", connect), \
                mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug, \
                mock.patch("timecapsulesmb.cli.runtime.read_terminal_line", typed), \
                mock.patch.object(self.device, "ssh_open", False), redirect_stdout(output):
            rc = set_ssh.main(argv)
        return rc, output.getvalue(), set_dbug.called and "request" in self.device.calls, typed

    def test_disabling_ssh_that_answers_nobody_does_not_suggest_turning_it_on(self) -> None:
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        def connect(_host: str, port: int, _timeout: float) -> str | None:
            return "timed out" if port == 22 else None

        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)), \
                mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", side_effect=connect), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=connect), \
                redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as raised:
            set_ssh.main(["--disable"])
        self.assertIn("its SSH port does not", str(raised.exception.code))
        self.assertIn("Wait 2 minutes, then try again.", str(raised.exception.code))
        self.assertNotIn("--enable", str(raised.exception.code))

    def test_ssh_that_answers_nobody_is_turned_on_only_with_a_yes(self) -> None:
        # It may be on already, and turning it on restarts the device.
        for argv, answer, rc, restarted in (
            ([], "n", 0, False), ([], "", 0, False), (["--no-input"], None, 1, False),
            ([], "y", 0, True), (["--yes"], None, 0, True), (["--enable"], None, 0, True), (["--enable", "--no-input"], None, 0, True),
        ):
            with self.subTest(argv=argv, answer=answer):
                self.device.calls.clear()
                self.device.requested_at = None
                got, text, changed, typed = self.run_with_silent_ssh(argv, answer=answer)
                self.assertEqual((got, changed), (rc, restarted), text)
                self.assertEqual("Nothing was changed." in text, not restarted)
                if answer is not None:
                    self.assertIn("SSH on 10.0.0.2 did not answer.", typed.call_args.args[0])

    def test_set_ssh_enable_flow_succeeds(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"):
                with mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)) as enable_ssh_mock:
                    with mock.patch.object(self.device, "ssh_open", False):
                        with redirect_stdout(output):
                            rc = set_ssh.main([])
        self.assertEqual(rc, 0)
        enable_ssh_mock.assert_called_once()
        self.assertIn("SSH is configured", output.getvalue())
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["result"], "success")
        self.assertEqual(finished["set_ssh_action"], "enable_ssh")
        self.assertEqual(finished["ssh_initially_reachable"], False)
        self.assertEqual(finished["ssh_final_reachable"], True)

    def test_set_ssh_status_requires_only_host(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=None):
                with mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)) as enable_mock:
                    with mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh") as disable_mock:
                        with redirect_stdout(output):
                            rc = set_ssh.main(["--status"])

        self.assertEqual(rc, 0)
        self.assertIn("SSH enabled.", output.getvalue())
        enable_mock.assert_not_called()
        disable_mock.assert_not_called()
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["set_ssh_action"], "status")

    def test_set_ssh_explicit_enable_is_noop_when_already_enabled(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=None):
                with mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)) as enable_mock:
                    with redirect_stdout(output):
                        rc = set_ssh.main(["--enable"])

        self.assertEqual(rc, 0)
        self.assertIn("SSH already enabled.", output.getvalue())
        enable_mock.assert_not_called()

    def test_set_ssh_explicit_disable_is_noop_when_already_disabled(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", side_effect=ssh_off_connect):
                with mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh") as disable_mock:
                    with redirect_stdout(output):
                        rc = set_ssh.main(["--disable"])

        self.assertEqual(rc, 0)
        self.assertIn("SSH already disabled.", output.getvalue())
        disable_mock.assert_not_called()

    def test_set_ssh_no_wait_skips_enable_verification(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"):
                with mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)) as enable_mock:
                    with redirect_stdout(output):
                        rc = set_ssh.main(["--enable", "--no-wait"])

        self.assertEqual(rc, 0)
        enable_mock.assert_called_once()
        self.assertEqual(self.device.calls, ["request"])
        self.assertIn("SSH enable requested; not waiting for SSH to open.", output.getvalue().splitlines())
        self.assertNotIn("Summary(", output.getvalue())

    def test_set_ssh_disable_no_wait_prints_the_request_summary(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=None):
                with mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh") as disable_mock:
                    with redirect_stdout(output):
                        rc = set_ssh.main(["--disable", "--yes", "--no-wait"])

        self.assertEqual(rc, 0)
        disable_mock.assert_called_once()
        self.assertEqual(self.device.calls, ["request"])
        self.assertIn(
            "SSH disable requested; not waiting for reboot or verifying SSH stays closed.",
            output.getvalue().splitlines(),
        )
        self.assertNotIn("Summary(", output.getvalue())
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["result"], "success")
        self.assertEqual(finished["set_ssh_action"], "disable_ssh")

    def test_set_ssh_enable_exception_emits_failure_stage(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"):
                with mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=RuntimeError("ACP failed")):
                    with redirect_stdout(output):
                        rc = set_ssh.main([])
        self.assertEqual(rc, 1)
        message = "Failed to enable SSH via ACP: ACP failed"
        self.assertIn(f"{ANSI_RED}Failed to enable SSH via ACP:{ANSI_RESET}", output.getvalue())
        self.assertIn("ACP failed", output.getvalue())
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["set_ssh_action"], "enable_ssh")
        self.assertIn("stage=probe_ssh", finished["error"])
        self.assertIn(message, finished["error"])
        self.assertNotIn(ANSI_RED, finished["error"])

    def test_set_ssh_enable_stops_when_acp_port_is_closed(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.99", "TC_PASSWORD": "pw"}
        # The error advice must not depend on the runner having a LAN interface.
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=NetworkPlace(
                    (LocalInterfaceNetwork("en0", "192.0.2.5", ipaddress.ip_network("192.0.2.0/24")),), ())):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"):
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="Connection refused"):
                    with mock.patch("timecapsulesmb.services.acp_ssh.time.sleep") as sleep:
                        with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_mock:
                            with redirect_stdout(output):
                                rc = set_ssh.main([])

        self.assertEqual(rc, 1)
        self.assertEqual(sleep.call_args_list, [mock.call(2.0), mock.call(2.0)])
        enable_mock.assert_not_called()
        rendered = output.getvalue()
        self.assertIn(f"{ANSI_RED}Failed to enable SSH via ACP:{ANSI_RESET}", rendered)
        self.assertIn("Could not connect to ACP.", rendered)
        self.assertIn("\nNo answer from 10.0.0.99:5009.", rendered)
        # The address is off this computer's networks: the CLI says what the app
        # says for device_off_network.
        self.assertIn(
            "\n\nNext steps:\n  1. Check the address, or connect this computer to the device's network", rendered,
        )
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertIn("stage=acp_port_probe", finished["error"])
        self.assertIn("Failed to enable SSH via ACP: Could not connect to ACP.", finished["error"])
        self.assertIn("\nNo answer from 10.0.0.99:5009.", finished["error"])
        self.assertIn("acp_port_probe_attempts=3", finished["error"])
        self.assertIn("acp_port_probe_last_error=Connection refused", finished["error"])

    def test_set_ssh_enable_port_preflight_runs_enable_after_open_port(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"):
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                    with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_mock:
                        with mock.patch.object(self.device, "ssh_open", False):
                            with redirect_stdout(output):
                                rc = set_ssh.main([])

        self.assertEqual(rc, 0)
        enable_mock.assert_called_once()
        self.assertIn("SSH is configured", output.getvalue())

    def test_set_ssh_enable_failure_reports_acp_error_without_bootstrap_guidance(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        error = "ACP command failed with error_code -0x1234 (likely wrong AirPort admin password)"
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"):
                with mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=RuntimeError(error)):
                    with redirect_stdout(output):
                        rc = set_ssh.main([])

        self.assertEqual(rc, 1)
        rendered = output.getvalue()
        self.assertIn(f"{ANSI_RED}Failed to enable SSH via ACP:{ANSI_RESET}", rendered)
        self.assertIn(error, rendered)
        self.assertNotIn("./tcapsule bootstrap", rendered)
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertIn(f"Failed to enable SSH via ACP: {error}", finished["error"])
        self.assertNotIn(ANSI_RED, finished["error"])

    def test_set_ssh_enable_with_a_stuck_acpd_says_to_unplug_the_device(self) -> None:
        # ACP's port drops every connect while port 22 refuses at once.
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)), \
                mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"), \
                mock.patch(
                    "timecapsulesmb.checks.connection.tcp_connect_error",
                    side_effect=lambda _host, port, _timeout: "[Errno 61] Connection refused" if port == 22 else "timed out",
                ), \
                mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_mock:
            with redirect_stdout(output):
                rc = set_ssh.main([])

        self.assertEqual(rc, 1)
        enable_mock.assert_not_called()
        rendered = output.getvalue()
        self.assertIn("The device answers on the network, but its AirPort service does not.", rendered)
        self.assertIn(
            "Next steps:\n"
            "  1. Unplug the device, wait 10 seconds and plug it back in.\n"
            "  2. Wait 2 minutes for the device to start up, then try again.",
            rendered,
        )

    def test_set_ssh_enable_that_nothing_answers_gives_the_apps_unreachable_steps(self) -> None:
        # The app reports device_unreachable for the port probe
        # (services.set_ssh.enable_failure_code), and so does the CLI, whose
        # steps then include the terminal app's setting on a Mac.
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)), \
                mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="[Errno 65] No route to host"), \
                mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_mock:
            with redirect_stdout(output):
                rc = set_ssh.main([])

        self.assertEqual(rc, 1)
        enable_mock.assert_not_called()
        rendered = output.getvalue()
        self.assertIn("Could not connect to ACP.", rendered)
        steps = (
            *cli_steps("set-ssh", ErrorCode.DEVICE_UNREACHABLE),
            # This configuration has no saved MAC to look the device up by.
            "This configuration has no AirPort MAC: run `tcapsule configure` once, so commands find the device "
            "when its address changes.",
        )
        numbered = "\n".join(f"  {index}. {step}" for index, step in enumerate(steps, 1))
        self.assertIn(f"\n\nNext steps:\n{numbered}", rendered)
        self.assertIn("Run `tcapsule discover` to see which AirPorts answer on this network.", rendered)
        self.assertIn("stage=acp_port_probe", self.telemetry_payload("set_ssh_finished")["error"])

    def test_set_ssh_enable_on_the_saved_routers_network_with_nothing_answering_is_a_silent_device(self) -> None:
        # configure saved the router toward the device; it is still the router
        # here and nothing answers on either port: the device is off or stuck,
        # and unplugging it comes first.
        from timecapsulesmb.transport.local import Router

        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", "TC_LAN_ROUTER_MAC": "AA:00:00:00:00:01"}
        here = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        place = NetworkPlace(here, (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)), \
                mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                mock.patch("timecapsulesmb.services.acp_ssh.time.sleep"), \
                mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_mock:
            with redirect_stdout(output):
                rc = set_ssh.main([])

        self.assertEqual(rc, 1)
        enable_mock.assert_not_called()
        steps = (
            *cli_steps("set-ssh", ErrorCode.DEVICE_SILENT),
            "This configuration has no AirPort MAC: run `tcapsule configure` once, so commands find the device "
            "when its address changes.",
        )
        numbered = "\n".join(f"  {index}. {step}" for index, step in enumerate(steps, 1))
        self.assertIn(f"\n\nNext steps:\n{numbered}", output.getvalue())

    def test_set_ssh_disable_failure_is_reported_as_ssh_error(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        error = "on-device acp failed"
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=None):
                with mock.patch("builtins.input", return_value="y"):
                    with mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh", side_effect=RuntimeError(error)):
                        with redirect_stdout(output):
                            rc = set_ssh.main([])

        self.assertEqual(rc, 1)
        rendered = output.getvalue()
        self.assertIn(f"{ANSI_RED}Failed to disable SSH over SSH:{ANSI_RESET}", rendered)
        self.assertIn(error, rendered)
        self.assertNotIn("AirPyrt", rendered)
        self.assertNotIn("./tcapsule bootstrap", rendered)
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertIn(f"Failed to disable SSH over SSH: {error}", finished["error"])
        self.assertNotIn("AirPyrt", finished["error"])
        self.assertNotIn(ANSI_RED, finished["error"])

    def test_set_ssh_legacy_enabled_state_can_leave_ssh_enabled(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=None):
                with mock.patch("builtins.input", return_value="n"):
                    with mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh") as disable_mock:
                        with redirect_stdout(output):
                            rc = set_ssh.main([])

        self.assertEqual(rc, 0)
        self.assertIn("Leaving SSH enabled.", output.getvalue())
        disable_mock.assert_not_called()
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["result"], "success")
        self.assertEqual(finished["set_ssh_action"], "leave_enabled")
        self.assertEqual(finished["ssh_final_reachable"], True)

    def run_disable(self, argv: list[str], *, answer: str = "y"):
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw", "TC_SSH_OPTS": "-o ServerAliveInterval=5"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=None):
                with mock.patch("builtins.input", return_value=answer) as input_mock:
                    with mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh") as disable_mock:
                        with redirect_stdout(output):
                            rc = set_ssh.main(argv)
        return rc, output.getvalue(), disable_mock, input_mock

    def test_set_ssh_disable_refuses_a_password_the_device_would_reject_before_changing_anything(self) -> None:
        # Both the prompted (legacy) and the explicit --disable path: SSH is
        # not turned off and no reboot is requested with a password ACP rejects.
        for argv in ([], ["--disable"]):
            with self.subTest(argv=argv):
                compare = acp_password_answer(False)
                self.device.calls.clear()
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
                    with self.assertRaises(SystemExit) as raised:
                        self.run_disable(argv)

                self.assertEqual(str(raised.exception.code), AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE + AUTH_FAILED_CLI_STEPS)
                compare.assert_called_once()
                self.assertNotIn("request", self.device.calls)
                finished = self.telemetry_payload("set_ssh_finished")
                self.assertEqual(finished["result"], "failure")
                # The check's own stage, not the question's.
                self.assertIn("stage=probe_ssh", finished["error"])

    def test_set_ssh_answered_no_reads_nothing_from_the_device(self) -> None:
        # The check can wait minutes for one of Apple's own programs, and stop it.
        compare = acp_password_answer(True)
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare), \
                mock.patch("timecapsulesmb.cli.set_ssh.require_acpd_ready") as ready:
            rc, text, disable_mock, _input = self.run_disable([], answer="n")

        self.assertEqual(rc, 0)
        self.assertIn("Leaving SSH enabled.", text)
        ready.assert_not_called()
        compare.assert_not_called()
        disable_mock.assert_not_called()

    def test_set_ssh_disable_checks_the_password_after_the_prompt(self) -> None:
        self.device.ssh_up_after_boot = None
        order: list[str] = []
        compare = mock.Mock(side_effect=lambda *_a, **_k: order.append("compare") or acp_reading(True))
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
            with mock.patch("timecapsulesmb.cli.set_ssh.confirm", side_effect=lambda *_a, **_k: order.append("prompt") or True):
                rc, _text, disable_mock, _input = self.run_disable([])

        self.assertEqual(rc, 0)
        self.assertEqual(order, ["prompt", "compare"])
        disable_mock.assert_called_once()

    def test_set_ssh_disable_that_is_not_confirmed_says_to_run_it_again(self) -> None:
        output = io.StringIO()
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)), \
                mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value=None), \
                mock.patch("timecapsulesmb.services.set_ssh.run_ssh",
                           side_effect=SshCommandTimeout("Timed out waiting for ssh command to finish: remove")), \
                redirect_stdout(output):
            rc = set_ssh.main(["--disable", "--yes"])

        self.assertEqual(rc, 1)
        self.assertIn("The device did not confirm that SSH stays off after its next restart.", output.getvalue())
        self.assertIn("Run `tcapsule set-ssh --disable` again.", output.getvalue())
        self.assertNotIn("doctor", output.getvalue())
        self.assertNotIn("request", self.device.calls)

    def test_set_ssh_disable_fails_when_the_device_never_restarts(self) -> None:
        self.device.reboots = False
        rc, text, _disable, _input = self.run_disable([])

        self.assertEqual(rc, 1)
        self.assertIn("Failed to verify SSH disable:", text)
        self.assertIn("Reboot was requested but the device did not restart.", text)
        self.assertNotIn("tcp 22", self.device.calls)
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["set_ssh_action"], "disable_ssh")
        self.assertIn("stage=wait_for_reboot_down", finished["error"])

    def test_set_ssh_disable_fails_when_device_does_not_come_back(self) -> None:
        self.device.kernel_after = 10_000
        rc, text, _disable, _input = self.run_disable([])

        self.assertEqual(rc, 1)
        self.assertIn("Device went down after disable request but did not come back within timeout.", text)
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["set_ssh_action"], "disable_ssh")
        self.assertIn("stage=wait_for_reboot_up", finished["error"])

    def test_set_ssh_disable_whose_reboot_leaves_apple_acpd_torn_down_says_to_unplug(self) -> None:
        # The old boot's sshd still answers: that is the hang, not SSH reopening.
        self.device.acpd_hangs = True
        rc, text, _disable, _input = self.run_disable([])

        self.assertEqual(rc, 1)
        self.assertIn("Apple ACPd is broken", text)
        self.assertNotIn("Disable did not persist", text)
        # Asked while the wait went on, and nobody unplugged it.
        self.assertIn("Unplug the device, wait 10 seconds and plug it back in.", text)
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["result"], "failure")
        self.assertIn("stage=wait_for_reboot_up", finished["error"])

    def test_set_ssh_disable_fails_when_ssh_reopens(self) -> None:
        self.device.ssh_up_after_boot = 10.0
        rc, text, disable_ssh_mock, _input = self.run_disable([])

        self.assertEqual(rc, 1)
        disable_ssh_mock.assert_called_once_with(
            SshConnection("root@10.0.0.2", "pw", "-o ServerAliveInterval=5"),
            log=print,
        )
        self.assertIn("SSH reopened after reboot. Disable did not persist.", text)
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["result"], "failure")
        self.assertEqual(finished["set_ssh_action"], "disable_ssh")
        self.assertEqual(finished["ssh_initially_reachable"], True)
        self.assertNotIn("device_came_back_after_reboot", finished)
        self.assertIn("stage=wait_for_reboot_up", finished["error"])

    def test_set_ssh_disable_records_the_reboot_cycle_in_telemetry(self) -> None:
        # A device that never comes back is the case the measurement explains.
        self.device.kernel_after = 10_000
        rc, _text, _disable, _input = self.run_disable([])

        self.assertEqual(rc, 1)
        execution = self.telemetry_payload("set_ssh_finished")["execution"]
        cycle = execution["measurements"]["reboot_cycle"][0]
        self.assertEqual(cycle["result"], "did_not_come_back_up")
        self.assertFalse(cycle["expect_ssh"])
        self.assertIn("down_seen_after_sec", cycle)
        self.assertEqual(execution["measurements"]["reboot_request"][0]["strategy"], "network_acp")

    def test_set_ssh_enable_records_the_reboot_cycle_in_telemetry(self) -> None:
        values = {"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"}
        with mock.patch("timecapsulesmb.cli.set_ssh.load_env_config", return_value=self.make_app_config(values)):
            with mock.patch("timecapsulesmb.services.set_ssh.tcp_connect_error", return_value="[Errno 61] Connection refused"):
                with mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)):
                    with mock.patch.object(self.device, "ssh_open", False):
                        with redirect_stdout(io.StringIO()):
                            rc = set_ssh.main([])

        self.assertEqual(rc, 0)
        cycle = self.telemetry_payload("set_ssh_finished")["execution"]["measurements"]["reboot_cycle"][0]
        self.assertEqual(cycle["result"], "success")
        self.assertTrue(cycle["expect_ssh"])
        self.assertIn("ssh_ready_after_sec", cycle)

    def test_set_ssh_disable_flow_confirms_ssh_disabled(self) -> None:
        self.device.ssh_up_after_boot = None
        rc, text, _disable, _input = self.run_disable([])

        self.assertEqual(rc, 0)
        self.assertIn("SSH disabled (remains closed after reboot)", text)
        # The uptime proved the reboot before port 22 was checked.
        self.assertTrue(self.device.served_new_boot)
        self.assertEqual(self.device.calls.count("tcp 22"), 1)
        finished = self.telemetry_payload("set_ssh_finished")
        self.assertEqual(finished["result"], "success")
        self.assertEqual(finished["set_ssh_action"], "disable_ssh")
        self.assertEqual(finished["device_came_back_after_reboot"], True)
        self.assertEqual(finished["ssh_final_reachable"], False)

    def test_set_ssh_yes_disables_legacy_enabled_state_without_prompt(self) -> None:
        self.device.ssh_up_after_boot = None
        rc, _text, disable_mock, input_mock = self.run_disable(["--yes"])

        self.assertEqual(rc, 0)
        input_mock.assert_not_called()
        disable_mock.assert_called_once()

if __name__ == "__main__":
    unittest.main()
