from __future__ import annotations

import io
import ipaddress
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.app.recovery import cli_steps
from timecapsulesmb.cli.runtime import (
    DEVICE_PASSWORD_NONINTERACTIVE_MESSAGE,
    TERMINAL_INPUT_ATTEMPTS,
    NonInteractivePromptError,
    json_text,
    print_json,
    prompt_device_password,
    read_terminal_line,
)
from timecapsulesmb.core.config import AppConfig, ConfigError, DEFAULTS
from timecapsulesmb.core.paths import AppPaths
from timecapsulesmb.services import runtime as service_runtime
from timecapsulesmb.services.runtime import resolve_env_connection
from timecapsulesmb.device.compat import classify_device_compatibility
from timecapsulesmb.device.acp import AcpNoAnswer
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.probe import AirportAcpReading, ProbeResult, ProbedDeviceState, SshAccessStatus
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.deploy import DeployDeviceError, require_supported_payload
from timecapsulesmb.transport.errors import (
    CANNOT_START_PROGRAMS_MESSAGE,
    SshAuthenticationError,
    SshCannotForkError,
    SshCommandTimeout,
    SshConnectTimeout,
    SshError,
    SshLocalNetworkFilteredError,
)
from timecapsulesmb.transport.ssh import SshConnection
from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
from timecapsulesmb.transport.local import Router

from tests.cli_support import app_config, valid_env
from timecapsulesmb.checks.network import PORT_CHECK_TIMEOUT_SECONDS
from timecapsulesmb.services.credentials import overlay_request_airport_mac, saved_airport_mac
from timecapsulesmb.services.locate import LocateResult
from timecapsulesmb.device.acpd import RestartVerdict
from timecapsulesmb.device.held_up import DISK_CHECK_STALL_WAIT, KERNEL_MEMORY_LOW_MESSAGE
from tests.release_world import Release, ReleaseWorld
from tests.reboot_support import DEVICE_AIRPORT_MAC, RecordingCallbacks, acp_password_answer, acp_reading, ssh_off_connect


class RuntimeTests(unittest.TestCase):
    def test_resolve_env_connection_defaults_ssh_opts_when_missing(self) -> None:
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2", "TC_PASSWORD": "pw"})
        connection = resolve_env_connection(config)

        self.assertEqual(connection.host, "root@10.0.0.2")
        self.assertEqual(connection.password, "pw")
        self.assertEqual(connection.ssh_opts, DEFAULTS["TC_SSH_OPTS"])

    def test_resolve_env_connection_preserves_configured_ssh_opts(self) -> None:
        config = AppConfig.from_values({
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o ConnectTimeout=9",
        })
        connection = resolve_env_connection(config)

        self.assertEqual(connection.ssh_opts, "-o ConnectTimeout=9")

    def test_resolve_env_connection_uses_password_provider_when_password_missing(self) -> None:
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2"})
        provider = mock.Mock(return_value="prompted-pw")

        connection = resolve_env_connection(config, password_provider=provider)

        provider.assert_called_once_with("Device root password: ")
        self.assertEqual(connection.password, "prompted-pw")

    def test_resolve_env_connection_uses_the_saved_host_as_is(self) -> None:
        for host in ("root@10.0.0.2", "root@fe80::82ea:96ff:fee6:5868%en0"):
            with self.subTest(host=host):
                config = AppConfig.from_values({"TC_HOST": host, "TC_PASSWORD": "pw"})
                self.assertEqual(resolve_env_connection(config).host, host)

    def test_managed_target_accepts_a_scoped_link_local_host(self) -> None:
        config = app_config(valid_env(TC_HOST="root@fe80::1%en0"))
        target = service_runtime.resolve_validated_managed_target(
            config,
            command_name="deploy",
            profile="deploy",
            include_probe=False,
        )

        self.assertEqual(target.connection.host, "root@fe80::1%en0")

    def test_managed_target_still_rejects_unscoped_and_169_254_hosts(self) -> None:
        cases = {
            "root@fe80::1": "is a link-local IPv6 address without its interface",
            "root@169.254.44.9": "must not be a link-local address",
        }
        for host, message in cases.items():
            with self.subTest(host=host):
                with self.assertRaises(ConfigError) as ctx:
                    service_runtime.resolve_validated_managed_target(
                        app_config(valid_env(TC_HOST=host)),
                        command_name="deploy",
                        profile="deploy",
                        include_probe=False,
                    )
                self.assertIn(message, str(ctx.exception))

    def test_resolve_env_connection_does_not_prompt_without_provider(self) -> None:
        config = AppConfig.from_values({"TC_HOST": "root@10.0.0.2"})

        with self.assertRaises(ConfigError) as ctx:
            resolve_env_connection(config)

        self.assertIn("TC_PASSWORD is required", str(ctx.exception))

    def test_json_text_uses_stable_pretty_format(self) -> None:
        self.assertEqual(json_text({"b": 1, "a": {"c": 2}}), '{\n  "a": {\n    "c": 2\n  },\n  "b": 1\n}')

    def test_json_text_preserves_sensitive_values_for_file_serialization(self) -> None:
        self.assertEqual(json_text({"TC_PASSWORD": "secret"}), '{\n  "TC_PASSWORD": "secret"\n}')

    def test_print_json_redacts_nested_sensitive_values(self) -> None:
        output = io.StringIO()

        with redirect_stdout(output):
            print_json({
                "host": "root@10.0.0.2",
                "TC_PASSWORD": "secret",
                "nested": {
                    "credentials": {"password": "nested-secret"},
                    "key_id": "observed-k30a-78100",
                    "tokens": ["token-secret"],
                    "ok": True,
                },
                "items": [
                    {"session_secret": "session-secret-value"},
                    {"name": "public"},
                ],
                "localization_key": "configure.auth_failed",
            })

        self.assertEqual(
            output.getvalue(),
            (
                '{\n'
                '  "TC_PASSWORD": "<redacted>",\n'
                '  "host": "root@10.0.0.2",\n'
                '  "items": [\n'
                '    {\n'
                '      "session_secret": "<redacted>"\n'
                '    },\n'
                '    {\n'
                '      "name": "public"\n'
                '    }\n'
                '  ],\n'
                '  "localization_key": "configure.auth_failed",\n'
                '  "nested": {\n'
                '    "credentials": "<redacted>",\n'
                '    "key_id": "observed-k30a-78100",\n'
                '    "ok": true,\n'
                '    "tokens": "<redacted>"\n'
                '  }\n'
                '}\n'
            ),
        )
        self.assertNotIn("nested-secret", output.getvalue())
        self.assertNotIn("token-secret", output.getvalue())
        self.assertNotIn("session-secret-value", output.getvalue())

    def test_optional_env_config_uses_missing_config_when_env_is_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            app_paths = AppPaths(
                distribution_root=Path(tmp),
                config_path=env_path,
                state_dir=Path(tmp),
                package_root=SRC_ROOT / "timecapsulesmb",
            )
            with mock.patch("timecapsulesmb.services.runtime.resolve_app_paths", return_value=app_paths):
                config = service_runtime.load_optional_env_config()

        self.assertFalse(config.exists)
        self.assertEqual(config.path, env_path)
        self.assertEqual(config.values, {})

    def test_optional_env_config_reads_env_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("TC_HOST='root@10.0.0.2'\nTC_CONFIGURE_ID='cfg-1'\n")
            app_paths = AppPaths(
                distribution_root=Path(tmp),
                config_path=env_path,
                state_dir=Path(tmp),
                package_root=SRC_ROOT / "timecapsulesmb",
            )
            with mock.patch("timecapsulesmb.services.runtime.resolve_app_paths", return_value=app_paths):
                config = service_runtime.load_optional_env_config()

        self.assertTrue(config.exists)
        self.assertEqual(config.path, env_path)
        self.assertEqual(config.get("TC_HOST"), "root@10.0.0.2")
        self.assertEqual(config.get("TC_CONFIGURE_ID"), "cfg-1")

    def test_managed_target_resolves_connection_without_probing(self) -> None:
        config = app_config(valid_env())
        with mock.patch("timecapsulesmb.services.runtime.probe_connection_state", side_effect=AssertionError("should not probe")):
            target = service_runtime.resolve_validated_managed_target(
                config,
                command_name="deploy",
                profile="deploy",
                include_probe=False,
            )

        self.assertEqual(target.connection.host, config.require("TC_HOST"))
        self.assertIsNone(target.probe_state)

    def test_managed_target_keeps_a_hostname_without_resolving_it(self) -> None:
        config = app_config(valid_env(TC_HOST="root@capsule.local"))
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo") as getaddrinfo:
            target = service_runtime.resolve_validated_managed_target(
                config,
                command_name="deploy",
                profile="deploy",
                include_probe=False,
            )

        self.assertEqual(target.connection.host, "root@capsule.local")
        getaddrinfo.assert_not_called()

    def test_managed_target_rejects_proxy_ssh_opts_before_any_lookup(self) -> None:
        config = app_config(
            valid_env(
                TC_HOST="root@capsule.local",
                TC_SSH_OPTS="-o ProxyJump=bastion",
            )
        )
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", side_effect=AssertionError("should not resolve")):
            with self.assertRaises(ConfigError) as ctx:
                service_runtime.resolve_validated_managed_target(
                    config,
                    command_name="deploy",
                    profile="deploy",
                    include_probe=False,
                )

        self.assertIn("TC_SSH_OPTS must not use ProxyJump", str(ctx.exception))

    def _bad_decode(self) -> UnicodeDecodeError:
        # What a UTF-8 stdin raises for a KOI8/CP1251 byte (telemetry, v3.1.1).
        return UnicodeDecodeError("utf-8", b"\xd0a", 0, 1, "invalid continuation byte")

    def test_read_terminal_line_asks_again_after_undecodable_input(self) -> None:
        output = io.StringIO()
        with mock.patch("builtins.input", side_effect=[self._bad_decode(), "root@10.0.1.20"]) as input_mock:
            with redirect_stdout(output):
                value = read_terminal_line("SSH target: ")

        self.assertEqual(value, "root@10.0.1.20")
        self.assertEqual(input_mock.call_count, 2)
        self.assertEqual(output.getvalue().count("could not be read as"), 1)
        self.assertIn("set the terminal to UTF-8", output.getvalue())

    def test_read_terminal_line_returns_first_good_answer_without_a_warning(self) -> None:
        output = io.StringIO()
        with mock.patch("getpass.getpass", return_value="pässword") as getpass_mock:
            with redirect_stdout(output):
                value = read_terminal_line("Password: ", secret=True)

        self.assertEqual(value, "pässword")
        getpass_mock.assert_called_once_with("Password: ")
        self.assertEqual(output.getvalue(), "")

    def test_device_password_prompt_gives_up_with_a_config_error_not_a_traceback(self) -> None:
        # CommandContext turns ConfigError into a clean exit and telemetry error.
        output = io.StringIO()
        with mock.patch("getpass.getpass", side_effect=self._bad_decode()) as getpass_mock:
            with redirect_stdout(output):
                with self.assertRaises(ConfigError) as ctx:
                    prompt_device_password("AirPort admin password: ")

        self.assertEqual(getpass_mock.call_count, TERMINAL_INPUT_ATTEMPTS)
        self.assertIn("could not be read as", str(ctx.exception))
        self.assertNotIn("UnicodeDecodeError", str(ctx.exception))

    def test_device_password_prompt_without_input_says_how_to_save_the_password(self) -> None:
        with mock.patch("getpass.getpass", side_effect=EOFError("EOF when reading a line")):
            with self.assertRaises(NonInteractivePromptError) as ctx:
                prompt_device_password("Device root password: ")

        self.assertEqual(str(ctx.exception), DEVICE_PASSWORD_NONINTERACTIVE_MESSAGE)
        self.assertIsInstance(ctx.exception.__cause__, EOFError)

    def test_end_of_input_after_undecodable_input_stops_instead_of_retrying(self) -> None:
        output = io.StringIO()
        with mock.patch("getpass.getpass", side_effect=[self._bad_decode(), EOFError()]) as getpass_mock:
            with redirect_stdout(output):
                with self.assertRaises(NonInteractivePromptError):
                    prompt_device_password("Device root password: ")

        self.assertEqual(getpass_mock.call_count, 2)
        self.assertEqual(output.getvalue().count("could not be read as"), 1)

    def test_resolve_env_connection_without_a_password_provider_fails_instead_of_prompting(self) -> None:
        config = app_config({"TC_HOST": "root@10.0.0.2"})
        with mock.patch("getpass.getpass", side_effect=AssertionError("non-interactive callers must not prompt")):
            with self.assertRaises(ConfigError) as ctx:
                service_runtime.resolve_env_connection(config)

        self.assertIn("TC_PASSWORD is required when --no-input is used.", str(ctx.exception))

    def test_flash_target_resolution_uses_connection_only_config(self) -> None:
        config = app_config({
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "not a valid interface value",
            "TC_AIRPORT_SYAP": "not-a-syap",
            "TC_MDNS_DEVICE_MODEL": "not-a-model",
        })
        with mock.patch("timecapsulesmb.services.runtime.probe_connection_state", side_effect=AssertionError("flash target resolution should not probe the device")):
            target = service_runtime.resolve_validated_managed_target(
                config,
                command_name="flash",
                profile="flash",
                include_probe=True,
            )

        self.assertEqual(target.connection.host, "root@10.0.0.2")
        self.assertEqual(target.connection.password, "pw")
        self.assertEqual(target.connection.ssh_opts, "-o foo")
        self.assertIsNone(target.probe_state)


if __name__ == "__main__":
    unittest.main()


