from __future__ import annotations

import ipaddress
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Mapping
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from timecapsulesmb.device.acp import AcpNoAnswer
from timecapsulesmb.device.compat import compatibility_from_probe_result
from timecapsulesmb.device.probe import AirportAcpReading, ProbeResult, ProbedDeviceState, SshAccessStatus
from timecapsulesmb.discovery.bonjour import BonjourResolvedService
from timecapsulesmb.integrations.acp import ACP_PORT, DBUG_SSH_VALUE, ACPAuthError, ACPConnectError, ACPConnectionError
from timecapsulesmb.services import acp_ssh
from timecapsulesmb.services import home_wait
from timecapsulesmb.transport import deadline
from timecapsulesmb.services import configure as configure_service
from timecapsulesmb.checks.connection import SshAnswer
from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
from timecapsulesmb.transport.local import Router
from timecapsulesmb.services.acp_ssh import (
    SshTurnedOn,
    ACPUnreachableError,
    AirportIdentityMismatchError,
    enable_ssh_with_port_preflight,
)
from timecapsulesmb.services.reboot import SSH_ENABLE_NO_RETURN_MESSAGE, SSH_ENABLE_TIMEOUT_MESSAGE, RebootFlowError
from timecapsulesmb.services.configure import (
    AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE,
    SSH_ONLY_PASSWORD_DEBUG,
    AirportAlreadySavedError,
    ConfigureFlowError,
    ConfigureFlowHooks,
    ConfigureFlowRequest,
    build_configure_env_values,
    SSH_PROBE_AFTER_RESTART_SECONDS,
    enable_ssh_and_reprobe,
    run_configure_flow,
)
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.runtime import SSH_PASSWORD_NOT_APPLIED_MESSAGE, SSH_PASSWORD_REJECTED_MESSAGE
from timecapsulesmb.transport.ssh import SshConnection
from timecapsulesmb.services.locate import LocateResult
from tests.reboot_support import DEVICE_AIRPORT_MAC, acp_password_answer, acp_reading, ssh_off_connect


# Stand-ins for the ACP network diagnostics, which read this computer's
# interfaces; tests/test_acp_diagnostics.py covers what they contain.
PROBE_CONTEXT = {"acp_target_addresses": [{"role": "target", "link": "on_link"}], "local_networks": []}
# What the connection check adds when SSH is off: port 22 refused, ACP opened.
SSH_IS_OFF = {"connection": "ssh_off, refused/open, place unknown"}
PROBE_SUCCEEDED = {"acp_port_probe_succeeded": True, "acp_port_probe_error_kinds": []}
RECORD_WITH_MAC = BonjourResolvedService(
    name="Office Capsule",
    hostname="Office-Capsule.local",
    service_type="_airport._tcp.local.",
    port=5009,
    ipv4=["192.168.1.218"],
    properties={"syAP": "119", "waMA": DEVICE_AIRPORT_MAC.upper().replace(":", "-")},
    fullname="Office Capsule._airport._tcp.local.",
)
SELECTED_RECORD = BonjourResolvedService(
    name="Time Capsule b67fdb",
    hostname="Time-Capsule-b67fdb.local",
    service_type="_airport._tcp.local.",
    port=5009,
    ipv4=["10.0.1.1"],
    properties={"raNm": "Apple Network b67fdb", "raNA": "1"},
    fullname="Time Capsule b67fdb._airport._tcp.local.",
)


def record_advertising_syap(syap: str | None) -> BonjourResolvedService:
    return BonjourResolvedService(
        "Office", "office.local", "_airport._tcp.local.", properties={} if syap is None else {"syAP": syap},
    )


class ConfigureServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        context = mock.patch(
            "timecapsulesmb.services.acp_diagnostics.probe_context_fields",
            side_effect=lambda *_args, **_kwargs: dict(PROBE_CONTEXT),
        )
        self.probe_context = context.start()
        self.addCleanup(context.stop)

    def test_build_configure_env_values_handles_advanced_metadata_settings(self) -> None:
        preserved = build_configure_env_values(
            {
                "TC_SMB_BROWSE_COMPATIBILITY": "true",
                "TC_MDNS_ADVERTISE_AFP": "true",
                "TC_REQUIRE_SMB_ENCRYPTION": "true",
                "TC_FRUIT_METADATA_NETATALK": "true",
                "TC_VFS_AIO_FORK_DISABLED": "false",
            },
            host="root@10.0.0.2",
            password="pw",
            ssh_opts="-o foo",
            configure_id="config-id",
        )
        enabled = build_configure_env_values(
            {},
            host="root@10.0.0.2",
            password="pw",
            ssh_opts="-o foo",
            configure_id="config-id",
            smb_browse_compatibility=True,
            mdns_advertise_afp=True,
            require_smb_encryption=True,
            fruit_metadata_netatalk=True,
            vfs_aio_fork_enabled=True,
        )

        self.assertEqual(preserved["TC_SMB_BROWSE_COMPATIBILITY"], "true")
        self.assertEqual(preserved["TC_MDNS_ADVERTISE_AFP"], "true")
        self.assertEqual(preserved["TC_REQUIRE_SMB_ENCRYPTION"], "true")
        self.assertEqual(preserved["TC_FRUIT_METADATA_NETATALK"], "true")
        self.assertEqual(preserved["TC_VFS_AIO_FORK_DISABLED"], "false")
        self.assertEqual(enabled["TC_SMB_BROWSE_COMPATIBILITY"], "true")
        self.assertEqual(enabled["TC_MDNS_ADVERTISE_AFP"], "true")
        self.assertEqual(enabled["TC_REQUIRE_SMB_ENCRYPTION"], "true")
        self.assertEqual(enabled["TC_FRUIT_METADATA_NETATALK"], "true")
        self.assertEqual(enabled["TC_VFS_AIO_FORK_DISABLED"], "false")

    def test_build_configure_env_values_rejects_smb_encryption_with_any_protocol(self) -> None:
        with self.assertRaisesRegex(ValueError, "SMB encryption requires SMB3-only"):
            build_configure_env_values(
                {},
                host="root@10.0.0.2",
                password="pw",
                ssh_opts="-o foo",
                configure_id="config-id",
                any_protocol=True,
                require_smb_encryption=True,
            )

    def test_build_configure_env_values_preserves_and_enables_disabled_smb_encryption(self) -> None:
        preserved = build_configure_env_values(
            {"TC_DISABLE_SMB_ENCRYPTION": "true"},
            host="root@10.0.0.2",
            password="pw",
            ssh_opts="-o foo",
            configure_id="config-id",
        )
        enabled = build_configure_env_values(
            {},
            host="root@10.0.0.2",
            password="pw",
            ssh_opts="-o foo",
            configure_id="config-id",
            disable_smb_encryption=True,
        )

        self.assertEqual(preserved["TC_DISABLE_SMB_ENCRYPTION"], "true")
        self.assertEqual(enabled["TC_DISABLE_SMB_ENCRYPTION"], "true")

    def test_build_configure_env_values_preserves_enables_and_clears_required_smb_signing(self) -> None:
        common = dict(host="root@10.0.0.2", password="pw", ssh_opts="-o foo", configure_id="config-id")
        preserved = build_configure_env_values({"TC_REQUIRE_SMB_SIGNING": "true"}, **common)
        enabled = build_configure_env_values({}, require_smb_signing=True, **common)
        cleared = build_configure_env_values({"TC_REQUIRE_SMB_SIGNING": "true"}, require_smb_signing=False, **common)
        default = build_configure_env_values({}, **common)

        self.assertEqual(preserved["TC_REQUIRE_SMB_SIGNING"], "true")
        self.assertEqual(enabled["TC_REQUIRE_SMB_SIGNING"], "true")
        self.assertEqual(cleared["TC_REQUIRE_SMB_SIGNING"], "false")
        self.assertEqual(default["TC_REQUIRE_SMB_SIGNING"], "false")

    def test_build_configure_env_values_requires_signing_with_encryption_off(self) -> None:
        values = build_configure_env_values(
            {},
            host="root@10.0.0.2",
            password="pw",
            ssh_opts="-o foo",
            configure_id="config-id",
            require_smb_signing=True,
            disable_smb_encryption=True,
        )

        self.assertEqual(values["TC_REQUIRE_SMB_SIGNING"], "true")
        self.assertEqual(values["TC_REQUIRE_SMB_ENCRYPTION"], "false")
        self.assertEqual(values["TC_DISABLE_SMB_ENCRYPTION"], "true")

    def test_build_configure_env_values_rejects_required_and_disabled_smb_encryption(self) -> None:
        with self.assertRaisesRegex(ValueError, "cannot be used with Turn Off SMB Encryption"):
            build_configure_env_values(
                {},
                host="root@10.0.0.2",
                password="pw",
                ssh_opts="-o foo",
                configure_id="config-id",
                require_smb_encryption=True,
                disable_smb_encryption=True,
            )

    def make_connection(self) -> SshConnection:
        return SshConnection("root@10.0.0.2", "pw", "-o foo")

    def make_probe_state(self) -> ProbedDeviceState:
        probe_result = ProbeResult(
            ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
            error=None,
            os_name="NetBSD",
            os_release="6.0",
            arch="evbarm",
            elf_endianness="little",
            airport_model="TimeCapsule8,119",
            airport_syap="119",
        )
        return ProbedDeviceState(
            probe_result=probe_result,
            compatibility=compatibility_from_probe_result(probe_result),
        )

    def make_auth_failed_probe_state(self) -> ProbedDeviceState:
        return ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.AUTH_REJECTED,
                error="SSH authentication failed.",
                os_name="",
                os_release="",
                arch="",
                elf_endianness="unknown",
            ),
            compatibility=None,
        )

    def make_ssh_algorithm_failed_probe_state(self) -> ProbedDeviceState:
        return ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.ALGORITHM_NEGOTIATION_FAILED,
                error=(
                    "Unable to negotiate with 192.168.200.214 port 22: no matching MAC found. "
                    "Their offer: hmac-md5,hmac-sha1,hmac-md5-96"
                ),
                os_name="",
                os_release="",
                arch="",
                elf_endianness="unknown",
            ),
            compatibility=None,
        )

    def make_unsupported_probe_state(self) -> ProbedDeviceState:
        probe_result = ProbeResult(
            ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
            error=None,
            os_name="NetBSD",
            os_release="5.0",
            arch="evbarm",
            elf_endianness="little",
        )
        return ProbedDeviceState(
            probe_result=probe_result,
            compatibility=compatibility_from_probe_result(probe_result),
        )

    def make_airport_express_probe_state(self) -> ProbedDeviceState:
        # What an AirPort Express answers over SSH (v3.1.2 telemetry: NetBSD 4.0_STABLE (ar7240)).
        probe_result = ProbeResult(
            ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
            error=None,
            os_name="NetBSD",
            os_release="4.0_STABLE",
            arch="ar7240",
            elf_endianness="big",
        )
        return ProbedDeviceState(
            probe_result=probe_result,
            compatibility=compatibility_from_probe_result(probe_result),
        )

    def make_ssh_closed_probe_state(self) -> ProbedDeviceState:
        return ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.CLOSED,
                error="SSH is not reachable yet.",
                os_name="",
                os_release="",
                arch="",
                elf_endianness="unknown",
            ),
            compatibility=None,
        )

    def configure_request(self, env_path: Path, probe: mock.Mock, **overrides: object) -> ConfigureFlowRequest:
        fields: dict[str, object] = {
            "existing": {},
            "env_path": env_path,
            "host": "root@10.0.0.2",
            "password": "pw",
            "ssh_opts": "-o foo",
            "configure_id": "config-id",
            "persist_password": True,
            "probe": probe,
        }
        fields.update(overrides)
        return ConfigureFlowRequest(**fields)  # type: ignore[arg-type]

    def callbacks(self) -> tuple[OperationCallbacks, list[str], list[str], list[dict[str, object]], list[dict[str, object]]]:
        stages: list[str] = []
        logs: list[str] = []
        debug_fields: list[dict[str, object]] = []
        update_fields: list[dict[str, object]] = []
        return (
            OperationCallbacks(
                set_stage=stages.append,
                log=logs.append,
                add_debug_fields=lambda **fields: debug_fields.append(fields),
                update_fields=lambda **fields: update_fields.append(fields),
            ),
            stages,
            logs,
            debug_fields,
            update_fields,
        )

    def test_a_mac_that_moved_during_the_question_changes_nothing(self) -> None:
        # The user reads the question for as long as they like; what answers
        # at the address by then may be another AirPort.
        home, elsewhere = (
            NetworkPlace((LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),), (Router("en0", "10.0.0.1", mac),))
            for mac in ("aa:00:00:00:00:01", "bb:00:00:00:00:09"))
        for saved in ("aa:00:00:00:00:01", None):
            with self.subTest(saved=saved):
                now = [home]
                asked = mock.Mock(side_effect=lambda *_args: now.__setitem__(0, elsewhere))
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                        mock.patch("timecapsulesmb.checks.home.read_network_place", side_effect=lambda: now[0]), \
                        mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug, \
                        self.assertRaises(ACPUnreachableError) as raised:
                    enable_ssh_with_port_preflight(
                        "10.0.0.2", "pw", callbacks=self.callbacks()[0], home=HomeNetwork(saved), before_enable=asked)
                asked.assert_called_once()
                set_dbug.assert_not_called()
                self.assertEqual(raised.exception.code, "device_off_network")

    def test_the_login_after_the_restart_survives_a_lost_connection(self) -> None:
        connection, ready = self.make_connection(), self.make_probe_state()
        lost = replace(ready, probe_result=replace(ready.probe_result, ssh_status=SshAccessStatus.CLOSED, error="SSH is not reachable yet."))
        rejected = replace(ready, probe_result=replace(ready.probe_result, ssh_status=SshAccessStatus.AUTH_REJECTED))
        refused = replace(ready, probe_result=replace(ready.probe_result, ssh_status=SshAccessStatus.CANNOT_START_PROGRAMS))
        for name, answers, result, tries in (
            ("it passed", [lost, lost, ready], ready, 3),
            ("a busy start", [refused, ready], ready, 2),
            # What the device says is no lost connection.
            ("a rejected login", [rejected], rejected, 1),
        ):
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight", return_value=SshTurnedOn("10.0.0.2")), \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None), \
                    mock.patch("timecapsulesmb.services.configure.probe_connection_state") as probe:
                seen = iter(answers)
                probe.side_effect = lambda _connection, *, ssh_works=False, seen=seen: lost if ssh_works else next(seen, lost)
                _connection, state, _enabled = enable_ssh_and_reprobe(connection, callbacks=self.callbacks()[0])
                self.assertIs(state, result)
                self.assertEqual(sum(not call.kwargs for call in probe.call_args_list), tries)

    def test_a_device_that_never_answers_after_the_restart_is_said_to_have_ssh_on(self) -> None:
        # SSH was seen open: nothing may ask for another restart, or say that
        # SSH is off.
        ready = self.make_probe_state()
        lost = replace(ready, probe_result=replace(ready.probe_result, ssh_status=SshAccessStatus.CLOSED, error="SSH is not reachable yet."))
        at_home, elsewhere = (
            NetworkPlace((LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),), (Router("en0", "10.0.0.1", mac),))
            for mac in ("aa:00:00:00:00:01", "bb:00:00:00:00:09"))

        def never_ends(_connection, *, ssh_works=False):
            home_wait.time.sleep(deadline.cap(1000.0))
            raise deadline.Expired

        for name, probe, then, code, said, why in (
            ("each login is lost", lambda _connection, *, ssh_works=False: lost, at_home,
             "ssh_enabled_not_checked", "SSH is on and the device restarted", "SSH is not reachable yet."),
            ("no login ends", never_ends, at_home, "ssh_enabled_not_checked", "SSH is on and the device restarted", "Timed out."),
            # This Mac's own doing, which has guidance of its own.
            ("this Mac left and stays away", lambda _connection, *, ssh_works=False: lost, elsewhere,
             "restart_not_checked", "network", "This computer's network changed, or it slept, during the check."),
        ):
            connection, tries = self.make_connection(), []
            connection.home = HomeNetwork("aa:00:00:00:00:01")

            def asked(*args, probe=probe, tries=tries, **kwargs):
                tries.append(kwargs)
                return probe(*args, **kwargs)

            callbacks, _stages, _logs, debug_fields, _update = self.callbacks()
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place",
                               side_effect=lambda tries=tries, then=then: then if tries else at_home), \
                    mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight", return_value=SshTurnedOn("10.0.0.2")), \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None), \
                    mock.patch("timecapsulesmb.services.configure.probe_connection_state", side_effect=asked):
                with self.assertRaises(ConfigureFlowError) as raised:
                    enable_ssh_and_reprobe(connection, callbacks=callbacks)
                self.assertEqual(raised.exception.code, code)
                self.assertIn(said, raised.exception.message)
                lines = str(raised.exception).splitlines()
                self.assertEqual(len(lines), len(set(lines)), lines)
                self.assertIn({"configure_failure_reason": "ssh_not_checked_after_restart", "configure_probe_error": why}, debug_fields)
                if name == "each login is lost":
                    self.assertEqual(sum(not kwargs for kwargs in tries), SSH_PROBE_AFTER_RESTART_SECONDS / 5)

    def test_a_login_from_before_this_mac_moved_or_slept_does_not_count(self) -> None:
        # What logged in may be another device, or be gone since.
        at_home, elsewhere = (
            NetworkPlace((LocalInterfaceNetwork("en0", address, ipaddress.ip_network(network)),), (Router("en0", router, mac),))
            for address, network, router, mac in (("10.0.0.50", "10.0.0.0/24", "10.0.0.1", "aa:00:00:00:00:01"),
                                                  ("172.20.10.5", "172.20.10.0/28", "172.20.10.1", "bb:00:00:00:00:09")))
        stale, ready = self.make_probe_state(), self.make_probe_state()
        for name in ("moved", "slept"):
            connection = self.make_connection()
            connection.home = HomeNetwork("aa:00:00:00:00:01")
            began, asleep, tries = home_wait.time.monotonic(), [0], []

            def where(began=began, name=name, tries=tries) -> NetworkPlace:
                away = name == "moved" and tries and home_wait.time.monotonic() < began + 20
                return elsewhere if away else at_home

            def probe(_connection, *, ssh_works=False, name=name, tries=tries, asleep=asleep):
                tries.append(home_wait.time.monotonic())
                if len(tries) > 1:
                    return ready
                asleep[0] = 30 if name == "slept" else 0
                return stale

            with self.subTest(name), \
                    mock.patch("timecapsulesmb.checks.home.read_network_place", side_effect=where), \
                    mock.patch("timecapsulesmb.checks.home.sleep_offset", side_effect=lambda asleep=asleep: asleep[0]), \
                    mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight", return_value=SshTurnedOn("10.0.0.2")), \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None), \
                    mock.patch("timecapsulesmb.services.configure.probe_connection_state", side_effect=probe):
                _connection, state, _enabled = enable_ssh_and_reprobe(connection, callbacks=self.callbacks()[0])
                self.assertIs(state, ready)
                self.assertEqual(len(tries), 2)
                self.assertGreaterEqual(tries[1] - began, 20 if name == "moved" else 0)

    def test_a_slow_first_login_after_the_restart_counts(self) -> None:
        # It began within the minute, and has one of its own to log in.
        ready = self.make_probe_state()
        for taking in (20, 75, 110):
            def probe(_connection, *, ssh_works=False, taking=taking):
                left = deadline.cap(1000.0)
                home_wait.time.sleep(min(taking, left))
                if left < taking:
                    raise deadline.Expired
                return ready

            with self.subTest(taking=taking), \
                    mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight", return_value=SshTurnedOn("10.0.0.2")), \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None), \
                    mock.patch("timecapsulesmb.services.configure.probe_connection_state", side_effect=probe) as probed:
                _connection, state, _enabled = enable_ssh_and_reprobe(self.make_connection(), callbacks=self.callbacks()[0])
                self.assertIs(state, ready)
                probed.assert_called_once()

    def test_enable_ssh_names_the_devices_wifi_from_its_record_for_the_restart_wait(self) -> None:
        # Only the selected Bonjour record carries the device's Wi-Fi name
        # (raNm); network ACP does not return it.
        connection = self.make_connection()
        callbacks = self.callbacks()[0]
        with mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight", return_value=SshTurnedOn("10.0.0.2")), \
                mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as wait, \
                mock.patch("timecapsulesmb.services.configure.probe_connection_state", return_value=self.make_probe_state()):
            enable_ssh_and_reprobe(connection, callbacks=callbacks, record=SELECTED_RECORD)
        self.assertEqual(wait.call_args.kwargs["wifi_name"], "Apple Network b67fdb")

    def test_enable_ssh_and_reprobe_enables_waits_and_reprobes(self) -> None:
        connection = self.make_connection()
        probe_state = self.make_probe_state()
        callbacks, stages, logs, debug_fields, update_fields = self.callbacks()
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect) as tcp_connect_error:
            with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                with mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as wait:
                    with mock.patch("timecapsulesmb.services.configure.probe_connection_state", return_value=probe_state) as probe:
                        result = enable_ssh_and_reprobe(connection, callbacks=callbacks)

        self.assertEqual(result, (connection, probe_state, True))
        self.assertEqual([call.args[1] for call in tcp_connect_error.call_args_list], [ACP_PORT, 22, ACP_PORT])
        enable_ssh.assert_called_once_with("10.0.0.2", "pw", DBUG_SSH_VALUE, log=callbacks.log, timeout=25.0, on_sending=mock.ANY)
        # SSH turns on at the next boot: the shared reboot path restarts the
        # device and waits until SSH answers.
        wait.assert_called_once_with(
            "10.0.0.2",
            "pw",
            wait=True,
            callbacks=callbacks,
            up_timeout_message=SSH_ENABLE_NO_RETURN_MESSAGE,
            ssh_closed_message=SSH_ENABLE_TIMEOUT_MESSAGE,
            wifi_name=None,
            home=connection.home,
        )
        probe.assert_called_once_with(connection)
        self.assertEqual(stages, ["acp_port_probe", "acp_enable_ssh", "ssh_probe_after_acp"])
        self.assertEqual(
            debug_fields,
            [
                {"configure_acp_enable_attempted": True, "ssh_initially_reachable": False},
                {"acp_port_probe_attempted": True},
                {"acp_port_probe_succeeded": True, "acp_port_probe_attempts": 1},
                {"acp_ssh_enable_attempted": True},
                {"acp_ssh_enable_succeeded": True},
                {"configure_acp_enable_succeeded": True},
            ],
        )
        self.assertEqual(update_fields, [PROBE_SUCCEEDED, PROBE_CONTEXT, SSH_IS_OFF, {"ssh_final_reachable": True}])
        self.probe_context.assert_called_once_with("10.0.0.2", None)
        self.assertIn("SSH is not reachable. Checking AirPort ACP", logs[0])

    def test_enable_ssh_with_port_preflight_happy_path_runs_enable_without_retry(self) -> None:
        callbacks, stages, _logs, debug_fields, _update_fields = self.callbacks()
        tcp_connect_error = mock.Mock(side_effect=ssh_off_connect)
        sleep = mock.Mock()
        with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh, \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", tcp_connect_error):
            enable_ssh_with_port_preflight(
                "10.0.0.2", "pw", callbacks=callbacks, ssh_error="Connection refused", sleep_func=sleep)

        # The caller's refusal may be from before this computer moved, and
        # asking again costs nothing.
        self.assertEqual([call.args[1] for call in tcp_connect_error.call_args_list], [ACP_PORT, 22, ACP_PORT])
        sleep.assert_not_called()
        enable_ssh.assert_called_once_with("10.0.0.2", "pw", DBUG_SSH_VALUE, log=callbacks.log, timeout=25.0, on_sending=mock.ANY)
        self.assertEqual(stages, ["acp_port_probe", "acp_enable_ssh"])
        self.assertEqual(
            debug_fields,
            [
                {"acp_port_probe_attempted": True},
                {"acp_port_probe_succeeded": True, "acp_port_probe_attempts": 1},
                {"acp_ssh_enable_attempted": True},
                {"acp_ssh_enable_succeeded": True},
            ],
        )

    def test_enable_ssh_and_reprobe_port_preflight_retries_before_failing_when_acp_port_is_closed(self) -> None:
        callbacks, stages, _logs, debug_fields, update_fields = self.callbacks()
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="Connection refused") as tcp_connect_error:
            with mock.patch("timecapsulesmb.services.acp_ssh.time.sleep") as sleep:
                with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
                    with mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as wait:
                        with mock.patch("timecapsulesmb.services.configure.probe_connection_state") as probe:
                            with self.assertRaises(ACPConnectionError) as raised:
                                enable_ssh_and_reprobe(self.make_connection(), callbacks=callbacks)

        self.assertIn("neither SSH nor AirPort ACP does", str(raised.exception))
        self.assertEqual(tcp_connect_error.call_args_list, [
            mock.call("10.0.0.2", ACP_PORT, 2.0),
            mock.call("10.0.0.2", ACP_PORT, 2.0),
            mock.call("10.0.0.2", ACP_PORT, 2.0),
            # Nothing listens for ACP: what do both ports say, seen from one place?
            mock.call("10.0.0.2", 22, 2.0),
            mock.call("10.0.0.2", ACP_PORT, 2.0),
        ])
        self.assertEqual(sleep.call_args_list, [mock.call(2.0), mock.call(2.0)])
        enable_ssh.assert_not_called()
        wait.assert_not_called()
        probe.assert_not_called()
        self.assertEqual(stages, ["acp_port_probe"])
        self.assertEqual(
            debug_fields,
            [
                {"configure_acp_enable_attempted": True, "ssh_initially_reachable": False},
                {"acp_port_probe_attempted": True},
                {
                    "acp_port_probe_succeeded": False,
                    "acp_port_probe_attempts": 3,
                    "acp_port_probe_errors": [
                        {"attempt": 1, "error": "Connection refused", "kind": "refused"},
                        {"attempt": 2, "error": "Connection refused", "kind": "refused"},
                        {"attempt": 3, "error": "Connection refused", "kind": "refused"},
                    ],
                    "acp_port_probe_last_error": "Connection refused",
                },
                {"configure_acp_enable_succeeded": False},
            ],
        )
        self.assertEqual(update_fields, [
            {"acp_port_probe_succeeded": False, "acp_port_probe_error_kinds": ["refused", "refused", "refused"]},
            PROBE_CONTEXT,
            {"connection": "not_listening, refused/refused, place unknown", "acp_port_probe_ssh_port": "refused"},
        ])

    def test_enable_ssh_with_port_preflight_retries_transient_acp_failures_before_success(self) -> None:
        callbacks, stages, _logs, debug_fields, _update_fields = self.callbacks()
        # ACP's three tries, then the look at both ports.
        tcp_connect_error = mock.Mock(side_effect=["Connection refused", "timed out", None, "Connection refused", None])
        sleep = mock.Mock()
        with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh, \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", tcp_connect_error):
            enable_ssh_with_port_preflight("10.0.0.2", "pw", callbacks=callbacks, sleep_func=sleep)

        self.assertEqual(tcp_connect_error.call_args_list, [
            mock.call("10.0.0.2", ACP_PORT, 2.0),
            mock.call("10.0.0.2", ACP_PORT, 2.0),
            mock.call("10.0.0.2", ACP_PORT, 2.0),
            mock.call("10.0.0.2", 22, 2.0),
            mock.call("10.0.0.2", ACP_PORT, 2.0),
        ])
        self.assertEqual(sleep.call_args_list, [mock.call(2.0), mock.call(2.0)])
        enable_ssh.assert_called_once_with("10.0.0.2", "pw", DBUG_SSH_VALUE, log=callbacks.log, timeout=25.0, on_sending=mock.ANY)
        self.assertEqual(stages, ["acp_port_probe", "acp_enable_ssh"])
        self.assertEqual(
            debug_fields,
            [
                {"acp_port_probe_attempted": True},
                {
                    "acp_port_probe_succeeded": True,
                    "acp_port_probe_attempts": 3,
                    "acp_port_probe_errors": [
                        {"attempt": 1, "error": "Connection refused", "kind": "refused"},
                        {"attempt": 2, "error": "timed out", "kind": "timeout"},
                    ],
                    "acp_port_probe_last_error": "timed out",
                },
                {"acp_ssh_enable_attempted": True},
                {"acp_ssh_enable_succeeded": True},
            ],
        )

    def probe_run(
        self,
        errors: list[str],
        *,
        ssh_error: str | None = "timed out",
        later: str | None = "same",
        lan: str = "10.0.0.0/24",
        router: str | None = None,
        record: BonjourResolvedService | None = None,
        asked: SshAnswer = SshAnswer.NONE,
        known_ssh_error: str | None = None,
    ) -> SimpleNamespace:
        """One port probe of 10.0.0.2 with ACP not answering: each attempt's
        connect error, `later` the second look's (the last attempt's by
        default), `ssh_error` port 22's, this computer on `lan` behind
        `router` (a device in router mode when it is 10.0.0.2), `asked` what
        ssh gets, and `known_ssh_error` the caller's own look at port 22.
        A lookup by the record's MAC finds nothing elsewhere."""
        networks = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network(lan)),)
        place = NetworkPlace(networks, (Router("en0", router, None),) if router else ())
        callbacks, _stages, _logs, _debug_fields, update_fields = self.callbacks()
        acp_errors = [*errors, errors[-1] if later == "same" else later]
        ports: list[int] = []

        def connect(host: str, port: int, _timeout: float) -> str | None:
            self.assertEqual(host, "10.0.0.2")
            ports.append(port)
            return ssh_error if port == 22 else acp_errors.pop(0) if len(acp_errors) > 1 else acp_errors[0]

        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=connect), \
                mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place), \
                mock.patch("timecapsulesmb.checks.connection.on_a_mac", return_value=True), \
                mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(asked, "ssh said so")), \
                mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                mock.patch("timecapsulesmb.services.acp_ssh.locate_airport", return_value=LocateResult("not_found")) as follow, \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh:
            try:
                error, outcome = None, enable_ssh_with_port_preflight(
                    "10.0.0.2", "pw", callbacks=callbacks, record=record, ssh_error=known_ssh_error, sleep_func=mock.Mock(),
                )
            except ACPUnreachableError as exc:
                error, outcome = exc, None
        return SimpleNamespace(error=error, outcome=outcome, ports=ports, updates=update_fields, follow=follow, enable=enable_ssh)

    @staticmethod
    def record_at(address: str) -> BonjourResolvedService:
        return replace(RECORD_WITH_MAC, ipv4=[address])

    def test_a_port_that_does_not_open_says_why(self) -> None:
        turned_down = "[Errno 65] No route to host, without looking for the device"
        refused = "[Errno 61] Connection refused"
        for name, situation, code, message, detail in (
            # A program macOS refuses, whatever it was started from.
            ("this Mac turned it down", {"errors": [turned_down] * 3, "ssh_error": turned_down}, "acp_no_route",
             "did not let tcapsule connect to 10.0.0.2.", 'It got "No route to host" without looking'),
            ("another network", {"errors": ["timed out"] * 3, "lan": "192.168.20.0/24"}, "device_off_network",
             "The device's address is not on this", "10.0.0.2 is not on this"),
            ("ACPd stuck, SSH off", {"errors": ["timed out"] * 3, "ssh_error": refused}, "acpd_broken",
             "The device answers on the network, but its AirPort service does not.",
             "AirPort ACP port 5009 does not answer at 10.0.0.2 (timed out), while SSH port 22 refused a connection."),
            ("ACPd stuck, seen at one of a name's addresses", {
                "errors": ["timed out; [Errno 65] No route to host"] * 3, "ssh_error": f"timed out; {refused}"}, "acpd_broken",
             "its AirPort service does not.", "(timed out; [Errno 65] No route to host), while SSH port 22 refused"),
            # The device is this computer's router, so no saved one is needed.
            ("silent at home", {"errors": ["timed out"] * 3, "router": "10.0.0.2"}, "device_silent",
             "The device is not answering on this network.", "same network as when it last reached the device"),
            # Nothing names a cause: the operation's stage picks the code.
            ("silent", {"errors": ["timed out"] * 3}, None, "", ""),
            ("down", {"errors": ["[Errno 64] Host is down"] * 3, "ssh_error": "[Errno 64] Host is down"}, None, "", ""),
            ("down, then looked for in vain", {
                "errors": ["timed out", "[Errno 65] No route to host", "[Errno 64] Host is down"]}, None, "", ""),
            ("an odd error is no silence, even at home", {
                "errors": ["[Errno 24] Too many open files", "timed out", "timed out"], "later": "timed out",
                "router": "10.0.0.2"}, None, "", ""),
            ("nothing listens", {"errors": [refused] * 3, "ssh_error": refused}, None,
             "Something answers at the device's address, but neither SSH nor AirPort ACP does.", ""),
        ):
            with self.subTest(name):
                run = self.probe_run(**situation)
                run.enable.assert_not_called()
                self.assertEqual(run.error.code, code)
                self.assertTrue(run.error.message.startswith("Could not connect to ACP."))
                self.assertIn(message, run.error.message)
                self.assertIn(detail, run.error.detail)
                self.assertEqual(run.error.detail.count("5009"), 1)
                self.assertIn({"connection": run.error.found.trace}.items() <= run.updates[-1].items(), (True,))
                if not message:
                    self.assertEqual(str(run.error), "Could not connect to ACP.\nNo answer from 10.0.0.2:5009.")

    def test_one_lost_packet_does_not_end_in_an_unplug(self) -> None:
        # ACP timed out three times and opens on the second look.
        run = self.probe_run(["timed out"] * 3, ssh_error="[Errno 61] Connection refused", later=None)
        self.assertEqual(run.outcome, SshTurnedOn("10.0.0.2"))
        run.enable.assert_called_once()

    def test_ssh_that_is_on_after_all_restarts_nothing(self) -> None:
        # Port 22 is hidden from this program only: a slow link, or a rule in
        # a firewall. ssh gets in, so a restart would be for nothing.
        for known in ("timed out", "[Errno 1] Operation not permitted", "[Errno 65] No route to host, without looking for the device"):
            with self.subTest(known=known):
                run = self.probe_run([], later=None, known_ssh_error=known, asked=SshAnswer.REACHED)
                self.assertEqual(run.outcome, SshTurnedOn("10.0.0.2", already_on=True))
                run.enable.assert_not_called()
        # What ssh is refused is off; what answers nobody is asked about, as before.
        for asked in (SshAnswer.REFUSED, SshAnswer.NONE):
            with self.subTest(asked=asked):
                run = self.probe_run([], later=None, known_ssh_error="timed out", asked=asked)
                self.assertEqual(run.outcome, SshTurnedOn("10.0.0.2"))
                run.enable.assert_called_once()

    def test_ssh_that_opens_while_acp_is_slow_to_restarts_nothing(self) -> None:
        # A device still starting: port 22 refused at first, and ACP needed
        # three tries. The refusal is seconds old by then.
        run = self.probe_run(["Connection refused", "timed out"], later=None, known_ssh_error="Connection refused", ssh_error=None)
        self.assertEqual(run.outcome, SshTurnedOn("10.0.0.2", already_on=True))
        self.assertEqual(run.ports, [ACP_PORT] * 3 + [22, ACP_PORT])
        run.enable.assert_not_called()

    def test_ssh_that_answers_nobody_may_be_on_already_and_the_caller_hears_so(self) -> None:
        for ssh_error, unanswered in (("timed out", True), ("Connection refused", False)):
            with self.subTest(ssh_error=ssh_error), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                               side_effect=lambda _host, port, _timeout, ssh_error=ssh_error: ssh_error if port == 22 else None), \
                    mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug"):
                asked = mock.Mock()
                enable_ssh_with_port_preflight(
                    "10.0.0.2", "pw", callbacks=self.callbacks()[0], ssh_error=ssh_error, before_enable=asked)
                asked.assert_called_once_with("10.0.0.2", unanswered)

    def test_a_name_without_an_address_is_not_tried_again(self) -> None:
        # Each lookup of a missing .local name takes 5 s.
        missing = "[Errno 8] nodename nor servname provided, or not known"
        for known, ports in ((missing, []), (None, [ACP_PORT])):
            with self.subTest(known=known):
                run = self.probe_run([missing], known_ssh_error=known)
                self.assertIn("could not find an address for 10.0.0.2", run.error.message)
                self.assertEqual(run.ports, ports)

    def test_the_device_is_not_looked_for_elsewhere_when_this_computer_is_the_cause(self) -> None:
        record = self.record_at("10.0.0.2")
        turned_down = "[Errno 65] No route to host, without looking for the device"
        self.probe_run([turned_down] * 3, ssh_error=turned_down, record=record).follow.assert_not_called()
        self.probe_run(["timed out"] * 3, record=record).follow.assert_called_once()

    def test_a_link_local_address_on_a_missing_interface_is_said_and_followed(self) -> None:
        # An unplugged USB Ethernet adapter takes its fe80:: address along.
        saved, current = "fe80::26a0:74ff:fe74:7908%en9", "192.168.178.112"
        for located in (None, current):
            with self.subTest(located=located), \
                    mock.patch("timecapsulesmb.checks.connection.link_local_interface_gone",
                               side_effect=lambda host: "en9" if host == saved else None), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=lambda host, port, timeout: (
                        "[Errno 65] No route to host" if host == saved else ssh_off_connect(host, port, timeout))), \
                    mock.patch("timecapsulesmb.services.acp_ssh._record_port_probe_context"), \
                    mock.patch("timecapsulesmb.services.acp_ssh.locate_airport",
                               return_value=LocateResult("found", host=located) if located else LocateResult("not_found")), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable:
                try:
                    outcome: object = enable_ssh_with_port_preflight(
                        saved, "pw", callbacks=self.callbacks()[0], record=RECORD_WITH_MAC, sleep_func=mock.Mock())
                except ACPUnreachableError as exc:
                    outcome = exc
                self.assertEqual(enable.called, bool(located))
                if located:
                    self.assertEqual(outcome, SshTurnedOn(current))
                else:
                    self.assertEqual(outcome.code, "link_local_interface_gone")
                    self.assertIn("(en9)", outcome.message)

    def enable_with_a_lost_second_connect(self, port_error: str, later: str | None, *, ssh: str | None = "Connection refused"):
        """ACP's port opens for the look, and the connection that would turn SSH
        on fails with `port_error`; `later` is what ACP's port gives after
        that, and `ssh` port 22's. Returns the error, or what enabling said."""
        # ACP's own look and the diagnosis' find it open.
        looks, ssh_looks = iter([None, None]), iter(["Connection refused"])
        lost = ACPConnectError(f"Could not connect to ACP on 10.0.0.2:5009: {port_error}", error=port_error)
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                        side_effect=lambda _host, port, _timeout: next(ssh_looks, ssh) if port == 22 else next(looks, later)), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug", side_effect=lost) as set_dbug:
            try:
                outcome: object = enable_ssh_with_port_preflight(
                    "10.0.0.2", "pw", callbacks=self.callbacks()[0], ssh_error="Connection refused")
            except ACPConnectionError as exc:
                outcome = exc
        # Never sent again: SSH may have opened meanwhile, and a second failure
        # would be this Mac's or the device's all over again.
        set_dbug.assert_called_once()
        return outcome

    def test_a_connection_lost_before_the_write_says_who_lost_it(self) -> None:
        turned_down = "[Errno 65] No route to host, without looking for the device"
        for name, error, later, ssh, code, says in (
            ("this Mac refused it", turned_down, turned_down, "Connection refused", "local_network_filtered", "dropped the connection"),
            ("ACPd is stuck, seen twice", "timed out", "timed out", "Connection refused", "acpd_broken", "its AirPort service does not"),
            ("it passed", "timed out", None, "Connection refused", "acp_connection_lost", "Nothing was changed."),
        ):
            with self.subTest(name):
                failure = self.enable_with_a_lost_second_connect(error, later, ssh=ssh)
                self.assertEqual(failure.code, code)
                self.assertIn(says, str(failure))
                self.assertNotIn("stopped answering", str(failure))
                self.assertNotIn("nplug", str(failure))

    def test_ssh_that_opened_while_the_write_failed_needs_no_write(self) -> None:
        # A device still starting: ACP first, then SSH.
        self.assertEqual(self.enable_with_a_lost_second_connect("timed out", None, ssh=None), SshTurnedOn("10.0.0.2", already_on=True))

    def test_acpd_that_stops_answering_while_ssh_is_turned_on_is_given_time_first(self) -> None:
        # The port opened moments before the request: this can pass by itself.
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug", side_effect=ACPConnectionError("ACP receive failed: timed out")):
            with self.assertRaises(ACPConnectionError) as raised:
                enable_ssh_with_port_preflight("10.0.0.2", "pw", callbacks=self.callbacks()[0])
        # Not acpd_broken, whose card starts with the unplug. The steps are the card's.
        self.assertEqual(raised.exception.code, "acp_stopped_answering")
        self.assertEqual(raised.exception.message, "The device's AirPort service stopped answering while SSH was being turned on.")
        self.assertEqual(raised.exception.detail, "ACP receive failed: timed out")

    def test_port_probe_records_its_context_with_the_selected_record(self) -> None:
        callbacks, _stages, _logs, _debug_fields, update_fields = self.callbacks()
        with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh, \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=["timed out", None, "Connection refused", None]):
            enable_ssh_with_port_preflight(
                "10.0.1.1", "pw", callbacks=callbacks, record=SELECTED_RECORD, sleep_func=mock.Mock(),
            )

        enable_ssh.assert_called_once()
        self.probe_context.assert_called_once_with("10.0.1.1", SELECTED_RECORD)
        self.assertEqual(update_fields, [
            {"acp_port_probe_succeeded": True, "acp_port_probe_error_kinds": ["timeout"]},
            PROBE_CONTEXT,
            SSH_IS_OFF,
        ])

    def preflight(
        self,
        *,
        port_answers: bool,
        ssh_error: str | None = "timed out",
        new_ssh_error: str | None = "[Errno 61] Connection refused",
        located: LocateResult | None = None,
        reading: AirportAcpReading | None = None,
        record: BonjourResolvedService = RECORD_WITH_MAC,
        before_enable=None,
    ):
        """enable_ssh_with_port_preflight against the record's 192.168.1.218.

        `port_answers` is whether ACP's port answers there, `ssh_error` SSH's
        port's connect error where it does not, `reading` the network ACP read
        of it, `located` where locate_airport finds the device, and
        `new_ssh_error` port 22's connect error there."""
        callbacks, _stages, logs, _debug, update_fields = self.callbacks()
        locate = mock.Mock(return_value=located or LocateResult("not_found"))
        read = mock.Mock(return_value=reading or acp_reading(True))
        outcome: object
        with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug, \
                mock.patch("timecapsulesmb.services.acp_ssh.locate_airport", locate), \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", read), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=lambda _host, port, _timeout: (
                    (new_ssh_error if _host != "192.168.1.218" else ssh_error) if port == 22
                    else None if port_answers or _host != "192.168.1.218" else "timed out"
                )):
            try:
                outcome = enable_ssh_with_port_preflight(
                    "192.168.1.218",
                    "pw",
                    callbacks=callbacks,
                    record=record,
                    sleep_func=mock.Mock(),
                    before_enable=before_enable,
                )
            except Exception as exc:
                outcome = exc
        return SimpleNamespace(outcome=outcome, set_dbug=set_dbug, locate=locate, read=read, logs=logs, updates=update_fields)

    def asked_preflight(self, **kwargs):
        """preflight with a before_enable that records the address it got and
        whether SSH had already been turned on by then."""
        asked: list[tuple[str, bool]] = []

        def before_enable(host: str, _unanswered: bool) -> None:
            # preflight's set_dbug mock is the one patched in while this runs.
            asked.append((host, acp_ssh.set_dbug.called))

        run = self.preflight(before_enable=before_enable, **kwargs)
        run.asked = asked
        return run

    def test_before_enable_gets_the_answering_address_before_ssh_is_turned_on(self) -> None:
        cases = {
            "device where it was": (None, "192.168.1.218"),
            "device that moved": (LocateResult("found", host="root@192.168.1.40", address="192.168.1.40"), "192.168.1.40"),
        }
        for case, (located, address) in cases.items():
            with self.subTest(case=case):
                run = self.asked_preflight(port_answers=located is None, located=located)

                self.assertEqual(run.outcome, SshTurnedOn(address))
                self.assertEqual(run.asked, [(address, False)])
                self.assertEqual(run.set_dbug.call_args.args[0], address)

    def test_a_device_that_moved_with_ssh_on_is_not_restarted(self) -> None:
        located = LocateResult("found", host="root@192.168.1.40", address="192.168.1.40")
        run = self.asked_preflight(port_answers=False, located=located, new_ssh_error=None)
        self.assertEqual(run.outcome, SshTurnedOn("192.168.1.40", already_on=True))
        self.assertEqual(run.asked, [])
        run.set_dbug.assert_not_called()

    def test_a_device_that_moved_is_asked_about_there_as_at_the_first_address(self) -> None:
        # This program's connects to port 22 may fail where ssh gets in.
        located = LocateResult("found", host="root@192.168.1.40", address="192.168.1.40")
        for answer, already_on in ((SshAnswer.REACHED, True), (SshAnswer.REFUSED, False)):
            with self.subTest(answer=answer), \
                    mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(answer, "")):
                run = self.preflight(port_answers=False, located=located, new_ssh_error="[Errno 1] Operation not permitted")
                self.assertEqual(run.outcome, SshTurnedOn("192.168.1.40", already_on=already_on))
                self.assertEqual(run.set_dbug.called, not already_on)

    def test_before_enable_is_never_called_for_a_device_that_cannot_be_changed(self) -> None:
        other = AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:02")
        cases = {
            "ACP does not answer": dict(port_answers=False),
            "password rejected": dict(port_answers=True, reading=acp_reading(False)),
            "another AirPort holds the address": dict(port_answers=True, reading=other),
        }
        for case, kwargs in cases.items():
            with self.subTest(case=case):
                run = self.asked_preflight(**kwargs)

                self.assertIsInstance(run.outcome, Exception)
                self.assertEqual(run.asked, [])
                run.set_dbug.assert_not_called()

    def test_a_refusal_to_enable_ssh_comes_before_the_acp_check(self) -> None:
        # The CLI's --no-enable-ssh and non-interactive refusals need no ACP.
        refusal = ConfigureFlowError("SSH is not reachable and --no-enable-ssh was provided.", code="ssh_unreachable")
        confirm = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error") as tcp_connect_error, \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug:
                with self.assertRaises(ConfigureFlowError) as raised:
                    run_configure_flow(
                        self.configure_request(Path(tmp) / ".env", mock.Mock(return_value=self.make_ssh_closed_probe_state())),
                        hooks=ConfigureFlowHooks(before_enable_ssh=mock.Mock(side_effect=refusal), confirm_enable_ssh=confirm),
                    )

        self.assertIs(raised.exception, refusal)
        tcp_connect_error.assert_not_called()
        set_dbug.assert_not_called()
        confirm.assert_not_called()

    def test_run_configure_flow_confirms_at_the_address_acp_answered_before_enabling(self) -> None:
        asked: list[tuple[str, bool]] = []
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug, \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", side_effect=RebootFlowError("stop", code="remote_error")):
                with self.assertRaises(ConfigureFlowError):
                    run_configure_flow(
                        self.configure_request(Path(tmp) / ".env", mock.Mock(return_value=self.make_ssh_closed_probe_state())),
                        hooks=ConfigureFlowHooks(confirm_enable_ssh=lambda host, unanswered: asked.append((host, set_dbug.called))),
                    )

        self.assertEqual(asked, [("10.0.0.2", False)])
        set_dbug.assert_called_once()

    def closed_probe(self, port_error: str) -> ProbedDeviceState:
        state = self.make_ssh_closed_probe_state()
        return replace(state, probe_result=replace(state.probe_result, ssh_port_error=port_error))

    def run_closed(self, port_error: str, *, asked: SshAnswer = SshAnswer.NONE):
        """configure against an SSH port that failed with `port_error` on a
        device whose ACP answers; `asked` is what ssh gets there. Returns what
        the user was asked, the ssh mock, the ACP write and what configure
        ended with."""
        questions: list[tuple[str, bool]] = []
        outcome: object
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                           side_effect=lambda _host, port, _timeout: port_error if port == 22 else None), \
                mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(asked, "")) as ask, \
                mock.patch("timecapsulesmb.services.configure.probe_connection_state", return_value=self.make_probe_state()), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug, \
                mock.patch("timecapsulesmb.services.reboot.reboot_device", side_effect=RebootFlowError("stop", code="remote_error")):
            try:
                outcome = run_configure_flow(
                    self.configure_request(Path(tmp) / ".env", mock.Mock(return_value=self.closed_probe(port_error))),
                    hooks=ConfigureFlowHooks(confirm_enable_ssh=lambda host, unanswered: questions.append((host, unanswered))),
                )
            except (ConfigureFlowError, ACPConnectionError) as exc:
                outcome = exc
        return SimpleNamespace(questions=questions, ask=ask, set_dbug=set_dbug, outcome=outcome)

    def test_a_refused_ssh_port_is_ssh_off_and_ssh_is_not_asked(self) -> None:
        run = self.run_closed("[Errno 61] Connection refused")
        run.ask.assert_not_called()
        self.assertEqual(run.questions, [("10.0.0.2", False)])
        run.set_dbug.assert_called_once()

    def test_an_unanswered_ssh_port_is_settled_by_ssh(self) -> None:
        # A slow device or link: the confirmation must not say SSH is closed,
        # unless ssh was refused, which shows that it is.
        for answer, unanswered in ((SshAnswer.NONE, True), (SshAnswer.REFUSED, False)):
            with self.subTest(answer=answer):
                run = self.run_closed("timed out", asked=answer)
                self.assertEqual(run.questions, [("10.0.0.2", unanswered)])
                run.set_dbug.assert_called_once()

    def test_an_unanswered_ssh_port_that_ssh_gets_through_is_configured_as_it_is(self) -> None:
        # One lost packet, or a rule in a firewall for this program alone.
        for port_error in ("timed out", "[Errno 1] Operation not permitted"):
            with self.subTest(port_error=port_error):
                run = self.run_closed(port_error, asked=SshAnswer.REACHED)
                self.assertEqual(run.questions, [])
                run.set_dbug.assert_not_called()
                self.assertTrue(run.outcome.probe_state.probe_result.ssh_authenticated)

    def test_a_port_this_computer_blocks_is_said_instead_of_offering_a_restart(self) -> None:
        run = self.run_closed("[Errno 1] Operation not permitted")
        self.assertEqual((run.outcome.code, run.questions), ("local_network_filtered", []))
        # ACP answered, so nothing says that it did not.
        self.assertNotIn("Could not connect to ACP", str(run.outcome))
        self.assertIn("SSH port 22 does not open ([Errno 1] Operation not permitted) and AirPort ACP port 5009 opens", str(run.outcome))

    def test_ssh_that_was_on_already_is_not_reported_as_a_restart(self) -> None:
        # What follows may then use what ACP said of the password before.
        for ssh_error, already_on in (("timed out", True), ("Connection refused", False)):
            with self.subTest(already_on=already_on), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                    mock.patch("timecapsulesmb.checks.connection.ask_ssh", return_value=(SshAnswer.REACHED, "")), \
                    mock.patch("timecapsulesmb.services.configure.probe_connection_state", return_value=self.make_probe_state()) as probe, \
                    mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug, \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as reboot:
                _connection, state, restarted = enable_ssh_and_reprobe(self.make_connection(), ssh_error=ssh_error)
                self.assertTrue(state.probe_result.ssh_authenticated)
                self.assertIs(restarted, not already_on)
                self.assertEqual((set_dbug.called, reboot.called), (restarted, restarted))
                if already_on:
                    # By ssh alone: this program's own connects may be blocked.
                    probe.assert_called_once_with(self.make_connection(), ssh_works=True)

    def test_an_unanswered_port_says_so_in_the_line_before_acp_is_checked(self) -> None:
        # The CLI asks nothing first, so its line is the only place the
        # difference shows.
        for ssh_error, expected in (("timed out", configure_service.SSH_UNANSWERED_MESSAGE),
                                    ("[Errno 61] Connection refused", "SSH is not reachable.")):
            with self.subTest(ssh_error=ssh_error):
                callbacks, _stages, logs, _debug_fields, _update_fields = self.callbacks()
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                        mock.patch("timecapsulesmb.services.acp_ssh.set_dbug"):
                    with self.assertRaises(RuntimeError):
                        enable_ssh_and_reprobe(self.make_connection(), callbacks=callbacks, ssh_error=ssh_error,
                                               before_enable=mock.Mock(side_effect=RuntimeError("stop")))
                self.assertEqual(logs[0].strip(), f"{expected} Checking AirPort ACP so SSH can be turned on...")

    def test_configure_passes_the_port_s_error_on(self) -> None:
        for port_error in ("timed out", "[Errno 61] Connection refused"):
            with self.subTest(port_error=port_error), \
                    mock.patch.object(configure_service, "enable_ssh_and_reprobe",
                                      side_effect=ConfigureFlowError("stop", code="remote_error")) as enable:
                self.run_closed(port_error)
                self.assertEqual(enable.call_args.kwargs["ssh_error"], port_error)

    def test_a_run_stopped_at_the_confirmation_sends_nothing_to_the_device(self) -> None:
        callbacks, stages, logs, debug_fields, _update_fields = self.callbacks()
        refusal = RuntimeError("confirm first")
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as set_dbug:
            with self.assertRaises(RuntimeError):
                enable_ssh_and_reprobe(self.make_connection(), callbacks=callbacks, before_enable=mock.Mock(side_effect=refusal))

        # The ACP change was never sent, and the log says only that ACP is being checked.
        set_dbug.assert_not_called()
        self.assertEqual(stages, ["acp_port_probe"])
        self.assertFalse(any("acp_ssh_enable_attempted" in fields for fields in debug_fields), debug_fields)
        self.assertIn("SSH is not reachable. Checking AirPort ACP", logs[0])

    def test_a_refusal_in_before_enable_leaves_ssh_untouched(self) -> None:
        refusal = RuntimeError("confirm first")

        def refuse(_host: str, _unanswered: bool) -> None:
            raise refusal

        run = self.preflight(port_answers=True, before_enable=refuse)

        self.assertIs(run.outcome, refusal)
        run.set_dbug.assert_not_called()

    def test_a_device_that_moved_gets_ssh_turned_on_at_its_new_address(self) -> None:
        run = self.preflight(port_answers=False, located=LocateResult("found", host="root@192.168.1.40", address="192.168.1.40"))

        self.assertEqual(run.outcome, SshTurnedOn("192.168.1.40"))
        run.locate.assert_called_once_with(
            DEVICE_AIRPORT_MAC, "pw", current_host="192.168.1.218", trigger="acp_unreachable", callbacks=mock.ANY,
        )
        self.assertEqual(run.set_dbug.call_args.args[:2], ("192.168.1.40", "pw"))
        self.assertIn({"current_host": "root@192.168.1.40"}, run.updates)
        self.assertIn("The device now answers at 192.168.1.40.", run.logs)

    def test_a_device_found_nowhere_else_keeps_the_original_connection_error(self) -> None:
        run = self.preflight(port_answers=False)

        self.assertIsInstance(run.outcome, ACPConnectionError)
        self.assertIn("Could not connect to ACP.\nNo answer from 192.168.1.218:5009.", str(run.outcome))
        run.set_dbug.assert_not_called()

    def test_a_stuck_acpd_is_still_looked_for_by_its_mac(self) -> None:
        # What answers on port 22 may be another host that took the address.
        cases = {
            "found nowhere else": (None, None),
            "found elsewhere": (LocateResult("found", host="root@192.168.1.40", address="192.168.1.40"), "192.168.1.40"),
        }
        for case, (located, enabled_at) in cases.items():
            with self.subTest(case=case):
                run = self.preflight(port_answers=False, ssh_error="Connection refused", located=located)

                self.assertEqual(run.locate.call_args.kwargs["trigger"], "acp_unreachable")
                if enabled_at is None:
                    self.assertEqual(run.outcome.code, "acpd_broken")
                    run.set_dbug.assert_not_called()
                else:
                    self.assertEqual(run.outcome, SshTurnedOn(enabled_at))
                    self.assertEqual(run.set_dbug.call_args.args[0], enabled_at)

    def test_a_device_found_with_another_password_is_reported_and_keeps_the_connection_error(self) -> None:
        # The record's MAC may be a stale cache entry for an address another
        # AirPort took, so it is only reported.
        run = self.preflight(port_answers=False, located=LocateResult("password_rejected", address="10.0.1.1"))

        self.assertIsInstance(run.outcome, ACPConnectionError)
        self.assertIn("Could not connect to ACP.\nNo answer from 192.168.1.218:5009.", str(run.outcome))
        self.assertIn(LocateResult("password_rejected", address="10.0.1.1").rejected_note, run.logs)
        run.set_dbug.assert_not_called()

    def test_another_airport_at_the_address_is_never_changed(self) -> None:
        other = AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:02")
        cases = {
            "selected one found elsewhere": (LocateResult("found", host="root@192.168.1.40", address="192.168.1.40"), "192.168.1.40"),
            "selected one not found": (LocateResult("not_found"), None),
        }
        for case, (located, enabled_at) in cases.items():
            with self.subTest(case=case):
                run = self.preflight(port_answers=True, reading=other, located=located)

                self.assertEqual(run.locate.call_args.kwargs["trigger"], "identity_mismatch")
                if enabled_at is None:
                    self.assertIsInstance(run.outcome, AirportIdentityMismatchError)
                    self.assertIn("A different AirPort answers at 192.168.1.218", str(run.outcome))
                    run.set_dbug.assert_not_called()
                else:
                    self.assertEqual(run.outcome, SshTurnedOn(enabled_at))
                    self.assertEqual(run.set_dbug.call_args.args[0], enabled_at)

    def test_a_rejected_password_stops_before_the_acp_write(self) -> None:
        run = self.preflight(port_answers=True, reading=acp_reading(False))

        self.assertIsInstance(run.outcome, ACPAuthError)
        run.set_dbug.assert_not_called()
        run.locate.assert_not_called()

    def test_an_authenticated_reply_can_omit_the_mac_but_a_timeout_cannot_confirm_identity(self) -> None:
        for reading in (acp_reading(True), AirportAcpReading(password_matches=True), acp_reading(None)):
            with self.subTest(reading=reading):
                run = self.preflight(port_answers=True, reading=reading)
                run.read.assert_called_once_with("192.168.1.218", "pw")
                run.locate.assert_not_called()
                if reading.password_matches:
                    self.assertEqual(run.outcome, SshTurnedOn("192.168.1.218"))
                    self.assertEqual(run.set_dbug.call_args.args[0], "192.168.1.218")
                else:
                    self.assertIsInstance(run.outcome, ACPConnectionError)
                    run.set_dbug.assert_not_called()

    def test_without_the_devices_mac_nothing_is_read_or_looked_for(self) -> None:
        for port_answers in (True, False):
            with self.subTest(port_answers=port_answers):
                run = self.preflight(port_answers=port_answers, record=SELECTED_RECORD)

                run.read.assert_not_called()
                run.locate.assert_not_called()
                self.assertEqual(run.set_dbug.called, port_answers)

    def test_diagnostics_errors_are_recorded_without_changing_the_outcome(self) -> None:
        for connect, outcome in ((ssh_off_connect, "enabled"), (lambda *_args: "Connection refused", "acp_unreachable")):
            with self.subTest(outcome=outcome):
                callbacks, _stages, _logs, _debug_fields, update_fields = self.callbacks()
                self.probe_context.side_effect = RuntimeError("no interfaces")
                with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh, \
                        mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=connect):
                    try:
                        enable_ssh_with_port_preflight(
                            "10.0.0.2", "pw", callbacks=callbacks, record=SELECTED_RECORD, sleep_func=mock.Mock(),
                        )
                        result = "enabled"
                    except ACPConnectionError:
                        result = "acp_unreachable"

                self.assertEqual(result, outcome)
                self.assertEqual(enable_ssh.called, outcome == "enabled")
                self.assertIn({"acp_diagnostics_error": "RuntimeError: no interfaces"}, update_fields)

    def test_run_configure_flow_hands_the_selected_record_to_the_acp_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch(
                "timecapsulesmb.services.configure.enable_ssh_and_reprobe",
                side_effect=ACPConnectionError("no ACP"),
            ) as enable:
                with self.assertRaises(ACPConnectionError):
                    run_configure_flow(
                        ConfigureFlowRequest(
                            existing={},
                            env_path=Path(tmp) / ".env",
                            host="root@10.0.1.1",
                            password="pw",
                            ssh_opts="-o foo",
                            configure_id="config-id",
                            persist_password=True,
                            selected_record=SELECTED_RECORD,
                            probe=mock.Mock(return_value=self.make_ssh_closed_probe_state()),
                        )
                    )

        self.assertIs(enable.call_args.kwargs["record"], SELECTED_RECORD)

    def test_configure_run_again_judges_a_silent_device_by_the_router_it_saved(self) -> None:
        # The router an earlier configure saved goes to the ACP probe, which
        # tells a device that is off from this computer being elsewhere
        # (checks.connection). Another device's router would only mislead.
        router = {"TC_LAN_ROUTER_MAC": "AA:00:00:00:00:01"}
        same_host, other_host = {"TC_HOST": "root@10.0.0.2"}, {"TC_HOST": "root@192.168.9.9", "TC_AIRPORT_MAC": DEVICE_AIRPORT_MAC}
        for name, existing, request, passed in (
            ("the saved address", {**router, **same_host}, {}, "aa:00:00:00:00:01"),
            ("the saved device at a new address, picked", {**router, **other_host}, {"selected_record": RECORD_WITH_MAC}, "aa:00:00:00:00:01"),
            ("a new device", {**router, **other_host}, {}, None),
            ("another device picked", {**router, **other_host, "TC_AIRPORT_MAC": "02:00:00:00:00:02"},
             {"selected_record": RECORD_WITH_MAC}, None),
            ("a device saved without its MAC", {**router, "TC_HOST": "root@192.168.9.9", "TC_AIRPORT_MAC": ""}, {}, None),
            ("no router saved", same_host, {}, None),
            ("a first configure", {}, {}, None),
        ):
            hook = mock.Mock(return_value=None)
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp, mock.patch(
                "timecapsulesmb.services.configure.enable_ssh_and_reprobe", side_effect=ACPConnectionError("no ACP"),
            ) as enable:
                with self.assertRaises(ACPConnectionError):
                    run_configure_flow(self.configure_request(
                        Path(tmp) / ".env", mock.Mock(return_value=self.make_ssh_closed_probe_state()),
                        existing=existing, **request,
                    ), hooks=ConfigureFlowHooks(before_enable_ssh=hook))
                # The CLI's refusals look from the same connection.
                for call in (enable, hook):
                    self.assertEqual(call.call_args.args[0].home.router_mac, passed)

    def test_enable_ssh_with_port_preflight_normalizes_blank_connect_errors(self) -> None:
        callbacks, _stages, _logs, debug_fields, _update_fields = self.callbacks()
        tcp_connect_error = mock.Mock(return_value="")
        sleep = mock.Mock()
        with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug") as enable_ssh, \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", tcp_connect_error):
            with self.assertRaises(ACPConnectionError):
                enable_ssh_with_port_preflight("10.0.0.2", "pw", callbacks=callbacks, sleep_func=sleep)

        enable_ssh.assert_not_called()
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(
            debug_fields[-1],
            {
                "acp_port_probe_succeeded": False,
                "acp_port_probe_attempts": 3,
                "acp_port_probe_errors": [
                    {"attempt": 1, "error": "connection failed", "kind": "other"},
                    {"attempt": 2, "error": "connection failed", "kind": "other"},
                    {"attempt": 3, "error": "connection failed", "kind": "other"},
                ],
                "acp_port_probe_last_error": "connection failed",
            },
        )

    def test_enable_ssh_and_reprobe_records_auth_failure_and_propagates(self) -> None:
        callbacks, _stages, _logs, debug_fields, update_fields = self.callbacks()
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
            with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug", side_effect=ACPAuthError("bad password")) as enable_ssh:
                with mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as wait:
                    with mock.patch("timecapsulesmb.services.configure.probe_connection_state") as probe:
                        with self.assertRaises(ACPAuthError):
                            enable_ssh_and_reprobe(self.make_connection(), callbacks=callbacks)

        enable_ssh.assert_called_once()
        wait.assert_not_called()
        probe.assert_not_called()
        self.assertEqual(
            debug_fields[-1],
            {
                "configure_acp_enable_succeeded": False,
                "configure_retry_reason": "acp_authentication_failed",
            },
        )
        self.assertEqual(update_fields, [PROBE_SUCCEEDED, PROBE_CONTEXT, SSH_IS_OFF])

    def test_enable_ssh_and_reprobe_records_generic_acp_failure_and_propagates(self) -> None:
        callbacks, _stages, _logs, debug_fields, update_fields = self.callbacks()
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
            with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug", side_effect=ACPConnectionError("connection failed")) as enable_ssh:
                with mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as wait:
                    with mock.patch("timecapsulesmb.services.configure.probe_connection_state") as probe:
                        with self.assertRaises(ACPConnectionError):
                            enable_ssh_and_reprobe(self.make_connection(), callbacks=callbacks)

        enable_ssh.assert_called_once()
        wait.assert_not_called()
        probe.assert_not_called()
        self.assertEqual(debug_fields[-1], {"configure_acp_enable_succeeded": False})
        self.assertEqual(update_fields, [PROBE_SUCCEEDED, PROBE_CONTEXT, SSH_IS_OFF])

    def test_enable_ssh_and_reprobe_probes_where_the_device_came_back(self) -> None:
        probe_state = self.make_probe_state()
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug"), \
                mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value="root@10.0.0.9"), \
                mock.patch("timecapsulesmb.services.configure.probe_connection_state", return_value=probe_state) as probe:
            connection, state, _restarted = enable_ssh_and_reprobe(self.make_connection(), callbacks=self.callbacks()[0])

        self.assertEqual(connection.host, "root@10.0.0.9")
        self.assertIs(state, probe_state)
        probe.assert_called_once_with(connection)

    def test_enable_ssh_and_reprobe_names_whether_the_device_came_back_when_ssh_does_not_open(self) -> None:
        # A restart that never came back stays stuck until the device is
        # unplugged; one that came back with SSH closed may have lost the
        # setting, and enabling again sets it again: each has its own code.
        for wait_result, code in (("did_not_come_back_up", "ssh_enable_timeout"),
                                  ("ssh_not_open", "ssh_closed_after_restart")):
            with self.subTest(wait_result=wait_result):
                callbacks, stages, _logs, _debug_fields, update_fields = self.callbacks()
                # The message reboot_to_enable_ssh has reboot_device give for each.
                message = SSH_ENABLE_NO_RETURN_MESSAGE if wait_result == "did_not_come_back_up" else SSH_ENABLE_TIMEOUT_MESSAGE
                timeout = RebootFlowError(message, code="reboot_not_finished", result=wait_result)
                with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                    with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug"):
                        with mock.patch("timecapsulesmb.services.reboot.reboot_device", side_effect=timeout):
                            with mock.patch("timecapsulesmb.services.configure.probe_connection_state") as probe:
                                with self.assertRaises(ConfigureFlowError) as raised:
                                    enable_ssh_and_reprobe(self.make_connection(), callbacks=callbacks)

                self.assertEqual(raised.exception.code, code)
                self.assertEqual(str(raised.exception), message)
                self.assertIs(raised.exception.__cause__.__cause__, timeout)
                probe.assert_not_called()
                self.assertEqual(stages, ["acp_port_probe", "acp_enable_ssh"])
                self.assertEqual(update_fields, [PROBE_SUCCEEDED, PROBE_CONTEXT, SSH_IS_OFF, {"ssh_final_reachable": False}])

    def test_enable_ssh_and_reprobe_passes_on_a_mac_that_left_the_devices_network(self) -> None:
        # Its own way out: reconnect, then a Checkup; never ssh_enable_timeout's unplug.
        callbacks = self.callbacks()[0]
        left = RebootFlowError("This Mac is on another network", code="client_left_network", result="client_left_network")
        with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect), \
                mock.patch("timecapsulesmb.services.acp_ssh.set_dbug"), \
                mock.patch("timecapsulesmb.services.reboot.reboot_device", side_effect=left), \
                mock.patch("timecapsulesmb.services.configure.probe_connection_state") as probe:
            with self.assertRaises(RebootFlowError) as raised:
                enable_ssh_and_reprobe(self.make_connection(), callbacks=callbacks)

        self.assertIs(raised.exception, left)
        probe.assert_not_called()

    def test_device_that_did_not_restart_fails_configure_with_its_own_code(self) -> None:
        # Only SSH not opening in time is the soft "try again" outcome; a reboot
        # that never started is a different failure.
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug"):
                    with mock.patch(
                        "timecapsulesmb.services.reboot.reboot_device",
                        side_effect=RebootFlowError("Reboot was requested but the device did not restart.", code="reboot_not_started"),
                    ):
                        with self.assertRaises(ConfigureFlowError) as raised:
                            run_configure_flow(self.configure_request(env_path, mock.Mock(return_value=self.make_ssh_closed_probe_state())))
            self.assertFalse(env_path.exists())

        self.assertEqual(raised.exception.code, "reboot_not_started")
        self.assertEqual(str(raised.exception), "Reboot was requested but the device did not restart.")

    def test_ssh_that_never_opens_fails_configure_as_an_enable_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", side_effect=ssh_off_connect):
                with mock.patch("timecapsulesmb.services.acp_ssh.set_dbug"):
                    with mock.patch(
                        "timecapsulesmb.services.reboot.reboot_device",
                        side_effect=RebootFlowError(SSH_ENABLE_NO_RETURN_MESSAGE, code="reboot_not_finished",
                                                    result="did_not_come_back_up"),
                    ):
                        with self.assertRaises(ConfigureFlowError) as raised:
                            run_configure_flow(self.configure_request(env_path, mock.Mock(return_value=self.make_ssh_closed_probe_state())))

        self.assertEqual(raised.exception.code, "ssh_enable_timeout")
        self.assertEqual(str(raised.exception), SSH_ENABLE_NO_RETURN_MESSAGE)

    def test_confirmed_mac_is_returned_and_mismatched_bonjour_never_writes_config(self) -> None:
        base = self.make_probe_state()
        state = replace(base, probe_result=replace(base.probe_result, airport_mac="02:aa:bb:cc:dd:ee"))
        for advertised in (None, "02-AA-BB-CC-DD-EE", "02:aa:bb:cc:dd:ff"):
            with self.subTest(advertised=advertised), tempfile.TemporaryDirectory() as tmp:
                env_path = Path(tmp) / ".env"
                env_path.write_text("original configuration")
                writer = mock.Mock()
                record = BonjourResolvedService("Office", "office.local", "_airport._tcp.local.",
                    properties={"waMA": advertised} if advertised else {})
                request = self.configure_request(env_path, mock.Mock(return_value=state),
                    selected_record=record, write_env=writer)
                if advertised == "02:aa:bb:cc:dd:ff":
                    with self.assertRaises(ConfigureFlowError) as raised:
                        run_configure_flow(request)
                    self.assertEqual(raised.exception.code, "device_identity_mismatch")
                    writer.assert_not_called()
                    self.assertEqual(env_path.read_text(), "original configuration")
                else:
                    result = run_configure_flow(request)
                    self.assertEqual(result.airport_mac, "02:aa:bb:cc:dd:ee")
                    writer.assert_called_once()

    def test_absent_confirmation_does_not_promote_bonjour_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            record = BonjourResolvedService("Office", "office.local", properties={"waMA": "02:aa:bb:cc:dd:ee"})
            request = self.configure_request(Path(tmp) / ".env", mock.Mock(return_value=self.make_probe_state()),
                selected_record=record, write_env=mock.Mock())
            self.assertIsNone(run_configure_flow(request).airport_mac)

    def test_run_configure_flow_probes_writes_identity_and_reports_context(self) -> None:
        probe_state = self.make_probe_state()
        written: dict[str, str] = {}
        callbacks, stages, _logs, debug_fields, update_fields = self.callbacks()
        seen_probe_states: list[ProbedDeviceState] = []

        def write_env(_path: Path, values: Mapping[str, str]) -> None:
            written.update(values)

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            result = run_configure_flow(
                ConfigureFlowRequest(
                    existing={},
                    env_path=env_path,
                    host="root@10.0.0.2",
                    password="pw",
                    ssh_opts="-o foo",
                    configure_id="config-id",
                    persist_password=False,
                    probe=mock.Mock(return_value=probe_state),
                    write_env=write_env,
                ),
                callbacks=callbacks,
                hooks=ConfigureFlowHooks(after_probe=lambda _connection, state: seen_probe_states.append(state)),
            )

        self.assertIs(result.probe_state, probe_state)
        self.assertEqual(seen_probe_states, [probe_state])
        self.assertEqual(result.identity.syap, "119")
        self.assertEqual(result.identity.model, "TimeCapsule8,119")
        self.assertEqual(written["TC_HOST"], "root@10.0.0.2")
        self.assertNotIn("TC_SMB_BIND_LAN_ONLY", written)
        self.assertEqual(written["TC_SMB_BROWSE_COMPATIBILITY"], "false")
        self.assertEqual(written["TC_MDNS_ADVERTISE_AFP"], "false")
        self.assertEqual(written["TC_REQUIRE_SMB_SIGNING"], "false")
        self.assertEqual(written["TC_REQUIRE_SMB_ENCRYPTION"], "false")
        self.assertEqual(written["TC_DISABLE_SMB_ENCRYPTION"], "false")
        self.assertEqual(written["TC_FRUIT_METADATA_NETATALK"], "true")
        self.assertEqual(written["TC_VFS_AIO_FORK_DISABLED"], "false")
        self.assertNotIn("TC_PASSWORD", written)
        self.assertEqual(stages, ["ssh_probe", "write_env"])
        self.assertIn({"ssh_final_reachable": True}, debug_fields)
        self.assertIn({"ssh_final_reachable": True}, update_fields)
        self.assertIn(
            {"configure_id": "config-id", "device_syap": "119", "device_syap_source": "probed", "device_model": "TimeCapsule8,119"},
            update_fields,
        )

    def test_run_configure_flow_strips_removed_settings_with_one_notice_each(self) -> None:
        probe_state = self.make_probe_state()
        written: dict[str, str] = {}
        callbacks, _stages, logs, _debug_fields, _update_fields = self.callbacks()

        def write_env(_path: Path, values: Mapping[str, str]) -> None:
            written.update(values)

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            run_configure_flow(
                ConfigureFlowRequest(
                    existing={
                        "TC_SMB_BIND_LAN_ONLY": "true",
                        "TC_MDNS_HOST_LABEL": "old-label",
                        "TC_MDNS_DEVICE_MODEL": "TimeCapsule6,113",
                        "TC_CUSTOM": "kept",
                    },
                    env_path=env_path,
                    host="root@10.0.0.2",
                    password="pw",
                    ssh_opts="-o foo",
                    configure_id="config-id",
                    persist_password=False,
                    probe=mock.Mock(return_value=probe_state),
                    write_env=write_env,
                ),
                callbacks=callbacks,
            )

        # Removed settings leave the file; unrelated custom values survive.
        self.assertNotIn("TC_SMB_BIND_LAN_ONLY", written)
        self.assertNotIn("TC_MDNS_HOST_LABEL", written)
        self.assertNotIn("TC_MDNS_DEVICE_MODEL", written)
        self.assertEqual(written["TC_CUSTOM"], "kept")
        notices = [line for line in logs if line.startswith("Removing ")]
        self.assertEqual(len(notices), 2, logs)
        self.assertTrue(any("TC_MDNS_HOST_LABEL" in line and "AirPort name" in line for line in notices))
        self.assertTrue(any("TC_MDNS_DEVICE_MODEL" in line and "observed from the device" in line for line in notices))

    def test_run_configure_flow_is_silent_when_no_removed_settings_exist(self) -> None:
        probe_state = self.make_probe_state()
        callbacks, _stages, logs, _debug_fields, _update_fields = self.callbacks()
        with tempfile.TemporaryDirectory() as tmp:
            run_configure_flow(
                ConfigureFlowRequest(
                    existing={"TC_CUSTOM": "kept"},
                    env_path=Path(tmp) / ".env",
                    host="root@10.0.0.2",
                    password="pw",
                    ssh_opts="-o foo",
                    configure_id="config-id",
                    persist_password=False,
                    probe=mock.Mock(return_value=probe_state),
                    write_env=lambda _path, _values: None,
                ),
                callbacks=callbacks,
            )
        self.assertFalse(any(line.startswith("Removing ") for line in logs), logs)

    def test_run_configure_flow_can_save_reachable_target_without_authentication(self) -> None:
        probe_state = self.make_auth_failed_probe_state()
        written: dict[str, str] = {}

        with tempfile.TemporaryDirectory() as tmp:
            result = run_configure_flow(
                ConfigureFlowRequest(
                    existing={},
                    env_path=Path(tmp) / ".env",
                    host="root@10.0.0.2",
                    password="badpw",
                    ssh_opts="-o foo",
                    configure_id="config-id",
                    persist_password=True,
                    selected_record=record_advertising_syap("119"),
                    probe=mock.Mock(return_value=probe_state),
                    write_env=lambda _path, values: written.update(values),
                ),
                hooks=ConfigureFlowHooks(save_without_authentication=lambda _state, _not_applied: True),
            )

        self.assertIs(result.probe_state, probe_state)
        self.assertEqual(written["TC_PASSWORD"], "badpw")
        self.assertEqual(written["TC_AIRPORT_SYAP"], "119")
        self.assertNotIn("TC_MDNS_DEVICE_MODEL", written)

    def test_run_configure_flow_normalizes_acp_authentication_failure(self) -> None:
        probe_state = ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.CLOSED,
                error="SSH is not reachable yet.",
                os_name="",
                os_release="",
                arch="",
                elf_endianness="unknown",
            ),
            compatibility=None,
        )
        acp_error = ACPAuthError("ACP command failed with error_code -0x10")

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with mock.patch(
                "timecapsulesmb.services.configure.enable_ssh_and_reprobe",
                side_effect=acp_error,
            ):
                with self.assertRaises(ConfigureFlowError) as raised:
                    run_configure_flow(
                        ConfigureFlowRequest(
                            existing={},
                            env_path=env_path,
                            host="root@10.0.0.2",
                            password="badpw",
                            ssh_opts="-o foo",
                            configure_id="config-id",
                            persist_password=True,
                            probe=mock.Mock(return_value=probe_state),
                        )
                    )

        self.assertEqual(raised.exception.code, "auth_failed")
        self.assertEqual(str(raised.exception), AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE)
        self.assertEqual(raised.exception.debug, str(acp_error))
        self.assertIs(raised.exception.__cause__, acp_error)
        self.assertFalse(env_path.exists())

    def test_password_ssh_accepts_but_the_device_rejects_is_not_saved(self) -> None:
        # SSH compares only 8 characters, so "pw-secretzz" logs in where the
        # admin password is "pw-secret"; every later ACP reboot would refuse it.
        callbacks, _stages, _logs, debug_fields, _updates = self.callbacks()
        compare = acp_password_answer(False)
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
                with self.assertRaises(ConfigureFlowError) as raised:
                    run_configure_flow(
                        self.configure_request(env_path, mock.Mock(return_value=self.make_probe_state()),
                                               password="pw-secretzz"),
                        callbacks=callbacks,
                    )
            self.assertFalse(env_path.exists())

        self.assertEqual(raised.exception.code, "auth_failed")
        self.assertEqual(str(raised.exception), AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE)
        self.assertEqual(raised.exception.debug, SSH_ONLY_PASSWORD_DEBUG)
        self.assertIn({"sypw_check": "mismatch"}, debug_fields)
        self.assertEqual(compare.call_args.args[1], "pw-secretzz")

    def test_device_rejected_password_can_still_be_saved_when_the_user_asks(self) -> None:
        written: dict[str, str] = {}
        seen: list[ProbedDeviceState] = []
        probe_state = self.make_probe_state()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", acp_password_answer(False)):
                run_configure_flow(
                    self.configure_request(
                        Path(tmp) / ".env", mock.Mock(return_value=probe_state),
                        password="pw-secretzz", write_env=lambda _path, values: written.update(values),
                    ),
                    hooks=ConfigureFlowHooks(save_without_authentication=lambda state, _not_applied: seen.append(state) or True),
                )
        self.assertEqual(seen, [probe_state])
        self.assertEqual(written["TC_PASSWORD"], "pw-secretzz")

    def test_password_is_saved_when_the_device_matches_or_cannot_tell(self) -> None:
        for matches, result in ((True, "match"), (None, "unknown")):
            with self.subTest(result=result):
                callbacks, _stages, _logs, debug_fields, _updates = self.callbacks()
                writer = mock.Mock()
                with tempfile.TemporaryDirectory() as tmp:
                    with mock.patch("timecapsulesmb.device.probe.read_airport_acp", acp_password_answer(matches)):
                        run_configure_flow(
                            self.configure_request(Path(tmp) / ".env", mock.Mock(return_value=self.make_probe_state()),
                                                   write_env=writer),
                            callbacks=callbacks,
                        )
                writer.assert_called_once()
                self.assertIn({"sypw_check": result}, debug_fields)
                self.assertIn({"ssh_final_reachable": True}, debug_fields)

    def test_password_is_compared_once_after_acp_turns_ssh_on(self) -> None:
        closed = ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.CLOSED, error="SSH is not reachable yet.",
                os_name="", os_release="", arch="", elf_endianness="unknown",
            ),
            compatibility=None,
        )
        compare = acp_password_answer(True)
        writer = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("timecapsulesmb.services.configure.enable_ssh_and_reprobe",
                            side_effect=lambda connection, **_kwargs: (connection, self.make_probe_state(), True)):
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
                    run_configure_flow(self.configure_request(Path(tmp) / ".env", mock.Mock(return_value=closed),
                                                              write_env=writer))
        compare.assert_called_once()
        writer.assert_called_once()

    def closed_ssh_state(self) -> ProbedDeviceState:
        return ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.CLOSED, error="SSH is not reachable yet.",
                os_name="", os_release="", arch="", elf_endianness="unknown",
            ),
            compatibility=None,
        )

    def test_configure_saves_the_address_ssh_was_turned_on_at(self) -> None:
        # The device answered at a new address (found by its MAC); the reboot,
        # the probe after it and the saved TC_HOST all use that address.
        probed_hosts: list[str] = []

        def probe(connection: SshConnection) -> ProbedDeviceState:
            probed_hosts.append(connection.host)
            return self.closed_ssh_state() if len(probed_hosts) == 1 else self.make_probe_state()

        writer = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight", return_value=SshTurnedOn("192.168.1.40")), \
                    mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None) as reboot:
                result = run_configure_flow(self.configure_request(Path(tmp) / ".env", mock.Mock(side_effect=probe), write_env=writer))

        self.assertEqual(probed_hosts, ["root@10.0.0.2", "root@192.168.1.40"])
        self.assertEqual(reboot.call_args.args[0], "192.168.1.40")
        self.assertEqual(result.host, "root@192.168.1.40")
        self.assertEqual(result.connection.host, "root@192.168.1.40")
        self.assertEqual(writer.call_args.args[1]["TC_HOST"], "root@192.168.1.40")

    def test_another_airport_at_the_address_fails_configure_as_an_identity_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with mock.patch(
                "timecapsulesmb.services.configure.enable_ssh_with_port_preflight",
                side_effect=AirportIdentityMismatchError("A different AirPort answers at 10.0.0.2."),
            ):
                with self.assertRaises(ConfigureFlowError) as raised:
                    run_configure_flow(self.configure_request(env_path, mock.Mock(return_value=self.closed_ssh_state())))
            self.assertFalse(env_path.exists())

        self.assertEqual(raised.exception.code, "device_identity_mismatch")
        self.assertEqual(str(raised.exception), "A different AirPort answers at 10.0.0.2.")

    def run_saved_profile_configure(self, reading: AirportAcpReading, located: LocateResult, probe_state=None,
                                    saved_airport_macs: frozenset[str] = frozenset()):
        """Configure for a profile whose saved MAC is DEVICE_AIRPORT_MAC, typed at 10.0.0.2."""
        probed: list[str] = []

        def probe(connection: SshConnection) -> ProbedDeviceState:
            probed.append(connection.host)
            return probe_state or self.make_probe_state()

        writer = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading) as read, \
                mock.patch("timecapsulesmb.services.runtime.locate_airport", return_value=located) as locate, \
                mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight") as enable:
            request = self.configure_request(Path(tmp) / ".env", mock.Mock(side_effect=probe), write_env=writer,
                                             expected_airport_mac=DEVICE_AIRPORT_MAC,
                                             saved_airport_macs=saved_airport_macs)
            try:
                result = run_configure_flow(request)
            except ConfigureFlowError as exc:
                result = exc
        return SimpleNamespace(result=result, probed=probed, writer=writer, read=read, locate=locate, enable=enable)

    def test_a_saved_profile_never_turns_on_ssh_at_another_airport(self) -> None:
        # The household's other AirPort took the address and shares the password.
        other = AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:99")
        run = self.run_saved_profile_configure(other, LocateResult("not_found"))

        self.assertIsInstance(run.result, ConfigureFlowError)
        self.assertEqual(run.result.code, "device_identity_mismatch")
        run.enable.assert_not_called()
        self.assertEqual(run.probed, [])
        run.writer.assert_not_called()

    def test_a_saved_profile_is_configured_where_its_device_moved(self) -> None:
        other = AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:99")
        run = self.run_saved_profile_configure(other, LocateResult("found", host="root@10.0.0.40"))

        self.assertEqual(run.locate.call_args.args[0], DEVICE_AIRPORT_MAC)
        self.assertEqual(run.probed, ["root@10.0.0.40"])
        self.assertEqual(run.result.host, "root@10.0.0.40")
        self.assertEqual(run.writer.call_args.args[1]["TC_HOST"], "root@10.0.0.40")

    def test_a_saved_profile_at_its_own_address_is_configured_there(self) -> None:
        run = self.run_saved_profile_configure(acp_reading(True), LocateResult("not_found"))

        # One read: configure's ACP preflight is what waits for a slow device.
        run.read.assert_called_once_with("root@10.0.0.2", "pw", attempts=1)
        run.locate.assert_not_called()
        self.assertEqual(run.probed, ["root@10.0.0.2"])
        self.assertEqual(run.result.host, "root@10.0.0.2")

    def test_a_saved_profiles_identity_read_also_checks_the_password(self) -> None:
        # SSH takes the first 8 characters; the identity read already asked ACP.
        rejected = AirportAcpReading(password_matches=False)
        run = self.run_saved_profile_configure(rejected, LocateResult("not_found"))

        self.assertIsInstance(run.result, ConfigureFlowError)
        self.assertEqual(run.result.code, "auth_failed")
        run.read.assert_called_once_with("root@10.0.0.2", "pw", attempts=1)
        # The device found elsewhere: SSH is checked at the new address, and so is the password.
        other = AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:99")
        run = self.run_saved_profile_configure(other, LocateResult("found", host="root@10.0.0.40"))
        self.assertEqual(run.read.call_count, 1)
        self.assertEqual(run.result.host, "root@10.0.0.40")

    def test_a_saved_profile_refuses_another_mac_its_ssh_probe_reads(self) -> None:
        # ACP gave no MAC, so only the SSH probe says which device this is.
        probe_state = self.make_probe_state()
        probe_state = ProbedDeviceState(
            probe_result=replace(probe_state.probe_result, airport_mac="02:00:00:00:00:99"),
            compatibility=probe_state.compatibility,
        )
        run = self.run_saved_profile_configure(AirportAcpReading(password_matches=True, airport_mac=None),
                                               LocateResult("not_found"), probe_state=probe_state)

        self.assertIsInstance(run.result, ConfigureFlowError)
        self.assertEqual(run.result.code, "device_identity_mismatch")
        run.writer.assert_not_called()

    def run_unmatched_add(self, reading: AirportAcpReading, *, probe_state=None,
                          saved: frozenset[str] = frozenset({DEVICE_AIRPORT_MAC})):
        """Configure for a device the app matched to no saved one, typed at
        10.0.0.2, while the app has saved these MACs."""
        probed: list[str] = []

        def probe(connection: SshConnection) -> ProbedDeviceState:
            probed.append(connection.host)
            return probe_state or self.make_probe_state()

        writer = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=reading) as read, \
                mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight") as enable:
            request = self.configure_request(Path(tmp) / ".env", mock.Mock(side_effect=probe), write_env=writer,
                                             saved_airport_macs=saved)
            try:
                result = run_configure_flow(request)
            except ConfigureFlowError as exc:
                result = exc
        return SimpleNamespace(result=result, probed=probed, writer=writer, read=read, enable=enable)

    def test_a_saved_airport_at_the_address_stops_before_anything_changes(self) -> None:
        run = self.run_unmatched_add(acp_reading(True), probe_state=self.closed_ssh_state())

        self.assertIsInstance(run.result, AirportAlreadySavedError)
        self.assertEqual(run.result.code, "device_already_saved")
        self.assertEqual(run.result.airport_mac, DEVICE_AIRPORT_MAC)
        run.read.assert_called_once_with("root@10.0.0.2", "pw", attempts=1)
        # Not even the SSH probe: ACP named the device first.
        self.assertEqual(run.probed, [])
        run.enable.assert_not_called()
        run.writer.assert_not_called()

    def test_a_new_airport_is_configured_with_one_acp_read(self) -> None:
        # The identity read also answers the password check.
        other = AirportAcpReading(password_matches=True, airport_mac="02:00:00:00:00:99")
        run = self.run_unmatched_add(other)

        self.assertEqual(run.result.host, "root@10.0.0.2")
        run.read.assert_called_once_with("root@10.0.0.2", "pw", attempts=1)
        run.writer.assert_called_once()

    def test_a_rejected_password_at_an_unmatched_address_still_fails_as_one(self) -> None:
        run = self.run_unmatched_add(acp_reading(False))

        self.assertIsInstance(run.result, ConfigureFlowError)
        self.assertEqual(run.result.code, "auth_failed")
        run.read.assert_called_once()
        run.writer.assert_not_called()

    def test_where_acp_cannot_name_the_device_its_ssh_probe_stops_at_a_saved_one(self) -> None:
        probe_state = self.make_probe_state()
        probe_state = ProbedDeviceState(
            probe_result=replace(probe_state.probe_result, airport_mac=DEVICE_AIRPORT_MAC),
            compatibility=probe_state.compatibility,
        )
        run = self.run_unmatched_add(acp_reading(None), probe_state=probe_state)

        self.assertIsInstance(run.result, AirportAlreadySavedError)
        self.assertEqual(run.result.airport_mac, DEVICE_AIRPORT_MAC)
        self.assertEqual(run.probed, ["root@10.0.0.2"])
        run.writer.assert_not_called()

    def test_after_acp_turned_ssh_on_the_ssh_probe_still_stops_at_a_saved_airport(self) -> None:
        # ACP did not answer the first read, but did when turning SSH on.
        probe_state = self.make_probe_state()
        saved_state = ProbedDeviceState(
            probe_result=replace(probe_state.probe_result, airport_mac=DEVICE_AIRPORT_MAC),
            compatibility=probe_state.compatibility,
        )
        writer = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=acp_reading(None)), \
                mock.patch("timecapsulesmb.services.configure.enable_ssh_and_reprobe",
                           side_effect=lambda connection, **_kwargs: (connection, saved_state, True)) as enable:
            with self.assertRaises(AirportAlreadySavedError) as raised:
                run_configure_flow(self.configure_request(
                    Path(tmp) / ".env", mock.Mock(return_value=self.closed_ssh_state()), write_env=writer,
                    saved_airport_macs=frozenset({DEVICE_AIRPORT_MAC})))

        self.assertEqual(raised.exception.airport_mac, DEVICE_AIRPORT_MAC)
        enable.assert_called_once()
        writer.assert_not_called()

    def test_each_run_reads_the_identity_again_so_a_confirmed_run_can_stop(self) -> None:
        # The first run gets no ACP answer and stops to ask before SSH is turned
        # on; the confirmed run, with the same saved MACs, reads again.
        class AskedToConfirm(Exception):
            pass

        probe = mock.Mock(return_value=self.closed_ssh_state())
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp",
                           side_effect=[acp_reading(None), acp_reading(True)]) as read, \
                mock.patch("timecapsulesmb.services.configure.enable_ssh_and_reprobe",
                           side_effect=AskedToConfirm) as enable:
            request = self.configure_request(Path(tmp) / ".env", probe, write_env=mock.Mock(),
                                             saved_airport_macs=frozenset({DEVICE_AIRPORT_MAC}))
            with self.assertRaises(AskedToConfirm):
                run_configure_flow(request)
            with self.assertRaises(AirportAlreadySavedError):
                run_configure_flow(request)

        self.assertEqual(read.call_count, 2)
        enable.assert_called_once()
        probe.assert_called_once()

    def test_a_saved_devices_own_run_never_stops_at_its_own_mac(self) -> None:
        # Its expected MAC is among the saved ones; SSH names the device too.
        probe_state = self.make_probe_state()
        probe_state = ProbedDeviceState(
            probe_result=replace(probe_state.probe_result, airport_mac=DEVICE_AIRPORT_MAC),
            compatibility=probe_state.compatibility,
        )
        run = self.run_saved_profile_configure(acp_reading(True), LocateResult("not_found"), probe_state=probe_state,
                                               saved_airport_macs=frozenset({DEVICE_AIRPORT_MAC}))

        self.assertEqual(run.result.airport_mac, DEVICE_AIRPORT_MAC)
        run.writer.assert_called_once()

    def test_without_saved_macs_a_saved_airport_is_configured_as_before(self) -> None:
        probe_state = self.make_probe_state()
        probe_state = ProbedDeviceState(
            probe_result=replace(probe_state.probe_result, airport_mac=DEVICE_AIRPORT_MAC),
            compatibility=probe_state.compatibility,
        )
        run = self.run_unmatched_add(acp_reading(True), probe_state=probe_state, saved=frozenset())

        self.assertEqual(run.result.airport_mac, DEVICE_AIRPORT_MAC)
        run.writer.assert_called_once()

    QUIT_LISTING = "  107 1 15 S 0 select 0:00.32 sshd\ntcapsule-ps: end\n"
    RUNNING_LISTING = "  107 1 15 S 0 select 0:00.32 sshd\n  190 1 15 Sa 8 kqread 0:00.00 ACPd\ntcapsule-ps: end\n"

    def configure_with_listing(self, listing: str, *, airport_mac: str | None = None):
        """configure over SSH whose AirPort identity read gave this MAC (None:
        ACPd did not say), with these listings of the device's processes."""
        probe_state = self.make_probe_state()
        probe_state = ProbedDeviceState(
            probe_result=replace(probe_state.probe_result, airport_mac=airport_mac),
            compatibility=probe_state.compatibility,
        )
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=listing) as listed:
                try:
                    result = run_configure_flow(self.configure_request(env_path, mock.Mock(return_value=probe_state)))
                except ConfigureFlowError as exc:
                    result = exc
            written = env_path.read_text() if env_path.exists() else None
        return result, written, listed

    def test_a_device_whose_acpd_quit_is_not_saved_without_its_mac(self) -> None:
        # The MAC comes from ACPd: saving the profile without one would lose
        # the device's identity, and the device needs a restart first anyway.
        result, written, listed = self.configure_with_listing(self.QUIT_LISTING)
        self.assertIsInstance(result, ConfigureFlowError)
        self.assertEqual(result.code, "acpd_quit")
        self.assertTrue(str(result).startswith("Apple ACPd is broken: the AirPort service on this device has quit"))
        self.assertTrue(str(result).endswith("Its AirPort identity cannot be read."))
        self.assertIn("File sharing stays off", str(result))
        self.assertIsNone(written)
        self.assertEqual(listed.call_count, 2)

    def test_a_device_whose_acpd_quit_after_samba_started_says_sharing_may_work(self) -> None:
        serving = self.QUIT_LISTING.replace("tcapsule-ps: end", "  320 300 320 Ss 1 select 0:01.20 smbd\ntcapsule-ps: end")
        result, written, _listed = self.configure_with_listing(serving)
        self.assertIsInstance(result, ConfigureFlowError)
        self.assertEqual(result.code, "acpd_quit")
        self.assertIn("Sharing may work now", str(result))
        self.assertNotIn("File sharing stays off", str(result))
        self.assertTrue(str(result).endswith("Its AirPort identity cannot be read."))
        self.assertIsNone(written)

    def test_a_device_whose_acpd_left_the_identity_read_waiting_is_not_a_slow_one(self) -> None:
        waiting = AcpNoAnswer("acp -q syAP got no answer from the device's AirPort service within 30 seconds")
        probed = ProbedDeviceState(probe_result=ProbeResult(
            ssh_status=SshAccessStatus.TRANSPORT_FAILED, error=str(waiting), os_name="", os_release="", arch="",
            elf_endianness="unknown", failure=waiting), compatibility=None)
        for answers, code in ((False, "acpd_broken"), (True, "remote_error")):
            with self.subTest(answers=answers), tempfile.TemporaryDirectory() as tmp, \
                    mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=answers), \
                    mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.RUNNING_LISTING), \
                    self.assertRaises(ConfigureFlowError) as raised:
                run_configure_flow(self.configure_request(Path(tmp) / ".env", mock.Mock(return_value=probed)))
            self.assertEqual(raised.exception.code, code)

    def test_a_device_whose_acpd_runs_but_gave_no_mac_is_saved_without_one(self) -> None:
        for name, listing in (("running", self.RUNNING_LISTING), ("unread", "")):
            with self.subTest(listing=name):
                result, written, _listed = self.configure_with_listing(listing)
                self.assertNotIsInstance(result, ConfigureFlowError)
                self.assertIn("TC_AIRPORT_MAC=''", written)

    def test_a_device_that_gave_its_mac_is_not_listed(self) -> None:
        result, written, listed = self.configure_with_listing(self.QUIT_LISTING, airport_mac="02:00:00:00:00:10")
        self.assertNotIsInstance(result, ConfigureFlowError)
        self.assertIn("TC_AIRPORT_MAC=02:00:00:00:00:10", written)
        listed.assert_not_called()

    def test_the_router_toward_the_device_is_saved_for_later_silent_devices(self) -> None:
        # A later command whose device answers nothing compares this computer's
        # router with this one (checks.connection). None through a
        # router or when it cannot be read: an empty value, not an old one.
        import ipaddress

        from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
        from timecapsulesmb.transport.local import Router

        networks = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)
        for name, place, line in (
            ("same network", NetworkPlace(networks, (Router("en0", "10.0.0.1", "aa:00:00:00:00:01"),)),
             "TC_LAN_ROUTER_MAC=aa:00:00:00:00:01"),
            ("unreadable", NetworkPlace(networks, (Router("en0", "10.0.0.1", None),)), "TC_LAN_ROUTER_MAC=''"),
            ("no place", None, "TC_LAN_ROUTER_MAC=''"),
        ):
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.checks.network.read_network_place", return_value=place):
                result, written, _listed = self.configure_with_listing(self.RUNNING_LISTING, airport_mac="02:00:00:00:00:10")
                self.assertNotIsInstance(result, ConfigureFlowError)
                self.assertIn(line, written)

    def test_a_password_ssh_rejects_is_judged_by_what_acp_says_of_it(self) -> None:
        # ACP accepting it: the device may not have applied it, and
        # re-entering it would not help. ACP rejecting it: the password is
        # wrong. No ACP answer: only SSH rejected it. One read, and none when
        # the identity read at this address already answered.
        cases = ((True, "ssh_password_not_applied", SSH_PASSWORD_NOT_APPLIED_MESSAGE),
                 (False, "auth_failed", AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE),
                 (None, "auth_failed", SSH_PASSWORD_REJECTED_MESSAGE))
        for matches, code, message in cases:
            with self.subTest(matches=matches), tempfile.TemporaryDirectory() as tmp:
                compare = acp_password_answer(matches)
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare), \
                        self.assertRaises(ConfigureFlowError) as raised:
                    run_configure_flow(self.configure_request(
                        Path(tmp) / ".env", mock.Mock(return_value=self.make_auth_failed_probe_state())))
                self.assertEqual((raised.exception.code, str(raised.exception)), (code, message))
                self.assertEqual(compare.call_count, 1)
                self.assertFalse((Path(tmp) / ".env").exists())

    def run_after_enable_ssh_restart(self, acp: mock.Mock, **overrides: object):
        """configure against SSH that was off: the flow turns it on and
        restarts the device, and SSH then rejects the password. Returns the
        error and each save_without_authentication call's flag."""
        asked: list[bool] = []

        def save(_state: ProbedDeviceState, not_applied: bool) -> bool:
            asked.append(not_applied)
            return False

        probe = mock.Mock(return_value=self.closed_probe("[Errno 61] Connection refused"))
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", acp), \
                mock.patch.object(configure_service, "enable_ssh_and_reprobe",
                                  return_value=(self.make_connection(), self.make_auth_failed_probe_state(), True)) as enable, \
                self.assertRaises(ConfigureFlowError) as raised:
            run_configure_flow(self.configure_request(Path(tmp) / ".env", probe, **overrides),
                               hooks=ConfigureFlowHooks(save_without_authentication=save))
        enable.assert_called_once()
        return raised.exception, asked

    def test_after_its_own_restart_a_password_acp_accepts_is_not_called_unapplied(self) -> None:
        # The flow restarted the device to turn SSH on, which applies its
        # settings: SSH still rejecting a password ACP accepts is a plain SSH
        # rejection, not a request for another restart, and the save-anyway
        # question is not told the password only waits for a restart.
        error, asked = self.run_after_enable_ssh_restart(acp_password_answer(True))
        self.assertEqual((error.code, str(error), error.debug),
                         ("auth_failed", SSH_PASSWORD_REJECTED_MESSAGE, "SSH authentication failed."))
        self.assertEqual(asked, [False])

    def test_after_its_own_restart_the_password_is_read_again(self) -> None:
        # The identity read before the restart predates it: ACP is asked
        # again at the address SSH rejected the password.
        acp = acp_password_answer(False)
        with mock.patch.object(configure_service, "confirm_device_address",
                               return_value=("root@10.0.0.2", acp_reading(True))):
            error, asked = self.run_after_enable_ssh_restart(acp, expected_airport_mac=DEVICE_AIRPORT_MAC)
        acp.assert_called_once()
        self.assertEqual((error.code, str(error)), ("auth_failed", AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE))
        self.assertEqual(asked, [False])

    def test_a_user_other_than_root_is_named_without_asking_acp(self) -> None:
        # ACP ignores the SSH user, so its answer says nothing of an admin@
        # login: the error names the user and the root address.
        compare = acp_password_answer(True)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare), \
                self.assertRaises(ConfigureFlowError) as raised:
            run_configure_flow(self.configure_request(
                Path(tmp) / ".env", mock.Mock(return_value=self.make_auth_failed_probe_state()),
                host="admin@10.0.0.2"))
        compare.assert_not_called()
        self.assertEqual(raised.exception.code, "auth_failed")
        self.assertIn("for user admin", str(raised.exception))
        self.assertIn("change the address to root@10.0.0.2.", str(raised.exception))
        self.assertFalse((Path(tmp) / ".env").exists())

    def test_run_configure_flow_normalizes_ssh_authentication_failure(self) -> None:
        probe_state = self.make_auth_failed_probe_state()

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.device.probe.read_airport_acp", acp_password_answer(False)), \
                    self.assertRaises(ConfigureFlowError) as raised:
                run_configure_flow(
                    ConfigureFlowRequest(
                        existing={},
                        env_path=env_path,
                        host="root@10.0.0.2",
                        password="badpw",
                        ssh_opts="-o foo",
                        configure_id="config-id",
                        persist_password=True,
                        probe=mock.Mock(return_value=probe_state),
                    )
                )

        self.assertEqual(raised.exception.code, "auth_failed")
        self.assertEqual(str(raised.exception), AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE)
        self.assertEqual(raised.exception.debug, "SSH authentication failed.")
        self.assertFalse(env_path.exists())

    def test_run_configure_flow_reports_ssh_algorithm_failure_without_auth_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigureFlowError) as raised:
                run_configure_flow(
                    ConfigureFlowRequest(
                        existing={},
                        env_path=Path(tmp) / ".env",
                        host="root@10.0.0.2",
                        password="pw",
                        ssh_opts="-o foo",
                        configure_id="config-id",
                        persist_password=True,
                        probe=mock.Mock(return_value=self.make_ssh_algorithm_failed_probe_state()),
                    )
                )

        self.assertEqual(raised.exception.code, "ssh_compatibility_failed")
        self.assertIn("no matching MAC found", str(raised.exception))

    def test_run_configure_flow_preserves_local_client_failure_without_writing_config(self) -> None:
        for message in ("Upgrade OpenSSH on this computer.", "", None):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as tmp:
                env_path = Path(tmp) / ".env"
                env_path.write_text("original configuration")
                state = ProbedDeviceState(
                    probe_result=ProbeResult(
                        ssh_status=SshAccessStatus.CLIENT_FAILED,
                        error=message, os_name="", os_release="", arch="", elf_endianness="unknown",
                    ),
                    compatibility=None,
                )
                callbacks, stages, _logs, _debug, updates = self.callbacks()
                writer = mock.Mock()
                request = self.configure_request(env_path, mock.Mock(return_value=state), write_env=writer)
                with mock.patch("timecapsulesmb.services.configure.enable_ssh_and_reprobe") as enable:
                    with self.assertRaises(ConfigureFlowError) as raised:
                        run_configure_flow(request, callbacks=callbacks)
                self.assertEqual(raised.exception.code, "ssh_client_failed")
                self.assertEqual(str(raised.exception), message or "Local SSH client failed.")
                self.assertEqual(stages, ["ssh_probe"])
                self.assertIn({"ssh_final_reachable": True}, updates)
                writer.assert_not_called()
                enable.assert_not_called()
                self.assertEqual(env_path.read_text(), "original configuration")

    def test_run_configure_flow_reports_a_connection_this_mac_dropped_with_its_own_code(self) -> None:
        message = "This Mac dropped the connection before it reached the device. (ssh: ...)"
        probe_state = ProbedDeviceState(
            probe_result=ProbeResult(
                ssh_status=SshAccessStatus.LOCAL_NETWORK_FILTERED,
                error=message,
                os_name="",
                os_release="",
                arch="",
                elf_endianness="unknown",
            ),
            compatibility=None,
        )
        updates: list[dict[str, object]] = []
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with self.assertRaises(ConfigureFlowError) as raised:
                run_configure_flow(
                    ConfigureFlowRequest(
                        existing={},
                        env_path=env_path,
                        host="root@10.0.0.2",
                        password="pw",
                        ssh_opts="-o foo",
                        configure_id="config-id",
                        persist_password=True,
                        probe=mock.Mock(return_value=probe_state),
                    ),
                    callbacks=OperationCallbacks(update_fields=lambda **fields: updates.append(fields)),
                )
            self.assertFalse(env_path.exists())

        self.assertEqual(raised.exception.code, "local_network_filtered")
        self.assertEqual(str(raised.exception), message)
        self.assertIn({"ssh_final_reachable": True}, updates)

    def test_run_configure_flow_rejects_unsupported_compatible_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigureFlowError) as raised:
                run_configure_flow(
                    ConfigureFlowRequest(
                        existing={},
                        env_path=Path(tmp) / ".env",
                        host="root@10.0.0.2",
                        password="pw",
                        ssh_opts="-o foo",
                        configure_id="config-id",
                        persist_password=True,
                        probe=mock.Mock(return_value=self.make_unsupported_probe_state()),
                    )
                )

        self.assertEqual(raised.exception.code, "unsupported_device")

    def test_run_configure_flow_rejects_unsupported_selected_record_syap_before_ssh_or_acp(self) -> None:
        probe = mock.Mock(return_value=self.make_probe_state())
        callbacks, stages, _logs, debug_fields, _update_fields = self.callbacks()
        before_enable_ssh = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)) as enable_ssh:
                with self.assertRaises(ConfigureFlowError) as raised:
                    run_configure_flow(
                        self.configure_request(env_path, probe, selected_record=record_advertising_syap("115")),
                        callbacks=callbacks,
                        hooks=ConfigureFlowHooks(before_enable_ssh=before_enable_ssh),
                    )
            self.assertFalse(env_path.exists())

        self.assertEqual(raised.exception.code, "unsupported_device")
        self.assertIn("syAP 115", str(raised.exception))
        self.assertIn("AirPort Express is not supported", str(raised.exception))
        probe.assert_not_called()
        enable_ssh.assert_not_called()
        before_enable_ssh.assert_not_called()
        self.assertEqual(stages, ["check_device_model"])
        self.assertIn(
            {"configure_failure_reason": "unsupported_device"},
            debug_fields,
        )

    def test_run_configure_flow_continues_for_supported_or_unusable_selected_record_syap(self) -> None:
        for syap in ("119", None, "", "bad"):
            with self.subTest(syap=syap):
                probe = mock.Mock(return_value=self.make_probe_state())
                with tempfile.TemporaryDirectory() as tmp:
                    result = run_configure_flow(
                        self.configure_request(
                            Path(tmp) / ".env",
                            probe,
                            selected_record=record_advertising_syap(syap),
                            write_env=lambda _path, _values: None,
                        )
                    )
                probe.assert_called_once()
                self.assertEqual(result.identity.syap, "119")

    def test_run_configure_flow_rejects_airport_express_found_by_ssh_probe(self) -> None:
        written: list[Mapping[str, str]] = []
        callbacks, stages, _logs, debug_fields, _update_fields = self.callbacks()
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with self.assertRaises(ConfigureFlowError) as raised:
                run_configure_flow(
                    self.configure_request(
                        env_path,
                        mock.Mock(return_value=self.make_airport_express_probe_state()),
                        write_env=lambda _path, values: written.append(values),
                    ),
                    callbacks=callbacks,
                )
            self.assertFalse(env_path.exists())

        self.assertEqual(raised.exception.code, "unsupported_device")
        self.assertIn("ar7240 processor", str(raised.exception))
        self.assertEqual(written, [])
        self.assertEqual(stages, ["ssh_probe"])
        self.assertIn({"configure_failure_reason": "unsupported_device"}, debug_fields)

    def test_run_configure_flow_rejects_airport_express_after_enabling_ssh_without_syap(self) -> None:
        # No Bonjour syAP (a typed IP): ACP still enables SSH, then the probe stops it.
        probe = mock.Mock(side_effect=[self.make_ssh_closed_probe_state(), self.make_airport_express_probe_state()])
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with mock.patch("timecapsulesmb.services.configure.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)) as enable_ssh:
                with mock.patch("timecapsulesmb.services.reboot.reboot_device", return_value=None):
                    with self.assertRaises(ConfigureFlowError) as raised:
                        run_configure_flow(self.configure_request(env_path, probe))
            self.assertFalse(env_path.exists())

        self.assertEqual(raised.exception.code, "unsupported_device")
        self.assertIn("ar7240", str(raised.exception))
        enable_ssh.assert_called_once()
        self.assertEqual(probe.call_count, 2)


if __name__ == "__main__":
    unittest.main()
