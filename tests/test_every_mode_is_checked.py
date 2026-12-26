"""Every command that works on the device's disks looks at the device first
(services.runtime.require_ready), in each of its modes: a list or a dry run
meets the same closed port or stuck disk, and without the look it ends in ssh's
own words with no steps. Uninstall's dry run alone reads nothing from the
device, so it needs none. A mode added without the look fails here, and so does
one left out of the table."""
from __future__ import annotations

import argparse
import contextlib
import io
import unittest
from dataclasses import replace
from unittest import mock

from tests.cli_support import CliTestCase
from tests.reboot_support import acp_reading
from tests.test_app_api import CollectingSink
from timecapsulesmb.app import ops, service
from timecapsulesmb.cli import context as cli_context
from timecapsulesmb.cli.context import cli_error_code
from timecapsulesmb.cli.main import COMMANDS
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.processes import PS_LISTING_END

# The modes of the app's operations and the CLI's commands that work on the
# device's disks. True: the mode restarts the device; None: it asks nothing of it.
APP_MODES: dict[str, tuple[tuple[dict[str, object], bool | None], ...]] = {
    "fsck": (
        ({"list_volumes": True}, False), ({"dry_run": True, "volume": "dk2"}, False),
        ({"no_reboot": True, "volume": "dk2"}, False), ({"no_wait": True, "volume": "dk2"}, True),
        ({"mount_wait": 5}, True), ({}, True),
    ),
    "uninstall": (
        ({"dry_run": True}, None), ({"dry_run": True, "mount_wait": 5}, None), ({"no_reboot": True}, False),
        ({"no_wait": True}, True), ({}, True),
    ),
    "wipe-disk": (({}, True),),
}
CLI_MODES: dict[str, tuple[tuple[tuple[str, ...], bool | None], ...]] = {
    "fsck": ((("--no-reboot", "--volume", "dk2"), False), (("--no-wait",), True), ((), True)),
    "uninstall": (
        (("--dry-run",), None), (("--dry-run", "--json"), None), (("--no-reboot",), False),
        (("--no-wait", "--mount-wait", "5"), True), ((), True),
    ),
    "wipe-internal-disk": ((("--dry-run",), False), ((), True)),
}
# The rest: they open no device, look for one, or find out themselves why it
# does not answer, with tests of their own.
NO_DISK_WORK = {
    "activate", "api", "bootstrap", "capabilities", "configure", "deploy", "discover", "doctor", "flash", "paths",
    "reachability", "set-ssh", "set-telemetry", "update-config-settings", "validate-install", "version-check",
}
# Flags that change what is asked or where the settings are, not what is done.
CLI_ASKING_FLAGS = {"--help", "--config", "--yes", "--no-input"}

REFUSED = "[Errno 61] Connection refused"
DOWN = "[Errno 64] Host is down"
SILENT = "timed out"
HOSTS = ("10.0.0.2", "fd00::2", "fe80::2%en0", "capsule.local")


class ReachedTheDevice(AssertionError):
    """A command was sent to the device."""


class EveryModeIsCheckedTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.app.service.TelemetryClient.from_config", return_value=self._telemetry_client))

    @contextlib.contextmanager
    def answering(self, host: str, *, port22: str | None, acp: str | None = None, listing: str = f"{PS_LISTING_END}\n"):
        """A device whose ports answer so (None: connected) and that lists
        these processes. Any other command sent to it raises."""
        config = self.make_app_config(self.make_valid_env(TC_HOST=f"root@{host}"))
        answers = {22: port22, 5009: acp}
        sent = mock.Mock(side_effect=ReachedTheDevice)
        with contextlib.ExitStack() as stack:
            for target in ("app.ops.common", "cli.fsck", "cli.uninstall", "cli.wipe_disk"):
                stack.enter_context(mock.patch(f"timecapsulesmb.{target}.load_env_config", return_value=config))
            stack.enter_context(mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value=port22))
            stack.enter_context(mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                                           side_effect=lambda _host, port, *_args, **_kwargs: answers[port]))
            # Of the computer the tests run on: a Linux one has no en0.
            stack.enter_context(mock.patch(
                "timecapsulesmb.checks.connection.link_local_interface_gone", return_value=None))
            stack.enter_context(mock.patch(
                "timecapsulesmb.device.probe.read_airport_acp",
                return_value=acp_reading(True) if acp is None else replace(acp_reading(None), error=acp)))
            stack.enter_context(mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing))
            stack.enter_context(mock.patch("timecapsulesmb.transport.ssh.run_process", sent))
            # The model read that names the device in the CLI's questions.
            stack.enter_context(mock.patch.object(cli_context, "probe_remote_airport_identity_conn"))
            yield sent

    def run_app(self, operation: str, params: dict[str, object]) -> str:
        sink = CollectingSink()
        self.assertEqual(service.run_api_request({"operation": operation, "params": params}, sink.sink), 1)
        [error] = sink.events_of_type("error")
        self.assertTrue(error["recovery"]["actions"], error)
        return str(error["code"])

    def run_cli_mode(self, command: str, argv: tuple[str, ...]) -> str:
        """The code whose steps the command printed."""
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as raised:
            COMMANDS[command](list(argv))
        self.assertIn("Next steps:", str(raised.exception))
        return str(cli_error_code(raised.exception))

    def every_mode(self):
        """Every mode that works on the device."""
        for operation, modes in APP_MODES.items():
            for params, restarts in modes:
                if restarts is not None:
                    yield f"app {operation} {params}", restarts, lambda o=operation, p=params: self.run_app(o, dict(p))
        for command, cli_modes in CLI_MODES.items():
            for argv, restarts in cli_modes:
                if restarts is not None:
                    yield f"tcapsule {command} {argv}", restarts, lambda c=command, a=argv: self.run_cli_mode(c, a)

    def test_a_mode_that_asks_nothing_of_the_device_works_without_it(self) -> None:
        shown = []
        for device in ({"port22": DOWN, "acp": DOWN}, {"port22": REFUSED},
                       {"port22": None, "listing": "  204 1 204 D 572 tstile 0:03.00 diskd\n"}):
            for operation, modes in APP_MODES.items():
                for params in (dict(params) for params, restarts in modes if restarts is None):
                    sink = CollectingSink()
                    with self.subTest(operation, params=params, device=device), \
                            self.answering("10.0.0.2", **device) as sent, \
                            mock.patch("timecapsulesmb.services.runtime.require_ready", side_effect=ReachedTheDevice):
                        rc = service.run_api_request({"operation": operation, "params": params}, sink.sink)
                        self.assertEqual(rc, 0, sink.events)
                        [result] = sink.events_of_type("result")
                        self.assertEqual(result["payload"]["host"], "root@10.0.0.2")
                        sent.assert_not_called()
                        shown.append(operation)
            for command, cli_modes in CLI_MODES.items():
                for argv in (argv for argv, restarts in cli_modes if restarts is None):
                    output = io.StringIO()
                    with self.subTest(command, argv=argv, device=device), \
                            self.answering("10.0.0.2", **device) as sent, \
                            mock.patch("timecapsulesmb.services.runtime.require_ready", side_effect=ReachedTheDevice), \
                            contextlib.redirect_stdout(output):
                        self.assertEqual(COMMANDS[command](list(argv)), 0)
                        self.assertIn("root@10.0.0.2", output.getvalue())
                        sent.assert_not_called()
                        shown.append(command)
        self.assertEqual(set(shown), {"uninstall"})

    def test_a_device_that_does_not_let_this_computer_in_is_named_before_any_command(self) -> None:
        for host in HOSTS:
            for name, ports, code in (
                ("SSH is off", {"port22": REFUSED}, ErrorCode.SSH_DISABLED),
                ("the device is down", {"port22": DOWN, "acp": DOWN}, ErrorCode.DEVICE_UNREACHABLE),
                ("nothing answers", {"port22": SILENT, "acp": SILENT}, ErrorCode.DEVICE_UNREACHABLE),
            ):
                for mode, _restarts, run in self.every_mode():
                    with self.subTest(mode, host=host, device=name), self.answering(host, **ports) as sent:
                        self.assertEqual(run(), code)
                        sent.assert_not_called()

    def test_a_device_held_up_is_named_before_its_disks_are_read(self) -> None:
        # A stuck disk process lists no internal disk, so a dry run of the
        # wipe called the disk missing.
        stuck = f"  204 1 204 D 572 tstile 0:03.00 diskd\n{PS_LISTING_END}\n"
        for listing, code in ((stuck, ErrorCode.DISK_NOT_RESPONDING),
                              ("sh: Cannot fork\n", ErrorCode.DEVICE_CANNOT_START_PROGRAMS)):
            for mode, _restarts, run in self.every_mode():
                with self.subTest(mode, code=code), self.answering("10.0.0.2", port22=None, listing=listing) as sent:
                    self.assertEqual(run(), code)
                    sent.assert_not_called()

    def test_only_a_restart_needs_the_password(self) -> None:
        # Key-only SSH does for a list, a dry run and work without a restart;
        # AirPort ACP, which restarts the device, takes a password only.
        for mode, restarts, run in self.every_mode():
            with self.subTest(mode), self.answering("10.0.0.2", port22=REFUSED), \
                    mock.patch("timecapsulesmb.app.ops.common.resolve_env_connection",
                               side_effect=ReachedTheDevice) as app_connection, \
                    mock.patch("timecapsulesmb.services.runtime.resolve_env_connection",
                               side_effect=ReachedTheDevice) as cli_connection:
                with contextlib.suppress(ReachedTheDevice, AssertionError):
                    run()
                [call] = [*app_connection.call_args_list, *cli_connection.call_args_list]
                self.assertIs(call.kwargs["allow_empty_password"], not restarts)

    def test_the_table_has_every_operation_command_and_mode(self) -> None:
        specs = {spec.name: spec for spec in ops.OPERATION_SPECS}
        self.assertEqual(set(specs) | set(COMMANDS), set(APP_MODES) | set(CLI_MODES) | NO_DISK_WORK)
        for operation, modes in APP_MODES.items():
            self.assertEqual({key for params, _restarts in modes for key in params}, set(specs[operation].params), operation)
        for command, cli_modes in CLI_MODES.items():
            with mock.patch.object(argparse.ArgumentParser, "parse_args", autospec=True, side_effect=ReachedTheDevice) as parse, \
                    contextlib.suppress(ReachedTheDevice):
                COMMANDS[command]([])
            flags = {action.option_strings[-1] for action in parse.call_args.args[0]._actions}
            used = {word for argv, _restarts in cli_modes for word in argv if word.startswith("--")}
            self.assertEqual(flags - CLI_ASKING_FLAGS, used, command)


if __name__ == "__main__":
    unittest.main()