class ProbeFailureErrorTests(unittest.TestCase):
    @staticmethod
    def failed_probe(status: SshAccessStatus, error: str = "SSH is not reachable yet.", port_error: str | None = None) -> ProbeResult:
        return ProbeResult(ssh_status=status, error=error, os_name="", os_release="", arch="", elf_endianness="unknown",
                           ssh_port_error=port_error)

    @staticmethod
    def probe_failure_with(args, connect):
        """probe_failure_error for (probe, saved host)."""
        probe, host = args
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", connect):
            return service_runtime.probe_failure_error(probe, SshConnection(host, "pw", ""))

    def test_closed_ssh_with_acp_answering_means_ssh_is_turned_off(self) -> None:
        acp_probe = mock.Mock(side_effect=ssh_off_connect)
        closed = self.failed_probe(SshAccessStatus.CLOSED, port_error="[Errno 61] Connection refused")

        error = self.probe_failure_with((closed, "root@10.0.0.2"), acp_probe)

        # The probe's refusal may be from before this computer moved: an answer
        # is asked for again.
        self.assertEqual(acp_probe.call_args_list, [mock.call("10.0.0.2", port, PORT_CHECK_TIMEOUT_SECONDS) for port in (22, 5009)])
        self.assertIsInstance(error, DeviceError)
        self.assertEqual(error.code, "ssh_disabled")
        self.assertEqual(error.message, "SSH is turned off on the device.")
        self.assertIn("AirPort ACP answers at 10.0.0.2", error.detail)

    def test_closed_ssh_with_acp_silent_means_the_device_is_unreachable(self) -> None:
        error = self.probe_failure_with((self.failed_probe(SshAccessStatus.CLOSED),
            "root@10.0.0.2"), mock.Mock(return_value="[Errno 64] Host is down"))

        self.assertEqual(error.code, "device_unreachable")
        self.assertEqual(error.message, "The device is not answering.")
        self.assertIn("reachable at 10.0.0.2", error.detail)
        self.assertIn("[Errno 64] Host is down", str(error))

    def test_a_silent_device_is_judged_by_where_this_computer_is(self) -> None:
        # Nothing answers at 10.0.0.2. The router toward it says whether this
        # computer is where it last reached the device (unplug the device) or
        # on another network with the same addresses (reconnect).
        home, other = "aa:00:00:00:00:01", "aa:00:00:00:00:02"
        networks = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)
        cases = (
            (home, home, "device_silent", "The device is not answering on this network.",
             "is on the same network as when it last reached the device"),
            (home, other, "device_off_network", "is on a different network than when it last reached the device",
             ""),
            (None, home, "device_unreachable", "The device is not answering.", ""),
            (home, None, "device_unreachable", "The device is not answering.", ""),
        )
        for saved, now, code, message, detail in cases:
            with self.subTest(saved=saved, now=now):
                place = NetworkPlace(networks, (Router("en0", "10.0.0.1", now),))
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                        mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place):
                    error = service_runtime.probe_failure_error(
                        self.failed_probe(SshAccessStatus.CLOSED), SshConnection("root@10.0.0.2", "pw", "", HomeNetwork(saved)),
                    )
                self.assertEqual(error.code, code)
                self.assertIn(message, error.message)
                self.assertIn("reachable at 10.0.0.2", error.detail)
                self.assertIn(detail, error.detail)

    def test_a_device_saved_by_a_name_that_no_longer_resolves_is_not_told_to_unplug(self) -> None:
        # A .local name resolves to nothing while the device is off, and also
        # while it is up on a network that drops multicast: the saved router
        # still being this computer's does not tell those apart, so no unplug.
        networks = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)
        place = NetworkPlace(networks, (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                        return_value="[Errno 8] nodename nor servname provided, or not known"), \
                mock.patch("timecapsulesmb.checks.network.resolve_host_ips", return_value=()), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place):
            error = service_runtime.probe_failure_error(
                self.failed_probe(SshAccessStatus.CLOSED), SshConnection("root@Time-Capsule.local", "pw", "", HomeNetwork("aa:00:00:00:00:01")),
            )
        self.assertEqual(error.code, "device_unreachable")

    def test_a_program_this_mac_refuses_is_never_told_to_unplug_the_device(self) -> None:
        # Its connects fail at once while the device is up. Every other
        # silence, on the network where the device was last reached, is the
        # device's.
        networks = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)
        place = NetworkPlace(networks, (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))
        for failure, code in (
            ("[Errno 65] No route to host, without looking for the device", "acp_no_route"),
            ("[Errno 65] No route to host, for an unknown reason", "device_unreachable"),
            ("[Errno 65] No route to host", "device_silent"),
            ("[Errno 64] Host is down", "device_silent"),
            ("timed out", "device_silent"),
        ):
            with self.subTest(failure=failure), \
                    mock.patch("timecapsulesmb.checks.connection.on_a_mac", return_value=True), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=failure), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place):
                error = service_runtime.probe_failure_error(
                    self.failed_probe(SshAccessStatus.CLOSED), SshConnection("root@10.0.0.2", "pw", "", HomeNetwork("aa:00:00:00:00:01")),
                )
                self.assertEqual(error.code, code)
                # The words leave out the errno; the cause keeps it for telemetry.
                self.assertIn(failure, str(error.__cause__))

    def test_a_link_local_address_on_a_missing_interface_says_so_before_any_connect(self) -> None:
        connect = mock.Mock(side_effect=AssertionError("nothing to connect to"))
        with mock.patch("timecapsulesmb.checks.connection.link_local_interface_gone", return_value="en8"):
            error = self.probe_failure_with(
                (self.failed_probe(SshAccessStatus.CLOSED), "root@fe80::f299:bfff:fe08:fb07%en8"), connect)
        self.assertEqual(error.code, "link_local_interface_gone")
        self.assertIn("(en8)", error.message)

    def test_a_refused_acp_port_is_a_host_that_is_up_not_a_silent_device(self) -> None:
        # The device with ACPd gone, or another device on the address: neither
        # is off or unplugged, so no place verdict and no unplug.
        networks = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)
        place = NetworkPlace(networks, (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="Connection refused"), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place):
            error = service_runtime.probe_failure_error(
                self.failed_probe(SshAccessStatus.CLOSED), SshConnection("root@10.0.0.2", "pw", "", HomeNetwork("aa:00:00:00:00:01")),
            )
        self.assertEqual(error.code, "device_unreachable")
        self.assertIn("Something answers at the device's address", error.message)
        self.assertNotIn("nplug", str(error))

    def test_a_silent_device_with_this_computer_off_every_network_says_so(self) -> None:
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=NetworkPlace((), ())):
            error = service_runtime.probe_failure_error(
                self.failed_probe(SshAccessStatus.CLOSED), SshConnection("root@10.0.0.2", "pw", "", HomeNetwork("aa:00:00:00:00:01")),
            )
        self.assertEqual(error.code, "client_offline")
        self.assertIn("has no network connection", error.message)

    def test_acp_check_targets_ipv6_and_hostname_devices_too(self) -> None:
        for host, expected in (
            ("root@fd00::2", "fd00::2"),
            ("root@[2001:db8::2]", "2001:db8::2"),
            ("root@Office-TC.local", "Office-TC.local"),
        ):
            with self.subTest(host=host):
                acp_probe = mock.Mock(return_value=None)
                self.probe_failure_with((self.failed_probe(SshAccessStatus.CLOSED), host), acp_probe)
                self.assertEqual(acp_probe.call_args.args[0], expected)

    def test_a_rejected_ssh_password_is_judged_by_what_acp_says_of_it(self) -> None:
        # The same password the AirPort service accepts: the device may not
        # have applied its settings, and re-entering it would not help.
        # Rejected by both: the password is wrong. No ACP answer: only SSH
        # rejected it. ssh's own text stays as the facts.
        cases = (
            (True, "ssh_password_not_applied", service_runtime.SSH_PASSWORD_NOT_APPLIED_MESSAGE),
            (False, "auth_failed", service_runtime.AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE),
            (None, "auth_failed", service_runtime.SSH_PASSWORD_REJECTED_MESSAGE),
        )
        ssh_text = "root@10.0.0.2: Permission denied (publickey,password,keyboard-interactive)."
        for matches, code, message in cases:
            with self.subTest(matches=matches), \
                    mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(matches)):
                acp_probe = mock.Mock(side_effect=AssertionError("only a closed port checks ACP's port"))
                error = self.probe_failure_with(
                    (self.failed_probe(SshAccessStatus.AUTH_REJECTED, ssh_text), "root@10.0.0.2"), acp_probe,
                )
                self.assertEqual((error.code, error.message, error.detail), (code, message, ssh_text))
                if matches is True:
                    # A likely cause, not an observed one.
                    self.assertIn("may not have applied its current settings", error.message)

    def test_a_user_other_than_root_is_named_and_acp_is_not_asked(self) -> None:
        # The AirPort service ignores the SSH user, so what it says of the
        # password says nothing of an admin@ login, and a restart would not
        # help: the error names the user and the root address instead, with
        # no ACP read and whatever the command read before. A target without
        # a user is root, as canonical_ssh_target writes it.
        ssh_text = "admin@10.0.0.2: Permission denied (password)."
        for host, user, address in (("admin@10.0.0.2", "admin", "root@10.0.0.2"),
                                    ("Admin@[fe80::1%en0]", "Admin", "root@fe80::1%en0")):
            for reading in (None, acp_reading(True)):
                with self.subTest(host=host, reading=reading), \
                        mock.patch("timecapsulesmb.device.probe.read_airport_acp") as read:
                    error = service_runtime.ssh_password_error(SshConnection(host, "pw", ""), ssh_text, reading=reading)
                    read.assert_not_called()
                    self.assertEqual(
                        (error.code, error.message, error.detail),
                        ("auth_failed",
                         f"SSH rejected the saved password for user {user}. TimeCapsuleSMB logs in to the device as "
                         f"root: change the address to {address}.",
                         ssh_text),
                    )
        for host in ("root@10.0.0.2", "10.0.0.2"):
            with self.subTest(host=host), \
                    mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(True)) as read:
                error = service_runtime.ssh_password_error(SshConnection(host, "pw", ""), ssh_text)
                read.assert_called_once()
                self.assertEqual(error.code, "ssh_password_not_applied")

    def test_the_commands_own_reading_is_used_and_key_only_ssh_reads_nothing(self) -> None:
        # The command read the password at this address already: no second
        # read, which on a device whose ACP is down waits out its timeout.
        # Key-only SSH has no password to ask the AirPort service about.
        ssh_text = "root@10.0.0.2: Permission denied (publickey)."
        probe = self.failed_probe(SshAccessStatus.AUTH_REJECTED, ssh_text)
        for reading, code in ((acp_reading(True), "ssh_password_not_applied"), (acp_reading(False), "auth_failed")):
            with self.subTest(matches=reading.password_matches), \
                    mock.patch("timecapsulesmb.device.probe.read_airport_acp") as read:
                error = service_runtime.probe_failure_error(probe, SshConnection("root@10.0.0.2", "pw", ""), reading=reading)
                read.assert_not_called()
                self.assertEqual(error.code, code)
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp") as read:
            error = service_runtime.probe_failure_error(probe, SshConnection("root@10.0.0.2", "", ""))
        read.assert_not_called()
        self.assertEqual((error.code, error.message, error.detail),
                         ("auth_failed", service_runtime.SSH_LOGIN_REJECTED_MESSAGE, ssh_text))

    def test_a_login_rejected_outside_a_probe_gets_the_same_verdict(self) -> None:
        # Any command's first SSH call is its login: an SshAuthenticationError
        # there is classified like a probe's, chained to SSH's error. Other
        # errors, and an error before the command knew its connection, are
        # left as they are.
        from timecapsulesmb.transport.errors import SshAuthenticationError, SshError

        connection = SshConnection("root@10.0.0.2", "pw", "")
        rejected = SshAuthenticationError("Permission denied (publickey,password).")
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp") as read:
            error = service_runtime.ssh_login_rejection(rejected, connection, acp_reading(True))
            read.assert_not_called()
        self.assertEqual((error.code, error.detail), ("ssh_password_not_applied", str(rejected)))
        self.assertIs(error.__cause__, rejected)
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(False)) as read:
            self.assertEqual(service_runtime.ssh_login_rejection(rejected, connection, None).code, "auth_failed")
        read.assert_called_once()
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp") as read:
            self.assertIsNone(service_runtime.ssh_login_rejection(SshError("process smbd did not stop"), connection, None))
            self.assertIsNone(service_runtime.ssh_login_rejection(rejected, None, None))
        read.assert_not_called()

    def test_login_failures_keep_the_probe_message_and_get_their_own_code(self) -> None:
        cases = (
            (SshAccessStatus.ALGORITHM_NEGOTIATION_FAILED, "ssh_compatibility_failed"),
            (SshAccessStatus.TRANSPORT_FAILED, "ssh_transport_failed"),
            (SshAccessStatus.CLIENT_FAILED, "ssh_client_failed"),
            (SshAccessStatus.LOCAL_NETWORK_FILTERED, "local_network_filtered"),
            (SshAccessStatus.DEVICE_PROBE_FAILED, "device_probe_failed"),
        )
        for status, code in cases:
            with self.subTest(status=status):
                acp_probe = mock.Mock(side_effect=AssertionError("only a closed port checks ACP"))
                error = self.probe_failure_with((self.failed_probe(status, "the probe's own text"), "root@10.0.0.2"), acp_probe)
                self.assertEqual((error.code, str(error)), (code, "the probe's own text"))

    def test_no_probe_failure_is_reported_as_an_unsupported_model(self) -> None:
        codes = {
            self.probe_failure_with((self.failed_probe(status, port_error=port_error), "root@10.0.0.2"),
                                    mock.Mock(side_effect=lambda _host, port, _timeout, errors=(port_error, acp_error): errors[port == 5009])).code
            for status in SshAccessStatus
            if status != SshAccessStatus.OPEN_AUTHENTICATED
            for port_error, acp_error in (("Connection refused", None), ("timed out", "timed out"))
        }
        self.assertNotIn("unsupported_device", codes)
        self.assertEqual(
            codes,
            {
                "ssh_disabled",
                "device_unreachable",
                # The test's AirPort service accepts the password SSH rejected.
                "ssh_password_not_applied",
                "ssh_compatibility_failed",
                "ssh_transport_failed",
                "ssh_client_failed",
                "local_network_filtered",
                "device_probe_failed",
                "device_cannot_start_programs",
            },
        )

    def test_connection_compatibility_raises_the_coded_error_when_ssh_did_not_log_in(self) -> None:
        state = ProbedDeviceState(self.failed_probe(SshAccessStatus.CLOSED, port_error="Connection refused"), compatibility=None)
        # The closed-port recheck has its own tests; this is the state it ends in.
        with mock.patch.object(service_runtime, "probe_managed_connection_state", return_value=state):
            with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                    service_runtime.require_connection_compatibility(SshConnection("root@10.0.0.2", "pw", ""))

        self.assertEqual(raised.exception.code, "ssh_disabled")

    def test_connection_compatibility_returns_whatever_a_logged_in_probe_found(self) -> None:
        compatibility = classify_device_compatibility("NetBSD", "4.0_STABLE", "ar7240", "big")
        state = ProbedDeviceState(
            probe_result=ProbeResult(SshAccessStatus.OPEN_AUTHENTICATED, None, "NetBSD", "4.0_STABLE", "ar7240", "big"),
            compatibility=compatibility,
        )
        with mock.patch.object(service_runtime, "probe_connection_state", return_value=state):
            # Callers decide what an unsupported model means for their operation.
            self.assertIs(service_runtime.require_connection_compatibility(SshConnection("root@10.0.0.2", "pw", "")), compatibility)


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class ProbeManagedConnectionStateTests(unittest.TestCase):
    connection = SshConnection("root@10.0.0.2", "pw", "")

    @staticmethod
    def state(status: SshAccessStatus, error: str | None = None) -> ProbedDeviceState:
        if status == SshAccessStatus.OPEN_AUTHENTICATED:
            result = ProbeResult(status, None, "NetBSD", "6.0", "earmv4", "little")
            return ProbedDeviceState(result, classify_device_compatibility("NetBSD", "6.0", "earmv4", "little"))
        return ProbedDeviceState(ProbeResult(status, error, "", "", "", "unknown"), compatibility=None)

    def run_probe(self, probe: mock.Mock, recheck: mock.Mock, clock: FakeClock, connection: SshConnection | None = None,
                  *, connect=lambda _host, _port, _timeout: "timed out", say=None):
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", connect):
            return service_runtime.probe_managed_connection_state(
                connection or self.connection,
                say=say,
                probe=probe,
                tcp_connect_error_func=recheck,
                sleep_func=clock.sleep,
                monotonic_func=clock.monotonic,
            )

    def test_only_a_login_says_which_network_is_the_device_s(self) -> None:
        # The router saved with it may have been replaced since.
        lan = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        here = NetworkPlace(lan, (Router("en0", "10.0.0.1", "bb:00:00:00:00:09"),))
        for status, router in ((SshAccessStatus.OPEN_AUTHENTICATED, "bb:00:00:00:00:09"), (SshAccessStatus.AUTH_REJECTED, "aa:00:00:00:00:01")):
            connection = replace(self.connection, home=HomeNetwork("aa:00:00:00:00:01"))
            with self.subTest(status=status), mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=here):
                self.run_probe(mock.Mock(return_value=self.state(status)), mock.Mock(), FakeClock(), connection)
                self.assertEqual(connection.home.router_mac, router)

    def test_a_port_that_stays_closed_is_explained_once(self) -> None:
        # The probe's error is the diagnosis: the caller does not make another.
        refused = self.state(SshAccessStatus.CLOSED)
        refused = replace(refused, probe_result=replace(refused.probe_result, ssh_port_error="[Errno 61] Connection refused"))
        state = self.run_probe(mock.Mock(return_value=refused), mock.Mock(return_value="Connection refused"), FakeClock(),
                               connect=ssh_off_connect)
        with mock.patch("timecapsulesmb.services.runtime.diagnose", side_effect=AssertionError("diagnosed twice")):
            error = service_runtime.probe_failure_error(state.probe_result, self.connection)
        self.assertEqual(error.code, "ssh_disabled")

    def test_a_port_that_cannot_open_by_waiting_is_not_waited_for(self) -> None:
        for error, code in (
            ("[Errno 65] No route to host, without looking for the device", "acp_no_route"),
            ("[Errno 1] Operation not permitted", "local_network_filtered"),
            ("[Errno 8] nodename nor servname provided, or not known", "device_unreachable"),
        ):
            with self.subTest(error=error):
                closed = self.state(SshAccessStatus.CLOSED)
                closed = replace(closed, probe_result=replace(closed.probe_result, ssh_port_error=error))
                recheck, clock = mock.Mock(), FakeClock()
                state = self.run_probe(mock.Mock(return_value=closed), recheck, clock,
                                       connect=lambda _host, _port, _timeout, error=error: error)
                self.assertEqual(state.probe_result.closed_port_error.code, code)
                self.assertEqual(clock.sleeps, [])
                recheck.assert_not_called()

    def test_ssh_that_gets_in_where_this_program_does_not_is_used(self) -> None:
        # A rule in a firewall for this program's connects to port 22 only.
        from timecapsulesmb.checks.connection import SshAnswer

        closed = self.state(SshAccessStatus.CLOSED)
        closed = replace(closed, probe_result=replace(closed.probe_result, ssh_port_error="[Errno 1] Operation not permitted"))
        logged_in = self.state(SshAccessStatus.OPEN_AUTHENTICATED)
        with mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(SshAnswer.REACHED, "")), \
                mock.patch("timecapsulesmb.services.runtime.probe_connection_state", return_value=logged_in) as by_ssh:
            state = self.run_probe(mock.Mock(return_value=closed), mock.Mock(), FakeClock(),
                                   connect=lambda _host, _port, _timeout: None)
        self.assertIs(state, logged_in)
        by_ssh.assert_called_once_with(self.connection, ssh_works=True)

    def test_a_probe_that_reached_ssh_is_not_rechecked(self) -> None:
        for status in (SshAccessStatus.OPEN_AUTHENTICATED, SshAccessStatus.AUTH_REJECTED, SshAccessStatus.TRANSPORT_FAILED):
            with self.subTest(status=status):
                first = self.state(status, "error")
                probe = mock.Mock(return_value=first)
                recheck = mock.Mock()
                clock = FakeClock()

                state = self.run_probe(probe, recheck, clock)

                self.assertIs(state, first)
                probe.assert_called_once_with(self.connection)
                recheck.assert_not_called()
                self.assertEqual(clock.sleeps, [])

    def test_a_port_that_opens_on_a_recheck_is_probed_again(self) -> None:
        logged_in = self.state(SshAccessStatus.OPEN_AUTHENTICATED)
        probe = mock.Mock(side_effect=[self.state(SshAccessStatus.CLOSED, "SSH is not reachable yet."), logged_in])
        recheck = mock.Mock(side_effect=["Connection refused", None])
        clock = FakeClock()

        state = self.run_probe(probe, recheck, clock)

        self.assertIs(state, logged_in)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(recheck.call_args_list, [mock.call("10.0.0.2", 22)] * 2)
        self.assertEqual(clock.sleeps, [service_runtime.CLOSED_SSH_RECHECK_INTERVAL_SECONDS] * 2)

    def test_a_port_that_opens_and_fails_again_is_diagnosed(self) -> None:
        # A link that loses packets: the recheck connects, the new probe does
        # not. ssh, which waits longer, then decides.
        from timecapsulesmb.checks.connection import SshAnswer

        closed = self.state(SshAccessStatus.CLOSED, "SSH is not reachable yet.")
        closed = replace(closed, probe_result=replace(closed.probe_result, ssh_port_error="timed out"))
        logged_in = self.state(SshAccessStatus.OPEN_AUTHENTICATED)
        for answer, connect, code in (
            (SshAnswer.REACHED, lambda _host, _port, _timeout: None, None),
            (SshAnswer.NONE, lambda _host, _port, _timeout: None, "ssh_not_answering"),
            (SshAnswer.NONE, lambda _host, _port, _timeout: "timed out", "device_unreachable"),
        ):
            probe, recheck, clock, said = mock.Mock(return_value=closed), mock.Mock(return_value=None), FakeClock(), []
            with self.subTest(answer=answer, code=code), \
                    mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(answer, "")), \
                    mock.patch("timecapsulesmb.services.runtime.probe_connection_state", return_value=logged_in):
                state = self.run_probe(probe, recheck, clock, connect=connect, say=said.append)
                self.assertEqual(probe.call_count, 2)
                recheck.assert_called_once()
                if code is None:
                    self.assertIs(state, logged_in)
                    self.assertEqual(said, ["Checking whether ssh reaches the device..."])
                else:
                    self.assertEqual(state.probe_result.closed_port_error.code, code)

    def test_a_device_that_answers_by_the_time_it_is_diagnosed_is_not_called_silent(self) -> None:
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=None):
            error = service_runtime.probe_failure_error(self.state(SshAccessStatus.CLOSED).probe_result, self.connection)
        self.assertEqual(error.message, "The device answers now, although it did not a moment ago.")
        self.assertNotIn("Neither", str(error))

    def test_a_local_block_after_a_refusal_lets_ssh_try_without_waiting_out_the_window(self) -> None:
        from timecapsulesmb.checks.connection import SshAnswer

        closed = self.state(SshAccessStatus.CLOSED)
        closed = replace(closed, probe_result=replace(closed.probe_result, ssh_port_error="Connection refused"))
        recheck = mock.Mock(return_value="[Errno 65] No route to host, without looking for the device")
        clock = FakeClock()
        logged_in = self.state(SshAccessStatus.OPEN_AUTHENTICATED)
        with mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(SshAnswer.REACHED, "")) as ask, \
                mock.patch.object(service_runtime, "probe_connection_state", return_value=logged_in) as by_ssh:
            state = self.run_probe(mock.Mock(return_value=closed), recheck, clock, connect=lambda _host, _port, _timeout: None)

        self.assertIs(state, logged_in)
        recheck.assert_called_once_with("10.0.0.2", 22)
        ask.assert_called_once()
        by_ssh.assert_called_once_with(self.connection, ssh_works=True)
        self.assertEqual(clock.sleeps, [service_runtime.CLOSED_SSH_RECHECK_INTERVAL_SECONDS])

    def test_a_port_that_stays_closed_uses_the_last_error_after_the_window(self) -> None:
        closed = self.state(SshAccessStatus.CLOSED, "SSH is not reachable yet.")
        closed = replace(closed, probe_result=replace(closed.probe_result, ssh_port_error="timed out"))
        probe = mock.Mock(return_value=closed)
        clock = FakeClock()
        deadline = clock.now + service_runtime.CLOSED_SSH_RECHECK_WINDOW_SECONDS
        recheck = mock.Mock(side_effect=lambda _host, _port: "timed out" if clock.now < deadline else "Connection refused")

        state = self.run_probe(probe, recheck, clock, connect=ssh_off_connect)

        self.assertIs(state.probe_result.ssh_status, SshAccessStatus.CLOSED)
        self.assertEqual(state.probe_result.ssh_port_error, "Connection refused")
        self.assertEqual(state.probe_result.closed_port_error.code, "ssh_disabled")
        probe.assert_called_once()
        self.assertEqual(sum(clock.sleeps), service_runtime.CLOSED_SSH_RECHECK_WINDOW_SECONDS)
        expected_checks = service_runtime.CLOSED_SSH_RECHECK_WINDOW_SECONDS / service_runtime.CLOSED_SSH_RECHECK_INTERVAL_SECONDS
        self.assertEqual(recheck.call_count, expected_checks)

    def test_slow_connect_timeouts_do_not_stretch_the_window(self) -> None:
        clock = FakeClock()
        start = clock.now

        def timing_out(_host: str, _port: int) -> str:
            clock.now += 2.0
            return "timed out"

        recheck = mock.Mock(side_effect=timing_out)
        state = self.run_probe(mock.Mock(return_value=self.state(SshAccessStatus.CLOSED)), recheck, clock)

        self.assertEqual(state.probe_result.ssh_status, SshAccessStatus.CLOSED)
        # The last check may start just before the deadline and take one timeout.
        self.assertLessEqual(clock.now - start, service_runtime.CLOSED_SSH_RECHECK_WINDOW_SECONDS + 2.0)
        self.assertEqual(recheck.call_count, 2)

    def test_recheck_targets_the_ipv6_endpoint(self) -> None:
        recheck = mock.Mock(return_value=None)
        probe = mock.Mock(side_effect=[self.state(SshAccessStatus.CLOSED), self.state(SshAccessStatus.OPEN_AUTHENTICATED)])

        self.run_probe(probe, recheck, FakeClock(), SshConnection("root@[2001:db8::2]", "pw", ""))

        recheck.assert_called_once_with("2001:db8::2", 22)

    def test_deploy_target_and_compatibility_checks_recheck_a_closed_port(self) -> None:
        config = app_config(valid_env())
        for name in ("resolve_validated_managed_target", "require_connection_compatibility"):
            with self.subTest(caller=name):
                probe = mock.Mock(side_effect=[
                    self.state(SshAccessStatus.CLOSED, "SSH is not reachable yet."),
                    self.state(SshAccessStatus.OPEN_AUTHENTICATED),
                ])
                with mock.patch("timecapsulesmb.services.runtime.probe_connection_state", probe), \
                        mock.patch("timecapsulesmb.services.runtime.tcp_connect_error", return_value=None), \
                        mock.patch("timecapsulesmb.services.runtime.CLOSED_SSH_RECHECK_INTERVAL_SECONDS", 0.0):
                    if name == "resolve_validated_managed_target":
                        target = service_runtime.resolve_validated_managed_target(
                            config, command_name="deploy", profile="deploy", include_probe=True,
                        )
                        compatibility = target.probe_state.compatibility
                    else:
                        compatibility = service_runtime.require_connection_compatibility(self.connection)

                self.assertEqual(probe.call_count, 2)
                self.assertTrue(compatibility.supported)


class RequireSupportedPayloadTests(unittest.TestCase):
    @staticmethod
    def target(probe_state: ProbedDeviceState | None) -> service_runtime.ManagedTargetState:
        return service_runtime.ManagedTargetState(connection=SshConnection("root@10.0.0.2", "pw", ""), probe_state=probe_state)

    @staticmethod
    def logged_in(os_release: str, arch: str, endianness: str) -> ProbedDeviceState:
        result = ProbeResult(SshAccessStatus.OPEN_AUTHENTICATED, None, "NetBSD", os_release, arch, endianness)
        return ProbedDeviceState(probe_result=result, compatibility=classify_device_compatibility("NetBSD", os_release, arch, endianness))

    def test_ssh_failures_raise_their_access_code(self) -> None:
        state = ProbedDeviceState(
            probe_result=ProbeResult(SshAccessStatus.AUTH_REJECTED, "denied", "", "", "", "unknown"), compatibility=None,
        )

        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(False)), \
                self.assertRaises(service_runtime.DeviceAccessError) as raised:
            require_supported_payload(self.target(state), allow_unsupported=False)

        self.assertEqual(raised.exception.code, "auth_failed")

    def test_an_airport_express_is_an_unsupported_device(self) -> None:
        with self.assertRaises(DeployDeviceError) as raised:
            require_supported_payload(self.target(self.logged_in("4.0_STABLE", "ar7240", "big")), allow_unsupported=False)

        self.assertEqual(raised.exception.code, "unsupported_device")
        self.assertIn("AirPort Express", str(raised.exception))

    def test_allow_unsupported_still_needs_a_payload_for_the_device(self) -> None:
        with self.assertRaises(DeployDeviceError) as raised:
            require_supported_payload(self.target(self.logged_in("4.0_STABLE", "ar7240", "big")), allow_unsupported=True)

        self.assertEqual(raised.exception.code, "unsupported_device")
        self.assertIn("No deployable payload", str(raised.exception))

    def test_a_supported_device_returns_its_compatibility(self) -> None:
        state = self.logged_in("6.0", "earmv4", "little")

        self.assertIs(require_supported_payload(self.target(state), allow_unsupported=False), state.compatibility)

    def test_a_missing_probe_is_an_uncoded_device_error(self) -> None:
        with self.assertRaises(DeviceError) as raised:
            require_supported_payload(self.target(None), allow_unsupported=False)

        self.assertIsNone(raised.exception.code)


class RequireAcpdReadyPasswordTests(unittest.TestCase):
    def check(self, matches: bool | None) -> tuple[list[dict[str, object]], Exception | None]:
        debug: list[dict[str, object]] = []
        callbacks = OperationCallbacks(add_debug_fields=lambda **fields: debug.append(fields))
        answer = acp_password_answer(matches)
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", answer):
            try:
                service_runtime.require_acpd_ready(SshConnection("root@10.0.0.2", "pw", ""), callbacks)
            except Exception as exc:  # noqa: BLE001 - the test inspects what was raised
                return debug, exc
        return debug, None

    def test_a_mismatch_is_refused_as_auth_failed(self) -> None:
        debug, error = self.check(False)
        self.assertIsInstance(error, service_runtime.DeviceAccessError)
        self.assertEqual(error.code, "auth_failed")
        self.assertEqual(str(error), service_runtime.AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE)
        self.assertEqual(debug, [{"sypw_check": "mismatch"}])

    def test_a_match_or_an_unknown_answer_lets_the_command_go_on(self) -> None:
        for matches, result in ((True, "match"), (None, "unknown")):
            with self.subTest(result=result):
                debug, error = self.check(matches)
                self.assertIsNone(error)
                self.assertEqual(debug, [{"sypw_check": result}])


class RequireAcpdReadyReadingTests(unittest.TestCase):
    """A command that already read the device does not read it again."""

    def test_an_earlier_read_is_used_instead_of_a_new_one(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "")
        for reading, refused in ((acp_reading(True), False), (acp_reading(False), True), (acp_reading(None), False)):
            with self.subTest(matches=reading.password_matches):
                read = acp_password_answer(True)
                debug: list[dict[str, object]] = []
                callbacks = OperationCallbacks(add_debug_fields=lambda **fields: debug.append(fields))
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", read):
                    try:
                        service_runtime.require_acpd_ready(connection, callbacks, reading=reading)
                        outcome = None
                    except service_runtime.DeviceAccessError as exc:
                        outcome = exc
                read.assert_not_called()
                self.assertEqual(outcome is not None, refused)
                self.assertEqual(debug, [{"sypw_check": {True: "match", False: "mismatch", None: "unknown"}[reading.password_matches]}])


class RequireAcpdReadyAcpdTests(unittest.TestCase):
    """Apple's ACPd must answer the device's own acp, and this computer, have
    run the last restart requested, and carry no stuck fork, before a reboot
    or flash changes anything."""

    CONNECTION = SshConnection("root@10.0.0.2", "pw", "")
    STUCK_LISTING = "\n".join((
        "  119 1 2 Sl 0 kqueue 0:00.00 ACPd",
        "  352 119 2 S 1 nanoslp 0:00.00 ACPd",
    ))
    ELSEWHERE = NetworkPlace((LocalInterfaceNetwork("en0", "192.168.5.20", ipaddress.ip_network("192.168.5.0/24")),), ())

    def gate(
        self,
        *,
        answers: bool = True,
        listing: str = "",
        never_happened: bool = False,
        reading=None,
        place=None,
        later_path: str | None = "timed out",
        network_answers: bool = True,
        world: ReleaseWorld | None = None,
        read_again=None,
        restarts: bool = True,
    ):
        """`place`: this computer's networks; `later_path`: what a connect to
        ACP's port gets once the device's own checks passed. `world`: the
        device's releases and how it answers, on its clock;
        `read_again` is what a read from this computer gives once it answers."""
        debug: dict[str, object] = {}
        self.messages: list[object] = []
        self.updates: list[dict[str, object]] = []
        self.measured: list[tuple[str, dict[str, object]]] = []
        callbacks = OperationCallbacks(
            add_debug_fields=debug.update, log_summary=self.messages.append, log=self.messages.append,
            update_fields=lambda **fields: self.updates.append(fields),
            record_execution_measurement=lambda kind, **fields: self.measured.append((kind, fields)),
        )

        def read(*_args, **_kwargs):
            if world is None or not world.read():
                return reading
            return read_again

        # Each gate is a separate command, including its learned identity.
        self.CONNECTION.home = None
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=answers) as answer, \
                mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing) as processes, \
                mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("hung" if never_happened else "none")), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=network_answers) as network, \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", side_effect=read) as again, \
                (world.patched() if world is not None else nullcontext()), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=later_path):
            try:
                service_runtime.require_acpd_ready(
                    self.CONNECTION, callbacks, reading=reading or acp_reading(True), restarts=restarts)
                error = None
            except service_runtime.DeviceAccessError as exc:
                error = exc
        self.network = network
        self.again = again
        return error, debug, answer, processes

    def test_a_healthy_acpd_lets_the_command_go_on(self) -> None:
        error, debug, answer, processes = self.gate()
        self.assertIsNone(error)
        answer.assert_called_once_with(self.CONNECTION)
        processes.assert_called_once_with(self.CONNECTION)
        self.assertNotIn("acpd_problems", debug)

    def test_an_acpd_that_does_not_answer_syut_is_broken(self) -> None:
        error, debug, _answer, _processes = self.gate(answers=False)
        self.assertEqual(error.code, "acpd_broken")
        # Plain words for the user; the debug field names the problem.
        self.assertTrue(str(error).startswith("Apple ACPd is broken: the AirPort service on this device is stuck"))
        self.assertNotIn("syUT", str(error))
        self.assertIn("Nothing was changed", str(error))
        self.assertEqual(debug["acpd_problems"], ["syut_silent"])

    def test_a_stuck_fork_of_acpd_is_broken(self) -> None:
        error, debug, _answer, _processes = self.gate(listing=self.STUCK_LISTING)
        self.assertEqual(error.code, "acpd_broken")
        self.assertIn("pid 352", str(error))
        self.assertEqual(debug["acpd_problems"], ["stuck_child"])
        self.assertEqual(debug["acpd_stuck_children"], [352])

    def test_a_restart_that_never_happened_is_refused_until_the_device_is_unplugged(self) -> None:
        # Another restart request would fail the same way.
        error, debug, _answer, _processes = self.gate(never_happened=True)
        self.assertEqual(error.code, "acpd_broken")
        self.assertIn("did not restart", str(error))
        self.assertIn("Nothing was changed", str(error))
        # acpd_broken's next steps say to unplug it.
        self.assertIn("Unplug the device, wait 10 seconds and plug it back in.", cli_steps("deploy", error.code))
        self.assertEqual(debug["acpd_problems"], ["restart_never_happened"])

    def test_a_restart_under_way_is_refused_without_blaming_acpd(self) -> None:
        # Another command's restart: the device is about to go down.
        restarting = RestartVerdict("restarting", 4.2, {"restart_verdict": "restarting", "restart_marker_age_sec": 4.2})
        debug: dict[str, object] = {}
        callbacks = OperationCallbacks(add_debug_fields=debug.update)
        with mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=restarting), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers") as answer:
            # A refusal like any other preflight's, which the app and CLI catch.
            with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                service_runtime.require_acpd_ready(self.CONNECTION, callbacks, reading=acp_reading(True))
        self.assertEqual(raised.exception.code, "device_restarting")
        self.assertEqual(
            str(raised.exception),
            "The device is restarting: TimeCapsuleSMB asked it to restart 4 seconds ago. Nothing was changed.",
        )
        self.assertIn("Wait a few minutes for the device to start up, then try again.", cli_steps("deploy", raised.exception.code))
        self.assertEqual((debug["restart_verdict"], debug["restart_marker_age_sec"]), ("restarting", 4.2))
        self.assertNotIn("acpd_problems", debug)
        answer.assert_not_called()

    def test_the_first_problem_is_named_and_every_one_is_reported(self) -> None:
        error, debug, _answer, _processes = self.gate(answers=False, listing=self.STUCK_LISTING)
        self.assertIn("the AirPort service on this device is stuck", str(error))
        self.assertEqual(debug["acpd_problems"], ["syut_silent", "stuck_child"])
        self.assertEqual(debug["acpd_stuck_children"], [352])

    def test_a_restart_that_never_happened_is_the_only_problem_named(self) -> None:
        error, debug, answer, processes = self.gate(never_happened=True, answers=False, listing=self.STUCK_LISTING)
        self.assertIn("did not restart", str(error))
        self.assertEqual(debug["acpd_problems"], ["restart_never_happened"])
        answer.assert_not_called()
        # Read once, for whether Samba still runs; never rechecked for a quit.
        processes.assert_called_once_with(self.CONNECTION)

    # Apple's mount_hfs asleep on a disk buffer at every boot, and ACPd behind
    # diskd behind it: a disk that stopped answering.
    STALLED_DISK_LISTING = "\n".join((
        "  119 1 2 Sl 127 parked 0:00.83 ACPd",
        "  421 379 39 D 127 biolock 0:00.00 mount_hfs",
    ))

    def test_a_process_stuck_on_the_disk_refuses_the_command_before_acpd_is_read(self) -> None:
        # ACPd waits behind the disk, so the disk is the cause, and the work
        # would hang on it anyway: refused at once, without ACPd's 15 s reads.
        error, debug, answer, processes = self.gate(listing=self.STALLED_DISK_LISTING, answers=False)
        self.assertEqual(error.code, "disk_not_responding")
        self.assertTrue(str(error).startswith("A disk on the device has stopped responding"))
        self.assertNotIn("Apple ACPd is broken", str(error))
        self.assertIn("Nothing was changed.", str(error))
        self.assertEqual(error.detail, "Waiting for the disk: mount_hfs (pid 421) waiting on biolock for 127+ s.")
        self.assertEqual(debug["disk_io_stalls"], ["mount_hfs (pid 421) waiting on biolock for 127+ s"])
        self.assertNotIn("acpd_problems", debug)
        answer.assert_not_called()
        self.network.assert_not_called()
        processes.assert_called_once_with(self.CONNECTION)
        steps = cli_steps("deploy", error.code)
        self.assertEqual(steps[0], "Unplug the device, wait 10 seconds and plug it back in.")
        # A disk wait is not proof of a failing disk: only "may".
        self.assertTrue(any(step.startswith("If the disk stops responding again, it may be failing") for step in steps))

    def test_a_disk_stall_that_passes_the_threshold_during_acpds_reads_is_still_the_disk(self) -> None:
        # Right after a restart, mount_hfs has slept under 120 s at the first
        # listing; ACPd's slow reads let it pass, so the list is read again
        # before ACPd is blamed.
        young = self.STALLED_DISK_LISTING.replace(" D 127 biolock", " D 100 biolock")
        debug: dict[str, object] = {}
        callbacks = OperationCallbacks(add_debug_fields=debug.update)
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False) as answer, \
                mock.patch("timecapsulesmb.device.acpd.read_processes",
                           side_effect=[young, self.STALLED_DISK_LISTING]) as processes, \
                mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("none")), \
                mock.patch("timecapsulesmb.device.acpd.pause"):
            with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                service_runtime.require_acpd_ready(self.CONNECTION, callbacks, reading=acp_reading(True))
        self.assertEqual(raised.exception.code, "disk_not_responding")
        self.assertEqual(debug["disk_io_stalls"], ["mount_hfs (pid 421) waiting on biolock for 127+ s"])
        answer.assert_called_once_with(self.CONNECTION)
        self.assertEqual(processes.call_count, 2)

    def test_acpd_problems_a_stuck_disk_does_not_cause_are_never_rechecked(self) -> None:
        # A stuck fork of ACPd is ACPd's own: no second listing is read.
        error, debug, _answer, processes = self.gate(listing=self.STUCK_LISTING)
        self.assertEqual(error.code, "acpd_broken")
        self.assertEqual(debug["acpd_problems"], ["stuck_child"])
        processes.assert_called_once_with(self.CONNECTION)

    def test_a_process_stuck_on_something_other_than_the_disk_leaves_the_verdict_to_acpd(self) -> None:
        # Stuck for minutes, but on a name lookup, not the disk.
        listing = "  359 119 2 D 125 tstile 0:00.00 mDNSResponder"
        error, debug, answer, _processes = self.gate(listing=listing, answers=False)
        self.assertEqual(error.code, "acpd_broken")
        self.assertEqual(debug["acpd_problems"], ["syut_silent"])
        answer.assert_called_once_with(self.CONNECTION)

    # diskd asleep waiting for kernel address space: it cannot answer MaSt or
    # ACPd's calls, as on a disk stall, but nothing it waits for is the disk.
    MEMORY_WAIT_LISTING = "  377 1 39 D 127 vmmapva 0:00.40 diskd"

    def test_diskd_waiting_for_kernel_memory_refuses_the_command_in_its_own_words(self) -> None:
        # Refused as a disk stall is, whether or not ACPd still answers: the
        # MaSt read and the service stop after the preflight would wait on it.
        for answers in (True, False):
            with self.subTest(answers=answers):
                error, debug, answer, processes = self.gate(listing=self.MEMORY_WAIT_LISTING, answers=answers)
                self.assertEqual(error.code, "kernel_memory_low")
                self.assertEqual(str(error).splitlines()[0], f"{KERNEL_MEMORY_LOW_MESSAGE} Nothing was changed.")
                self.assertEqual(error.detail, "Waiting for kernel memory: diskd (pid 377) waiting on vmmapva for 127+ s.")
                self.assertEqual(debug["disk_io_stalls"], ["diskd (pid 377) waiting on vmmapva for 127+ s"])
                self.assertNotIn("acpd_problems", debug)
                answer.assert_not_called()
                processes.assert_called_once_with(self.CONNECTION)
        # A restart, AirPort Utility's first as ACPd may still answer, and
        # nothing about a failing disk.
        self.assertEqual(list(cli_steps("deploy", "kernel_memory_low")), [
            "Try restarting the device in AirPort Utility, or unplug it for 10 seconds and plug it back in.",
            "Wait 2 minutes for the device to start up, then try again.",
        ])

    def test_a_device_that_cannot_start_a_process_refuses_the_command_before_acpd_is_read(self) -> None:
        # Seen as "no disk" and "no HFS partition" with Wipe Internal Disk on
        # offer: nothing the device is asked next can answer.
        error, debug, answer, processes = self.gate(listing="sh: Cannot fork\n", answers=False)
        self.assertEqual(error.code, "device_cannot_start_programs")
        self.assertEqual(str(error).splitlines()[0], f"{CANNOT_START_PROGRAMS_MESSAGE} Nothing was changed.")
        self.assertEqual(debug["cannot_start_programs"], "sh: Cannot fork")
        self.assertNotIn("acpd_problems", debug)
        answer.assert_not_called()
        self.network.assert_not_called()
        processes.assert_called_once_with(self.CONNECTION)
        steps = cli_steps("deploy", error.code)
        self.assertEqual(steps[0], "Wait a minute, then try again.")
        # A repair that may still run there is given its time; none is offered.
        self.assertIn(DISK_CHECK_STALL_WAIT, steps)
        others = [step for step in steps if step != DISK_CHECK_STALL_WAIT]
        self.assertFalse([step for step in others if "Wipe" in step or "Repair" in step or "disk" in step])

    def test_a_process_waiting_on_the_disk_beside_one_waiting_for_memory_is_the_disk(self) -> None:
        listing = "\n".join((self.MEMORY_WAIT_LISTING, "  421 379 39 D 127 biolock 0:00.00 mount_hfs"))
        error, _debug, _answer, _processes = self.gate(listing=listing, answers=False)
        self.assertEqual(error.code, "disk_not_responding")
        self.assertTrue(str(error).startswith("A disk on the device has stopped responding"))

    def test_any_process_waiting_for_kernel_memory_refuses_the_command(self) -> None:
        # It holds up no disk, but no signal ends its wait: the manager waits
        # to reap an smbd there, so the command's stop of Samba would run out
        # after sharing was already off. Refused before ACPd is read, whether
        # or not it answers; a stuck process waiting on something else beside
        # it is left out of the verdict.
        stuck_smbd = "  3166 457 457 D 127 vmmapva 0:00.00 smbd"
        cases = {
            "smbd": (stuck_smbd, "smbd (pid 3166) waiting on vmmapva for 127+ s"),
            "mDNSResponder": ("  359 119 2 D 125 vmmapva 0:00.00 mDNSResponder",
                              "mDNSResponder (pid 359) waiting on vmmapva for 125 s"),
            "beside another wait": ("\n".join((stuck_smbd, "  359 119 2 D 125 tstile 0:00.00 mDNSResponder")),
                                    "smbd (pid 3166) waiting on vmmapva for 127+ s"),
        }
        for name, (listing, stuck) in cases.items():
            for answers in (True, False):
                with self.subTest(name, answers=answers):
                    error, debug, answer, processes = self.gate(listing=listing, answers=answers)
                    self.assertEqual(error.code, "kernel_memory_low")
                    self.assertEqual(str(error).splitlines()[0], f"{KERNEL_MEMORY_LOW_MESSAGE} Nothing was changed.")
                    self.assertEqual(error.detail, f"Waiting for kernel memory: {stuck}.")
                    self.assertEqual(debug["disk_io_stalls"], [stuck])
                    answer.assert_not_called()
                    processes.assert_called_once_with(self.CONNECTION)

    def test_a_flash_command_is_refused_beside_a_process_waiting_for_kernel_memory(self) -> None:
        # Flash work neither restarts the device nor uses its disk, but it
        # writes through a kernel already short of memory.
        debug: dict[str, object] = {}
        callbacks = OperationCallbacks(add_debug_fields=debug.update)
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=True), \
                mock.patch("timecapsulesmb.device.acpd.read_processes",
                           return_value="  3166 457 457 D 127 vmmapva 0:00.00 smbd"), \
                mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("none")):
            with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                service_runtime.require_acpd_ready(
                    self.CONNECTION, callbacks, reading=acp_reading(True), restarts=False)
        self.assertEqual(raised.exception.code, "kernel_memory_low")

    def test_a_rejected_password_is_refused_before_ssh_is_asked(self) -> None:
        error, _debug, answer, processes = self.gate(reading=acp_reading(False))
        self.assertEqual(error.code, "auth_failed")
        answer.assert_not_called()
        processes.assert_not_called()

    def test_an_unanswered_network_read_blames_acpd_only_when_its_own_acp_fails(self) -> None:
        unanswered = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out")
        error, debug, _answer, _processes = self.gate(reading=unanswered, answers=False)
        self.assertEqual(error.code, "acpd_broken")
        self.assertEqual(debug["sypw_check"], "unknown")
        self.assertEqual(debug["acp_read_error"], "ACP receive failed: timed out")

    def test_an_unanswered_network_read_with_a_working_acpd_is_the_path(self) -> None:
        # ACPd answers its own acp and, through SSH, the network.
        unanswered = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out")
        error, _debug, _answer, _processes = self.gate(reading=unanswered)
        self.assertEqual(error.code, "acp_unreachable")
        self.assertIn("10.0.0.2", str(error))
        self.assertIn("nothing was changed", str(error))
        self.network.assert_called_once_with(self.CONNECTION)
        # Read once more first, with no release on either side of it.
        self.again.assert_called_once_with("root@10.0.0.2", "pw", attempts=1)
        self.assertEqual(self.measured, [("acpd_release_wait", {"step": "preflight", "ended": "none", "answered": False})])
        self.assertEqual(self.messages, [])

    UNANSWERED = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out",
                                   saved_mac=DEVICE_AIRPORT_MAC)
    ANSWERED = AirportAcpReading(password_matches=True, airport_mac=DEVICE_AIRPORT_MAC)

    def held(self, *releases: Release, **kwargs):
        """The gate on a device whose ACPd waited for these releases (README
        F25) when the command first read it."""
        self.world = ReleaseWorld(*releases)
        kwargs.setdefault("read_again", self.ANSWERED)
        return self.gate(reading=self.UNANSWERED, world=self.world, **kwargs)

    def test_a_release_that_ends_at_any_moment_never_blames_this_computer(self) -> None:
        # Between any two of the command's steps, before its first look too.
        for end in [tenth / 10 for tenth in range(0, 900, 13)]:
            with self.subTest(end=end):
                error, debug, _answer, _processes = self.held(Release(-20, end))
                self.assertIsNone(error)
                self.assertEqual(debug["sypw_check"], "match")
                self.assertNotIn("acpd_problems", debug)

    def test_a_release_followed_by_another_never_blames_this_computer(self) -> None:
        # Two links that come up in turn. The second one can outlast what is
        # left of the wait, or never end: the command goes on all the same.
        for end in range(0, 121, 8):
            for gap in (0.5, 2, 5):
                for lasts in (20, 45, 57, 63, 69, None):
                    with self.subTest(end=end, gap=gap, lasts=lasts):
                        start = end + gap
                        self.assertIsNone(self.held(
                            Release(-20, end), Release(start, None if lasts is None else start + lasts, pid=278))[0])
                        if lasts is not None:
                            self.assertEqual(self.world.stops, [])

    def test_a_release_that_never_ends_is_stopped_said_and_reported(self) -> None:
        error, _debug, _answer, _processes = self.held(Release(-30))
        self.assertIsNone(error)
        self.assertEqual(self.world.stops, [277])
        self.assertEqual([message.key for message in self.messages], ["acpd.waiting_for_network", "acpd.stopped_stuck_release"])
        # On a run that goes well too.
        self.assertEqual(self.measured, [("acpd_release_wait", {
            "step": "preflight", "ended": "ended", "answered": True, "waited_sec": mock.ANY, "stopped": 1,
            "last_seen": mock.ANY,
        })])

    def test_firmware_work_stops_a_stuck_release_too(self) -> None:
        # The app makes a backup before it writes a patch, and the backup reads
        # the same listener: one that only waited would keep the patch away.
        # A disk check it cannot interrupt still does not hold it up.
        checking = "  4211 300 4211 D 3 biowait 0:03.00 fsck_hfs"
        for age in (5, 59, 300):
            with self.subTest(age=age):
                error, _debug, _answer, processes = self.held(Release(-age), restarts=False, listing=checking)
                self.assertIsNone(error)
                self.assertEqual(self.world.stops, [277])
                self.assertEqual(self.messages[-1].key, "acpd.stopped_stuck_release")
                processes.assert_called_once_with(self.CONNECTION)

    def test_a_release_that_cannot_be_stopped_is_what_the_refusal_names(self) -> None:
        for restarts in (True, False):
            for age in (5, 300):
                with self.subTest(restarts=restarts, age=age):
                    error, debug, _answer, _processes = self.held(
                        Release(-age, stubborn=True), restarts=restarts, network_answers=False)
                    self.assertEqual(error.code, "acpd_release_held")
                    self.assertEqual(
                        str(error),
                        "Apple's AirPort service is waiting for one of its own programs, which is stuck, and does not "
                        "answer over the network (a bug in Apple's firmware). Sharing may work now, but the device "
                        "cannot be updated or restarted over the network while this lasts. Nothing was changed.",
                    )
                    self.assertEqual(debug["acpd_problems"], ["release_held"])
                    self.assertEqual((debug["acpd_release"]["ended"], debug["acpd_release"]["stopped"]), ("held", 1))
                    # Said once, however often the device was asked to stop it.
                    self.assertEqual([m.key for m in self.messages].count("acpd.stopped_stuck_release"), 1)
                    # The next try comes before the unplug, and nothing sends
                    # the user to a VPN, a cable or other Macs.
                    steps = cli_steps("deploy", error.code)
                    self.assertEqual(steps[0], "Wait 2 minutes, then try again.")
                    self.assertIn("unplugging the device for 10 seconds", steps[1])
                    self.assertFalse(any(word in " ".join((str(error), *steps)) for word in ("VPN", "Ethernet", "slow", "files open")))

    def test_a_disk_stuck_since_the_wait_comes_before_a_release_that_held(self) -> None:
        # ACPd's silence is then the disk's doing or beside the point: the
        # work would hang on the disk anyway.
        world = ReleaseWorld(Release(-300, stubborn=True))
        young = self.STALLED_DISK_LISTING.replace(" D 127 biolock", " D 100 biolock")
        debug: dict[str, object] = {}
        with world.patched(), \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=self.UNANSWERED), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", side_effect=[young, self.STALLED_DISK_LISTING]):
            with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                service_runtime.require_acpd_ready(
                    self.CONNECTION, OperationCallbacks(add_debug_fields=debug.update), reading=self.UNANSWERED)
        self.assertEqual(raised.exception.code, "disk_not_responding")
        self.assertEqual(debug["acpd_problems"], ["release_held"])

    def test_one_lucky_read_does_not_make_a_lossy_path_good(self) -> None:
        for reads, code in (((True, False), "acp_unreachable"), ((True, True), None)):
            with self.subTest(reads=reads):
                world = ReleaseWorld()
                with mock.patch.object(world, "read", side_effect=reads):
                    error, _debug, _answer, _processes = self.gate(
                        reading=self.UNANSWERED, world=world, read_again=self.ANSWERED)
                self.assertEqual(error and error.code, code)

    def test_the_device_is_looked_at_only_after_the_wait(self) -> None:
        # The wait can take minutes: a disk check, a stall or another command's
        # restart that starts in them must not be missed.
        error, _debug, _answer, processes = self.held(Release(-30), listing="  900 286 286 D 127 biowait 0:03.00 smbd")
        self.assertEqual(error.code, "disk_not_responding")
        processes.assert_called_once_with(self.CONNECTION)
        self.assertGreater(self.world.now, 30)

    def test_the_later_read_reports_the_device_with_this_computers_router(self) -> None:
        with mock.patch("timecapsulesmb.services.runtime.running_in_app", return_value=True), \
                mock.patch("timecapsulesmb.services.runtime.router_mac_toward", return_value="aa:00:00:00:00:01"):
            self.held(Release(-30, 10))
        reported = [fields for fields in self.updates if "airport_mac" in fields]
        self.assertEqual([(fields["airport_mac"], fields["lan_router_mac"]) for fields in reported],
                         [(DEVICE_AIRPORT_MAC, "aa:00:00:00:00:01")])

    def test_another_airport_answering_after_the_wait_is_refused(self) -> None:
        other = AirportAcpReading(password_matches=True, airport_mac="aa:bb:cc:00:00:01")
        error, _debug, _answer, processes = self.held(Release(-30, 10), read_again=other)
        self.assertEqual(error.code, "device_identity_mismatch")
        processes.assert_not_called()
        # A MAC it could not read, or a profile without a saved one, has none to compare.
        self.assertIsNone(self.held(Release(-30, 10), read_again=replace(other, airport_mac=None))[0])
        error, _debug, _answer, _processes = self.gate(
            reading=replace(self.UNANSWERED, saved_mac=None), world=ReleaseWorld(Release(-30, 10)), read_again=other)
        self.assertIsNone(error)

    def test_a_password_the_later_read_rejects_is_refused(self) -> None:
        error, debug, _answer, processes = self.held(Release(-30, 10), read_again=acp_reading(False))
        self.assertEqual(error.code, "auth_failed")
        self.assertEqual(debug["sypw_check"], "mismatch")
        processes.assert_not_called()

    def test_an_app_that_went_away_ends_the_wait(self) -> None:
        class Gone(Exception):
            pass

        world = ReleaseWorld(Release(-30))
        callbacks = OperationCallbacks(checkpoint=mock.Mock(side_effect=Gone))
        with world.patched(), self.assertRaises(Gone):
            service_runtime.require_acpd_ready(self.CONNECTION, callbacks, reading=self.UNANSWERED)
        self.assertEqual(world.stops, [])

    def test_an_unanswered_network_read_that_acpd_leaves_unanswered_through_ssh_is_acpd(self) -> None:
        # Its own acp answers over its Unix socket; its TCP listener does not.
        unanswered = AirportAcpReading(password_matches=None, error="Could not connect to ACP on 10.0.0.2:5009: timed out")
        evidence = {"remote_kern_limits": "kern.maxfiles = 1024", "remote_kernel_table_full": ["file: table is full"]}
        with mock.patch("timecapsulesmb.device.acpd.network_silent_details", return_value=evidence):
            error, debug, _answer, _processes = self.gate(reading=unanswered, network_answers=False)
        # The evidence goes with the problem to telemetry.
        self.assertEqual(debug["remote_kern_limits"], "kern.maxfiles = 1024")
        self.assertEqual(debug["remote_kernel_table_full"], ["file: table is full"])
        self.assertEqual(error.code, "acpd_network_silent")
        self.assertTrue(str(error).startswith("No answer from Apple ACPd over the network: either the connection"))
        self.assertIn("Nothing was changed", str(error))
        # The connection comes first in its next steps, then the unplug.
        steps = cli_steps("deploy", error.code)
        self.assertIn("over Ethernet", steps[0])
        self.assertIn("unplugging the device for 10 seconds", steps[1])
        self.assertNotIn("VPN", str(error))
        self.assertEqual(debug["acpd_problems"], ["network_silent"])
        self.assertEqual(debug["acp_read_error"], "Could not connect to ACP on 10.0.0.2:5009: timed out")

    def test_an_acpd_that_quit_refuses_the_command_before_anything_changes(self) -> None:
        from timecapsulesmb.device.processes import PS_LISTING_END

        sshd = "  107 1 15 S 0 select 0:00.32 sshd"
        smbd = "  320 300 320 Ss 1 select 0:01.20 smbd"
        cases = (
            ("sharing off", f"{sshd}\n{PS_LISTING_END}", False,
             "File sharing stays off until the device restarts. Nothing was changed."),
            ("Samba still serving", f"{sshd}\n{smbd}\n{PS_LISTING_END}", True,
             "Sharing may work now, but until the device is unplugged it cannot be updated or restarted over the "
             "network, and AirPort Utility cannot reach it. Nothing was changed."),
        )
        for name, listing, serving, ending in cases:
            with self.subTest(name):
                error, debug, answer, _processes = self.gate(listing=listing)
                # Its own code, as everywhere else an ACPd that quit is found.
                self.assertEqual(error.code, "acpd_quit")
                self.assertEqual(
                    str(error),
                    f"Apple ACPd is broken: the AirPort service on this device has quit, a bug in Apple's firmware. "
                    f"{ending}",
                )
                self.assertEqual(debug["acpd_problems"], ["quit"])
                self.assertEqual(debug["acpd_quit_smbd_running"], serving)
                answer.assert_not_called()  # its syUT would only fail the same way
                # acpd_quit's next steps hold either way: unplug, then Checkup.
                steps = cli_steps("deploy", error.code)
                self.assertIn("Unplug the device, wait 10 seconds and plug it back in.", steps)
                self.assertIn("then run `tcapsule doctor`", " ".join(steps))

    def test_a_read_of_its_own_that_goes_unanswered_is_checked_through_ssh(self) -> None:
        # A profile without a saved MAC brings no earlier read: the gate reads
        # the device itself and checks ACPd's listener with that read.
        unanswered = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out")
        debug: dict[str, object] = {}
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=unanswered) as read, \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=False) as network:
            with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                service_runtime.require_acpd_ready(self.CONNECTION, OperationCallbacks(add_debug_fields=debug.update))
        # The gate's own read, and one more with no release on either side of it.
        self.assertEqual(read.call_args_list, [mock.call("root@10.0.0.2", "pw"), mock.call("root@10.0.0.2", "pw", attempts=1)])
        network.assert_called_once_with(self.CONNECTION)
        self.assertEqual(raised.exception.code, "acpd_network_silent")
        self.assertEqual(debug["acpd_problems"], ["network_silent"])

    def test_a_silent_listener_is_named_off_this_computers_network_too(self) -> None:
        # Off the network or not, ACPd does not answer even through SSH.
        unanswered = AirportAcpReading(password_matches=None, error="No route to host")
        error, debug, _answer, _processes = self.gate(reading=unanswered, place=self.ELSEWHERE, network_answers=False)
        self.assertEqual(error.code, "acpd_network_silent")
        self.assertEqual(debug["acpd_problems"], ["network_silent"])

    def test_an_unanswered_network_read_off_this_computers_network_says_so(self) -> None:
        unanswered = AirportAcpReading(password_matches=None, error="No route to host")
        error, _debug, _answer, _processes = self.gate(reading=unanswered, place=self.ELSEWHERE)
        self.assertEqual(error.code, "device_off_network")
        self.assertIn("10.0.0.2 is not on this", error.detail)
        self.assertIn("(192.168.5.0/24)", error.detail)

    def test_an_ssh_failure_asking_acpd_is_raised_not_blamed_on_acpd(self) -> None:
        # A slow device or a dropped session is not Apple's fault: the SSH
        # error goes up, where the caller reports a slow or unreachable device.
        unanswered = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out")
        for read in ("acpd_answers", "restart_verdict", "find_release", "acpd_answers_network"):
            for failure in (SshCommandTimeout("Timed out waiting for ssh command to finish"), SshError("Connection reset")):
                with self.subTest(read=read, failure=type(failure).__name__):
                    callbacks = OperationCallbacks()
                    reads = {
                        "acpd_answers": mock.Mock(return_value=True),
                        "restart_verdict": mock.Mock(return_value=RestartVerdict("none")),
                        "read_processes": mock.Mock(return_value=""),
                    }
                    module = "dhcp6_release" if read == "find_release" else "acpd"
                    with mock.patch.multiple("timecapsulesmb.device.acpd", **reads), \
                            mock.patch(f"timecapsulesmb.device.{module}.{read}", side_effect=failure), \
                            mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=unanswered):
                        with self.assertRaises(type(failure)) as raised:
                            service_runtime.require_acpd_ready(self.CONNECTION, callbacks, reading=unanswered)
                    self.assertIs(raised.exception, failure)

    def test_no_password_to_check_is_not_an_unanswered_read(self) -> None:
        error, _debug, _answer, _children = self.gate(reading=AirportAcpReading(password_matches=None))
        self.assertIsNone(error)

    def test_ssh_turned_off_with_acp_answering_is_ssh_disabled_before_any_acpd_read(self) -> None:
        # SSH Access turned off, or a reset to factory settings that kept the
        # password: the password check passes, and the ACPd checks would fail
        # through SSH. The command says SSH is off instead, also from the CLI,
        # which runs this check without probing SSH first.
        processes = mock.Mock(return_value="")
        answers = mock.Mock(return_value=True)
        updates: list[dict[str, object]] = []
        callbacks = OperationCallbacks(update_fields=lambda **fields: updates.append(fields))
        with mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value="Connection refused") as port, \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect) as connect, \
                mock.patch("timecapsulesmb.device.acpd.read_processes", processes), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers", answers):
            with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                service_runtime.require_acpd_ready(self.CONNECTION, callbacks, reading=acp_reading(True))
        port.assert_called_once_with("10.0.0.2")
        self.assertEqual(raised.exception.code, "ssh_disabled")
        processes.assert_not_called()
        answers.assert_not_called()
        # The device that answered is still reported, so the app confirms which
        # one was reset.
        self.assertIn(DEVICE_AIRPORT_MAC, [fields.get("airport_mac") for fields in updates])
        self.assertEqual([call.args[1] for call in connect.call_args_list], [22, 5009])

    def test_a_stuck_acpd_is_said_only_when_seen_twice(self) -> None:
        # ACP unanswered and port 22 refused, and the same again: ACPd is
        # stuck, and its fix is an unplug. A slow link that loses the second
        # refusal calls the device neither stuck nor silent.
        unanswered = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out")
        for port_22, code, tries in (("Connection refused", "acpd_broken", [22, 22, 5009, 5009]), ("timed out", "device_unreachable", [22, 5009])):
            with self.subTest(port_22=port_22), \
                    mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value="Connection refused"), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                               side_effect=lambda _host, port, _timeout: port_22 if port == 22 else "timed out") as connect:
                with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                    service_runtime.require_acpd_ready(self.CONNECTION, OperationCallbacks(), reading=unanswered)
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(sorted(call.args[1] for call in connect.call_args_list), tries)

    def test_the_router_is_read_only_for_a_read_taken_here(self) -> None:
        # A read passed in came from confirm_device_address, which reported
        # the router toward the device with it: one router read per command.
        for passed, reads in ((acp_reading(True), 0), (None, 1)):
            with self.subTest(passed=passed is not None), \
                    mock.patch("timecapsulesmb.services.runtime.read_admin_password", return_value=acp_reading(True)), \
                    mock.patch("timecapsulesmb.services.runtime.running_in_app", return_value=True), \
                    mock.patch("timecapsulesmb.services.runtime.router_mac_toward", return_value="aa:00:00:00:00:01") as toward, \
                    mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=True):
                updates: list[dict[str, object]] = []
                callbacks = OperationCallbacks(update_fields=lambda **fields: updates.append(fields))
                service_runtime.require_acpd_ready(self.CONNECTION, callbacks, reading=passed)
                self.assertEqual(toward.call_count, reads)
                # The identity is reported either way.
                self.assertIn(DEVICE_AIRPORT_MAC, [fields.get("airport_mac") for fields in updates])

    def test_a_slow_ssh_port_beside_an_answering_acp_is_left_to_the_ssh_checks(self) -> None:
        # A Join-mode Wi-Fi link that crawls can miss a connect deadline with
        # SSH on: the SSH checks below wait it out and give the slow-link
        # guidance. Only beside an ACP read that went unanswered too is the
        # device judged silent.
        with mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value="timed out"), \
                mock.patch("timecapsulesmb.services.runtime.diagnose") as diagnosed, \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=True) as answers:
            service_runtime.require_acpd_ready(self.CONNECTION, OperationCallbacks(), reading=acp_reading(True))
        diagnosed.assert_not_called()
        answers.assert_called_once_with(self.CONNECTION)

    def test_a_rejected_password_is_reported_before_the_ssh_port(self) -> None:
        # A reset that changed the password: the password is what to fix first.
        with mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value="Connection refused") as port:
            with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                service_runtime.require_acpd_ready(self.CONNECTION, OperationCallbacks(), reading=acp_reading(False))
        self.assertEqual(raised.exception.code, "auth_failed")
        port.assert_not_called()

    def test_a_program_this_mac_refuses_is_told_so_before_any_ssh_check(self) -> None:
        # Not SSH off, and not a silent device.
        turned_down = "[Errno 65] No route to host, without looking for the device"
        unanswered = AirportAcpReading(password_matches=None, error=turned_down)
        with mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value=turned_down), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=turned_down), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", side_effect=AssertionError("asked the device")):
            with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                service_runtime.require_acpd_ready(self.CONNECTION, OperationCallbacks(), reading=unanswered)
        self.assertEqual(raised.exception.code, "acp_no_route")

    def test_a_path_that_works_by_now_lets_the_command_go_on(self) -> None:
        # The read failed, the device's own checks passed, and by then ACP's
        # port opens: the password is read once more before going on.
        unanswered = AirportAcpReading(password_matches=None, error="timed out")
        for again, code in ((acp_reading(True), None), (acp_reading(False), "auth_failed"), (unanswered, "acp_unreachable")):
            with self.subTest(code=code), \
                    mock.patch("timecapsulesmb.services.runtime.read_admin_password", return_value=again) as read:
                error, _debug, _answer, _processes = self.gate(reading=unanswered, later_path=None)
                self.assertEqual(None if error is None else error.code, code)
                read.assert_called_once_with(self.CONNECTION)

    def test_a_device_that_answers_neither_acp_nor_ssh_is_reported_as_silent_not_as_acpd(self) -> None:
        # Uninstall, Disk Repair, Wipe, flash and SSH Access check ACPd through
        # SSH first: with nothing answering, those reads would blame ACPd or
        # this computer's ACP traffic. Where this computer is decides instead.
        unanswered = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out")
        connection = SshConnection("root@10.0.0.2", "pw", "", HomeNetwork("aa:00:00:00:00:01"))
        place = NetworkPlace(
            (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),),
            (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),),
        )
        processes = mock.Mock(return_value="")
        for router_now, code in (("aa:00:00:00:00:01", "device_silent"), ("aa:00:00:00:00:02", "device_off_network"),
                                 (None, "device_unreachable")):
            with self.subTest(router_now=router_now):
                now = NetworkPlace(place.networks, (Router("en0", "10.0.0.1", router_now),))
                with mock.patch("timecapsulesmb.services.runtime.ssh_port_error", return_value="timed out"), \
                        mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                        mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=now), \
                        mock.patch("timecapsulesmb.device.acpd.read_processes", processes):
                    with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                        service_runtime.require_acpd_ready(
                            connection, OperationCallbacks(), reading=unanswered,
                        )
                self.assertEqual(raised.exception.code, code)
        processes.assert_not_called()


class RequireAcpdReadyDiskCheckTests(unittest.TestCase):
    """A disk checker that keeps running refuses every command that restarts
    the device or writes it: Disk Repair's fsck_hfs goes on after its
    connection ends, with its volume unmounted, and a restart or an unplug
    would cut it off. Apple's few-second checks before a mount, one volume
    after another, are waited out."""

    CONNECTION = SshConnection("root@10.0.0.2", "pw", "")
    REPAIR_ROW = "  4211 4200 4200 R 0 - 1:12.04 fsck_hfs"
    STUCK_REPAIR_ROW = "  4211 4200 4200 D 127 biowait 1:12.04 fsck_hfs"

    @staticmethod
    def listing(*rows: str) -> str:
        """A PROCESS_SNAPSHOT_COMMAND listing that finished, as a device prints it."""
        from timecapsulesmb.device.processes import PS_LISTING_END

        return "\n".join((*rows, PS_LISTING_END))

    @classmethod
    def quick_check(cls, pid: int) -> str:
        """diskd's own check of the next volume before it mounts it."""
        return cls.listing(f"  {pid} 379 39 R 0 - 0:00.40 fsck_hfs")

    @property
    def repair(self) -> str:
        return self.listing(self.REPAIR_ROW)

    def gate(self, *listings: str, answers: bool = True):
        debug: dict[str, object] = {}
        self.messages: list[str] = []
        self.measurements: list[tuple[str, dict[str, object]]] = []
        callbacks = OperationCallbacks(
            add_debug_fields=debug.update,
            log=self.messages.append,
            record_execution_measurement=lambda kind, **fields: self.measurements.append((kind, fields)),
        )
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=answers) as answer, \
                mock.patch("timecapsulesmb.device.acpd.read_processes", side_effect=list(listings)) as processes, \
                mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("none")), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=True), \
                mock.patch("timecapsulesmb.device.acpd.pause") as pause:
            try:
                service_runtime.require_acpd_ready(self.CONNECTION, callbacks, reading=acp_reading(True))
                error = None
            except service_runtime.DeviceAccessError as exc:
                error = exc
        return error, debug, answer, processes, pause

    def wait_measurement(self) -> dict[str, object]:
        """The one disk_check_wait measurement, which reaches telemetry on
        success and failure alike (debug fields only go with a failure)."""
        waits = [fields for kind, fields in self.measurements if kind == "disk_check_wait"]
        self.assertEqual(len(waits), 1)
        return waits[0]

    def test_the_same_check_still_running_at_the_recheck_refuses_the_command_before_acpd_is_read(self) -> None:
        # ACPd broken as well: its way out is an unplug, which would cut the repair off.
        error, debug, answer, processes, pause = self.gate(self.repair, self.repair, answers=False)
        self.assertIsInstance(error, service_runtime.DiskCheckRunningError)
        self.assertEqual(error.code, "fsck_already_running")
        self.assertEqual(
            error.message,
            "A disk check (fsck_hfs) is still running on the device. Restarting or unplugging the device now would "
            "interrupt it. Nothing was changed.",
        )
        self.assertEqual(error.detail, "Running: fsck_hfs (pid 4211).")
        self.assertEqual(debug["disk_checks_running"], ["fsck_hfs (pid 4211)"])
        wait = self.wait_measurement()
        self.assertEqual(wait["result"], "refused")
        self.assertEqual(wait["looks"], [["fsck_hfs (pid 4211)"], ["fsck_hfs (pid 4211)"]])
        self.assertIn("duration_sec", wait)
        self.assertNotIn("acpd_problems", debug)
        pause.assert_called_once_with(service_runtime.DISK_CHECK_RECHECK_SECONDS)
        self.assertEqual(processes.call_count, 2)
        answer.assert_not_called()
        # The wait says why it waits.
        self.assertEqual(
            self.messages, ["A disk check (fsck_hfs) is running on the device. Checking again in 10 seconds..."],
        )
        # Every command but Disk Repair gets the generic way out; Disk Repair keeps its own.
        self.assertEqual(
            cli_steps("deploy", error.code),
            ("Keep the device plugged in and wait. On a large disk the check can take an hour or more.",
             "Then try again."),
        )
        self.assertTrue(cli_steps("fsck", error.code)[0].startswith("Keep the Time Capsule plugged in and wait"))

    def test_every_checker_that_kept_running_is_named(self) -> None:
        listing = self.listing(self.REPAIR_ROW, "  4300 379 39 S 1 select 0:00.20 fsck_msdos")
        error, debug, _answer, _processes, _pause = self.gate(listing, listing)
        self.assertTrue(error.message.startswith("A disk check (fsck_hfs, fsck_msdos) is still running on the device."))
        self.assertEqual(error.detail, "Running: fsck_hfs (pid 4211); fsck_msdos (pid 4300).")
        self.assertEqual(debug["disk_checks_running"], ["fsck_hfs (pid 4211)", "fsck_msdos (pid 4300)"])

    def test_only_the_checker_that_kept_running_is_refused(self) -> None:
        # diskd's quick check ended; the repair beside it did not.
        both = self.listing(self.REPAIR_ROW, "  4300 379 39 R 0 - 0:00.40 fsck_hfs")
        error, debug, _answer, _processes, pause = self.gate(both, self.repair)
        self.assertEqual(error.code, "fsck_already_running")
        self.assertEqual(debug["disk_checks_running"], ["fsck_hfs (pid 4211)"])
        pause.assert_called_once()

    def test_a_check_that_ends_before_the_recheck_lets_the_command_go_on_with_the_new_listing(self) -> None:
        error, debug, answer, processes, pause = self.gate(self.repair, self.listing())
        self.assertIsNone(error)
        pause.assert_called_once_with(service_runtime.DISK_CHECK_RECHECK_SECONDS)
        # ACPd's checks use the second listing; nothing reads a third.
        self.assertEqual(processes.call_count, 2)
        answer.assert_called_once_with(self.CONNECTION)
        self.assertNotIn("disk_checks_running", debug)
        # A wait that let the command go on still reaches telemetry.
        self.assertEqual(self.wait_measurement()["result"], "ended")
        self.assertEqual(self.wait_measurement()["looks"], [["fsck_hfs (pid 4211)"], []])

    def test_diskds_checks_of_one_volume_after_another_are_waited_out(self) -> None:
        # Another checker at each look is the next short check, not a long one.
        error, _debug, _answer, processes, pause = self.gate(
            self.quick_check(4211), self.quick_check(4220), self.listing(),
        )
        self.assertIsNone(error)
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(processes.call_count, 3)
        self.assertEqual(self.wait_measurement()["looks"], [["fsck_hfs (pid 4211)"], ["fsck_hfs (pid 4220)"], []])

    def test_a_new_checker_at_every_look_refuses_once_the_rechecks_run_out(self) -> None:
        pids = [4211 + 10 * look for look in range(service_runtime.DISK_CHECK_RECHECKS + 1)]
        error, debug, _answer, processes, pause = self.gate(*(self.quick_check(pid) for pid in pids))
        self.assertEqual(error.code, "fsck_already_running")
        self.assertEqual(debug["disk_checks_running"], [f"fsck_hfs (pid {pids[-1]})"])
        self.assertEqual(pause.call_count, service_runtime.DISK_CHECK_RECHECKS)
        self.assertEqual(processes.call_count, service_runtime.DISK_CHECK_RECHECKS + 1)
        self.assertEqual(len(self.wait_measurement()["looks"]), service_runtime.DISK_CHECK_RECHECKS + 1)

    def test_a_recheck_that_cannot_be_read_never_shows_the_repair_gone(self) -> None:
        # SSH or ps that does not answer, as on a disk a repair keeps busy, reads
        # as an empty or cut-short listing: the repair may still be running.
        for unreadable in ("", self.REPAIR_ROW, "  107 1 15 S 0 select 0:00.32 sshd"):
            with self.subTest(unreadable=unreadable):
                listings = [self.repair] + [unreadable] * service_runtime.DISK_CHECK_RECHECKS
                error, debug, answer, processes, pause = self.gate(*listings)
                self.assertEqual(error.code, "fsck_already_running")
                # Only that it was running when the device stopped answering.
                self.assertEqual(
                    error.message,
                    "A disk check (fsck_hfs) was running on the device, and the device stopped answering while "
                    "TimeCapsuleSMB waited for it. Restarting or unplugging the device now could interrupt it. "
                    "Nothing was changed.",
                )
                self.assertTrue(error.unanswered)
                self.assertEqual(debug["disk_checks_running"], ["fsck_hfs (pid 4211)"])
                self.assertEqual(pause.call_count, service_runtime.DISK_CHECK_RECHECKS)
                self.assertEqual(
                    self.wait_measurement()["looks"],
                    [["fsck_hfs (pid 4211)"]] + ["unreadable"] * service_runtime.DISK_CHECK_RECHECKS,
                )
                answer.assert_not_called()

    def test_a_listing_read_after_an_unreadable_one_decides(self) -> None:
        error, _debug, _answer, processes, pause = self.gate(self.repair, "", self.listing())
        self.assertIsNone(error)
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(self.wait_measurement()["looks"], [["fsck_hfs (pid 4211)"], "unreadable", []])
        error, debug, _answer, _processes, _pause = self.gate(self.repair, "", self.repair)
        self.assertEqual(error.code, "fsck_already_running")
        self.assertEqual(debug["disk_checks_running"], ["fsck_hfs (pid 4211)"])
        # Seen again after the gap: still running.
        self.assertFalse(error.unanswered)
        self.assertTrue(error.message.startswith("A disk check (fsck_hfs) is still running on the device."))

    def test_another_process_stuck_on_the_disk_does_not_hide_a_running_repair(self) -> None:
        # The disk's way out is an unplug, which would cut the repair off.
        listing = self.listing(self.REPAIR_ROW, "  379 1 39 D 127 tstile 0:00.40 diskd")
        error, debug, answer, _processes, _pause = self.gate(listing, listing)
        self.assertEqual(error.code, "fsck_already_running")
        self.assertEqual(debug["disk_checks_running"], ["fsck_hfs (pid 4211)"])
        self.assertNotIn("disk_io_stalls", debug)
        answer.assert_not_called()

    def test_a_listing_without_a_live_checker_is_never_rechecked(self) -> None:
        # A first listing that cannot be read shows no checker, as before this check.
        for listing in ("", self.listing("  4211 379 39 Z 0 - 0:00.00 fsck_hfs"),
                        self.listing("  4212 379 39 D 3 biowait 0:01.00 mount_hfs")):
            with self.subTest(listing=listing):
                error, _debug, _answer, processes, pause = self.gate(listing)
                self.assertIsNone(error)
                pause.assert_not_called()
                processes.assert_called_once_with(self.CONNECTION)
                self.assertEqual(self.measurements, [])
                self.assertEqual(self.messages, [])

    def test_a_checker_stuck_on_the_disk_is_the_disk_not_a_running_check(self) -> None:
        error, debug, _answer, processes, pause = self.gate(self.listing(self.STUCK_REPAIR_ROW))
        # Its own code: a repair on a failing disk can wait that long and still
        # finish, and its way out gives it time before the unplug.
        self.assertEqual(error.code, "disk_check_not_responding")
        self.assertTrue(error.message.startswith("A disk on the device has stopped responding"))
        self.assertEqual(debug["disk_io_stalls"], ["fsck_hfs (pid 4211) waiting on biowait for 127+ s"])
        self.assertNotIn("disk_checks_running", debug)
        pause.assert_not_called()
        processes.assert_called_once_with(self.CONNECTION)
        # A repair on a failing disk can wait that long and still finish: the
        # way out gives it time before the unplug.
        for operation in ("fsck", "deploy", "activate"):
            steps = cli_steps(operation, error.code)
            self.assertTrue(steps[0].startswith("If a disk repair is running, give it a few more minutes first"))
            self.assertEqual(steps[1:], cli_steps(operation, "disk_not_responding"))

    def test_a_checker_stuck_by_the_recheck_is_reported_as_the_disk(self) -> None:
        error, debug, _answer, processes, pause = self.gate(self.repair, self.listing(self.STUCK_REPAIR_ROW))
        self.assertEqual(error.code, "disk_check_not_responding")
        self.assertNotIn("disk_checks_running", debug)
        self.assertEqual(self.wait_measurement()["looks"], [["fsck_hfs (pid 4211)"], []])
        pause.assert_called_once_with(service_runtime.DISK_CHECK_RECHECK_SECONDS)
        self.assertEqual(processes.call_count, 2)

    def gate_without_restart(self, *listings: str):
        """require_acpd_ready for work that neither restarts the device nor uses its disk."""
        debug: dict[str, object] = {}
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=True), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", side_effect=list(listings)) as processes, \
                mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("none")), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=True), \
                mock.patch("timecapsulesmb.device.acpd.pause") as pause:
            try:
                service_runtime.require_acpd_ready(
                    self.CONNECTION, OperationCallbacks(add_debug_fields=debug.update), reading=acp_reading(True),
                    restarts=False,
                )
                error = None
            except service_runtime.DeviceAccessError as exc:
                error = exc
        return error, debug, processes, pause

    def test_work_that_does_not_restart_the_device_never_waits_for_a_check(self) -> None:
        # A flash backup, plan or patch cannot interrupt a repair.
        error, debug, processes, pause = self.gate_without_restart(self.repair)
        self.assertIsNone(error)
        pause.assert_not_called()
        processes.assert_called_once_with(self.CONNECTION)
        self.assertNotIn("disk_checks_running", debug)

    def test_work_that_does_not_restart_the_device_still_refuses_a_stuck_disk(self) -> None:
        # ACPd waits behind the disk, so the work would hang on it anyway.
        error, _debug, _processes, pause = self.gate_without_restart(self.listing(self.STUCK_REPAIR_ROW))
        self.assertEqual(error.code, "disk_check_not_responding")
        pause.assert_not_called()

    def test_a_rejected_password_is_refused_before_the_disk_is_looked_at(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.read_processes") as processes:
            with self.assertRaises(service_runtime.DeviceAccessError) as raised:
                service_runtime.require_acpd_ready(self.CONNECTION, OperationCallbacks(), reading=acp_reading(False))
        self.assertEqual(raised.exception.code, "auth_failed")
        processes.assert_not_called()


def finished_listing(*rows: str) -> str:
    """A PROCESS_SNAPSHOT_COMMAND listing that finished, with this login's sshd and ACPd."""
    from timecapsulesmb.device.processes import PS_LISTING_END

    return "\n".join(("  107 1 15 S 0 select 0:00.32 sshd", "  190 1 15 Ia 127 select 0:01.40 ACPd", *rows, PS_LISTING_END))


WPA_ROW = "  381 190 15 S 6 select 0:00.14 wpa_supplicant"


class PreflightRecordsWifiClientTests(unittest.TestCase):
    """The preflight's first listing records whether the device reaches its
    network over Wi-Fi, as an operation field: telemetry on every run, and the
    answer wifi_link_error uses when the operation fails later."""

    def preflight(self, listing: str) -> dict[str, object]:
        fields: dict[str, object] = {}
        callbacks = OperationCallbacks(update_fields=fields.update)
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=True), \
                mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("none")), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=True):
            service_runtime.require_acpd_ready(SshConnection("root@10.0.0.2", "pw", ""), callbacks, reading=acp_reading(True))
        return fields

    def test_a_device_joined_to_another_wifi_network_is_recorded_as_a_wifi_client(self) -> None:
        self.assertIs(self.preflight(finished_listing(WPA_ROW))["wifi_client"], True)

    def test_a_cabled_device_is_recorded_as_not_a_wifi_client(self) -> None:
        self.assertIs(self.preflight(finished_listing())["wifi_client"], False)

    def test_a_listing_that_did_not_finish_records_nothing(self) -> None:
        # update_fields drops None, so wifi_link_error later looks for itself.
        self.assertIsNone(self.preflight("  107 1 15 S 0 select 0:00.32 sshd")["wifi_client"])


class ProbeTimeoutErrorTests(unittest.TestCase):
    def test_a_probe_that_timed_out_raises_with_the_timeout_as_its_cause(self) -> None:
        # Not "SSH connection dropped": the error keeps the timeout, so the app
        # and the CLI give it the timeout's guidance (bare_timeout).
        from timecapsulesmb.transport.errors import bare_timeout
        timeout = SshCommandTimeout("Timed out waiting for ssh command to finish: uname")
        probe = ProbeResult(ssh_status=SshAccessStatus.TRANSPORT_FAILED, error=str(timeout), os_name="",
                            os_release="", arch="", elf_endianness="unknown", failure=timeout)
        error = service_runtime.probe_failure_error(probe, SshConnection("root@10.0.0.2", "pw", ""))
        self.assertEqual(error.code, ErrorCode.REMOTE_ERROR)
        self.assertIs(error.__cause__, timeout)
        self.assertTrue(bare_timeout(error))

    RUNNING = "  107 1 15 S 0 select 0:00.32 sshd\n  190 1 15 Sa 8 kqread 0:00.00 ACPd\ntcapsule-ps: end\n"
    STUCK = RUNNING.replace("tcapsule-ps: end", "  421 379 39 D 127 biolock 0:00.00 mount_hfs\ntcapsule-ps: end")

    def acp_left_waiting(self, *, answers: bool | Exception, listing: str = RUNNING) -> DeviceError:
        """The error of a probe whose model read ACPd left waiting; `answers`
        is ACPd's answer to the syUT read after it."""
        waiting = AcpNoAnswer("acp -q syAP got no answer from the device's AirPort service within 30 seconds")
        probe = ProbeResult(ssh_status=SshAccessStatus.TRANSPORT_FAILED, error=str(waiting), os_name="",
                            os_release="", arch="", elf_endianness="unknown", failure=waiting)
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", side_effect=[answers]), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing):
            return service_runtime.probe_failure_error(probe, SshConnection("root@10.0.0.2", "pw", ""))

    def test_a_model_read_that_acpd_left_waiting_names_what_holds_it(self) -> None:
        for name, listing, code in (
            ("ACPd itself", self.RUNNING, ErrorCode.ACPD_BROKEN),
            ("a disk behind it", self.STUCK, ErrorCode.DISK_NOT_RESPONDING),
            ("a stuck disk with an ACPd that still answers", self.STUCK, ErrorCode.DISK_NOT_RESPONDING),
        ):
            with self.subTest(name):
                error = self.acp_left_waiting(answers="still answers" in name, listing=listing)
                self.assertEqual(error.code, code)
                self.assertFalse(service_runtime.wifi_link_error(error, known=True))

    def test_a_model_read_acpd_only_answered_late_keeps_the_timeout(self) -> None:
        error = self.acp_left_waiting(answers=True)
        self.assertEqual(error.code, ErrorCode.REMOTE_ERROR)
        self.assertIsInstance(error.__cause__, AcpNoAnswer)
        # SSH brought the device's own verdict back: the link is not slow.
        self.assertFalse(service_runtime.wifi_link_error(error, known=True))

    def test_a_model_read_followed_by_a_dead_link_is_the_link_s(self) -> None:
        with self.assertRaises(AcpNoAnswer) as raised:
            self.acp_left_waiting(answers=SshCommandTimeout("Timed out waiting for ssh command to finish: acp"))
        self.assertTrue(service_runtime.wifi_link_error(raised.exception, known=True))

    def test_a_probe_whose_connection_closed_keeps_its_own_code(self) -> None:
        probe = ProbeResult(ssh_status=SshAccessStatus.TRANSPORT_FAILED, error="Connection closed by remote host",
                            os_name="", os_release="", arch="", elf_endianness="unknown")
        error = service_runtime.probe_failure_error(probe, SshConnection("root@10.0.0.2", "pw", ""))
        self.assertEqual(error.code, ErrorCode.SSH_TRANSPORT_FAILED)


class WifiLinkErrorTests(unittest.TestCase):
    """wifi_link_error decides, for the error an operation ends with, whether
    it is the device's Wi-Fi link: only SSH and upload timeouts qualify, and
    only the operation's recorded answer decides. It never reads the device
    itself: a look after a timeout could add more than a minute of silence."""

    TIMEOUT = SshCommandTimeout("Timed out waiting for ssh command to finish: /usr/bin/acp -q MaSt")

    def classify(self, exc: BaseException, *, known: object) -> bool:
        with mock.patch("timecapsulesmb.device.acpd.read_processes") as read, \
                mock.patch("timecapsulesmb.transport.ssh.run_process") as ssh:
            verdict = service_runtime.wifi_link_error(exc, known=known)
        read.assert_not_called()
        ssh.assert_not_called()
        return verdict

    def test_the_recorded_answer_decides(self) -> None:
        self.assertIs(self.classify(self.TIMEOUT, known=True), True)
        self.assertIs(self.classify(self.TIMEOUT, known=False), False)

    def test_a_connect_timeout_counts_as_a_timeout(self) -> None:
        # ssh's ConnectTimeout: the link that did not answer the login.
        error = SshConnectTimeout("Timed out connecting to the device over SSH")
        self.assertIs(self.classify(error, known=True), True)
        self.assertIs(self.classify(error, known=False), False)

    def test_an_unrecorded_link_says_no_without_reading_the_device(self) -> None:
        # The preflight's listing did not finish, or there was no preflight.
        self.assertIs(self.classify(self.TIMEOUT, known=None), False)

    def test_coded_errors_that_are_an_ssh_deadline_qualify_like_an_ssh_timeout(self) -> None:
        # A slow link runs these deadlines out as surely as a slow disk.
        for code in ("payload_upload_timeout", "disk_write_test_unresponsive", "xattr_migration_timeout",
                     "runtime_not_answered"):
            with self.subTest(code=code):
                self.assertIs(self.classify(DeployDeviceError("timed out", code=code), known=True), True)
                self.assertIs(self.classify(DeployDeviceError("timed out", code=code), known=False), False)

    def test_service_checks_that_all_timed_out_get_the_wifi_card_on_a_wifi_device(self) -> None:
        # The error runtime_failure_error builds when no check answered after
        # the restart: on a Wi-Fi device that is the link's symptom.
        from timecapsulesmb.device.probe import ManagedRuntimeProbeResult, ProbeStepResult, ReadinessProbeResult
        from timecapsulesmb.services.runtime_verification import runtime_failure_error
        timed_out = ManagedRuntimeProbeResult(
            ready=False,
            detail="runtime verification timed out",
            smbd=ReadinessProbeResult(ready=False, detail="smbd probe timed out", steps=(
                ProbeStepResult("smbd", "timeout", "smbd probe timed out"),
            )),
            mdns=ReadinessProbeResult(ready=False, detail="mDNS probe timed out", steps=(
                ProbeStepResult("mdns_process_table", "timeout", "mDNS probe timed out"),
            )),
        )
        error = runtime_failure_error(timed_out, "Managed runtime did not become ready after reboot.")
        self.assertEqual(error.code, ErrorCode.RUNTIME_NOT_ANSWERED)
        self.assertIs(self.classify(error, known=True), True)
        self.assertIs(self.classify(error, known=False), False)

    def test_a_command_exit_made_from_an_error_is_judged_by_that_error(self) -> None:
        # The CLI sees the SystemExit a command turned the error into.
        def exit_from(error: BaseException) -> SystemExit:
            try:
                raise error
            except BaseException as exc:
                try:
                    raise SystemExit(str(exc)) from exc
                except SystemExit as exit_:
                    return exit_
        slow = exit_from(DeployDeviceError("timed out", code="payload_upload_timeout"))
        self.assertIs(self.classify(slow, known=True), True)
        stuck = DeployDeviceError("A service on the device is stuck", code="manager_stop_timeout")
        stuck.__cause__ = self.TIMEOUT
        self.assertIs(self.classify(exit_from(stuck), known=True), False)
        self.assertIs(self.classify(exit_from(self.TIMEOUT), known=True), True)

    def test_an_error_that_wrapped_a_timeout_without_a_cause_qualifies(self) -> None:
        for code in (None, "remote_error"):
            with self.subTest(code=code):
                wrapped = DeployDeviceError("The disks could not be read.", code=code)
                wrapped.__cause__ = self.TIMEOUT
                self.assertIs(self.classify(wrapped, known=True), True)

    def test_other_errors_keep_their_own_diagnosis_on_a_wifi_device(self) -> None:
        # A coded error has its own diagnosis, even one an SSH timeout caused.
        stuck = DeployDeviceError("A service on the device is stuck", code="manager_stop_timeout")
        stuck.__cause__ = self.TIMEOUT
        for exc in (SshError("Connection refused"), stuck, ConfigError("bad .env")):
            with self.subTest(exc=type(exc).__name__):
                self.assertIs(self.classify(exc, known=True), False)


class StrictDiskCheckTests(unittest.TestCase):
    """The strict check, for work that writes the disk itself (Wipe Internal
    Disk): diskd's erase, format and mount steps count too, and a process list
    that cannot be read refuses."""

    CONNECTION = SshConnection("root@10.0.0.2", "pw", "")
    DISKD_ROW = "  379 1 379 S 0 - 0:01.00 diskd"
    FORMAT_ROW = "  501 379 379 D 2 biowait 0:03.00 newfs_hfs"
    listing = staticmethod(RequireAcpdReadyDiskCheckTests.listing)

    def check(self, *listings: str, strict: bool = True):
        self.messages: list[str] = []
        self.measurements: list[tuple[str, dict[str, object]]] = []
        callbacks = OperationCallbacks(
            log=self.messages.append,
            record_execution_measurement=lambda kind, **fields: self.measurements.append((kind, fields)),
        )
        with mock.patch("timecapsulesmb.device.acpd.read_processes", side_effect=list(listings)) as processes, \
                mock.patch("timecapsulesmb.device.acpd.pause") as pause:
            try:
                service_runtime.require_no_disk_check(self.CONNECTION, callbacks, strict=strict)
                error = None
            except service_runtime.DiskCheckRunningError as exc:
                error = exc
        return error, processes, pause

    def test_a_lasting_format_refuses_every_command_and_says_that_it_is_a_format(self) -> None:
        busy = self.listing(self.DISKD_ROW, self.FORMAT_ROW)
        for strict in (True, False):
            with self.subTest(strict=strict):
                error, _processes, _pause = self.check(busy, busy, strict=strict)
                self.assertEqual([check.describe() for check in error.checks], ["newfs_hfs (pid 501)"])
                self.assertEqual(error.code, "disk_format_running")
                self.assertEqual(error.message, "The device is formatting a disk. Restarting or unplugging the device "
                                                "now would interrupt it. Nothing was changed.")
                self.assertEqual(
                    self.messages, ["A disk job (newfs_hfs) is running on the device. Checking again in 10 seconds..."],
                )
                self.assertEqual(self.measurements[0][1]["strict"], strict)

    def test_a_format_that_ends_meanwhile_lets_every_command_go_on(self) -> None:
        for strict in (True, False):
            with self.subTest(strict=strict):
                error, _processes, _pause = self.check(
                    self.listing(self.DISKD_ROW, self.FORMAT_ROW), self.listing(self.DISKD_ROW), strict=strict)
                self.assertIsNone(error)

    def test_a_device_that_stops_answering_during_a_format_may_still_be_formatting(self) -> None:
        error, _processes, _pause = self.check(self.listing(self.DISKD_ROW, self.FORMAT_ROW), "", "", "", strict=False)
        self.assertEqual(error.code, "disk_format_running")
        self.assertIn("was formatting a disk, and it stopped answering", error.message)

    def test_diskds_other_steps_refuse_only_the_strict_check(self) -> None:
        busy = self.listing(self.DISKD_ROW, "  501 379 379 D 2 biowait 0:03.00 mount_hfs")
        error, _processes, _pause = self.check(busy, busy)
        self.assertEqual(error.code, "fsck_already_running")
        # They take a moment, or run at every mount: a restart does not wait.
        error, processes, _pause = self.check(busy, strict=False)
        self.assertIsNone(error)
        self.assertEqual(processes.call_count, 1)

    def test_a_list_the_device_could_not_start_is_left_for_the_caller_to_name(self) -> None:
        # Not "unreadable", whose way out is about a disk job: the listing
        # goes back, and the caller refuses with what it says.
        for strict in (True, False):
            with self.subTest(strict=strict):
                error, processes, pause = self.check("sh: Cannot fork\n", strict=strict)
                self.assertIsNone(error)
                self.assertEqual(processes.call_count, 1)
                pause.assert_not_called()

    def test_an_unreadable_first_list_refuses_only_the_strict_check(self) -> None:
        from timecapsulesmb.device.disk_errors import PROCESS_LIST_UNREADABLE_MESSAGE
        for unreadable in ("", "  379 1 379 S 0 - 0:01.00 diskd"):
            with self.subTest(unreadable=unreadable):
                error, processes, pause = self.check(unreadable)
                self.assertTrue(error.unreadable)
                self.assertEqual(error.message, f"{PROCESS_LIST_UNREADABLE_MESSAGE} Nothing was changed.")
                self.assertIsNone(error.detail)
                self.assertEqual(processes.call_count, 1)
                pause.assert_not_called()
                self.assertEqual(self.measurements, [("disk_check_wait", {
                    "result": "unreadable", "looks": ["unreadable"], "duration_sec": 0.0, "strict": True,
                })])
                error, _processes, _pause = self.check(unreadable, strict=False)
                self.assertIsNone(error)


class ConfirmDeviceAddressTests(unittest.TestCase):
    """The saved address checked against the AirPort MAC the app saved."""

    MOVED = LocateResult("found", host="root@10.0.0.9", address="10.0.0.9")

    def confirm(self, reading, located: LocateResult | None = None):
        recorder = RecordingCallbacks()
        locate = mock.Mock(return_value=located or LocateResult("not_found"))
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading), \
                mock.patch("timecapsulesmb.services.runtime.locate_airport", locate):
            try:
                outcome = service_runtime.confirm_device_address("root@10.0.0.2", "pw", DEVICE_AIRPORT_MAC, recorder.callbacks())[0]
            except service_runtime.DeviceAccessError as exc:
                outcome = exc
        return outcome, locate, recorder

    def test_the_device_at_its_saved_address_is_used_there(self) -> None:
        for reading in (acp_reading(True), AirportAcpReading(password_matches=True, airport_mac=None)):
            with self.subTest(reading=reading):
                outcome, locate, recorder = self.confirm(reading)

                self.assertEqual(outcome, "root@10.0.0.2")
                locate.assert_not_called()
                self.assertNotIn("current_host", recorder.fields)

    def test_a_device_that_moved_is_used_at_its_new_address(self) -> None:
        readings = {
            "unreachable": acp_reading(None),
            # Another AirPort took the address, with another password or the same one.
            "password_rejected": acp_reading(False),
            "identity_mismatch": AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:02"),
        }
        for trigger, reading in readings.items():
            with self.subTest(trigger=trigger):
                outcome, locate, recorder = self.confirm(reading, self.MOVED)

                self.assertEqual(outcome, "root@10.0.0.9")
                self.assertEqual(locate.call_args.kwargs["trigger"], trigger)
                self.assertEqual(locate.call_args.kwargs["current_host"], "root@10.0.0.2")
                self.assertEqual(recorder.fields["current_host"], "root@10.0.0.9")
                self.assertIn("The device now answers at 10.0.0.9; the saved address is out of date.", recorder.messages)

    def test_a_device_found_nowhere_else_stays_at_its_saved_address(self) -> None:
        # The command's own probe or password check then says what is wrong.
        for reading in (acp_reading(None), acp_reading(False)):
            with self.subTest(reading=reading):
                outcome, _locate, recorder = self.confirm(reading)

                self.assertEqual(outcome, "root@10.0.0.2")
                self.assertNotIn("current_host", recorder.fields)

    def test_another_airport_at_the_address_with_the_device_nowhere_fails(self) -> None:
        outcome, _locate, _recorder = self.confirm(AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:02"))

        self.assertIsInstance(outcome, service_runtime.DeviceAccessError)
        self.assertEqual(outcome.code, "device_identity_mismatch")
        self.assertIn("A different AirPort answers at the saved address", str(outcome))
        self.assertIn("Saved address 10.0.0.2.", str(outcome))

    def test_a_device_back_with_another_password_is_reported_and_stays_at_its_saved_address(self) -> None:
        # Only the record's MAC says it is this device, and the record may be a
        # stale cache entry for an address another AirPort took.
        located = LocateResult("password_rejected", address="10.0.1.1")
        outcome, _locate, recorder = self.confirm(acp_reading(None), located)

        self.assertEqual(outcome, "root@10.0.0.2")
        self.assertIn(located.rejected_note, recorder.messages)

    def test_the_read_that_placed_the_device_is_returned_for_the_password_check(self) -> None:
        cases = {
            "there": (acp_reading(True), None, ("root@10.0.0.2", acp_reading(True))),
            "moved": (acp_reading(None), self.MOVED, ("root@10.0.0.9", acp_reading(True))),
            # An unanswered read carries the saved MAC, for a later read there.
            "unanswered": (acp_reading(None), None, ("root@10.0.0.2", replace(acp_reading(None), saved_mac=DEVICE_AIRPORT_MAC))),
            # The record still listing this address shows the device is up there.
            "unanswered, listed": (
                acp_reading(None), LocateResult("not_moved"),
                ("root@10.0.0.2", replace(acp_reading(None), saved_mac=DEVICE_AIRPORT_MAC)),
            ),
            # A saved hostname is taken as current without a browse: nothing listed it.
            "unanswered, hostname": (
                acp_reading(None), LocateResult("not_moved"),
                ("root@10.0.0.2", replace(acp_reading(None), saved_mac=DEVICE_AIRPORT_MAC)),
            ),
        }
        for case, (reading, located, expected) in cases.items():
            with self.subTest(case=case):
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading), \
                        mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=located or LocateResult("not_found")):
                    result = service_runtime.confirm_device_address("root@10.0.0.2", "pw", DEVICE_AIRPORT_MAC, RecordingCallbacks().callbacks())
                self.assertEqual(result, expected)


class AirportIdentityTests(unittest.TestCase):
    """The device identity commands report, for the app to save with its profile."""

    def test_the_fields_carry_the_mac_and_the_names_apple_advertises(self) -> None:
        cases = {
            "name": (("Gregory's AirPort Time Capsule", None), {
                "airport_instance_name": "Gregory's AirPort Time Capsule",
                # ACPd drops the apostrophe and keeps case; the app compares lowercased.
                "airport_host_label": "gregorys-airport-time-capsule", "airport_host_label_source": "syNm",
            }),
            # ACPd takes the host label from syDN before syNm; such a label stays when syNm changes.
            "dns name": (("Office", "Den Capsule"), {"airport_instance_name": "Office", "airport_host_label": "den-capsule",
                                                     "airport_host_label_source": "syDN"}),
            # A syDN with nothing ACPd keeps (all non-ASCII) leaves the label to syNm.
            "unusable dns name": (("Office", "日本"), {"airport_instance_name": "Office", "airport_host_label": "office",
                                                     "airport_host_label_source": "syNm"}),
            # Over 63 bytes mDNSResponder advertises a name of its own.
            "long name": (("x" * 64, None), {"airport_host_label": "x" * 63, "airport_host_label_source": "syNm"}),
            # No name of its own: Base-Station-... names no device.
            "no name": ((None, None), {}),
            "non-ASCII name": (("日本語", None), {"airport_instance_name": "日本語"}),
        }
        for case, ((name, dns_name), expected) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(service_runtime.airport_identity_fields(DEVICE_AIRPORT_MAC, name, dns_name),
                                 {"airport_mac": DEVICE_AIRPORT_MAC, **expected})
        self.assertEqual(service_runtime.airport_identity_fields(None, "Office"), {})

    def test_only_a_read_that_took_the_password_is_reported(self) -> None:
        named = AirportAcpReading(password_matches=True, airport_mac=DEVICE_AIRPORT_MAC, airport_name="Office")
        cases = {
            "match": (named, {"airport_mac": DEVICE_AIRPORT_MAC, "airport_instance_name": "Office", "airport_host_label": "office",
                              "airport_host_label_source": "syNm"}),
            "rejected": (AirportAcpReading(password_matches=False), {}),
            "unanswered": (acp_reading(None), {}),
            "no mac": (AirportAcpReading(password_matches=True, airport_name="Office"), {}),
        }
        for case, (reading, expected) in cases.items():
            with self.subTest(case=case):
                recorder = RecordingCallbacks()
                service_runtime.report_airport_identity(recorder.callbacks(), reading)
                self.assertEqual(recorder.fields, expected)

    def test_the_password_check_before_a_reboot_reports_the_device(self) -> None:
        recorder = RecordingCallbacks()
        reading = AirportAcpReading(password_matches=True, airport_mac=DEVICE_AIRPORT_MAC, airport_name="Office")
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=True):
            service_runtime.require_acpd_ready(SshConnection("root@10.0.0.2", "pw", ""), recorder.callbacks(), reading=reading)
        self.assertEqual(recorder.fields["airport_mac"], DEVICE_AIRPORT_MAC)
        self.assertEqual(recorder.fields["airport_instance_name"], "Office")

    def test_a_rejected_password_check_reports_nothing(self) -> None:
        recorder = RecordingCallbacks()
        with self.assertRaises(service_runtime.DeviceAccessError):
            service_runtime.require_acpd_ready(SshConnection("root@10.0.0.2", "pw", ""), recorder.callbacks(), reading=acp_reading(False))
        self.assertEqual(recorder.fields, {})

    def test_the_saved_device_at_its_address_is_reported_another_airport_is_not(self) -> None:
        named = AirportAcpReading(password_matches=True, airport_mac=DEVICE_AIRPORT_MAC, airport_name="Office")
        other = AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:02", airport_name="Den")
        for reading, reported in ((named, True), (other, False)):
            with self.subTest(reading=reading):
                recorder = RecordingCallbacks()
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading) as read, \
                        mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=LocateResult("not_found")):
                    try:
                        service_runtime.confirm_device_address("root@10.0.0.2", "pw", DEVICE_AIRPORT_MAC, recorder.callbacks())
                    except service_runtime.DeviceAccessError:
                        pass
                # Commands read twice before looking elsewhere; configure once.
                read.assert_called_once_with("root@10.0.0.2", "pw", attempts=2)
                self.assertEqual("airport_mac" in recorder.fields, reported)
                self.assertNotIn("Den", recorder.fields.values())

    def test_the_saved_device_at_its_address_reports_the_router_toward_it(self) -> None:
        # Every command confirms the saved device first: that is where the app
        # learns the router it saves for a later silent device.
        named = AirportAcpReading(password_matches=True, airport_mac=DEVICE_AIRPORT_MAC, airport_name="Office")
        networks = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)
        place = NetworkPlace(networks, (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))
        recorder = RecordingCallbacks()
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=named), \
                mock.patch("timecapsulesmb.services.runtime.running_in_app", return_value=True), \
                mock.patch("timecapsulesmb.checks.network.read_network_place", return_value=place):
            service_runtime.confirm_device_address("root@10.0.0.2", "pw", DEVICE_AIRPORT_MAC, recorder.callbacks())
        self.assertEqual(recorder.fields["lan_router_mac"], "aa:00:00:00:00:01")

    def test_learning_reads_once(self) -> None:
        recorder = RecordingCallbacks()
        reading = AirportAcpReading(password_matches=True, airport_mac=DEVICE_AIRPORT_MAC, airport_name="Office")
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading) as read:
            service_runtime.learn_airport_identity("root@10.0.0.2", "pw", recorder.callbacks())
        read.assert_called_once_with("root@10.0.0.2", "pw", attempts=1)
        self.assertEqual(recorder.fields["airport_mac"], DEVICE_AIRPORT_MAC)


class LanRouterReportTests(unittest.TestCase):
    """The router toward the device, reported with its identity whenever a
    read with the right password reached it, so the app saves it and a later
    device that answers nothing is judged against it."""

    NETWORKS = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)

    def report(self, host: str, place, *, in_app: bool = True):
        recorder = RecordingCallbacks()
        reading = AirportAcpReading(password_matches=True, airport_mac=DEVICE_AIRPORT_MAC)
        with mock.patch("timecapsulesmb.services.runtime.running_in_app", return_value=in_app), \
                mock.patch("timecapsulesmb.checks.network.read_network_place", return_value=place) as read:
            service_runtime.report_airport_identity(recorder.callbacks(), reading, host)
        self.read_place = read
        return recorder.fields

    def test_the_cli_does_not_read_its_routers_for_the_identity(self) -> None:
        # The CLI saves its router only in configure: reading one on every
        # command would run netstat and arp for nothing.
        place = NetworkPlace(self.NETWORKS, (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))

        fields = self.report("root@10.0.0.2", place, in_app=False)

        self.assertEqual(fields["airport_mac"], DEVICE_AIRPORT_MAC)
        self.assertNotIn("lan_router_mac", fields)
        self.read_place.assert_not_called()

    def test_the_router_toward_a_device_on_this_computers_network_is_reported(self) -> None:
        place = NetworkPlace(self.NETWORKS, (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))

        self.assertEqual(self.report("root@10.0.0.2", place)["lan_router_mac"], "aa:00:00:00:00:01")

    def test_a_device_reached_through_a_router_or_an_unreadable_router_reports_none(self) -> None:
        for name, host, place in (
            ("routed", "root@192.168.9.2", NetworkPlace(self.NETWORKS, (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),))),
            ("unresolved", "root@10.0.0.2", NetworkPlace(self.NETWORKS, (Router("en0", "10.0.0.1", None),))),
            ("no place", "root@10.0.0.2", None),
        ):
            with self.subTest(name):
                fields = self.report(host, place)
                self.assertNotIn("lan_router_mac", fields)
                self.assertEqual(fields["airport_mac"], DEVICE_AIRPORT_MAC)

    def test_the_saved_router_comes_from_the_config_in_one_spelling(self) -> None:
        from timecapsulesmb.checks.network import saved_router_mac

        self.assertEqual(saved_router_mac(app_config({"TC_LAN_ROUTER_MAC": "AA:0:0:0:0:1"})), "aa:00:00:00:00:01")
        for value in ("", "not a mac", "00:00:00:00:00:00"):
            with self.subTest(value=value):
                self.assertIsNone(saved_router_mac(app_config({"TC_LAN_ROUTER_MAC": value})))
        self.assertIsNone(saved_router_mac(None))

    def test_the_apps_saved_router_replaces_the_one_configure_wrote(self) -> None:
        from timecapsulesmb.services.credentials import overlay_request_airport_mac

        config = app_config({**valid_env(), "TC_LAN_ROUTER_MAC": "aa:00:00:00:00:01"})
        newer = overlay_request_airport_mac(config, {"lan_router_mac": "AA:00:00:00:00:02"})
        self.assertEqual(newer.get("TC_LAN_ROUTER_MAC"), "aa:00:00:00:00:02")
        # None from the app, or nothing usable, keeps configure's.
        for params in ({}, {"lan_router_mac": "junk"}, {"lan_router_mac": 5}):
            with self.subTest(params=params):
                self.assertEqual(overlay_request_airport_mac(config, params).get("TC_LAN_ROUTER_MAC"), "aa:00:00:00:00:01")


class LeftNetworkErrorTests(unittest.TestCase):
    """What an SSH failure means once this computer is elsewhere, for the app
    and the CLI."""

    HOME, OTHER = "aa:00:00:00:00:01", "bb:00:00:00:00:09"
    LOST = SshError("Connecting to the device failed, SSH error: Connection reset by peer")

    def ask(self, exc: BaseException, router: str | None = OTHER, *, connection: object = "saved", **kwargs):
        lan = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
        place = NetworkPlace(lan, (Router("en0", "10.0.0.1", router),)) if router else NetworkPlace((), ())
        if connection == "saved":
            connection = SshConnection("root@10.0.0.2", "pw", "", home=HomeNetwork(self.HOME))
        with mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place):
            return service_runtime.left_network_error(exc, connection, **kwargs)

    def test_a_failure_of_the_connection_is_this_computer_s_once_it_is_elsewhere(self) -> None:
        wrapped = DeviceError("Could not read the disk.")
        wrapped.__cause__ = self.LOST
        coded = DeviceError("ssh", code=ErrorCode.REMOTE_ERROR)
        coded.__cause__ = self.LOST
        for exc in (self.LOST, wrapped, coded, SshCommandTimeout("Timed out waiting for ssh command to finish: ps"),
                    SshConnectTimeout("Timed out connecting to the device over SSH")):
            with self.subTest(exc=type(exc).__name__):
                error = self.ask(exc)
                self.assertEqual(error.code, "device_off_network")
                self.assertNotIn("nplug", str(error))
                self.assertIsNone(self.ask(exc, self.HOME))
                self.assertIn("has no network connection", str(self.ask(exc, None)))

    def test_what_names_its_own_cause_keeps_it(self) -> None:
        dead_disk = DeviceError("The disk is not responding.", code=ErrorCode.DISK_NOT_RESPONDING)
        dead_disk.__context__ = self.LOST
        for exc in (dead_disk, SshAuthenticationError("denied"), SshLocalNetworkFilteredError("filtered"),
                    DeviceError("The payload is damaged."), ValueError("bad"),
                    # The device itself answered.
                    SshCannotForkError("sh: Cannot fork")):
            with self.subTest(exc=repr(exc)):
                self.assertIsNone(self.ask(exc))
        self.assertIsNone(self.ask(self.LOST, connection=None))

    def test_after_the_restart_only_its_result_is_open(self) -> None:
        error = self.ask(self.LOST, came_back=True)
        self.assertEqual(error.code, "restart_not_checked")
        self.assertIn("The device restarted, but its result could not be checked.", str(error))
        for came_back in (None, False):
            self.assertEqual(self.ask(self.LOST, came_back=came_back).code, "device_off_network")

    def test_a_password_another_host_rejects_is_not_the_device_s(self) -> None:
        # The AirPort service answers at home, or its router was replaced.
        for matches, router, code in ((None, self.OTHER, "device_off_network"), (None, self.HOME, "auth_failed"),
                                      (True, self.OTHER, "ssh_password_not_applied"), (False, self.OTHER, "auth_failed")):
            lan = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)
            with self.subTest(matches=matches, router=router), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place",
                               return_value=NetworkPlace(lan, (Router("en0", "10.0.0.1", router),))):
                error = service_runtime.ssh_password_error(
                    SshConnection("root@10.0.0.2", "pw", "", home=HomeNetwork(self.HOME)), "Permission denied", reading=acp_reading(matches))
                self.assertEqual(error.code, code)


class FollowSavedDeviceTests(unittest.TestCase):
    """The saved device reached where it answers now, for the app and the CLI."""

    def follow(self, values: dict[str, str], airport_mac, *, host="root@10.0.0.2", reading=None):
        config = app_config(values)
        result = (host, reading or acp_reading(True))
        with mock.patch("timecapsulesmb.services.runtime.confirm_device_address", return_value=result) as confirm:
            followed, device_reading = service_runtime.follow_saved_device(config, airport_mac, RecordingCallbacks().callbacks())
        return config, followed, device_reading, confirm

    def test_without_a_mac_or_a_password_nothing_is_read(self) -> None:
        for values, mac in ((valid_env(), None), ({**valid_env(), "TC_PASSWORD": ""}, DEVICE_AIRPORT_MAC)):
            with self.subTest(mac=mac):
                config, followed, device_reading, confirm = self.follow(values, mac)
                self.assertIs(followed, config)
                self.assertIsNone(device_reading)
                confirm.assert_not_called()

    def test_a_device_at_its_saved_address_keeps_the_config(self) -> None:
        values = valid_env()
        config, followed, device_reading, _confirm = self.follow(values, DEVICE_AIRPORT_MAC, host=values["TC_HOST"])
        self.assertIs(followed, config)
        self.assertEqual(device_reading, (values["TC_HOST"], acp_reading(True)))

    def test_a_replaced_router_changes_only_this_commands_copy(self) -> None:
        # The device answered as itself, so whichever router leads to it now
        # is its network's. One that did not answer says nothing of it.
        values = {**valid_env(), "TC_LAN_ROUTER_MAC": "aa:00:00:00:00:01"}
        for matches, seen, router in ((True, "bb:00:00:00:00:09", "bb:00:00:00:00:09"), (True, None, "aa:00:00:00:00:01"),
                                      (None, "bb:00:00:00:00:09", "aa:00:00:00:00:01")):
            with self.subTest(matches=matches, seen=seen), \
                    mock.patch("timecapsulesmb.services.runtime.router_mac_toward", return_value=seen):
                config, followed, _reading, _confirm = self.follow(
                    values, DEVICE_AIRPORT_MAC, host=values["TC_HOST"], reading=acp_reading(matches))
                self.assertEqual(followed.get("TC_LAN_ROUTER_MAC"), router)
                self.assertEqual(config.get("TC_LAN_ROUTER_MAC"), "aa:00:00:00:00:01")

    def test_a_moved_device_changes_only_this_commands_copy(self) -> None:
        config, followed, device_reading, _confirm = self.follow(valid_env(), DEVICE_AIRPORT_MAC, host="root@10.0.0.9")
        self.assertEqual(followed.get("TC_HOST"), "root@10.0.0.9")
        self.assertNotEqual(config.get("TC_HOST"), "root@10.0.0.9")
        self.assertEqual(followed.path, config.path)
        self.assertEqual(device_reading, ("root@10.0.0.9", acp_reading(True)))


class SavedHostnameTests(unittest.TestCase):
    def test_a_profile_saved_by_hostname_is_not_looked_for_elsewhere(self) -> None:
        # A hostname resolves to wherever the device is now.
        recorder = RecordingCallbacks()
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(None)), \
                mock.patch("timecapsulesmb.discovery.bonjour.BonjourQuery.browse") as browse:
            host, reading = service_runtime.confirm_device_address(
                "root@Office-Capsule.local", "pw", DEVICE_AIRPORT_MAC, recorder.callbacks(),
            )

        self.assertEqual(host, "root@Office-Capsule.local")
        self.assertEqual(reading, replace(acp_reading(None), saved_mac=DEVICE_AIRPORT_MAC))
        browse.assert_not_called()
        self.assertTrue(recorder.measurement("host_follow")["saved_hostname"])


class SavedAirportMacTests(unittest.TestCase):
    def test_the_saved_mac_is_the_configs(self) -> None:
        saved = app_config({**valid_env(), "TC_AIRPORT_MAC": "02-00-00-00-00-0B"})
        self.assertEqual(saved_airport_mac(saved), "02:00:00:00:00:0b")
        self.assertIsNone(saved_airport_mac(app_config({**valid_env(), "TC_AIRPORT_MAC": ""})))
        self.assertIsNone(saved_airport_mac(app_config(valid_env())))
        with self.assertRaises(ValueError):
            saved_airport_mac(app_config({**valid_env(), "TC_AIRPORT_MAC": "not-a-mac"}))

    def test_the_app_owns_its_profiles_mac(self) -> None:
        # The app's registry, not the .env configure wrote, says which device a profile is.
        saved = app_config({**valid_env(), "TC_AIRPORT_MAC": "02:00:00:00:00:0b"})
        overlaid = overlay_request_airport_mac(saved, {"airport_mac": "02-00-00-00-00-0A"})
        self.assertEqual(saved_airport_mac(overlaid), "02:00:00:00:00:0a")
        self.assertIsNone(saved_airport_mac(overlay_request_airport_mac(saved, {})))
        self.assertEqual(overlaid.path, saved.path)
        with self.assertRaises(ValueError):
            overlay_request_airport_mac(saved, {"airport_mac": "not-a-mac"})


class ReadyWithoutRestartTests(unittest.TestCase):
    """The preflight of work that does not restart the device (uninstall and
    Disk Repair without a restart): no ACP step looks first, so port 22, a
    running disk checker and a process stuck on the disk are all its own."""

    CONNECTION = SshConnection("root@10.0.0.2", "pw", "")
    listing = staticmethod(RequireAcpdReadyDiskCheckTests.listing)
    STUCK_REPAIR_ROW = RequireAcpdReadyDiskCheckTests.STUCK_REPAIR_ROW
    STUCK_SMBD_ROW = "  700 1 700 D 130 biowait 0:10.00 smbd"
    REPAIR_ROW = RequireAcpdReadyDiskCheckTests.REPAIR_ROW

    def run_preflight(self, *listings: str, disk_check: bool = True, port_error: Exception | None = None):
        self.debug: dict[str, object] = {}
        callbacks = OperationCallbacks(add_debug_fields=self.debug.update)
        with mock.patch.object(service_runtime, "require_ssh_port", side_effect=port_error) as port, \
                mock.patch("timecapsulesmb.device.acpd.read_processes", side_effect=list(listings)) as processes, \
                mock.patch("timecapsulesmb.device.acpd.pause"):
            try:
                service_runtime.require_ready_without_restart(self.CONNECTION, callbacks, disk_check=disk_check)
                error = None
            except service_runtime.DeviceAccessError as exc:
                error = exc
        return error, port, processes

    def test_a_checker_stuck_on_the_disk_is_reported_as_the_disk(self) -> None:
        # The disk check leaves a stuck checker to its caller; this is it.
        error, _port, processes = self.run_preflight(self.listing(self.STUCK_REPAIR_ROW))
        self.assertEqual(error.code, ErrorCode.DISK_CHECK_NOT_RESPONDING)
        self.assertIn("Nothing was changed.", str(error))
        self.assertEqual(self.debug["disk_io_stalls"], ["fsck_hfs (pid 4211) waiting on biowait for 127+ s"])
        # One listing: the stall look reuses the disk check's.
        processes.assert_called_once()

    def test_another_process_stuck_on_the_disk_refuses_too(self) -> None:
        for disk_check in (True, False):
            with self.subTest(disk_check=disk_check):
                error, _port, _processes = self.run_preflight(self.listing(self.STUCK_SMBD_ROW), disk_check=disk_check)
                self.assertEqual(error.code, ErrorCode.DISK_NOT_RESPONDING)

    def test_a_process_waiting_for_kernel_memory_refuses_uninstall_and_disk_repair(self) -> None:
        # Uninstall (disk_check) and Disk Repair both stop Samba first: a
        # diskd there holds up the disk, an smbd the stop.
        rows = {
            "diskd": ("  377 1 39 D 127 vmmapva 0:00.40 diskd", "diskd (pid 377) waiting on vmmapva for 127+ s"),
            "smbd": ("  700 1 700 D 127 vmmapva 0:10.00 smbd", "smbd (pid 700) waiting on vmmapva for 127+ s"),
        }
        for name, (row, stuck) in rows.items():
            for disk_check in (True, False):
                with self.subTest(name, disk_check=disk_check):
                    error, _port, processes = self.run_preflight(self.listing(row), disk_check=disk_check)
                    self.assertEqual(error.code, ErrorCode.KERNEL_MEMORY_LOW)
                    self.assertTrue(str(error).startswith("The device has run short of memory"))
                    self.assertIn("Nothing was changed.", str(error))
                    self.assertEqual(error.detail, f"Waiting for kernel memory: {stuck}.")
                    processes.assert_called_once()

    def test_a_running_checker_is_waited_for_unless_the_work_checks_for_its_own(self) -> None:
        running = self.listing(self.REPAIR_ROW)
        error, _port, _processes = self.run_preflight(*([running] * 10))
        self.assertIsInstance(error, service_runtime.DiskCheckRunningError)
        # Disk Repair finds a running repair itself: no wait here.
        error, _port, processes = self.run_preflight(running, disk_check=False)
        self.assertIsNone(error)
        processes.assert_called_once()

    def test_a_quiet_device_passes_and_port_22_comes_first(self) -> None:
        error, port, _processes = self.run_preflight(self.listing("  1 0 1 S 0 - 0:01.00 init"))
        self.assertIsNone(error)
        port.assert_called_once()
        refused = service_runtime.DeviceAccessError("SSH is turned off.", code=ErrorCode.SSH_DISABLED)
        error, _port, processes = self.run_preflight(port_error=refused)
        self.assertIs(error, refused)
        processes.assert_not_called()
