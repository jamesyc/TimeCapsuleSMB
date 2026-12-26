from __future__ import annotations

import copy
import ipaddress
import itertools
import json
import signal
import re
import sys
import socket
import struct
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

import subprocess

from timecapsulesmb.checks.bonjour import (
    AfpExpectation,
    BonjourExpectedIdentity,
    DOCTOR_SERVICE_TYPES,
    build_expected_smb_instance,
    build_bonjour_expected_identity,
    check_bonjour_host_ip,
    check_smb_instance,
    check_smb_service_target,
    discover_smb_services_detailed,
    resolve_expected_smb_record,
    resolve_smb_instance,
    resolve_smb_service_target,
    select_resolved_smb_record,
    select_resolved_smb_record_by_ip,
    select_smb_instance,
)
from timecapsulesmb.checks.doctor import run_doctor_checks
from timecapsulesmb.checks.doctor_steps import _add_bonjour_results, _terminal_app_hint, check_xattr_tdb_persistence
from timecapsulesmb.checks.doctor_debug import _data_disk_unresponsive_result
from timecapsulesmb.checks.doctor_state import DoctorSink, ProcessSnapshotState
from timecapsulesmb.checks import doctor_steps as doctor_steps_module
from timecapsulesmb.checks.doctor_steps import (
    _add_admin_password_result,
    DEVICE_SMB_PASSED,
    DOCTOR_CODE_HOSTNAME_UNMAPPED,
    DOCTOR_STARTUP_WINDOW_SECONDS,
    DOCTOR_CODE_DEBUG_LOGGING_ON,
    DOCTOR_CODE_DISK_INFO,
    DOCTOR_CODE_DISK_INFO_UNAVAILABLE,
    DOCTOR_CODE_DISK_SMART_FAILING,
    _decimal_size,
    _disk_health_result,
    _doctor_check_device_compatibility,
    _doctor_check_disk_health,
    _doctor_check_diskd_rpc,
    _doctor_check_runtime_naming_identity,
    _doctor_check_usb_printer,
    DOCTOR_CODE_PAYLOAD_MISSING_FROM_DISK,
    _doctor_device_blocks,
    NATIVE_NBNS_NOT_READY,
    NATIVE_NBNS_OFF,
    NATIVE_NBNS_READY,
    NATIVE_NBNS_STILL_STARTING,
)
from timecapsulesmb.checks.home import HomeNetwork
from timecapsulesmb.checks.internal_disk import DISK_NOT_MOUNTING_MESSAGE, DOCTOR_CODE_DISK_NOT_MOUNTING, InternalDiskCheck
from timecapsulesmb.checks.local_tools import check_required_local_tools
from timecapsulesmb.install_validation import validate_ssh_askpass
from timecapsulesmb.checks.doctor_steps import BONJOUR_OFF_LINK_CODE, DOCTOR_CODE_CLIENT_ON_UNSHARED_NETWORK
from tests.test_client_network import router_plan
from tests.reboot_support import acp_password_answer, acp_reading
from timecapsulesmb.checks.models import CheckResult
from timecapsulesmb.services.doctor import doctor_finished_fields, doctor_report
from timecapsulesmb.checks.connection import CLI_NO_ROUTE_CHECKS, check_ssh_login
from timecapsulesmb.checks.network import LocalInterfaceNetwork, check_smb_port
from timecapsulesmb.core.net import RouteSelection
from timecapsulesmb.checks.nbns import (
    NBNS_NEGATIVE_RESPONSE_CODE,
    NBNS_OFF_SUBNET_CODE,
    NBNS_NOT_SERVED_CODE,
    NBNS_QUERY_TIMEOUT_CODE,
    NbnsResponse,
    apple_nbns_client_on_subnet,
    build_nbns_query,
    check_nbns_name_resolution,
    parse_nbns_response,
)
from timecapsulesmb.checks.smb import (
    SmbClientTarget,
    check_authenticated_smb_file_ops_detailed,
    check_authenticated_smb_listing,
    parse_smbclient_disk_shares,
)
from timecapsulesmb.checks.smb_targets import doctor_smb_servers
from tests.fixtures.smb_clients import SMBCLIENT_PATH, apple_client_here, smbclient_here
from timecapsulesmb.core.config import AppConfig
from timecapsulesmb.core.runtime_settings import COMPARED_FLASH_KEYS, ManagedSettings, SettingsSource, managed_flash_values
from timecapsulesmb.core.install import APP_CLIENT
from timecapsulesmb.core.release import CLI_VERSION_CODE, RELEASE_TAG
from timecapsulesmb.device.compat import (
    DeviceCompatibility,
    classify_device_compatibility,
    compatibility_from_probe_result,
)
from timecapsulesmb.device.migration_jobs import MigrationActivity, MigrationProgress, RunningMigration
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.diskd import DiskdHandoff
from timecapsulesmb.device.disk_errors import DISK_FAILING_WAY_OUT, disk_failing_message
from timecapsulesmb.device.probe import (
    lock_waiters_command,
    ListenerWait,
    DISK_PAYLOAD_PROBLEMS,
    DISK_PAYLOAD_DAMAGED,
    DISK_PAYLOAD_UNREADABLE,
    RSYNC_UNREADABLE,
    FILE_LOCKS_DISK_TDBS,
    FILE_LOCKS_RAM_TDBS,
    FOREIGN_WCIFSND_RUNNING,
    NATIVE_NBNS_OFF_DETAIL,
    AirportAcpReading,
    DeviceInterfaceIpv4,
    DeviceIpv4Entry,
    DeviceIpv4SubnetsProbeResult,
    DeviceNetworksProbeResult,
    UsbPrinterProbeResult,
    ipv4_address_kind,
    link_plan_ipv4_kinds,
    parse_ifconfig_interface_ipv4,
    parse_ifconfig_ipv4_entries,
    parse_ifconfig_networks,
    probe_device_networks_conn,
    DeviceHostnameProbeResult,
    DeployedVersionProbeResult,
    FLASH_RUNTIME_CONFIG,
    MDNS_REGISTRATIONS_DEGRADED,
    MDNS_REGISTRATIONS_STILL_STARTING,
    ManagerStartupAgeProbeResult,
    probe_manager_startup_age_conn,
    ProbedDeviceState,
    ProbeResult,
    ProbeStepResult,
    ReadinessProbeResult,
    RUNTIME_RAM_ROOT,
    RUNTIME_SMB_CONF,
    RuntimeNamingIdentityProbeResult,
    SshAccessStatus,
    _parse_link_plan,
)
from timecapsulesmb.device.acpd import APPLE_ACPD_BROKEN_CODE, AcpdProblem
from timecapsulesmb.device.wipe import EraseLog, GptVerdict, InMemoryCheck
from timecapsulesmb.device.storage import (
    MaStDiskSnapshot,
    MaStPartitionSnapshot,
    PayloadCopies,
)
from tests import disk_lists
from tests.acp_replies import acp_key, acp_ran, failed_get, plist
from timecapsulesmb.discovery.models import _merge_snapshots
from timecapsulesmb.discovery.bonjour import (
    BonjourDiscoveryDiagnostics,
    BonjourDiscoverySnapshot,
    BonjourResolvedService,
    BonjourServiceInstance,
)
from timecapsulesmb.transport.errors import (
    SshAlgorithmNegotiationError,
    SshAuthenticationError,
    SshCannotForkError,
    SshClientConfigError,
    SshClientCrashedError,
    SshClientError,
    SshConnectionLostError,
    SshLocalNetworkFilteredError,
    SshNetworkError,
    TransportError,
)
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection, SshError, parse_ssh_client_diagnostics
from timecapsulesmb.device import probe as device_probe
from timecapsulesmb.device.acpd import RestartVerdict
from tests.release_world import Release, ReleaseWorld


DEFAULT_SMB_PORT_CHECK = object()
IDLE_PROCESSES = ProcessSnapshotState(snapshot=disk_lists.IDLE_PS)
# The device the Doctor harness talks to: bridge0 on 10.0.0.0/24.
SAME_SUBNET_DEVICE_PROBE = DeviceIpv4SubnetsProbeResult(
    (DeviceIpv4Entry("bridge0", "10.0.0.2", "255.255.255.0", "10.0.0.255"),)
)
# This computer in the Doctor harness: on the device's network.
# transport.local.connect_error_text of a connect this Mac refused itself.
TURNED_DOWN = "[Errno 65] No route to host, without looking for the device"
SAME_NETWORK_LOCAL_NETWORKS = (LocalInterfaceNetwork("en0", "10.0.0.50", ipaddress.ip_network("10.0.0.0/24")),)


def device_networks_probe(ipv4_probe) -> mock.Mock:
    """A probe_device_networks_conn mock built on an IPv4-subnet probe mock."""
    def probe(connection):
        result = ipv4_probe(connection)
        if isinstance(result, DeviceNetworksProbeResult):
            return result
        networks = tuple(dict.fromkeys(entry.network for entry in result.entries))
        return DeviceNetworksProbeResult(result.entries, networks, result.error)

    return mock.Mock(side_effect=probe)
REAL_SMB_PORT_CHECK = object()
DEFAULT_ACTIVE_SMB_CONF = """[global]
    netbios name = TimeCapsule
    xattr_tdb:file = /Volumes/dk2/.samba4/private/xattr.tdb
[Data]
    path = /Volumes/dk2/ShareRoot
"""


def _nbns_owner_name(name: str) -> bytes:
    """Full (uncompressed) first-level encoded NetBIOS owner name, suffix 0x20."""
    raw = (name.upper()[:15].ljust(15) + "\x20").encode("latin-1")
    return b"\x20" + bytes(ord("A") + (c >> 4) if i % 2 == 0 else ord("A") + (c & 15)
                           for c in raw for i in range(2)) + b"\x00"



class FakeClock:
    """Doctor's clock (doctor_steps._clock) for tests: only sleeps and
    simulated work move it. With `delegate_sleep`, sleeps also go through
    time.sleep, which older tests patch and count."""

    def __init__(self, start: float = 1000.0, *, delegate_sleep: bool = False) -> None:
        self.start = self.now = start
        self.delegate_sleep = delegate_sleep
        self.sleeps: list[float] = []
        self.mdns_at: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.delegate_sleep:
            time.sleep(seconds)

    def advance(self, seconds: float) -> None:
        self.now += seconds

class CheckTests(unittest.TestCase):
    def smb_listing_result(self, server: str = "timecapsulesamba4.local", disk_shares: list[str] | None = None) -> CheckResult:
        return CheckResult("PASS", "listing ok", {"server": server, "disk_shares": ["Data"] if disk_shares is None else disk_shares})

    def dual_stack_discovery(
        self,
        ipv4: str | tuple[str, ...] = "10.0.0.2",
        ipv6: str = "fd00::2",
    ) -> mock.Mock:
        instance = BonjourServiceInstance(
            "_smb._tcp.local.", "Time Capsule Samba 4", "Time Capsule Samba 4._smb._tcp.local.",
        )
        snapshots = [
            BonjourDiscoverySnapshot([instance], [BonjourResolvedService(
                instance.name, "timecapsulesamba4.local", instance.service_type, port=445,
                ipv4=[ipv4] if isinstance(ipv4, str) else list(ipv4),
            )]),
            BonjourDiscoverySnapshot([instance], [BonjourResolvedService(
                instance.name, "timecapsulesamba4.local", instance.service_type, port=445, ipv6=[ipv6],
            )]),
        ]
        from timecapsulesmb.discovery.models import _merge_snapshots
        return mock.Mock(return_value=(_merge_snapshots(snapshots), None, None))

    def doctor_config(self, values: dict[str, str], *, exists: bool = True) -> AppConfig:
        return AppConfig.from_values(
            values,
            path=REPO_ROOT / ".env",
            exists=exists,
            file_values=values if exists else {},
        )

    def valid_doctor_values(self, **overrides: str) -> dict[str, str]:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        values.update(overrides)
        return values

    def runtime_identity_from_values(self, values: dict[str, str] | None = None) -> RuntimeNamingIdentityProbeResult:
        resolved = values or self.valid_doctor_values()
        return RuntimeNamingIdentityProbeResult(
            system_name=resolved.get("TC_MDNS_INSTANCE_NAME") or "Time Capsule Samba 4",
            hostname=resolved.get("TC_MDNS_HOST_LABEL") or "timecapsulesamba4",
            mdns_instance_name=resolved.get("TC_MDNS_INSTANCE_NAME") or "Time Capsule Samba 4",
            mdns_host_label=resolved.get("TC_MDNS_HOST_LABEL") or "timecapsulesamba4",
            netbios_name=resolved.get("TC_NETBIOS_NAME") or "TimeCapsule",
            detail="ok",
        )

    def run_ssh_with_active_smb_conf(
        self,
        *,
        active_smb_conf: str = DEFAULT_ACTIVE_SMB_CONF,
        other_stdout: str = "",
        returncode: int = 0,
    ):
        def fake_run_ssh(_connection: SshConnection, remote_cmd: str, **_kwargs: object):
            if RUNTIME_SMB_CONF in remote_cmd:
                return mock.Mock(returncode=0, stdout=active_smb_conf)
            return mock.Mock(returncode=returncode, stdout=other_stdout)

        return fake_run_ssh

    def run_doctor_with_mocks(
        self,
        values: dict[str, str] | None = None,
        *,
        exists: bool = True,
        local_tools=None,
        artifacts=None,
        ssh_login=None,
        smb_port=DEFAULT_SMB_PORT_CHECK,
        smb_instance=None,
        smb_listing=None,
        smb_file_ops=None,
        run_ssh_stdout: str = "",
        run_ssh_returncode: int = 0,
        run_ssh_side_effect=None,
        read_active_smb_conf: str | None = None,
        xattr_result=None,
        smbd_probe=None,
        mdns_probe=None,
        connection=None,
        device_reading=None,
        skip_ssh: bool = False,
        skip_bonjour: bool = False,
        skip_smb: bool = False,
        debug_fields=None,
        on_result=None,
        on_stage=None,
        clock: FakeClock | None = None,
        runtime_naming_identity: RuntimeNamingIdentityProbeResult | None = None,
        deployed_config_present: bool = True,
        migration_activity: MigrationActivity | Exception | None = None,
        legacy_databases: tuple[str, ...] = (),
        deployed_version: DeployedVersionProbeResult | None = None,
        runtime_ram_root_present: bool = True,
        client_source: str | None = None,
        device_subnets_probe: DeviceIpv4SubnetsProbeResult = SAME_SUBNET_DEVICE_PROBE,
        local_networks=SAME_NETWORK_LOCAL_NETWORKS,
        extra_patches: dict[str, object] | None = None,
        real_device_smb: bool = False,
        local_network_permission: str | None = None,
        settings_source: SettingsSource = SettingsSource.env(),
        recheck_cached_txt=None,
    ):
        resolved_values = values or self.valid_doctor_values()
        mocks = SimpleNamespace()
        with ExitStack() as stack:
            if device_reading is not None and device_reading.error and not isinstance(device_probe.read_airport_acp, mock.Mock):
                # A device that left the first read unanswered leaves the next
                # one too, unless the test says what it does.
                stack.enter_context(mock.patch("timecapsulesmb.device.probe.read_airport_acp", return_value=device_reading))
            # A startup window is waited out on this clock, never in real time.
            mocks.clock = clock or FakeClock(delegate_sleep=True)
            stack.enter_context(mock.patch("timecapsulesmb.checks.doctor_steps._clock", mocks.clock))
            mocks.check_nbns_name_resolution = stack.enter_context(mock.patch(
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution",
                return_value=CheckResult("PASS", "native NBNS resolved"),
            ))
            mocks.check_required_local_tools = stack.enter_context(
                mock.patch("timecapsulesmb.checks.doctor_steps.check_required_local_tools", return_value=[] if local_tools is None else local_tools)
            )
            mocks.check_required_artifacts = stack.enter_context(
                mock.patch("timecapsulesmb.checks.doctor_steps.check_required_artifacts", return_value=[] if artifacts is None else artifacts)
            )
            # This Mac's own nsmb.conf stays out of doctor-flow cases.
            mocks.check_nsmb_conf = stack.enter_context(
                mock.patch("timecapsulesmb.checks.doctor_steps.check_nsmb_conf", return_value=([], None))
            )
            if ssh_login is not None:
                mocks.check_ssh_login = stack.enter_context(mock.patch("timecapsulesmb.checks.doctor_steps.check_ssh_login", return_value=ssh_login))
            if smb_port is DEFAULT_SMB_PORT_CHECK:
                mocks.check_smb_port = stack.enter_context(
                    mock.patch(
                        "timecapsulesmb.checks.doctor_steps.check_smb_port",
                        return_value=CheckResult("PASS", "SMB reachable at 10.0.0.2:445"),
                    )
                )
            elif smb_port is not REAL_SMB_PORT_CHECK:
                mocks.check_smb_port = stack.enter_context(mock.patch("timecapsulesmb.checks.doctor_steps.check_smb_port", return_value=smb_port))
            if smb_instance is not None:
                mocks.check_smb_instance = stack.enter_context(mock.patch("timecapsulesmb.checks.doctor_steps.check_smb_instance", return_value=smb_instance))
            if smb_listing is not None:
                mocks.check_authenticated_smb_listing = stack.enter_context(
                    mock.patch("timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing", return_value=smb_listing)
                )
            if smb_file_ops is not None:
                mocks.check_authenticated_smb_file_ops_detailed = stack.enter_context(
                    mock.patch("timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed", return_value=smb_file_ops)
                )
            # The device's own SMB check reaches smbd through an SSH tunnel.
            # Cases about this computer's LAN checks leave it out, so their
            # smbclient mocks serve only the LAN listing.
            # These cases describe smbclient's messages on every host; Apple's
            # client has its own tests. smbclient is on this computer unless a
            # case says otherwise (CI's may lack it).
            if "timecapsulesmb.checks.smb.local_smb_client" not in (extra_patches or {}):
                stack.enter_context(
                    mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here())
                )
            if not real_device_smb:
                mocks.device_smb = stack.enter_context(mock.patch(
                    "timecapsulesmb.checks.doctor_steps._add_tunneled_authenticated_smb_results",
                    return_value=DEVICE_SMB_PASSED,
                ))
            if "timecapsulesmb.checks.doctor_steps.ssh_local_forward" not in (extra_patches or {}):
                mocks.ssh_local_forward = stack.enter_context(
                    mock.patch(
                        "timecapsulesmb.checks.doctor_steps.ssh_local_forward",
                        return_value=nullcontext(("127.0.0.1", 2445)),
                    )
                )
            if run_ssh_side_effect is not None:
                mocks.run_ssh = stack.enter_context(mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=run_ssh_side_effect))
            else:
                mocks.run_ssh = stack.enter_context(
                    mock.patch(
                        "timecapsulesmb.device.probe.run_ssh",
                        return_value=mock.Mock(returncode=run_ssh_returncode, stdout=run_ssh_stdout),
                    )
                )
            mocks.read_active_smb_conf_conn = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.checks.doctor_steps.read_active_smb_conf_conn",
                    return_value=DEFAULT_ACTIVE_SMB_CONF if read_active_smb_conf is None else read_active_smb_conf,
                )
            )
            if xattr_result is not None:
                mocks.check_xattr_tdb_persistence = stack.enter_context(
                    mock.patch("timecapsulesmb.checks.doctor_steps.check_xattr_tdb_persistence", return_value=xattr_result)
                )
            if smbd_probe is not None:
                mocks.probe_managed_smbd_conn = stack.enter_context(
                    mock.patch("timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn", return_value=smbd_probe)
                )
            if mdns_probe is not None:
                mocks.probe_managed_mdns_conn = stack.enter_context(
                    mock.patch("timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn", return_value=mdns_probe)
                )
            mocks.probe_remote_runtime_naming_identity_conn = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.checks.doctor_steps.probe_remote_runtime_naming_identity_conn",
                    return_value=runtime_naming_identity or self.runtime_identity_from_values(resolved_values),
                )
            )
            mocks.probe_migration_activity = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.checks.doctor_steps.probe_migration_activity",
                    **({"side_effect": migration_activity} if isinstance(migration_activity, Exception)
                       else {"return_value": migration_activity or MigrationActivity(())}),
                )
            )
            mocks.find_legacy_databases = stack.enter_context(mock.patch(
                "timecapsulesmb.checks.doctor_steps.find_legacy_databases", return_value=legacy_databases))
            mocks.flash_runtime_config_present_conn = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.checks.doctor_steps.flash_runtime_config_present_conn",
                    return_value=deployed_config_present,
                )
            )
            mocks.read_deployed_version_conn = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.checks.doctor_steps.read_deployed_version_conn",
                    return_value=deployed_version or DeployedVersionProbeResult(RELEASE_TAG, CLI_VERSION_CODE, "ok"),
                )
            )
            mocks.runtime_ram_root_present_conn = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.checks.doctor_steps.runtime_ram_root_present_conn",
                    return_value=runtime_ram_root_present,
                )
            )
            mocks.select_route_to_address = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.checks.doctor_steps.select_route_to_address",
                    return_value=RouteSelection("unknown") if client_source is None else RouteSelection("available", source=client_source),
                )
            )
            mocks.probe_device_networks_conn = stack.enter_context(
                mock.patch(
                    "timecapsulesmb.checks.doctor_steps.probe_device_networks_conn",
                    device_networks_probe(mock.Mock(return_value=device_subnets_probe)),
                )
            )
            mocks.local_interface_networks = stack.enter_context(
                mock.patch("timecapsulesmb.checks.doctor_steps.local_interface_networks", return_value=local_networks)
            )
            mocks.local_lan_networks = stack.enter_context(
                mock.patch("timecapsulesmb.checks.doctor_steps.local_lan_networks", return_value=local_networks)
            )
            # Most Doctor cases supply Bonjour records and do not exercise DNS.
            # Keep those cases independent of the host's .local resolver while
            # DNS-specific cases still exercise their patched getaddrinfo calls.
            if "timecapsulesmb.core.net.socket.getaddrinfo" not in (extra_patches or {}):
                mocks.resolve_host_ips = stack.enter_context(
                    mock.patch("timecapsulesmb.checks.doctor_steps.resolve_host_ips", return_value=())
                )
                mocks.resolve_bonjour_host_ips = stack.enter_context(
                    mock.patch("timecapsulesmb.checks.bonjour.resolve_host_ips", return_value=())
                )
                mocks.resolve_network_host_ips = stack.enter_context(
                    mock.patch("timecapsulesmb.checks.network.resolve_host_ips", return_value=())
                )
            # Never ask the real mDNSResponder to re-check a record.
            mocks.recheck_cached_txt = stack.enter_context(mock.patch(
                "timecapsulesmb.checks.doctor_steps.BonjourQuery.recheck_cached_txt",
                recheck_cached_txt or mock.Mock(return_value=None),
            ))
            if "timecapsulesmb.checks.doctor_steps.read_process_snapshot_conn" not in (extra_patches or {}):
                stack.enter_context(mock.patch(
                    "timecapsulesmb.checks.doctor_steps.read_process_snapshot_conn", return_value=disk_lists.IDLE_PS))
            for index, (target, replacement) in enumerate((extra_patches or {}).items()):
                setattr(mocks, f"extra_{index}", stack.enter_context(mock.patch(target, replacement)))

            results, fatal = run_doctor_checks(
                self.doctor_config(resolved_values, exists=exists),
                repo_root=REPO_ROOT,
                connection=connection,
                device_reading=device_reading,
                skip_ssh=skip_ssh,
                skip_bonjour=skip_bonjour,
                skip_smb=skip_smb,
                local_network_permission=local_network_permission,
                settings_source=settings_source,
                on_result=on_result,
                on_stage=on_stage,
                debug_fields=debug_fields,
            )

        return SimpleNamespace(results=results, fatal=fatal, mocks=mocks)

    def setUp(self) -> None:
        self._exit_stack = ExitStack()
        # These cases cover smbclient, the client doctor uses off macOS, on
        # every host; Apple's client is tested in test_smb_macos.py.
        self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here())
        )
        # Every doctor run here waits on a fake clock, never in real time;
        # run_doctor_with_mocks swaps in its own per run.
        self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.checks.doctor_steps._clock", FakeClock(delegate_sleep=True))
        )
        default_bonjour_instance = BonjourServiceInstance(
            service_type="_smb._tcp.local.",
            name="Time Capsule Samba 4",
            fullname="Time Capsule Samba 4._smb._tcp.local.",
        )
        default_adisk_instance = BonjourServiceInstance(
            service_type="_adisk._tcp.local.",
            name="Time Capsule Samba 4",
            fullname="Time Capsule Samba 4._adisk._tcp.local.",
        )
        default_bonjour_record = BonjourResolvedService(
            name="Time Capsule Samba 4",
            hostname="timecapsulesamba4.local",
            service_type="_smb._tcp.local.",
            port=445,
            ipv4=["10.0.0.2"],
        )
        default_adisk_record = BonjourResolvedService(
            name="Time Capsule Samba 4",
            hostname="timecapsulesamba4.local",
            service_type="_adisk._tcp.local.",
            port=9,
            ipv4=["10.0.0.2"],
            properties={
                "sys": "waMA=80:EA:96:E6:58:68,adVF=0x1010",
                "adVF": "0x1010",
                "dk2": "adVF=0x82,adVN=Data,adVU=12345678-1234-1234-1234-123456789012",
            },
        )
        default_bonjour_snapshot = BonjourDiscoverySnapshot(
            instances=[default_bonjour_instance, default_adisk_instance],
            resolved=[default_bonjour_record, default_adisk_record],
        )
        default_bonjour_diagnostics = BonjourDiscoveryDiagnostics(
            service="_smb",
            service_types=["_smb._tcp.local.", "_adisk._tcp.local."],
            timeout_sec=6.0,
            elapsed_sec=6.0,
            ip_version="V4Only",
            instance_count=2,
            resolved_count=2,
            pending_count=0,
            service_added_count=1,
            service_updated_count=0,
            resolve_attempt_count=1,
            resolve_success_count=1,
            resolve_error_count=0,
            instances=[default_bonjour_instance, default_adisk_instance],
            resolved=[default_bonjour_record, default_adisk_record],
        )
        self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed",
                return_value=(default_bonjour_snapshot, None, default_bonjour_diagnostics),
            )
        )
        self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.checks.doctor_steps.resolve_smb_instance",
                return_value=(default_bonjour_record, None),
            )
        )
        self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.checks.doctor_steps.probe_connection_state",
                return_value=mock.Mock(
                    probe_result=mock.Mock(
                        ssh_authenticated=True,
                        error=None,
                        os_name="NetBSD",
                        os_release="6.0",
                        arch="earmv4",
                        elf_endianness="little",
                    ),
                    compatibility=DeviceCompatibility(
                        os_name="NetBSD",
                        os_release="6.0",
                        arch="earmv4",
                        elf_endianness="little",
                        payload_family="netbsd6_samba4",
                        device_generation="gen5",
                        supported=True,
                        reason_code="supported_netbsd6",
                    ),
                ),
            )
        )
        self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.checks.doctor_steps.read_deployed_version_conn",
                return_value=DeployedVersionProbeResult(RELEASE_TAG, CLI_VERSION_CODE, "ok"),
            )
        )
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.checks.doctor_steps.flash_runtime_config_present_conn", return_value=True))
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.checks.doctor_steps.runtime_ram_root_present_conn", return_value=True))
        # ACPd routes diskd's RPCs (the diskd guard kept its names).
        self._diskd_rpc_probe = self._exit_stack.enter_context(
            mock.patch("timecapsulesmb.checks.doctor_steps.diskd_rpc_status_conn", return_value="answered")
        )
        # MaSt lists no disks unless a case gives it some.
        self._mast_read = mock.Mock(return_value=acp_ran(disk_lists.mast_text()))

        def acp(connection, command, **kwargs):
            if acp_key(command) == "MaSt":
                return self._mast_read(connection, command, **kwargs)
            self.assertEqual(acp_key(command), "prni")
            return acp_ran(plist({"printers": []}))
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.device.command.run_ssh", side_effect=acp))
        # A device that did not tell its model: an empty list alone would say
        # the internal disk is missing.
        self._exit_stack.enter_context(mock.patch(
            "timecapsulesmb.device.disk_state.probe_remote_airport_identity_conn",
            return_value=mock.Mock(model=None, syap=None)))
        self._exit_stack.enter_context(mock.patch(
            "timecapsulesmb.checks.internal_disk.read_payload_copies_conn", return_value=PayloadCopies()))
        # The list read for the kernel's disk errors, and again after the
        # startup wait: no answer.
        for module in ("doctor", "doctor_steps"):
            self._exit_stack.enter_context(mock.patch(
                f"timecapsulesmb.checks.{module}.read_disk_inventory_conn", return_value=None))
        # The manager's log shows no erase unless a case gives it one.
        self._erase_log = self._exit_stack.enter_context(mock.patch(
            "timecapsulesmb.checks.doctor_steps.read_in_memory_volumes_conn", return_value=InMemoryCheck(EraseLog()),
        ))
        # A healthy device: the hostname is set and mapped for Samba.
        self._device_hostname_probe = self._exit_stack.enter_context(mock.patch(
            "timecapsulesmb.checks.doctor_steps.probe_device_hostname_conn",
            return_value=DeviceHostnameProbeResult(
                "timecapsulesamba4", ("127.0.0.1\ttimecapsulesamba4 timecapsulesamba4.local",)
            ),
        ))
        self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.checks.doctor_steps.probe_remote_runtime_naming_identity_conn",
                return_value=self.runtime_identity_from_values(),
            )
        )
        self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn",
                return_value=mock.Mock(
                    ready=True,
                    detail="managed smbd ready",
                    lines=(
                        "PASS:managed runtime smb.conf present",
                        "PASS:managed smbd parent process is running",
                "PASS:smbd owns IPv4 and IPv6 wildcard TCP 445 listeners",
                    ),
                ),
            )
        )
        self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn",
                return_value=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            )
        )
        self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.checks.doctor_steps.probe_managed_rsync_conn",
                return_value=mock.Mock(
                    ready=True,
                    detail="managed rsync disabled",
                    lines=(
                        "PASS:persistent rsync binary is executable",
                        "PASS:persistent rsync config is present",
                        "SKIP:rsync daemon is disabled and not running",
                    ),
                ),
            )
        )
        self._exit_stack.enter_context(
            mock.patch(
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip",
                return_value=mock.Mock(
                    status="PASS",
                    message="resolved Bonjour host timecapsulesamba4.local to 10.0.0.2 from service record",
                ),
            )
        )
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.discovery.bonjour.command_exists", return_value=False))
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.checks.doctor_steps.resolve_host_ips", return_value=()))
        self._exit_stack.enter_context(mock.patch(
            "timecapsulesmb.checks.doctor_steps.resolve_smb_instance",
            side_effect=lambda instance, missing_message=None, **kwargs: (None, CheckResult(
                "FAIL", missing_message or f"discovered _smb._tcp instance {instance.name!r} but could not resolve service target")),
        ))
        # Doctor compares the device's networks with this computer's; keep tests
        # independent of the machine running them.
        self._exit_stack.enter_context(mock.patch(
            "timecapsulesmb.checks.doctor_steps.local_interface_networks", return_value=SAME_NETWORK_LOCAL_NETWORKS,
        ))
        # Direct doctor calls also check routes before their mocked SMB probe;
        # an offline runner must not reject those fixture addresses first.
        self._exit_stack.enter_context(mock.patch(
            "timecapsulesmb.checks.doctor_steps.select_route_to_address", return_value=RouteSelection("unknown"),
        ))
        self._exit_stack.enter_context(mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=mock.Mock(stdout=DEFAULT_ACTIVE_SMB_CONF)))

    def tearDown(self) -> None:
        self._exit_stack.close()

    def test_run_doctor_checks_stops_invalid_config_before_remote_checks(self) -> None:
        ssh_login = mock.Mock()
        managed_smbd = mock.Mock()
        smb_port = mock.Mock()
        bonjour = mock.Mock()
        smb_listing = mock.Mock()

        with mock.patch("timecapsulesmb.checks.doctor_steps.check_ssh_login", ssh_login):
            with mock.patch("timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn", managed_smbd):
                with mock.patch("timecapsulesmb.checks.doctor_steps.check_smb_port", smb_port):
                    with mock.patch("timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed", bonjour):
                        with mock.patch("timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing", smb_listing):
                            results, fatal = run_doctor_checks(
                                self.doctor_config(self.valid_doctor_values(), exists=False),
                                repo_root=REPO_ROOT,
                            )

        self.assertTrue(fatal)
        self.assertEqual(results[0].status, "FAIL")
        self.assertIn("missing required configuration file", results[0].message)
        ssh_login.assert_not_called()
        managed_smbd.assert_not_called()
        smb_port.assert_not_called()
        bonjour.assert_not_called()
        smb_listing.assert_not_called()

    def test_run_doctor_checks_passes_when_deployed_version_matches_current_cli(self) -> None:
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_bonjour=True,
            skip_smb=True,
        )

        self.assertTrue(
            any(
                result.status == "PASS" and result.message == f"deployed version matches current release {RELEASE_TAG}"
                for result in run.results
            )
        )

    def test_run_doctor_checks_passes_when_deployed_config_exists(self) -> None:
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_bonjour=True,
            skip_smb=True,
        )

        self.assertTrue(
            any(
                result.status == "PASS" and result.message == f"deployed payload config {FLASH_RUNTIME_CONFIG} exists"
                for result in run.results
            )
        )

    def test_run_doctor_checks_reports_device_samba_version_pass_after_smbd_check(self) -> None:
        smbd_probe = mock.Mock(
            ready=True,
            detail="managed smbd ready",
            lines=(
                "PASS:managed runtime smbd binary present",
                "PASS:smbd owns IPv4 and IPv6 wildcard TCP 445 listeners",
                "PASS:device Samba version: 4.24.3",
            ),
        )
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smbd_probe=smbd_probe,
            skip_bonjour=True,
            skip_smb=True,
        )

        version_result = next(result for result in run.results if result.message == "device Samba version: 4.24.3")
        smbd_result = next(result for result in run.results if result.message == "smbd owns IPv4 and IPv6 wildcard TCP 445 listeners")
        self.assertEqual(version_result.status, "PASS")
        self.assertEqual(version_result.details, {})
        self.assertLess(run.results.index(smbd_result), run.results.index(version_result))

    def test_run_doctor_checks_reports_device_samba_version_failure(self) -> None:
        smbd_probe = mock.Mock(
            ready=False,
            detail="device Samba version unavailable (exit code 1)",
            lines=(
                "PASS:managed runtime smbd binary present",
                "PASS:smbd owns IPv4 and IPv6 wildcard TCP 445 listeners",
                "FAIL:device Samba version unavailable (exit code 1)",
            ),
        )
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smbd_probe=smbd_probe,
            skip_bonjour=True,
            skip_smb=True,
        )

        self.assertTrue(run.fatal)
        self.assertTrue(
            any(result.status == "FAIL" and result.message == "device Samba version unavailable (exit code 1)" for result in run.results)
        )

    def test_doctor_debug_context_records_the_naming_inputs_and_result(self) -> None:
        # syDN goes to telemetry beside syNm (system_dns_name beside
        # system_name), so a host label that follows it
        # can be explained from the report alone.
        debug_fields: dict[str, object] = {}
        identity = RuntimeNamingIdentityProbeResult(
            system_name="Time Capsule NM",
            hostname="time-capsule-dd5301",
            mdns_instance_name="Time Capsule NM",
            mdns_host_label="time-capsule-dd5301",
            netbios_name="time-capsule-dd",
            detail="ok",
            system_dns_name="Time Capsule dd5301",
        )
        self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_bonjour=True,
            skip_smb=True,
            debug_fields=debug_fields,
            runtime_naming_identity=identity,
        )

        self.assertEqual(debug_fields["runtime_naming_identity"], {
            "system_name": "Time Capsule NM",
            "system_dns_name": "Time Capsule dd5301",
            "hostname": "time-capsule-dd5301",
            "mdns_instance_name": "Time Capsule NM",
            "mdns_host_label": "time-capsule-dd5301",
            "netbios_name": "time-capsule-dd",
        })

    def test_run_doctor_checks_stops_when_deployed_config_is_missing(self) -> None:
        debug_fields: dict[str, object] = {}
        managed_smbd = mock.Mock()
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            deployed_config_present=False,
            debug_fields=debug_fields,
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": managed_smbd},
        )

        self.assertTrue(run.fatal)
        self.assertEqual(
            run.results[-1].message,
            "installed Samba configuration not found; run \"Install / Update Samba\" in the macOS app, "
            "or run tcapsule deploy from the command line",
        )
        self.assertEqual(run.results[-1].details["code"], "runtime_not_installed")
        self.assertEqual(debug_fields["deployed_config_present"], False)
        run.mocks.read_deployed_version_conn.assert_not_called()
        managed_smbd.assert_not_called()

    def test_run_doctor_checks_passes_when_runtime_ram_root_exists(self) -> None:
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_bonjour=True,
            skip_smb=True,
        )

        self.assertTrue(
            any(
                result.status == "PASS" and result.message == f"managed runtime directory {RUNTIME_RAM_ROOT} exists"
                for result in run.results
            )
        )

    def test_run_doctor_checks_stops_when_runtime_ram_root_is_missing(self) -> None:
        managed_smbd = mock.Mock()
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            runtime_ram_root_present=False,
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": managed_smbd},
        )

        self.assertTrue(run.fatal)
        self.assertEqual(
            run.results[-1].message,
            f"managed runtime directory {RUNTIME_RAM_ROOT} is missing; run deploy or activate to start the managed runtime",
        )
        # Installed but not running: the app offers Activate on NetBSD4.
        self.assertEqual(run.results[-1].details, {"code": "runtime_not_started"})
        managed_smbd.assert_not_called()

    def test_run_doctor_checks_stops_when_deployed_version_metadata_is_missing(self) -> None:
        managed_smbd = mock.Mock()
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            deployed_version=DeployedVersionProbeResult(None, None, "missing version metadata"),
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": managed_smbd},
        )

        self.assertTrue(run.fatal)
        self.assertEqual(
            run.results[-1].message,
            f"installed Samba payload has no version metadata; current version is {RELEASE_TAG}; "
            "run \"Install / Update Samba\" in the macOS app, or run tcapsule deploy from the command line",
        )
        run.mocks.flash_runtime_config_present_conn.assert_called_once()
        run.mocks.read_deployed_version_conn.assert_called_once()
        managed_smbd.assert_not_called()

    def test_run_doctor_checks_tells_user_to_reboot_when_deployed_version_probe_fails(self) -> None:
        managed_smbd = mock.Mock()
        error = SshCommandTimeout(
            "Timed out waiting for ssh command to finish: /bin/sh -c 'config=/mnt/Flash/tcapsulesmb.conf; ...'"
        )
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.read_deployed_version_conn": mock.Mock(side_effect=error),
                "timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": managed_smbd,
            },
        )

        self.assertTrue(run.fatal)
        self.assertIn("deployed payload version probe failed", run.results[-1].message)
        self.assertIn("reboot the device and rerun doctor", run.results[-1].message)
        self.assertIn("/mnt/Flash/tcapsulesmb.conf", run.results[-1].message)
        managed_smbd.assert_not_called()

    def test_flash_that_could_not_be_read_asks_for_no_reboot_that_would_cost_a_disk(self) -> None:
        def said(code):
            def step(_target, _remote, sink):
                sink.add(CheckResult("INFO", "said", details={"code": code}))
                return doctor_steps_module.ProcessSnapshotState()
            return step
        failed = mock.Mock(side_effect=SshCommandTimeout("Timed out"))
        for probe, name in (("flash_runtime_config_present_conn", "config"), ("read_deployed_version_conn", "version")):
            for code, reboots in (("disk_check_running", False), ("disk_format_running", False),
                                  ("disk_volumes_in_memory", False), ("something_else", True)):
                with self.subTest(name, code=code):
                    run = self.run_doctor_with_mocks(
                        ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                        extra_patches={f"timecapsulesmb.checks.doctor_steps.{probe}": failed,
                                       "timecapsulesmb.checks.doctor._doctor_check_stuck_processes": said(code)})
                    line = run.results[-1]
                    self.assertTrue(line.message.startswith(f"deployed payload {name} probe failed; "), line.message)
                    self.assertEqual("reboot the device" in line.message, reboots)
                    self.assertEqual("; run Checkup again: Timed out" in line.message, not reboots)

    def test_run_doctor_checks_stops_when_deployed_version_is_older(self) -> None:
        managed_smbd = mock.Mock()
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            deployed_version=DeployedVersionProbeResult("v2.1.0-rc3", CLI_VERSION_CODE - 1, "ok"),
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": managed_smbd},
        )

        self.assertTrue(run.fatal)
        self.assertEqual(
            run.results[-1].message,
            f"installed Samba version v2.1.0-rc3 is older than current {RELEASE_TAG}; "
            "run \"Install / Update Samba\" in the macOS app, or run tcapsule deploy from the command line",
        )
        managed_smbd.assert_not_called()

    def test_run_doctor_checks_reports_a_running_migration_instead_of_the_old_version(self) -> None:
        managed_smbd = mock.Mock()
        activity = MigrationActivity(
            (RunningMigration(412, "copy", "/Volumes/dk2/.samba4/logs/xattr-migration-copy.log", "1:02.50"),),
            48213, "Oct 5 00:20:15 2026", MigrationProgress("copy", "u1", 120000),
        )
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            migration_activity=activity,
            deployed_version=DeployedVersionProbeResult("v2.2.9", CLI_VERSION_CODE - 1, "ok"),
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": managed_smbd},
        )

        self.assertTrue(run.fatal)
        last = run.results[-1]
        self.assertEqual(last.status, "FAIL")
        self.assertEqual(
            last.message,
            "a metadata migration is still running (copy phase, 120000 files checked); "
            "run \"Install / Update Samba\" in the macOS app, or tcapsule deploy from the command line: "
            "it waits for the migration to finish",
        )
        self.assertEqual(last.details, {"code": "metadata_migration_in_progress", "phase": "copy", "entries": 120000})
        self.assertFalse(any("older than current" in result.message for result in run.results))
        run.mocks.flash_runtime_config_present_conn.assert_not_called()
        run.mocks.read_deployed_version_conn.assert_not_called()
        managed_smbd.assert_not_called()

    def test_run_doctor_checks_names_a_legacy_migration_without_a_position(self) -> None:
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            migration_activity=MigrationActivity((RunningMigration(20, "legacy", None, "0:00.02"),)),
        )
        self.assertTrue(run.fatal)
        self.assertIn("still running (legacy phase); run", run.results[-1].message)

    def test_run_doctor_checks_omits_an_unknown_phase(self) -> None:
        # NetBSD 4's ps shows "(tc-xattr-hfs-mig)" instead of the migrator's arguments.
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            migration_activity=MigrationActivity((RunningMigration(1504, "unknown", None, "0:00.01"),)),
        )
        self.assertTrue(run.fatal)
        self.assertTrue(run.results[-1].message.startswith(
            "a metadata migration is still running; run \"Install / Update Samba\""))

    def test_run_doctor_checks_continues_when_the_migration_probe_fails_or_finds_none(self) -> None:
        for activity in (SshError("ps failed"), MigrationActivity(())):
            with self.subTest(activity=activity):
                run = self.run_doctor_with_mocks(
                    ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                    migration_activity=activity,
                    deployed_version=DeployedVersionProbeResult("v2.1.0-rc3", CLI_VERSION_CODE - 1, "ok"),
                )
                self.assertTrue(run.fatal)
                self.assertIn("is older than current", run.results[-1].message)
                self.assertFalse(any(r.details.get("code") == "metadata_migration_in_progress" for r in run.results))

    def test_run_doctor_checks_stops_when_deployed_version_is_newer(self) -> None:
        managed_smbd = mock.Mock()
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            deployed_version=DeployedVersionProbeResult("v2.1.0-rc5", CLI_VERSION_CODE + 1, "ok"),
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": managed_smbd},
        )

        self.assertTrue(run.fatal)
        self.assertEqual(
            run.results[-1].message,
            f"deployed version v2.1.0-rc5 is newer than this doctor {RELEASE_TAG}; please update before running doctor",
        )
        managed_smbd.assert_not_called()

    def test_run_doctor_checks_streams_results_until_deployed_version_stop(self) -> None:
        emitted: list[str] = []
        managed_smbd = mock.Mock()
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            deployed_version=DeployedVersionProbeResult(None, None, "missing version metadata"),
            on_result=lambda result: emitted.append(result.message),
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": managed_smbd},
        )

        self.assertTrue(run.fatal)
        self.assertEqual([result.message for result in run.results], emitted)
        managed_smbd.assert_not_called()

    def test_check_smb_port_reports_local_socket_error(self) -> None:
        with mock.patch("timecapsulesmb.checks.network.tcp_connect_error", return_value="[Errno 113] No route to host"):
            result = check_smb_port("10.0.0.2")

        self.assertEqual(result.status, "WARN")
        self.assertEqual(result.message, "SMB not reachable at 10.0.0.2:445 ([Errno 113] No route to host)")
        self.assertEqual(result.details, {"error": "[Errno 113] No route to host"})

    def test_run_doctor_checks_adds_socket_debug_when_direct_smb_is_unreachable(self) -> None:
        debug_fields: dict[str, object] = {}
        socket_debug = "smbd:\nroot smbd 101 10 internet stream tcp 0x0 *:445\nnbns:\n(no internet sockets reported)"
        socket_debug_mock = mock.Mock(return_value=socket_debug)

        self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=CheckResult("WARN", "SMB not reachable at 10.0.0.2:445 ([Errno 113] No route to host)"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            skip_smb=True,
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_debug.read_remote_service_socket_diagnostics_conn": socket_debug_mock,
            },
        )

        self.assertEqual(debug_fields["remote_service_sockets"], socket_debug)
        socket_debug_mock.assert_called_once()

    def test_run_doctor_checks_reports_unroutable_ipv6_as_info_and_checks_other_ipv6_prefix(self) -> None:
        routes = {
            "10.0.0.2": RouteSelection("available", source="10.0.0.9"),
            "fdbb::2": RouteSelection("unavailable", error="[Errno 65] No route to host", error_number=65),
            "fda3::2": RouteSelection("available", source="fda3::9"),
        }
        port_results = {
            "10.0.0.2": CheckResult("PASS", "SMB reachable at 10.0.0.2:445"),
            "fda3::2": CheckResult("PASS", "SMB reachable at fda3::2:445"),
        }
        port_mock = mock.Mock(side_effect=port_results.__getitem__)
        instance = BonjourServiceInstance("_smb._tcp.local.", "Time Capsule Samba 4", "Time Capsule Samba 4._smb._tcp.local.")
        snapshots = [
            BonjourDiscoverySnapshot([instance], [BonjourResolvedService(
                "Time Capsule Samba 4", "timecapsulesamba4.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.2"],
            )]),
            BonjourDiscoverySnapshot([instance], [BonjourResolvedService(
                "Time Capsule Samba 4", "timecapsulesamba4.local", "_smb._tcp.local.", port=445,
                ipv6=["fdbb::2", "fda3::2"],
            )]),
        ]

        run = self.run_doctor_with_mocks(
            ssh_login=CheckResult("PASS", "ssh ok"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            skip_smb=True,
            smb_port=REAL_SMB_PORT_CHECK,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(_merge_snapshots(snapshots), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.select_route_to_address": mock.Mock(side_effect=routes.__getitem__),
                "timecapsulesmb.checks.doctor_steps.check_smb_port": port_mock,
            },
        )

        self.assertFalse(run.fatal)
        self.assertEqual(port_mock.call_args_list, [mock.call("10.0.0.2"), mock.call("fda3::2")])
        ipv6_info = next(result for result in run.results if "fdbb::2" in result.message)
        self.assertEqual(ipv6_info.status, "INFO")
        self.assertFalse(any(result.status == "WARN" and "fdbb::2" in result.message for result in run.results))

    def test_run_doctor_checks_warns_when_routable_ipv6_smb_fails(self) -> None:
        routes = {
            "10.0.0.2": RouteSelection("available", source="10.0.0.9"),
            "fd00::2": RouteSelection("available", source="fd00::9"),
        }
        port_results = {
            "10.0.0.2": CheckResult("PASS", "SMB reachable at 10.0.0.2:445"),
            "fd00::2": CheckResult("WARN", "SMB not reachable at fd00::2:445 (connection timed out)", {"error": "connection timed out"}),
        }
        instance = BonjourServiceInstance("_smb._tcp.local.", "Time Capsule Samba 4", "Time Capsule Samba 4._smb._tcp.local.")
        snapshots = [
            BonjourDiscoverySnapshot([instance], [BonjourResolvedService(
                "Time Capsule Samba 4", "timecapsulesamba4.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.2"],
            )]),
            BonjourDiscoverySnapshot([instance], [BonjourResolvedService(
                "Time Capsule Samba 4", "timecapsulesamba4.local", "_smb._tcp.local.", port=445, ipv6=["fd00::2"],
            )]),
        ]
        listing = CheckResult("PASS", "authenticated SMB listing works over IPv4", {
            "server": "timecapsulesamba4.local", "ip_address": "10.0.0.2", "disk_shares": ["Data"], "attempts": [],
        })
        listing_mock = mock.Mock(return_value=listing)
        file_ops_mock = mock.Mock(return_value=[CheckResult("PASS", "file ops ok")])

        run = self.run_doctor_with_mocks(
            ssh_login=CheckResult("PASS", "ssh ok"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            smb_port=REAL_SMB_PORT_CHECK,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(_merge_snapshots(snapshots), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.select_route_to_address": mock.Mock(side_effect=routes.__getitem__),
                "timecapsulesmb.checks.doctor_steps.check_smb_port": mock.Mock(side_effect=port_results.__getitem__),
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertFalse(run.fatal)
        ipv6_result = next(result for result in run.results if "fd00::2:445" in result.message)
        self.assertEqual(ipv6_result.status, "WARN")
        self.assertEqual(listing_mock.call_args.args[2], [SmbClientTarget("timecapsulesamba4.local", "10.0.0.2")])
        # SSH works, so the device changes files itself; the LAN only lists.
        file_ops_mock.assert_not_called()

    def test_run_doctor_checks_fails_when_enabled_native_nbns_does_not_answer(self) -> None:
        debug_fields: dict[str, object] = {}
        socket_debug_mock = mock.Mock(return_value="smbd:\n(no internet sockets reported)\nwcifsnd:\n(no internet sockets reported)")

        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=CheckResult("PASS", "SMB reachable at 10.0.0.2:445"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
            skip_smb=True,
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": mock.Mock(
                    return_value=CheckResult("FAIL", "NBNS query for 'TimeCapsule' timed out against 10.0.0.2:137")
                ),
                "timecapsulesmb.checks.doctor_debug.read_remote_service_socket_diagnostics_conn": socket_debug_mock,
            },
        )

        self.assertTrue(run.fatal)
        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "FAIL")
        self.assertIn("timed out against 10.0.0.2:137", nbns_result.message)
        # A failed NBNS check records which processes own UDP 137/138.
        self.assertEqual(debug_fields["remote_service_sockets"], socket_debug_mock.return_value)
        socket_debug_mock.assert_called_once()

    def test_doctor_smb_servers_uses_probed_host_label(self) -> None:
        base_values = {"TC_HOST": "root@10.0.1.99"}
        self.assertEqual(
            doctor_smb_servers(AppConfig.from_values(base_values), None, self.runtime_identity_from_values()),
            ["timecapsulesamba4.local", "10.0.1.99"],
        )
        self.assertEqual(
            doctor_smb_servers(AppConfig.from_values(base_values), None),
            ["10.0.1.99"],
        )

    def test_build_bonjour_expected_identity_uses_instance_host_label_and_ip_literal(self) -> None:
        identity = build_bonjour_expected_identity(
            AppConfig.from_values({
                "TC_HOST": "root@10.0.1.1",
            }),
            self.runtime_identity_from_values({
                "TC_MDNS_INSTANCE_NAME": "Home",
                "TC_MDNS_HOST_LABEL": "home",
                "TC_NETBIOS_NAME": "Home",
            }),
            afp=AfpExpectation(True, "installed"),
        )
        self.assertEqual(identity.instance_name, "Home")
        self.assertEqual(identity.host_label, "home")
        self.assertEqual(identity.target_ip, "10.0.1.1")
        self.assertEqual(identity.afp, AfpExpectation(True, "installed"))

    def test_build_bonjour_expected_identity_keeps_a_link_local_zone(self) -> None:
        identity = build_bonjour_expected_identity(AppConfig.from_values({"TC_HOST": "root@fe80::82ea:96ff:fee6:5868%en0"}), afp=None)

        self.assertEqual(identity.target_ip, "fe80::82ea:96ff:fee6:5868%en0")

    def test_scoped_target_selects_the_smb_record_on_its_interface(self) -> None:
        records = [
            BonjourResolvedService("Other", "other.local", "_smb._tcp.local.", ipv4=["10.0.0.9"], ipv6=["fe80::1%en1"]),
            BonjourResolvedService("Home", "home.local", "_smb._tcp.local.", ipv4=["10.0.0.2"], ipv6=["fe80::1%en0"]),
        ]
        with mock.patch("timecapsulesmb.core.net.socket.if_nametoindex", side_effect=lambda name: {"en0": 4, "en1": 5}[name]):
            self.assertEqual(select_resolved_smb_record_by_ip(records, "fe80::1%en0").name, "Home")
            self.assertEqual(select_resolved_smb_record_by_ip(records, "10.0.0.2").name, "Home")
            self.assertIsNone(select_resolved_smb_record_by_ip(records, "fe80::1"))

    def test_build_bonjour_expected_identity_ignores_non_ip_ssh_target(self) -> None:
        identity = build_bonjour_expected_identity(
            AppConfig.from_values({
                "TC_HOST": "root@timecapsule.local",
            }),
            self.runtime_identity_from_values({
                "TC_MDNS_INSTANCE_NAME": "Home",
                "TC_MDNS_HOST_LABEL": "home",
                "TC_NETBIOS_NAME": "Home",
            }),
            afp=None,
        )
        self.assertEqual(identity.instance_name, "Home")
        self.assertEqual(identity.host_label, "home")
        self.assertIsNone(identity.target_ip)

    def selected_snapshot(self, *, name="Home", host="home.local", ipv4=("10.0.0.2",), ipv6=("fd00::2",), port=445):
        records = [
            BonjourResolvedService(name, host, "_smb._tcp.local.", port=port, ipv4=ipv4, ipv6=ipv6, fullname=f"{name}._smb._tcp.local."),
            BonjourResolvedService(name, host, "_airport._tcp.local.", port=5009, ipv4=ipv4, ipv6=ipv6, properties={"syAP": "119"}, fullname=f"{name}._airport._tcp.local."),
            BonjourResolvedService(name, host, "_adisk._tcp.local.", port=9, ipv4=ipv4, ipv6=ipv6,
                properties={"sys": "waMA=80:EA:96:E6:58:68,adVF=0x1010", "dk2": "adVF=0x82,adVN=Data,adVU=12345678-1234-1234-1234-123456789012"}, fullname=f"{name}._adisk._tcp.local."),
        ]
        return BonjourDiscoverySnapshot([BonjourServiceInstance(r.service_type, r.name, r.fullname) for r in records], records)

    def run_selected_bonjour(self, snapshot, *, values=None, resolver=None, provider="dns-sd", discovery_error=None, local_networks=None, extra=None,
                             deployed_version=None, settings_source=None, recheck_cached_txt=None):
        from timecapsulesmb.discovery.bonjour import BonjourQueryDiagnostics
        debug = {}
        diagnostics = BonjourQueryDiagnostics(provider, [r.service_type for r in snapshot.resolved], 6, 6,
                                             len(snapshot.instances), len(snapshot.resolved))
        browse = mock.Mock(return_value=(snapshot, discovery_error, diagnostics))
        patches = {
            "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": browse,
            "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
            "timecapsulesmb.discovery.bonjour.command_exists": mock.Mock(return_value=provider == "dns-sd"),
        }
        if resolver is not None:
            patches["timecapsulesmb.checks.doctor_steps.resolve_smb_instance"] = resolver
        patches.update(extra or {})
        kwargs = {"local_networks": local_networks} if local_networks is not None else {}
        if deployed_version is not None:
            kwargs["deployed_version"] = deployed_version
        if settings_source is not None:
            kwargs["settings_source"] = settings_source
        if recheck_cached_txt is not None:
            kwargs["recheck_cached_txt"] = recheck_cached_txt
        run = self.run_doctor_with_mocks(
            values or self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home"),
            smb_port=CheckResult("PASS", "445 ok"), ssh_login=CheckResult("PASS", "ssh ok"),
            skip_smb=True, debug_fields=debug, extra_patches=patches, **kwargs,
        )
        return run, debug, browse, diagnostics

    def test_doctor_validates_each_family_port_independently_of_record_order(self):
        from timecapsulesmb.discovery.models import _merge_snapshots
        for bad_family in ("ipv4", "ipv6"):
            for reverse in (False, True):
                with self.subTest(bad_family=bad_family, reverse=reverse):
                    v4 = self.selected_snapshot(ipv6=(), port=1445 if bad_family == "ipv4" else 445)
                    v6 = self.selected_snapshot(ipv4=(), port=1445 if bad_family == "ipv6" else 445)
                    snapshot = _merge_snapshots([v4, v6])
                    if reverse:
                        snapshot.resolved.reverse()
                    run, _debug, browse, _ = self.run_selected_bonjour(snapshot)
                    self.assertTrue(run.fatal)
                    browse.assert_called_once()
                    self.assertTrue(any(r.status == "FAIL" and f"Bonjour {bad_family.replace('ip', 'IP')}: _smb._tcp port is 1445" in r.message for r in run.results))

    def test_doctor_retains_conflicting_same_family_ports_and_txt(self):
        from copy import deepcopy
        for service, change in (("_smb", "port"), ("_adisk", "txt")):
            for reverse in (False, True):
                with self.subTest(service=service, reverse=reverse):
                    snapshot = self.selected_snapshot()
                    conflicting = deepcopy(next(r for r in snapshot.resolved if r.service_type.startswith(service)))
                    if change == "port":
                        conflicting.port = 1445
                    else:
                        conflicting.properties["dk2"] = "adVF=0x82,adVN=Wrong,adVU=another-volume"
                    snapshot.resolved.append(conflicting)
                    if reverse:
                        snapshot.resolved.reverse()
                    run, *_ = self.run_selected_bonjour(snapshot)
                    self.assertTrue(run.fatal)
                    self.assertTrue(any(r.status == "FAIL" and "conflicting target, port or TXT" in r.message for r in run.results))

    def test_doctor_ignores_same_name_peer_on_another_observed_link(self):
        snapshot = self.selected_snapshot()
        for record in snapshot.resolved:
            record.interface_index = 14
        for instance in snapshot.instances:
            instance.interface_index = 14
        peer = self.selected_snapshot(ipv4=("10.0.1.9",), ipv6=("fd01::9",), port=1445)
        for record in peer.resolved:
            record.interface_index = 18
        for instance in peer.instances:
            instance.interface_index = 18
        snapshot.resolved = peer.resolved + snapshot.resolved
        snapshot.instances = peer.instances + snapshot.instances
        run, *_ = self.run_selected_bonjour(snapshot)
        self.assertFalse(run.fatal)
        self.assertFalse(any("1445" in r.message for r in run.results))

    def test_doctor_accepts_separate_valid_family_observations(self):
        from timecapsulesmb.discovery.models import _merge_snapshots
        snapshot = _merge_snapshots([self.selected_snapshot(ipv6=()), self.selected_snapshot(ipv4=())])
        run, _debug, browse, _ = self.run_selected_bonjour(snapshot)
        self.assertFalse(run.fatal)
        browse.assert_called_once()
        for family in ("IPv4", "IPv6"):
            self.assertTrue(any(r.status == "PASS" and f"Bonjour {family}: resolved _smb" in r.message for r in run.results))

    def test_doctor_validates_adisk_independently_of_its_address_family(self):
        for family in ("ipv4", "ipv6"):
            for reverse in (False, True):
                for problem in (None, "missing", "txt", "target"):
                    with self.subTest(family=family, reverse=reverse, problem=problem):
                        snapshot = self.selected_snapshot()
                        adisk = next(r for r in snapshot.resolved if r.service_type.startswith("_adisk."))
                        setattr(adisk, "ipv6" if family == "ipv4" else "ipv4", [])
                        if problem == "missing":
                            snapshot.resolved.remove(adisk)
                            snapshot.instances = [i for i in snapshot.instances if not i.service_type.startswith("_adisk.")]
                        elif problem == "txt":
                            adisk.properties["dk2"] = "adVF=0x82,adVN=Wrong,adVU=another-volume"
                        elif problem == "target":
                            adisk.hostname = "wrong.local"
                        if reverse:
                            snapshot.resolved.reverse()
                        run, *_ = self.run_selected_bonjour(snapshot)
                        self.assertEqual(run.fatal, problem is not None)
                        # Both family checks must validate the advertisement, even
                        # when only the other family's address lookup completed.
                        other_family = "IPv6" if family == "ipv4" else "IPv4"
                        results = [r for r in run.results if r.message.startswith(f"Bonjour {other_family}:")]
                        if problem is None:
                            self.assertTrue(any(r.status == "PASS" and "discovered _adisk" in r.message for r in results))
                            self.assertFalse(any(r.status == "FAIL" for r in results))
                        else:
                            self.assertTrue(any(r.status == "FAIL" and "_adisk" in r.message for r in results))

    def test_run_doctor_checks_adds_bonjour_debug_on_instance_mismatch(self):
        snapshot = self.selected_snapshot(name="Kitchen", host="kitchen.local", ipv4=("10.0.0.99",), ipv6=())
        run, debug, browse, diagnostics = self.run_selected_bonjour(snapshot)
        self.assertTrue(run.fatal)
        self.assertEqual(debug["bonjour_expected"]["instance_name"], "Home")
        self.assertIs(debug["bonjour_discovery"], diagnostics)
        self.assertTrue(any("expected device instance 'Home'" in r.message for r in run.results))
        browse.assert_called_once()

    def test_run_doctor_checks_does_not_run_secondary_browse_when_bonjour_matches(self):
        run, debug, browse, _diagnostics = self.run_selected_bonjour(self.selected_snapshot())
        self.assertFalse(run.fatal)
        browse.assert_called_once()
        self.assertNotIn("bonjour_discovery", debug)
        self.assertTrue(any(r.status == "PASS" and "Bonjour IPv4:" in r.message for r in run.results))
        self.assertTrue(any(r.status == "PASS" and "Bonjour IPv6:" in r.message for r in run.results))

    def test_run_doctor_checks_reads_afp_from_adisk_flags_not_afp_browse(self):
        for advf, advertise_afp, cached_afp_ptr, failure in (
            # A deploy reboot sends no goodbye, so the Mac can still list the old AFP service.
            ("0x82", False, True, None),
            ("0x83", True, False, None),
            ("0x83", False, False, "advertises AFP (dk2 adVF=0x83) although Advertise AFP over Bonjour is off"),
            ("0x82", True, True, "advertises SMB only (dk2 adVF=0x82) although Advertise AFP over Bonjour is on"),
        ):
            with self.subTest(advf=advf, advertise_afp=advertise_afp, cached_afp_ptr=cached_afp_ptr):
                snapshot = self.selected_snapshot()
                adisk = next(r for r in snapshot.resolved if r.service_type.startswith("_adisk."))
                adisk.properties["dk2"] = f"adVF={advf},adVN=Data,adVU=12345678-1234-1234-1234-123456789012"
                if cached_afp_ptr:
                    snapshot.instances.append(BonjourServiceInstance("_afpovertcp._tcp.local.", "Home", "Home._afpovertcp._tcp.local."))
                values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                                  TC_MDNS_ADVERTISE_AFP="true" if advertise_afp else "false")
                run, debug, _browse, diagnostics = self.run_selected_bonjour(snapshot, values=values)
                failures = [r.message for r in run.results if r.status == "FAIL"]
                if failure is None:
                    mode = "AFP and SMB" if advertise_afp else "SMB only"
                    self.assertFalse(run.fatal, failures)
                    self.assertNotIn("bonjour_discovery", debug)
                    self.assertTrue(any(r.status == "PASS" and f"_adisk._tcp TXT advertises {mode} as configured" in r.message
                                        for r in run.results))
                else:
                    self.assertTrue(run.fatal)
                    self.assertTrue(any(failure in m for m in failures), failures)
                    self.assertIs(debug["bonjour_discovery"], diagnostics)

    def installed_settings(self, values: dict[str, str], *, without: tuple[str, ...] = (), **changes: str) -> DeployedVersionProbeResult:
        """The device's Flash config as a deploy from `values` wrote it, with
        `changes`, and without the keys in `without`."""
        written = {key: str(value) for key, value in managed_flash_values(AppConfig.from_values(values)).items()
                   if key in COMPARED_FLASH_KEYS}
        installed = {**written, **changes}
        return DeployedVersionProbeResult(
            RELEASE_TAG, CLI_VERSION_CODE, "ok", tuple((key, value) for key, value in installed.items() if key not in without),
        )

    def adisk_snapshot(self, advf: str):
        snapshot = self.selected_snapshot()
        adisk = next(r for r in snapshot.resolved if r.service_type.startswith("_adisk."))
        adisk.properties["dk2"] = f"adVF={advf},adVN=Data,adVU=12345678-1234-1234-1234-123456789012"
        return snapshot

    def test_doctor_checks_afp_against_the_installed_setting(self) -> None:
        # This Mac's setting is off in every case: the device does what its
        # installed setting says, whatever this Mac now wants.
        values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                          TC_MDNS_ADVERTISE_AFP="false")
        for advf, installed, failure, passed in (
            ("0x83", "1", None, "_adisk._tcp TXT advertises AFP and SMB as installed"),
            ("0x82", "0", None, "_adisk._tcp TXT advertises SMB only as installed"),
            ("0x83", "0", "advertises AFP (dk2 adVF=0x83) although the device's installed setting turns "
                          "Advertise AFP over Bonjour off", None),
            ("0x82", "1", "advertises SMB only (dk2 adVF=0x82) although the device's installed setting turns "
                          "Advertise AFP over Bonjour on", None),
        ):
            with self.subTest(advf=advf, installed=installed):
                run, _debug, _browse, _ = self.run_selected_bonjour(
                    self.adisk_snapshot(advf), values=values,
                    deployed_version=self.installed_settings(values, MDNS_ADVERTISE_AFP=installed),
                )
                failures = [r.message for r in run.results if r.status == "FAIL"]
                if failure is None:
                    self.assertFalse(run.fatal, failures)
                    self.assertTrue(any(r.status == "PASS" and passed in r.message for r in run.results))
                else:
                    self.assertTrue(run.fatal)
                    self.assertTrue(any(failure in m for m in failures), failures)
                    code = "adisk_advertises_afp" if installed == "0" else "adisk_advertises_smb_only"
                    report = doctor_report(run.results)
                    self.assertTrue(any(code in section["fail_codes"] for section in report["sections"].values()),
                                    report)

    def test_doctor_warns_about_a_setting_changed_since_the_last_install(self) -> None:
        # AFP turned on after the last install, before running doctor: the
        # device still advertises SMB only, as installed, so nothing fails.
        values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                          TC_MDNS_ADVERTISE_AFP="true")
        debug: dict[str, object] = {}
        run = self.run_doctor_with_mocks(
            values, smb_port=CheckResult("PASS", "445 ok"), ssh_login=CheckResult("PASS", "ssh ok"), skip_smb=True,
            debug_fields=debug,
            deployed_version=self.installed_settings(values, MDNS_ADVERTISE_AFP="0"),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed":
                    mock.Mock(return_value=(self.adisk_snapshot("0x82"), None, None)),
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.discovery.bonjour.command_exists": mock.Mock(return_value=True),
            },
        )
        warnings = [r for r in run.results if r.status == "WARN" and (r.details or {}).get("code") == "settings_not_applied"]
        self.assertFalse(run.fatal, [r.message for r in run.results if r.status == "FAIL"])
        self.assertEqual(len(warnings), 1)
        # The device may have been installed from another Mac or the command
        # line, so the line does not say this Mac changed anything.
        self.assertTrue(warnings[0].message.startswith("this Mac's settings differ from the device's installed ones: "),
                        warnings[0].message)
        self.assertIn("Advertise AFP over Bonjour (this Mac: on, device: off)", warnings[0].message)
        self.assertIn('run "Install / Update Samba" in the macOS app or tcapsule deploy to install them', warnings[0].message)
        self.assertIn("or save the device's values with tcapsule configure", warnings[0].message)
        self.assertEqual(warnings[0].details["settings"], ["mdns_advertise_afp"])
        self.assertEqual(debug["settings_not_applied"], ["mdns_advertise_afp"])
        self.assertEqual(debug["installed_settings"]["MDNS_ADVERTISE_AFP"], "0")
        self.assertTrue(any(r.status == "PASS" and "advertises SMB only as installed" in r.message for r in run.results))
        # A warning run's event says which settings differ and where this
        # Mac's came from; debug fields alone reach only fatal runs.
        finished = doctor_finished_fields(run.results, run.fatal, debug)
        self.assertEqual(finished["settings_not_applied"], ["mdns_advertise_afp"])
        self.assertEqual(finished["settings_source"], "env")
        self.assertEqual(finished["doctor_status"], "warn")

    def test_doctor_compares_the_device_with_the_settings_deploy_reads(self) -> None:
        # The app's profile says AFP on and its deploy installed that; the
        # .env says off. Doctor reads the profile, as the app's deploy does, so
        # nothing is out of step; the CLI reads the .env and warns.
        values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                          TC_MDNS_ADVERTISE_AFP="false")
        installed = self.installed_settings(values, MDNS_ADVERTISE_AFP="1")
        for source, warned in ((SettingsSource.app_profile(ManagedSettings(mdns_advertise_afp=True)), False),
                               (SettingsSource.env(), True)):
            with self.subTest(source=source.kind):
                run, debug, _browse, _ = self.run_selected_bonjour(
                    self.adisk_snapshot("0x83"), values=values, deployed_version=installed, settings_source=source,
                )
                self.assertFalse(run.fatal, [r.message for r in run.results if r.status == "FAIL"])
                self.assertEqual(debug["settings_not_applied"], ["mdns_advertise_afp"] if warned else [])
                self.assertEqual(
                    any((r.details or {}).get("code") == "settings_not_applied" for r in run.results), warned,
                )

    def test_doctor_settings_warning_lists_every_changed_setting_and_skips_unknown_ones(self) -> None:
        values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                          TC_ATA_IDLE_SECONDS="300")
        # A Flash config edited by hand without ANY_PROTOCOL: that one is
        # unknown, not changed.
        installed = self.installed_settings(values, without=("ANY_PROTOCOL",), REQUIRE_SMB_SIGNING="1", ATA_IDLE_SECONDS="600")
        run, debug, _browse, _ = self.run_selected_bonjour(
            self.adisk_snapshot("0x82"), values=values, deployed_version=installed,
            settings_source=SettingsSource.app_profile(ManagedSettings(any_protocol=True)),
        )
        warning = next(r for r in run.results if (r.details or {}).get("code") == "settings_not_applied")
        self.assertEqual(warning.status, "WARN")
        self.assertEqual(warning.details["settings"], ["require_smb_signing", "ata_idle_seconds"])
        self.assertIn("Require SMB signing (this Mac: off, device: on)", warning.message)
        self.assertIn("ATA idle (this Mac: 300 s, device: 600 s)", warning.message)
        self.assertNotIn("Allow any SMB protocol", warning.message)
        self.assertFalse(run.fatal)

    def test_doctor_compares_the_disk_timers_the_device_runs_with(self) -> None:
        # The probe reads each timer as samba/config.c does: an idle value
        # past 86400 (one this Mac can no longer save, written by hand or by
        # an older release) runs the disk with 300. The same value saved in
        # the .env by an older release is read the same way.
        from timecapsulesmb.device.probe import parse_deployed_version

        for wanted, written, listed in (
            ("600", "100000", "ATA idle (this Mac: 600 s, device: 300 s)"),
            ("300", "100000", None),
            ("0", "600", "ATA idle (this Mac: off, device: 600 s)"),
            ("300", "0300", None),
            ("100000", "300", None),
            ("100000", "100000", None),
            ("100000", "600", "ATA idle (this Mac: 300 s, device: 600 s)"),
        ):
            with self.subTest(wanted=wanted, written=written):
                values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                                  TC_ATA_IDLE_SECONDS=wanted)
                stored = dict(self.installed_settings(values, ATA_IDLE_SECONDS=written).installed_settings)
                probed = parse_deployed_version(
                    f"release_tag={RELEASE_TAG}\ncli_version_code={CLI_VERSION_CODE}\n"
                    + "".join(f"setting.{key}={value}\n" for key, value in stored.items())
                )
                run, debug, _browse, _ = self.run_selected_bonjour(
                    self.adisk_snapshot("0x82"), values=values, deployed_version=probed,
                )
                warnings = [r for r in run.results if (r.details or {}).get("code") == "settings_not_applied"]
                self.assertFalse(run.fatal, [r.message for r in run.results if r.status == "FAIL"])
                if listed is None:
                    self.assertEqual(warnings, [])
                    self.assertEqual(debug["settings_not_applied"], [])
                else:
                    self.assertEqual(len(warnings), 1)
                    self.assertIn(listed, warnings[0].message)
                    self.assertEqual(warnings[0].details["settings"], ["ata_idle_seconds"])

    def test_doctor_settings_check_stands_aside_without_the_installed_values(self) -> None:
        values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                          TC_MDNS_ADVERTISE_AFP="true")
        for name, run_values, kwargs in (
            # A Flash config that sets none of the compared settings.
            ("nothing_installed", values,
             {"deployed_version": DeployedVersionProbeResult(RELEASE_TAG, CLI_VERSION_CODE, "ok")}),
            # The app's settings were a combination deploy refuses.
            ("app_settings_refused", values,
             {"deployed_version": self.installed_settings(values, MDNS_ADVERTISE_AFP="0"),
              "settings_source": SettingsSource.app_refused()}),
        ):
            with self.subTest(name):
                debug: dict[str, object] = {}
                run = self.run_doctor_with_mocks(
                    run_values, smb_port=CheckResult("PASS", "445 ok"), ssh_login=CheckResult("PASS", "ssh ok"),
                    skip_smb=True, skip_bonjour=True, debug_fields=debug, **kwargs,
                )
                # Doctor got as far as reading the device's settings.
                self.assertIn("installed_settings", debug)
                self.assertFalse(any((r.details or {}).get("code") == "settings_not_applied" for r in run.results))
                self.assertNotIn("settings_not_applied", debug)
                # Not compared, which telemetry tells apart from compared and equal ([]).
                self.assertIsNone(doctor_finished_fields(run.results, run.fatal, debug)["settings_not_applied"])

    def test_doctor_without_the_installed_afp_expects_this_macs_setting(self) -> None:
        values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                          TC_MDNS_ADVERTISE_AFP="false")
        installed = self.installed_settings(values, without=("MDNS_ADVERTISE_AFP",))
        for source, failure in (
            (SettingsSource.app_profile(ManagedSettings(mdns_advertise_afp=True)), None),
            (SettingsSource.env(), "advertises AFP (dk2 adVF=0x83) although Advertise AFP over Bonjour is off"),
        ):
            with self.subTest(source=source.kind):
                run, _debug, _browse, _ = self.run_selected_bonjour(
                    self.adisk_snapshot("0x83"), values=values, deployed_version=installed, settings_source=source,
                )
                failures = [r.message for r in run.results if r.status == "FAIL"]
                if failure is None:
                    self.assertFalse(run.fatal, failures)
                    self.assertTrue(any("advertises AFP and SMB as configured" in r.message for r in run.results))
                else:
                    self.assertTrue(any(failure in m for m in failures), failures)

    def settings_state(self, values: dict[str, str], source: SettingsSource,
                       installed: DeployedVersionProbeResult | None) -> tuple[object, DoctorSink]:
        from timecapsulesmb.checks.doctor_state import DeployedVersionDecision, DoctorInputs, DoctorOptions

        inputs = DoctorInputs(
            config=AppConfig.from_values(values), repo_root=REPO_ROOT, connection=None,
            options=DoctorOptions(skip_ssh=False, skip_bonjour=False, skip_smb=False), settings_source=source,
        )
        sink = DoctorSink(on_result=None, debug_fields={})
        state = doctor_steps_module._doctor_settings_state(inputs, DeployedVersionDecision(version=installed), sink)
        return state, sink

    def test_doctor_settings_state_for_each_source(self) -> None:
        from timecapsulesmb.checks.bonjour import AfpExpectation

        values = self.valid_doctor_values(TC_MDNS_ADVERTISE_AFP="false")
        installed_on = self.installed_settings(values, MDNS_ADVERTISE_AFP="1")
        unknown = self.installed_settings(values, without=("MDNS_ADVERTISE_AFP",))
        profile_on = SettingsSource.app_profile(ManagedSettings(mdns_advertise_afp=True))
        for name, source, installed, afp, changed in (
            ("env, installed known", SettingsSource.env(), installed_on, AfpExpectation(True, "installed"),
             ["mdns_advertise_afp"]),
            ("env, installed unknown", SettingsSource.env(), unknown, AfpExpectation(False, "settings"), []),
            ("profile, installed known", profile_on, installed_on, AfpExpectation(True, "installed"), []),
            ("profile, installed unknown", profile_on, unknown, AfpExpectation(True, "settings"), []),
            ("refused, installed known", SettingsSource.app_refused(), installed_on, AfpExpectation(True, "installed"), []),
            ("refused, installed unknown", SettingsSource.app_refused(), unknown, None, []),
            ("nothing read", SettingsSource.env(), None, AfpExpectation(False, "settings"), []),
        ):
            with self.subTest(name):
                state, sink = self.settings_state(values, source, installed)
                self.assertEqual(state.afp, afp)
                self.assertEqual(sink.debug_fields.get("settings_not_applied", []), changed)
                self.assertEqual(sink.debug_fields["settings_source"], source.kind)
                self.assertEqual(
                    [r.details["settings"] for r in sink.results if (r.details or {}).get("code") == "settings_not_applied"],
                    [changed] if changed else [],
                )
                # A refused source compares nothing, so it records nothing.
                if source.kind == "app_refused":
                    self.assertNotIn("settings_not_applied", sink.debug_fields)

    def test_doctor_compares_rsync_and_debug_logging_only_with_the_app_profile(self) -> None:
        values = self.valid_doctor_values(TC_DEBUG_LOGGING="false")
        installed = self.installed_settings(values, RSYNC_ENABLED="0", SMBD_DEBUG_LOGGING="1", MDNS_DEBUG_LOGGING="1")
        profile = SettingsSource.app_profile(ManagedSettings(rsync_enabled=True, debug_logging=False))
        _state, sink = self.settings_state(values, profile, installed)
        self.assertEqual(sink.debug_fields["settings_not_applied"], ["rsync_enabled", "debug_logging"])
        warning = next(r for r in sink.results if r.status == "WARN")
        self.assertIn("Enable rsync (this Mac: on, device: off)", warning.message)
        self.assertIn("Enable debug logging (this Mac: off, device: on)", warning.message)
        # The CLI's deploy sets both by flag only, so its doctor says nothing.
        _state, sink = self.settings_state(values, SettingsSource.env(), installed)
        self.assertEqual(sink.debug_fields["settings_not_applied"], [])
        self.assertFalse([r for r in sink.results if r.status == "WARN"])

    def test_doctor_with_app_params_compares_the_profile_end_to_end(self) -> None:
        # What the app sends goes through the same helpers as the doctor
        # operation, then into a full doctor run.
        from timecapsulesmb.app.ops.common import managed_setting_params, resolve_managed_settings

        values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                          TC_MDNS_ADVERTISE_AFP="false")
        installed = self.installed_settings(values, MDNS_ADVERTISE_AFP="1")
        for params, warned in (
            ({"mdns_advertise_afp": True, "rsync_enabled": False}, []),
            ({"mdns_advertise_afp": True, "rsync_enabled": True}, ["rsync_enabled"]),
        ):
            with self.subTest(params=params):
                settings = resolve_managed_settings(managed_setting_params(params), AppConfig.from_values(values))
                run, debug, _browse, _ = self.run_selected_bonjour(
                    self.adisk_snapshot("0x83"), values=values, deployed_version=installed,
                    settings_source=SettingsSource.app_profile(settings),
                )
                self.assertFalse(run.fatal, [r.message for r in run.results if r.status == "FAIL"])
                self.assertEqual(debug["settings_not_applied"], warned)

    def adisk_record(self, advf: str):
        return next(r for r in self.adisk_snapshot(advf).resolved if r.service_type.startswith("_adisk."))

    def run_rechecked_afp(self, resolves, recheck_counts=(1, 1), *, first: str = "0x83"):
        """A doctor run whose browse shows `first` as dk2's adVF while the device
        installed AFP off. `resolves` are what resolving the _adisk record again
        returns, in order: an adVF, or None for no answer; a callable answers
        every call. recheck_counts is what mDNSResponder says it re-checked,
        or an exception it raises."""
        values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                          TC_MDNS_ADVERTISE_AFP="false")
        browse = mock.Mock(return_value=(self.adisk_snapshot(first), None, None))
        recheck = mock.Mock(side_effect=recheck_counts) if isinstance(recheck_counts, Exception) \
            else mock.Mock(return_value=recheck_counts)

        def answer(advf):
            return (None if advf is None else self.adisk_record(advf)), None

        resolve = mock.Mock(side_effect=(lambda *_a, **_k: answer(resolves())) if callable(resolves)
                            else [answer(advf) for advf in resolves])
        clock = FakeClock()
        debug: dict[str, object] = {}
        run = self.run_doctor_with_mocks(
            values, smb_port=CheckResult("PASS", "445 ok"), ssh_login=CheckResult("PASS", "ssh ok"), skip_smb=True,
            clock=clock, deployed_version=self.installed_settings(values, MDNS_ADVERTISE_AFP="0"),
            recheck_cached_txt=recheck, debug_fields=debug,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": browse,
                "timecapsulesmb.checks.doctor_steps.BonjourQuery.resolve_detailed": resolve,
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.discovery.bonjour.command_exists": mock.Mock(return_value=True),
            },
        )
        return SimpleNamespace(run=run, browse=browse, recheck=recheck, resolve=resolve, clock=clock,
                               debug=debug, fails=[r.message for r in run.results if r.status == "FAIL"])

    def test_doctor_rechecks_a_stale_cached_adisk_record_before_failing(self) -> None:
        # The Mac's cached copy still says AFP; the device's record, read again
        # on the first or third try, matches the installed setting.
        for resolves in (["0x82"], ["0x83", None, "0x82"]):
            with self.subTest(resolves=resolves):
                out = self.run_rechecked_afp(resolves)
                self.assertFalse(out.run.fatal, out.fails)
                self.assertEqual(out.recheck.call_args.args[0].service_type, "_adisk._tcp.local.")
                self.assertEqual(out.recheck.call_args.args[0].name, "Home")
                # Only the _adisk record is read again, never the whole browse.
                out.browse.assert_called_once()
                self.assertEqual(out.resolve.call_count, len(resolves))
                self.assertEqual(out.clock.sleeps, [doctor_steps_module.DOCTOR_ADISK_RECHECK_POLL_SECONDS] * len(resolves))
                self.assertTrue(any(r.status == "INFO" and "was out of date" in r.message for r in out.run.results))
                self.assertTrue(any(r.status == "PASS" and "advertises SMB only as installed" in r.message
                                    for r in out.run.results))
                self.assertEqual(out.debug["adisk_recheck"]["result"], "rechecked")
                self.assertIs(out.debug["adisk_recheck"]["fixed"], True)
                self.assertEqual(out.debug["adisk_recheck"]["waited_sec"], float(len(resolves)))
                # The run passes, so only its event records the recheck.
                finished = doctor_finished_fields(out.run.results, out.run.fatal, out.debug)
                self.assertIs(finished["adisk_recheck"]["fixed"], True)
                self.assertFalse(finished["fatal"])

    def test_doctor_fails_an_adisk_record_that_stays_wrong_until_the_deadline(self) -> None:
        out = self.run_rechecked_afp(lambda: "0x83")
        self.assertTrue(out.run.fatal)
        self.assertEqual(sum(out.clock.sleeps), doctor_steps_module.DOCTOR_ADISK_RECHECK_DEADLINE_SECONDS)
        self.assertFalse(any("was out of date" in r.message for r in out.run.results))
        self.assertTrue(any("although the device's installed setting turns" in m for m in out.fails), out.fails)
        self.assertIs(out.debug["adisk_recheck"]["fixed"], False)

    def test_doctor_keeps_the_first_browse_when_the_record_does_not_answer_again(self) -> None:
        # No answer is no evidence: the browse's other records stand, and
        # only the AFP flag it showed fails.
        out = self.run_rechecked_afp(lambda: None)
        self.assertTrue(out.run.fatal)
        self.assertFalse(any("was out of date" in r.message for r in out.run.results))
        self.assertEqual([m for m in out.fails if "Bonjour" in m and "advertises AFP" not in m], [])
        self.assertTrue(any(r.status == "PASS" and "_adisk._tcp TXT includes Time Machine system flags" in r.message
                            for r in out.run.results))

    def test_doctor_recheck_stays_inside_its_deadline_with_several_stale_records(self) -> None:
        # Two of the device's records still differ and never answer: each
        # resolve gets only the time left, so the wait ends at the deadline.
        snapshot = self.adisk_snapshot("0x83")
        record = next(r for r in snapshot.resolved if r.service_type.startswith("_adisk."))
        instance = next(i for i in snapshot.instances if i.service_type.startswith("_adisk."))
        renamed = replace(record, name="Home (2)", properties=dict(record.properties))
        snapshot = replace(
            snapshot,
            resolved=[*snapshot.resolved, renamed],
            instances=[*snapshot.instances, replace(instance, name="Home (2)")],
        )
        expected = BonjourExpectedIdentity("Home", "home", None, AfpExpectation(False, "installed"))
        clock = FakeClock()
        timeouts: list[int] = []

        def resolve(_instance, timeout_ms):
            timeouts.append(timeout_ms)
            clock.advance(timeout_ms / 1000)
            return None, None

        query = mock.Mock(recheck_cached_txt=mock.Mock(return_value=(1, 1)), resolve_detailed=mock.Mock(side_effect=resolve))
        own_host = doctor_steps_module._canonical_bonjour_host(record.hostname)
        with mock.patch("timecapsulesmb.checks.doctor_steps._clock", clock):
            result, recheck = doctor_steps_module._recheck_stale_adisk(snapshot, expected, own_host, query)

        self.assertEqual(recheck["instances"], 2)
        self.assertIs(recheck["fixed"], False)
        self.assertEqual(clock.now - clock.start, doctor_steps_module.DOCTOR_ADISK_RECHECK_DEADLINE_SECONDS)
        self.assertLess(min(timeouts), doctor_steps_module.DOCTOR_ADISK_RECHECK_RESOLVE_MS, "the last resolve is cut short")
        self.assertEqual(result.resolved, snapshot.resolved, "nothing answered, so the browse stands")

    def test_doctor_does_not_wait_when_nothing_could_be_rechecked(self) -> None:
        for counts, result in ((None, "unsupported"), ((0, 0), "nothing_cached"), ((1, 0), "refused"),
                               (RuntimeError("dns-sd failed"), "error")):
            with self.subTest(result=result):
                out = self.run_rechecked_afp([], counts)
                self.assertTrue(out.run.fatal)
                out.recheck.assert_called_once()
                out.resolve.assert_not_called()
                self.assertEqual(out.clock.sleeps, [])
                self.assertEqual(out.debug["adisk_recheck"]["result"], result)
                if result == "error":
                    self.assertEqual(out.debug["adisk_recheck"]["error"], "dns-sd failed")

    def test_doctor_rechecks_nothing_when_the_record_matches_or_the_setting_is_unknown(self) -> None:
        out = self.run_rechecked_afp([], first="0x82")
        self.assertFalse(out.run.fatal, out.fails)
        out.recheck.assert_not_called()
        self.assertNotIn("adisk_recheck", out.debug)
        # Without the installed setting, a mismatch may be a setting not yet
        # installed: nothing to re-check against.
        values = self.valid_doctor_values(TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home",
                                          TC_MDNS_ADVERTISE_AFP="false")
        recheck = mock.Mock(return_value=(1, 1))
        run, _debug, _browse, _ = self.run_selected_bonjour(
            self.adisk_snapshot("0x83"), values=values, recheck_cached_txt=recheck,
            deployed_version=self.installed_settings(values, without=("MDNS_ADVERTISE_AFP",)),
        )
        self.assertTrue(run.fatal)
        recheck.assert_not_called()

    def test_run_doctor_checks_resolves_expected_smb_when_browse_misses_instance(self) -> None:
        values = self.valid_doctor_values(
            TC_HOST="root@10.0.0.2",
            TC_MDNS_INSTANCE_NAME="Home",
            TC_MDNS_HOST_LABEL="home",
            TC_NETBIOS_NAME="Home",
        )
        airport_instance = BonjourServiceInstance("_airport._tcp.local.", "Home", "Home._airport._tcp.local.")
        adisk_instance = BonjourServiceInstance("_adisk._tcp.local.", "Home", "Home._adisk._tcp.local.")
        airport_record = BonjourResolvedService(
            "Home",
            "home.local",
            "_airport._tcp.local.",
            port=5009,
            ipv4=["10.0.0.2"],
        )
        adisk_record = BonjourResolvedService(
            "Home",
            "home.local",
            "_adisk._tcp.local.",
            port=9,
            properties={
                "sys": "waMA=80:EA:96:E6:58:68,adVF=0x1010",
                "adVF": "0x1010",
                "dk2": "adVF=0x82,adVN=Data,adVU=117b94b1-3cf3-5600-b192-cc0dd671b852",
            },
        )
        diagnostics = BonjourDiscoveryDiagnostics(
            service=None,
            service_types=["_airport._tcp.local.", "_smb._tcp.local.", "_adisk._tcp.local."],
            timeout_sec=6.0,
            elapsed_sec=6.0,
            ip_version="V4Only",
            instance_count=2,
            resolved_count=2,
            pending_count=0,
            service_added_count=1,
            service_updated_count=0,
            resolve_attempt_count=1,
            resolve_success_count=1,
            resolve_error_count=0,
            instances=[airport_instance, adisk_instance],
            resolved=[airport_record, adisk_record],
        )
        resolved_smb = BonjourResolvedService(
            "Home",
            "home.local",
            "_smb._tcp.local.",
            port=445,
            ipv4=["10.0.0.2"],
            fullname="Home._smb._tcp.local.",
        )
        resolve_mock = mock.Mock(return_value=(resolved_smb, None))
        debug_fields: dict[str, object] = {}

        run = self.run_doctor_with_mocks(
            values,
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot([airport_instance, adisk_instance], [airport_record, adisk_record]), None, diagnostics)
                ),
                "timecapsulesmb.checks.doctor_steps.resolve_smb_instance": resolve_mock,
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(side_effect=OSError("no dns")),
            },
        )

        self.assertFalse(run.fatal)
        self.assertNotIn("bonjour_native_dns_sd", debug_fields)
        self.assertNotIn("bonjour_native_dns_sd_error", debug_fields)
        self.assertEqual(resolve_mock.call_count, 2)
        first_resolve = resolve_mock.call_args_list[0]
        resolved_instance = first_resolve.args[0]
        self.assertEqual(resolved_instance, build_expected_smb_instance("Home"))
        self.assertEqual(first_resolve.kwargs["target_ip"], "10.0.0.2")
        self.assertEqual(first_resolve.kwargs["family"], "ipv4")
        self.assertIsNone(first_resolve.kwargs["interfaces"])
        self.assertIn("targeted query", first_resolve.kwargs["missing_message"])
        messages = [result.message for result in run.results]
        self.assertIn(
            "Bonjour IPv4: Bonjour browse did not observe expected _smb._tcp instance 'Home'; targeted resolve succeeded",
            messages,
        )
        self.assertIn("Bonjour IPv4: resolved expected _smb._tcp instance 'Home' by targeted query", messages)
        self.assertIn("Bonjour IPv4: resolved _smb._tcp instance 'Home' to home.local:445", messages)
        self.assertIn("Bonjour IPv4: resolved Bonjour host home.local to 10.0.0.2 from service record", messages)

    def test_run_doctor_checks_fails_when_targeted_smb_resolve_returns_wrong_ip(self) -> None:
        values = self.valid_doctor_values(
            TC_HOST="root@10.0.0.2",
            TC_MDNS_INSTANCE_NAME="Home",
            TC_MDNS_HOST_LABEL="home",
            TC_NETBIOS_NAME="Home",
        )
        wrong_smb = BonjourResolvedService(
            "Home",
            "home.local",
            "_smb._tcp.local.",
            port=445,
            ipv4=["10.0.0.99"],
            fullname="Home._smb._tcp.local.",
        )
        debug_fields: dict[str, object] = {}

        run = self.run_doctor_with_mocks(
            values,
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot([], []), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.resolve_smb_instance": mock.Mock(return_value=(wrong_smb, None)),
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.discovery.bonjour.command_exists": mock.Mock(
                    return_value=False
                ),
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(side_effect=OSError("no dns")),
            },
        )

        self.assertTrue(run.fatal)
        self.assertTrue(
            any(
                result.status == "FAIL"
                and result.message == "Bonjour IPv4: Bonjour host home.local resolved to 10.0.0.99, expected 10.0.0.2"
                for result in run.results
            )
        )
        self.assertIn("bonjour_expected", debug_fields)

    def test_run_doctor_checks_fails_when_browse_and_targeted_smb_resolve_miss(self) -> None:
        values = self.valid_doctor_values(
            TC_HOST="root@10.0.0.2",
            TC_MDNS_INSTANCE_NAME="Home",
            TC_MDNS_HOST_LABEL="home",
            TC_NETBIOS_NAME="Home",
        )
        resolve_error = CheckResult(
            "FAIL",
            "expected _smb._tcp instance 'Home' was not discovered and could not be resolved by targeted query",
        )
        debug_fields: dict[str, object] = {}

        run = self.run_doctor_with_mocks(
            values,
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot([], []), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.resolve_smb_instance": mock.Mock(return_value=(None, resolve_error)),
            },
        )

        self.assertTrue(run.fatal)
        messages = [result.message for result in run.results]
        self.assertIn("Bonjour IPv4: no discovered _smb._tcp instance matched expected device instance 'Home'", messages)
        self.assertIn(
            "Bonjour IPv4: expected _smb._tcp instance 'Home' was not discovered and could not be resolved by targeted query",
            messages,
        )

    OFF_NETWORK = (LocalInterfaceNetwork("en0", "192.168.50.10", ipaddress.ip_network("192.168.50.0/24")),)
    OFF_NETWORK_BONJOUR_SKIP = (
        "Bonjour check skipped; this computer (192.168.50.0/24) is not on the device's network (10.0.0.0/24). "
        "Bonjour only reaches devices on the same network, so SMB is checked by address instead"
    )

    def _run_doctor_bonjour_miss(self, *, local_networks, resolved=None, debug_fields=None, target_host="root@10.0.0.2", **kwargs):
        """Doctor where Bonjour finds nothing for the device unless `resolved` is given."""
        values = self.valid_doctor_values(
            TC_HOST=target_host,
            TC_MDNS_INSTANCE_NAME="Home",
            TC_MDNS_HOST_LABEL="home",
            TC_NETBIOS_NAME="Home",
        )
        resolve_error = CheckResult(
            "FAIL",
            "expected _smb._tcp instance 'Home' was not discovered and could not be resolved by targeted query",
        )
        extra_patches = {
            "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                return_value=(BonjourDiscoverySnapshot([], []), None, None)
            ),
            "timecapsulesmb.checks.doctor_steps.resolve_smb_instance": mock.Mock(
                return_value=(resolved, None) if resolved is not None else (None, resolve_error)
            ),
            **kwargs.pop("extra_patches", {}),
        }
        kwargs.setdefault("ssh_login", mock.Mock(status="PASS", message="ssh ok"))
        return self.run_doctor_with_mocks(
            values,
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            skip_smb=True,
            debug_fields=debug_fields,
            local_networks=local_networks,
            extra_patches=extra_patches,
            **kwargs,
        )

    def test_bonjour_miss_off_the_device_network_is_one_skip(self) -> None:
        debug_fields: dict[str, object] = {}
        nbns = mock.Mock(return_value=self._nbns_query_timeout())

        run = self._run_doctor_bonjour_miss(
            local_networks=self.OFF_NETWORK,
            debug_fields=debug_fields,
            client_source="192.168.50.10",
            extra_patches={"timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": nbns},
        )

        self.assertFalse(run.fatal)
        bonjour = [result for result in run.results if result.message.startswith("Bonjour")]
        self.assertEqual([(result.status, result.message) for result in bonjour], [("SKIP", self.OFF_NETWORK_BONJOUR_SKIP)])
        self.assertEqual(bonjour[0].details["code"], BONJOUR_OFF_LINK_CODE)
        self.assertIn(f"advertised Bonjour instance: unavailable ({self.OFF_NETWORK_BONJOUR_SKIP})",
                      [result.message for result in run.results])
        self.assertEqual(debug_fields["bonjour_link"], {
            "verdict": "separate",
            "source": "device_ifconfig",
            "families": ["ipv4"],
            "device_networks": ["10.0.0.0/24"],
            "local_networks": ["192.168.50.0/24"],
            "detail": None,
            "skipped": ["bonjour"],
        })
        self.assertNotIn("bonjour_discovery", debug_fields)
        # NBNS's off-subnet check reuses the same ifconfig.
        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "SKIP")
        run.mocks.probe_device_networks_conn.assert_called_once()

    def test_off_network_bonjour_skip_accounts_for_selected_results_in_each_family(self):
        for family in ("ipv4", "ipv6"):
            for scenario in ("wrong_port", "wrong_host", "wrong_address", "foreign", "unresolved", "absent", "query_error", "targeted_query_error", "valid"):
                with self.subTest(family=family, scenario=scenario):
                    address = "10.0.0.2" if family == "ipv4" else "fd00::2"
                    values = self.valid_doctor_values(TC_HOST="root@" + address, TC_MDNS_INSTANCE_NAME="Home", TC_MDNS_HOST_LABEL="home")
                    ip = "10.0.0.99" if family == "ipv4" else "fd00::99"
                    snapshot = self.selected_snapshot(
                        host="foreign.local" if scenario in {"wrong_host", "foreign"} else "home.local",
                        ipv4=((ip if scenario in {"wrong_address", "foreign"} else address),) if family == "ipv4" else (),
                        ipv6=((ip if scenario in {"wrong_address", "foreign"} else address),) if family == "ipv6" else (),
                        port=1445 if scenario == "wrong_port" else 445)
                    if scenario in {"unresolved", "absent", "query_error", "targeted_query_error"}:
                        snapshot.resolved = []
                    if scenario in {"absent", "query_error", "targeted_query_error"}:
                        snapshot.instances = []
                    error = CheckResult("FAIL", "Bonjour query failed") if scenario == "query_error" else None
                    run, _debug, browse, _diagnostics = self.run_selected_bonjour(snapshot, values=values,
                        local_networks=self.OFF_NETWORK, discovery_error=error,
                        extra={"timecapsulesmb.discovery.bonjour.BonjourQuery.resolve": mock.Mock(side_effect=RuntimeError("targeted query failed")),
                               "timecapsulesmb.checks.doctor_steps.resolve_smb_instance": resolve_smb_instance}
                              if scenario == "targeted_query_error" else None)
                    skipped = scenario == "absent"
                    self.assertEqual(run.fatal, scenario != "valid" and not skipped)
                    self.assertEqual(any(r.details.get("code") == BONJOUR_OFF_LINK_CODE for r in run.results), skipped)
                    browse.assert_called_once()

    def test_bonjour_miss_on_the_device_network_still_fails(self) -> None:
        debug_fields: dict[str, object] = {}

        run = self._run_doctor_bonjour_miss(local_networks=SAME_NETWORK_LOCAL_NETWORKS, debug_fields=debug_fields)

        self.assertTrue(run.fatal)
        self.assertIn(
            "Bonjour IPv4: expected _smb._tcp instance 'Home' was not discovered and could not be resolved by targeted query",
            [result.message for result in run.results if result.status == "FAIL"],
        )
        self.assertEqual(debug_fields["bonjour_link"]["verdict"], "shared")
        self.assertEqual(debug_fields["bonjour_link"]["skipped"], [])

    def test_bonjour_miss_still_fails_when_the_networks_cannot_be_compared(self) -> None:
        ipv6_only = (LocalInterfaceNetwork("en0", "2001:db8:9::10", ipaddress.ip_network("2001:db8:9::/64")),)
        debug_fields: dict[str, object] = {}

        run = self._run_doctor_bonjour_miss(local_networks=ipv6_only, debug_fields=debug_fields)

        self.assertTrue(run.fatal)
        self.assertFalse(any(result.status == "SKIP" and result.message.startswith("Bonjour") for result in run.results))
        self.assertEqual(debug_fields["bonjour_link"]["verdict"], "unknown")

    def test_bonjour_record_of_another_device_still_fails_off_the_device_network(self) -> None:
        # Records that were seen but do not match are a real problem wherever this computer is.
        other_device = BonjourResolvedService(
            "Home", "other-home.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.99"], fullname="Home._smb._tcp.local.",
        )
        debug_fields: dict[str, object] = {}

        run = self._run_doctor_bonjour_miss(local_networks=self.OFF_NETWORK, resolved=other_device, debug_fields=debug_fields)

        self.assertTrue(run.fatal)
        failures = [result.message for result in run.results if result.status == "FAIL"]
        self.assertTrue(any("belongs to another device" in message for message in failures), failures)
        self.assertNotIn("bonjour_link", debug_fields)

    WAN_SIDE = (LocalInterfaceNetwork("en0", "192.168.1.170", ipaddress.ip_network("192.168.1.0/24")),)
    ROUTER_LAN = (LocalInterfaceNetwork("en0", "10.0.1.20", ipaddress.ip_network("10.0.1.0/24")),)

    def _run_doctor_against_router(self, *, local_networks, plan_text=None, **kwargs):
        """Doctor against a router-mode device whose link plan shares disks on
        10.0.1.0/24 only. Records what ran from this computer."""
        mdns = ReadinessProbeResult(
            ready=True,
            detail="managed mDNS registrant active",
            steps=(
                ProbeStepResult("mdns_process", "pass", "discovery process is running"),
                ProbeStepResult("native_nbns", "pass", "Apple wcifsnd is ready on UDP 137 and 138"),
            ),
            link_plan=_parse_link_plan(router_plan() if plan_text is None else plan_text),
        )
        calls = SimpleNamespace(
            discover=mock.Mock(return_value=(BonjourDiscoverySnapshot([], []), None, None)),
            nbns=mock.Mock(return_value=CheckResult("PASS", "native NBNS resolved")),
            listing=mock.Mock(return_value=self.smb_listing_result()),
        )
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            mdns_probe=mdns,
            local_networks=local_networks,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": calls.discover,
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": calls.nbns,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": calls.listing,
                "timecapsulesmb.checks.doctor_steps.resolve_smb_instance": mock.Mock(
                    return_value=(None, CheckResult("FAIL", "expected _smb._tcp instance was not discovered")),
                ),
            },
            **kwargs,
        )
        return run, calls

    def test_doctor_from_the_wan_side_fails_first_and_checks_nothing_from_here(self) -> None:
        with mock.patch("timecapsulesmb.core.install.sys.platform", "linux"):
            run, calls = self._run_doctor_against_router(local_networks=self.WAN_SIDE)

        self.assertTrue(run.fatal)
        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual([result.details.get("code") for result in failures], [DOCTOR_CODE_CLIENT_ON_UNSHARED_NETWORK])
        self.assertTrue(failures[0].message.startswith(
            "this computer is on the device's internet (WAN) side (192.168.1.0/24), where the device does not share its disks"
        ))
        # Nothing that needs this computer on a disk network ran, and no
        # Bonjour, SMB or NBNS result says it failed.
        calls.discover.assert_not_called()
        calls.nbns.assert_not_called()
        calls.listing.assert_not_called()
        run.mocks.check_smb_port.assert_not_called()
        run.mocks.probe_device_networks_conn.assert_not_called()
        self.assertFalse(any(result.message.startswith(("Bonjour", "SMB", "NBNS", "advertised Bonjour")) for result in run.results))
        # Checks that run on the device still report.
        messages = [result.message for result in run.results]
        self.assertTrue(any(message.startswith("active Samba share names:") for message in messages), messages)
        self.assertTrue(any(message == "discovery process is running" for message in messages), messages)

    def test_doctor_over_a_cable_to_the_wan_port_fails_first_by_the_address_it_reached(self) -> None:
        # The Mac's own network is elsewhere; its cable to the WAN port has
        # only self-assigned addresses, so no network tells the links apart.
        plan = router_plan(
            wan_ipv4=None, wan_link_local="169.254.247.225", lan_link_local=None, session_server="169.254.247.225")
        elsewhere = (LocalInterfaceNetwork("en0", "192.168.50.10", ipaddress.ip_network("192.168.50.0/24")),)
        with mock.patch("timecapsulesmb.core.install.sys.platform", "darwin"):
            run, calls = self._run_doctor_against_router(local_networks=elsewhere, plan_text=plan)

        self.assertTrue(run.fatal)
        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual([result.details.get("code") for result in failures], [DOCTOR_CODE_CLIENT_ON_UNSHARED_NETWORK])
        self.assertEqual(failures[0].details["matched_by"], "session_address")
        self.assertTrue(failures[0].message.startswith(
            "this Mac is plugged straight into the device's internet (WAN) port, where the device does not share its disks"
        ))
        calls.discover.assert_not_called()
        calls.nbns.assert_not_called()
        calls.listing.assert_not_called()
        run.mocks.check_smb_port.assert_not_called()
        self.assertFalse(any(result.message.startswith(("Bonjour", "SMB", "NBNS")) for result in run.results))

    UNREACHABLE = CheckResult(
        "FAIL",
        "The device is not answering at 10.0.0.2: neither SSH port 22 nor AirPort ACP port 5009 is reachable (timed out).",
        {"code": "device_unreachable"},
    )

    def run_doctor_against_a_dead_address(self, airports, *, values=None, skip_bonjour=False, browse_error=None):
        query = mock.Mock()
        query.return_value.browse.return_value = (BonjourDiscoverySnapshot([], airports), None)
        query.return_value.browse.side_effect = browse_error
        smb_browse = mock.Mock()
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=self.UNREACHABLE,
            skip_bonjour=skip_bonjour,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.BonjourQuery": query,
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": smb_browse,
            },
        )
        return run, query, smb_browse

    def airport(self, name: str, address: str, mac: str) -> BonjourResolvedService:
        return BonjourResolvedService(
            name=name, hostname=f"{name.replace(' ', '-')}.local", service_type="_airport._tcp.local.", port=5009,
            ipv4=[address], services={"_airport._tcp.local."}, properties={"waMA": mac}, fullname=f"{name}._airport._tcp.local.",
        )

    def test_every_verdict_on_a_silent_device_skips_the_network_checks_of_its_address(self) -> None:
        # Same network, another network, none or unknown: nothing answers at the
        # saved address, so Bonjour, SMB and NBNS checks of it would only fail
        # again, and the AirPorts this computer sees are listed instead.
        for code in ("device_silent", "device_off_network", "client_offline", "device_unreachable"):
            with self.subTest(code=code):
                query = mock.Mock()
                query.return_value.browse.return_value = (BonjourDiscoverySnapshot([], []), None)
                run = self.run_doctor_with_mocks(
                    None,
                    ssh_login=CheckResult("FAIL", "The device is not answering on this network.", {"code": code}),
                    extra_patches={"timecapsulesmb.checks.doctor_steps.BonjourQuery": query},
                )
                self.assertTrue(any(r.details.get("code") == "network_not_checked" for r in run.results))
                run.mocks.check_smb_port.assert_not_called()

    def test_doctor_at_a_dead_address_lists_the_airports_instead_of_repeating_the_failure(self) -> None:
        # Telemetry install 079bca09: the device had moved, and Bonjour and SMB
        # checks of its old address failed again without saying where it was.
        values = {**self.valid_doctor_values(), "TC_AIRPORT_MAC": "64-A5-C3-62-74-71"}
        run, query, smb_browse = self.run_doctor_against_a_dead_address([
            self.airport("AirPort Time Capsule 1", "192.168.178.193", "90:72:40:0A:6F:C0"),
            self.airport("AirPort Time Capsule 3", "192.168.178.75", "64:A5:C3:62:74:71"),
        ], values=values)

        self.assertTrue(run.fatal)
        self.assertEqual([r.details.get("code") for r in run.results if r.status == "FAIL"], ["device_unreachable"])
        skipped = next(r for r in run.results if r.details.get("code") == "network_not_checked")
        self.assertEqual((skipped.status, skipped.message), ("SKIP", "Bonjour, SMB and NBNS checks skipped: nothing answers at 10.0.0.2"))
        smb_browse.assert_not_called()
        run.mocks.check_smb_port.assert_not_called()
        query.return_value.browse.assert_called_once_with("_airport", timeout=2.0)
        seen = next(r for r in run.results if r.message.startswith("AirPorts this computer sees:"))
        self.assertEqual(seen.message, (
            "AirPorts this computer sees: AirPort Time Capsule 1 at 192.168.178.193; "
            "AirPort Time Capsule 3 at 192.168.178.75 (this device)"
        ))
        self.assertEqual(seen.details["airports"][1]["airport_mac"], "64:a5:c3:62:74:71")

    def test_doctor_at_a_dead_address_still_finishes_when_the_airport_list_fails(self) -> None:
        # The list is only a hint: a browse that fails says so and doctor goes on.
        query = mock.Mock()
        query.return_value.browse.side_effect = OSError("dns-sd exited with status 1")
        run = self.run_doctor_with_mocks(
            None,
            ssh_login=self.UNREACHABLE,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.BonjourQuery": query,
                # The step after it is test_doctor_at_a_dead_address_says_when_no_airport_answers_or_bonjour_is_skipped's.
                "timecapsulesmb.checks.doctor_steps._terminal_app_hint": mock.Mock(return_value=""),
            },
        )
        self.assertEqual([r.details.get("code") for r in run.results if r.status == "FAIL"], ["device_unreachable"])
        self.assertIn("could not list the AirPorts this computer sees: dns-sd exited with status 1",
                      [r.message for r in run.results if r.status == "INFO"])
        self.assertTrue(any(r.details.get("code") == "network_not_checked" for r in run.results))

    def test_doctor_with_a_stuck_acpd_reports_it_and_still_checks_the_network(self) -> None:
        # The device answers on port 22, so its address is not dead: Bonjour
        # and SMB may still work, and the ACPd step, which needs SSH, does not run.
        stuck = CheckResult(
            "FAIL",
            "Apple ACPd is broken: the AirPort service does not answer the network, a bug in Apple's firmware. "
            "AirPort ACP port 5009 does not answer at 10.0.0.2 (timed out), while SSH port 22 refused a connection.",
            {"code": "apple_acpd_broken", "acpd_problem": "acp_port_unanswered", "acp_port_error": "timed out"},
        )
        debug_fields: dict[str, object] = {}
        run = self.run_doctor_with_mocks(
            None,
            ssh_login=stuck,
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            debug_fields=debug_fields,
        )

        self.assertEqual([r.details.get("code") for r in run.results if r.status == "FAIL"], ["apple_acpd_broken"])
        self.assertFalse(any(r.details.get("code") == "network_not_checked" for r in run.results))
        run.mocks.check_smb_port.assert_called()
        self.assertEqual(debug_fields["acpd_problems"], ["acp_port_unanswered"])

    def test_doctor_at_a_dead_address_says_when_no_airport_answers_or_bonjour_is_skipped(self) -> None:
        # macOS may be blocking the terminal app: both Bonjour lines end with the step that names its setting.
        with mock.patch("timecapsulesmb.checks.doctor_steps._terminal_app_hint", return_value=" <step>"):
            run, _query, _smb = self.run_doctor_against_a_dead_address([])
            self.assertIn("no AirPort answers Bonjour on this computer's networks <step>", [r.message for r in run.results])
            run, _query, _smb = self.run_doctor_against_a_dead_address([], browse_error=OSError("Bonjour query error -65570"))
            self.assertIn("could not list the AirPorts this computer sees: Bonjour query error -65570 <step>",
                          [r.message for r in run.results])

        run, query, _smb = self.run_doctor_against_a_dead_address([], skip_bonjour=True)
        query.assert_not_called()
        self.assertTrue(any(r.details.get("code") == "network_not_checked" for r in run.results))

    def test_the_terminal_app_step_is_for_a_command_on_a_mac(self) -> None:
        step = (
            ". If AirPort Utility can see the device but this command cannot, and it runs in a terminal app other "
            "than Terminal, such as iTerm2 or Visual Studio Code, macOS is blocking that app: turn it on in System "
            "Settings > Privacy & Security > Local Network"
        )
        for platform, client, expected in (
            ("darwin", {}, step),
            ("darwin", {"TCAPSULE_CLIENT": "homebrew"}, step),
            # The app checks its own Local Network access before Checkup.
            ("darwin", {"TCAPSULE_CLIENT": APP_CLIENT}, ""),
            ("linux", {}, ""),
        ):
            with self.subTest(platform=platform, client=client), mock.patch.dict("os.environ", client), \
                    mock.patch("timecapsulesmb.checks.doctor_steps.sys.platform", platform):
                self.assertEqual(_terminal_app_hint(), expected)

    def test_doctor_from_the_wan_side_fails_even_when_bonjour_and_smb_are_skipped(self) -> None:
        run, calls = self._run_doctor_against_router(local_networks=self.WAN_SIDE, skip_bonjour=True, skip_smb=True)
        self.assertTrue(run.fatal)
        self.assertTrue(any(result.details.get("code") == DOCTOR_CODE_CLIENT_ON_UNSHARED_NETWORK for result in run.results))

    def test_doctor_on_the_router_lan_runs_its_network_checks(self) -> None:
        run, calls = self._run_doctor_against_router(local_networks=self.ROUTER_LAN, skip_smb=True)
        self.assertFalse(any(result.details.get("code") == DOCTOR_CODE_CLIENT_ON_UNSHARED_NETWORK for result in run.results))
        calls.discover.assert_called()

    def test_doctor_uses_the_link_plan_of_the_last_mdns_attempt(self) -> None:
        transient = ReadinessProbeResult(
            ready=False,
            detail="discovery process is not running",
            steps=(ProbeStepResult("mdns_process", "fail", "discovery process is not running"),),
            link_plan=_parse_link_plan(router_plan(status="incomplete")),
        )
        ready = ReadinessProbeResult(
            ready=True,
            detail="managed mDNS registrant active",
            steps=(ProbeStepResult("mdns_process", "pass", "discovery process is running"),),
            link_plan=_parse_link_plan(router_plan()),
        )
        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep"):
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                local_networks=self.WAN_SIDE,
                skip_smb=True,
                extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn": mock.Mock(side_effect=[transient, ready])},
            )
        self.assertTrue(any(result.details.get("code") == DOCTOR_CODE_CLIENT_ON_UNSHARED_NETWORK for result in run.results))

    def test_bonjour_miss_without_ssh_compares_the_device_address(self) -> None:
        debug_fields: dict[str, object] = {}

        run = self._run_doctor_bonjour_miss(
            local_networks=self.OFF_NETWORK, debug_fields=debug_fields, skip_ssh=True, ssh_login=None,
        )

        skip = next(result for result in run.results if result.message.startswith("Bonjour"))
        self.assertEqual(skip.status, "SKIP")
        self.assertIn("is not on the device's network (10.0.0.2)", skip.message)
        self.assertEqual(debug_fields["bonjour_link"]["source"], "device_address")
        self.assertEqual(debug_fields["bonjour_link"]["device_networks"], ["10.0.0.2/32"])
        self.assertEqual(debug_fields["bonjour_link"]["detail"], "SSH checks were not run")
        run.mocks.probe_device_networks_conn.assert_not_called()

    def test_run_doctor_checks_uses_selected_native_records_without_fallback(self):
        run, _debug, browse, _diagnostics = self.run_selected_bonjour(self.selected_snapshot())
        self.assertFalse(run.fatal)
        browse.assert_called_once()
        messages = [r.message for r in run.results]
        self.assertIn("Bonjour IPv4: discovered _smb._tcp instance 'Home'", messages)
        self.assertIn("Bonjour IPv4: resolved _smb._tcp instance 'Home' to home.local:445", messages)
        self.assertIn("Bonjour IPv4: resolved Bonjour host home.local to 10.0.0.2 from service record", messages)
        self.assertFalse(any("fallback" in m for m in messages))

    def test_run_doctor_checks_uses_neutral_targeted_resolve_when_browse_misses_expected_smb(self):
        snapshot = self.selected_snapshot()
        smb = snapshot.resolved.pop(0)
        snapshot.instances = [i for i in snapshot.instances if i.service_type != smb.service_type]
        resolver = mock.Mock(return_value=(smb, None))
        run, _debug, browse, _diagnostics = self.run_selected_bonjour(snapshot, resolver=resolver)
        self.assertFalse(run.fatal)
        browse.assert_called_once()
        self.assertEqual({c.kwargs["family"] for c in resolver.call_args_list}, {"ipv4", "ipv6"})
        self.assertTrue(any("targeted resolve succeeded" in r.message for r in run.results))

    def test_run_doctor_checks_uses_selected_records_for_ip_only_bonjour(self):
        run, _debug, browse, _diagnostics = self.run_selected_bonjour(
            self.selected_snapshot(), extra={"timecapsulesmb.checks.doctor_steps.probe_remote_runtime_naming_identity_conn": mock.Mock(return_value=None)})
        self.assertFalse(run.fatal)
        self.assertTrue(any("matching target IP 10.0.0.2" in r.message for r in run.results))
        browse.assert_called_once()

    def test_run_doctor_checks_one_selected_provider_supplies_both_families(self):
        for provider in ("dns-sd", "zeroconf"):
            with self.subTest(provider=provider):
                run, _debug, browse, _diagnostics = self.run_selected_bonjour(self.selected_snapshot(), provider=provider)
                self.assertFalse(run.fatal)
                browse.assert_called_once()
                addresses = {r.message for r in run.results if "resolved Bonjour host" in r.message}
                self.assertTrue(any("10.0.0.2" in m for m in addresses))
                self.assertTrue(any("fd00::2" in m for m in addresses))

    def test_run_doctor_checks_keeps_wrong_ip_failure_under_either_provider(self):
        for provider in ("dns-sd", "zeroconf"):
            with self.subTest(provider=provider):
                run, debug, browse, diagnostics = self.run_selected_bonjour(self.selected_snapshot(ipv4=("10.0.0.99",)), provider=provider)
                self.assertTrue(run.fatal)
                self.assertTrue(any(r.status == "FAIL" and "10.0.0.99" in r.message and "expected 10.0.0.2" in r.message for r in run.results))
                self.assertIs(debug["bonjour_discovery"], diagnostics)
                browse.assert_called_once()

    def test_run_doctor_checks_uses_ip_only_bonjour_fallback_when_runtime_name_probe_fails(self) -> None:
        run = self.run_doctor_with_mocks(
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_remote_runtime_naming_identity_conn": mock.Mock(side_effect=RuntimeError("probe failed")),
            },
        )

        self.assertFalse(run.fatal)
        self.assertTrue(any(result.status == "WARN" and "runtime naming identity probe skipped: probe failed" in result.message for result in run.results))
        self.assertTrue(any(result.status == "PASS" and "discovered _smb._tcp service matching target IP 10.0.0.2" in result.message for result in run.results))

    def test_run_doctor_checks_accepts_bonjour_record_with_link_local_ip(self) -> None:
        instance = BonjourServiceInstance(
            service_type="_smb._tcp.local.",
            name="Time Capsule Samba 4",
            fullname="Time Capsule Samba 4._smb._tcp.local.",
        )
        record = BonjourResolvedService(
            name="Time Capsule Samba 4",
            hostname="timecapsulesamba4.local",
            service_type="_smb._tcp.local.",
            port=445,
            ipv4=["10.0.0.2", "169.254.44.9"],
        )
        run = self.run_doctor_with_mocks(
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot([instance], [record]), None, None)
                ),
            },
        )

        self.assertFalse(run.fatal)
        self.assertTrue(
            any(
                result.status == "PASS"
                and "resolved Bonjour host timecapsulesamba4.local to 10.0.0.2" in result.message
                for result in run.results
            )
        )
        self.assertFalse(
            any(
                "also advertised link-local IPv4" in result.message or "stale mDNS cache" in result.message
                for result in run.results
            )
        )

    def test_run_doctor_checks_skips_identity_bonjour_without_probe_or_literal_ip(self) -> None:
        run = self.run_doctor_with_mocks(
            self.valid_doctor_values(TC_HOST="root@capsule.local"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_remote_runtime_naming_identity_conn": mock.Mock(side_effect=RuntimeError("probe failed")),
            },
        )

        self.assertFalse(run.fatal)
        self.assertTrue(
            any(
                result.status == "SKIP"
                and "Bonjour identity check skipped; device naming probe unavailable and TC_HOST is not a literal IP" in result.message
                for result in run.results
            )
        )

    def test_run_doctor_checks_keeps_query_failure_with_incomplete_diagnostics(self):
        failure = CheckResult("FAIL", "Bonjour check failed: query failed")
        run, debug, browse, diagnostics = self.run_selected_bonjour(BonjourDiscoverySnapshot([], []), discovery_error=failure)
        self.assertTrue(run.fatal)
        self.assertTrue(any("query failed" in r.message for r in run.results))
        self.assertIs(debug["bonjour_discovery"], diagnostics)
        browse.assert_called_once()

    def test_run_doctor_checks_marks_missing_env_as_fatal(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_local_tools", return_value=[]):
            with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_artifacts", return_value=[]):
                with mock.patch("timecapsulesmb.checks.doctor_steps.check_ssh_login"):
                    with mock.patch("timecapsulesmb.checks.doctor_steps.check_smb_port"):
                        with mock.patch("timecapsulesmb.checks.doctor_steps.check_smb_instance", return_value=[]):
                            with mock.patch("timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing"):
                                with mock.patch("timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed", return_value=[]):
                                    with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=mock.Mock(stdout="")):
                                        results, fatal = run_doctor_checks(self.doctor_config(values, exists=False), repo_root=REPO_ROOT)
        self.assertTrue(fatal)
        self.assertEqual(results[0].status, "FAIL")
        self.assertIn("missing required configuration file", results[0].message)

    def test_check_required_local_tools_reports_each_tool(self) -> None:
        with self.local_tools_present(ssh=True, smb=False):
            results = check_required_local_tools()
        self.assertEqual([r.status for r in results], ["PASS", "FAIL", "PASS"])
        self.assertEqual(
            [r.message for r in results],
            [
                "local tool ssh is installed",
                "missing local tool smbclient, please install smbclient on your computer",
                "local tool ssh-askpass, the SSH password helper, is installed",
            ],
        )

    def test_check_required_local_tools_fails_missing_ssh(self) -> None:
        # Every device command runs the system ssh; require_local_ssh says it is missing.
        with mock.patch("timecapsulesmb.transport.ssh_client.shutil.which", return_value=None):
            results = check_required_local_tools()
        self.assertEqual(
            results[0],
            CheckResult("FAIL", "Local tool ssh is missing; install OpenSSH 8.4 or newer on your computer."),
        )
        self.assertEqual([r.status for r in results[1:]], ["PASS", "PASS"])

    def test_check_required_local_tools_names_each_kind_of_smb_client(self) -> None:
        cases = (
            (smbclient_here(), ("PASS", "local tool smbclient is installed")),
            (smbclient_here(path=None), ("FAIL", "missing local tool smbclient, please install smbclient on your computer")),
            (apple_client_here(), ("PASS", "local tool smbutil is installed")),
            (apple_client_here(path=None), ("FAIL", "missing local tool smbutil (/usr/bin/smbutil), which comes with macOS")),
        )
        for client, expected in cases:
            with self.subTest(kind=client.kind, path=client.path):
                with mock.patch("timecapsulesmb.checks.local_tools.require_local_ssh", return_value="/tested/ssh"), \
                     mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=client):
                    results = check_required_local_tools()
                self.assertEqual((results[1].status, results[1].message), expected)
                # Whether the client is there is all this check asks; doctor tests whether it works.
                client.self_test.assert_not_called()

    @contextmanager
    def local_tools_present(self, *, ssh: bool, smb: bool):
        missing_ssh = SshClientConfigError("Local tool ssh is missing; install OpenSSH 8.4 or newer on your computer.")
        with mock.patch(
            "timecapsulesmb.checks.local_tools.require_local_ssh",
            **({"return_value": "/tested/ssh"} if ssh else {"side_effect": missing_ssh}),
        ), mock.patch(
            "timecapsulesmb.checks.smb.local_smb_client",
            return_value=smbclient_here() if smb else smbclient_here(path=None),
        ):
            yield

    def test_discover_smb_services_detailed_returns_snapshot_and_diagnostics(self) -> None:
        snapshot = BonjourDiscoverySnapshot(
            instances=[BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")],
            resolved=[BonjourResolvedService("Home", "home.local", "_smb._tcp.local.", fullname="Home._smb._tcp.local.")],
        )
        diagnostics = BonjourDiscoveryDiagnostics(
            service="_smb",
            service_types=["_smb._tcp.local."],
            timeout_sec=6.0,
            elapsed_sec=6.0,
            ip_version="V4Only",
            instance_count=1,
            resolved_count=1,
            pending_count=0,
            service_added_count=1,
            service_updated_count=0,
            resolve_attempt_count=1,
            resolve_success_count=1,
            resolve_error_count=0,
            instances=list(snapshot.instances),
            resolved=list(snapshot.resolved),
        )

        with mock.patch("timecapsulesmb.checks.bonjour.discover_snapshot_detailed", return_value=(snapshot, diagnostics)) as discover_mock:
            result, error, result_diagnostics = discover_smb_services_detailed(timeout=3.5)

        discover_mock.assert_called_once_with("_smb", timeout=3.5, target_ip=None, family=None, interfaces=None)
        self.assertIs(result, snapshot)
        self.assertIsNone(error)
        self.assertIs(result_diagnostics, diagnostics)

    def test_discover_smb_services_detailed_can_include_related_bonjour_services(self) -> None:
        snapshot = BonjourDiscoverySnapshot([], [])
        diagnostics = BonjourDiscoveryDiagnostics(
            service=None,
            service_types=["_airport._tcp.local.", "_smb._tcp.local.", "_adisk._tcp.local.", "_device-info._tcp.local."],
            timeout_sec=6.0,
            elapsed_sec=6.0,
            ip_version="V4Only",
            instance_count=0,
            resolved_count=0,
            pending_count=0,
            service_added_count=0,
            service_updated_count=0,
            resolve_attempt_count=0,
            resolve_success_count=0,
            resolve_error_count=0,
        )

        with mock.patch("timecapsulesmb.checks.bonjour.discover_snapshot_detailed", return_value=(snapshot, diagnostics)) as discover_mock:
            result, error, result_diagnostics = discover_smb_services_detailed(timeout=3.5, include_related=True)

        # Every related service but _afpovertcp, whose only extra finds are cached
        # copies of an AFP service the device no longer advertises.
        discover_mock.assert_called_once_with(None, timeout=3.5, target_ip=None, family=None, interfaces=None,
                                              service_types=["_airport._tcp.local.", "_smb._tcp.local.",
                                                             "_adisk._tcp.local.", "_device-info._tcp.local."])
        self.assertIs(result, snapshot)
        self.assertIsNone(error)
        self.assertIs(result_diagnostics, diagnostics)

    def test_discover_smb_services_detailed_passes_target_ip_to_discovery_backend(self) -> None:
        snapshot = BonjourDiscoverySnapshot([], [])
        diagnostics = BonjourDiscoveryDiagnostics(
            service=None,
            service_types=["_smb._tcp.local."],
            timeout_sec=3.5,
            elapsed_sec=3.5,
            ip_version="V4Only",
            instance_count=0,
            resolved_count=0,
            pending_count=0,
            service_added_count=0,
            service_updated_count=0,
            resolve_attempt_count=0,
            resolve_success_count=0,
            resolve_error_count=0,
        )

        with mock.patch("timecapsulesmb.checks.bonjour.discover_snapshot_detailed", return_value=(snapshot, diagnostics)) as discover_mock:
            result, error, result_diagnostics = discover_smb_services_detailed(timeout=3.5, include_related=True, target_ip="10.0.1.77")

        discover_mock.assert_called_once_with(None, timeout=3.5, target_ip="10.0.1.77", family=None, interfaces=None,
                                              service_types=DOCTOR_SERVICE_TYPES)
        self.assertIs(result, snapshot)
        self.assertIsNone(error)
        self.assertIs(result_diagnostics, diagnostics)

    def test_discover_smb_services_detailed_returns_fail_when_discovery_backend_errors(self) -> None:
        with mock.patch("timecapsulesmb.checks.bonjour.discover_snapshot_detailed", side_effect=RuntimeError("zeroconf missing")):
            snapshot, error, diagnostics = discover_smb_services_detailed()
        self.assertIsNone(snapshot)
        self.assertIsNone(diagnostics)
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error.status, "FAIL")
        self.assertIn("zeroconf missing", error.message)

    def test_bonjour_checks_discover_expected_instance_and_target(self) -> None:
        instance = BonjourServiceInstance("_smb._tcp.local.", "Time Capsule Samba 4", "Time Capsule Samba 4._smb._tcp.local.")
        record = BonjourResolvedService("Time Capsule Samba 4", "timecapsulesamba4.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.2"])
        selection = select_smb_instance([instance], expected_instance_name="Time Capsule Samba 4")
        self.assertIsNotNone(selection.instance)
        target = resolve_smb_service_target(record, expected_instance_name="Time Capsule Samba 4")
        self.assertEqual([result.status for result in check_smb_instance(selection)], ["PASS"])
        self.assertEqual(check_smb_service_target(target).status, "PASS")
        self.assertEqual(target.hostname, "timecapsulesamba4.local")

    def test_select_smb_instance_returns_configured_instance_name(self) -> None:
        other = BonjourServiceInstance("_smb._tcp.local.", "Kitchen", "Kitchen._smb._tcp.local.")
        ours = BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")

        selection = select_smb_instance([other, ours], expected_instance_name="Home")
        self.assertIs(selection.instance, ours)

    def test_build_expected_smb_instance_constructs_fullname(self) -> None:
        instance = build_expected_smb_instance("Home")

        self.assertEqual(instance.service_type, "_smb._tcp.local.")
        self.assertEqual(instance.name, "Home")
        self.assertEqual(instance.fullname, "Home._smb._tcp.local.")

    def test_resolve_expected_smb_record_uses_browsed_record_before_targeted_query(self) -> None:
        instance = BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")
        record = BonjourResolvedService("Home", "home.local", "_smb._tcp.local.", fullname="Home._smb._tcp.local.")
        resolver = mock.Mock()

        result = resolve_expected_smb_record(
            [instance],
            [record],
            expected_instance_name="Home",
            target_ip="10.0.1.77",
            family="ipv4",
            interfaces=["10.0.1.42"],
            resolver=resolver,
        )

        self.assertEqual(result.source, "browse")
        self.assertIs(result.instance, instance)
        self.assertIs(result.record, record)
        self.assertIsNone(result.error)
        resolver.assert_not_called()

    def test_resolve_expected_smb_record_targets_expected_instance_when_browse_misses(self) -> None:
        other = BonjourServiceInstance("_smb._tcp.local.", "Kitchen", "Kitchen._smb._tcp.local.")
        record = BonjourResolvedService("Home", "home.local", "_smb._tcp.local.", port=445, ipv4=["10.0.1.77"])
        resolver = mock.Mock(return_value=(record, None))

        result = resolve_expected_smb_record(
            [other],
            [],
            expected_instance_name="Home",
            target_ip="10.0.1.77",
            family="ipv4",
            interfaces=["10.0.1.42"],
            resolver=resolver,
        )

        self.assertEqual(result.source, "targeted_resolve")
        self.assertEqual(result.instance, build_expected_smb_instance("Home"))
        self.assertIs(result.record, record)
        self.assertIsNone(result.error)
        resolver.assert_called_once()
        resolved_instance = resolver.call_args.args[0]
        self.assertEqual(resolved_instance.fullname, "Home._smb._tcp.local.")
        self.assertEqual(resolver.call_args.kwargs["target_ip"], "10.0.1.77")
        self.assertEqual(resolver.call_args.kwargs["family"], "ipv4")
        self.assertEqual(resolver.call_args.kwargs["interfaces"], ["10.0.1.42"])
        self.assertIn("targeted query", resolver.call_args.kwargs["missing_message"])

    def test_select_smb_instance_fails_when_no_record_matches_expected_instance(self) -> None:
        other = BonjourServiceInstance("_smb._tcp.local.", "Kitchen", "Kitchen._smb._tcp.local.")

        selection = select_smb_instance([other], expected_instance_name="Home")
        results = check_smb_instance(selection)
        self.assertEqual([result.status for result in results], ["FAIL", "INFO"])
        self.assertIn("no discovered _smb._tcp instance matched expected device instance 'Home'", results[0].message)
        self.assertIn("'Kitchen'", results[1].message)

    def test_select_resolved_smb_record_prefers_matching_fullname(self) -> None:
        instance = BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")
        wrong = BonjourResolvedService("Home", "wrong.local", "_smb._tcp.local.", fullname="Home (2)._smb._tcp.local.")
        ours = BonjourResolvedService("Home", "home.local", "_smb._tcp.local.", fullname="Home._smb._tcp.local.")

        self.assertIs(select_resolved_smb_record([wrong, ours], instance), ours)

    def test_select_resolved_smb_record_falls_back_to_name_when_fullname_missing(self) -> None:
        instance = BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")
        record = BonjourResolvedService("Home", "home.local", "_smb._tcp.local.")

        self.assertIs(select_resolved_smb_record([record], instance), record)

    def test_resolve_smb_instance_returns_fail_when_service_resolution_fails(self) -> None:
        instance = BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")
        with mock.patch("timecapsulesmb.checks.bonjour.resolve_service_instance", return_value=None) as resolve_mock:
            record, error = resolve_smb_instance(instance)
        resolve_mock.assert_called_once_with(instance, timeout_ms=3000, target_ip=None, family=None, interfaces=None)
        self.assertIsNone(record)
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error.status, "FAIL")
        self.assertIn("could not resolve service target", error.message)

    def test_resolve_smb_instance_passes_target_ip_to_discovery_backend(self) -> None:
        instance = BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")
        resolved = BonjourResolvedService("Home", "home.local", "_smb._tcp.local.", port=445, ipv4=["10.0.1.77"])
        with mock.patch("timecapsulesmb.checks.bonjour.resolve_service_instance", return_value=resolved) as resolve_mock:
            record, error = resolve_smb_instance(instance, target_ip="10.0.1.77")

        resolve_mock.assert_called_once_with(instance, timeout_ms=3000, target_ip="10.0.1.77", family=None, interfaces=None)
        self.assertIs(record, resolved)
        self.assertIsNone(error)

    def test_resolve_smb_service_target_uses_resolved_hostname_and_port(self) -> None:
        record = BonjourResolvedService("Home", "home.local", "_smb._tcp.local.", port=445)
        target = resolve_smb_service_target(record, expected_instance_name="Home")
        self.assertEqual(target.hostname, "home.local")
        self.assertEqual(target.host_label(), "home")
        self.assertEqual(check_smb_service_target(target).status, "PASS")

    def test_resolve_smb_service_target_fails_without_resolved_hostname(self) -> None:
        record = BonjourResolvedService("Home", "", "_smb._tcp.local.", port=445)
        target = resolve_smb_service_target(record, expected_instance_name="Home")
        result = check_smb_service_target(target)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("could not resolve service target", result.message)

    def test_check_bonjour_host_ip_passes_with_dns_resolved_expected_ip(self) -> None:
        addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.1.1", 0))]
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", return_value=addrinfo):
            result = check_bonjour_host_ip("home.local", expected_ip="10.0.1.1")
        self.assertEqual(result.status, "PASS")
        self.assertIn("10.0.1.1", result.message)

    def test_check_bonjour_host_ip_passes_with_service_record_ip_when_dns_fails(self) -> None:
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", side_effect=OSError("no dns")):
            result = check_bonjour_host_ip("home.local", expected_ip="10.0.1.1", record_ips=["10.0.1.1"])
        self.assertEqual(result.status, "PASS")
        self.assertIn("from service record", result.message)

    def test_check_bonjour_host_ip_matches_numeric_and_named_ipv6_scopes(self) -> None:
        with (
            mock.patch("timecapsulesmb.checks.bonjour.resolve_host_ips", return_value=()),
            mock.patch("timecapsulesmb.core.net.socket.if_nametoindex", return_value=17),
        ):
            result = check_bonjour_host_ip(
                "home.local",
                expected_ip="fe80::2%en0",
                record_ips=["fe80::2%17"],
            )

        self.assertEqual(result.status, "PASS")
        self.assertIn("from service record", result.message)

    def test_bonjour_dns_cannot_erase_a_concrete_ipv6_scope_mismatch(self) -> None:
        def resolve(_host, _port, family, _kind):
            return [] if family == socket.AF_INET else [(socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("fe80::2", 0, 0, 18))]

        with (
            mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", side_effect=resolve),
            mock.patch("timecapsulesmb.core.net.socket.if_nametoindex", return_value=17),
            mock.patch("timecapsulesmb.core.net.socket.if_indextoname", side_effect=OSError("use numeric zone")),
        ):
            result = check_bonjour_host_ip("home.local", expected_ip="fe80::2%en0", record_ips=["fe80::2%18"])
        self.assertEqual(result.status, "FAIL")
        self.assertIn("fe80::2%18", result.message)

        with mock.patch("timecapsulesmb.checks.bonjour.resolve_host_ips", return_value=("fe80::2",)):
            result = check_bonjour_host_ip("home.local", expected_ip="fe80::2%17", record_ips=["fe80::2%18"])
        self.assertEqual(result.status, "FAIL")

    def test_check_bonjour_host_ip_fails_when_dns_resolves_wrong_ip(self) -> None:
        addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.1.99", 0))]
        with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", return_value=addrinfo):
            result = check_bonjour_host_ip("home.local", expected_ip="10.0.1.1")
        self.assertEqual(result.status, "FAIL")
        self.assertIn("expected 10.0.1.1", result.message)

    def test_check_authenticated_smb_listing_handles_timeout(self) -> None:
        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch(
                "timecapsulesmb.checks.smb.run_local_capture",
                side_effect=subprocess.TimeoutExpired(cmd=["smbclient"], timeout=20),
            ):
                result = check_authenticated_smb_listing("admin", "pw", "home.local")
        self.assertEqual(result.status, "FAIL")
        self.assertIn("attempt 1 home.local", result.message)
        self.assertIn("timed out", result.message)
        self.assertEqual(result.details["attempts"][0]["outcome"], "timeout")

    def test_run_doctor_checks_respects_skip_flags(self) -> None:
        run = self.run_doctor_with_mocks(
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            skip_ssh=True,
            skip_bonjour=True,
            skip_smb=True,
        )
        run.mocks.check_smb_port.assert_called_once()
        run.mocks.flash_runtime_config_present_conn.assert_not_called()
        run.mocks.read_deployed_version_conn.assert_not_called()
        self.assertFalse(run.fatal)
        self.assertEqual(run.results[0].status, "PASS")
        self.assertIn("configuration file exists", run.results[0].message)

    def test_check_required_local_tools_fails_an_unusable_ssh_password_helper(self) -> None:
        # ssh runs the helper for the device password; a copy that lost its
        # executable bit, or is gone, means a damaged install.
        with tempfile.TemporaryDirectory() as tmp:
            not_executable = Path(tmp) / "ssh-askpass"
            not_executable.write_text("#!/bin/sh\n")
            not_executable.chmod(0o644)
            for helper in (not_executable, Path(tmp) / "missing"):
                with self.subTest(helper=helper.name):
                    with mock.patch("timecapsulesmb.install_validation.SSH_ASKPASS_PATH", helper), \
                         mock.patch("timecapsulesmb.checks.local_tools.require_local_ssh", return_value="/tested/ssh"):
                        results = check_required_local_tools()
                        validate_install_message = validate_ssh_askpass().message
                    self.assertEqual([r.status for r in results], ["PASS", "PASS", "FAIL"])
                    self.assertIn(f"is missing or not executable at {helper}; reinstall TimeCapsuleSMB", results[2].message)
                    # validate-install reports the same check in the same words.
                    self.assertEqual(results[2].message, validate_install_message)

    def test_check_required_local_tools_checks_the_openssl_config_only_where_openssl_refuses_sha1(self) -> None:
        # ssh needs openssl-sha1.cnf only where OpenSSL refuses the Time
        # Capsule's SHA-1 signature; elsewhere it is not reported at all.
        override = {"OPENSSL_CONF": "/pkg/openssl-sha1.cnf", "TCAPSULE_OPENSSL_BASE_CONF": "/etc/pki/tls/openssl.cnf"}
        with tempfile.TemporaryDirectory() as tmp:
            present = Path(tmp) / "openssl-sha1.cnf"
            present.write_text(".include $ENV::TCAPSULE_OPENSSL_BASE_CONF\n")
            cases = (
                ("not needed", {}, present, None),
                ("installed", override, present, "PASS"),
                ("missing", override, Path(tmp) / "gone.cnf", "FAIL"),
            )
            for name, env, config, status in cases:
                with self.subTest(name):
                    with mock.patch("timecapsulesmb.checks.local_tools.require_local_ssh", return_value="/tested/ssh"), \
                         mock.patch("timecapsulesmb.checks.local_tools.sha1_signature_env", return_value=env), \
                         mock.patch("timecapsulesmb.checks.local_tools.SHA1_OPENSSL_CONF_PATH", config):
                        results = check_required_local_tools()
                    openssl = [r for r in results if "OpenSSL config" in r.message]
                    if status is None:
                        self.assertEqual(openssl, [])
                        continue
                    self.assertEqual([r.status for r in openssl], [status])
                    if status == "FAIL":
                        self.assertIn(f"is missing at {config}; reinstall TimeCapsuleSMB", openssl[0].message)
                        self.assertTrue(any(r.status == "FAIL" for r in results))

    def test_run_doctor_checks_reports_local_tools_after_a_valid_config(self) -> None:
        tools = [CheckResult("FAIL", "missing local tool smbclient, please install smbclient on your computer")]
        run = self.run_doctor_with_mocks(
            local_tools=tools,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            mdns_probe=mock.Mock(ready=True, detail="ok"),
            read_active_smb_conf="",
            xattr_result=mock.Mock(status="WARN", message="xattr skipped"),
            smb_port=mock.Mock(status="SKIP", message="port skipped"),
            skip_bonjour=True,
            skip_smb=True,
        )

        self.assertTrue(run.fatal)
        run.mocks.check_required_local_tools.assert_called_once_with()
        self.assertEqual([r for r in run.results if "local tool" in r.message], tools)
        self.assertIn("contains all required settings", run.results[1].message)
        self.assertIs(run.results[2], tools[0])

    def _doctor_without_usable_config(self, config: AppConfig, tool_present):
        ssh_login = mock.Mock()
        with self.local_tools_present(ssh=tool_present("ssh"), smb=tool_present("smbclient")), \
             mock.patch("timecapsulesmb.checks.doctor_steps.check_nsmb_conf", return_value=([], None)):
            with mock.patch("timecapsulesmb.checks.doctor_steps.check_ssh_login", ssh_login):
                with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_artifacts") as artifacts:
                    results, fatal = run_doctor_checks(config, repo_root=REPO_ROOT)
        ssh_login.assert_not_called()
        artifacts.assert_not_called()
        return results, fatal

    def test_run_doctor_checks_missing_env_suggests_configure_and_reports_missing_tools(self) -> None:
        results, fatal = self._doctor_without_usable_config(
            self.doctor_config(self.valid_doctor_values(), exists=False),
            lambda name: name == "ssh",
        )

        self.assertTrue(fatal)
        self.assertEqual(
            [(r.status, r.message) for r in results],
            [
                ("FAIL", f"missing required configuration file: {REPO_ROOT / '.env'}; run the `configure` command before running `doctor`"),
                ("PASS", "local tool ssh is installed"),
                ("FAIL", "missing local tool smbclient, please install smbclient on your computer"),
                ("PASS", "local tool ssh-askpass, the SSH password helper, is installed"),
            ],
        )

    def test_run_doctor_checks_missing_env_reports_present_tools(self) -> None:
        results, fatal = self._doctor_without_usable_config(
            self.doctor_config(self.valid_doctor_values(), exists=False),
            lambda name: True,
        )

        self.assertTrue(fatal)
        self.assertEqual([r.status for r in results], ["FAIL", "PASS", "PASS", "PASS"])
        self.assertEqual(results[1].message, "local tool ssh is installed")

    def test_run_doctor_checks_invalid_env_reports_errors_then_tools(self) -> None:
        values = self.valid_doctor_values()
        del values["TC_HOST"]
        results, fatal = self._doctor_without_usable_config(self.doctor_config(values), lambda name: name != "smbclient")

        self.assertTrue(fatal)
        self.assertEqual(results[0].message, f"configuration file exists: {REPO_ROOT / '.env'}")
        tool_results = [r for r in results if "local tool" in r.message]
        self.assertEqual([r.status for r in tool_results], ["PASS", "FAIL", "PASS"])
        self.assertEqual(tool_results[1].message, "missing local tool smbclient, please install smbclient on your computer")
        config_errors = results[1:results.index(tool_results[0])]
        self.assertTrue(config_errors)
        self.assertTrue(all(r.status == "FAIL" for r in config_errors))

    def run_doctor_with_password_answer(self, matches: bool | None, *, device_reading=None):
        debug_fields: dict[str, object] = {}
        compare = acp_password_answer(matches)
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
            run = self.run_doctor_with_mocks(
                device_reading=device_reading,
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                mdns_probe=mock.Mock(ready=True, detail="ok"),
                read_active_smb_conf="",
                xattr_result=mock.Mock(status="WARN", message="xattr skipped"),
                smb_port=mock.Mock(status="SKIP", message="port skipped"),
                skip_bonjour=True,
                skip_smb=True,
                debug_fields=debug_fields,
            )
        lines = [result for result in run.results if "AirPort admin password" in result.message]
        run.compare = compare
        return run, lines, debug_fields

    def run_doctor_with_a_no_route_read(
        self, client: dict[str, str], smb_port: mock.Mock, extra_patches: dict[str, object] | None = None,
        *, no_route: str = TURNED_DOWN,
    ):
        """SSH works, and the ACP read and port 22 get `no_route` from this
        program. ACPd's own listener answers through SSH: the path from this
        Mac is what fails."""
        with mock.patch.dict("os.environ", client), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=no_route), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=True):
            return self.run_doctor_with_mocks(
                device_reading=AirportAcpReading(
                    password_matches=None, error=f"Could not connect to ACP on 10.0.0.2:5009: {no_route}"),
                ssh_login=mock.Mock(status="PASS", message="ssh ok", details={}),
                mdns_probe=mock.Mock(ready=True, detail="ok"),
                read_active_smb_conf="",
                xattr_result=mock.Mock(status="WARN", message="xattr skipped"),
                extra_patches={"timecapsulesmb.checks.doctor_steps.check_smb_port": smb_port, **(extra_patches or {})},
            )

    def test_doctor_in_an_app_macos_refuses_says_so_once(self) -> None:
        # SSH works, the ACP read and the SMB port do not: Checkup says why.
        smb_port = mock.Mock(side_effect=AssertionError("the SMB port is not checked from a blocked Mac"))
        run = self.run_doctor_with_a_no_route_read({"TCAPSULE_CLIENT": APP_CLIENT}, smb_port)
        block = [result for result in run.results if result.details.get("code") == "acp_no_route"]
        self.assertEqual(len(block), 1)
        self.assertEqual(block[0].status, "FAIL")
        self.assertIn("did not let TimeCapsuleSMB connect to 10.0.0.2", block[0].message)
        self.assertIn("turn off any VPN or firewall", block[0].message)
        # It replaces "could not compare the saved password".
        self.assertFalse(any("could not compare" in result.message for result in run.results))
        skipped = next(result for result in run.results if result.details.get("code") == "network_not_checked")
        self.assertEqual(
            (skipped.status, skipped.message),
            ("SKIP", "Bonjour, SMB and NBNS checks skipped: this Mac refuses TimeCapsuleSMB's connections to 10.0.0.2"),
        )

    def run_blocked_doctor_from_the_command_line(self, client: dict[str, str], **patches: mock.Mock):
        smb_port = mock.Mock(return_value=CheckResult("WARN", "SMB not reachable", {"error": TURNED_DOWN}))
        return self.run_doctor_with_a_no_route_read(client, smb_port, {
            f"timecapsulesmb.checks.{name}": patch for name, patch in patches.items()
        }), smb_port

    def test_doctor_outside_the_app_says_this_mac_refuses_tcapsule(self) -> None:
        # The read that cannot compare the saved password is where doctor
        # meets the refusal: SSH itself passed.
        for client in ({}, {"TCAPSULE_CLIENT": "homebrew"}):
            with self.subTest(client=client):
                run, _smb_port = self.run_blocked_doctor_from_the_command_line(client)
                block = [result for result in run.results if result.details.get("code") == "acp_no_route"]
                self.assertEqual([result.status for result in block], ["FAIL"])
                self.assertIn("did not let tcapsule connect to 10.0.0.2.\n", block[0].message)
                self.assertTrue(block[0].message.endswith(CLI_NO_ROUTE_CHECKS))
                self.assertFalse(any("could not compare" in result.message for result in run.results))

    def test_a_blocked_command_line_doctor_still_checks_the_network(self) -> None:
        # Apple's own programs, such as dns-sd, get through. Only this
        # program's connects to port 445 are left out, as the refusal they
        # repeat.
        bonjour = mock.Mock(wraps=_add_bonjour_results)
        run, smb_port = self.run_blocked_doctor_from_the_command_line({}, **{"doctor._add_bonjour_results": bonjour})
        bonjour.assert_called_once()
        smb_port.assert_called()
        messages = [f"{result.status} {result.message}" for result in run.results]
        self.assertFalse([line for line in messages if "Bonjour, SMB and NBNS checks skipped" in line])
        self.assertTrue([line for line in messages if line.startswith("SKIP SMB port 445 could not be checked at ")], messages)
        self.assertFalse([line for line in messages if line.startswith("FAIL SMB")], messages)

    def test_doctor_that_logged_in_never_says_ssh_is_not_reachable(self) -> None:
        # The compatibility probe's own look at port 22 may be refused here,
        # which would contradict the login that has just passed.
        from timecapsulesmb.device.probe import probe_connection_state

        connection = SshConnection("root@10.0.0.2", "pw", "")
        with mock.patch("timecapsulesmb.device.probe.tcp_connect_error", return_value="[Errno 65] No route to host") as look, \
                mock.patch("timecapsulesmb.device.probe._probe_remote_os_info_conn",
                           return_value=("NetBSD", "6.0", "evbarm", False)), \
                mock.patch("timecapsulesmb.device.probe._probe_remote_elf_endianness_result_conn",
                           return_value=mock.Mock(endianness="little", detail=None)), \
                mock.patch("timecapsulesmb.device.probe.probe_remote_airport_identity_conn",
                           return_value=mock.Mock(model="TimeCapsule8,119", syap="119", airport_mac=None)):
            self.assertEqual(probe_connection_state(connection).probe_result.error, "SSH is not reachable yet.")
            look.reset_mock()
            state = probe_connection_state(connection, ssh_works=True)
        look.assert_not_called()
        self.assertTrue(state.probe_result.ssh_authenticated)
        # Doctor asks for the second form.
        probe = mock.Mock(return_value=state)
        self.run_blocked_doctor_from_the_command_line({}, **{"doctor_steps.probe_connection_state": probe})
        probe.assert_called_once()
        self.assertEqual(probe.call_args.kwargs, {"ssh_works": True})

    def test_doctor_checks_the_network_after_a_no_route_read_that_looked_for_the_device(self) -> None:
        # As on Linux, which refuses no program this way: the network checks
        # run and show the real cause.
        for client in ({}, {"TCAPSULE_CLIENT": "homebrew"}):
            with self.subTest(client=client):
                smb_port = mock.Mock(return_value=CheckResult("WARN", "SMB not reachable at 10.0.0.2:445"))
                run = self.run_doctor_with_a_no_route_read(client, smb_port, no_route="[Errno 113] No route to host")
                self.assertFalse(any(result.details.get("code") == "acp_no_route" for result in run.results))
                self.assertFalse(any(result.details.get("code") == "network_not_checked" for result in run.results))
                self.assertTrue(any("could not compare" in result.message for result in run.results))
                smb_port.assert_called()

    def test_doctor_keeps_a_read_that_merely_failed_as_unknown(self) -> None:
        # A timeout says nothing of this Mac, and a refusal that a connect
        # gets past by now is over.
        for error, retry in (("ACP receive failed: timed out", TURNED_DOWN),
                             (f"Could not connect to ACP on 10.0.0.2:5009: {TURNED_DOWN}", None)):
            with self.subTest(error=error, retry=retry), \
                    mock.patch.dict("os.environ", {"TCAPSULE_CLIENT": APP_CLIENT}), \
                    mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=retry), \
                    mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=True):
                _run, lines, _debug = self.run_doctor_with_password_answer(
                    None, device_reading=AirportAcpReading(password_matches=None, error=error),
                )
                self.assertEqual([line.status for line in lines], ["INFO"])

    def test_doctor_skips_the_network_checks_after_an_ssh_line_that_found_a_block(self) -> None:
        block = CheckResult("FAIL", "This Mac did not let TimeCapsuleSMB connect to 10.0.0.2", {"code": "acp_no_route"})
        with mock.patch.dict("os.environ", {"TCAPSULE_CLIENT": APP_CLIENT}):
            run = self.run_doctor_with_mocks(ssh_login=block)
        skipped = next(result for result in run.results if result.details.get("code") == "network_not_checked")
        self.assertEqual(skipped.message, "Bonjour, SMB and NBNS checks skipped: this Mac refuses TimeCapsuleSMB's connections to 10.0.0.2")
        run.mocks.check_smb_port.assert_not_called()

    def test_doctor_lists_the_airports_after_a_link_local_address_on_a_missing_interface(self) -> None:
        # The AirPorts it sees show the address to use instead.
        gone = CheckResult("FAIL", "The address fe80::1%en8 is on a network connection this Mac no longer has (en8): ...",
                           {"code": "link_local_interface_gone"})
        query = mock.Mock()
        query.return_value.browse.return_value = (BonjourDiscoverySnapshot([], []), None)
        run = self.run_doctor_with_mocks(
            ssh_login=gone, extra_patches={"timecapsulesmb.checks.doctor_steps.BonjourQuery": query},
        )
        self.assertTrue(any(result.message.startswith("Bonjour, SMB and NBNS checks skipped: nothing answers at")
                            for result in run.results))
        query.return_value.browse.assert_called_once()

    def test_doctor_uses_the_apps_earlier_read_instead_of_reading_again(self) -> None:
        expected = {True: "PASS", False: "WARN", None: "INFO"}
        for matches, status in expected.items():
            with self.subTest(matches=matches):
                # The device would answer the opposite way if it were asked.
                run, lines, debug_fields = self.run_doctor_with_password_answer(
                    not matches, device_reading=acp_reading(matches),
                )
                run.compare.assert_not_called()
                self.assertEqual([line.status for line in lines], [status])
                self.assertEqual(debug_fields["sypw_check"], {True: "match", False: "mismatch", None: "unknown"}[matches])

    def test_doctor_passes_a_saved_password_that_matches_the_device(self) -> None:
        _run, lines, debug_fields = self.run_doctor_with_password_answer(True)
        self.assertEqual([(line.status, line.message) for line in lines],
                         [("PASS", "the saved password is the AirPort admin password")])
        self.assertEqual(debug_fields["sypw_check"], "match")

    def test_doctor_warns_about_a_saved_password_acp_would_reject_and_keeps_checking(self) -> None:
        # A password right in its first 8 characters logs in over SSH, so file
        # sharing still works: a warning, and the other checks still run.
        run, lines, debug_fields = self.run_doctor_with_password_answer(False)
        self.assertEqual([line.status for line in lines], ["WARN"])
        self.assertIn("tcapsule configure", lines[0].message)
        self.assertEqual(debug_fields["sypw_check"], "mismatch")
        self.assertTrue(any(result.message == "xattr skipped" for result in run.results))

    def test_doctor_reports_a_password_it_cannot_compare_as_info(self) -> None:
        _run, lines, debug_fields = self.run_doctor_with_password_answer(None)
        self.assertEqual([line.status for line in lines], ["INFO"])
        self.assertEqual(debug_fields["sypw_check"], "unknown")

    def test_doctor_has_no_password_line_for_key_authentication(self) -> None:
        sink = DoctorSink(on_result=None, debug_fields={})
        compare = mock.Mock()
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
            _add_admin_password_result(SshConnection("root@10.0.0.2", "", "-o foo"), sink)
        self.assertEqual(sink.results, [])
        compare.assert_not_called()

    def test_run_doctor_checks_ignores_legacy_name_env_values(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "bad host label",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_local_tools", return_value=[]):
                with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_artifacts", return_value=[]):
                    with mock.patch(
                        "timecapsulesmb.checks.doctor_steps.check_smb_port",
                        return_value=CheckResult("PASS", "SMB reachable at 10.0.0.2:445"),
                    ):
                        results, fatal = run_doctor_checks(
                            self.doctor_config(values),
                            repo_root=REPO_ROOT,
                            skip_ssh=True,
                            skip_bonjour=True,
                            skip_smb=True,
                        )
        self.assertFalse(fatal)
        self.assertFalse(any("TC_MDNS_HOST_LABEL is invalid" in result.message for result in results))

    def test_run_doctor_checks_does_not_require_saved_airport_syap(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
        }
        with tempfile.TemporaryDirectory() as tmp:
            config = AppConfig.from_values(
                values,
                path=Path(tmp) / ".env",
                exists=True,
                file_values=values,
            )
            with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_local_tools", return_value=[]):
                with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_artifacts", return_value=[]):
                    with mock.patch(
                        "timecapsulesmb.checks.doctor_steps.check_smb_port",
                        return_value=CheckResult("PASS", "SMB reachable at 10.0.0.2:445"),
                    ):
                        results, fatal = run_doctor_checks(
                            config,
                            repo_root=REPO_ROOT,
                            skip_ssh=True,
                            skip_bonjour=True,
                            skip_smb=True,
                        )
        self.assertFalse(fatal)
        self.assertFalse(any(
            "Missing required setting" in result.message and "TC_AIRPORT_SYAP" in result.message
            for result in results
        ))

    def test_run_doctor_checks_ignores_stale_net_iface(self) -> None:
        run = self.run_doctor_with_mocks(
            self.valid_doctor_values(TC_NET_IFACE="bridge9"),
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
        )
        self.assertFalse(run.fatal)
        self.assertFalse(any("TC_NET_IFACE is invalid" in result.message for result in run.results))

    def test_run_doctor_checks_uses_precomputed_connection(self) -> None:
        connection = SshConnection("root@10.0.0.9", "pw", "-o injected")
        run = self.run_doctor_with_mocks(
            ssh_login=CheckResult("PASS", "ssh ok"),
            read_active_smb_conf="",
            xattr_result=CheckResult("WARN", "xattr skipped"),
            smb_port=CheckResult("PASS", "445 ok"),
            connection=connection,
            skip_bonjour=True,
            skip_smb=True,
        )
        self.assertFalse(run.fatal)
        self.assertTrue(any(result.status == "PASS" and result.message == "ssh ok" for result in run.results))
        run.mocks.check_ssh_login.assert_called_once_with(connection)

    def test_run_doctor_checks_reports_managed_mdns_takeover_state(self) -> None:
        debug_fields: dict[str, object] = {}
        log_tail_mock = mock.Mock(return_value={
            "remote_rc_local_log_tail": "rc log",
            "remote_discovery_log_tail": "mdns log",
        })
        ram_diagnostics_mock = mock.Mock(return_value="df /mnt/Memory:\nruntime paths:\nmissing /mnt/Memory/samba4/sbin/smbd")
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            mdns_probe=mock.Mock(ready=False, detail="managed mDNS registrant not active"),
            run_ssh_stdout="[global]\n xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": log_tail_mock,
                "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": ram_diagnostics_mock,
            },
        )
        self.assertTrue(run.fatal)
        self.assertTrue(any("managed mDNS registrant is not active" in result.message for result in run.results))
        self.assertEqual(debug_fields["remote_rc_local_log_tail"], "rc log")
        self.assertEqual(debug_fields["remote_discovery_log_tail"], "mdns log")
        self.assertEqual(debug_fields["remote_runtime_ram_diagnostics"], ram_diagnostics_mock.return_value)
        log_tail_mock.assert_called_once()
        ram_diagnostics_mock.assert_called_once()

    @staticmethod
    def data_disk_log_tails(**overrides: object) -> dict[str, object]:
        timeout_text = (
            "(unavailable: Timed out waiting for ssh command to finish: "
            "/bin/sh -c 'tail -n 80 /Volumes/dk2/.samba4/logs/log.smbd')"
        )
        logs: dict[str, object] = {
            "remote_rc_local_log_tail": "rc log",
            "remote_manager_log_tail": "manager log",
            "remote_payload_log_dir": "/Volumes/dk2/.samba4",
            "remote_smbd_log_tail": timeout_text,
            "remote_discovery_log_tail": timeout_text,
        }
        logs.update(overrides)
        return logs

    def test_data_disk_unresponsive_result_flags_payload_timeouts_when_ramdisk_reads_succeed(self) -> None:
        result = _data_disk_unresponsive_result(self.data_disk_log_tails())

        self.assertIsNotNone(result)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("data disk appears unresponsive", result.message)
        self.assertIn("discovery.log, log.smbd", result.message)
        self.assertIn("/Volumes/dk2/.samba4/logs", result.message)
        self.assertIn("ramdisk reads succeeded", result.message)
        self.assertEqual(result.details["data_disk_timed_out_logs"], ["discovery.log", "log.smbd"])

    def test_data_disk_unresponsive_result_flags_single_payload_log_timeout(self) -> None:
        result = _data_disk_unresponsive_result(
            self.data_disk_log_tails(
                remote_discovery_log_tail="discovery log",
            )
        )

        self.assertIsNotNone(result)
        self.assertIn("log.smbd", result.message)
        self.assertNotIn("mdns.log", result.message)
        self.assertEqual(result.details["data_disk_timed_out_logs"], ["log.smbd"])

    def test_data_disk_unresponsive_result_skips_when_ramdisk_reads_also_time_out(self) -> None:
        timeout_text = "(unavailable: Timed out waiting for ssh command to finish: tail)"
        result = _data_disk_unresponsive_result(
            self.data_disk_log_tails(
                remote_rc_local_log_tail=timeout_text,
                remote_manager_log_tail=timeout_text,
            )
        )

        self.assertIsNone(result)

    def test_data_disk_unresponsive_result_skips_without_payload_log_dir(self) -> None:
        # Without a payload dir the mdns/nbns tails come from ramdisk fallback
        # paths, so timeouts there say nothing about the data disk.
        result = _data_disk_unresponsive_result(
            self.data_disk_log_tails(remote_payload_log_dir="(unavailable from active smb.conf)")
        )

        self.assertIsNone(result)

    def test_data_disk_unresponsive_result_skips_when_payload_reads_fail_without_timeout(self) -> None:
        error_text = "(unavailable: SshError: ssh command failed with rc=255)"
        result = _data_disk_unresponsive_result(
            self.data_disk_log_tails(
                remote_smbd_log_tail=error_text,
                remote_discovery_log_tail=error_text,
            )
        )

        self.assertIsNone(result)

    def test_data_disk_unresponsive_result_skips_when_payload_reads_succeed(self) -> None:
        result = _data_disk_unresponsive_result(
            self.data_disk_log_tails(
                remote_smbd_log_tail="smbd log",
                remote_discovery_log_tail="discovery log",
            )
        )

        self.assertIsNone(result)

    def test_run_doctor_checks_promotes_data_disk_timeouts_to_fail_result(self) -> None:
        debug_fields: dict[str, object] = {}
        log_tail_mock = mock.Mock(return_value=self.data_disk_log_tails())
        run = self.run_doctor_with_mocks(
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[CheckResult("FAIL", "SMB file create failed: NT_STATUS_UNSUCCESSFUL opening remote file")],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": log_tail_mock,
                "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
            },
        )

        self.assertTrue(run.fatal)
        disk_results = [result for result in run.results if "data disk appears unresponsive" in result.message]
        self.assertEqual(len(disk_results), 1)
        self.assertEqual(disk_results[0].status, "FAIL")
        self.assertEqual(debug_fields["remote_payload_log_dir"], "/Volumes/dk2/.samba4")
        log_tail_mock.assert_called_once()

    def unanswered_logs(self) -> dict[str, object]:
        """The data disk did not answer for a log; the RAM disk did."""
        return {"timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn":
                mock.Mock(return_value=self.data_disk_log_tails())}

    def test_a_log_the_disk_did_not_answer_for_adds_nothing_to_a_line_about_a_disk(self) -> None:
        # That line says what to do. "Run disk repair, then power-cycle the
        # device" would contradict it: a repair cannot start beside a stuck
        # process, and unplugging would cut off a disk check or an erase.
        smbd_down = mock.Mock(ready=False, detail="managed smbd is not running")
        stuck = "\n".join((self.HEALTHY_SMBD_ROW, self.STUCK_SMBD_ROW))
        checking = f"{self.HEALTHY_SMBD_ROW}\n 990 1 990 D 2 biowait 0:09.00 fsck_hfs"
        logged = {"timecapsulesmb.checks.doctor_steps.read_disk_errors_conn": mock.Mock(return_value=self.WD_ERRORS)}

        def beside(rows):
            return self.run_doctor_with_process_snapshot(rows, smbd_probe=smbd_down, log_tails=self.data_disk_log_tails())

        def of_disks(*disks, **options):
            extra = {**self.unanswered_logs(), **options.pop("extra", {})}
            return self.checkup_of_disks(disks, smbd=smbd_down, extra=extra, **options)

        for code, checkup in (
            (None, lambda: beside(self.HEALTHY_SMBD_ROW)),
            (None, lambda: of_disks(disk_lists.INTERNAL)),
            ("disk_not_responding", lambda: beside(stuck)),
            ("disk_not_responding", lambda: beside(self.STALLED_DISK_ROWS)),
            ("disk_check_running", lambda: beside(checking)),
            ("disk_smart_failing", lambda: of_disks(*self.smart_failing((disk_lists.INTERNAL,)))),
            ("disk_errors_logged", lambda: of_disks(disk_lists.INTERNAL, extra=logged)),
            ("payload_unreadable_on_disk", lambda: of_disks(
                disk_lists.INTERNAL, manager={"payload_problems": (DISK_PAYLOAD_UNREADABLE,)})),
            ("disk_not_mounting", lambda: of_disks(disk_lists.INTERNAL, manager={"unmounted_since": 900.0})),
        ):
            with self.subTest(code=code):
                run = checkup()
                self.assertTrue(run.fatal)
                codes = {result.details.get("code") for result in run.results}
                if code is not None:
                    self.assertIn(code, codes)
                said = [result for result in run.results if "data disk appears unresponsive" in result.message]
                self.assertEqual(len(said), code is None)

    def test_run_doctor_checks_does_not_add_data_disk_fail_when_log_tails_read_fine(self) -> None:
        debug_fields: dict[str, object] = {}
        log_tail_mock = mock.Mock(
            return_value=self.data_disk_log_tails(
                remote_smbd_log_tail="smbd log",
                remote_discovery_log_tail="discovery log",
            )
        )
        run = self.run_doctor_with_mocks(
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[CheckResult("FAIL", "SMB file create failed: NT_STATUS_UNSUCCESSFUL opening remote file")],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": log_tail_mock,
                "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
            },
        )

        self.assertTrue(run.fatal)
        self.assertFalse(any("data disk appears unresponsive" in result.message for result in run.results))

    STUCK_SMBD_ROW = " 3166 457 457 D 127 biowait 0:00.00 smbd"
    HEALTHY_SMBD_ROW = "  457 146 457 I 20 select 0:00.00 smbd"

    def run_doctor_with_process_snapshot(
        self,
        snapshot: object,
        *,
        smb_listing: CheckResult | None = None,
        manager_started_seconds_ago: float = 400.0,
        ssh_login: object | None = None,
        file_locks: object = "",
        disk_file_locks: object = "",
        lock_waiters: object = "",
        kern_limits: object = "",
        process_table: tuple[str, str] = ("", ""),
        device_reading=None,
        on_stage=None,
        finished: bool = True,
        smbd_probe: object | None = None,
        log_tails: dict[str, object] | None = None,
    ):
        """`snapshot`: the listing's rows, or what the read raises or does.
        `finished`: the listing came back whole (processes.listing_complete)."""
        debug_fields: dict[str, object] = {}
        if finished and isinstance(snapshot, str) and not snapshot.endswith(self.LISTING_END):
            snapshot = f"{snapshot}\n{self.LISTING_END}"
        raises_or_calls = isinstance(snapshot, Exception) or callable(snapshot)
        snapshot_mock = mock.Mock(side_effect=snapshot) if raises_or_calls else mock.Mock(return_value=snapshot)
        order: list[str] = []
        def read_locks(connection, patterns):
            order.append("disk locks" if patterns == FILE_LOCKS_DISK_TDBS else "locks")
            answer = disk_file_locks if patterns == FILE_LOCKS_DISK_TDBS else file_locks
            if isinstance(answer, Exception):
                raise answer
            return answer

        def read_waiters(connection, command):
            order.append("waiters" if "fstat" in command else "waiters without fstat")
            if isinstance(lock_waiters, Exception):
                raise lock_waiters
            return lock_waiters

        locks_mock = mock.Mock(side_effect=read_locks)
        waiters_mock = mock.Mock(side_effect=read_waiters)
        kern_mock = mock.Mock(side_effect=kern_limits) if isinstance(kern_limits, Exception) else mock.Mock(return_value=kern_limits)
        log_tail_mock = mock.Mock(return_value=log_tails or {})
        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                on_stage=on_stage,
                # The device's own SMB check is what a short process table
                # must protect, so these cases run it.
                real_device_smb=True,
                ssh_login=ssh_login or mock.Mock(status="PASS", message="ssh ok"),
                smb_port=mock.Mock(status="PASS", message="445 ok"),
                smb_instance=[],
                smb_listing=smb_listing or self.smb_listing_result(),
                smb_file_ops=[],
                smbd_probe=smbd_probe or mock.Mock(ready=True, detail="managed smbd is ready"),
                mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
                device_reading=device_reading,
                debug_fields=debug_fields,
                extra_patches={
                    "timecapsulesmb.checks.doctor_steps.read_process_snapshot_conn": snapshot_mock,
                    "timecapsulesmb.checks.doctor_steps.read_uninterruptible_processes_conn": mock.Mock(
                        return_value=process_table
                    ),
                    "timecapsulesmb.checks.doctor_steps.read_file_locks_conn": locks_mock,
                    "timecapsulesmb.checks.doctor_steps.read_remote_command_conn": waiters_mock,
                    "timecapsulesmb.checks.doctor_steps.read_kern_limits_conn": kern_mock,
                    "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(
                        return_value=ManagerStartupAgeProbeResult(
                            manager_started_seconds_ago, f"manager started {int(manager_started_seconds_ago)}s ago"
                        )
                    ),
                    "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": log_tail_mock,
                    "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
                },
            )
        run.debug_fields = debug_fields
        run.snapshot = snapshot_mock
        run.file_locks = locks_mock
        run.lock_waiters = waiters_mock
        run.lock_reads = order
        run.kern_limits = kern_mock
        run.log_tails = log_tail_mock
        run.sleep = sleep_mock
        return run

    def connection_shaped_smb_failure(self) -> CheckResult:
        return CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 home.local: NT_STATUS_IO_TIMEOUT",
            {"attempts": [{"server": "home.local", "outcome": "error", "failure": "NT_STATUS_IO_TIMEOUT"}]},
        )

    def test_run_doctor_checks_reports_stuck_smbd_and_skips_authenticated_smb(self) -> None:
        run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, self.STUCK_SMBD_ROW]))

        self.assertTrue(run.fatal)
        # biowait is a wait for the disk's own I/O: the disk stopped responding.
        stuck = [result for result in run.results if result.details.get("code") == "disk_not_responding"]
        self.assertEqual(len(stuck), 1)
        self.assertEqual(stuck[0].status, "FAIL")
        self.assertTrue(stuck[0].message.startswith("A disk on the device has stopped responding"))
        self.assertIn("smbd (pid 3166) waiting on biowait for 127+ s", stuck[0].message)
        self.assertIn("If the disk stops responding again, it may be failing", stuck[0].message)
        self.assertEqual(
            stuck[0].details["stuck_processes"],
            [{"pid": 3166, "name": "smbd", "wchan": "biowait", "sleep_seconds": 127}],
        )
        # The parent smbd still serves, so doctor goes on past the disk, but a
        # Mac's login would wait behind the stuck child: the SMB check says
        # why it does not run.
        skipped = [result for result in run.results if result.status == "SKIP" and "authenticated SMB" in result.message]
        self.assertEqual(len(skipped), 1)
        run.mocks.check_authenticated_smb_listing.assert_not_called()
        run.mocks.probe_managed_smbd_conn.assert_called()
        self.assertIn(self.STUCK_SMBD_ROW.strip(), run.debug_fields["remote_process_snapshot"])
        # The snapshot answered, so the data-disk logs are still worth reading.
        run.log_tails.assert_called_once()
        self.assertIsNone(run.log_tails.call_args.kwargs["skip_data_disk"])

    LOCKF_SMBD_ROW = " 8893 457 457 I 127 lockf 0:00.00 smbd"

    def test_run_doctor_checks_lists_tdb_lock_holders_when_an_smbd_waits_in_lockf(self) -> None:
        locks = "/mnt/Locks/locking.tdb pid 457 read 4+1\n/mnt/Locks/locking.tdb pid 9001 write 1460+1\n"
        disk = "/Volumes/dk2/.samba4/private/xattr.tdb pid 9001 write 3100+1\n"
        run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, self.LOCKF_SMBD_ROW]),
                                                    file_locks=locks, disk_file_locks=disk)

        # RAM TDBs first, then the data disk's.
        self.assertEqual([c.args[1] for c in run.file_locks.call_args_list], [FILE_LOCKS_RAM_TDBS, FILE_LOCKS_DISK_TDBS])
        self.assertEqual(run.debug_fields["remote_file_locks"], locks.rstrip())
        self.assertEqual(run.debug_fields["remote_file_locks_disk"], disk.rstrip())
        # An interruptible wait: not reported as blocked in the kernel, and SMB is still checked.
        self.assertFalse(any("blocked in the kernel" in result.message for result in run.results))
        run.mocks.check_authenticated_smb_listing.assert_called()
        # Asleep 127 s, past the two minutes: one waiter, named as one.
        self.assertIn("for a file lock (PID 8893); ", "\n".join(result.message for result in run.results))

    def test_run_doctor_checks_lists_no_locks_without_an_smbd_in_lockf(self) -> None:
        # Another program waiting for a lock is not Samba's TDB lock.
        other = "  600 1 600 I 127 lockf 0:00.00 cron"
        run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, other]))

        run.file_locks.assert_not_called()
        run.lock_waiters.assert_not_called()
        self.assertNotIn("remote_file_locks", run.debug_fields)
        self.assertNotIn("remote_file_locks_error", run.debug_fields)
        self.assertNotIn("remote_lock_waiters", run.debug_fields)
        self.assertFalse(run.fatal)

    LOCK_WAITERS_OUTPUT = "\n".join([
        "8893 wchan=lockf spsr=60000010 r0=0000000c r1=00000002 r2=00000000 r3=00000000 pc=0012abcd",
        "8894 wchan=lockf spsr=60000010 r0=00000007 r1=00000009 r2=7fffd000 r3=00000000 pc=00034560",
        "USER     CMD          PID   FD MOUNT       INUM MODE         SZ|DV R/W",
        "root     smbd        8893   wd /              2 drwxr-xr-x     512 r",
        "root     smbd        8893   12 /Volumes/dk2 48811 -rw-rw-rw-  921344 r",
        "USER     CMD          PID   FD MOUNT       INUM MODE         SZ|DV R/W",
        "root     smbd        8894    7 /mnt/Locks     5 -rw-r--r--   12288 rw",
        "root     smbd        8894    8 /mnt/Locks     6 -rw-r--r--   12288 rw",
    ]) + "\n"

    def test_run_doctor_checks_reads_each_long_lock_waiters_call_before_listing_tdb_locks(self) -> None:
        # Waiters asleep LOCK_WAIT_READ_SECONDS or more: a flock() on a data
        # file and a TDB record lock. One that has waited less is not read.
        ten = " 8894 457 457 I 10 lockf 0:00.00 smbd"
        nine = " 8895 457 457 I 9 lockf 0:00.00 smbd"
        run = self.run_doctor_with_process_snapshot(
            "\n".join([self.HEALTHY_SMBD_ROW, self.LOCKF_SMBD_ROW, ten, nine]), lock_waiters=self.LOCK_WAITERS_OUTPUT,
        )

        run.lock_waiters.assert_called_once()
        self.assertEqual(run.lock_waiters.call_args.args[1], lock_waiters_command([8893, 8894]))
        # Kernel structures first: they never wait on a disk, the disk's TDB listing can.
        self.assertEqual(run.lock_reads, ["waiters", "locks", "disk locks"])
        # The registers, and fstat's rows for the two descriptors they name.
        self.assertEqual(run.debug_fields["remote_lock_waiters"], "\n".join([
            "8893 wchan=lockf spsr=60000010 r0=0000000c r1=00000002 r2=00000000 r3=00000000 pc=0012abcd",
            "8894 wchan=lockf spsr=60000010 r0=00000007 r1=00000009 r2=7fffd000 r3=00000000 pc=00034560",
            "USER     CMD          PID   FD MOUNT       INUM MODE         SZ|DV R/W",
            "root     smbd        8893   12 /Volumes/dk2 48811 -rw-rw-rw-  921344 r",
            "root     smbd        8894    7 /mnt/Locks     5 -rw-r--r--   12288 rw",
        ]))
        self.assertEqual(run.debug_fields["smbd_lock_wait_calls"], [
            {"pid": 8893, "call": "flock LOCK_EX", "fd": 12,
             "file": "/Volumes/dk2 48811 -rw-rw-rw- 921344 r"},
            {"pid": 8894, "call": "fcntl F_SETLKW", "fd": 7,
             "file": "/mnt/Locks 5 -rw-r--r-- 12288 rw"},
        ])
        self.assertNotIn("remote_lock_waiters_fstat_skipped", run.debug_fields)
        # Only the two-minute waiter fails, as a file lock rather than a database's.
        waits = [result for result in run.results if "file lock" in result.message]
        self.assertEqual([(result.status, result.details) for result in waits], [("FAIL", {"smbd_lock_waits": [8893]})])
        self.assertIn("backups and open files hang, until the lock is released", waits[0].message)

    def test_run_doctor_checks_reads_no_registers_of_short_lock_waits_but_still_lists_tdb_locks(self) -> None:
        nine = " 8893 457 457 I 9 lockf 0:00.00 smbd"
        locks = "/mnt/Locks/locking.tdb pid 9001 write 1460+1\n"
        run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, nine]), file_locks=locks)

        run.lock_waiters.assert_not_called()
        self.assertNotIn("remote_lock_waiters", run.debug_fields)
        self.assertEqual(run.lock_reads, ["locks", "disk locks"])
        self.assertEqual(run.debug_fields["remote_file_locks"], locks.rstrip())

    def test_run_doctor_checks_reads_lock_waiters_without_fstat_while_a_process_is_stuck(self) -> None:
        # fstat is not known to stay off a disk that stopped answering.
        run = self.run_doctor_with_process_snapshot(
            "\n".join([self.HEALTHY_SMBD_ROW, self.LOCKF_SMBD_ROW, self.STUCK_SMBD_ROW]),
            lock_waiters="8893 wchan=lockf spsr=60000010 r0=0000000c r1=00000002 r2=00000000 r3=00000000 pc=0012abcd\n",
        )

        self.assertEqual(run.lock_reads, ["waiters without fstat", "locks"])
        self.assertEqual(run.debug_fields["remote_lock_waiters_fstat_skipped"], "a process is stuck in the kernel")
        self.assertEqual(run.debug_fields["smbd_lock_wait_calls"], [
            {"pid": 8893, "call": "flock LOCK_EX", "fd": 12, "file": None},
        ])

    def test_run_doctor_checks_lists_tdb_locks_when_the_lock_waiters_cannot_be_read(self) -> None:
        locks = "/mnt/Locks/brlock.tdb pid 457 read 4+1 (TDB open marker)\n"
        run = self.run_doctor_with_process_snapshot(
            "\n".join([self.HEALTHY_SMBD_ROW, self.LOCKF_SMBD_ROW]), file_locks=locks,
            lock_waiters=SshCommandTimeout("Timed out waiting for ssh command to finish: service"),
        )

        self.assertIn("SshCommandTimeout", run.debug_fields["remote_lock_waiters_error"])
        self.assertNotIn("remote_lock_waiters", run.debug_fields)
        self.assertNotIn("smbd_lock_wait_calls", run.debug_fields)
        self.assertEqual(run.lock_reads, ["waiters", "locks", "disk locks"])
        self.assertEqual(run.debug_fields["remote_file_locks"], locks.rstrip())

    def test_run_doctor_checks_records_lock_waiters_output_with_no_readable_call(self) -> None:
        # A service without the option, a kernel that refused /dev/kmem, or a
        # waiter that woke while it was read: the text is kept, no call guessed.
        for output, recorded in (
            ("", "(empty)"),
            ("/dev/kmem: Permission denied\n", "/dev/kmem: Permission denied"),
            ("8893: changed during the read\n", "8893: changed during the read"),
        ):
            with self.subTest(output=output):
                run = self.run_doctor_with_process_snapshot(
                    "\n".join([self.HEALTHY_SMBD_ROW, self.LOCKF_SMBD_ROW]), lock_waiters=output,
                )
                self.assertEqual(run.debug_fields["remote_lock_waiters"], recorded)
                self.assertNotIn("smbd_lock_wait_calls", run.debug_fields)

    def test_run_doctor_checks_fails_smbds_that_waited_two_minutes_for_a_lock(self) -> None:
        # ps counts the seconds asleep up to 127; 120 is two minutes.
        second = " 8894 457 457 I 120 lockf 0:00.00 smbd"
        locks = "/mnt/Locks/locking.tdb pid 9001 write 1460+1\n"
        run = self.run_doctor_with_process_snapshot(
            "\n".join([self.HEALTHY_SMBD_ROW, self.LOCKF_SMBD_ROW, second]), file_locks=locks,
        )

        waits = [result for result in run.results if "file lock" in result.message]
        self.assertEqual([result.status for result in waits], ["FAIL"])
        self.assertTrue(waits[0].message.startswith(
            "Samba has waited at least 2 minutes for a file lock (PIDs 8893, 8894); "))
        self.assertTrue(waits[0].message.endswith("Restart the device to clear it"))
        self.assertEqual(waits[0].details, {"smbd_lock_waits": [8893, 8894]})
        self.assertTrue(run.fatal)
        # The holder's PID travels with the failure; new connections still work.
        self.assertEqual(run.debug_fields["remote_file_locks"], locks.rstrip())
        self.assertFalse(any("blocked in the kernel" in result.message for result in run.results))
        run.mocks.check_authenticated_smb_listing.assert_called()

    def test_run_doctor_checks_lists_the_locks_of_a_shorter_lock_wait_without_failing(self) -> None:
        # A wait that ends within two minutes is a busy lock, not a stuck one.
        short = " 8893 457 457 I 119 lockf 0:00.00 smbd"
        locks = "/mnt/Locks/locking.tdb pid 9001 write 1460+1\n"
        run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, short]), file_locks=locks)

        self.assertEqual(run.debug_fields["remote_file_locks"], locks.rstrip())
        self.assertFalse(any("file lock" in result.message for result in run.results))
        self.assertFalse(run.fatal)

    def test_run_doctor_checks_records_a_failed_lock_listing_and_carries_on(self) -> None:
        run = self.run_doctor_with_process_snapshot(
            "\n".join([self.HEALTHY_SMBD_ROW, self.LOCKF_SMBD_ROW]),
            file_locks=SshCommandTimeout("Timed out waiting for ssh command to finish: service"),
        )

        self.assertIn("SshCommandTimeout", run.debug_fields["remote_file_locks_error"])
        self.assertNotIn("remote_file_locks", run.debug_fields)
        # A device that cannot list its RAM TDBs is not asked about the disk's.
        run.file_locks.assert_called_once()
        self.assertNotIn("remote_file_locks_disk", run.debug_fields)
        self.assertIn(self.LOCKF_SMBD_ROW.strip(), run.debug_fields["remote_process_snapshot"])
        run.mocks.check_authenticated_smb_listing.assert_called()

    def test_run_doctor_checks_lists_no_data_disk_locks_while_a_process_is_stuck_in_the_kernel(self) -> None:
        # The disk may be what the stuck process waits on; listing its TDBs could hang too.
        locks = "/mnt/Locks/brlock.tdb pid 457 read 4+1\n"
        run = self.run_doctor_with_process_snapshot(
            "\n".join([self.HEALTHY_SMBD_ROW, self.LOCKF_SMBD_ROW, self.STUCK_SMBD_ROW]), file_locks=locks,
        )

        self.assertEqual([c.args[1] for c in run.file_locks.call_args_list], [FILE_LOCKS_RAM_TDBS])
        self.assertEqual(run.debug_fields["remote_file_locks"], locks.rstrip())
        self.assertNotIn("remote_file_locks_disk", run.debug_fields)
        self.assertEqual(run.debug_fields["remote_file_locks_disk_skipped"], "a process is stuck in the kernel")

    def test_run_doctor_checks_keeps_the_ram_locks_when_the_data_disk_listing_times_out(self) -> None:
        locks = "/mnt/Locks/brlock.tdb pid 457 read 4+1\n"
        run = self.run_doctor_with_process_snapshot(
            "\n".join([self.HEALTHY_SMBD_ROW, self.LOCKF_SMBD_ROW]), file_locks=locks,
            disk_file_locks=SshCommandTimeout("Timed out waiting for ssh command to finish: service"),
        )

        self.assertEqual(run.debug_fields["remote_file_locks"], locks.rstrip())
        self.assertIn("SshCommandTimeout", run.debug_fields["remote_file_locks_disk_error"])
        self.assertNotIn("remote_file_locks_disk", run.debug_fields)

    def test_run_doctor_checks_records_the_kernel_limits_the_manager_raises(self) -> None:
        limits = "kern.sbmax = 2359296\nkern.maxfiles = 4096\nkern.maxproc = 84\n"
        run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW, kern_limits=limits)

        run.kern_limits.assert_called_once()
        self.assertEqual(run.debug_fields["remote_kern_limits"], limits.rstrip())
        # A limit left at Apple's value is diagnostic data, not a failure.
        self.assertFalse(run.fatal)

    def test_run_doctor_checks_records_a_failed_kernel_limit_read_and_carries_on(self) -> None:
        run = self.run_doctor_with_process_snapshot(
            self.HEALTHY_SMBD_ROW, kern_limits=SshCommandTimeout("Timed out waiting for ssh command to finish: sysctl"),
        )

        self.assertIn("SshCommandTimeout", run.debug_fields["remote_kern_limits_error"])
        self.assertNotIn("remote_kern_limits", run.debug_fields)
        run.mocks.check_authenticated_smb_listing.assert_called()

    def test_run_doctor_checks_reads_no_kernel_limits_when_the_process_list_times_out(self) -> None:
        # A device out of processes has none to spare for sysctl either.
        run = self.run_doctor_with_process_snapshot(SshCommandTimeout("Timed out waiting for ssh command to finish: ps"))

        run.kern_limits.assert_not_called()
        self.assertNotIn("remote_kern_limits", run.debug_fields)

    def test_run_doctor_checks_reads_retrying_waits_from_the_manager_title(self) -> None:
        # ps alone shows needbuf with a sleep time near 0: it wakes to retry.
        snapshot = "\n".join(
            [
                "  146 1 2 S 1 select 0:00.00 service  service: role=manager stuck=3166:smbd:needbuf:600",
                " 3166 457 457 D 0 needbuf 0:00.00 smbd",
            ]
        )
        run = self.run_doctor_with_process_snapshot(snapshot)

        stuck = [result for result in run.results if "blocked in the kernel" in result.message]
        self.assertEqual(len(stuck), 1)
        self.assertIn("smbd (pid 3166) waiting on needbuf for 600 s", stuck[0].message)
        run.mocks.check_authenticated_smb_listing.assert_not_called()

    def test_run_doctor_checks_counts_stuck_processes_the_manager_title_does_not_name(self) -> None:
        snapshot = "  146 1 2 S 1 select 0:00.00 service  service: role=manager stuck=3166:smbd:needbuf:600,+5"
        run = self.run_doctor_with_process_snapshot(snapshot)

        stuck = [result for result in run.results if "blocked in the kernel" in result.message]
        self.assertEqual(len(stuck), 1)
        self.assertIn("smbd (pid 3166) waiting on needbuf for 600 s; and 5 more", stuck[0].message)
        self.assertEqual(stuck[0].details["stuck_processes_unnamed"], 5)

    def test_a_process_waiting_for_kernel_memory_without_a_disk_wait_is_the_memory_verdict(self) -> None:
        # smbd waiting for kernel memory holds up no disk, but no stop ends
        # its wait, which every command's preflight refuses: Checkup names it
        # with the same code and way out, beside any other stuck process too,
        # and never as a disk.
        from timecapsulesmb.device.held_up import KERNEL_MEMORY_LOW_MESSAGE, KERNEL_MEMORY_LOW_WAY_OUT
        stuck_smbd = "  3166 457 457 D 127 vmmapva 0:00.00 smbd"
        stuck_mdns = "  359 119 2 D 125 tstile 0:00.00 mDNSResponder"
        cases = {
            "alone": ((stuck_smbd,), "smbd (pid 3166) waiting on vmmapva for 127+ s"),
            "beside another wait": (
                (stuck_smbd, stuck_mdns),
                "smbd (pid 3166) waiting on vmmapva for 127+ s; mDNSResponder (pid 359) waiting on tstile for 125 s",
            ),
        }
        for name, (rows, listed) in cases.items():
            with self.subTest(name):
                run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, *rows]))

                self.assertEqual([r for r in run.results if r.details.get("code") == "disk_not_responding"], [])
                self.assertFalse(any("blocked in the kernel" in result.message for result in run.results))
                memory = [result for result in run.results if result.details.get("code") == "kernel_memory_low"]
                self.assertEqual(len(memory), 1)
                self.assertEqual(memory[0].status, "FAIL")
                self.assertEqual(
                    memory[0].message, f"{KERNEL_MEMORY_LOW_MESSAGE} Stuck: {listed}. {KERNEL_MEMORY_LOW_WAY_OUT}")
                self.assertNotIn("kernel_memory", memory[0].details)
                self.assertEqual(
                    [p["wchan"] for p in memory[0].details["stuck_processes"]],
                    ["vmmapva", "tstile"][:len(rows)],
                )
                # Samba still serves: the checks after it say how.
                run.mocks.probe_managed_smbd_conn.assert_called()

    def test_run_doctor_checks_reports_stuck_non_smbd_process_but_still_checks_smb(self) -> None:
        stuck_mdns = "  359 119 2 D 125 tstile 0:00.00 mDNSResponder"
        run = self.run_doctor_with_process_snapshot(
            "\n".join([self.HEALTHY_SMBD_ROW, stuck_mdns]),
            smb_listing=self.connection_shaped_smb_failure(),
        )

        stuck = [result for result in run.results if "blocked in the kernel" in result.message]
        self.assertEqual(len(stuck), 1)
        self.assertIn("mDNSResponder (pid 359) waiting on tstile for 125 s", stuck[0].message)
        self.assertIn("A disk operation is not completing (a failing disk or a kernel I/O stall)", stuck[0].message)
        self.assertNotIn("kernel memory", stuck[0].message)
        # Retried as usual, on the device and then over the LAN.
        self.assertEqual(run.mocks.check_authenticated_smb_listing.call_count, 6)
        self.assertEqual([call.args[0] for call in run.sleep.call_args_list], [10, 15, 10, 15])

    def test_run_doctor_checks_ignores_short_uninterruptible_sleeps_and_kernel_threads(self) -> None:
        snapshot = "\n".join(
            [
                self.HEALTHY_SMBD_ROW,
                " 3166 457 457 D 119 biowait 0:00.00 smbd",
                "    0 0 0 DKl 127 uvm 0:00.00 system",
            ]
        )
        run = self.run_doctor_with_process_snapshot(snapshot)

        self.assertFalse(run.fatal)
        self.assertFalse(any("blocked in the kernel" in result.message for result in run.results))
        run.mocks.check_authenticated_smb_listing.assert_called()
        self.assertIn("uvm", run.debug_fields["remote_process_snapshot"])

    def test_run_doctor_checks_tries_smb_once_and_skips_data_disk_logs_when_snapshot_times_out(self) -> None:
        run = self.run_doctor_with_process_snapshot(
            SshCommandTimeout("Timed out waiting for ssh command to finish: ps"),
            smb_listing=self.connection_shaped_smb_failure(),
        )

        self.assertTrue(run.fatal)
        warnings = [result for result in run.results if "listing the device's processes timed out" in result.message]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0].status, "WARN")
        # Once on the device, once over the LAN: neither retries.
        self.assertEqual(
            [call.args[2] for call in run.mocks.check_authenticated_smb_listing.call_args_list][0], "127.0.0.1",
        )
        self.assertEqual(run.mocks.check_authenticated_smb_listing.call_count, 2)
        run.sleep.assert_not_called()
        self.assertEqual(
            run.log_tails.call_args.kwargs["skip_data_disk"],
            "the device's process list timed out",
        )
        self.assertIn("SshCommandTimeout", run.debug_fields["remote_process_snapshot_error"])
        self.assertNotIn("remote_process_snapshot", run.debug_fields)
        self.assertEqual(run.debug_fields["remote_process_table"], "(unavailable)")
        # The app shows its own line for the code; nothing says the device is on Wi-Fi.
        self.assertEqual(warnings[0].details, {"code": "process_listing_timed_out", "wifi_client": False})
        self.assertNotIn("wifi_client", run.debug_fields)

    def test_run_doctor_checks_names_what_a_timed_out_snapshot_waited_for(self) -> None:
        # The table without command lines never waits, and shows the
        # processes asleep in the kernel that the listing may have waited for.
        table = "  812 700 812 D 127 vmmapbsy 0:00.00 ps\n"
        asleep = "ps (pid 812) on vmmapbsy, service (pid 700) on biowait"
        run = self.run_doctor_with_process_snapshot(
            SshCommandTimeout("Timed out waiting for ssh command to finish: ps"),
            smb_listing=self.connection_shaped_smb_failure(),
            process_table=(table, asleep),
        )

        warnings = [result for result in run.results if "listing the device's processes timed out" in result.message]
        self.assertEqual(len(warnings), 1)
        # The warning keeps one text; the sleepers ride in its details.
        self.assertNotIn("asleep", warnings[0].message)
        self.assertEqual(warnings[0].details, {
            "code": "process_listing_timed_out", "wifi_client": False, "asleep_in_kernel": asleep,
        })
        self.assertEqual(run.debug_fields["remote_process_table"], table.rstrip())

    WPA_ROW = "  381 190 15 S 6 select 0:00.14 wpa_supplicant"

    def test_doctor_says_when_the_device_reaches_its_network_over_wifi(self) -> None:
        run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, self.WPA_ROW]))
        notes = [result for result in run.results if "over Wi-Fi" in result.message]
        self.assertEqual([note.status for note in notes], ["INFO"])
        self.assertIn("rather than an Ethernet cable (wpa_supplicant runs)", notes[0].message)
        # The app shows its own line for the code; telemetry gets the link on every run.
        self.assertEqual(notes[0].details, {"code": "wifi_client"})
        self.assertIs(run.debug_fields["wifi_client"], True)
        self.assertIs(doctor_finished_fields(run.results, False, run.debug_fields)["wifi_client"], True)

    def test_doctor_says_nothing_about_wifi_for_a_cabled_device(self) -> None:
        run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW, finished=False)
        self.assertFalse(any("Wi-Fi" in result.message for result in run.results))
        # A listing that did not finish cannot say no.
        self.assertNotIn("wifi_client", run.debug_fields)
        # A finished one without wpa_supplicant says no, for telemetry.
        sshd = "  107 1 15 S 0 select 0:00.32 sshd"
        run = self.run_doctor_with_process_snapshot("\n".join([sshd, self.HEALTHY_SMBD_ROW]))
        self.assertFalse(any("Wi-Fi" in result.message for result in run.results))
        self.assertIs(run.debug_fields["wifi_client"], False)

    def test_a_timed_out_listing_on_a_wifi_device_names_the_link_as_a_possible_cause(self) -> None:
        # The table read after the timeout shows wpa_supplicant: a slow link,
        # not a device short of processes.
        run = self.run_doctor_with_process_snapshot(
            SshCommandTimeout("Timed out waiting for ssh command to finish: ps"),
            smb_listing=self.connection_shaped_smb_failure(),
            process_table=(f"{self.WPA_ROW}\n", ""),
        )
        [warning] = [result for result in run.results if "listing the device's processes timed out" in result.message]
        self.assertIn("over Wi-Fi rather than an Ethernet cable, and a slow link may be the cause", warning.message)
        self.assertNotIn("running out of processes", warning.message)
        # The app picks its Wi-Fi line from the detail; a live row in a table
        # cut short is enough for telemetry too.
        self.assertEqual(warning.details, {"code": "process_listing_timed_out", "wifi_client": True})
        self.assertIs(run.debug_fields["wifi_client"], True)

    def test_a_timed_out_listing_on_a_cabled_device_keeps_its_cause_without_a_deadline(self) -> None:
        # A listing that had to log in waited longer than its own deadline,
        # so the line names none.
        run = self.run_doctor_with_process_snapshot(
            SshCommandTimeout("Timed out waiting for ssh command to finish: ps"),
            smb_listing=self.connection_shaped_smb_failure(),
            process_table=("  107 1 15 S 0 select 0:00.32 sshd\n", ""),
        )
        [warning] = [result for result in run.results if "listing the device's processes timed out" in result.message]
        # Several possible causes, none of them claimed.
        self.assertIn(
            "a process holding its memory map, a device running out of processes or a slow connection may be the cause",
            warning.message,
        )
        self.assertNotIn("Wi-Fi", warning.message)
        self.assertNotRegex(warning.message, r"after \d+s")

    def test_doctor_names_what_a_timed_out_mdns_process_listing_waited_for(self) -> None:
        table = "  812 700 812 D 127 vmmapbsy 0:00.00 ps\n"
        asleep = "ps (pid 812) on vmmapbsy"
        detail = "mDNS process table probe timed out after 30s"
        for step, expected_info, expected_table in (
            (ProbeStepResult("mdns_process_table_probe", "timeout", detail, stdout=table, asleep_in_kernel=asleep),
             [("INFO", f"processes asleep in the kernel: {asleep}")], table.rstrip()),
            # The follow-up read failed too: nothing to name.
            (ProbeStepResult("mdns_process_table_probe", "timeout", detail), [], None),
        ):
            with self.subTest(asleep=step.asleep_in_kernel):
                debug_fields: dict[str, object] = {}
                probe = ReadinessProbeResult(ready=False, detail=detail, steps=(step,))
                with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep"):
                    run = self.run_doctor_with_mocks(
                        ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                        skip_smb=True,
                        debug_fields=debug_fields,
                        extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn": mock.Mock(return_value=probe)},
                    )
                self.assertTrue(any(result.status == "FAIL" and result.message == detail for result in run.results))
                self.assertEqual(
                    [(result.status, result.message) for result in run.results
                     if str(result.message).startswith("processes asleep in the kernel")],
                    expected_info,
                )
                self.assertEqual(debug_fields.get("mdns_process_table"), expected_table)

    def test_run_doctor_checks_keeps_normal_flow_when_snapshot_fails_without_timeout(self) -> None:
        run = self.run_doctor_with_process_snapshot(
            SshError("ssh command failed with rc=255"),
            smb_listing=self.connection_shaped_smb_failure(),
        )

        self.assertFalse(any(result.status == "WARN" and "processes" in result.message for result in run.results))
        # Three tries on the device, three over the LAN.
        self.assertEqual(run.mocks.check_authenticated_smb_listing.call_count, 6)
        self.assertIsNone(run.log_tails.call_args.kwargs["skip_data_disk"])
        self.assertIn("ssh command failed", run.debug_fields["remote_process_snapshot_error"])

    def test_run_doctor_checks_does_not_list_processes_when_ssh_login_fails(self) -> None:
        run = self.run_doctor_with_process_snapshot(
            self.STUCK_SMBD_ROW,
            ssh_login=mock.Mock(status="FAIL", message="ssh failed"),
        )

        run.snapshot.assert_not_called()
        self.assertFalse(any("blocked in the kernel" in result.message for result in run.results))

    def test_run_doctor_checks_reports_stuck_processes_while_the_device_starts(self) -> None:
        stuck_mdns = "  359 119 2 D 125 tstile 0:00.00 mDNSResponder"
        for row, code in ((self.STUCK_SMBD_ROW, "disk_not_responding"), (stuck_mdns, None)):
            with self.subTest(row=row):
                run = self.run_doctor_with_process_snapshot(row, manager_started_seconds_ago=41.0)

                failures = [result for result in run.results if result.status == "FAIL"]
                stuck = [result for result in failures if "stuck_processes" in result.details]
                self.assertEqual(len(stuck), 1)
                self.assertEqual(stuck[0].details.get("code"), code)

    STUCK_ACPD_ROWS = "\n".join((
        "  119 1 2 Sl 0 kqueue 0:00.00 ACPd",
        "  352 119 2 S 1 nanoslp 0:00.00 ACPd",
    ))

    def apple_acpd_failures(self, run) -> list[CheckResult]:
        return [result for result in run.results if result.details.get("code") == "apple_acpd_broken"]

    def test_run_doctor_checks_fails_a_stuck_fork_of_apple_acpd_while_the_device_starts(self) -> None:
        run = self.run_doctor_with_process_snapshot(
            "\n".join([self.HEALTHY_SMBD_ROW, self.STUCK_ACPD_ROWS]), manager_started_seconds_ago=41.0,
        )

        failures = self.apple_acpd_failures(run)
        self.assertEqual([result.status for result in failures], ["FAIL"])
        self.assertTrue(failures[0].message.startswith("Apple ACPd is broken: its helper process (pid 352) is stuck"))
        self.assertIn("bug in Apple's firmware", failures[0].message)
        self.assertEqual(failures[0].domain, "device")
        self.assertEqual(failures[0].details["acpd_stuck_children"], [352])
        self.assertEqual(run.debug_fields["acpd_problems"], ["stuck_child"])
        # A problem's details reach telemetry, not only the check's details.
        self.assertEqual(run.debug_fields["acpd_stuck_children"], [352])
        self.assertTrue(run.fatal)

    def test_run_doctor_checks_fails_a_restart_that_never_happened_while_the_device_starts(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("hung")) as marker:
            run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW, manager_started_seconds_ago=41.0)

        # Before the process listing, then by the ACPd step.
        self.assertEqual(marker.call_count, 2)
        failures = self.apple_acpd_failures(run)
        self.assertEqual([result.details["acpd_problem"] for result in failures], ["restart_never_happened"])
        # The app reads this flag, not the problem's name, to say ACPd is gone.
        self.assertIs(failures[0].details["acpd_gone"], True)
        self.assertTrue(failures[0].message.startswith("Apple ACPd is broken: the device did not restart"))
        self.assertIn("then check again", failures[0].message)
        self.assertEqual(run.debug_fields["acpd_problems"], ["restart_never_happened"])
        self.assertTrue(run.fatal)

    def test_run_doctor_checks_stops_at_a_restart_under_way_and_reads_nothing_more(self) -> None:
        # Another command's restart: the device is about to go down, and
        # nothing about ACPd is broken.
        restarting = RestartVerdict("restarting", 6.0, {"restart_verdict": "restarting", "restart_marker_age_sec": 6.0})
        with mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=restarting), \
                mock.patch("timecapsulesmb.checks.doctor_steps.read_disk_errors_conn") as disk_errors:
            run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW)

        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual([result.details["code"] for result in failures], ["device_restarting"])
        self.assertEqual(
            failures[0].message,
            "The device is restarting: TimeCapsuleSMB asked it to restart 6 seconds ago. Check again in a few minutes.",
        )
        self.assertEqual(self.apple_acpd_failures(run), [])
        self.assertEqual((run.debug_fields["restart_verdict"], run.debug_fields["restart_marker_age_sec"]), ("restarting", 6.0))
        self.assertTrue(run.fatal)
        disk_errors.assert_not_called()
        run.log_tails.assert_not_called()
        run.mocks.check_authenticated_smb_listing.assert_not_called()
        # Read before the process listing, which a device going down leaves to time out.
        run.snapshot.assert_not_called()

    def test_run_doctor_checks_stops_at_a_restart_that_starts_after_its_first_look(self) -> None:
        # The marker appears between the early look and the ACPd step's own.
        restarting = RestartVerdict("restarting", 1.0, {"restart_verdict": "restarting", "restart_marker_age_sec": 1.0})
        with mock.patch("timecapsulesmb.device.acpd.restart_verdict", side_effect=[RestartVerdict("none"), restarting]):
            run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW)

        self.assertEqual([result.details.get("code") for result in run.results if result.status == "FAIL"], ["device_restarting"])
        run.snapshot.assert_called_once()
        run.log_tails.assert_not_called()

    def test_run_doctor_checks_gives_a_hung_restart_one_failure(self) -> None:
        # The torn-down ACPd also fails syUT and may leave its fork: one cause,
        # one fix, so one FAIL.
        with mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("hung")), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False):
            run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, self.STUCK_ACPD_ROWS]))

        failures = self.apple_acpd_failures(run)
        self.assertEqual([result.details["acpd_problem"] for result in failures], ["restart_never_happened"])
        self.assertEqual(run.debug_fields["acpd_problems"], ["restart_never_happened"])

    def test_run_doctor_checks_fails_an_apple_acpd_that_does_not_answer_syut(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False):
            run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW)

        failures = self.apple_acpd_failures(run)
        self.assertEqual(len(failures), 1)
        self.assertTrue(failures[0].message.startswith("Apple ACPd is broken: the AirPort service on this device is stuck"))
        self.assertEqual(failures[0].details["acpd_problem"], "syut_silent")
        self.assertIs(failures[0].details["acpd_gone"], False)
        self.assertEqual(run.debug_fields["acpd_problems"], ["syut_silent"])

    # A finished listing without ACPd, as doctor's own listing and the recheck read it.
    QUIT_LISTING = "\n".join(("  107 1 15 S 0 select 0:00.32 sshd", "tcapsule-ps: end"))

    def test_run_doctor_checks_fails_an_apple_acpd_that_quit_once_and_stops(self) -> None:
        # One cause, one fix: its silent syUT is not a second failure, and the
        # runtime, Samba and Bonjour checks after it would only restate it.
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False) as syut, \
                mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.QUIT_LISTING) as recheck:
            run = self.run_doctor_with_process_snapshot(f"{self.HEALTHY_SMBD_ROW}\n{self.QUIT_LISTING}")

        failures = self.apple_acpd_failures(run)
        self.assertEqual([result.details["acpd_problem"] for result in failures], ["quit"])
        self.assertIs(failures[0].details["acpd_gone"], True)
        self.assertEqual(
            failures[0].message,
            "Apple ACPd is broken: the AirPort service on this device has quit, a bug in Apple's firmware. "
            "File sharing stays off until the device restarts. Unplug the device, wait 10 seconds, plug it back "
            "in and wait 2 minutes, then check again. On NetBSD 4 devices, run Activate if file sharing does not "
            "start.",
        )
        self.assertEqual(run.debug_fields["acpd_problems"], ["quit"])
        recheck.assert_called_once()
        syut.assert_not_called()
        self.assertTrue(run.fatal)
        # The whole verdict: nothing after it ran, and the manager's log was read for it.
        self.assertEqual([result for result in run.results if result.status == "FAIL"], failures)
        run.mocks.check_authenticated_smb_listing.assert_not_called()
        run.log_tails.assert_called_once()

    def test_run_doctor_checks_goes_on_past_an_acpd_that_quit_while_samba_serves(self) -> None:
        # Samba started before ACPd quit keeps serving: the FAIL says sharing
        # may work, and the checks after it say how it is.
        serving = f"  107 1 15 S 0 select 0:00.32 sshd\n{self.HEALTHY_SMBD_ROW}\ntcapsule-ps: end"
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=serving) as recheck:
            run = self.run_doctor_with_process_snapshot(serving)

        recheck.assert_called_once()
        failures = self.apple_acpd_failures(run)
        self.assertEqual([result.details["acpd_problem"] for result in failures], ["quit"])
        self.assertIs(failures[0].details["acpd_gone"], True)
        self.assertEqual(
            failures[0].message,
            "Apple ACPd is broken: the AirPort service on this device has quit, a bug in Apple's firmware. "
            "Sharing may work now, but until the device is unplugged it cannot be updated or restarted over the "
            "network, and AirPort Utility cannot reach it. Unplug the device, wait 10 seconds, plug it back in and "
            "wait 2 minutes, then check again. On NetBSD 4 devices, run Activate if file sharing does not start.",
        )
        self.assertTrue(failures[0].details["acpd_quit_smbd_running"])
        self.assertTrue(run.debug_fields["acpd_quit_smbd_running"])
        run.mocks.check_authenticated_smb_listing.assert_called()

    def test_acpd_exit_while_samba_serves_only_warns_about_disk_errors(self) -> None:
        # Samba serves, so the disk's errors are a warning, not why anything
        # failed; without ACPd, MaSt is not asked whose lines they are.
        serving = f"{self.HEALTHY_SMBD_ROW}\n{self.QUIT_LISTING}"
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=serving), \
                mock.patch("timecapsulesmb.checks.doctor_steps.read_disk_inventory_conn") as inventory, \
                mock.patch("timecapsulesmb.checks.doctor_steps.read_disk_errors_conn", return_value=self.DISK_ERRORS) as read:
            run = self.run_doctor_with_process_snapshot(serving)

        read.assert_called_once()
        inventory.assert_not_called()
        self.assertNotIn("disk_failing", self.fail_codes(run))
        self.assertIn("disk_errors_logged",
                      [result.details.get("code") for result in run.results if result.status == "WARN"])
        run.mocks.check_authenticated_smb_listing.assert_called()

    # A finished listing with neither ACPd nor smbd: a restart tore ACPd down
    # after the runtime stopped for it.
    TORN_DOWN_LISTING = QUIT_LISTING

    def test_acpd_gone_does_not_hide_this_boots_disk_errors(self) -> None:
        # ACPd's exit explains the absent runtime, but cannot explain away
        # failed disk transfers. Keep both diagnoses without probing Samba.
        for restart in (False, True):
            for errors in (self.DISK_ERRORS, (), None):
                with self.subTest(restart=restart, errors=errors), \
                        mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("hung" if restart else "none")), \
                        mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.QUIT_LISTING), \
                        mock.patch("timecapsulesmb.checks.doctor_steps.read_disk_errors_conn", return_value=errors) as read:
                    run = self.run_doctor_with_process_snapshot(self.QUIT_LISTING)

                    read.assert_called_once()
                    expected = ["apple_acpd_broken"] + (["disk_failing"] if errors else [])
                    self.assertEqual(self.fail_codes(run), expected)
                    if errors:
                        self.assertEqual(run.debug_fields["disk_error_lines"], list(errors))
                    run.mocks.check_authenticated_smb_listing.assert_not_called()
                    run.log_tails.assert_called_once()

    def test_run_doctor_checks_stops_at_a_restart_that_never_happened_while_samba_is_off(self) -> None:
        # ACPd is gone as when it quit: one FAIL is the whole verdict.
        with mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("hung")):
            run = self.run_doctor_with_process_snapshot(self.TORN_DOWN_LISTING)

        failures = self.apple_acpd_failures(run)
        self.assertEqual([result.details["acpd_problem"] for result in failures], ["restart_never_happened"])
        self.assertEqual(
            failures[0].message,
            "Apple ACPd is broken: the device did not restart when TimeCapsuleSMB last asked it to, a bug in "
            "Apple's firmware. Restarting it again would fail the same way. Unplug the device, wait 10 seconds, "
            "plug it back in and wait 2 minutes, then check again. On NetBSD 4 devices, run Activate if file "
            "sharing does not start.",
        )
        self.assertTrue(run.fatal)
        self.assertEqual([result for result in run.results if result.status == "FAIL"], failures)
        run.mocks.check_authenticated_smb_listing.assert_not_called()
        run.log_tails.assert_called_once()

    def test_run_doctor_checks_goes_on_past_a_restart_that_never_happened_while_samba_serves(self) -> None:
        # smbd still runs, or the listing cannot say: the checks after it run.
        serving = f"  107 1 15 S 0 select 0:00.32 sshd\n{self.HEALTHY_SMBD_ROW}\ntcapsule-ps: end"
        for name, listing in (("smbd running", serving), ("listing cut short", "  107 1 15 S 0 select 0:00.32 sshd")):
            with self.subTest(name), mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("hung")):
                run = self.run_doctor_with_process_snapshot(listing, finished=False)

                failures = self.apple_acpd_failures(run)
                self.assertEqual([result.details["acpd_problem"] for result in failures], ["restart_never_happened"])
                run.mocks.check_authenticated_smb_listing.assert_called()

    def test_run_doctor_checks_goes_on_past_an_acpd_that_is_only_stuck(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False):
            run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW)

        self.assertEqual([result.details["acpd_problem"] for result in self.apple_acpd_failures(run)], ["syut_silent"])
        run.mocks.check_authenticated_smb_listing.assert_called()

    # The field case: Apple's mount_hfs asleep on a disk buffer at every boot,
    # diskd waiting on it, and ACPd (parked) behind diskd.
    STALLED_DISK_ROWS = "\n".join((
        "  119 1 2 Sl 127 parked 0:00.83 ACPd",
        "   39 144 39 I 127 wait 0:00.02 diskd /sbin/diskd -i lo0 -d local.",
        "  421 379 39 D 127 biolock 0:00.00 mount_hfs",
    ))

    def test_run_doctor_checks_blames_a_stuck_disk_not_the_acpd_waiting_behind_it(self) -> None:
        # ACPd answers neither its own acp nor the network: that is the disk,
        # reported once as the disk, with no ACPd failure.
        evidence = {"remote_kern_limits": "kern.maxfiles = 4096", "remote_kernel_table_full": []}
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False), \
                mock.patch("timecapsulesmb.device.acpd.network_silent_details", return_value=evidence):
            run = self.run_doctor_with_process_snapshot(self.STALLED_DISK_ROWS)

        disk = [result for result in run.results if result.details.get("code") == "disk_not_responding"]
        self.assertEqual(len(disk), 1)
        self.assertEqual(disk[0].status, "FAIL")
        self.assertIn("mount_hfs (pid 421) waiting on biolock for 127+ s", disk[0].message)
        self.assertIn("Unplug the device", disk[0].message)
        self.assertEqual(self.apple_acpd_failures(run), [])
        self.assertFalse(any("blocked in the kernel" in result.message for result in run.results))
        # What ACPd did is still in the diagnostics.
        self.assertEqual(run.debug_fields["acpd_problems"], ["syut_silent"])

    def test_run_doctor_checks_reads_the_list_again_before_blaming_a_silent_acpd(self) -> None:
        # The snapshot came too early to show mount_hfs as stuck; ACPd's slow
        # reads let it pass the threshold, and the second listing says so.
        young = self.STALLED_DISK_ROWS.replace(" D 127 biolock", " D 100 biolock")
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.STALLED_DISK_ROWS) as listing:
            run = self.run_doctor_with_process_snapshot(young)

        disk = [result for result in run.results if result.details.get("code") == "disk_not_responding"]
        self.assertEqual(len(disk), 1)
        self.assertIn("mount_hfs (pid 421) waiting on biolock for 127+ s", disk[0].message)
        self.assertEqual(self.apple_acpd_failures(run), [])
        self.assertIn("biolock", run.debug_fields["remote_process_snapshot_after_acpd"])
        listing.assert_called_once()

    def test_run_doctor_checks_blames_a_silent_acpd_when_the_second_listing_shows_no_stall(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.HEALTHY_SMBD_ROW):
            run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW)

        self.assertEqual([result.details["acpd_problem"] for result in self.apple_acpd_failures(run)], ["syut_silent"])
        self.assertEqual([r for r in run.results if r.details.get("code") == "disk_not_responding"], [])

    def run_doctor_while_a_release_holds_acpd(
        self, *releases: Release, read_again: AirportAcpReading | None = None, saved_mac: bool = True,
    ):
        """Doctor on a device whose ACPd waits for these DHCPv6 releases
        (README F25) when this computer first reads it."""
        self.world = world = ReleaseWorld(*releases)
        unanswered = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out")
        answer = read_again or AirportAcpReading(password_matches=True)
        self.stages: list[tuple[str, str | None]] = []
        self.listed_at: list[float] = []

        def list_processes(_connection) -> str:
            self.listed_at.append(world.now)
            return self.HEALTHY_SMBD_ROW

        with world.patched(), mock.patch(
            "timecapsulesmb.device.probe.read_airport_acp", side_effect=lambda *_a, **_k: answer if world.read() else unanswered,
        ) as self.reads:
            return self.run_doctor_with_process_snapshot(
                list_processes,
                device_reading=unanswered if saved_mac else None,
                on_stage=lambda *stage: self.stages.append(stage),
            )

    def password_results(self, run) -> list[tuple[str, str]]:
        return [(r.status, r.domain) for r in run.results if "saved password" in r.message and r.domain == "computer"]

    def test_run_doctor_checks_waits_for_a_release_that_holds_acpd(self) -> None:
        for saved_mac in (True, False):
            with self.subTest(saved_mac=saved_mac):
                run = self.run_doctor_while_a_release_holds_acpd(Release(-20, 40), saved_mac=saved_mac)

                self.assertEqual(self.apple_acpd_failures(run), [])
                self.assertFalse(run.fatal)
                # People watching see the wait, and that the checks go on.
                self.assertEqual(self.stages, [
                    ("wait_for_airport_service",
                     "Apple's AirPort service does not answer over the network yet. Waiting up to 2 minutes for it..."),
                    ("run_checks", None),
                ])
                # One line on the password, from the read after the wait, and
                # a process list as fresh.
                self.assertEqual(self.password_results(run), [("PASS", "computer")])
                self.assertGreater(self.listed_at[0], 40)
                self.assertEqual(run.debug_fields["sypw_check"], "match")
                self.assertEqual((run.debug_fields["acpd_release"]["ended"], run.debug_fields["acpd_release"]["answered"]),
                                 ("ended", True))

    def test_run_doctor_checks_reports_a_password_rejected_after_the_wait(self) -> None:
        run = self.run_doctor_while_a_release_holds_acpd(
            Release(-20, 40), read_again=AirportAcpReading(password_matches=False))

        self.assertEqual(self.password_results(run), [("WARN", "computer")])
        # Samba takes its password from the whole one, so its login is not checked.
        run.mocks.check_authenticated_smb_listing.assert_not_called()

    def test_run_doctor_checks_never_stops_a_release_and_says_what_does(self) -> None:
        for age in (5, 300):
            with self.subTest(age=age):
                run = self.run_doctor_while_a_release_holds_acpd(Release(-age))

                self.assertEqual(self.world.stops, [])
                held = [r for r in run.results if r.details.get("code") == "acpd_release_held"]
                self.assertEqual([r.status for r in held], ["FAIL"])
                self.assertIn('Run "Install / Update Samba" (tcapsule deploy)', held[0].message)
                # Seen, so in place of the silence with three possible causes
                # and its advice: no unplug, and no Ethernet cable, which can
                # bring the next release.
                self.assertEqual(self.apple_acpd_failures(run), [])
                self.assertFalse(any("Unplug" in r.message or "slow" in r.message for r in held))
                self.assertEqual(self.password_results(run), [("INFO", "computer")])
                self.assertEqual(run.debug_fields["acpd_release"]["ended"], "held")
        # One asleep as long as the wait is not waited for.
        self.assertEqual(self.stages, [("run_checks", None)])

    def test_run_doctor_checks_calls_no_release_stuck_that_ends_by_itself(self) -> None:
        run = self.run_doctor_while_a_release_holds_acpd(Release(-5, 64), Release(66, 135, pid=278))

        self.assertEqual([r for r in run.results if r.details.get("code") == "acpd_release_held"], [])
        self.assertEqual(self.password_results(run), [("PASS", "computer")])

    def test_run_doctor_checks_goes_on_when_ssh_fails_during_the_wait(self) -> None:
        # Before a release was seen, the failure says nothing; after one, the
        # wait goes on (tests/test_dhcp6_release.py).
        with mock.patch("timecapsulesmb.device.dhcp6_release.find_release", side_effect=SshCommandTimeout("timed out")), \
                mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=False):
            run = self.run_doctor_with_process_snapshot(
                self.HEALTHY_SMBD_ROW,
                device_reading=AirportAcpReading(password_matches=None, error="ACP receive failed: timed out"),
            )

        # The first reading stands, and the listener read through SSH judges it.
        self.assertEqual(self.password_results(run), [("INFO", "computer")])
        self.assertEqual(run.debug_fields["acpd_release"], {"ended": "none", "answered": False})
        self.assertEqual([r.details["acpd_problem"] for r in self.apple_acpd_failures(run)], ["network_silent"])
        run.mocks.probe_managed_smbd_conn.assert_called()

    def test_run_doctor_checks_names_no_release_for_a_port_silent_without_one(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=False):
            run = self.run_doctor_with_process_snapshot(
                self.HEALTHY_SMBD_ROW,
                device_reading=AirportAcpReading(password_matches=None, error="ACP receive failed: timed out"),
            )

        self.assertEqual([r.details["acpd_problem"] for r in self.apple_acpd_failures(run)], ["network_silent"])
        self.assertEqual(run.debug_fields["acpd_release"], {"ended": "none", "answered": False})

    def test_a_finished_doctor_run_reports_the_release_it_waited_for(self) -> None:
        # On passing runs too: debug fields reach telemetry only with an error.
        run = self.run_doctor_while_a_release_holds_acpd(Release(-20, 40))
        fields = doctor_finished_fields(run.results, run.fatal, run.debug_fields)
        self.assertFalse(fields["fatal"])
        self.assertEqual((fields["acpd_release"]["ended"], fields["acpd_release"]["stopped"]), ("ended", 0))
        # Nothing to report for a port that answered at once.
        run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW)
        self.assertIsNone(doctor_finished_fields(run.results, run.fatal, run.debug_fields)["acpd_release"])

    SSHD_ROW = "  107 1 15 S 0 select 0:00.32 sshd"
    LISTING_END = "tcapsule-ps: end"

    def finished_listing(self, *rows: str) -> str:
        """A listing that can say a process is gone (processes.listing_complete)."""
        return "\n".join((self.SSHD_ROW, *rows, self.LISTING_END))

    def test_run_doctor_checks_stops_at_a_stuck_disk_while_samba_is_off(self) -> None:
        # No smbd, or an smbd itself stuck: the disk is the whole verdict, and
        # doctor neither waits for a startup nor checks the services it stops.
        cases = {
            "no smbd": (self.finished_listing(self.STALLED_DISK_ROWS), "disk_not_responding"),
            "smbd stuck beside it": (
                self.finished_listing(self.STALLED_DISK_ROWS, self.STUCK_SMBD_ROW), "disk_not_responding"),
            # It holds up the disk all the same, under its own code.
            "diskd waiting for kernel memory": (self.finished_listing(self.MEMORY_DISKD_ROW), "kernel_memory_low"),
        }
        for name, (listing, code) in cases.items():
            with self.subTest(name):
                run = self.run_doctor_with_process_snapshot(listing)

                self.assertTrue(run.fatal)
                self.assertEqual([r.details.get("code") for r in run.results if r.status == "FAIL"], [code])
                run.mocks.probe_managed_smbd_conn.assert_not_called()
                run.mocks.check_authenticated_smb_listing.assert_not_called()
                # What the manager logged still reaches the diagnostics.
                run.log_tails.assert_called_once()

    def test_a_device_that_cannot_start_a_process_is_one_failure_that_ends_the_checkup(self) -> None:
        # Every later check starts more processes, and would call what it
        # cannot read missing: no disk, no settings, no Samba.
        with mock.patch("timecapsulesmb.device.acpd.pause") as pause:
            run = self.run_doctor_with_process_snapshot("sh: Cannot fork\n", finished=False)
        self.assertTrue(run.fatal)
        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual([result.details["code"] for result in failures], ["device_cannot_start_programs"])
        self.assertIn("This says nothing about its disk.", failures[0].message)
        self.assertEqual(run.snapshot.call_count, 2)
        pause.assert_called_once()
        self.assertEqual(run.debug_fields["remote_process_snapshot"], "sh: Cannot fork")
        run.mocks.probe_managed_smbd_conn.assert_not_called()
        run.log_tails.assert_not_called()

    def test_a_burst_that_refused_one_listing_does_not_end_the_checkup(self) -> None:
        listings = iter(("sh: Cannot fork\n", self.finished_listing(self.HEALTHY_SMBD_ROW)))
        with mock.patch("timecapsulesmb.device.acpd.pause"):
            run = self.run_doctor_with_process_snapshot(lambda _connection: next(listings))
        self.assertFalse([r for r in run.results if r.details.get("code") == "device_cannot_start_programs"])
        run.mocks.probe_managed_smbd_conn.assert_called()

    # Each of these read a refusal or a lost session as its own bad answer: no
    # install, an old one, Samba off, no settings, no hostname.
    READS_THAT_NEED_AN_ANSWER = (
        "flash_runtime_config_present_conn", "read_deployed_version_conn", "runtime_ram_root_present_conn",
        "read_active_smb_conf_conn", "probe_managed_smbd_conn", "probe_device_hostname_conn",
        "probe_remote_runtime_naming_identity_conn", "probe_connection_state")

    def test_a_checkup_refused_partway_names_the_device_not_what_it_could_not_read(self) -> None:
        refusal = SshCannotForkError("sh: Cannot fork")
        for name in self.READS_THAT_NEED_AN_ANSWER:
            for lasting in (False, True):
                with self.subTest(name, lasting=lasting):
                    run = self.checkup_with_a_read_that_answers(name, refusal, lasting=lasting)
                    named = [r for r in run.results if r.details.get("code") == "device_cannot_start_programs"]
                    self.assertEqual([r.status for r in named], ["FAIL"] if lasting else [])
                    # A burst costs one more look, and changes no verdict.
                    self.assertEqual([r for r in run.results if r.status == "FAIL"], named)
                    self.assertFalse(any("Cannot fork" in r.message for r in run.results))
                    self.assertEqual(run.fatal, lasting)
                    if lasting:
                        self.assertIs(run.results[-1], named[0])

    def test_a_checkup_that_loses_its_session_ends_with_what_the_login_says(self) -> None:
        lost = SshConnectionLostError("Connection to 10.0.0.2 closed by remote host.")
        works = CheckResult("PASS", "SSH command works for root@10.0.0.2")
        off = CheckResult("FAIL", "The device does not answer.", {"code": "device_unreachable"})
        for name in self.READS_THAT_NEED_AN_ANSWER:
            for lasting, login, code in ((False, works, None), (True, works, "ssh_unreachable"), (True, off, "device_unreachable")):
                with self.subTest(name, lasting=lasting, code=code):
                    again = mock.Mock(return_value=login)
                    run = self.checkup_with_a_read_that_answers(name, lost, lasting=lasting, login_again=again)
                    failures = [r for r in run.results if r.status == "FAIL"]
                    self.assertEqual([(r.details["code"], r.domain) for r in failures], [(code, "computer")] if code else [])
                    self.assertEqual(run.fatal, lasting)
                    self.assertEqual(again.called, lasting)
                    # What was found before stays.
                    self.assertIn("ssh ok", [r.message for r in run.results])
                    if lasting:
                        self.assertIs(run.results[-1], failures[0])
                        self.assertEqual("closed by remote host" in failures[0].message, login is works)

    def test_a_checkup_cut_short_still_says_once_what_it_found_of_the_internal_disk(self) -> None:
        lost = mock.Mock(side_effect=SshConnectionLostError("closed"))
        refused = mock.Mock(side_effect=SshCannotForkError("sh: Cannot fork"))
        login = {"timecapsulesmb.checks.doctor.check_ssh_login": mock.Mock(return_value=CheckResult("PASS", "ok"))}
        disks = {"mounted": {"/Volumes/dk2": False, "/Volumes/dk5": True}, "installed": "dk5"}
        line = ("WARN", "internal_disk_read_only")
        for name, read, code in (("lost", lost, "ssh_unreachable"), ("refused", refused, "device_cannot_start_programs")):
            for when, broken, lines in (
                ("before the look", "checks.doctor._doctor_look_at_internal_disk", []),
                # Reported ahead of these, and held back for the startup wait.
                ("after its line", "checks.doctor_steps.read_active_smb_conf_conn", [line]),
                ("after the look", "checks.doctor_steps.flash_runtime_config_present_conn", [line]),
            ):
                with self.subTest(name, when=when), mock.patch("timecapsulesmb.device.acpd.pause"):
                    run = self.checkup_of_disks((disk_lists.INTERNAL, disk_lists.USB), **disks,
                                                extra={**login, f"timecapsulesmb.{broken}": read})
                    self.assertEqual(self.disk_lines(run), lines)
                    self.assertEqual(self.fail_codes(run), [code])
        with mock.patch("timecapsulesmb.device.acpd.pause"):
            run = self.checkup_of_disks((disk_lists.USB,), age=5.0, extra={
                **login, "timecapsulesmb.checks.doctor_steps.runtime_ram_root_present_conn": lost})
        self.assertEqual(self.disk_lines(run), [("INFO", "internal_disk_not_in_use_yet")])
        self.assertEqual(self.fail_codes(run), ["ssh_unreachable"])

    @staticmethod
    def probed_device(*, ssh_authenticated: bool, failure: Exception | None = None):
        return mock.Mock(
            probe_result=mock.Mock(ssh_authenticated=ssh_authenticated, error=str(failure or ""), failure=failure,
                                   airport_mac=None),
            compatibility=classify_device_compatibility("NetBSD", "6.0", "earmv4", "little") if ssh_authenticated else None,
        )

    def checkup_with_a_read_that_answers(self, name: str, refusal: Exception, *, lasting: bool, login_again=None):
        """A checkup of a healthy device on which one read is refused, once or
        every time."""
        ready = ReadinessProbeResult(True, "ready", (ProbeStepResult("ready", "pass", "ready"),))
        answer = {
            "flash_runtime_config_present_conn": True, "runtime_ram_root_present_conn": True,
            "read_deployed_version_conn": DeployedVersionProbeResult(RELEASE_TAG, CLI_VERSION_CODE, "ok"),
            "read_active_smb_conf_conn": DEFAULT_ACTIVE_SMB_CONF, "probe_managed_smbd_conn": ready,
            "probe_device_hostname_conn": DeviceHostnameProbeResult(
                hostname="timecapsulesamba4", hosts_lines=("127.0.0.1 localhost timecapsulesamba4",)),
            "probe_remote_runtime_naming_identity_conn": self.runtime_identity_from_values(self.valid_doctor_values()),
            "probe_connection_state": self.probed_device(ssh_authenticated=True),
        }[name]
        if name == "probe_connection_state":
            # This one holds the error in its answer.
            refused = self.probed_device(ssh_authenticated=False, failure=refusal)
            read = mock.Mock(side_effect=lambda *_a, **_k: refused if lasting or read.call_count == 1 else answer)
        else:
            read = mock.Mock(side_effect=refusal if lasting else [refusal, *[answer] * 20])
        with mock.patch("timecapsulesmb.device.acpd.pause"):
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"), smb_instance=[],
                smb_listing=self.smb_listing_result(), smb_file_ops=[], smbd_probe=ready, mdns_probe=ready,
                extra_patches={
                    "timecapsulesmb.checks.doctor_steps.read_process_snapshot_conn": mock.Mock(
                        return_value=self.finished_listing(self.HEALTHY_SMBD_ROW)),
                    f"timecapsulesmb.checks.doctor_steps.{name}": read,
                    "timecapsulesmb.checks.doctor.check_ssh_login": login_again or mock.Mock(),
                },
            )
        self.assertGreaterEqual(read.call_count, 2)
        return run

    def test_a_device_that_stops_starting_processes_during_acpds_reads_is_not_acpds_fault(self) -> None:
        # Its acp printed nothing because it never ran.
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", return_value="sh: Cannot fork\n"):
            run = self.run_doctor_with_process_snapshot(self.finished_listing(self.HEALTHY_SMBD_ROW))
        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual([result.details["code"] for result in failures], ["device_cannot_start_programs"])
        self.assertEqual(self.apple_acpd_failures(run), [])
        run.mocks.probe_managed_smbd_conn.assert_not_called()

    def test_run_doctor_checks_goes_on_past_a_stuck_disk_while_smbd_serves(self) -> None:
        # A USB disk stuck while the internal disk's Samba serves: the checks
        # after the verdict still say how sharing is.
        run = self.run_doctor_with_process_snapshot(self.finished_listing(self.STALLED_DISK_ROWS, self.HEALTHY_SMBD_ROW))

        self.assertEqual(len([r for r in run.results if r.details.get("code") == "disk_not_responding"]), 1)
        run.mocks.probe_managed_smbd_conn.assert_called()

    MEMORY_DISKD_ROW = "  377 1 39 D 127 vmmapva 0:00.40 diskd"

    def test_diskd_waiting_for_kernel_memory_is_one_verdict_in_its_own_words(self) -> None:
        # It holds up MaSt and ACPd as a disk stall does: one verdict, with no
        # ACPd failure beside it, that names kernel memory and leaves out the
        # failing-disk steps, under its own code, so nothing counts it as a
        # disk.
        from timecapsulesmb.device.held_up import KERNEL_MEMORY_LOW_MESSAGE, KERNEL_MEMORY_LOW_WAY_OUT
        evidence = {"remote_kern_limits": "kern.maxfiles = 4096", "remote_kernel_table_full": []}
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False), \
                mock.patch("timecapsulesmb.device.acpd.network_silent_details", return_value=evidence):
            run = self.run_doctor_with_process_snapshot(
                self.finished_listing(self.MEMORY_DISKD_ROW, self.HEALTHY_SMBD_ROW))

        self.assertEqual([r for r in run.results if r.details.get("code") == "disk_not_responding"], [])
        disk = [result for result in run.results if result.details.get("code") == "kernel_memory_low"]
        self.assertEqual(len(disk), 1)
        self.assertNotIn("kernel_memory", disk[0].details)
        self.assertNotIn("disk_check", disk[0].details)
        self.assertEqual(
            disk[0].message,
            f"{KERNEL_MEMORY_LOW_MESSAGE} Stuck: diskd (pid 377) waiting on vmmapva for 127+ s. "
            f"{KERNEL_MEMORY_LOW_WAY_OUT}",
        )
        self.assertEqual(self.apple_acpd_failures(run), [])
        self.assertFalse(any("blocked in the kernel" in result.message for result in run.results))
        self.assertEqual(run.debug_fields["acpd_problems"], ["syut_silent"])

    STUCK_REPAIR_ROW = "  4211 4200 4200 D 127 biowait 1:12.04 fsck_hfs"
    RUNNING_REPAIR_ROW = "  4211 4200 4200 R 0 - 1:12.04 fsck_hfs"

    def test_a_stuck_disk_check_gives_a_running_repair_more_minutes_before_the_unplug(self) -> None:
        # As the disk_check_not_responding card does: a repair on a failing
        # disk can wait that long on one read and still finish. The code stays,
        # for the dashboard and the disk-not-mounting step.
        from timecapsulesmb.device.held_up import DISK_CHECK_STALL_WAIT
        run = self.run_doctor_with_process_snapshot(self.finished_listing(self.STUCK_REPAIR_ROW, self.HEALTHY_SMBD_ROW))

        disk = [result for result in run.results if result.details.get("code") == "disk_not_responding"]
        self.assertEqual(len(disk), 1)
        self.assertIs(disk[0].details["disk_check"], True)
        self.assertLess(disk[0].message.index(DISK_CHECK_STALL_WAIT), disk[0].message.index("Unplug the device"))
        # Stuck, it is the disk verdict, not a check still running.
        self.assertFalse(any(result.details.get("code") == "disk_check_running" for result in run.results))

        plain = self.run_doctor_with_process_snapshot(self.finished_listing(self.STALLED_DISK_ROWS, self.HEALTHY_SMBD_ROW))
        disk = [result for result in plain.results if result.details.get("code") == "disk_not_responding"]
        self.assertNotIn("disk_check", disk[0].details)
        self.assertNotIn(DISK_CHECK_STALL_WAIT, disk[0].message)

    def test_a_disk_check_still_running_is_reported_as_what_keeps_its_volume_away(self) -> None:
        # A Disk Repair that went on after its session ended: its volume is
        # unmounted meanwhile, which the other checks would only call missing.
        run = self.run_doctor_with_process_snapshot(self.finished_listing(self.RUNNING_REPAIR_ROW, self.HEALTHY_SMBD_ROW))

        info = [result for result in run.results if result.details.get("code") == "disk_check_running"]
        self.assertEqual(len(info), 1)
        self.assertEqual(info[0].status, "INFO")
        self.assertEqual(info[0].details["programs"], "fsck_hfs")
        self.assertEqual(info[0].details["disk_checks_running"], ["fsck_hfs (pid 4211)"])
        self.assertTrue(info[0].message.startswith("A disk check (fsck_hfs) is still running on the device."))
        self.assertEqual(info[0].domain, "device")

        idle = self.run_doctor_with_process_snapshot(self.finished_listing(self.HEALTHY_SMBD_ROW))
        self.assertFalse(any(result.details.get("code") == "disk_check_running" for result in idle.results))

    def test_a_disk_being_formatted_is_the_only_thing_said_about_the_disks(self) -> None:
        # MaSt lists it blank meanwhile, which would offer a wipe, and a
        # restart could leave it unusable.
        formatting = "  501   379   379 D      2 biowait       0:03.00 newfs_hfs"
        for (row, code), disk in itertools.product(
                ((formatting, "disk_format_running"), (None, "disk_no_hfs_partition")),
                (disk_lists.INTERNAL_BLANK, disk_lists.USB_BLANK)):
            self._mast_read.return_value = acp_ran(disk_lists.mast_text(disk))
            with self.subTest(code, builtin=disk["builtin"]), mock.patch(
                    "timecapsulesmb.checks.doctor_steps.read_gpt_verdict_conn", return_value=GptVerdict("blank")), mock.patch(
                    "timecapsulesmb.device.disk_state.read_gpt_verdict_conn", return_value=GptVerdict("blank")):
                run = self.run_doctor_with_process_snapshot(
                    self.finished_listing(*((row,) if row else ()), self.HEALTHY_SMBD_ROW))
                self.assertEqual([line.details["code"] for line in self.lines_about_disks(run)], [code])

    def test_run_doctor_checks_adds_the_disk_line_when_the_second_listing_finds_the_disk(self) -> None:
        # The first listing showed only a stuck name lookup; the second shows
        # mount_hfs stuck too. The first line stays, and the disk's line names
        # what waits for the disk in the second.
        stuck_mdns = "  359 119 2 D 125 tstile 0:00.00 mDNSResponder"
        young = self.STALLED_DISK_ROWS.replace(" D 127 biolock", " D 100 biolock")
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False), \
                mock.patch("timecapsulesmb.device.acpd.read_processes",
                           return_value="\n".join([stuck_mdns, self.STALLED_DISK_ROWS])):
            run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, stuck_mdns, young]))

        stuck_lines = [r for r in run.results if isinstance(r.details, dict) and "stuck_processes" in r.details]
        self.assertEqual([r.details.get("code") for r in stuck_lines], [None, "disk_not_responding"])
        self.assertIn("mDNSResponder (pid 359) waiting on tstile for 125 s", stuck_lines[0].message)
        self.assertEqual([p["pid"] for p in stuck_lines[1].details["stuck_processes"]], [421])
        self.assertIn("mount_hfs (pid 421) waiting on biolock for 127+ s", stuck_lines[1].message)
        self.assertEqual(self.apple_acpd_failures(run), [])

    def test_run_doctor_checks_reads_the_list_again_when_acpd_is_silent_beside_a_stuck_fork(self) -> None:
        # The stuck fork is ACPd's own and stays reported; the silence is the
        # disk's, which passed the stall threshold during ACPd's reads.
        fork = "  352 119 2 S 1 nanoslp 0:00.00 ACPd"
        young = self.STALLED_DISK_ROWS.replace(" D 127 biolock", " D 100 biolock")
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False), \
                mock.patch("timecapsulesmb.device.acpd.read_processes",
                           return_value="\n".join([fork, self.STALLED_DISK_ROWS])) as listing:
            run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, fork, young]))

        listing.assert_called_once()
        disk = [r for r in run.results if r.details.get("code") == "disk_not_responding"]
        self.assertEqual(len(disk), 1)
        self.assertIn("mount_hfs (pid 421) waiting on biolock for 127+ s", disk[0].message)
        self.assertEqual([r.details["acpd_problem"] for r in self.apple_acpd_failures(run)], ["stuck_child"])

    def test_run_doctor_checks_stops_at_a_known_stall_when_acpd_cannot_be_read(self) -> None:
        # SSH failed while ACPd was read: the stuck-process step's disk verdict
        # still decides whether doctor goes on, by whether Samba serves.
        cases = {
            "no smbd": (self.finished_listing(self.STALLED_DISK_ROWS), True),
            "smbd serves": (self.finished_listing(self.STALLED_DISK_ROWS, self.HEALTHY_SMBD_ROW), False),
        }
        for name, (listing, stops) in cases.items():
            with self.subTest(name), \
                    mock.patch("timecapsulesmb.device.acpd.acpd_problems", side_effect=SshError("ssh failed")):
                run = self.run_doctor_with_process_snapshot(listing)

                self.assertEqual(
                    [r.details.get("code") for r in run.results if r.details.get("code") == "disk_not_responding"],
                    ["disk_not_responding"])
                self.assertEqual(run.mocks.probe_managed_smbd_conn.called, not stops)
                self.assertEqual(run.debug_fields["acpd_problems_error"], "SshError: ssh failed")

    def test_run_doctor_checks_stops_when_every_smbd_is_stuck_on_the_disk(self) -> None:
        # The parent and its only child both wait for the disk: nothing serves.
        stuck_parent = "  457 146 457 D 127 biowait 0:00.00 smbd"
        run = self.run_doctor_with_process_snapshot(self.finished_listing(stuck_parent, self.STUCK_SMBD_ROW))

        self.assertTrue(run.fatal)
        run.mocks.probe_managed_smbd_conn.assert_not_called()

    def test_run_doctor_checks_still_reports_an_acpd_problem_a_stuck_disk_does_not_cause(self) -> None:
        # A restart that never happened is ACPd's own, stuck disk or not.
        with mock.patch("timecapsulesmb.device.acpd.restart_verdict", return_value=RestartVerdict("hung")):
            run = self.run_doctor_with_process_snapshot(self.STALLED_DISK_ROWS)

        self.assertEqual([result.details["acpd_problem"] for result in self.apple_acpd_failures(run)],
                         ["restart_never_happened"])
        self.assertEqual(len([r for r in run.results if r.details.get("code") == "disk_not_responding"]), 1)

    def test_run_doctor_checks_names_a_diskd_stuck_on_acpd_in_place_of_the_silent_listener(self) -> None:
        # A stock diskd asleep on netio for good after its TERM (README F19):
        # its own code and fix, not ACPd's, and the link is not blamed.
        from tests.test_diskd_handoff import WEDGED_ACPD, WEDGED_DISKD
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=False) as network:
            run = self.run_doctor_with_process_snapshot(
                "\n".join([self.HEALTHY_SMBD_ROW, WEDGED_ACPD, WEDGED_DISKD]), device_reading=self.UNANSWERED_ACP_READ)

        network.assert_not_called()
        self.assertEqual(self.apple_acpd_failures(run), [])
        stuck = [result for result in run.results if result.details.get("code") == ErrorCode.DISKD_STUCK]
        self.assertEqual([result.status for result in stuck], ["FAIL"])
        self.assertTrue(stuck[0].message.startswith("Apple's disk service has waited more than 127 seconds"))
        self.assertIn("Unplug the device, wait 10 seconds", stuck[0].message)
        self.assertIn("run Activate", stuck[0].message)
        self.assertNotIn("connection to the device is not slow", stuck[0].message)
        self.assertEqual(stuck[0].details["stuck_diskd"], "diskd (pid 228) waiting on netio for 127+ s")
        self.assertEqual(run.debug_fields["acpd_problems"], ["diskd_stuck"])

    def test_run_doctor_checks_stops_at_a_diskd_stuck_on_acpd_while_samba_is_off(self) -> None:
        # The wedge leaves smbd never started: one FAIL with its fix, and none
        # of the runtime, Samba and Bonjour checks that would only restate it.
        from tests.test_diskd_handoff import WEDGED_NETBSD4
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=False):
            run = self.run_doctor_with_process_snapshot(WEDGED_NETBSD4, device_reading=self.UNANSWERED_ACP_READ)

        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual([result.details.get("code") for result in failures], [ErrorCode.DISKD_STUCK])
        self.assertTrue(run.fatal)
        run.mocks.check_authenticated_smb_listing.assert_not_called()

    def test_run_doctor_checks_does_not_call_a_listing_cut_short_a_quit_acpd(self) -> None:
        run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW)

        self.assertEqual(self.apple_acpd_failures(run), [])
        self.assertEqual(run.debug_fields["acpd_problems"], [])

    UNANSWERED_ACP_READ = AirportAcpReading(password_matches=None, error="ACP receive failed: timed out")

    def test_run_doctor_checks_fails_an_apple_acpd_that_answers_its_own_acp_but_not_the_network(self) -> None:
        evidence = {"remote_kern_limits": "kern.maxfiles = 4096", "remote_kernel_table_full": []}
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=False) as network, \
                mock.patch("timecapsulesmb.device.acpd.network_silent_details", return_value=evidence):
            run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW, device_reading=self.UNANSWERED_ACP_READ)

        network.assert_called_once()
        failures = self.apple_acpd_failures(run)
        self.assertEqual([result.details["acpd_problem"] for result in failures], ["network_silent"])
        # The SSH read is tunnelled over the same link: a slow link and a full
        # file table are named beside ACPd's listener, and the unplug comes
        # after the link.
        self.assertTrue(failures[0].message.startswith(
            "No answer from Apple ACPd over the network: either the connection to the device is too slow, the "
            "device has too many files open (several Macs connected at once can cause this), or the AirPort "
            "service no longer answers the network (a bug in Apple's firmware)."
        ))
        self.assertIn("If the connection to the device is not slow, unplug the device", failures[0].message)
        self.assertIn("then check again", failures[0].message)
        self.assertEqual(failures[0].domain, "device")
        self.assertEqual(run.debug_fields["acpd_problems"], ["network_silent"])
        # The evidence reaches telemetry, not only the check's details.
        self.assertEqual(failures[0].details["remote_kernel_table_full"], [])
        self.assertEqual(run.debug_fields["remote_kernel_table_full"], [])
        self.assertTrue(run.fatal)

    def run_doctor_with_acp_unanswered_here(self, acp_error: str | None, *, client: dict[str, str] | None = None, ssh_port: str | None = None):
        """ACPd answers the network through SSH, and not this program: its
        connects to ACP's port get `acp_error`, to port 22 `ssh_port`."""
        reading = AirportAcpReading(password_matches=None, error=f"Could not connect to ACP on 10.0.0.2:5009: {acp_error or 'timed out'}")
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=True) as self.network, \
                mock.patch.dict("os.environ", client or {}), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error",
                           side_effect=lambda _host, port, _timeout: acp_error if port == 5009 else ssh_port):
            return self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW, device_reading=reading)

    def test_run_doctor_checks_warns_when_only_acp_is_blocked_from_this_computer(self) -> None:
        # Not ACPd's problem, and file sharing may work: a warning, about this
        # computer. Without it nothing here says why deploy will refuse.
        for acp_error in (TURNED_DOWN, "[Errno 1] Operation not permitted", "timed out"):
            for client in ({}, {"TCAPSULE_CLIENT": APP_CLIENT}):
                with self.subTest(acp_error=acp_error, client=client):
                    run = self.run_doctor_with_acp_unanswered_here(acp_error, client=client)
                    self.network.assert_called_once()
                    self.assertEqual(self.apple_acpd_failures(run), [])
                    self.assertEqual(run.debug_fields["acpd_problems"], [])
                    blocked = [result for result in run.results if result.details.get("code") == "acp_unreachable"]
                    self.assertEqual([(result.status, result.domain) for result in blocked], [("WARN", "computer")])
                    self.assertIn(f"cannot reach AirPort ACP at 10.0.0.2 on port 5009 ({acp_error})", blocked[0].message)
                    self.assertIn("deploy and other commands that restart the device refuse to run", blocked[0].message)
                    # SMB and Bonjour may work, so they are checked.
                    self.assertFalse([result for result in run.results if result.details.get("code") == "network_not_checked"])

    def test_run_doctor_checks_says_nothing_of_one_missed_acp_read(self) -> None:
        with mock.patch("timecapsulesmb.checks.doctor_steps.read_admin_password", return_value=acp_reading(True)) as retry:
            run = self.run_doctor_with_acp_unanswered_here(None)
        self.network.assert_called_once()
        retry.assert_called_once()
        self.assertFalse([result for result in run.results if result.details.get("code") == "acp_unreachable"])

    def test_tcp_reopens_but_the_authenticated_acp_retry_still_times_out(self) -> None:
        run = self.run_doctor_with_acp_unanswered_here(None)
        warnings = [r for r in run.results if r.details.get("code") == "acp_unreachable"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0].status, "WARN")
        self.assertIn("timed out", warnings[0].message)

    def test_run_doctor_checks_reports_a_mac_that_refuses_every_port_once(self) -> None:
        run = self.run_doctor_with_acp_unanswered_here(TURNED_DOWN, client={"TCAPSULE_CLIENT": APP_CLIENT}, ssh_port=TURNED_DOWN)
        codes = [result.details.get("code") for result in run.results]
        self.assertEqual((codes.count("acp_no_route"), codes.count("acp_unreachable")), (1, 0))

    def test_run_doctor_checks_reads_apple_acpd_through_ssh_only_after_an_unanswered_read(self) -> None:
        for reading in (None, AirportAcpReading(password_matches=True)):
            with self.subTest(reading=reading):
                with mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", return_value=False) as network:
                    run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW, device_reading=reading)
                network.assert_not_called()
                self.assertEqual(self.apple_acpd_failures(run), [])

    def test_run_doctor_checks_skips_apple_acpd_when_the_forward_fails(self) -> None:
        # An SSH failure is the device's or the network's, not ACPd's.
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers_network", side_effect=SshError("tunnel failed")):
            run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW, device_reading=self.UNANSWERED_ACP_READ)

        self.assertEqual(self.apple_acpd_failures(run), [])
        self.assertNotIn("acpd_problems", run.debug_fields)

    def test_run_doctor_checks_passes_a_healthy_apple_acpd(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.read_processes") as processes:
            run = self.run_doctor_with_process_snapshot("\n".join([self.HEALTHY_SMBD_ROW, self.STUCK_ACPD_ROWS.splitlines()[0]]))

        # The stuck-process step's listing is used, not read again.
        processes.assert_not_called()
        self.assertEqual(self.apple_acpd_failures(run), [])
        self.assertEqual(run.debug_fields["acpd_problems"], [])

    def test_run_doctor_checks_asks_apple_acpd_nothing_when_ps_did_not_answer(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers") as answer, \
                mock.patch("timecapsulesmb.device.acpd.restart_verdict") as marker:
            run = self.run_doctor_with_process_snapshot(SshCommandTimeout("Timed out waiting for ssh command to finish: /bin/ps"))

        answer.assert_not_called()
        # Only the look for a restart under way, before the listing.
        marker.assert_called_once()
        self.assertEqual(self.apple_acpd_failures(run), [])
        self.assertNotIn("acpd_problems", run.debug_fields)

    def test_run_doctor_checks_skips_apple_acpd_when_ssh_cannot_ask(self) -> None:
        from timecapsulesmb.transport.errors import SshError

        for read in ("acpd_answers", "restart_verdict"):
            with self.subTest(read=read):
                with mock.patch(f"timecapsulesmb.device.acpd.{read}", side_effect=SshError("Connection reset")):
                    run = self.run_doctor_with_process_snapshot(self.HEALTHY_SMBD_ROW)

                self.assertEqual(self.apple_acpd_failures(run), [])
                self.assertNotIn("acpd_problems", run.debug_fields)

    def run_doctor_with_hostname(self, probe: DeviceHostnameProbeResult, *, started_seconds_ago: float = 3600.0):
        return self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_bonjour=True,
            skip_smb=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_device_hostname_conn": mock.Mock(return_value=probe),
                "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(
                    return_value=ManagerStartupAgeProbeResult(started_seconds_ago, f"manager started {int(started_seconds_ago)}s ago")
                ),
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
                "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
            },
        )

    def run_doctor_with_manager(
        self, manager: ManagerStartupAgeProbeResult, *, debug_fields=None, log_tails=None, extra_patches=None,
    ):
        smbd = mock.Mock(side_effect=AssertionError("the startup wait probed smbd"))
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_bonjour=True,
            skip_smb=True,
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(return_value=manager),
                "timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": smbd,
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value=log_tails or {}),
                "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
                **(extra_patches or {}),
            },
        )
        return run, smbd

    def test_doctor_stops_at_a_payload_missing_or_damaged_without_waiting_for_startup(self) -> None:
        # An Erase in AirPort Utility, or a binary on the disk that fails its
        # deployed checksum: Samba stays off until a reinstall, so doctor
        # neither waits out the startup window nor lists what follows.
        logs = {
            "payload=missing": "umount: /Volumes/dk2: Device busy\nInitialized /dev/rdk2 as a 1861 GB HFS Plus volume",
            "payload=damaged": "copy verify failed: /Volumes/dk2/.samba4/smbd -> /mnt/Memory/samba4/sbin/smbd: "
                               "CRC-32 read da7a298c, deployed 961339d2",
            # A disk that could not read smbd: no kernel line here (NetBSD 4's
            # wraps), so the verdict alone says the disk is failing, with its
            # code and way out instead of a reinstall. Its manager is past the
            # startup window: a younger one may still clear it, so doctor
            # waits for that (below).
            "payload=unreadable": "copy read failed: /Volumes/dk2/.samba4/smbd -> /mnt/Memory/samba4/sbin/smbd: "
                                  "Operation timed out (copied 3211264 of 10307500 bytes in 180 s)",
        }
        for problem in (problem for problem in DISK_PAYLOAD_PROBLEMS if problem.samba_off):
            log = logs[problem.token]
            with self.subTest(problem.token):
                debug_fields: dict[str, object] = {}
                age = 600.0 if problem.replaces_disk else 12.0
                run, smbd = self.run_doctor_with_manager(
                    ManagerStartupAgeProbeResult(age, f"manager started {int(age)}s ago", payload_problems=(problem,)),
                    debug_fields=debug_fields,
                    log_tails={"remote_manager_log_tail": log},
                )

                failure = run.results[-1]
                self.assertEqual((failure.status, failure.message), ("FAIL", problem.message))
                self.assertEqual(failure.details["code"], problem.code)
                self.assertTrue(run.fatal)
                smbd.assert_not_called()
                self.assertEqual(sum(result.status == "FAIL" for result in run.results), 1)
                # One flag per cause, so a query reads the same key in every
                # release's telemetry.
                for other in DISK_PAYLOAD_PROBLEMS:
                    self.assertEqual(debug_fields["manager_startup_age"][other.debug_key], other is problem)
                self.assertEqual({other.debug_key for other in DISK_PAYLOAD_PROBLEMS},
                                 {"payload_missing", "payload_damaged", "payload_unreadable",
                                  "rsync_missing", "rsync_damaged", "rsync_unreadable"})
                self.assertEqual(problem.code == ErrorCode.PAYLOAD_UNREADABLE_ON_DISK, problem.token == "payload=unreadable")
                self.assertEqual("replace the disk" in failure.message, problem.token == "payload=unreadable")
                # The manager's log reaches telemetry: it shows what removed
                # or damaged the payload.
                self.assertEqual(debug_fields["remote_manager_log_tail"], log)
                self.assertEqual(debug_fields["remote_runtime_ram_diagnostics"], "ram ok")

    def test_doctor_reports_a_verdict_that_leaves_samba_on_in_the_rsync_check(self) -> None:
        # rsync=missing or rsync=damaged keeps only rsync off: doctor goes on
        # through the Samba checks, and the rsync check fails with why instead
        # of waiting for rsync. The manager's log reaches telemetry, as for
        # any verdict.
        logs = {
            "rsync=missing": "stage: /Volumes/dk2/.samba4/rsync is missing",
            "rsync=damaged": "copy verify failed: /Volumes/dk2/.samba4/rsync -> /mnt/Memory/samba4/sbin/rsync: "
                             "CRC-32 read 1, deployed 2",
            "rsync=unreadable": "copy read failed: /Volumes/dk2/.samba4/rsync -> /mnt/Memory/samba4/sbin/rsync: "
                                "Input/output error (copied 32768 of 1037900 bytes in 4 s)",
        }
        problems = [problem for problem in DISK_PAYLOAD_PROBLEMS if not problem.samba_off]
        self.assertEqual({problem.token for problem in problems}, set(logs))
        for problem in problems:
            with self.subTest(problem.token):
                debug_fields: dict[str, object] = {}
                rsync = mock.Mock(side_effect=AssertionError("doctor probed rsync"))
                smbd = mock.Mock(return_value=mock.Mock(ready=True, detail="managed smbd ready",
                                                        lines=("PASS:managed smbd parent process is running",)))
                run, _ = self.run_doctor_with_manager(
                    ManagerStartupAgeProbeResult(400.0, "manager started 400s ago", payload_problems=(problem,)),
                    debug_fields=debug_fields,
                    log_tails={"remote_manager_log_tail": logs[problem.token]},
                    extra_patches={
                        "timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": smbd,
                        "timecapsulesmb.checks.doctor_steps.probe_managed_rsync_conn": rsync,
                    },
                )
                failures = [result for result in run.results if result.status == "FAIL"]
                self.assertEqual([(result.message, result.details.get("code")) for result in failures],
                                 [(problem.message, problem.code)])
                smbd.assert_called()
                rsync.assert_not_called()
                self.assertTrue(debug_fields["manager_startup_age"][problem.debug_key])
                self.assertEqual(debug_fields["remote_manager_log_tail"], logs[problem.token])

    # This boot's disk errors (device.disk_errors).
    DISK_ERRORS = ("NetBSD IAL (ERROR)  [0 0] device error occured",)
    SMBD_DOWN = mock.Mock(ready=False, detail="managed smbd parent process is not running",
                          lines=("FAIL:managed smbd parent process is not running",))

    def run_doctor_with_disk_errors(self, manager, errors, *, smbd=None, debug_fields=None, extra=None, inventory=None):
        """`inventory`: read_disk_inventory_conn's mock; by default MaSt did
        not answer (None)."""
        read = mock.Mock(return_value=errors)
        patches = {
            "timecapsulesmb.checks.doctor_steps.read_disk_errors_conn": read,
            "timecapsulesmb.checks.doctor_steps.read_disk_inventory_conn": inventory or mock.Mock(return_value=None),
            **(extra or {}),
        }
        if smbd is not None:
            patches["timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn"] = mock.Mock(return_value=smbd)
        # A Samba that stays down is retried on the doctor's clock, which these
        # runs never wait out in real time.
        with mock.patch("time.sleep"):
            run, _ = self.run_doctor_with_manager(manager, debug_fields=debug_fields, extra_patches=patches)
        return run, read

    @staticmethod
    def fail_codes(run) -> list[str]:
        return [result.details.get("code") or result.message for result in run.results if result.status == "FAIL"]

    MISSING = next(problem for problem in DISK_PAYLOAD_PROBLEMS if problem.token == "payload=missing")

    def checkup_of_disks(self, *lists, installed="dk2", copies=(), mounted=None, missing=False, age=600.0, model="AirPortTimeCapsule8,119",
                         gpt="blank", manager=None, smbd=None, extra=None):
        """A Checkup of a device whose MaSt lists `lists[0]`, then `lists[1]`
        when it is read again (None: no answer). `installed`: the volume the
        config names, on a USB disk but for dk2; "" for an install that names
        none. `copies`: where the files are when no listed volume is the one
        named. `mounted`: whether each mounted volume is writable, or "not
        read". `manager`: more of what its title says."""
        def stored(_connection, listed, *, look):
            named = disk_lists.UUIDS.get(installed, "")
            looked = {volume.partition_device for volume in listed
                      if volume.builtin == (installed == "dk2") or not installed}
            nobody_looked = named in {volume.adisk_uuid for volume in listed} if named else not look
            return PayloadCopies(
                named,
                None if nobody_looked or not listed else frozenset(f"/Volumes/{part}" for part in copies if part in looked),
                {"/Volumes/dk2": True, "/Volumes/dk5": True} if mounted is None
                else None if mounted == "not read" else mounted,
                on_usb=installed != "dk2" if installed else None)

        first = lists[0]
        self._mast_read.return_value = acp_ran(failed_get("MaSt") if first is None else disk_lists.mast_text(*first))
        again = None if len(lists) < 2 or lists[1] is None else disk_lists.read_of(*lists[1]).disks
        self.copies_read = mock.Mock(side_effect=stored)
        self.table_read = mock.Mock(return_value=GptVerdict(gpt))
        self.read_again = mock.Mock(return_value=again)
        self.disk_fields: dict[str, object] = {}
        with mock.patch("timecapsulesmb.device.disk_state.probe_remote_airport_identity_conn",
                        return_value=mock.Mock(model=model, syap=None)), \
                mock.patch("timecapsulesmb.device.disk_state.read_gpt_verdict_conn", self.table_read):
            run, _smbd = self.run_doctor_with_manager(
                ManagerStartupAgeProbeResult(
                    age, "manager started", **{"payload_problems": (self.MISSING,) if missing else (), **(manager or {})}),
                debug_fields=self.disk_fields,
                extra_patches={
                    "timecapsulesmb.checks.doctor_steps.read_gpt_verdict_conn": self.table_read,
                    "timecapsulesmb.checks.internal_disk.read_payload_copies_conn": self.copies_read,
                    "timecapsulesmb.checks.doctor.read_disk_inventory_conn": self.read_again,
                    "timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": mock.Mock(return_value=smbd or self.SMBD_UP),
                    **(extra or {}),
                },
            )
        return run

    UNUSABLE_DISK_CODES = frozenset((
        "internal_disk_not_detected", "internal_disk_not_in_use_yet", "internal_disk_read_only",
        "internal_disk_not_in_use", "samba_on_usb_disk", "payload_missing_from_disk", "disk_no_hfs_partition",
        "disk_seagate_failed", "disk_size_misreported", "usb_disk_read_only",
    ))

    # Every way the internal disk can be out, beside no other disk.
    OUT_DISKS = (
        ("not listed", (), {}),
        ("mounted read-only", (disk_lists.INTERNAL,), {"mounted": {"/Volumes/dk2": False}}),
        ("its volume not mounted", (disk_lists.INTERNAL,), {"mounted": {}}),
        ("blank", (disk_lists.INTERNAL_BLANK,), {}),
        ("Apple's layout, no volume listed", (disk_lists.INTERNAL_BLANK,), {"gpt": "apple_hfs"}),
        ("its table could not be read", (disk_lists.INTERNAL_BLANK,), {"gpt": "unreadable"}),
        ("disconnected by the firmware", (disk_lists.INTERNAL_LOST,), {}),
        ("the wrong size", (disk_lists.INTERNAL_WRONG_SIZE,), {}),
    )
    WD_ERRORS = ("wd0: (uncorrectable data error)",)
    SD_ERROR = "sd1a: error reading fsbn 64 of 64-79 (sd1 bn 64; cn 0 tn 2 sn 0)"

    @staticmethod
    def smart_failing(disks):
        return tuple(dict(disk, smartStatus="failing") if disk["builtin"] else disk for disk in disks)

    def internal_errors(self, errors=WD_ERRORS):
        return {"timecapsulesmb.checks.internal_disk.read_disk_errors_conn": mock.Mock(return_value=errors)}

    def lines_about_disks(self, run, *, but=()) -> list[CheckResult]:
        """What a Checkup says of the disks; `but`: the codes of the lines a
        case put there."""
        return [result for result in run.results if result.status in ("FAIL", "WARN", "INFO")
                and str(result.details.get("code", "")).startswith((
                    "disk_", "internal_disk", "usb_disk", "payload_missing", "samba_on"))
                and result.details["code"] not in ("disk_info", *but)]

    def disk_lines(self, run) -> list[tuple[str, str]]:
        return [(result.status, result.details["code"]) for result in run.results
                if result.details.get("code") in self.UNUSABLE_DISK_CODES]

    def test_checkup_names_an_internal_disk_that_is_out(self) -> None:
        # Each beside a USB disk that serves: a warning, since Samba runs.
        INTERNAL, USB, BLANK = disk_lists.INTERNAL, disk_lists.USB, disk_lists.INTERNAL_BLANK
        read_only = {"/Volumes/dk2": False, "/Volumes/dk5": True}
        gone = dict(INTERNAL, softDisconnected=True, partitions=[])
        cases = (
            ("not listed", (USB,), {}, "internal_disk_not_detected", "not_listed"),
            ("mounted read-only", (INTERNAL, USB), {"mounted": read_only}, "internal_disk_read_only", "read_only"),
            ("blank", (BLANK, USB), {}, "disk_no_hfs_partition", "blank"),
            ("Apple's layout, no volume listed", (BLANK, USB), {"gpt": "apple_hfs"}, "internal_disk_not_in_use",
             "volume_not_listed"),
            ("disconnected by the firmware", (gone, USB), {}, "internal_disk_not_in_use", "soft_disconnected"),
            # The manager mounts every volume MaSt lists.
            ("its volume not mounted", (INTERNAL, USB), {"mounted": {"/Volumes/dk5": True}}, "internal_disk_not_in_use",
             "not_mounted"),
            ("a failed Seagate", (disk_lists.INTERNAL_FAILED, USB), {}, "disk_seagate_failed", "seagate_failed"),
            ("the wrong size", (disk_lists.INTERNAL_WRONG_SIZE, USB), {}, "disk_size_misreported", "size_misreported"),
            # Nothing was read from it, so nothing says it may be wiped.
            ("its table could not be read", (BLANK, USB), {"gpt": "unreadable"}, "internal_disk_not_in_use",
             "table_unreadable"),
        )
        for name, disks, device, code, state in cases:
            with self.subTest(name):
                run = self.checkup_of_disks(disks, installed="dk5", **device)
                self.assertEqual(self.disk_lines(run), [("WARN", code)])
                self.assertEqual(self.disk_fields["internal_disk_state"], state)
                self.assertFalse(run.fatal)

    def test_checkup_fails_an_internal_disk_that_is_out_when_nothing_serves(self) -> None:
        # The manager's title says nothing here: it calls the files missing
        # only when it had a writable volume to look at.
        INTERNAL, USB = disk_lists.INTERNAL, disk_lists.USB
        for name, disks, mounted, line in (
            ("nothing listed", (), {}, ("FAIL", "internal_disk_not_detected")),
            ("a USB disk that did not mount", (USB,), {}, ("FAIL", "internal_disk_not_detected")),
            ("mounted read-only alone", (INTERNAL,), {"/Volumes/dk2": False}, ("FAIL", "internal_disk_read_only")),
            ("both read-only", (INTERNAL, USB), {"/Volumes/dk2": False, "/Volumes/dk5": False},
             ("FAIL", "internal_disk_read_only")),
            ("a table that could not be read", (disk_lists.INTERNAL_BLANK,), {}, ("FAIL", "internal_disk_not_in_use")),
            ("its volume not mounted", (INTERNAL,), {}, ("FAIL", "internal_disk_not_in_use")),
        ):
            with self.subTest(name):
                self.assertEqual(self.disk_lines(self.checkup_of_disks(disks, mounted=mounted, gpt="unreadable")), [line])

    def test_checkup_blames_no_disk_for_a_volume_something_else_keeps_unmounted(self) -> None:
        INTERNAL, USB = disk_lists.INTERNAL, disk_lists.USB
        on_usb = {"/Volumes/dk5": True}
        def repairing(_target, _remote, sink):
            sink.add(CheckResult("WARN", "a disk check is running", details={"code": "disk_check_running"}))
            return doctor_steps_module.ProcessSnapshotState()
        for name, device in (
            ("a disk check holds it", {"extra": {"timecapsulesmb.checks.doctor._doctor_check_stuck_processes": repairing}}),
            ("Apple's diskd still has the disks", {"manager": {"handoff": DiskdHandoff("stopping", 1, "none")}}),
            ("no manager runs to mount it", {"age": None}),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks((INTERNAL, USB), mounted=on_usb, **device)
                self.assertEqual(self.disk_lines(run), [])
                self.assertNotIn("internal_disk_state", self.disk_fields)
        # The mount table still counts: a read-only volume is one.
        read_only = {"/Volumes/dk2": False, "/Volumes/dk5": True}
        run = self.checkup_of_disks((INTERNAL, USB), installed="dk5", mounted=read_only,
                                    age=None)
        self.assertEqual(self.disk_lines(run), [("WARN", "internal_disk_read_only")])
        # A USB disk nobody mounted: without a manager, Activate may serve
        # from it; a manager that runs would have mounted it.
        for age, failures in ((None, []), (600.0, ["disk_not_mounting"])):
            run = self.checkup_of_disks((INTERNAL, USB), installed="dk5", mounted={"/Volumes/dk2": False}, age=age)
            self.assertEqual(self.disk_lines(run), [("WARN", "internal_disk_read_only")])
            self.assertEqual(self.fail_codes(run), failures)
        run = self.checkup_of_disks((INTERNAL, USB), installed="dk5", mounted=on_usb,
                                    manager={"handoff": DiskdHandoff("ready", 1, "none")})
        self.assertEqual(self.disk_lines(run), [("WARN", "internal_disk_not_in_use")])

    def test_an_internal_disk_that_never_mounts_keeps_its_own_line(self) -> None:
        # Told as not in use at first, and as not mounting once the manager has
        # waited 10 minutes for it. What Install could do about it stays.
        INTERNAL, USB = disk_lists.INTERNAL, disk_lists.USB
        on_usb, move = {"/Volumes/dk5": True}, ("FAIL", "payload_missing_from_disk")
        for name, disks, mounted, beside in (("alone", (INTERNAL,), {}, []), ("beside a USB disk", (INTERNAL, USB), on_usb, [move]),
                                             ("beside a USB disk that does not mount", (INTERNAL, USB), {}, [])):
            for waited, code in ((None, "internal_disk_not_in_use"), (1260, "disk_not_mounting")):
                with self.subTest(name, waited=waited), mock.patch("time.sleep"):
                    run = self.checkup_of_disks(disks, mounted=mounted, manager={"unmounted_since": waited}, smbd=self.SMBD_DOWN)
                    self.assertEqual([(line.status, line.details["code"]) for line in self.lines_about_disks(run)],
                                     [("FAIL", code), *beside])
                    self.assertEqual(self.disk_fields["internal_disk_state"], "not_mounted")
                    if beside:
                        self.assertEqual(run.results[-1].details["payload_missing"], "usb_disk")

    def test_a_usb_disk_whose_volume_never_appears_does_not_mount(self) -> None:
        # Its table has an Apple volume, and the device lists none.
        BLANK, does_not_mount = disk_lists.USB_BLANK, ("FAIL", "disk_not_mounting")
        extreme = {"model": "AirPort7,120"}
        for name, disks, device, lines in (
            ("an Extreme's", (BLANK,), extreme, [does_not_mount]),
            ("an Extreme's, by an install that names no volume", (BLANK,), {**extreme, "installed": ""}, [does_not_mount]),
            ("beside no internal disk", (BLANK,), {}, [("WARN", "internal_disk_not_detected"), does_not_mount]),
            ("not Samba's", (BLANK,), {"installed": "dk2"}, [("FAIL", "internal_disk_not_detected")]),
            ("its table has none", (BLANK,), {**extreme, "gpt": "blank"}, [("FAIL", "disk_no_hfs_partition")]),
            ("the device is starting", (BLANK,), {**extreme, "age": 5.0, "extra": self.EARLY_STOPS["another version"]}, []),
            ("its errors were logged", (BLANK,), {**extreme, "extra": self.logged_errors(self.SD_ERROR)},
             [("FAIL", "disk_failing")]),
        ):
            with self.subTest(name), mock.patch("time.sleep"):
                run = self.checkup_of_disks(
                    disks, disks, **{"installed": "dk5", "mounted": {}, "gpt": "apple_hfs", "smbd": self.SMBD_DOWN, **device})
                self.assertEqual([(line.status, line.details["code"]) for line in self.lines_about_disks(run)], lines)

    def test_no_copy_is_looked_for_on_a_disk_the_device_is_working_on(self) -> None:
        both, on_both = (disk_lists.INTERNAL, disk_lists.USB), {"/Volumes/dk2": True, "/Volumes/dk5": True}
        for name, extra, volumes, look in (("none", {}, 2, True), ("a disk check", self.holds()["a disk check"]["extra"], 0, False)):
            with self.subTest(name):
                self.checkup_of_disks(both, mounted=on_both, extra=extra)
                for call in self.copies_read.call_args_list:
                    self.assertEqual((len(call.args[1]), call.kwargs), (volumes, {"look": look}))

    def test_checkup_gives_no_advice_a_volume_in_memory_or_a_busy_disk_forbids(self) -> None:
        # A restart or an unplug would destroy the volume, or ruin the disk
        # being formatted; a wipe or a repair would get in the way.
        def said(code):
            def step(_target, _remote, sink):
                sink.add(CheckResult("FAIL" if code == "disk_volumes_in_memory" else "INFO", "said", details={"code": code}))
                return doctor_steps_module.ProcessSnapshotState()
            return {"timecapsulesmb.checks.doctor._doctor_check_stuck_processes": step}
        for code in ("disk_volumes_in_memory", "disk_format_running", "disk_check_running"):
            for name, disks, device in self.OUT_DISKS:
                for missing, smart in itertools.product((False, True), (False, True)):
                    with self.subTest(code, disk=name, missing=missing, smart=smart):
                        run = self.checkup_of_disks(self.smart_failing(disks) if smart else disks, missing=missing,
                                                    extra=said(code), **device)
                        # The SMART line stands on its own: it says to copy the files off.
                        rest = self.lines_about_disks(run, but=(code, "disk_smart_failing"))
                        busy = code != "disk_volumes_in_memory"
                        self.assertEqual([line.details["code"] for line in rest],
                                         ["payload_missing_from_disk"] if missing and busy else [])
                        for line in rest:
                            self.assertEqual(line.details["payload_missing"], "busy")
                            self.assertNotRegex(line.message, r"(?i)restart|unplug|wipe|repair|install /")

    def holds(self) -> dict[str, dict[str, object]]:
        """What keeps a Checkup from judging the disks (disk_state.DiskHold)."""
        def said(code, step, **details):
            def add(_target, _remote, *rest):
                rest[-2 if step == "acpd" else -1].add(CheckResult("FAIL", "said", details={"code": code, **details}))
                return SimpleNamespace(stop=False, restarting=False) if step == "acpd" else (
                    doctor_steps_module.ProcessSnapshotState())
            name = "_doctor_check_apple_acpd" if step == "acpd" else "_doctor_check_stuck_processes"
            return {"extra": {f"timecapsulesmb.checks.doctor.{name}": add}}
        return {
            "a process stuck on the disk": said("disk_not_responding", "processes"),
            "Apple's disk service is stuck": said("diskd_stuck", "acpd"),
            "too little kernel memory": said("kernel_memory_low", "processes"),
            "volumes only in memory": said("disk_volumes_in_memory", "processes"),
            "a disk check": said("disk_check_running", "processes"),
            "a process list that was not read": {"extra": {
                "timecapsulesmb.checks.doctor_steps.read_process_snapshot_conn": mock.Mock(side_effect=SshError("failed")),
                "timecapsulesmb.checks.doctor_steps.read_uninterruptible_processes_conn": mock.Mock(return_value=("", ""))}},
            "Apple's diskd still has the disks": {
                "manager": {"handoff": DiskdHandoff("starting", 1, "none"), "now_monotonic_ms": 600_000}},
        }

    def test_checkup_judges_no_disk_under_a_hold(self) -> None:
        # MaSt may list nothing, or a disk without its volume, while the device
        # is in any of these, and "unplug it" or a wipe could make it worse.
        USB = disk_lists.USB
        for hold, held in self.holds().items():
            for name, disks, device in self.OUT_DISKS:
                for beside, installed in (((), "dk2"), ((USB,), "dk5")):
                    mounted = {**device.get("mounted", {}), **({"/Volumes/dk5": True} if beside else {})}
                    with self.subTest(hold, disk=name, installed=installed):
                        run = self.checkup_of_disks((*disks, *beside), installed=installed, **{**device, **held, "mounted": mounted})
                        self.assertEqual(self.disk_lines(run), [])
                        self.table_read.assert_not_called()
            with self.subTest(hold, disk="Samba's USB disk is not listed"):
                run = self.checkup_of_disks((disk_lists.INTERNAL,), installed="dk5", **held)
                self.assertEqual(self.disk_lines(run), [])

    @staticmethod
    def logged_errors(line):
        """The kernel's disk errors this boot, for every step that reads them."""
        read = mock.Mock(return_value=(line,))
        return {"timecapsulesmb.checks.internal_disk.read_disk_errors_conn": read,
                "timecapsulesmb.checks.doctor_steps.read_disk_errors_conn": read}

    def test_a_disk_that_must_stay_where_it_is_gets_no_advice_to_take_it_out(self) -> None:
        # A check or a format would be cut off, and a volume that is only in
        # memory lost, by what a failing disk's line says to do.
        busy, in_memory = self.holds()["a disk check"]["extra"], self.holds()["volumes only in memory"]["extra"]
        works = [("FAIL", "payload_missing_from_disk")]
        for name, manager, plain, during in (
            ("no disk mounts", {"unmounted_since": 1260}, "disk_failing", works),
            ("the files could not be read", {"payload_problems": (DISK_PAYLOAD_UNREADABLE,)}, "disk_failing", works),
            ("the files are damaged", {"payload_problems": (DISK_PAYLOAD_DAMAGED,)}, "disk_failing", works),
            ("no verdict", {}, "disk_failing", []),
        ):
            for hold, extra, lines in (("neither", {}, None), ("a disk check", busy, during), ("only in memory", in_memory, [])):
                with self.subTest(name, hold=hold), mock.patch("time.sleep"):
                    run = self.checkup_of_disks((disk_lists.INTERNAL,), mounted={}, manager=manager, smbd=self.SMBD_DOWN,
                                                extra={**self.logged_errors(self.WD_ERRORS[0]), **extra})
                    codes = self.fail_codes(run)
                    self.assertEqual(plain in codes, lines is None)
                    if lines is None:
                        continue
                    self.assertNotIn("payload_unreadable_on_disk", codes)
                    self.assertEqual(self.disk_lines(run), lines)
                    if lines:
                        self.assertEqual(run.results[-1].details["payload_missing"], "busy")
                        self.assertNotIn("payload_damaged_on_disk", codes)

    def test_a_disk_check_explains_only_its_own_disk(self) -> None:
        # The internal disk is mounted for writing, so the check is on the USB
        # one: missing or damaged files need the reinstall either way.
        both = (disk_lists.INTERNAL, disk_lists.USB)
        checking = self.holds()["a disk check"]["extra"]
        damaged = {"payload_problems": (DISK_PAYLOAD_DAMAGED,)}
        unreadable = {"payload_problems": (DISK_PAYLOAD_UNREADABLE,)}
        here, away = {"/Volumes/dk2": True}, {"/Volumes/dk5": True}
        for name, mounted, device, code, why in (
            ("missing", here, {"missing": True}, "payload_missing_from_disk", None),
            ("damaged", here, {"manager": damaged}, "payload_damaged_on_disk", None),
            # A check on one disk may slow the reads of another.
            ("unreadable", here, {"manager": unreadable}, "payload_missing_from_disk", "busy"),
            ("missing from the disk being checked", away, {"missing": True}, "payload_missing_from_disk", "busy"),
            ("damaged on the disk being checked", away, {"manager": damaged}, "payload_missing_from_disk", "busy"),
            ("the mount table was not read", "not read", {"missing": True}, "payload_missing_from_disk", "busy"),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks(both, mounted=mounted, smbd=self.SMBD_DOWN, extra=checking, **device)
                [line] = [result for result in run.results
                          if result.status == "FAIL" and result.details.get("code") != "disk_check_running"]
                self.assertEqual(line.details["code"], code, line.message)
                if why is not None:
                    self.assertEqual(line.details["payload_missing"], why)
                else:
                    self.assertNotEqual(line.details.get("payload_missing"), "busy")
                    self.assertIn("Install / Update Samba", line.message)

    def test_a_failed_seagate_is_not_also_said_to_be_failing(self) -> None:
        # Its line says that the files need a data recovery service.
        def lines(error, *disks, installed):
            run = self.checkup_of_disks(disks, installed=installed, mounted={"/Volumes/dk5": True}, extra={
                **self.logged_errors(error),
                "timecapsulesmb.checks.doctor_steps.read_disk_inventory_conn":
                    mock.Mock(return_value=disk_lists.read_of(*disks).disks)})
            return [str(line.details["code"]) for line in self.lines_about_disks(run)]
        failed, usb = disk_lists.INTERNAL_FAILED, disk_lists.USB
        self.assertEqual(lines(self.WD_ERRORS[0], failed, installed="dk2"), ["disk_seagate_failed"])
        self.assertEqual(lines(self.WD_ERRORS[0], failed, usb, installed="dk5"), ["disk_seagate_failed"])
        # Another disk's errors are still told.
        self.assertEqual(lines(self.SD_ERROR, failed, usb, installed="dk5"), ["disk_seagate_failed", "disk_errors_logged_usb"])

    def test_checkup_reports_a_failed_seagate_under_every_hold(self) -> None:
        # The list alone shows it, and nothing that holds the disks helps it.
        for hold, held in self.holds().items():
            for disks, installed, status in (((disk_lists.INTERNAL_FAILED,), "dk2", "FAIL"),
                                             ((disk_lists.INTERNAL_FAILED, disk_lists.USB), "dk5", "WARN")):
                with self.subTest(hold, installed=installed):
                    run = self.checkup_of_disks(disks, installed=installed, **held)
                    self.assertEqual(self.disk_lines(run), [(status, "disk_seagate_failed")])

    def test_files_called_missing_before_the_handoff_do_not_hide_it(self) -> None:
        # The manager's last list may be an empty one from before Apple's diskd
        # gave the disks up. A reinstall would restart the device beside it.
        for since, now, code in ((1, 60, "diskd_handoff_pending"), (1, 9000, "diskd_restart_needed")):
            with self.subTest(code), mock.patch("time.sleep"):
                run = self.checkup_of_disks(
                    (disk_lists.USB,), missing=True, mounted={"/Volumes/dk5": True}, smbd=self.SMBD_DOWN,
                    manager={"handoff": DiskdHandoff("stopping", since, "none"), "now_monotonic_ms": now * 1000})
                self.assertIn(code, self.fail_codes(run))
                self.assertNotIn("payload_missing_from_disk", self.fail_codes(run))

    def handed_over(self, *disks, **device):
        """A Checkup during which Apple's diskd gives the disks up."""
        def word(state):
            return ManagerStartupAgeProbeResult(
                600.0, "manager started", now_monotonic_ms=600_000, handoff=DiskdHandoff(state, 1, "none"),
                payload_problems=(self.MISSING,) if device.get("missing") else ())
        answers = itertools.chain([word("starting")], itertools.repeat(word("ready")))
        with mock.patch("time.sleep"):
            return self.checkup_of_disks(*disks, mounted={}, smbd=self.SMBD_DOWN, **device, extra={
                "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(side_effect=answers)})

    def test_a_handoff_that_ends_during_the_wait_lets_the_disks_be_judged(self) -> None:
        run = self.handed_over((), ())
        self.assertEqual(self.disk_lines(run), [("FAIL", "internal_disk_not_detected")])
        # The second list did not come: the first says nothing of any disk, but
        # the manager's own word that the files are missing still stands.
        run = self.handed_over((), None, missing=True)
        self.assertEqual(self.disk_lines(run), [("FAIL", "payload_missing_from_disk")])

    def test_a_disk_that_does_not_mount_while_the_device_works_on_it_gets_no_restart(self) -> None:
        # The manager's title says so after 10 minutes, which a repair or a
        # format takes; the restart its verdict asks for would cut it off, or
        # destroy a volume that is only in memory.
        def said(code):
            def step(_target, _remote, sink):
                sink.add(CheckResult("INFO" if code in busy else "FAIL", "said", details={"code": code}))
                return doctor_steps_module.ProcessSnapshotState()
            return {"timecapsulesmb.checks.doctor._doctor_check_stuck_processes": step}
        busy = ("disk_format_running", "disk_check_running")
        for code, lines in (
            *((code, [("FAIL", "payload_missing_from_disk")]) for code in busy),
            ("disk_volumes_in_memory", []),
            ("disk_not_responding", []),
            ("something_else", [("FAIL", "disk_not_mounting")]),
        ):
            for disks in ((disk_lists.INTERNAL,), (disk_lists.INTERNAL, disk_lists.USB)):
                with self.subTest(code, disks=len(disks)):
                    run = self.checkup_of_disks(disks, mounted={}, manager={"unmounted_since": 1260}, extra=said(code))
                    rest = self.lines_about_disks(run, but=(code,))
                    self.assertEqual([(line.status, line.details["code"]) for line in rest], lines)
                    # It is the whole verdict: Samba's absence is not told again.
                    self.assertEqual([result for result in run.results if result.status == "FAIL"
                                      and result not in rest and result.details.get("code") != code], [])
                    if code in busy:
                        self.assertEqual(rest[0].details["payload_missing"], "busy")
                        self.assertNotRegex(rest[0].message, r"(?i)restart|unplug|repair")

    def test_checkup_says_of_a_failing_disk_only_that_it_is_failing(self) -> None:
        # Disk Repair, a wipe, a restart or an unplug could cost the files on it.
        unwanted = r"(?i)restart|unplug|plug it|wipe|disk repair"
        for name, disks, device in self.OUT_DISKS:
            if not disks:
                continue
            with self.subTest(name, cause="smart"):
                run = self.checkup_of_disks(self.smart_failing(disks), **device)
                [line] = [line for line in self.lines_about_disks(run) if line.details["code"] != "disk_smart_failing"]
                self.assertEqual((line.status, line.details["code"]), ("FAIL", "internal_disk_failing"))
                self.assertNotRegex(line.message, unwanted)
                self.assertRegex(line.message, r"(?i)copy off the files")
        for name, disks, device in self.OUT_DISKS:
            with self.subTest(name, cause="errors"):
                run = self.checkup_of_disks(disks, extra=self.internal_errors(), **device)
                [line] = self.lines_about_disks(run)
                self.assertEqual((line.status, line.details["code"]), ("FAIL", "disk_failing"))
                self.assertNotRegex(line.message, unwanted)

    def test_checkup_says_once_that_a_disk_fails_while_samba_serves_from_usb(self) -> None:
        for name, disks, device in self.OUT_DISKS:
            mounted = {**device.get("mounted", {}), "/Volumes/dk5": True}
            listed = (*self.smart_failing(disks), disk_lists.USB)
            # The last step reads the log and the disks once more.
            again = {"timecapsulesmb.checks.doctor_steps.read_disk_errors_conn": mock.Mock(return_value=self.WD_ERRORS),
                     "timecapsulesmb.checks.doctor_steps.read_disk_inventory_conn":
                         mock.Mock(return_value=disk_lists.read_of(*listed).disks)}
            with self.subTest(name):
                run = self.checkup_of_disks(listed, **{**device, "mounted": mounted},
                                            installed="dk5", extra={**self.internal_errors(), **again})
                self.assertEqual([line.details["code"] for line in self.lines_about_disks(run)],
                                 # A disk that is not listed has no SMART line.
                                 ["disk_smart_failing"] if disks else ["disk_errors_logged_internal"])
                self.assertFalse(run.fatal)

    def test_a_failing_usb_disk_does_not_hide_the_internal_disk_s_errors(self) -> None:
        listed = (disk_lists.INTERNAL, dict(disk_lists.USB, smartStatus="failing"))
        run = self.checkup_of_disks(listed, extra={
            "timecapsulesmb.checks.doctor_steps.read_disk_errors_conn": mock.Mock(return_value=self.WD_ERRORS),
            "timecapsulesmb.checks.doctor_steps.read_disk_inventory_conn":
                mock.Mock(return_value=disk_lists.read_of(*listed).disks)})
        self.assertEqual([line.details["code"] for line in self.lines_about_disks(run)],
                         ["disk_smart_failing", "disk_errors_logged_internal"])

    def test_checkup_warns_of_a_failing_disk_when_install_can_use_the_usb_disk(self) -> None:
        for name, disks, device in self.OUT_DISKS:
            mounted = {**device.get("mounted", {}), "/Volumes/dk5": True}
            with self.subTest(name):
                run = self.checkup_of_disks((*disks, disk_lists.USB), **{**device, "mounted": mounted}, missing=True,
                                            extra=self.internal_errors())
                self.assertEqual([(line.status, line.details["code"]) for line in self.lines_about_disks(run)],
                                 [("WARN", "disk_failing"), ("FAIL", "payload_missing_from_disk")])

    def test_checkup_never_calls_a_failing_disk_one_that_works(self) -> None:
        # The install lives on USB: nobody is told that the next one moves it back.
        both = (disk_lists.INTERNAL, disk_lists.USB)
        self.assertEqual(self.disk_lines(self.checkup_of_disks(both, installed="dk5")), [("INFO", "samba_on_usb_disk")])
        for name, disks, extra in (
            ("smart", self.smart_failing(both), {}),
            ("errors", both, self.internal_errors()),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks(disks, installed="dk5", extra=extra)
                self.assertEqual(self.disk_lines(run), [])
        # The USB disk's errors say nothing about the internal one.
        run = self.checkup_of_disks(both, installed="dk5", extra=self.internal_errors(
            ("sd1c: error reading fsbn 64 of 64-71 (sd1 bn 64; cn 0 tn 1 sn 1)",)))
        self.assertEqual(self.disk_lines(run), [("INFO", "samba_on_usb_disk")])

    def test_checkup_sends_nobody_to_unplug_a_device_whose_age_it_could_not_read(self) -> None:
        USB, read = disk_lists.USB, ManagerStartupAgeProbeResult(5.0, "manager started 5s ago")
        for name, answers, lines in (
            ("one failed read", [TransportError("closed"), read, read], [("INFO", "internal_disk_not_in_use_yet")]),
            ("every read failed", TransportError("closed"), [("INFO", "internal_disk_not_in_use_yet")]),
        ):
            with self.subTest(name):
                probe = mock.Mock(side_effect=answers)
                run = self.checkup_of_disks((USB,), (USB,), installed="dk5", extra={
                    "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": probe})
                self.assertEqual(self.disk_lines(run), lines)
                self.assertGreater(probe.call_count, 1)

    def test_checkup_sends_nobody_to_unplug_a_device_that_did_not_answer_for_its_manager(self) -> None:
        # The probe came back without an answer: it is not a device without a
        # manager, whose uptime would say that the start is over.
        yet = [("INFO", "internal_disk_not_in_use_yet")]
        unread = ManagerStartupAgeProbeResult(None, "manager startup age probe timed out", answered=False)
        for name, disks, device in (("a USB disk serves", (disk_lists.USB,), {"installed": "dk5"}),
                                    ("nothing listed", (), {"mounted": {}}),
                                    ("no volume listed yet", (disk_lists.INTERNAL_BLANK,), {"mounted": {}})):
            with self.subTest(name):
                run = self.checkup_of_disks(disks, disks, **device, extra={
                    "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(return_value=unread)})
                self.assertEqual(self.disk_lines(run), yet)

    def test_a_second_list_that_was_not_read_settles_nothing(self) -> None:
        # Nothing served in spite of the wait, but the wait showed nothing.
        for name, disks in (("nothing listed", ()), ("no volume listed yet", (disk_lists.INTERNAL_BLANK,))):
            with self.subTest(name), mock.patch("time.sleep"):
                run = self.checkup_of_disks(disks, None, mounted={}, age=100.0, smbd=self.SMBD_DOWN)
                self.assertEqual(self.disk_lines(run), [("INFO", "internal_disk_not_in_use_yet")])
                self.read_again.assert_called_once()

    def test_checkup_says_to_connect_the_usb_disk_samba_is_on(self) -> None:
        INTERNAL, BLANK, FAILED = disk_lists.INTERNAL, disk_lists.INTERNAL_BLANK, disk_lists.INTERNAL_FAILED
        reconnect = ("FAIL", "payload_missing_from_disk")
        out = "internal_disk_not_detected"
        for name, disks, device, lines, why in (
            ("no disk is listed", (), {}, [("WARN", out), reconnect], "usb_not_connected"),
            ("a blank internal disk", (BLANK,), {}, [("WARN", "disk_no_hfs_partition"), reconnect], "usb_not_connected"),
            ("a failed Seagate", (FAILED,), {}, [("WARN", "disk_seagate_failed"), reconnect], "usb_not_connected"),
            ("a read-only internal disk", (INTERNAL,), {"mounted": {"/Volumes/dk2": False}},
             [("WARN", "internal_disk_read_only"), reconnect], "usb_not_connected"),
            # Install could put Samba on a disk that is there.
            ("the internal disk works", (INTERNAL,), {"mounted": {"/Volumes/dk2": True}}, [reconnect], "not_connected"),
            ("another USB disk", (disk_lists.USB2,), {"mounted": {"/Volumes/dk6": True}}, [("WARN", out), reconnect],
             "not_connected"),
            # It may be that disk, erased or not read, which has its own line.
            ("a USB disk without a volume", (disk_lists.USB_BLANK,), {}, [("FAIL", out), ("FAIL", "disk_no_hfs_partition")],
             None),
            # That line comes only when no disk has a volume.
            ("a USB disk without a volume, the internal disk works", (INTERNAL, disk_lists.USB_BLANK),
             {"mounted": {"/Volumes/dk2": True}}, [reconnect], "not_connected"),
            ("a USB disk without a volume, a read-only internal disk", (INTERNAL, disk_lists.USB_BLANK),
             {"mounted": {"/Volumes/dk2": False}}, [("WARN", "internal_disk_read_only"), reconnect], "not_connected"),
            ("the internal disk has not mounted for 10 minutes", (INTERNAL,), {"manager": {"unmounted_since": 1260}},
             [("WARN", "internal_disk_not_in_use"), reconnect], "usb_not_connected"),
            # Disconnecting it logs errors too.
            ("its errors were logged", (INTERNAL,),
             {"manager": {"unmounted_since": 1260}, "extra": self.logged_errors(self.SD_ERROR)},
             [("WARN", "internal_disk_not_in_use"), reconnect], "usb_not_connected"),
            ("another USB disk did not mount", (disk_lists.USB2,), {}, [("WARN", out), reconnect], "usb_not_connected"),
        ):
            # The manager calls the files missing only beside a volume it can use.
            for missing in (False, True) if why == "not_connected" else (False,):
                with self.subTest(name, missing=missing), mock.patch("time.sleep"):
                    run = self.checkup_of_disks(
                        disks, missing=missing, smbd=self.SMBD_DOWN, **{"installed": "dk5", "mounted": {}, **device})
                    self.assertEqual(sorted(self.disk_lines(run)), sorted(lines))
                    self.assertEqual(self.disk_fields.get("payload_missing_reason"), why)
                    if why is None:
                        continue
                    line = run.results[-1]
                    self.assertEqual(line.details["payload_missing"], why)
                    self.assertRegex(line.message, "onnect it again")
                    self.assertEqual("Install / Update Samba" in line.message, why == "not_connected")

    def test_a_usb_disk_that_came_back_under_another_id_is_still_the_one_samba_is_on(self) -> None:
        # The config names dk5's volume; the files are on dk6's, listed instead.
        mounted = {"/Volumes/dk2": True, "/Volumes/dk6": True}
        moved = {"installed": "dk5", "copies": ("dk2", "dk6"), "mounted": mounted}
        for name, disks, device, lines in (
            ("beside the internal disk", (disk_lists.INTERNAL, disk_lists.USB2), {}, [("INFO", "samba_on_usb_disk")]),
            ("beside none", (disk_lists.USB2,), {}, [("WARN", "internal_disk_not_detected")]),
            # The manager reads the files, and found another release's.
            ("not the files deployed", (disk_lists.INTERNAL, disk_lists.USB2), {"missing": True, "smbd": self.SMBD_DOWN},
             [("FAIL", "payload_missing_from_disk")]),
            ("read-only", (disk_lists.INTERNAL, disk_lists.USB2),
             {"mounted": {**mounted, "/Volumes/dk6": False}, "smbd": self.SMBD_DOWN},
             [("INFO", "samba_on_usb_disk"), ("FAIL", "usb_disk_read_only")]),
        ):
            with self.subTest(name), mock.patch("time.sleep"):
                run = self.checkup_of_disks(disks, **{**moved, **device})
                self.assertEqual(self.disk_lines(run), lines)

    def test_a_failing_internal_disk_is_a_warning_beside_the_usb_disk_to_connect(self) -> None:
        run = self.checkup_of_disks(self.smart_failing((disk_lists.INTERNAL,)), installed="dk5",
                                    mounted={"/Volumes/dk2": False}, smbd=self.SMBD_DOWN)
        lines = [(line.status, line.details["code"]) for line in self.lines_about_disks(run, but=("disk_smart_failing",))]
        self.assertEqual(lines, [("WARN", "internal_disk_failing"), ("FAIL", "payload_missing_from_disk")])

    # The USB volume in the mount table, and the failure when Samba is on it.
    USB_VOLUMES = (
        ("writable", {"/Volumes/dk5": True}, []),
        ("read-only", {"/Volumes/dk5": False}, ["usb_disk_read_only"]),
        ("not mounted", {}, ["disk_not_mounting"]),
    )

    def test_a_usb_disk_samba_cannot_run_from_is_the_failure_whatever_the_internal_disk_is(self) -> None:
        # The internal disk is not why Samba is off, so its own line, which
        # may say to unplug the device or to wipe the disk, only warns.
        works = ("works", (disk_lists.INTERNAL,), {"mounted": {"/Volumes/dk2": True}})
        failed = ("a failed Seagate", (disk_lists.INTERNAL_FAILED,), {})
        for volume, mounted, failures in self.USB_VOLUMES:
            for name, disks, device in (works, failed, *self.OUT_DISKS):
                device = {**device, "mounted": {**device.get("mounted", {}), **mounted}}
                for cause in ("healthy", "smart", "errors"):
                    if cause == "smart" and not disks:
                        continue
                    with self.subTest(internal=name, usb=volume, cause=cause), mock.patch("time.sleep"):
                        listed = self.smart_failing(disks) if cause == "smart" else disks
                        run = self.checkup_of_disks(
                            (*listed, disk_lists.USB), installed="dk5", **device,
                            smbd=self.SMBD_DOWN if failures else None,
                            extra=self.internal_errors() if cause == "errors" else {})
                        self.assertEqual(self.fail_codes(run), failures)

    def test_an_extreme_names_what_is_wrong_with_its_usb_disk(self) -> None:
        for volume, mounted, failures in self.USB_VOLUMES:
            with self.subTest(volume), mock.patch("time.sleep"):
                run = self.checkup_of_disks((disk_lists.USB,), installed="dk5", mounted=mounted, model="AirPort7,120",
                                            smbd=self.SMBD_DOWN if failures else None)
                self.assertEqual([(line.status, line.details["code"]) for line in self.lines_about_disks(run)],
                                 [("FAIL", code) for code in failures])
                self.assertEqual(self.fail_codes(run), failures)

    def test_a_usb_disk_samba_cannot_run_from_sends_what_the_device_says_of_its_disks(self) -> None:
        # Before the startup wait, and when only the wait showed that the disk
        # stays as it is.
        evidence = mock.Mock()
        extra = {"timecapsulesmb.checks.doctor._doctor_add_disk_evidence_on_failure": evidence}
        both = (disk_lists.INTERNAL, disk_lists.USB)
        for volume, mounted, failures in self.USB_VOLUMES:
            for age in (600.0, 5.0) if failures else ():
                with self.subTest(volume, age=age), mock.patch("time.sleep"):
                    evidence.reset_mock()
                    run = self.checkup_of_disks(both, both, installed="dk5", mounted={"/Volumes/dk2": True, **mounted}, age=age,
                                                smbd=self.SMBD_DOWN, extra=extra)
                    self.assertEqual(self.fail_codes(run), failures)
                    self.assertEqual([call.kwargs for call in evidence.call_args_list], [{"always": True}])

    def test_a_usb_disk_that_logged_errors_is_failing_rather_than_read_only_or_unmounted(self) -> None:
        # A restart or a Disk Repair could cost the files on it.
        for volume, mounted, failures in self.USB_VOLUMES:
            if not failures:
                continue
            for name, line, expected in (("its own errors", self.SD_ERROR, ["disk_failing"]),
                                         ("the internal disk's", self.WD_ERRORS[0], failures)):
                with self.subTest(volume, errors=name), mock.patch("time.sleep"):
                    run = self.checkup_of_disks(
                        (disk_lists.INTERNAL, disk_lists.USB), installed="dk5", mounted={"/Volumes/dk2": True, **mounted},
                        smbd=self.SMBD_DOWN, extra=self.logged_errors(line))
                    self.assertEqual(self.fail_codes(run), expected)

    def test_nothing_is_said_of_samba_s_usb_disk_before_it_can_be_known(self) -> None:
        both = (disk_lists.INTERNAL, disk_lists.USB)
        told = {"usb_disk_read_only", "disk_not_mounting"}
        for volume, mounted, _failures in self.USB_VOLUMES:
            for name, device in (
                *self.holds().items(),
                ("the device is starting", {"age": 5.0, "extra": self.EARLY_STOPS["another version"]}),
                ("the mount table was not read", {"mounted": "not read"}),
            ):
                with self.subTest(name, usb=volume), mock.patch("time.sleep"):
                    run = self.checkup_of_disks(both, both, installed="dk5", smbd=self.SMBD_DOWN, **{"mounted": mounted, **device})
                    self.assertFalse(told & set(self.fail_codes(run)))
        # A disk that mounts, or becomes writable, during the startup wait.
        for volume, mounted, _failures in self.USB_VOLUMES:
            with self.subTest("it works after the wait", usb=volume), mock.patch("time.sleep"):
                looks = mock.Mock(side_effect=[
                    PayloadCopies(disk_lists.UUIDS["dk5"], None, writable, on_usb=True) for writable in (mounted, {"/Volumes/dk5": True})])
                run = self.checkup_of_disks((disk_lists.USB,), (disk_lists.USB,), installed="dk5", age=5.0, model="AirPort7,120", extra={
                    "timecapsulesmb.checks.internal_disk.read_payload_copies_conn": looks})
                self.assertEqual((looks.call_count, self.fail_codes(run)), (2, []))
        # Without a manager nothing mounts a volume, but one mounted read-only
        # stays so: Activate would not help.
        for mounted, code in (({}, "runtime_not_started"), ({"/Volumes/dk5": False}, "usb_disk_read_only")):
            run = self.checkup_of_disks(both, installed="dk5", age=None, mounted=mounted, extra=self.EARLY_STOPS["not activated"])
            self.assertEqual(self.fail_codes(run), [code])

    def test_an_internal_disk_that_is_out_only_warns_beside_a_line_that_says_what_to_do(self) -> None:
        # Samba is on it. The files can go to a USB disk that works, whether or
        # not the manager calls them missing yet; beside one that does not, or
        # none, its own line is the only one, and must be the failure.
        elsewhere = ("FAIL", "payload_missing_from_disk")
        failed = ("a failed Seagate", (disk_lists.INTERNAL_FAILED,), {})
        for volume, mounted, failures in self.USB_VOLUMES:
            for name, disks, device in (failed, *self.OUT_DISKS):
                device = {**device, "mounted": {**device.get("mounted", {}), **mounted}}
                for errors in (False, True):
                    # The one missing=True case the manager reports itself.
                    for missing in (False, True) if not failures else (False,):
                        with self.subTest(internal=name, usb=volume, errors=errors, missing=missing), mock.patch("time.sleep"):
                            run = self.checkup_of_disks(
                                (*disks, disk_lists.USB), missing=missing, smbd=self.SMBD_DOWN, **device,
                                extra=self.internal_errors() if errors else {})
                            [own, *rest] = [(line.status, line.details["code"]) for line in self.lines_about_disks(run)]
                            to_replace = errors or name == "a failed Seagate"
                            self.assertEqual(own[0], "WARN" if to_replace and not failures else "FAIL")
                            self.assertEqual(rest, [] if failures else [elsewhere])

    def test_a_second_look_that_fails_leaves_the_first_to_be_reported(self) -> None:
        # The connection drops during the look after the startup wait, which
        # ends the Checkup. What it had read by then, a device up for long that
        # lists no disk, was never settled.
        module = "timecapsulesmb.checks.internal_disk."
        copies = PayloadCopies(disk_lists.UUIDS["dk5"], None, {"/Volumes/dk5": True}, on_usb=True)
        for step in ("settle_internal_disk_conn", "read_disk_errors_conn"):
            with self.subTest(step), \
                    mock.patch(module + "read_payload_copies_conn", return_value=copies), \
                    mock.patch("timecapsulesmb.device.disk_state.probe_remote_airport_identity_conn",
                               return_value=mock.Mock(model="AirPortTimeCapsule8,119", syap=None)), \
                    mock.patch(module + "read_disk_errors_conn", return_value=()):
                sink = DoctorSink(None, {})
                check = InternalDiskCheck(mock.Mock(), sink)
                check.look(disk_lists.read_of(disk_lists.USB).disks, ManagerStartupAgeProbeResult(5.0, "manager started"))
                with mock.patch(module + step, side_effect=SshConnectionLostError("closed")), \
                        self.assertRaises(SshConnectionLostError):
                    check.look((), ManagerStartupAgeProbeResult(600.0, "manager started"), window_over=True)
                check.report()
                self.assertEqual([(line.status, line.details["code"]) for line in sink.results],
                                 [("INFO", "internal_disk_not_in_use_yet")])

    def test_an_extreme_whose_usb_disk_is_gone_gets_one_line(self) -> None:
        for name, disks, mounted, why in (("no disk", (), {}, "usb_not_connected"),
                                          ("another disk", (disk_lists.USB2,), {"/Volumes/dk6": True}, "not_connected")):
            with self.subTest(name), mock.patch("time.sleep"):
                run = self.checkup_of_disks(disks, installed="dk5", mounted=mounted, model="AirPort7,120", smbd=self.SMBD_DOWN)
                self.assertEqual(self.fail_codes(run), ["payload_missing_from_disk"])
                self.assertEqual(run.results[-1].details["payload_missing"], why)

    def test_a_device_that_is_not_activated_can_install_on_its_own_disk(self) -> None:
        # Its USB disk is gone, and nothing has mounted the internal one yet.
        for name, disks, why in (("not mounted", (disk_lists.INTERNAL,), "not_connected"),
                                 ("no volume", (disk_lists.INTERNAL_BLANK,), "usb_not_connected")):
            with self.subTest(name):
                run = self.checkup_of_disks(disks, installed="dk5", age=None, mounted={}, extra=self.EARLY_STOPS["not activated"])
                self.assertEqual(run.results[-1].details.get("payload_missing"), why)

    def test_checkup_calls_no_usb_disk_unplugged_that_may_only_be_late(self) -> None:
        # Nor one the install never used, or one it cannot tell.
        for name, disks, device in (
            ("the device is starting", (), {"installed": "dk5", "age": 5.0, "mounted": {}}),
            ("the disks did not list", (None,), {"installed": "dk5"}),
            ("installed on the internal disk", (disk_lists.USB,), {"installed": "dk2"}),
            ("the install names no volume", (disk_lists.USB,), {"installed": "", "copies": ()}),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks(*((None,) if disks == (None,) else (disks, disks)), **device,
                                            extra=self.EARLY_STOPS["another version"])
                self.assertNotIn("payload_missing_from_disk", self.fail_codes(run))

    def test_checkup_names_the_usb_disk_to_replace(self) -> None:
        both, logged = (disk_lists.INTERNAL, disk_lists.USB), self.logged_errors
        unreadable = {"manager": {"payload_problems": (DISK_PAYLOAD_UNREADABLE,)}}
        for name, device, code in (
            ("its errors", {"extra": logged(self.SD_ERROR), "smbd": self.SMBD_DOWN}, "disk_failing"),
            ("the files on it", unreadable, "payload_unreadable_on_disk"),
            ("the rsync file on it", {"manager": {"payload_problems": (RSYNC_UNREADABLE,)}}, "rsync_unreadable_on_disk"),
        ):
            for installed, usb in (("dk5", True), ("dk2", False), ("", False)):
                if not usb and "extra" in device:
                    device = {**device, "extra": logged(self.WD_ERRORS[0])}
                with self.subTest(name, installed=installed), mock.patch("time.sleep"):
                    run = self.checkup_of_disks(both, installed=installed, copies=("dk5",), **device)
                    [line] = [result for result in run.results if result.details.get("code") == code]
                    self.assertEqual(line.status, "FAIL")
                    self.assertEqual(line.details.get("samba_disk"), "usb" if usb else None)
                    self.assertEqual("USB disk Samba is installed on" in line.message, usb)
                    self.assertEqual("connect the USB disk to a Mac and copy off" in line.message.replace("Connect", "connect"), usb)
                    self.assertIn("replace the disk", line.message)
        # It may drop off the list while Apple's diskd still has the disks.
        with mock.patch("time.sleep"):
            run = self.checkup_of_disks((disk_lists.INTERNAL,), installed="dk5", smbd=self.SMBD_DOWN, extra=logged(self.SD_ERROR),
                                        **self.holds()["Apple's diskd still has the disks"])
        [line] = [result for result in run.results if result.details.get("code") == "disk_failing"]
        self.assertEqual(line.details.get("samba_disk"), "usb")

    def test_a_disk_whose_own_check_says_it_is_failing_and_does_not_mount_is_only_failing(self) -> None:
        unmounted = {"manager": {"unmounted_since": 900.0}, "smbd": self.SMBD_DOWN}
        both = (disk_lists.INTERNAL, disk_lists.USB)
        for name, disks, device, codes in (
            ("Samba's internal disk", (disk_lists.INTERNAL,), {}, ["internal_disk_failing"]),
            # Samba can move there: the failing disk is why, and a warning.
            ("beside a USB disk", both, {"mounted": {"/Volumes/dk5": True}}, ["payload_missing_from_disk"]),
            # The disk that does not mount is the USB one.
            ("Samba is on USB", both, {"installed": "dk5", "mounted": {"/Volumes/dk2": True}}, ["disk_not_mounting"]),
            ("Samba is on USB, neither mounts", both, {"installed": "dk5"}, ["disk_not_mounting"]),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks(self.smart_failing(disks), **{"mounted": {}, **device}, **unmounted)
                self.assertEqual(self.fail_codes(run), codes)
                if codes != ["disk_not_mounting"]:
                    [line] = [result for result in run.results if result.details.get("code") == "internal_disk_failing"]
                    self.assertNotRegex(line.message, r"(?i)restart|unplug|disk repair")
                    self.assertIn("remote_kernel_disk_messages", self.disk_fields)
        # A healthy one still gets the restart.
        run = self.checkup_of_disks((disk_lists.INTERNAL,), mounted={}, **unmounted)
        self.assertEqual(self.fail_codes(run), ["disk_not_mounting"])

    def test_a_device_that_is_not_activated_is_told_to_reinstall_when_no_start_would_help(self) -> None:
        # Nothing mounts the volumes there, so one that is not mounted may
        # still be the one to install on.
        USB, stopped = disk_lists.USB, self.EARLY_STOPS["not activated"]
        for name, disks, device, codes in (
            # It may still come back, so its own line is a failure too.
            ("the internal disk is gone", (USB,), {}, ["internal_disk_not_detected", "payload_missing_from_disk"]),
            ("the internal disk failed", (disk_lists.INTERNAL_FAILED, USB), {}, ["payload_missing_from_disk"]),
            ("nowhere else to install", (), {}, ["internal_disk_not_detected", "runtime_not_started"]),
            ("the USB disk is read-only", (USB,), {"mounted": {"/Volumes/dk5": False}},
             ["internal_disk_not_detected", "runtime_not_started"]),
            ("Samba is on the USB disk", (USB,), {"installed": "dk5"}, ["runtime_not_started"]),
            # A copy on any disk may be the one it runs.
            ("no volume named", (USB,), {"installed": ""}, ["runtime_not_started"]),
            ("the internal disk works", (disk_lists.INTERNAL, USB), {}, ["runtime_not_started"]),
            ("just started", (USB,), {"manager": {"now_monotonic_ms": 60_000}}, ["runtime_not_started"]),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks(disks, **{"age": None, "mounted": {}, **device}, extra=stopped)
                self.assertEqual(self.fail_codes(run), codes)
                if "runtime_not_started" not in codes:
                    self.assertEqual(run.results[-1].details["payload_missing"], "usb_disk")

    def test_no_move_is_promised_to_an_internal_disk_without_room(self) -> None:
        for free, told in ((0, False), (31, False), (32, True), (None, True)):
            internal = copy.deepcopy(disk_lists.INTERNAL)
            internal["partitions"][0].update({"size": 1000, "sizeUsed": 1000 - (free or 0)} if free is not None else {})
            if free is not None:
                internal["partitions"][0]["sizeFree"] = free
            with self.subTest(free=free):
                run = self.checkup_of_disks((internal, disk_lists.USB), installed="dk5")
                self.assertEqual(self.disk_lines(run), [("INFO", "samba_on_usb_disk")] if told else [])

    def test_checkup_says_when_an_extreme_has_no_disk(self) -> None:
        for missing in (False, True):
            with self.subTest(missing=missing):
                run = self.checkup_of_disks((), missing=missing, model="AirPort7,120")
                self.assertEqual([result.details["code"] for result in run.results if result.status == "FAIL"],
                                 ["no_disk_detected"])

        # A device that may still be starting may still find its disk.
        run = self.checkup_of_disks((), (), model="AirPort7,120", extra={
            "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(side_effect=TransportError("closed"))})
        self.assertNotIn("no_disk_detected", [result.details.get("code") for result in run.results])

    def test_checkup_gives_the_disks_errors_once_on_a_device_that_is_starting(self) -> None:
        # The internal disk's line waits for the startup; the manager's verdict
        # does not, and the errors behind both are the same.
        errors = mock.Mock(return_value=self.WD_ERRORS)
        for name, disks, device in self.OUT_DISKS:
            with self.subTest(name):
                run = self.checkup_of_disks(
                    disks, age=5.0, manager={"payload_problems": (DISK_PAYLOAD_UNREADABLE,)}, **device, extra={
                        "timecapsulesmb.checks.internal_disk.read_disk_errors_conn": errors,
                        "timecapsulesmb.checks.doctor_steps.read_disk_errors_conn": errors})
                self.assertEqual([(line.status, line.details["code"]) for line in self.lines_about_disks(run)],
                                 [("FAIL", "disk_failing")])

    def test_checkup_says_when_a_reinstall_on_the_usb_disk_would_help(self) -> None:
        # Missing Samba files are on the internal disk, or have to go elsewhere
        # because of it. Its line comes first: a disk that may come back is the
        # failure, and one to replace leaves that to the files, so the app
        # offers Install.
        USB, BLANK, read_only = disk_lists.USB, disk_lists.INTERNAL_BLANK, {"/Volumes/dk2": False, "/Volumes/dk5": True}
        for name, disks, device, status, code in (
            ("not listed", (USB,), {}, "FAIL", "internal_disk_not_detected"),
            ("blank", (BLANK, USB), {}, "FAIL", "disk_no_hfs_partition"),
            ("Apple's layout, no volume listed", (BLANK, USB), {"gpt": "apple_hfs"}, "FAIL", "internal_disk_not_in_use"),
            ("its volume not mounted", (disk_lists.INTERNAL, USB), {"mounted": {"/Volumes/dk5": True}},
             "FAIL", "internal_disk_not_in_use"),
            ("read-only", (disk_lists.INTERNAL, USB), {"mounted": read_only}, "FAIL", "internal_disk_read_only"),
            ("the wrong size", (disk_lists.INTERNAL_WRONG_SIZE, USB), {}, "FAIL", "disk_size_misreported"),
            ("a failed Seagate", (disk_lists.INTERNAL_FAILED, USB), {}, "WARN", "disk_seagate_failed"),
        ):
            for installed in ("dk2", ""):
                with self.subTest(name, installed=installed):
                    run = self.checkup_of_disks(disks, missing=True, installed=installed, **device)
                    self.assertEqual(self.disk_lines(run), [(status, code), ("FAIL", "payload_missing_from_disk")])
                    self.assertTrue(run.fatal)
                    missing = run.results[-1]
                    self.assertEqual((missing.details["payload_missing"], missing.details["disks"]), ("usb_disk", ["Backups"]))
                    self.assertIn("puts the files on the USB disk “Backups”", missing.message)
                    self.assertEqual(self.disk_fields["payload_missing_reason"], "usb_disk")

    def test_checkup_gives_an_internal_disk_that_is_out_as_the_whole_verdict_with_nowhere_to_reinstall(self) -> None:
        USB, FAILED = disk_lists.USB, disk_lists.INTERNAL_FAILED
        for name, disks, mounted, code in (
            ("no other disk", (), {}, "internal_disk_not_detected"),
            ("the USB disk is read-only", (USB,), {"/Volumes/dk5": False}, "internal_disk_not_detected"),
            ("the USB disk did not mount", (USB,), {}, "internal_disk_not_detected"),
            ("the USB disk has no volume", (disk_lists.USB_BLANK,), {}, "internal_disk_not_detected"),
            ("a failed Seagate alone", (FAILED,), {}, "disk_seagate_failed"),
            ("a failed Seagate, a read-only USB disk", (FAILED, USB), {"/Volumes/dk5": False}, "disk_seagate_failed"),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks(disks, missing=True, mounted=mounted)
                self.assertEqual([line for line in self.disk_lines(run) if line[1] == code], [("FAIL", code)])
                self.assertNotIn("payload_missing_from_disk", self.fail_codes(run))
                self.assertNotIn("payload_missing_reason", self.disk_fields)

    # What stops a Checkup before its second look at the disks.
    EARLY_STOPS = {
        "a migration is running": {"timecapsulesmb.checks.doctor._doctor_check_running_migration":
                                   mock.Mock(return_value=doctor_steps_module.StepDecision(stop=True))},
        "no settings on Flash": {"timecapsulesmb.checks.doctor_steps.flash_runtime_config_present_conn":
                                 mock.Mock(return_value=False)},
        "another version": {"timecapsulesmb.checks.doctor_steps.read_deployed_version_conn":
                            mock.Mock(return_value=DeployedVersionProbeResult("v3.0.0", 30000, "ok"))},
        "not activated": {"timecapsulesmb.checks.doctor_steps.runtime_ram_root_present_conn":
                          mock.Mock(return_value=False)},
    }

    def test_checkup_that_stops_early_still_reports_the_internal_disk_once(self) -> None:
        # A device that has only just started may still find the disk, so
        # nobody is sent to unplug it.
        USB, yet = disk_lists.USB, ("INFO", "internal_disk_not_in_use_yet")
        for stop, extra in self.EARLY_STOPS.items():
            for name, disks, device, line in (
                ("starting", (USB,), {"age": 5.0}, yet),
                ("starting, nothing listed yet", (), {"age": 5.0}, yet),
                ("the last second of the start", (USB,), {"age": 179.9}, yet),
                ("the start is over", (USB,), {"age": 180.0}, ("WARN", "internal_disk_not_detected")),
                ("up for a while", (USB,), {"age": 600.0}, ("WARN", "internal_disk_not_detected")),
                ("up for a while, nothing listed", (), {"age": 600.0, "installed": "dk2"},
                 ("FAIL", "internal_disk_not_detected")),
                ("a failed Seagate, starting", (disk_lists.INTERNAL_FAILED, USB), {"age": 5.0},
                 ("WARN", "disk_seagate_failed")),
                # The manager says so only after it looked twice.
                ("starting, and no disk holds the files", (USB,), {"age": 40.0, "missing": True},
                 ("FAIL", "internal_disk_not_detected")),
            ):
                if stop == "not activated" and "missing" in device:
                    continue  # no manager runs there to say so
                with self.subTest(stop=stop, device=name):
                    run = self.checkup_of_disks(disks, extra=extra, **{"installed": "dk5", **device})
                    self.assertEqual(self.disk_lines(run), [line])
                    self.read_again.assert_not_called()

    def test_checkup_that_stops_early_still_warns_of_the_internal_disks_errors(self) -> None:
        # Samba runs from USB, so they are not why it is off, and the step that
        # warns of a disk's errors is never reached.
        for stop, extra in self.EARLY_STOPS.items():
            for name, disks, smart in (("not listed", (disk_lists.USB,), False),
                                       ("listed", (disk_lists.INTERNAL, disk_lists.USB), False),
                                       ("its SMART line says so", (disk_lists.INTERNAL, disk_lists.USB), True)):
                with self.subTest(stop=stop, disk=name):
                    run = self.checkup_of_disks(self.smart_failing(disks) if smart else disks, installed="dk5",
                                                extra={**extra, **self.internal_errors()})
                    [line] = self.lines_about_disks(run)
                    self.assertEqual((line.status, line.details["code"]),
                                     ("WARN", "disk_smart_failing" if smart else "disk_errors_logged_internal"))
                    if not smart:
                        self.assertIn(f"The internal disk reported errors it could not recover from this boot "
                                      f"({self.WD_ERRORS[0]})", line.message)

    def test_errors_of_a_disk_samba_does_not_run_from_do_not_say_why_it_is_off(self) -> None:
        damaged = next(problem for problem in DISK_PAYLOAD_PROBLEMS if problem.token == "payload=damaged")
        sd1 = "sd1a: error reading fsbn 64 of 64-79 (sd1 bn 64; cn 0 tn 2 sn 0)"
        for off, device, runs_on in (
            ("its files are damaged", {"manager": {"payload_problems": (damaged,)}}, False),
            ("smbd does not run", {"smbd": self.SMBD_DOWN}, True),
        ):
            for name, line, installed, blamed in (
                ("the internal disk's, Samba on USB", self.WD_ERRORS[0], "dk5", False),
                ("the USB disk's, Samba on it", sd1, "dk5", True),
                ("the USB disk's, Samba on the internal one", sd1, "dk2", False),
                # Nobody knows which disk it runs from: any may be why.
                ("the USB disk's, the install names no volume", sd1, "", True),
            ):
                read = mock.Mock(return_value=(line,))
                with self.subTest(off=off, errors=name), mock.patch("time.sleep"):
                    run = self.checkup_of_disks((disk_lists.INTERNAL, disk_lists.USB), installed=installed, **device, extra={
                        "timecapsulesmb.checks.internal_disk.read_disk_errors_conn": read,
                        "timecapsulesmb.checks.doctor_steps.read_disk_errors_conn": read})
                    self.assertEqual("disk_failing" in self.fail_codes(run), blamed)
                    # The disk's failure replaces the manager's verdict.
                    self.assertEqual("payload_damaged_on_disk" in self.fail_codes(run), not runs_on and not blamed)
                    logged = [code for code in self.warn_codes(run) if str(code).startswith("disk_errors_logged")]
                    # A USB disk's are read last, after a verdict ended the run.
                    self.assertEqual(len(logged), int(not blamed and (runs_on or line != sd1)))

    def test_checkup_reads_no_disk_when_the_process_list_is_not_whole(self) -> None:
        # A disk check that it did not show would make the internal volume look
        # like one that does not mount, and "unplug the device" would cut it off.
        repairing = disk_lists.ps_listing(self.HEALTHY_SMBD_ROW, self.RUNNING_REPAIR_ROW)
        cut = "\n".join(repairing.splitlines()[:3])
        both = {"installed": "dk5", "mounted": {"/Volumes/dk5": True}}
        for name, answers, codes, reads in (
            ("whole", (repairing,), ["disk_check_running"], 1),
            ("cut short once", (cut, repairing), ["disk_check_running"], 2),
            ("cut short twice", (cut, cut), ["process_list_unreadable"], 2),
            ("nothing twice", ("", ""), ["process_list_unreadable"], 2),
            ("timed out", (SshCommandTimeout("timed out"),), ["process_listing_timed_out"], 1),
            ("not read", (SshError("failed"),), ["process_list_unreadable"], 1),
        ):
            with self.subTest(name):
                listing = mock.Mock(side_effect=answers)
                run = self.checkup_of_disks((disk_lists.INTERNAL, disk_lists.USB_BLANK), **both, extra={
                    "timecapsulesmb.checks.doctor_steps.read_process_snapshot_conn": listing,
                    "timecapsulesmb.checks.doctor_steps.read_uninterruptible_processes_conn": mock.Mock(return_value=("", ""))})
                about = ("disk_check_running", "process_list", "disk_no_hfs", "internal_disk")
                self.assertEqual([r.details["code"] for r in run.results if str(r.details.get("code", "")).startswith(about)], codes)
                self.assertEqual(listing.call_count, reads)
                self.table_read.assert_not_called()

    def test_checkup_waits_for_a_disks_work_before_any_restart_or_unplug(self) -> None:
        # Beside a running disk check or format, both would cut it off.
        formatting = "  501   379   379 D      2 biowait       0:03.00 newfs_hfs"
        after = "Once the device has finished its work on the disk, "
        for name, row in (("a disk check", self.RUNNING_REPAIR_ROW), ("a format", formatting)):
            with self.subTest(name, beside="an ACPd that does not answer"), \
                    mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False):
                run = self.run_doctor_with_process_snapshot(self.finished_listing(self.HEALTHY_SMBD_ROW, row))
                [failure] = self.apple_acpd_failures(run)
                self.assertEqual(failure.details["acpd_problem"], "syut_silent")
                self.assertNotRegex(failure.message, r"(?i)unplug|broken")
                self.assertIn("run Checkup again once that finishes", failure.message)
            with self.subTest(name, beside="an ACPd that quit"), \
                    mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.QUIT_LISTING):
                run = self.run_doctor_with_process_snapshot(self.finished_listing(self.HEALTHY_SMBD_ROW, row))
                [failure] = self.apple_acpd_failures(run)
                self.assertIn(f"{after}unplug the device", failure.message)
            with self.subTest(name, beside="an ACPd with several problems"), \
                    mock.patch("timecapsulesmb.device.acpd.acpd_problems", return_value=[
                        AcpdProblem("syut_silent", "the AirPort service is stuck"),
                        AcpdProblem("diskd_stuck", "Apple's disk service is stuck", error_code=ErrorCode.DISKD_STUCK),
                        AcpdProblem("release_held", "", sentence="It waits for its own helper.",
                                    error_code=ErrorCode.ACPD_RELEASE_HELD)]):
                # Said once, but for a held release, whose cause was seen.
                run = self.run_doctor_with_process_snapshot(self.finished_listing(self.HEALTHY_SMBD_ROW, row))
                self.assertEqual(len([line for line in run.results if "run Checkup again once that finishes" in line.message]), 1)
                self.assertIn("acpd_release_held", self.fail_codes(run))
                self.assertNotIn("diskd_stuck", self.fail_codes(run))
            with self.subTest(name, beside="a wait for kernel memory that the second listing shows"), \
                    mock.patch("timecapsulesmb.device.acpd.acpd_problems", return_value=[
                        AcpdProblem("syut_silent", "the AirPort service is stuck")]), \
                    mock.patch("timecapsulesmb.device.acpd.read_processes",
                               return_value=self.finished_listing(self.MEMORY_DISKD_ROW, row)):
                run = self.run_doctor_with_process_snapshot(self.finished_listing(self.HEALTHY_SMBD_ROW, row))
                [line] = [result for result in run.results if result.details.get("code") == "kernel_memory_low"]
                self.assertIs(line.details["disk_work"], True)
            with self.subTest(name, beside="too little kernel memory"):
                run = self.run_doctor_with_process_snapshot(self.finished_listing(self.MEMORY_DISKD_ROW, row))
                [line] = [result for result in run.results if result.details.get("code") == "kernel_memory_low"]
                self.assertIn(f"{after}try restarting the device", line.message)
                self.assertIs(line.details["disk_work"], True)
            with self.subTest(name, beside="a held file lock"):
                run = self.run_doctor_with_process_snapshot(self.finished_listing(self.LOCKF_SMBD_ROW, row))
                [line] = [result for result in run.results if "file lock" in result.message and result.status == "FAIL"]
                self.assertIn(f"{after}restart the device", line.message)

    def test_checkup_reads_the_age_of_a_device_without_a_manager_from_its_uptime(self) -> None:
        # A NetBSD 4 device not activated since it started: nothing mounts its
        # volumes, so one that is not mounted does not say that Samba cannot
        # run from it, and Activate may start it.
        INTERNAL, USB = disk_lists.INTERNAL, disk_lists.USB
        missing, yet = "internal_disk_not_detected", "internal_disk_not_in_use_yet"
        # Its USB disk is gone, so no start would help.
        gone = [("WARN", missing), ("FAIL", "payload_missing_from_disk")]
        for name, disks, up, mounted, lines in (
            ("up for hours, its USB volume not mounted", (USB,), 7200, {}, [("WARN", missing)]),
            ("up for hours, its USB volume mounted", (USB,), 7200, {"/Volumes/dk5": True}, [("WARN", missing)]),
            ("up for hours, its USB volume read-only", (USB,), 7200, {"/Volumes/dk5": False},
             [("WARN", missing), ("FAIL", "usb_disk_read_only")]),
            ("up for hours, no disk", (), 7200, {}, gone),
            ("just started, no disk", (), 60, {}, [("INFO", yet)]),
            ("just started, a USB disk", (USB,), 60, {}, [("INFO", yet)]),
            ("the start is over", (), 180, {}, gone),
            # Nothing of ours is on Flash to read the clock.
            ("the uptime is not known", (), None, {}, gone),
            ("read-only, no other disk", (INTERNAL,), 7200, {"/Volumes/dk2": False},
             [("WARN", "internal_disk_read_only"), ("FAIL", "payload_missing_from_disk")]),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks(
                    disks, installed="dk5", age=None, mounted=mounted, manager={"now_monotonic_ms": None if up is None else up * 1000},
                    extra=self.EARLY_STOPS["not activated"])
                self.assertEqual(self.disk_lines(run), lines)
                self.assertEqual("runtime_not_started" in self.fail_codes(run), lines is not gone and len(lines) == 1)

    def test_checkup_counts_only_a_disk_samba_can_run_from_as_serving(self) -> None:
        # The internal disk cannot be used, so a USB disk Samba does not run
        # from leaves file sharing off.
        INTERNAL, USB = disk_lists.INTERNAL, disk_lists.USB
        read_only = {"/Volumes/dk2": False, "/Volumes/dk5": True}
        elsewhere = [("FAIL", "payload_missing_from_disk")]
        for name, install, status, more in (
            ("installed on the internal disk", {"installed": "dk2"}, "FAIL", elsewhere),
            ("installed on the USB disk", {"installed": "dk5"}, "WARN", []),
            ("installed on a disk that is not connected", {"installed": "dk6"}, "WARN", elsewhere),
            ("no volume named, a copy on the internal disk", {"installed": "", "copies": ("dk2",)}, "FAIL", elsewhere),
            ("no volume named, a copy on the USB disk", {"installed": "", "copies": ("dk2", "dk5")}, "WARN", []),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks((INTERNAL, USB), mounted=read_only, **install)
                self.assertEqual(self.disk_lines(run), [(status, "internal_disk_read_only"), *more])

    def test_checkup_looks_again_after_the_wait_with_what_changed_meanwhile(self) -> None:
        INTERNAL, USB = disk_lists.INTERNAL, disk_lists.USB
        yet = [("INFO", "internal_disk_not_in_use_yet")]
        with self.subTest("the first list was not read"):
            run = self.checkup_of_disks(None, (USB,), installed="dk5", age=5.0)
            self.assertEqual(self.disk_lines(run), yet)
            self.read_again.assert_called_once()
        with self.subTest("neither list was read"):
            run = self.checkup_of_disks(None, None, age=5.0)
            self.assertEqual(self.disk_lines(run), [])
        with self.subTest("ACPd was silent"):
            silent = CheckResult("FAIL", "ACPd does not answer", details={
                "code": "apple_acpd_broken", "acpd_problem": "syut_silent"})
            def broken(_target, _remote, _processes, sink, _reading):
                sink.add(silent)
                return SimpleNamespace(stop=False, restarting=False)
            run = self.checkup_of_disks(None, (USB,), age=5.0, extra={
                "timecapsulesmb.checks.doctor._doctor_check_apple_acpd": broken})
            self.read_again.assert_not_called()
            self.assertEqual(self.disk_lines(run), [])
        # Whether the disks are the manager's to mount decides what an
        # unmounted volume says.
        waiting, ready = DiskdHandoff("stopping", 1, "none"), DiskdHandoff("ready", 9, "none")
        for name, handoff, lines, codes in (
            ("the handoff finished", ready, yet, []),
            ("the handoff is still pending", waiting, [], ["diskd_handoff_pending"]),
        ):
            with self.subTest(name):
                probe = mock.Mock(side_effect=[
                    ManagerStartupAgeProbeResult(20.0, "manager started", handoff=waiting),
                    ManagerStartupAgeProbeResult(30.0, "manager started", handoff=handoff),
                ])
                run = self.checkup_of_disks(
                    (INTERNAL, USB), (INTERNAL, USB), mounted={"/Volumes/dk5": True},
                    installed="dk5",
                    extra={"timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": probe})
                self.assertEqual(self.disk_lines(run), lines)
                self.assertEqual(self.fail_codes(run), codes)
                self.assertEqual(probe.call_count, 2)

    def test_checkup_warns_when_the_device_did_not_give_its_mount_table(self) -> None:
        run = self.checkup_of_disks((disk_lists.USB,), mounted="not read")
        self.assertEqual(self.disk_lines(run), [("WARN", "internal_disk_not_detected")])

    def test_checkup_says_nothing_of_an_internal_disk_when_the_model_was_not_read(self) -> None:
        self.assertEqual(self.disk_lines(self.checkup_of_disks((disk_lists.USB,), model=None)), [])
        self.assertNotIn("internal_disk_state", self.disk_fields)

    def test_checkup_reads_no_table_beside_a_process_stuck_on_the_disk(self) -> None:
        # The read would wait on the same disk; the stall has its own line.
        stuck = CheckResult("FAIL", "a process is waiting on the disk", details={"code": "disk_not_responding"})
        def stalled(_target, _remote, sink):
            sink.add(stuck)
            return doctor_steps_module.ProcessSnapshotState()
        with mock.patch("timecapsulesmb.checks.doctor._doctor_check_stuck_processes", side_effect=stalled):
            run = self.checkup_of_disks((disk_lists.INTERNAL_BLANK, disk_lists.USB))
        self.assertIn(stuck.details["code"], [result.details.get("code") for result in run.results])
        self.assertEqual(self.disk_lines(run), [])
        self.table_read.assert_not_called()

    def test_checkup_reads_the_table_of_a_usb_disk_the_firmware_lost(self) -> None:
        lost = dict(disk_lists.USB, softDisconnected=True, partitions=[])
        for gpt, lines in (("apple_hfs", []), ("blank", [("FAIL", "disk_no_hfs_partition")])):
            with self.subTest(gpt):
                run = self.checkup_of_disks((lost,), gpt=gpt, model="AirPort7,120")
                self.assertEqual(self.disk_lines(run), lines)
                self.table_read.assert_called_once()

    def test_checkup_offers_no_erase_for_a_usb_disk_it_could_not_read(self) -> None:
        # Nothing is known of what is on it.
        for gpt, erase in (("unreadable", False), ("blank", True), ("foreign", True)):
            with self.subTest(gpt):
                run = self.checkup_of_disks((disk_lists.USB_BLANK,), gpt=gpt, model="AirPort7,120")
                [line] = [line for line in self.lines_about_disks(run) if line.details["code"] == "disk_no_hfs_partition"]
                self.assertEqual("erase" in line.message, erase)
                self.assertEqual("Check its power and cable" in line.message, not erase)
                self.assertEqual(line.details["gpt_verdict"], gpt)

    def test_checkup_says_why_the_samba_files_are_missing(self) -> None:
        both, named_none = (disk_lists.INTERNAL, disk_lists.USB), {"installed": ""}
        cases = (
            # A disk Samba was installed on is unplugged, or was erased: its
            # volume has another UUID.
            ("its disk is not connected", both, {"installed": "dk6"}, "not_connected", "connect it again"),
            ("its disk is not connected, another did not mount", both,
             {"installed": "dk6", "mounted": {"/Volumes/dk2": True}}, "not_connected", "connect it again"),
            ("its disk has another format now", (disk_lists.USB_BLANK,), {"installed": "dk5", "model": "AirPort7,120"},
             "not_connected", "or it was erased"),
            # Connected, so nobody is sent to look for a cable.
            ("deleted from its disk", both, {"installed": "dk5"}, "unknown", "Install / Update Samba"),
            # An install that names no volume can be on any disk.
            ("no copy anywhere", both, named_none, "gone", "Erase in AirPort Utility"),
            ("no copy on the only disk", (disk_lists.INTERNAL,), named_none, "gone", "Erase in AirPort Utility"),
            ("a volume that did not mount", both, {**named_none, "mounted": {"/Volumes/dk2": True}}, "unknown",
             "Install / Update Samba"),
        )
        for name, disks, device, why, said in cases:
            with self.subTest(name):
                run = self.checkup_of_disks(disks, missing=True, **device)
                [failure] = [result for result in run.results
                             if result.details.get("code") == "payload_missing_from_disk"]
                self.assertEqual(failure.details.get("payload_missing"), None if why == "gone" else why)
                self.assertEqual(self.disk_fields["payload_missing_reason"], why)
                self.assertIn(said, failure.message)
                # Only a device whose every disk was looked at says "erased" alone.
                self.assertEqual("every disk" in failure.message, why == "gone")
                # And nothing says where Samba is, which has none.
                self.assertNotIn(("INFO", "samba_on_usb_disk"), self.disk_lines(run))

    def test_checkup_does_not_blame_a_disk_when_the_device_gave_no_list(self) -> None:
        run = self.checkup_of_disks(None, missing=True)

        [failure] = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual((failure.message, failure.details),
                         (self.MISSING.message, {"code": self.MISSING.code, "payload_missing": "unknown"}))
        self.copies_read.assert_not_called()
        self.assertNotIn("internal_disk_state", self.disk_fields)
        self.assertEqual(self.disk_fields["payload_missing_reason"], "unknown")

    def test_checkup_of_an_extreme_never_mentions_an_internal_disk(self) -> None:
        for missing, lines in ((False, []), (True, [("FAIL", "payload_missing_from_disk")])):
            with self.subTest(missing=missing):
                run = self.checkup_of_disks((disk_lists.USB,), missing=missing, model="AirPort7,120")
                self.assertEqual(self.disk_lines(run), lines)
                self.assertNotIn("internal_disk_state", self.disk_fields)

    def test_checkup_says_an_install_is_on_usb_beside_an_internal_disk_that_works(self) -> None:
        both = (disk_lists.INTERNAL, disk_lists.USB)
        on_usb = [("INFO", "samba_on_usb_disk")]
        for install, lines in (
            ({"installed": "dk5"}, on_usb),
            ({"installed": "dk2"}, []),
            # An install that names no volume runs from the internal disk's copy.
            ({"installed": "", "copies": ("dk5",)}, on_usb),
            ({"installed": "", "copies": ("dk2", "dk5")}, []),
        ):
            with self.subTest(install=install):
                self.assertEqual(self.disk_lines(self.checkup_of_disks(both, **install)), lines)

    def test_checkup_reads_no_disk_when_only_the_internal_one_can_serve(self) -> None:
        run = self.checkup_of_disks((disk_lists.INTERNAL,))

        self.assertEqual(self.disk_lines(run), [])
        # The config and the mount table alone, of an install that names a
        # listed volume or none.
        self.assertEqual(self.copies_read.call_args_list, [
            mock.call(mock.ANY, disk_lists.read_of(disk_lists.INTERNAL).volumes, look=False)])
        self.table_read.assert_not_called()
        self.read_again.assert_not_called()
        self.assertEqual(self.disk_fields["internal_disk_state"], "usable")

    def test_checkup_waits_with_the_unplug_advice_while_the_device_starts(self) -> None:
        USB, INTERNAL, BLANK = disk_lists.USB, disk_lists.INTERNAL, disk_lists.INTERNAL_BLANK
        yet, on_usb = [("INFO", "internal_disk_not_in_use_yet")], [("INFO", "samba_on_usb_disk")]
        for name, first, again, lines, state in (
            ("still out", (USB,), (USB,), yet, "not_listed"),
            ("back", (USB,), (INTERNAL, USB), on_usb, "usable"),
            ("the second read failed", (USB,), None, yet, "not_listed"),
            # A healthy disk is listed without partitions for a while.
            ("listed, then its volume too", (BLANK, USB), (INTERNAL, USB), on_usb, "usable"),
            ("still without a volume", (BLANK, USB), (BLANK, USB), yet, "blank"),
            # No wait helps these.
            ("a failed Seagate", (disk_lists.INTERNAL_FAILED, USB), (disk_lists.INTERNAL_FAILED, USB),
             [("WARN", "disk_seagate_failed")], "seagate_failed"),
            ("the wrong size", (disk_lists.INTERNAL_WRONG_SIZE, USB), (disk_lists.INTERNAL_WRONG_SIZE, USB),
             [("WARN", "disk_size_misreported")], "size_misreported"),
            # Nothing serves, and the startup wait is over.
            ("nothing listed", (), (), [("WARN", "internal_disk_not_detected"), ("FAIL", "payload_missing_from_disk")],
             "not_listed"),
        ):
            with self.subTest(name):
                run = self.checkup_of_disks(first, again, installed="dk5", age=5.0)
                self.assertEqual(self.disk_lines(run), lines)
                self.read_again.assert_called_once()
                self.assertEqual(self.disk_fields["internal_disk_state"], state)

    def test_the_disk_s_state_in_telemetry_is_that_of_the_last_look(self) -> None:
        # The disk dropped off the list during the startup wait, and without
        # the model nothing says that the device has one.
        BLANK, USB = disk_lists.INTERNAL_BLANK, disk_lists.USB
        for model, state in (("AirPortTimeCapsule8,119", "not_listed"), (None, None)):
            with self.subTest(model=model):
                self.checkup_of_disks((BLANK, USB), (USB,), installed="dk5", age=5.0, model=model)
                self.read_again.assert_called_once()
                self.assertEqual(self.disk_fields.get("internal_disk_state"), state)

    def test_checkup_calls_the_disk_out_once_the_startup_window_is_over(self) -> None:
        # Samba never came up in it: "still starting" would no longer be true.
        with mock.patch("time.sleep"):
            run = self.checkup_of_disks((disk_lists.USB,), (disk_lists.USB,), installed="dk5", age=100.0, smbd=self.SMBD_DOWN)
        self.assertEqual(self.disk_fields["startup_wait"]["outcome"], "outlasted")
        self.assertEqual(self.disk_lines(run), [("WARN", "internal_disk_not_detected")])

    def test_disk_errors_replace_a_payload_verdict_whose_fix_they_would_undo(self) -> None:
        # The manager says smbd is damaged; the disk says why, and a reinstall
        # would not help. One line, and doctor stops there as before.
        damaged = next(problem for problem in DISK_PAYLOAD_PROBLEMS if problem.token == "payload=damaged")
        debug_fields: dict[str, object] = {}
        run, _read = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(12.0, "manager started 12s ago", payload_problems=(damaged,)),
            self.DISK_ERRORS, debug_fields=debug_fields,
        )

        self.assertEqual(self.fail_codes(run), ["disk_failing"])
        [failure] = [result for result in run.results if result.status == "FAIL"]
        # Checkup's line also says the way out, which an error leaves to its next steps.
        self.assertEqual(failure.message, f"{disk_failing_message(self.DISK_ERRORS)} {DISK_FAILING_WAY_OUT}")
        self.assertEqual(failure.domain, "device")
        self.assertEqual(debug_fields["disk_error_lines"], list(self.DISK_ERRORS))

    def test_disk_errors_replace_a_disk_that_will_not_mount(self) -> None:
        # Its restart and Disk Repair could cost the files on a failing disk.
        debug_fields: dict[str, object] = {}
        run, _read = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(14400.0, "manager started 14400s ago", unmounted_since=1260),
            self.DISK_ERRORS, debug_fields=debug_fields,
        )

        self.assertEqual(self.fail_codes(run), ["disk_failing"])
        # What shows why it did not mount is kept.
        self.assertIn("remote_kernel_disk_messages", debug_fields)

    def test_an_erased_disk_is_not_blamed_on_errors_logged_before_the_erase(self) -> None:
        missing = next(problem for problem in DISK_PAYLOAD_PROBLEMS if problem.token == "payload=missing")
        run, _read = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(12.0, "manager started 12s ago", payload_problems=(missing,)),
            self.DISK_ERRORS,
        )

        self.assertEqual(self.fail_codes(run), [missing.code])

    def test_disk_errors_explain_a_failed_run_without_a_verdict(self) -> None:
        # diskd keeps exiting, nothing is staged, and the title says nothing:
        # the failed run reports the disk.
        run, read = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(400.0, "manager started 400s ago"), self.DISK_ERRORS, smbd=self.SMBD_DOWN,
        )

        codes = self.fail_codes(run)
        self.assertIn("managed smbd parent process is not running", codes)
        self.assertEqual(codes.count("disk_failing"), 1)
        read.assert_called_once()

    def test_a_failed_run_reuses_the_kernel_lines_a_disk_probe_already_read(self) -> None:
        run, read = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(400.0, "manager started 400s ago"), None, smbd=self.SMBD_DOWN,
            debug_fields={"remote_kernel_disk_messages": "\n".join(("ahcisata0: port 1 reset failed",) + self.DISK_ERRORS)},
        )

        self.assertIn("disk_failing", self.fail_codes(run))
        read.assert_not_called()

    def test_a_run_that_failed_elsewhere_while_samba_serves_is_not_blamed_on_the_disk(self) -> None:
        # Something else failed (here diskd's RPC names) while smbd serves:
        # the disk's errors do not explain it, and "file sharing is off"
        # would be false. They are still a warning.
        def diskd_fails(_target, _remote, sink):
            sink.add(CheckResult("FAIL", "diskd RPC names are missing"))

        run, read = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(400.0, "manager started 400s ago"), self.DISK_ERRORS, smbd=self.SMBD_UP,
            extra={"timecapsulesmb.checks.doctor._doctor_check_diskd_rpc": diskd_fails},
        )

        self.assertTrue(run.fatal)
        self.assertIn("diskd RPC names are missing", self.fail_codes(run))
        self.assertNotIn("disk_failing", self.fail_codes(run))
        self.assertEqual(self.warn_codes(run), ["disk_errors_logged"])
        read.assert_called_once()

    def test_disk_errors_fail_nothing_on_a_run_that_passed_or_could_not_read_them(self) -> None:
        manager = ManagerStartupAgeProbeResult(400.0, "manager started 400s ago")
        for errors, smbd in ((self.DISK_ERRORS, self.SMBD_UP), (None, self.SMBD_DOWN), ((), self.SMBD_DOWN)):
            with self.subTest(errors=errors, failing=smbd is self.SMBD_DOWN):
                run, _read = self.run_doctor_with_disk_errors(manager, errors, smbd=smbd)
                self.assertNotIn("disk_failing", self.fail_codes(run))
                if smbd is self.SMBD_UP:
                    self.assertFalse(run.fatal)

    # Samba serves while this boot's disk errors stand: a warning, naming the
    # disk MaSt says the lines are about.
    SMBD_UP = mock.Mock(ready=True, detail="managed smbd ready", lines=("PASS:managed smbd parent process is running",))
    WD0_ERROR = "wd0a: error reading fsbn 1953525136 of 1953525136-1953525151 (wd0 bn 1953525136; cn 1938021 tn 4 sn 4)"
    SD1_ERROR = "sd1a: error writing fsbn 8 of 8-15 (sd1 bn 8; cn 0 tn 0 sn 8)"

    @staticmethod
    def warn_codes(run) -> list[str]:
        return [result.details.get("code") or result.message for result in run.results if result.status == "WARN"]

    @staticmethod
    def mast_disks(*builtin_and_device):
        return tuple(
            MaStDiskSnapshot(device, "", 1907729, builtin, (MaStPartitionSnapshot(f"dk{i}", "Data", "hfs"),))
            for i, (builtin, device) in enumerate(builtin_and_device)
        )

    def serving_run_with_disk_errors(self, errors, disks, *, debug_fields=None):
        inventory = mock.Mock(return_value=disks)
        run, read = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(400.0, "manager started 400s ago"), errors, smbd=self.SMBD_UP,
            debug_fields={} if debug_fields is None else debug_fields, inventory=inventory,
        )
        return run, read, inventory

    def test_serving_samba_warns_about_each_disk_s_errors_and_quotes_its_line(self) -> None:
        debug_fields: dict[str, object] = {}
        run, read, inventory = self.serving_run_with_disk_errors(
            (self.WD0_ERROR, self.SD1_ERROR), self.mast_disks((True, "wd0"), (False, "sd1")), debug_fields=debug_fields,
        )

        self.assertFalse(run.fatal)
        self.assertEqual(self.fail_codes(run), [])
        [warning, usb] = [result for result in run.results if result.status == "WARN"]
        self.assertEqual(usb.details, {"code": "disk_errors_logged_usb"})
        self.assertIn(self.SD1_ERROR, usb.message)
        self.assertEqual(warning.details, {"code": "disk_errors_logged_internal"})
        self.assertEqual(warning.domain, "device")
        self.assertEqual(
            warning.message,
            f"The internal disk reported errors it could not recover from this boot ({self.WD0_ERROR}), so it may "
            "be failing. Copy off the files you need.",
        )
        read.assert_called_once()
        inventory.assert_called_once()
        self.assertEqual(debug_fields["disk_errors_logged_disk"], "internal,usb")
        self.assertEqual(debug_fields["disk_error_lines"], [self.WD0_ERROR, self.SD1_ERROR])

    def test_serving_samba_warns_about_a_usb_disks_errors(self) -> None:
        debug_fields: dict[str, object] = {}
        run, _read, _inventory = self.serving_run_with_disk_errors(
            (self.SD1_ERROR,), self.mast_disks((True, "wd0"), (False, "sd1")), debug_fields=debug_fields,
        )

        [warning] = [result for result in run.results if result.status == "WARN"]
        self.assertEqual(warning.details["code"], "disk_errors_logged_usb")
        self.assertTrue(warning.message.startswith(
            f"A USB disk on the device reported errors it could not recover from this boot ({self.SD1_ERROR}), "
        ))
        self.assertEqual(debug_fields["disk_errors_logged_disk"], "usb")

    def test_serving_samba_names_no_disk_when_mast_did_not_answer(self) -> None:
        debug_fields: dict[str, object] = {}
        run, _read, inventory = self.serving_run_with_disk_errors(
            (self.WD0_ERROR,), None, debug_fields=debug_fields,
        )

        [warning] = [result for result in run.results if result.status == "WARN"]
        self.assertEqual(warning.details["code"], "disk_errors_logged")
        self.assertTrue(warning.message.startswith(
            f"The device's disk reported errors it could not recover from this boot ({self.WD0_ERROR}), "
        ))
        inventory.assert_called_once()
        self.assertEqual(debug_fields["disk_errors_logged_disk"], "unknown")

    def test_serving_samba_without_disk_errors_warns_nothing_and_skips_mast(self) -> None:
        for errors in ((), None):
            with self.subTest(errors=errors):
                debug_fields: dict[str, object] = {}
                run, read, inventory = self.serving_run_with_disk_errors(
                    errors, self.mast_disks((True, "wd0")), debug_fields=debug_fields,
                )
                self.assertFalse(run.fatal)
                self.assertEqual(self.warn_codes(run), [])
                read.assert_called_once()
                inventory.assert_not_called()
                self.assertNotIn("disk_errors_logged_disk", debug_fields)

    def test_serving_samba_reuses_the_kernel_lines_a_disk_probe_already_read(self) -> None:
        # Recovered retries do not count; the last unrecovered line is quoted.
        kernel = "\n".join(("wd0a: error reading fsbn 64 of 64-79, retrying", self.WD0_ERROR))
        run, read, _inventory = self.serving_run_with_disk_errors(
            None, self.mast_disks((True, "wd0")), debug_fields={"remote_kernel_disk_messages": kernel},
        )

        [warning] = [result for result in run.results if result.status == "WARN"]
        self.assertEqual(warning.details["code"], "disk_errors_logged_internal")
        self.assertIn(f"({self.WD0_ERROR})", warning.message)
        read.assert_not_called()

    def test_samba_off_keeps_the_disk_failing_verdict_without_a_warning(self) -> None:
        inventory = mock.Mock(return_value=self.mast_disks((True, "wd0")))
        run, _read = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(400.0, "manager started 400s ago"), (self.WD0_ERROR,), smbd=self.SMBD_DOWN,
            inventory=inventory,
        )

        self.assertEqual(self.fail_codes(run).count("disk_failing"), 1)
        self.assertEqual([code for code in self.warn_codes(run) if str(code).startswith("disk_errors_logged")], [])
        inventory.assert_not_called()

    def test_a_disk_already_reported_failing_is_not_warned_about_again(self) -> None:
        # A step earlier in the run reported the disk failing while Samba
        # still came up: one line for the disk.
        def disk_failing_reported(_target, _remote, sink):
            sink.add(CheckResult("FAIL", "disk failing", details={"code": "disk_failing"}))

        inventory = mock.Mock(return_value=self.mast_disks((True, "wd0")))
        run, _read = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(400.0, "manager started 400s ago"), (self.WD0_ERROR,), smbd=self.SMBD_UP,
            extra={"timecapsulesmb.checks.doctor._doctor_check_diskd_rpc": disk_failing_reported}, inventory=inventory,
        )

        self.assertEqual(self.fail_codes(run), ["disk_failing"])
        self.assertEqual(self.warn_codes(run), [])
        inventory.assert_not_called()

    def test_doctor_goes_on_to_the_samba_checks_when_the_payload_is_present(self) -> None:
        run = self.run_doctor_with_hostname(DeviceHostnameProbeResult("capsule", self.MAPPED))

        self.assertFalse({problem.message for problem in DISK_PAYLOAD_PROBLEMS} & {result.message for result in run.results})
        self.assertNotIn(DISK_NOT_MOUNTING_MESSAGE, [result.message for result in run.results])
        self.assertTrue(any("smbd" in result.message for result in run.results))

    # diskd takes every claim and never mounts the disk: its second thread
    # waits on a disk that stopped answering.
    HUNG_DISK_KERNEL = "wd0: <APPLE HDD ST2000DM001, AP54>"
    HUNG_DISK_THREADS = (
        "  PID   LID STAT WCHAN     SL UCOMM\n"
        "  211     1 S    kqueue     9 diskd\n"
        "  211     2 D    biowait  127 diskd"
    )

    @staticmethod
    def disk_evidence(*, kernel, threads, disknames="wd0 dk2\n"):
        """read_remote_command_conn for DISK_EVIDENCE_COMMANDS: each result is
        the output, or an exception it raises."""
        from timecapsulesmb.device.probe import DISK_EVIDENCE_COMMANDS

        outputs = {
            DISK_EVIDENCE_COMMANDS["remote_kernel_disknames"]: disknames,
            DISK_EVIDENCE_COMMANDS["remote_kernel_disk_messages"]: kernel,
            DISK_EVIDENCE_COMMANDS["remote_diskd_threads"]: threads,
        }

        def read(_connection, command):
            result = outputs[command]
            if isinstance(result, Exception):
                raise result
            return result

        return mock.Mock(side_effect=read)

    def run_doctor_with_unmounted_disk(self, *, evidence, debug_fields):
        run, smbd = self.run_doctor_with_manager(
            ManagerStartupAgeProbeResult(14400.0, "manager started 14400s ago", unmounted_since=1260),
            debug_fields=debug_fields,
            log_tails={"remote_manager_log_tail": "storage: retry uuid=b035 root=/Volumes/dk2 stage=activate"},
            extra_patches={
                "timecapsulesmb.device.probe.read_remote_command_conn": evidence,
            },
        )
        return run, smbd

    def test_doctor_stops_at_a_disk_that_has_not_mounted_and_says_to_restart(self) -> None:
        # Samba stays off until a restart, so doctor gives that one verdict
        # instead of the smbd, rsync and Bonjour failures that follow from it,
        # and keeps what shows why: the kernel's disk lines, diskd's threads
        # and the manager's log.
        debug_fields: dict[str, object] = {}
        run, smbd = self.run_doctor_with_unmounted_disk(
            evidence=self.disk_evidence(kernel=self.HUNG_DISK_KERNEL + "\n", threads=self.HUNG_DISK_THREADS + "\n"),
            debug_fields=debug_fields,
        )

        failure = run.results[-1]
        self.assertEqual((failure.status, failure.message), ("FAIL", DISK_NOT_MOUNTING_MESSAGE))
        self.assertEqual(failure.details["code"], DOCTOR_CODE_DISK_NOT_MOUNTING)
        self.assertTrue(run.fatal)
        smbd.assert_not_called()
        self.assertEqual(sum(result.status == "FAIL" for result in run.results), 1)
        self.assertEqual(debug_fields["remote_kernel_disknames"], "wd0 dk2")
        self.assertEqual(debug_fields["remote_kernel_disk_messages"], self.HUNG_DISK_KERNEL)
        self.assertEqual(debug_fields["remote_diskd_threads"], self.HUNG_DISK_THREADS)
        self.assertEqual(debug_fields["manager_startup_age"]["unmounted_since"], 1260)
        self.assertIn("stage=activate", debug_fields["remote_manager_log_tail"])

    def test_doctor_leaves_the_disk_that_does_not_mount_to_the_stuck_disk_verdict(self) -> None:
        # mount_hfs stuck on the disk, or waiting for kernel memory, is why it
        # does not mount: one verdict, the stall's, without "run Disk Repair",
        # which would refuse to start beside it.
        cases = {
            "on the disk": ("  421 379 39 D 127 biolock 0:00.00 mount_hfs", "disk_not_responding"),
            "for kernel memory": ("  421 379 39 D 127 vmmapva 0:00.00 mount_hfs", "kernel_memory_low"),
        }
        for name, (stuck, code) in cases.items():
            with self.subTest(name):
                run, smbd = self.run_doctor_with_manager(
                    ManagerStartupAgeProbeResult(14400.0, "manager started 14400s ago", unmounted_since=1260),
                    debug_fields={},
                    extra_patches={
                        "timecapsulesmb.checks.doctor_steps.read_process_snapshot_conn": mock.Mock(return_value=stuck),
                        "timecapsulesmb.device.probe.read_remote_command_conn":
                            self.disk_evidence(kernel=self.HUNG_DISK_KERNEL, threads=self.HUNG_DISK_THREADS),
                    },
                )

                failures = [result for result in run.results if result.status == "FAIL"]
                self.assertEqual([result.details.get("code") for result in failures], [code])
                self.assertNotIn(DISK_NOT_MOUNTING_MESSAGE, [result.message for result in run.results])
                self.assertTrue(run.fatal)
                # Still the whole verdict: nothing after it restates the disk.
                smbd.assert_not_called()

    def test_doctor_keeps_the_verdict_and_the_kernel_lines_when_the_thread_listing_hangs(self) -> None:
        # ps can wait on a process that holds its map lock; the kernel's disk
        # lines, read by a command of their own, are kept.
        debug_fields: dict[str, object] = {}
        run, _ = self.run_doctor_with_unmounted_disk(
            evidence=self.disk_evidence(
                kernel=self.HUNG_DISK_KERNEL,
                threads=SshCommandTimeout("Timed out waiting for ssh command to finish: /bin/ps -axs"),
            ),
            debug_fields=debug_fields,
        )

        self.assertEqual(run.results[-1].details["code"], DOCTOR_CODE_DISK_NOT_MOUNTING)
        self.assertEqual(debug_fields["remote_kernel_disk_messages"], self.HUNG_DISK_KERNEL)
        self.assertNotIn("remote_diskd_threads", debug_fields)
        self.assertIn("Timed out", debug_fields["remote_diskd_threads_error"])

    MAPPED = ("127.0.0.1\tcapsule capsule.local",)
    WAITING_MESSAGE = (
        "Samba is waiting for the device hostname (ACPd has not set it); "
        "Samba cannot start or restage until it is set, and the Samba and "
        "Time Machine checks below may fail because of it"
    )

    def test_doctor_passes_a_mapped_hostname_ahead_of_the_samba_checks(self) -> None:
        run = self.run_doctor_with_hostname(DeviceHostnameProbeResult("capsule", self.MAPPED))

        messages = [result.message for result in run.results]
        passed = messages.index("device hostname capsule is mapped in /etc/hosts")
        self.assertEqual(run.results[passed].status, "PASS")
        # The word, not a path: a checkout's folder name may hold "smbd".
        samba = [index for index, message in enumerate(messages) if re.search(r"(?<![\w/-])smbd\b", message)]
        self.assertTrue(samba and passed < min(samba))
        self.assertFalse(any(result.status == "INFO" and "hostname" in result.message for result in run.results))

    def test_doctor_fails_while_samba_waits_for_the_hostname(self) -> None:
        for probe in (
            DeviceHostnameProbeResult("", (), manager_waiting=True),
            DeviceHostnameProbeResult("", ()),  # unset, whatever the manager shows
            DeviceHostnameProbeResult("capsule", self.MAPPED, manager_waiting=True),
        ):
            with self.subTest(probe=probe):
                run = self.run_doctor_with_hostname(probe)
                failure = next(result for result in run.results if result.message == self.WAITING_MESSAGE)
                self.assertEqual(failure.status, "FAIL")
                self.assertEqual(failure.details["code"], "hostname_waiting")
                self.assertTrue(run.fatal)

    def test_doctor_reports_a_hostname_lost_after_boot_only_as_waiting(self) -> None:
        # ACPd cleared the name while Samba runs: the manager waits to restage.
        # The old name's line is not "earlier" and the name is not "unmapped".
        run = self.run_doctor_with_hostname(
            DeviceHostnameProbeResult("", self.MAPPED, manager_waiting=True, boot_wait_ms=4950)
        )

        hostname_results = [result for result in run.results if "hostname" in result.message]
        self.assertEqual(
            [(result.status, result.message) for result in hostname_results],
            [("FAIL", self.WAITING_MESSAGE), ("INFO", "the manager waited 4950 ms for the device hostname at boot")],
        )
        self.assertFalse(any(result.details.get("code") == "hostname_unmapped" for result in run.results))

    def test_doctor_fails_an_unmapped_hostname(self) -> None:
        run = self.run_doctor_with_hostname(DeviceHostnameProbeResult("capsule", ("127.0.0.1\tlocalhost",)))

        failure = next(result for result in run.results if result.details.get("code") == "hostname_unmapped")
        self.assertEqual(failure.status, "FAIL")
        self.assertEqual(
            failure.message,
            "device hostname capsule is not mapped in /etc/hosts; Samba logins stall until it is (issue #54)",
        )

    def test_doctor_fails_hostname_problems_while_the_device_starts(self) -> None:
        # Samba starts only once the hostname is mapped, so the startup wait
        # has already waited for it: what is left is a real failure.
        for probe, code in (
            (DeviceHostnameProbeResult("", (), manager_waiting=True), "hostname_waiting"),
            (DeviceHostnameProbeResult("capsule", ()), "hostname_unmapped"),
        ):
            with self.subTest(code=code):
                run = self.run_doctor_with_hostname(probe, started_seconds_ago=20.0)
                failure = next(result for result in run.results if result.details.get("code") == code)
                self.assertEqual(failure.status, "FAIL")
                self.assertTrue(run.fatal)

    def test_doctor_reports_the_boot_wait_and_stale_mappings_as_info(self) -> None:
        run = self.run_doctor_with_hostname(DeviceHostnameProbeResult(
            "capsule",
            self.MAPPED + ("127.0.0.1\told old.local",),
            boot_wait_ms=4330,
        ))

        info = {result.message: result for result in run.results if result.status == "INFO"}
        self.assertEqual(info["the manager waited 4330 ms for the device hostname at boot"].details["boot_wait_ms"], 4330)
        self.assertEqual(info["/etc/hosts still maps an earlier hostname: old"].details["stale_names"], ["old"])
        self.assertTrue(any(result.status == "PASS" and result.message == "device hostname capsule is mapped in /etc/hosts"
                            for result in run.results))

    def test_doctor_fails_when_the_hostname_cannot_be_read(self) -> None:
        run = self.run_doctor_with_hostname(DeviceHostnameProbeResult("", error="device hostname probe timed out"))

        self.assertTrue(any(
            result.status == "FAIL" and result.message == "could not read the device hostname: device hostname probe timed out"
            for result in run.results
        ))

    def test_doctor_skips_the_hostname_probe_without_ssh(self) -> None:
        run = self.run_doctor_with_mocks(skip_ssh=True, skip_bonjour=True, skip_smb=True)

        self._device_hostname_probe.assert_not_called()
        self.assertFalse(any("hostname" in result.message for result in run.results))

    def test_doctor_reports_diskd_rpc_routing_only_as_information(self) -> None:
        baseline = self.run_doctor_with_hostname(DeviceHostnameProbeResult("capsule", self.MAPPED))
        cases = [
            ("answered", "diskd RPC: getVolumeCounts answered"),
            ("-6727", "diskd RPC: getVolumeCounts failed: -6727 "
                      "(ACPd lost diskd's RPC names; restarting the device restores them)"),
            ("?", "diskd RPC: getVolumeCounts failed: ?"),
        ]
        for status, message in cases:
            with self.subTest(status=status):
                self._diskd_rpc_probe.return_value = status
                run = self.run_doctor_with_hostname(DeviceHostnameProbeResult("capsule", self.MAPPED))
                diskd = [(result.status, result.message) for result in run.results if result.message.startswith("diskd RPC")]
                self.assertEqual(diskd, [("INFO", message)])
                self.assertEqual(run.fatal, baseline.fatal)

    def test_doctor_reports_an_unavailable_diskd_rpc_check_as_information(self) -> None:
        baseline = self.run_doctor_with_hostname(DeviceHostnameProbeResult("capsule", self.MAPPED))
        self._diskd_rpc_probe.side_effect = RuntimeError("ssh dropped")
        run = self.run_doctor_with_hostname(DeviceHostnameProbeResult("capsule", self.MAPPED))

        diskd = [(result.status, result.message) for result in run.results if result.message.startswith("diskd RPC")]
        self.assertEqual(diskd, [("INFO", "diskd RPC check unavailable: ssh dropped")])
        self.assertEqual(run.fatal, baseline.fatal)

    def test_doctor_skips_the_diskd_rpc_check_without_ssh(self) -> None:
        self.run_doctor_with_mocks(skip_ssh=True, skip_bonjour=True, skip_smb=True)

        self._diskd_rpc_probe.assert_not_called()

    def test_run_doctor_checks_reports_device_failures_as_themselves_at_any_manager_age(self) -> None:
        for age in (41.0, 400.0):
            with self.subTest(age=age):
                debug_fields: dict[str, object] = {}
                streamed: list[CheckResult] = []
                run = self.run_doctor_with_mocks(
                    ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                    smb_port=mock.Mock(status="PASS", message="445 ok"),
                    smb_instance=[],
                    smb_listing=self.smb_listing_result(),
                    smb_file_ops=[],
                    mdns_probe=mock.Mock(ready=False, detail="managed mDNS registrant not active"),
                    run_ssh_stdout="[global]\n xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
                    debug_fields=debug_fields,
                    on_result=streamed.append,
                    extra_patches={
                        "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(
                            return_value=ManagerStartupAgeProbeResult(age, f"manager started {int(age)}s ago")
                        ),
                        "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
                        "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
                    },
                )

                self.assertTrue(run.fatal)
                failure = next(result for result in run.results if result.status == "FAIL")
                self.assertIn("managed mDNS registrant is not active", failure.message)
                self.assertEqual(failure.domain, "device")
                # Streamed as found, with nothing added after the checks.
                self.assertEqual(streamed, run.results)
                self.assertEqual(debug_fields["manager_startup_age"]["seconds_ago"], age)

    def test_run_doctor_checks_reports_smb_auth_failure_while_the_device_starts(self) -> None:
        debug_fields: dict[str, object] = {}
        auth_failure = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 home.local: NT_STATUS_LOGON_FAILURE",
            {"attempts": [{"server": "home.local", "outcome": "error", "failure": "NT_STATUS_LOGON_FAILURE"}]},
        )
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=auth_failure,
            mdns_probe=mock.Mock(ready=False, detail="managed mDNS registrant not active"),
            run_ssh_stdout="[global]\n xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
            debug_fields=debug_fields,
            # The device's own login fails the same way: waiting cannot fix it.
            real_device_smb=True,
            # ACP did not answer, so whether the password is right is unknown.
            device_reading=acp_reading(None),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(
                    return_value=ManagerStartupAgeProbeResult(41.0, "manager started 41s ago")
                ),
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
                "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
            },
        )

        # Samba rejecting the saved password is this computer's setup.
        rejected = [result for result in run.results if result.details.get("code") == "smb_login_rejected"]
        self.assertEqual([(result.status, result.domain) for result in rejected], [("FAIL", "computer")])
        self.assertIn("NT_STATUS_LOGON_FAILURE", rejected[0].message)

    def test_run_doctor_checks_reports_an_smb_timeout_after_its_retries_while_the_device_starts(self) -> None:
        connection_failure = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 home.local: NT_STATUS_IO_TIMEOUT",
            {"attempts": [{"server": "home.local", "outcome": "error", "failure": "NT_STATUS_IO_TIMEOUT"}]},
        )
        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_port=mock.Mock(status="PASS", message="445 ok"),
                smb_instance=[],
                smb_listing=connection_failure,
                smbd_probe=mock.Mock(ready=True, detail="managed smbd is ready"),
                mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
                run_ssh_stdout="[global]\n xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
                extra_patches={
                    "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(
                        return_value=ManagerStartupAgeProbeResult(41.0, "manager started 41s ago")
                    ),
                    "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
                    "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
                },
            )
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 15])

        # Samba was ready, so a timeout from here is a failure, not startup.
        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual(len(failures), 1)
        self.assertIn("NT_STATUS_IO_TIMEOUT", failures[0].message)

    def test_run_doctor_checks_reports_compatibility_failure_while_the_device_starts(self) -> None:
        unsupported_state = mock.Mock(
            probe_result=mock.Mock(
                ssh_authenticated=True,
                error=None,
                os_name="NetBSD",
                os_release="6.0",
                arch="earmv4",
                elf_endianness="big",
            ),
            compatibility=DeviceCompatibility(
                os_name="NetBSD",
                os_release="6.0",
                arch="earmv4",
                elf_endianness="big",
                payload_family=None,
                device_generation="unknown",
                supported=False,
                reason_code="unsupported_netbsd6_endianness",
            ),
        )
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            mdns_probe=mock.Mock(ready=False, detail="managed mDNS registrant not active"),
            run_ssh_stdout="[global]\n xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_connection_state": mock.Mock(return_value=unsupported_state),
                "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(
                    return_value=ManagerStartupAgeProbeResult(41.0, "manager started 41s ago")
                ),
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
                "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
            },
        )

        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertTrue(
            any("not supported by the current Samba payload" in result.message for result in failures)
        )

    def test_run_doctor_checks_passing_run_is_untouched_by_recent_startup(self) -> None:
        debug_fields: dict[str, object] = {}
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=CheckResult("PASS", "SMB reachable at 10.0.0.2:445"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
            skip_bonjour=True,
            skip_smb=True,
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(
                    return_value=ManagerStartupAgeProbeResult(41.0, "manager started 41s ago")
                ),
            },
        )

        self.assertFalse(run.fatal)
        self.assertFalse(any(result.status == "FAIL" for result in run.results))

    def test_run_doctor_checks_adds_disk_evidence_for_xattr_parent_missing(self) -> None:
        debug_fields: dict[str, object] = {}
        disk_evidence = mock.Mock(return_value={"remote_kernel_disk_messages": "sd0: drive offline"})
        smbd_probe = mock.Mock(
            ready=False,
            detail="xattr parent missing",
            lines=("FAIL:active smb.conf xattr_tdb:file parent is missing",),
        )

        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            smbd_probe=smbd_probe,
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            run_ssh_stdout="[global]\n xattr_tdb:file = /Volumes/dk2/.samba4/private/xattr.tdb\n[Data]\n",
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_debug.read_disk_evidence_conn": disk_evidence,
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
            },
        )

        self.assertTrue(run.fatal)
        disk_evidence.assert_called_once()
        failures = [result for result in run.results if result.status == "FAIL"]
        payload_missing = [
            result
            for result in failures
            if result.message == "active smb.conf xattr_tdb:file parent is missing"
        ]
        self.assertEqual(len(payload_missing), 1)
        self.assertEqual(payload_missing[0].details["code"], DOCTOR_CODE_PAYLOAD_MISSING_FROM_DISK)
        self.assertEqual(debug_fields["remote_kernel_disk_messages"], "sd0: drive offline")

    def test_run_doctor_checks_adds_disk_evidence_for_unmounted_share_volume(self) -> None:
        debug_fields: dict[str, object] = {}
        evidence = self.disk_evidence(kernel="sd0: drive offline\n", threads="(not listed on NetBSD 4)\n")
        smbd_probe = mock.Mock(
            ready=False,
            detail="share volume missing",
            lines=("FAIL:one or more managed share volumes are not mounted",),
        )

        self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            smbd_probe=smbd_probe,
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
                "timecapsulesmb.device.probe.read_remote_command_conn": evidence,
            },
        )

        self.assertEqual(debug_fields["remote_kernel_disk_messages"], "sd0: drive offline")
        self.assertEqual(debug_fields["remote_diskd_threads"], "(not listed on NetBSD 4)")

    def test_run_doctor_checks_adds_disk_evidence_for_bad_network_name_file_ops(self) -> None:
        debug_fields: dict[str, object] = {}
        disk_evidence = mock.Mock(return_value={"remote_kernel_disk_messages": "sd0: drive offline"})

        self.run_doctor_with_mocks(
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[CheckResult("FAIL", "SMB directory create failed: tree connect failed: NT_STATUS_BAD_NETWORK_NAME")],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_debug.read_disk_evidence_conn": disk_evidence,
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
            },
        )

        disk_evidence.assert_called_once()
        self.assertEqual(debug_fields["remote_kernel_disk_messages"], "sd0: drive offline")

    def test_run_doctor_checks_skips_disk_evidence_for_unrelated_fatal(self) -> None:
        debug_fields: dict[str, object] = {}
        disk_evidence = mock.Mock(return_value={"remote_kernel_disk_messages": "sd0: drive offline"})

        self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            mdns_probe=mock.Mock(ready=False, detail="managed mDNS registrant not active"),
            run_ssh_stdout="[global]\n xattr_tdb:file = /Volumes/dk2/.samba4/private/xattr.tdb\n[Data]\n",
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_debug.read_disk_evidence_conn": disk_evidence,
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
            },
        )

        disk_evidence.assert_not_called()
        self.assertNotIn("remote_kernel_disk_messages", debug_fields)
        self.assertNotIn("remote_diskd_threads", debug_fields)

    def test_run_doctor_checks_skips_disk_evidence_when_ssh_login_fails(self) -> None:
        debug_fields: dict[str, object] = {}
        disk_evidence = mock.Mock(return_value={"remote_kernel_disk_messages": "sd0: drive offline"})

        self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="FAIL", message="ssh failed"),
            smb_listing=CheckResult("FAIL", "mock authenticated SMB listing failure"),
            debug_fields=debug_fields,
            extra_patches={"timecapsulesmb.checks.doctor_debug.read_disk_evidence_conn": disk_evidence},
        )

        disk_evidence.assert_not_called()

    def test_run_doctor_checks_skips_disk_evidence_when_ssh_is_skipped(self) -> None:
        debug_fields: dict[str, object] = {}
        disk_evidence = mock.Mock(return_value={"remote_kernel_disk_messages": "sd0: drive offline"})

        self.run_doctor_with_mocks(
            skip_ssh=True,
            skip_bonjour=True,
            skip_smb=True,
            debug_fields=debug_fields,
            extra_patches={"timecapsulesmb.checks.doctor_debug.read_disk_evidence_conn": disk_evidence},
        )

        disk_evidence.assert_not_called()

    def test_run_doctor_checks_reports_managed_smbd_subchecks(self) -> None:
        smbd_probe = mock.Mock(
            ready=False,
            detail="smbd has no wildcard TCP 445 listener for IPv4 or IPv6",
            lines=(
                "PASS:managed runtime smb.conf present",
                "PASS:managed smbd parent process is running",
                "FAIL:smbd has no wildcard TCP 445 listener for IPv4 or IPv6",
            ),
        )
        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_port=mock.Mock(status="PASS", message="445 ok"),
                smb_instance=[],
                smb_listing=self.smb_listing_result(),
                smb_file_ops=[],
                smbd_probe=smbd_probe,
                mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
                run_ssh_stdout="[global]\n xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
            )
        self.assertTrue(run.fatal)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [10, 15])
        self.assertTrue(any(result.status == "PASS" and result.message == "managed smbd parent process is running" for result in run.results))
        self.assertTrue(any(result.status == "FAIL" and result.message == "smbd has no wildcard TCP 445 listener for IPv4 or IPv6" for result in run.results))
        self.assertFalse(any(result.message.startswith("managed smbd is not ready") for result in run.results))

    def test_a_missing_listener_the_manager_waits_on_says_what_serves_and_what_comes_next(self) -> None:
        # The manager's title says smbd answers IPv4 alone and its restart
        # waits for clients to leave (wait=smbd:IPv6:clients): doctor's FAIL
        # says so, where it would otherwise only name the missing family.
        smbd_probe = mock.Mock(
            ready=False,
            detail="smbd has no wildcard TCP 445 listener for IPv6",
            lines=("PASS:managed smbd parent process is running", "FAIL:smbd has no wildcard TCP 445 listener for IPv6"),
        )
        manager = ManagerStartupAgeProbeResult(
            14400.0, "manager started 14400s ago", listener_waits=(ListenerWait("smbd", "IPv6", "clients"),))
        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep"):
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_port=mock.Mock(status="PASS", message="445 ok"),
                smb_instance=[],
                smb_listing=self.smb_listing_result(),
                smb_file_ops=[],
                smbd_probe=smbd_probe,
                mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
                run_ssh_stdout="[global]\n xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
                extra_patches={
                    "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": mock.Mock(return_value=manager),
                },
            )
        self.assertIn(
            ("FAIL", "smbd has no wildcard TCP 445 listener for IPv6; it serves IPv4 meanwhile, and the manager "
                     "restarts it for IPv6 once no client is connected, or within 24 hours"),
            [(result.status, result.message) for result in run.results])

    def test_only_a_listener_failure_of_the_waiting_program_is_explained(self) -> None:
        from timecapsulesmb.checks.doctor_steps import _with_listener_wait
        manager = ManagerStartupAgeProbeResult(
            100.0, "manager started 100s ago", listener_waits=(ListenerWait("rsync", "IPv4", "deadline"),))
        rsync = "managed rsync has no wildcard TCP 873 listener for IPv4"
        lines = ("PASS:managed rsync process is running", f"FAIL:{rsync}", "FAIL:managed rsync config is missing from RAM")
        self.assertEqual(_with_listener_wait(lines, manager, "rsync", "managed rsync", 873), (
            lines[0], f"FAIL:{rsync}; it serves IPv6 meanwhile, and the manager restarts it for IPv4 at its deadline",
            lines[2]))
        self.assertEqual(_with_listener_wait(lines, manager, "smbd", "smbd", 445), lines)
        self.assertEqual(_with_listener_wait(lines, None, "rsync", "managed rsync", 873), lines)
        # The probe found no listener at all, or the other family missing,
        # while the title still names IPv4: the note would contradict the FAIL.
        for found in ("IPv4 or IPv6", "IPv6"):
            other = ("PASS:managed rsync process is running", f"FAIL:managed rsync has no wildcard TCP 873 listener for {found}")
            self.assertEqual(_with_listener_wait(other, manager, "rsync", "managed rsync", 873), other)

    def test_run_doctor_checks_retries_transient_smbd_parent_failure_before_streaming_result(self) -> None:
        transient = mock.Mock(
            ready=False,
            detail="managed smbd parent process is not running",
            lines=("FAIL:managed smbd parent process is not running",),
        )
        ready = mock.Mock(
            ready=True,
            detail="managed smbd ready",
            lines=("PASS:managed smbd parent process is running", "PASS:smbd owns IPv4 and IPv6 wildcard TCP 445 listeners"),
        )
        smbd_mock = mock.Mock(side_effect=[transient, ready])
        streamed: list[CheckResult] = []

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                skip_bonjour=True,
                skip_smb=True,
                on_result=streamed.append,
                extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": smbd_mock},
            )

        self.assertFalse(run.fatal)
        self.assertEqual(smbd_mock.call_count, 2)
        sleep_mock.assert_called_once_with(10)
        self.assertFalse(any(result.message == "managed smbd parent process is not running" for result in run.results))
        self.assertFalse(any(result.message == "managed smbd parent process is not running" for result in streamed))
        self.assertTrue(any(result.status == "PASS" and result.message == "smbd owns IPv4 and IPv6 wildcard TCP 445 listeners" for result in run.results))

    def test_run_doctor_checks_retries_transient_missing_wildcard_listener(self) -> None:
        transient = mock.Mock(
            ready=False,
            detail="smbd has no wildcard TCP 445 listener for IPv4 or IPv6",
            lines=(
                "PASS:managed smbd parent process is running",
                "FAIL:smbd has no wildcard TCP 445 listener for IPv4 or IPv6",
            ),
        )
        ready = mock.Mock(
            ready=True,
            detail="managed smbd ready",
            lines=(
                "PASS:managed smbd parent process is running",
                "PASS:smbd owns IPv4 and IPv6 wildcard TCP 445 listeners",
            ),
        )
        smbd_mock = mock.Mock(side_effect=[transient, ready])

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                skip_bonjour=True,
                skip_smb=True,
                extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": smbd_mock},
            )

        self.assertFalse(run.fatal)
        self.assertEqual(smbd_mock.call_count, 2)
        sleep_mock.assert_called_once_with(10)
        self.assertFalse(any(result.message == "smbd has no wildcard TCP 445 listener for IPv4 or IPv6" for result in run.results))
        self.assertTrue(any(result.status == "PASS" and result.message == "smbd owns IPv4 and IPv6 wildcard TCP 445 listeners" for result in run.results))

    def test_run_doctor_checks_does_not_retry_structural_smbd_failure_mixed_with_transient_failure(self) -> None:
        smbd_probe = mock.Mock(
            ready=False,
            detail="managed runtime smbd binary missing; smbd has no wildcard TCP 445 listener for IPv4 or IPv6",
            lines=(
                "FAIL:managed runtime smbd binary missing",
                "FAIL:smbd has no wildcard TCP 445 listener for IPv4 or IPv6",
            ),
        )
        smbd_mock = mock.Mock(return_value=smbd_probe)

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                skip_bonjour=True,
                skip_smb=True,
                extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn": smbd_mock},
            )

        self.assertTrue(run.fatal)
        smbd_mock.assert_called_once()
        sleep_mock.assert_not_called()

    def test_run_doctor_checks_retries_transient_mdns_process_failure(self) -> None:
        transient = mock.Mock(
            ready=False,
            detail="discovery process is not running",
            lines=("FAIL:discovery process is not running",),
        )
        ready = mock.Mock(
            ready=True,
            detail="managed mDNS registrant active",
            lines=("PASS:discovery process is running", "PASS:mdns bound to required UDP 5353 listeners"),
        )
        mdns_mock = mock.Mock(side_effect=[transient, ready])

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                skip_bonjour=True,
                skip_smb=True,
                extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn": mdns_mock},
            )

        self.assertFalse(run.fatal)
        self.assertEqual(mdns_mock.call_count, 2)
        sleep_mock.assert_called_once_with(10)
        self.assertFalse(any(result.message == "discovery process is not running" for result in run.results))
        self.assertTrue(any(result.status == "PASS" and result.message == "mdns bound to required UDP 5353 listeners" for result in run.results))

    def test_run_doctor_checks_retries_native_nbns_startup(self) -> None:
        transient = mock.Mock(
            ready=False,
            detail="discovery native NBNS is still starting",
            lines=(
                "PASS:discovery process is running",
                "FAIL:discovery native NBNS is still starting",
            ),
        )
        ready = mock.Mock(
            ready=True,
            detail="managed mDNS registrant active",
            lines=(
                "PASS:discovery process is running",
                "PASS:mdns bound to required UDP 5353 listeners",
            ),
        )
        mdns_mock = mock.Mock(side_effect=[transient, ready])

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                skip_bonjour=True,
                skip_smb=True,
                extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn": mdns_mock},
            )

        self.assertFalse(run.fatal)
        self.assertEqual(mdns_mock.call_count, 2)
        sleep_mock.assert_called_once_with(10)
        self.assertFalse(any(result.message == "discovery native NBNS is still starting" for result in run.results))
        self.assertTrue(any(result.status == "PASS" and result.message == "mdns bound to required UDP 5353 listeners" for result in run.results))

    @staticmethod
    def _native_nbns_probe(status: str, detail: str) -> ReadinessProbeResult:
        return ReadinessProbeResult(
            ready=status == "pass",
            detail=detail,
            steps=(
                ProbeStepResult("mdns_process", "pass", "discovery process is running"),
                ProbeStepResult("native_nbns", status, detail),
            ),
        )

    @staticmethod
    def _nbns_query_timeout() -> CheckResult:
        return CheckResult("FAIL", "NBNS query for 'TimeCapsule' timed out against 10.0.0.2:137",
                           {"code": NBNS_QUERY_TIMEOUT_CODE})

    def _run_doctor_nbns(
        self,
        mdns_mock,
        nbns_mock,
        *,
        startup_age: float = 3600.0,
        client_source: str | None = "10.0.0.50",
        device_probe_mock=None,
        socket_debug_mock=None,
        debug_fields: dict[str, object] | None = None,
        startup_age_mock=None,
        on_stage=None,
        probe_seconds: float = 0.0,
        smbd_mock=None,
        extra_patches: dict[str, object] | None = None,
    ):
        """Run doctor on a fake clock that only sleeps and simulated work move:
        `probe_seconds` per mDNS probe. `smbd_mock` replaces the ready smbd probe."""
        clock = FakeClock()

        def timed_mdns(*args, **kwargs):
            clock.mdns_at.append(clock.now)
            clock.advance(probe_seconds)
            return mdns_mock(*args, **kwargs)

        early_checks = dict(extra_patches or {})
        if smbd_mock is not None:
            early_checks["timecapsulesmb.checks.doctor_steps.probe_managed_smbd_conn"] = smbd_mock
        # This computer defaults to 10.0.0.50, on the harness device's 10.0.0.0/24.
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=CheckResult("PASS", "SMB reachable at 10.0.0.2:445"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
            skip_bonjour=True,
            skip_smb=True,
            client_source=client_source,
            debug_fields=debug_fields,
            on_stage=on_stage,
            clock=clock,
            extra_patches={
                **early_checks,
                "timecapsulesmb.checks.doctor_steps.probe_device_networks_conn": device_networks_probe(
                    device_probe_mock or mock.Mock(return_value=SAME_SUBNET_DEVICE_PROBE)
                ),
                "timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn": timed_mdns,
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": nbns_mock,
                "timecapsulesmb.checks.doctor_steps.probe_manager_startup_age_conn": startup_age_mock or mock.Mock(
                    return_value=ManagerStartupAgeProbeResult(startup_age, f"manager started {int(startup_age)}s ago")
                ),
                "timecapsulesmb.checks.doctor_debug.read_runtime_log_tails_conn": mock.Mock(return_value={}),
                "timecapsulesmb.checks.doctor_debug.read_runtime_ram_diagnostics_conn": mock.Mock(return_value="ram ok"),
                "timecapsulesmb.checks.doctor_debug.read_remote_service_socket_diagnostics_conn": (
                    socket_debug_mock or mock.Mock(return_value="")
                ),
            },
        )
        run.clock = clock
        return run, clock.sleeps

    def test_run_doctor_checks_retries_a_bonjour_registration_waiting_for_discoverys_retry(self) -> None:
        degraded = ReadinessProbeResult(
            ready=False,
            detail=MDNS_REGISTRATIONS_DEGRADED,
            steps=(
                ProbeStepResult("mdns_process", "pass", "discovery process is running"),
                ProbeStepResult("mdns_registered", "fail", MDNS_REGISTRATIONS_DEGRADED),
            ),
        )
        ready = self._native_nbns_probe("pass", "Apple wcifsnd is ready on UDP 137 and 138")
        mdns_mock = mock.Mock(side_effect=[degraded, ready])
        nbns_mock = mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2"))

        run, sleeps = self._run_doctor_nbns(mdns_mock, nbns_mock)

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [10])
        self.assertEqual(mdns_mock.call_count, 2)

    def test_run_doctor_checks_does_not_blame_this_computer_for_nbns_the_device_reports_not_ready(self) -> None:
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")
        nbns_mock = mock.Mock(return_value=self._nbns_query_timeout())

        run, _sleeps = self._run_doctor_nbns(mock.Mock(return_value=not_ready), nbns_mock)

        query = next(result for result in run.results if result.details.get("code") == NBNS_QUERY_TIMEOUT_CODE)
        self.assertEqual((query.status, query.domain), ("SKIP", "computer"))
        self.assertIn("not counted against this computer: NetBIOS (NBNS) is not ready on the device", query.message)
        sections = doctor_report(run.results)["sections"]
        self.assertEqual(sections["device"]["status"], "fail")
        self.assertNotIn(NBNS_QUERY_TIMEOUT_CODE, sections["computer"]["fail_codes"])

    def test_run_doctor_checks_polls_native_nbns_through_startup_instead_of_failing(self) -> None:
        # After a boot Bonjour registers at once, but discovery's first NBNS
        # add can go unanswered: NBNS is "still starting", then "not ready"
        # between retries, then ready. A doctor run 42 s in passes once it is.
        starting = self._native_nbns_probe("fail", "discovery native NBNS is still starting")
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")
        ready = self._native_nbns_probe("pass", "Apple wcifsnd is ready on UDP 137 and 138")
        mdns_mock = mock.Mock(side_effect=[starting] * 7 + [not_ready] + [ready])
        nbns_mock = mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2"))
        stages: list[tuple[str, str | None]] = []
        debug_fields: dict[str, object] = {}

        run, sleeps = self._run_doctor_nbns(
            mdns_mock, nbns_mock, startup_age=42.0, on_stage=lambda *stage: stages.append(stage), debug_fields=debug_fields,
        )

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [10] * 8)
        self.assertEqual(mdns_mock.call_count, 9)
        nbns_mock.assert_called_once()
        # The wait is announced once, with how long it may take, then checks resume.
        self.assertEqual(stages, [
            ("wait_for_device_startup",
             "device services started 42s ago; waiting up to 138s for NetBIOS to finish starting..."),
            ("finish_checks", None),
        ])
        self.assertEqual(debug_fields["startup_wait"], {
            "manager_age_sec": 42, "window_left_sec": 138.0, "waited_sec": 80.0, "probes": 9, "outcome": "ready",
        })

    def test_run_doctor_checks_does_not_announce_a_wait_when_mdns_is_ready_at_once(self) -> None:
        stages: list[tuple[str, str | None]] = []
        debug_fields: dict[str, object] = {}

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=42.0, on_stage=lambda *stage: stages.append(stage), debug_fields=debug_fields,
        )

        self.assertFalse(run.fatal)
        self.assertEqual((sleeps, stages), ([], []))
        self.assertEqual(debug_fields["startup_wait"], {
            "manager_age_sec": 42, "window_left_sec": 138.0, "waited_sec": 0.0, "probes": 1, "outcome": "ready",
        })

    def test_run_doctor_checks_startup_window_never_waits_on_a_structural_mdns_failure(self) -> None:
        # Waiting fixes only the states discovery passes through while starting.
        broken = ReadinessProbeResult(
            ready=False,
            detail="discovery native NBNS state does not match the active plan",
            steps=(
                ProbeStepResult("mdns_process", "pass", "discovery process is running"),
                ProbeStepResult("native_nbns", "fail", "discovery native NBNS state does not match the active plan"),
            ),
        )
        mdns_mock = mock.Mock(return_value=broken)
        stages: list[tuple[str, str | None]] = []
        debug_fields: dict[str, object] = {}

        run, sleeps = self._run_doctor_nbns(
            mdns_mock, mock.Mock(return_value=self._nbns_query_timeout()), startup_age=42.0,
            on_stage=lambda *stage: stages.append(stage), debug_fields=debug_fields,
        )

        mdns_mock.assert_called_once()
        self.assertEqual(sleeps[:1], [10])  # The query's own retry, not a startup poll.
        self.assertEqual(stages, [])
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "structural")
        self.assertTrue(any(result.status == "FAIL"
                            and result.message == "discovery native NBNS state does not match the active plan"
                            for result in run.results))

    @staticmethod
    def _smbd_probe(ready: bool, failure: str = "managed smbd parent process is not running") -> mock.Mock:
        lines = ("PASS:managed smbd parent process is running",) if ready else (f"FAIL:{failure}",)
        return mock.Mock(ready=ready, detail="smbd ok" if ready else failure, lines=lines, steps=())

    def test_run_doctor_checks_waits_for_samba_starting_before_the_device_checks(self) -> None:
        # smbd not yet listening at age 45 is waited for; its check reports
        # the wait's last probe.
        smbd_mock = mock.Mock(side_effect=[self._smbd_probe(False)] * 3 + [self._smbd_probe(True)])
        stages: list[tuple[str, str | None]] = []

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=45.0, smbd_mock=smbd_mock, on_stage=lambda *stage: stages.append(stage),
        )

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [10, 10, 10])
        self.assertEqual(smbd_mock.call_count, 4)
        self.assertEqual(stages[0], ("wait_for_device_startup",
                                     "device services started 45s ago; waiting up to 135s for Samba to finish starting..."))
        self.assertFalse(any(result.status == "FAIL" for result in run.results))

    def test_run_doctor_checks_startup_wait_does_not_probe_a_ready_service_again(self) -> None:
        # Samba is ready at once; only NBNS is still starting, so only it is
        # probed each round. Samba's check reports the wait's first probe.
        smbd_mock = mock.Mock(return_value=self._smbd_probe(True))
        starting = self._native_nbns_probe("fail", "discovery native NBNS is still starting")
        mdns_mock = mock.Mock(side_effect=[starting] * 4 + [self._nbns_ready_probe()])

        run, sleeps = self._run_doctor_nbns(
            mdns_mock,
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=42.0, smbd_mock=smbd_mock,
        )

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [10] * 4)
        smbd_mock.assert_called_once()
        self.assertEqual(mdns_mock.call_count, 5)

    def test_run_doctor_checks_reports_samba_that_never_starts_after_the_window(self) -> None:
        smbd_mock = mock.Mock(return_value=self._smbd_probe(False))
        debug_fields: dict[str, object] = {}

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=100.0, smbd_mock=smbd_mock, debug_fields=debug_fields,
        )

        self.assertEqual(sleeps[:8], [10] * 8)
        self.assertEqual(smbd_mock.call_count, 9)  # The wait's rounds; no retries after it.
        self.assertTrue(run.fatal)
        self.assertIn("managed smbd parent process is not running",
                      [result.message for result in run.results if result.status == "FAIL"])
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "outlasted")

    def test_run_doctor_checks_names_every_service_it_waits_for(self) -> None:
        nbns = self._native_nbns_probe("fail", "discovery native NBNS is still starting")
        bonjour = ReadinessProbeResult(
            ready=False, detail=MDNS_REGISTRATIONS_STILL_STARTING,
            steps=(ProbeStepResult("mdns_registered", "fail", MDNS_REGISTRATIONS_STILL_STARTING),),
        )
        cases = (
            (self._smbd_probe(False), nbns, "Samba and NetBIOS"),
            (self._smbd_probe(True), bonjour, "Bonjour"),
        )
        for smbd, mdns, named in cases:
            with self.subTest(named):
                stages: list[tuple[str, str | None]] = []
                self._run_doctor_nbns(
                    mock.Mock(side_effect=[mdns, self._nbns_ready_probe()]),
                    mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
                    startup_age=42.0, smbd_mock=mock.Mock(side_effect=[smbd, self._smbd_probe(True)]),
                    on_stage=lambda *stage: stages.append(stage),
                )
                self.assertEqual(stages[0][1], f"device services started 42s ago; waiting up to 138s for {named} to finish starting...")

    def test_run_doctor_checks_startup_wait_ends_at_a_verdict_that_turns_samba_off(self) -> None:
        # The first staging run after a boot finds smbd damaged on the disk
        # while doctor waits for Samba: waiting cannot help, so doctor stops
        # and says to reinstall, as it would have had the verdict come first.
        smbd_mock = mock.Mock(side_effect=lambda *a, **k: self._smbd_not_staged_probe())
        damaged = next(p for p in DISK_PAYLOAD_PROBLEMS if p.token == "payload=damaged")
        reads: list[int] = []

        def verdicts(*args, **kwargs):
            reads.append(1)
            return (damaged,) if len(reads) > 1 else ()

        debug_fields: dict[str, object] = {}
        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=8.0, smbd_mock=smbd_mock, debug_fields=debug_fields,
            extra_patches={"timecapsulesmb.checks.doctor_steps.manager_payload_problems": verdicts},
        )
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "verdict")
        failure = run.results[-1]
        self.assertEqual((failure.status, failure.details.get("code")), ("FAIL", damaged.code))
        self.assertTrue(run.fatal)

    def test_run_doctor_checks_keeps_the_verdict_that_ended_its_wait(self) -> None:
        # The wait stops at payload=damaged; the read after it fails. The
        # verdict the wait saw stands, so doctor still says to reinstall.
        damaged = next(p for p in DISK_PAYLOAD_PROBLEMS if p.token == "payload=damaged")
        reads = iter([(damaged,), None])
        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=8.0, smbd_mock=mock.Mock(side_effect=lambda *a, **k: self._smbd_not_staged_probe()),
            extra_patches={"timecapsulesmb.checks.doctor_steps.manager_payload_problems":
                           mock.Mock(side_effect=lambda *a, **k: next(reads))},
        )
        failure = run.results[-1]
        self.assertEqual((failure.status, failure.details.get("code")), ("FAIL", damaged.code))
        self.assertTrue(run.fatal)

    def _run_doctor_on_a_young_manager_that_could_not_read_smbd(self, later_verdicts, smbd_mock, debug_fields):
        unreadable = next(p for p in DISK_PAYLOAD_PROBLEMS if p.token == "payload=unreadable")
        return unreadable, self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=8.0, smbd_mock=smbd_mock, debug_fields=debug_fields,
            startup_age_mock=mock.Mock(return_value=ManagerStartupAgeProbeResult(
                8.0, "manager started 8s ago", payload_problems=(unreadable,))),
            extra_patches={"timecapsulesmb.checks.doctor_steps.manager_payload_problems":
                           mock.Mock(return_value=later_verdicts(unreadable))},
        )

    def test_run_doctor_checks_waits_for_a_young_manager_to_read_smbd_again(self) -> None:
        # One slow read at a cold start: the manager says payload=unreadable,
        # reads smbd again seconds later and starts Samba. Doctor waits
        # through the verdict instead of telling the user to replace the disk.
        probes = iter([self._smbd_not_staged_probe()])
        smbd = mock.Mock(side_effect=lambda *a, **k: next(probes, self._smbd_probe(True)))
        debug_fields: dict[str, object] = {}
        unreadable, (run, sleeps) = self._run_doctor_on_a_young_manager_that_could_not_read_smbd(
            lambda unreadable: (), smbd, debug_fields)
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "ready")
        self.assertEqual(len(sleeps), 1)
        self.assertNotIn(unreadable.code, [result.details.get("code") for result in run.results])
        self.assertFalse(run.fatal)

    def test_run_doctor_checks_reports_files_the_disk_could_not_read_after_the_window(self) -> None:
        # The verdict holds through the whole startup window: the disk is
        # failing, and doctor says so once the manager is past it.
        smbd = mock.Mock(side_effect=lambda *a, **k: self._smbd_not_staged_probe())
        debug_fields: dict[str, object] = {}
        unreadable, (run, sleeps) = self._run_doctor_on_a_young_manager_that_could_not_read_smbd(
            lambda unreadable: (unreadable,), smbd, debug_fields)
        self.assertAlmostEqual(sum(sleeps), DOCTOR_STARTUP_WINDOW_SECONDS - 8.0)
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "outlasted")
        failure = run.results[-1]
        self.assertEqual((failure.status, failure.details.get("code")), ("FAIL", unreadable.code))
        self.assertEqual(sum(result.status == "FAIL" for result in run.results), 1)
        self.assertTrue(run.fatal)

    @staticmethod
    def _rsync_probe(ready: bool) -> ReadinessProbeResult:
        if ready:
            return ReadinessProbeResult(ready=True, detail="managed rsync is ready", steps=(
                ProbeStepResult("rsync_process", "pass", "managed rsync process is running"),))
        return ReadinessProbeResult(ready=False, detail="managed rsync process is not running", steps=(
            ProbeStepResult("rsync_process", "fail", "managed rsync process is not running"),))

    def test_run_doctor_checks_reads_rsync_damage_found_while_it_waited(self) -> None:
        # rsync was still starting when the wait began; its first run found
        # its disk copy damaged meanwhile. The verdict ends the wait for rsync
        # and is what the rsync check reports, not a process not running.
        problem = next(p for p in DISK_PAYLOAD_PROBLEMS if p.token == "rsync=damaged")
        rsync = mock.Mock(return_value=self._rsync_probe(False))
        debug_fields: dict[str, object] = {}
        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=8.0, smbd_mock=mock.Mock(return_value=self._smbd_probe(True)), debug_fields=debug_fields,
            extra_patches={"timecapsulesmb.checks.doctor_steps.manager_payload_problems": mock.Mock(return_value=(problem,)),
                           "timecapsulesmb.checks.doctor_steps.probe_managed_rsync_conn": rsync},
        )
        failures = [(result.message, result.details.get("code")) for result in run.results if result.status == "FAIL"]
        self.assertEqual(failures, [(problem.message, problem.code)])
        # The wait ended at a verdict, as at Samba's: rsync is not ready.
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "verdict")
        self.assertEqual(len(sleeps), 1)
        rsync.assert_called_once()

    def test_run_doctor_checks_waits_for_rsync_as_for_samba(self) -> None:
        # Right after a boot rsync starts beside Samba: doctor waits for it,
        # names it, and reports the rsync it found once it runs.
        stages: list[tuple[str, str | None]] = []
        rsync = mock.Mock(side_effect=[self._rsync_probe(False), self._rsync_probe(False), self._rsync_probe(True)])
        debug_fields: dict[str, object] = {}
        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=8.0, smbd_mock=mock.Mock(return_value=self._smbd_probe(True)), debug_fields=debug_fields,
            on_stage=lambda *stage: stages.append(stage),
            extra_patches={"timecapsulesmb.checks.doctor_steps.manager_payload_problems": mock.Mock(return_value=()),
                           "timecapsulesmb.checks.doctor_steps.probe_managed_rsync_conn": rsync},
        )
        self.assertEqual(len(sleeps), 2)
        self.assertIn("for rsync to finish starting", stages[0][1])
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "ready")
        self.assertEqual(rsync.call_count, 3)
        self.assertNotIn("managed rsync process is not running",
                         [result.message for result in run.results if result.status == "FAIL"])

    def test_run_doctor_checks_keeps_its_verdict_when_the_re_read_fails(self) -> None:
        # ps failed after the startup wait: that says nothing about rsync, so
        # the verdict read before the wait stands.
        problem = next(p for p in DISK_PAYLOAD_PROBLEMS if not p.samba_off)
        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=8.0, smbd_mock=mock.Mock(return_value=self._smbd_probe(True)),
            startup_age_mock=mock.Mock(return_value=ManagerStartupAgeProbeResult(
                8.0, "manager started 8s ago", payload_problems=(problem,))),
            extra_patches={"timecapsulesmb.checks.doctor_steps.manager_payload_problems": mock.Mock(return_value=None),
                           "timecapsulesmb.checks.doctor_steps.probe_managed_rsync_conn":
                               mock.Mock(side_effect=AssertionError("doctor probed rsync"))},
        )
        codes = [result.details.get("code") for result in run.results if result.status == "FAIL"]
        self.assertIn(problem.code, codes)

    def test_run_doctor_checks_startup_wait_stops_on_a_structural_samba_failure(self) -> None:
        # NBNS still starting is not worth waiting for when Samba is broken.
        smbd_mock = mock.Mock(return_value=self._smbd_probe(False, "native service binary missing at /mnt/Flash/service"))
        starting = self._native_nbns_probe("fail", "discovery native NBNS is still starting")
        debug_fields: dict[str, object] = {}

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=starting),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=42.0, smbd_mock=smbd_mock, debug_fields=debug_fields,
        )

        self.assertEqual(sleeps, [])
        smbd_mock.assert_called_once()
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "structural")
        self.assertTrue(run.fatal)

    @staticmethod
    def _smbd_not_staged_probe() -> mock.Mock:
        # What the probe reports after a boot before the manager first stages
        # Samba: the RAM runtime is empty and the data disk is not mounted yet.
        failures = (
            "managed runtime smbd binary missing",
            "managed runtime smb.conf missing",
            "active smb.conf passdb backend is not staged in RAM",
            "active smb.conf username map is not staged in RAM",
            "active smb.conf xattr_tdb:file is not persistent disk storage",
            "one or more managed share volumes are not mounted",
            "manager is not running for managed runtime",
            "managed smbd parent process is not running",
            "smbd has no wildcard TCP 445 listener for IPv4 or IPv6",
            "device Samba version unavailable (managed runtime smbd binary missing)",
        )
        return mock.Mock(ready=False, detail="; ".join(failures), lines=tuple(f"FAIL:{f}" for f in failures), steps=())

    def test_run_doctor_checks_waits_for_samba_staging_after_a_boot(self) -> None:
        # A boot empties the RAM runtime; the manager stages it once the disk
        # mounts and the hostname is set, then starts smbd. All of that is
        # waited for, and nothing seen before it is reported.
        timed_out = mock.Mock(ready=False, detail="managed smbd readiness probe timed out",
                              lines=("FAIL:managed smbd readiness probe timed out",), steps=())
        smbd_mock = mock.Mock(side_effect=[
            self._smbd_not_staged_probe(), timed_out, self._smbd_not_staged_probe(),
            self._smbd_probe(False), self._smbd_probe(True),
        ])
        stages: list[tuple[str, str | None]] = []
        debug_fields: dict[str, object] = {}

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=8.0, smbd_mock=smbd_mock, on_stage=lambda *stage: stages.append(stage),
            debug_fields=debug_fields,
        )

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [10] * 4)
        self.assertEqual(smbd_mock.call_count, 5)
        self.assertEqual(stages[0], ("wait_for_device_startup",
                                     "device services started 8s ago; waiting up to 172s for Samba to finish starting..."))
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "ready")
        self.assertEqual([result for result in run.results if result.status == "FAIL"], [])

    def test_run_doctor_checks_reports_samba_never_staged_in_the_window_as_itself(self) -> None:
        # A disk that never mounts keeps Samba unstaged: once the window ends,
        # each missing piece is its own failure.
        smbd_mock = mock.Mock(return_value=self._smbd_not_staged_probe())
        debug_fields: dict[str, object] = {}

        # An unmounted share volume is a disk failure, so the kernel's disk lines are read too.
        with mock.patch("timecapsulesmb.checks.doctor_debug.read_disk_evidence_conn", return_value={}) as evidence:
            run, sleeps = self._run_doctor_nbns(
                mock.Mock(return_value=self._nbns_ready_probe()),
                mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
                startup_age=150.0, smbd_mock=smbd_mock, debug_fields=debug_fields,
            )

        evidence.assert_called_once()

        self.assertEqual(sleeps, [10, 10, 10])
        self.assertEqual(smbd_mock.call_count, 4)
        self.assertTrue(run.fatal)
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "outlasted")
        failures = {result.message for result in run.results if result.status == "FAIL"}
        self.assertLessEqual({"managed runtime smb.conf missing", "one or more managed share volumes are not mounted"}, failures)

    def test_run_doctor_checks_does_not_retry_unstaged_samba_after_the_window(self) -> None:
        # Outside the window, an unstaged runtime is not a smbd still binding
        # its listener: it is reported at once, without the usual retries.
        smbd_mock = mock.Mock(return_value=self._smbd_not_staged_probe())

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=400.0, smbd_mock=smbd_mock,
        )

        self.assertEqual(sleeps, [])
        smbd_mock.assert_called_once()
        self.assertTrue(run.fatal)
        self.assertIn("managed runtime smb.conf missing",
                      [result.message for result in run.results if result.status == "FAIL"])

    def test_run_doctor_checks_reports_failures_seen_after_the_window_as_themselves(self) -> None:
        # After the window, a hostname still not mapped is the device's real state.
        unmapped = mock.Mock(return_value=DeviceHostnameProbeResult("timecapsule", ()))
        starting = self._native_nbns_probe("fail", "discovery native NBNS is still starting")

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=starting),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=100.0,
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_device_hostname_conn": unmapped},
        )

        failures = {result.details.get("code") or result.message for result in run.results if result.status == "FAIL"}
        self.assertEqual(failures, {DOCTOR_CODE_HOSTNAME_UNMAPPED, "discovery native NBNS is still starting"})

    def test_run_doctor_checks_reports_failures_inside_the_window_when_the_wait_ends_early(self) -> None:
        # Everything the wait polls was ready at once. Samba starts only once
        # the hostname is mapped, so an unmapped one is a real failure even
        # though the window is still open.
        unmapped = mock.Mock(return_value=DeviceHostnameProbeResult("timecapsule", ()))

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=42.0,
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_device_hostname_conn": unmapped},
        )

        self.assertEqual(sleeps, [])
        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual([result.details.get("code") for result in failures], [DOCTOR_CODE_HOSTNAME_UNMAPPED])

    def test_run_doctor_checks_startup_window_ends_on_time_with_slow_probes(self) -> None:
        # Each probe takes 7 s of an 80 s window: the last sleep is cut to the
        # deadline, one last probe runs there, and nothing waits after it.
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")
        mdns_mock = mock.Mock(return_value=not_ready)

        run, sleeps = self._run_doctor_nbns(
            mdns_mock,
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=100.0, probe_seconds=7.0,
        )

        self.assertEqual(sleeps, [10, 10, 10, 10, 5])
        self.assertEqual(run.clock.mdns_at[-1], 1080.0)
        self.assertEqual(mdns_mock.call_count, 6)

    def test_run_doctor_checks_startup_window_replaces_apples_budget_for_still_starting(self) -> None:
        # The window already outlasts Apple's 100 s registration budget, so no
        # 20/25/30 s retries follow it; NBNS still starting at the end of it is
        # a failure of its own.
        starting = self._native_nbns_probe("fail", "discovery native NBNS is still starting")
        debug_fields: dict[str, object] = {}

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=starting),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=41.0, debug_fields=debug_fields,
        )

        self.assertEqual(sleeps, [10] * 13 + [9])
        self.assertTrue(run.fatal)
        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual([result.message for result in failures], ["discovery native NBNS is still starting"])
        self.assertEqual(debug_fields["startup_wait"], {
            "manager_age_sec": 41, "window_left_sec": 139.0, "waited_sec": 139.0, "probes": 15, "outcome": "outlasted",
        })

    def test_run_doctor_checks_waits_out_a_window_shorter_than_a_poll(self) -> None:
        # Any time left in the window is waited out; only after it do the
        # checks' own retries run.
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")
        cases = (
            # age: (sleeps, probes, startup_wait)
            (170.0, [10], 2, {"manager_age_sec": 170, "window_left_sec": 10.0, "waited_sec": 10.0, "probes": 2, "outcome": "outlasted"}),
            (175.0, [5], 2, {"manager_age_sec": 175, "window_left_sec": 5.0, "waited_sec": 5.0, "probes": 2, "outcome": "outlasted"}),
            (180.0, [10, 15], 3, {"outcome": "no_window"}),
            (400.0, [10, 15], 3, {"outcome": "no_window"}),
        )
        for startup_age, expected_sleeps, probes, startup_wait in cases:
            with self.subTest(startup_age=startup_age):
                mdns_mock = mock.Mock(return_value=not_ready)
                debug_fields: dict[str, object] = {}

                run, sleeps = self._run_doctor_nbns(
                    mdns_mock,
                    mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
                    startup_age=startup_age, debug_fields=debug_fields,
                )

                self.assertEqual(sleeps, expected_sleeps)
                self.assertEqual(mdns_mock.call_count, probes)
                self.assertEqual(debug_fields["startup_wait"], startup_wait)
                failures = [result for result in run.results if result.status == "FAIL"]
                self.assertEqual([result.message for result in failures], ["discovery native NBNS is not ready"])

    def test_run_doctor_checks_waits_up_to_apple_budget_while_native_nbns_starts(self) -> None:
        starting = self._native_nbns_probe("fail", "discovery native NBNS is still starting")
        ready = self._native_nbns_probe("pass", "Apple wcifsnd is ready on UDP 137 and 138")
        mdns_mock = mock.Mock(side_effect=[starting, starting, starting, ready])
        nbns_mock = mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2"))

        run, sleeps = self._run_doctor_nbns(mdns_mock, nbns_mock)

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [10, 15, 20])
        self.assertEqual(mdns_mock.call_count, 4)
        nbns_mock.assert_called_once()

    def test_run_doctor_checks_fails_after_apple_budget_when_native_nbns_never_finishes_starting(self) -> None:
        starting = self._native_nbns_probe("fail", "discovery native NBNS is still starting")
        mdns_mock = mock.Mock(return_value=starting)
        nbns_mock = mock.Mock(side_effect=[self._nbns_query_timeout()] * 3)

        run, sleeps = self._run_doctor_nbns(mdns_mock, nbns_mock)

        self.assertTrue(run.fatal)
        # 100 s for readiness, then the unregistered name's own two retries.
        self.assertEqual(sleeps, [10, 15, 20, 25, 30, 10, 15])
        self.assertEqual(mdns_mock.call_count, 6)
        self.assertTrue(any(result.status == "FAIL" and result.message == "discovery native NBNS is still starting"
                            for result in run.results))

    def test_run_doctor_checks_keeps_short_retries_when_native_nbns_is_not_ready(self) -> None:
        # "Not ready" is discovery backing off after a failed registration;
        # only "still starting" earns Apple's longer registration budget.
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")
        mdns_mock = mock.Mock(return_value=not_ready)
        nbns_mock = mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2"))

        run, sleeps = self._run_doctor_nbns(mdns_mock, nbns_mock)

        self.assertTrue(run.fatal)
        self.assertEqual(sleeps, [10, 15])
        self.assertEqual(mdns_mock.call_count, 3)

    def test_run_doctor_checks_reports_query_timeout_at_once_when_native_nbns_is_ready(self) -> None:
        # Native NBNS registered its name, so a timeout is between this host
        # and the device; waiting cannot fix it, even right after a boot.
        ready = self._native_nbns_probe("pass", "Apple wcifsnd is ready on UDP 137 and 138")
        nbns_mock = mock.Mock(return_value=self._nbns_query_timeout())

        run, sleeps = self._run_doctor_nbns(mock.Mock(return_value=ready), nbns_mock, startup_age=41.0)

        self.assertTrue(run.fatal)
        self.assertEqual(sleeps, [])
        nbns_mock.assert_called_once()
        query = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(query.status, "FAIL")

    def test_run_doctor_checks_retries_query_while_native_nbns_is_not_ready(self) -> None:
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")
        resolved = CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")
        nbns_mock = mock.Mock(side_effect=[self._nbns_query_timeout(), resolved])

        run, sleeps = self._run_doctor_nbns(mock.Mock(return_value=not_ready), nbns_mock)

        self.assertEqual(sleeps, [10, 15, 10])
        self.assertEqual(nbns_mock.call_count, 2)
        self.assertIn(resolved, run.results)

    def test_run_doctor_checks_waits_out_startup_then_reports_unregistered_nbns_as_itself(self) -> None:
        # Doctor polls through the startup window; NBNS still unregistered
        # after it is a real failure.
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")
        # 41 s old: polled every 10 s until the window's 139 s are spent. Older:
        # the usual two retries. The query's own two retries follow either way.
        for startup_age, mdns_sleeps in ((41.0, [10] * 13 + [9]), (3600.0, [10, 15])):
            with self.subTest(startup_age=startup_age):
                nbns_mock = mock.Mock(side_effect=[self._nbns_query_timeout()] * 3)

                run, sleeps = self._run_doctor_nbns(mock.Mock(return_value=not_ready), nbns_mock, startup_age=startup_age)

                self.assertEqual(sleeps, mdns_sleeps + [10, 15])
                self.assertTrue(run.fatal)
                self.assertEqual(nbns_mock.call_count, 3)
                failures = [result for result in run.results if result.status == "FAIL"]
                self.assertEqual({result.message for result in failures}, {"discovery native NBNS is not ready"})
                # The device reported NBNS not ready, so this computer's query
                # timing out is not counted against it.
                query = next(result for result in run.results if result.details.get("code") == NBNS_QUERY_TIMEOUT_CODE)
                self.assertEqual(query.status, "SKIP")

    @staticmethod
    def _device_startup_age(output: str) -> mock.Mock:
        # The real startup-age probe, reading this output from the device.
        def probe_device(connection):
            proc = subprocess.CompletedProcess(["ssh"], 0, stdout=output)
            with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=proc):
                return probe_manager_startup_age_conn(connection)
        return mock.Mock(side_effect=probe_device)

    def test_run_doctor_checks_startup_window_survives_a_wall_clock_step_after_boot(self) -> None:
        # v3.3.0 field case: 55 s after boot, with the clock stepped a day by
        # sntpd, ps said the manager was 86577 s old; the startup window was
        # skipped and native NBNS still starting failed doctor. The monotonic
        # start keeps doctor waiting through the window. A manager that is old
        # on that clock, or that has no start (an older release), gets only
        # the usual retries.
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")
        # This computer's query timing out is the device's NBNS, not counted as a failure here.
        nbns_failures = {"discovery native NBNS is not ready"}
        cases = (
            ("stepped", "role=manager started=5", "60000", [10] * 12 + [5], 55.0),
            ("old", "role=manager started=5", "4000000", [10, 15], 3995.0),
            ("older release", "role=manager", "60000", [10, 15], None),
        )
        for name, title, now_ms, mdns_sleeps, age in cases:
            with self.subTest(name):
                debug_fields: dict[str, object] = {}
                output = f"ps=  142 1 142 S 0 - 1-00:02:57 service service: {title}\nnow_ms={now_ms}\n"
                run, sleeps = self._run_doctor_nbns(
                    mock.Mock(return_value=not_ready),
                    mock.Mock(side_effect=[self._nbns_query_timeout()] * 3),
                    debug_fields=debug_fields,
                    startup_age_mock=self._device_startup_age(output),
                )

                self.assertEqual(sleeps[:len(mdns_sleeps)], mdns_sleeps)
                self.assertTrue(run.fatal)
                failures = [result for result in run.results if result.status == "FAIL"]
                self.assertEqual({result.message for result in failures}, nbns_failures)
                startup = debug_fields["manager_startup_age"]
                self.assertEqual(startup["seconds_ago"], age)
                # The clock is read whether or not the title has a start.
                self.assertEqual(startup["now_monotonic_ms"], int(now_ms))
                self.assertEqual(startup["started_monotonic_s"], 5 if age is not None else None)

    def test_run_doctor_checks_reports_query_timeout_at_once_when_native_nbns_was_not_probed(self) -> None:
        nbns_mock = mock.Mock(return_value=self._nbns_query_timeout())

        run, sleeps = self._run_doctor_nbns(mock.Mock(return_value=mock.Mock(ready=True, detail="ok")), nbns_mock)

        self.assertEqual(sleeps, [])
        nbns_mock.assert_called_once()

    # The field case: a Mac on 192.168.24.0/24 querying a device on 192.168.28.0/24.
    OFF_SUBNET_DEVICE_PROBE = DeviceIpv4SubnetsProbeResult(
        (DeviceIpv4Entry("bridge0", "192.168.28.229", "255.255.255.0", "192.168.28.255"),)
    )

    def _nbns_ready_probe(self) -> ReadinessProbeResult:
        return self._native_nbns_probe("pass", "Apple wcifsnd is ready on UDP 137 and 138")

    def test_run_doctor_checks_skips_nbns_timeout_from_off_subnet_client(self) -> None:
        debug_fields: dict[str, object] = {}
        device_probe = mock.Mock(return_value=self.OFF_SUBNET_DEVICE_PROBE)
        socket_debug = mock.Mock(return_value="sockets")

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=self._nbns_query_timeout()),
            client_source="192.168.24.102",
            device_probe_mock=device_probe,
            socket_debug_mock=socket_debug,
            debug_fields=debug_fields,
        )

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [])
        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "SKIP")
        self.assertEqual(
            nbns_result.message,
            "NBNS query for 'TimeCapsule' got no answer; this computer (192.168.24.102) "
            "is outside the device's subnet 192.168.28.0/24",
        )
        self.assertEqual(nbns_result.details["code"], NBNS_OFF_SUBNET_CODE)
        self.assertEqual(nbns_result.details["device_subnets"], ["192.168.28.0/24"])
        device_probe.assert_called_once()
        self.assertEqual(debug_fields["nbns_subnet"], {
            "client_source": "192.168.24.102",
            "device_subnets": ["192.168.28.0/24"],
            "result": "timeout",
            "outcome": "off_subnet",
            "detail": None,
        })
        # A skipped check is not a failure, so no socket diagnostics are read.
        socket_debug.assert_not_called()
        self.assertNotIn("remote_service_sockets", debug_fields)

    @staticmethod
    def _nbns_negative_response() -> CheckResult:
        return CheckResult("FAIL", "NBNS query for 'TimeCapsule' returned a negative response (rcode 3)",
                           {"code": NBNS_NEGATIVE_RESPONSE_CODE, "rcode": 3})

    def test_run_doctor_checks_skips_nbns_refusal_from_off_subnet_client(self) -> None:
        debug_fields: dict[str, object] = {}

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=self._nbns_negative_response()),
            client_source="192.168.24.102",
            device_probe_mock=mock.Mock(return_value=self.OFF_SUBNET_DEVICE_PROBE),
            debug_fields=debug_fields,
        )

        self.assertFalse(run.fatal)
        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "SKIP")
        self.assertEqual(
            nbns_result.message,
            "NBNS query for 'TimeCapsule' was refused (rcode 3); this computer (192.168.24.102) "
            "is outside the device's subnet 192.168.28.0/24",
        )
        self.assertEqual(nbns_result.details["result"], "negative_response")
        self.assertEqual(debug_fields["nbns_subnet"]["result"], "negative_response")
        self.assertEqual(debug_fields["nbns_subnet"]["outcome"], "off_subnet")

    def test_run_doctor_checks_fails_nbns_refusal_from_same_subnet_client(self) -> None:
        debug_fields: dict[str, object] = {}

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=self._nbns_negative_response()),
            debug_fields=debug_fields,
        )

        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "FAIL")
        self.assertEqual(nbns_result.message, "NBNS query for 'TimeCapsule' returned a negative response (rcode 3)")
        self.assertEqual(debug_fields["nbns_subnet"]["result"], "negative_response")
        self.assertEqual(debug_fields["nbns_subnet"]["outcome"], "on_subnet")

    def test_run_doctor_checks_does_not_retry_an_nbns_refusal_during_startup(self) -> None:
        # The startup retry waits for a name to be registered; a refusal is an answer.
        starting = self._native_nbns_probe("fail", "discovery native NBNS is still starting")
        nbns = mock.Mock(return_value=self._nbns_negative_response())

        self._run_doctor_nbns(
            mock.Mock(return_value=starting),
            nbns,
            client_source="192.168.24.102",
            device_probe_mock=mock.Mock(return_value=self.OFF_SUBNET_DEVICE_PROBE),
        )

        nbns.assert_called_once()

    def test_run_doctor_checks_lists_every_device_subnet_when_client_is_off_all_of_them(self) -> None:
        router = DeviceIpv4SubnetsProbeResult((
            DeviceIpv4Entry("bcmeth1", "203.0.113.7", "255.255.255.0", "203.0.113.255"),
            DeviceIpv4Entry("bridge0", "10.0.1.1", "255.255.255.0", "10.0.1.255"),
        ))

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=self._nbns_query_timeout()),
            client_source="192.168.24.102",
            device_probe_mock=mock.Mock(return_value=router),
        )

        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "SKIP")
        self.assertTrue(nbns_result.message.endswith("outside the device's subnets 203.0.113.0/24, 10.0.1.0/24"))

    def test_run_doctor_checks_fails_nbns_timeout_from_same_subnet_client(self) -> None:
        debug_fields: dict[str, object] = {}
        device_probe = mock.Mock(return_value=SAME_SUBNET_DEVICE_PROBE)
        socket_debug = mock.Mock(return_value="sockets")

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=self._nbns_query_timeout()),
            device_probe_mock=device_probe,
            socket_debug_mock=socket_debug,
            debug_fields=debug_fields,
        )

        self.assertTrue(run.fatal)
        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "FAIL")
        self.assertEqual(nbns_result.details["code"], NBNS_QUERY_TIMEOUT_CODE)
        device_probe.assert_called_once()
        self.assertEqual(debug_fields["nbns_subnet"]["outcome"], "on_subnet")
        self.assertEqual(debug_fields["nbns_subnet"]["client_source"], "10.0.0.50")
        socket_debug.assert_called_once()
        self.assertEqual(debug_fields["remote_service_sockets"], "sockets")

    def test_run_doctor_checks_fails_nbns_timeout_when_device_subnets_are_unknown(self) -> None:
        for probe in (
            mock.Mock(return_value=DeviceIpv4SubnetsProbeResult(error="ifconfig timed out")),
            mock.Mock(side_effect=SshError("connection reset")),
        ):
            with self.subTest(probe=probe):
                debug_fields: dict[str, object] = {}

                run, _ = self._run_doctor_nbns(
                    mock.Mock(return_value=self._nbns_ready_probe()),
                    mock.Mock(return_value=self._nbns_query_timeout()),
                    client_source="192.168.24.102",
                    device_probe_mock=probe,
                    debug_fields=debug_fields,
                )

                self.assertTrue(run.fatal)
                nbns_result = next(result for result in run.results if "NBNS query" in result.message)
                self.assertEqual(nbns_result.status, "FAIL")
                self.assertEqual(debug_fields["nbns_subnet"]["outcome"], "unknown")
                self.assertTrue(debug_fields["nbns_subnet"]["detail"])

    def test_run_doctor_checks_fails_nbns_timeout_without_a_client_source(self) -> None:
        debug_fields: dict[str, object] = {}
        device_probe = mock.Mock(return_value=self.OFF_SUBNET_DEVICE_PROBE)

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=self._nbns_query_timeout()),
            client_source=None,
            device_probe_mock=device_probe,
            debug_fields=debug_fields,
        )

        self.assertTrue(run.fatal)
        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "FAIL")
        # ifconfig ran once, for device_ipv4; without a source address it
        # still cannot place this computer on or off the device's subnet.
        device_probe.assert_called_once()
        self.assertEqual(debug_fields["nbns_subnet"]["outcome"], "unknown")

    def test_run_doctor_checks_ignores_a_route_without_a_source_address(self) -> None:
        debug_fields: dict[str, object] = {}
        device_probe = mock.Mock(return_value=self.OFF_SUBNET_DEVICE_PROBE)

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep"):
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_port=CheckResult("PASS", "SMB reachable at 10.0.0.2:445"),
                xattr_result=CheckResult("PASS", "xattr ok"),
                read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
                skip_bonjour=True,
                skip_smb=True,
                debug_fields=debug_fields,
                extra_patches={
                    "timecapsulesmb.checks.doctor_steps.select_route_to_address": mock.Mock(
                        return_value=RouteSelection("available", source=None)
                    ),
                    "timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn": mock.Mock(
                        return_value=self._nbns_ready_probe()
                    ),
                    "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": mock.Mock(
                        return_value=self._nbns_query_timeout()
                    ),
                    "timecapsulesmb.checks.doctor_steps.probe_device_networks_conn": device_networks_probe(device_probe),
                    "timecapsulesmb.checks.doctor_debug.read_remote_service_socket_diagnostics_conn": mock.Mock(return_value=""),
                },
            )

        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "FAIL")
        # ifconfig ran once, for device_ipv4; without a source address it
        # still cannot place this computer on or off the device's subnet.
        device_probe.assert_called_once()
        self.assertEqual(debug_fields["nbns_subnet"]["outcome"], "unknown")
        self.assertEqual(debug_fields["smb_connectivity"]["routes"]["10.0.0.2"]["state"], "available")

    def test_run_doctor_checks_does_not_probe_device_subnets_unless_nbns_timed_out(self) -> None:
        cases = (
            (CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2"), "PASS", False),
            (CheckResult("FAIL", "NBNS query for 'TimeCapsule' resolved to 10.0.0.9, expected 10.0.0.2"), "FAIL", True),
        )
        for query_result, status, sockets_read in cases:
            with self.subTest(status=status):
                debug_fields: dict[str, object] = {}
                device_probe = mock.Mock(return_value=self.OFF_SUBNET_DEVICE_PROBE)
                socket_debug = mock.Mock(return_value="sockets")

                run, _ = self._run_doctor_nbns(
                    mock.Mock(return_value=self._nbns_ready_probe()),
                    mock.Mock(return_value=query_result),
                    client_source="192.168.24.102",
                    device_probe_mock=device_probe,
                    socket_debug_mock=socket_debug,
                    debug_fields=debug_fields,
                )

                nbns_result = next(result for result in run.results if "NBNS query" in result.message)
                self.assertEqual(nbns_result.status, status)
                # ifconfig runs once for telemetry's device_ipv4; only a
                # timeout turns it into a subnet verdict.
                device_probe.assert_called_once()
                self.assertIn("ifconfig", debug_fields["device_ipv4"])
                self.assertNotIn("nbns_subnet", debug_fields)
                self.assertEqual(socket_debug.called, sockets_read)

    def test_run_doctor_checks_records_device_ipv4_kinds_from_ifconfig_and_the_plan(self) -> None:
        debug_fields: dict[str, object] = {}
        ifconfig = DeviceNetworksProbeResult(
            SAME_SUBNET_DEVICE_PROBE.entries,
            ("10.0.0.0/24",),
            interfaces=(DeviceInterfaceIpv4("bridge0", "0xffffe043", ("private", "link_local")),
                        DeviceInterfaceIpv4("mgi1", "0xe843", ("public",))),
        )
        ready = self._nbns_ready_probe()
        mdns = ReadinessProbeResult(ready.ready, ready.detail, ready.steps,
                                    link_plan=_parse_link_plan(router_plan(wan_ipv4="203.0.113.7")))

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=mdns),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            device_probe_mock=mock.Mock(return_value=ifconfig),
            debug_fields=debug_fields,
        )

        self.assertFalse(run.fatal)
        self.assertEqual(debug_fields["device_ipv4"], {
            "plan": {"bridge0": ["private", "link_local"]},
            "ifconfig": {
                "bridge0": {"flags": "0xffffe043", "kinds": ["private", "link_local"]},
                "mgi1": {"flags": "0xe843", "kinds": ["public"]},
            },
        })
        serialized = json.dumps(debug_fields["device_ipv4"])
        for address in ("10.0.1.1", "169.254", "203.0.113", "10.0.0.2"):
            self.assertNotIn(address, serialized)

    def test_run_doctor_checks_records_the_ifconfig_error_in_device_ipv4(self) -> None:
        debug_fields: dict[str, object] = {}

        self._run_doctor_nbns(
            mock.Mock(return_value=self._nbns_ready_probe()),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            device_probe_mock=mock.Mock(return_value=DeviceNetworksProbeResult(error="ifconfig timed out")),
            debug_fields=debug_fields,
        )

        # The readiness probe here carries no link plan, so only ifconfig reports.
        self.assertEqual(debug_fields["device_ipv4"], {"ifconfig": {"error": "ifconfig timed out"}})

    def test_run_doctor_checks_skips_nbns_on_a_device_whose_wcifsnd_has_no_address(self) -> None:
        # A Mac cabled to a Time Capsule with no DHCP server:
        # bridge0 holds 0.0.0.0 beside 169.254, so discovery runs no wcifsnd.
        debug_fields: dict[str, object] = {}
        no_lease_plan = router_plan().replace("mode=nat", "mode=bridge").replace(
            "addr: link=9 family=inet addr=10.0.1.1 prefix=24", "addr: link=9 family=inet addr=0.0.0.0 prefix=0")
        mdns = ReadinessProbeResult(
            ready=True,
            detail="managed mDNS registrant active",
            steps=(
                ProbeStepResult("mdns_process", "pass", "discovery process is running"),
                ProbeStepResult("native_nbns", "pass", NATIVE_NBNS_OFF_DETAIL),
            ),
            link_plan=_parse_link_plan(no_lease_plan),
            nbns_state="none",
        )
        ifconfig = DeviceNetworksProbeResult(
            interfaces=(DeviceInterfaceIpv4("bridge0", "0xffffe043", ("zero", "link_local")),),
        )
        nbns = mock.Mock(return_value=self._nbns_query_timeout())

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=mdns), nbns, device_probe_mock=mock.Mock(return_value=ifconfig),
            debug_fields=debug_fields,
        )

        self.assertFalse(run.fatal, [(r.status, r.message) for r in run.results if r.status == "FAIL"])
        nbns.assert_not_called()
        native = next(result for result in run.results if result.message == NATIVE_NBNS_OFF_DETAIL)
        self.assertEqual(native.status, "PASS")
        skip = next(result for result in run.results if result.message.startswith("NBNS check skipped"))
        self.assertEqual((skip.status, skip.details.get("code")), ("SKIP", NBNS_NOT_SERVED_CODE))
        self.assertEqual(debug_fields["device_ipv4"], {
            "plan": {"bridge0": ["zero", "link_local"]},
            "native_nbns": "none",
            "ifconfig": {"bridge0": {"flags": "0xffffe043", "kinds": ["zero", "link_local"]}},
        })

    def test_run_doctor_checks_queries_nbns_only_when_the_device_registers_a_name(self) -> None:
        # A passing native check that registers nothing (diskless, or a plan
        # that gives NBNS no link yet) skips the query; only "ready" asks.
        cases = (
            ("disabled", "native NBNS is disabled", False),
            ("waiting", "native NBNS is waiting", False),
            ("none", NATIVE_NBNS_OFF_DETAIL, False),
            ("ready", "Apple wcifsnd is ready on UDP 137 and 138", True),
        )
        for state, detail, queried in cases:
            with self.subTest(state=state):
                ready = self._native_nbns_probe("pass", detail)
                mdns = ReadinessProbeResult(ready.ready, ready.detail, ready.steps, nbns_state=state)
                nbns = mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2"))

                run, _ = self._run_doctor_nbns(mock.Mock(return_value=mdns), nbns)

                self.assertFalse(run.fatal)
                self.assertEqual(nbns.called, queried)
                if not queried:
                    skip = next(result for result in run.results if result.message.startswith("NBNS check skipped"))
                    self.assertEqual((skip.status, skip.details.get("code")), ("SKIP", NBNS_NOT_SERVED_CODE))

    def test_run_doctor_checks_waits_for_the_manager_to_stop_a_foreign_wcifsnd(self) -> None:
        foreign = self._native_nbns_probe("fail", FOREIGN_WCIFSND_RUNNING)
        ready = self._native_nbns_probe("pass", "Apple wcifsnd is ready on UDP 137 and 138")
        nbns = mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2"))

        # The manager stops it within seconds; one that ignores SIGTERM lasts
        # until the SIGKILL 10 s later, inside the two short retries.
        run, sleeps = self._run_doctor_nbns(mock.Mock(side_effect=[foreign, foreign, ready]), nbns)

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [10, 15])
        self.assertFalse(any(result.message == FOREIGN_WCIFSND_RUNNING for result in run.results))

    def test_run_doctor_checks_waits_for_registration_after_a_foreign_wcifsnd_is_stopped(self) -> None:
        foreign = self._native_nbns_probe("fail", FOREIGN_WCIFSND_RUNNING)
        starting = self._native_nbns_probe("fail", NATIVE_NBNS_STILL_STARTING)
        ready = self._native_nbns_probe("pass", "Apple wcifsnd is ready on UDP 137 and 138")
        nbns = mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2"))

        # Once the other daemon is gone, discovery registers again; that can
        # take its 30 s first-reply wait, so the longer retries still apply.
        run, sleeps = self._run_doctor_nbns(
            mock.Mock(side_effect=[foreign, foreign, starting, starting, ready]), nbns)

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [10, 15, 20, 25])

    def test_run_doctor_checks_fails_a_foreign_wcifsnd_the_manager_never_stops(self) -> None:
        foreign = self._native_nbns_probe("fail", FOREIGN_WCIFSND_RUNNING)

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(return_value=foreign),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
        )

        # A foreign wcifsnd that outlives the manager's SIGKILL is not going
        # away: doctor fails after the short retries instead of waiting longer.
        self.assertEqual(sleeps, [10, 15])
        self.assertTrue(run.fatal)
        self.assertEqual([result.message for result in run.results if result.status == "FAIL"], [FOREIGN_WCIFSND_RUNNING])

    def test_run_doctor_checks_startup_wait_polls_while_a_foreign_wcifsnd_runs(self) -> None:
        foreign = self._native_nbns_probe("fail", FOREIGN_WCIFSND_RUNNING)
        ready = self._native_nbns_probe("pass", "Apple wcifsnd is ready on UDP 137 and 138")
        debug_fields: dict[str, object] = {}

        run, sleeps = self._run_doctor_nbns(
            mock.Mock(side_effect=[foreign, foreign, ready]),
            mock.Mock(return_value=CheckResult("PASS", "NBNS query for 'TimeCapsule' resolved to 10.0.0.2")),
            startup_age=30.0, debug_fields=debug_fields,
        )

        self.assertFalse(run.fatal)
        self.assertEqual(sleeps, [10, 10])
        self.assertEqual(debug_fields["startup_wait"]["outcome"], "ready")

    def test_run_doctor_checks_skips_off_subnet_timeout_after_native_nbns_retries(self) -> None:
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")
        nbns_mock = mock.Mock(side_effect=[self._nbns_query_timeout()] * 3)
        device_probe = mock.Mock(return_value=self.OFF_SUBNET_DEVICE_PROBE)

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=not_ready),
            nbns_mock,
            client_source="192.168.24.102",
            device_probe_mock=device_probe,
        )

        # The query keeps its retries; the device is probed once, after the last.
        self.assertEqual(nbns_mock.call_count, 3)
        device_probe.assert_called_once()
        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "SKIP")
        # The device-side readiness failure still fails the run.
        self.assertTrue(run.fatal)
        self.assertEqual(
            [result.message for result in run.results if result.status == "FAIL"],
            ["discovery native NBNS is not ready"],
        )

    def test_run_doctor_checks_keeps_off_subnet_skip_out_of_startup_failures(self) -> None:
        not_ready = self._native_nbns_probe("fail", "discovery native NBNS is not ready")

        run, _ = self._run_doctor_nbns(
            mock.Mock(return_value=not_ready),
            mock.Mock(side_effect=[self._nbns_query_timeout()] * 3),
            startup_age=41.0,
            client_source="192.168.24.102",
            device_probe_mock=mock.Mock(return_value=self.OFF_SUBNET_DEVICE_PROBE),
        )

        # NBNS outlasted the startup window, so it is the only failure; this
        # computer's off-subnet query is neither a failure nor folded into it.
        failures = [result for result in run.results if result.status == "FAIL"]
        self.assertEqual([result.message for result in failures], ["discovery native NBNS is not ready"])
        nbns_result = next(result for result in run.results if "NBNS query" in result.message)
        self.assertEqual(nbns_result.status, "SKIP")

    def test_run_doctor_checks_exhausts_transient_mdns_process_retries(self) -> None:
        mdns_probe = mock.Mock(
            ready=False,
            detail="discovery process is not running",
            lines=("FAIL:discovery process is not running",),
        )
        mdns_mock = mock.Mock(return_value=mdns_probe)

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                skip_bonjour=True,
                skip_smb=True,
                extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn": mdns_mock},
            )

        self.assertTrue(run.fatal)
        self.assertEqual(mdns_mock.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [10, 15])
        self.assertTrue(any(result.status == "FAIL" and result.message == "discovery process is not running" for result in run.results))

    def test_run_doctor_checks_does_not_retry_structural_mdns_failure_mixed_with_transient_failure(self) -> None:
        mdns_probe = mock.Mock(
            ready=False,
            detail="native service binary missing at /mnt/Flash/service; discovery process is not running",
            lines=(
                "FAIL:native service binary missing at /mnt/Flash/service",
                "FAIL:discovery process is not running",
            ),
        )
        mdns_mock = mock.Mock(return_value=mdns_probe)

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                skip_bonjour=True,
                skip_smb=True,
                extra_patches={"timecapsulesmb.checks.doctor_steps.probe_managed_mdns_conn": mdns_mock},
            )

        self.assertTrue(run.fatal)
        mdns_mock.assert_called_once()
        sleep_mock.assert_not_called()

    def test_run_doctor_checks_reports_supported_device_compatibility(self) -> None:
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
        )
        self.assertFalse(run.fatal)
        self.assertTrue(any(result.status == "PASS" and "Detected supported device: NetBSD 6.0" in result.message for result in run.results))

    def test_run_doctor_checks_reports_unsupported_device_compatibility(self) -> None:
        probe_state = mock.Mock(
            probe_result=mock.Mock(
                ssh_authenticated=True,
                error=None,
                os_name="NetBSD",
                os_release="6.0",
                arch="earmv4",
                elf_endianness="unknown",
            ),
            compatibility=DeviceCompatibility(
                os_name="NetBSD",
                os_release="6.0",
                arch="earmv4",
                elf_endianness="unknown",
                payload_family=None,
                device_generation="unknown",
                supported=False,
                reason_code="unsupported_netbsd6_endianness",
            ),
        )
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_connection_state": mock.Mock(return_value=probe_state)},
        )
        self.assertTrue(run.fatal)
        self.assertTrue(any(result.status == "FAIL" and "unknown-endian" in result.message for result in run.results))

    def test_run_doctor_checks_finds_bonjour_records_by_the_mac_ssh_reached(self) -> None:
        probe_state = ProbedDeviceState(
            probe_result=ProbeResult(ssh_status=SshAccessStatus.OPEN_AUTHENTICATED, error=None, os_name="NetBSD",
                                     os_release="6.0", arch="earmv4", elf_endianness="little",
                                     airport_mac="02:00:00:00:00:10"),
            compatibility=DeviceCompatibility(os_name="NetBSD", os_release="6.0", arch="earmv4",
                                              elf_endianness="little", payload_family="netbsd6_samba4",
                                              device_generation="gen5", supported=True,
                                              reason_code="supported_netbsd6"),
        )
        bonjour = mock.Mock(wraps=_add_bonjour_results)
        self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_connection_state": mock.Mock(return_value=probe_state),
                           "timecapsulesmb.checks.doctor._add_bonjour_results": bonjour},
        )
        self.assertEqual(bonjour.call_args.kwargs["airport_mac"], "02:00:00:00:00:10")

    def test_run_doctor_checks_fails_airport_express_on_processor(self) -> None:
        probe_result = ProbeResult(
            ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
            error=None,
            os_name="NetBSD",
            os_release="4.0_STABLE",
            arch="ar7240",
            elf_endianness="big",
        )
        probe_state = ProbedDeviceState(
            probe_result=probe_result,
            compatibility=compatibility_from_probe_result(probe_result),
        )
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            extra_patches={"timecapsulesmb.checks.doctor_steps.probe_connection_state": mock.Mock(return_value=probe_state)},
        )
        self.assertTrue(run.fatal)
        self.assertTrue(any(
            result.status == "FAIL" and "ar7240 processor" in result.message and "AirPort Express" in result.message
            for result in run.results
        ))

    def test_run_doctor_checks_reports_each_result_in_the_section_it_was_measured_in(self) -> None:
        run = self.run_doctor_with_mocks(
            local_tools=[CheckResult("PASS", "found local tool ssh")],
            ssh_login=CheckResult("PASS", "ssh ok"),
            smb_port=CheckResult("PASS", "445 ok"),
            smb_instance=[CheckResult("PASS", "instance ok")],
            smb_file_ops=[CheckResult("PASS", "file ops ok")],
            real_device_smb=True,
            device_reading=acp_reading(True),
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            # A fresh result per listing: the device's and this computer's.
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing":
                    mock.Mock(side_effect=lambda *_args, **_kwargs: self.smb_listing_result()),
            },
        )
        domains = {result.message: result.domain for result in run.results}
        # This computer: its tools and config, its SSH login, the saved
        # password read over ACP, and everything it sees over the network.
        for message in ("found local tool ssh", "ssh ok", "the saved password is the AirPort admin password",
                        "Bonjour IPv4: instance ok", "SMB IPv4 reachable at 10.0.0.2:445"):
            self.assertEqual(domains.get(message), "computer", message)
        # The device: measured over SSH, its own SMB check included.
        self.assertEqual(domains["file ops ok"], "device")
        self.assertTrue(any(result.domain == "device" and "managed smbd" in result.message for result in run.results))
        self.assertTrue(all(result.domain in ("computer", "device") for result in run.results))
        # This computer's own setup, the device, then this computer's view of
        # the device over the network: each section once.
        sections = [result.domain for result in run.results]
        changes = [section for index, section in enumerate(sections) if index == 0 or section != sections[index - 1]]
        self.assertEqual(changes, ["computer", "device", "computer"])

    def test_run_doctor_checks_reports_the_device_as_not_checked_when_ssh_login_fails(self) -> None:
        run = self.run_doctor_with_mocks(
            ssh_login=CheckResult("FAIL", "ssh down", {"code": "ssh_unreachable"}),
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[],
            skip_bonjour=True,
        )
        device_results = [result for result in run.results if result.domain == "device"]
        self.assertEqual(
            [(result.status, result.details.get("code")) for result in device_results],
            [("SKIP", "device_not_checked")],
        )
        run.mocks.device_smb.assert_not_called()
        report = doctor_report(run.results)
        # Nothing ran on the device: not checked, not failed.
        self.assertEqual(report["sections"]["device"]["status"], "not_checked")
        self.assertEqual(report["sections"]["computer"]["fail_codes"], ["ssh_unreachable"])
        self.assertEqual(report["status"], "fail")

    def test_run_doctor_checks_ssh_rejecting_the_airport_password_says_it_is_not_applied(self) -> None:
        # SSH rejects a password the AirPort service accepts: the device may
        # not have applied it yet, as every command says. Rejected by both, or
        # no password to ask about, keeps SSH's own verdict; this run's own
        # read at the address is the one asked.
        rejected = CheckResult("FAIL", "SSH rejected the password", {"code": "ssh_auth_rejected"})
        cases = (
            ("accepted", acp_password_answer(True), None, None, "ssh_password_not_applied", 1),
            ("rejected", acp_password_answer(False), None, None, "ssh_auth_rejected", 1),
            ("own reading", acp_password_answer(False), acp_reading(True), None, "ssh_password_not_applied", 0),
            ("key only", acp_password_answer(True), None, SshConnection("root@10.0.0.2", "", "-o foo"),
             "ssh_auth_rejected", 0),
        )
        ssh_codes = ("ssh_auth_rejected", "ssh_password_not_applied")
        for name, compare, reading, connection, code, reads in cases:
            with self.subTest(name):
                with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
                    run = self.run_doctor_with_mocks(
                        ssh_login=rejected, device_reading=reading, connection=connection,
                        smb_listing=self.smb_listing_result(), smb_file_ops=[], skip_bonjour=True,
                    )
                [ssh] = [result for result in run.results if result.details.get("code") in ssh_codes]
                self.assertEqual((ssh.status, ssh.details["code"]), ("FAIL", code))
                self.assertEqual(compare.call_count, reads)
                if code == "ssh_password_not_applied":
                    self.assertIn("may not have applied its current password, try restarting the device "
                                  "(SSH rejected the password)", ssh.message)
                self.assertEqual(doctor_report(run.results)["sections"]["computer"]["fail_codes"], [code])

    def test_run_doctor_checks_ssh_rejecting_a_non_root_user_names_it_without_asking_acp(self) -> None:
        # The AirPort service ignores the SSH user: its answer says nothing of
        # an admin@ login, so it is not asked, and the FAIL names the user and
        # the root address instead of a restart.
        rejected = CheckResult("FAIL", "SSH rejected the password", {"code": "ssh_auth_rejected"})
        compare = acp_password_answer(True)
        with mock.patch("timecapsulesmb.device.probe.read_airport_acp", compare):
            run = self.run_doctor_with_mocks(
                ssh_login=rejected, connection=SshConnection("admin@10.0.0.2", "pw", "-o foo"),
                smb_listing=self.smb_listing_result(), smb_file_ops=[], skip_bonjour=True,
            )
        compare.assert_not_called()
        [ssh] = [result for result in run.results if result.details.get("code") == "ssh_auth_rejected"]
        self.assertEqual(ssh.status, "FAIL")
        self.assertIn("for user admin", ssh.message)
        self.assertIn("change the address to root@10.0.0.2 (SSH rejected the password)", ssh.message)
        self.assertNotIn("restart", ssh.message)

    def test_run_doctor_checks_skip_ssh_reports_no_device_section(self) -> None:
        # Skipping SSH is the user's choice, not a failure to report.
        run = self.run_doctor_with_mocks(skip_ssh=True, skip_bonjour=True, smb_listing=self.smb_listing_result(), smb_file_ops=[])
        self.assertFalse(any(result.domain == "device" for result in run.results))

    def test_run_doctor_checks_reports_the_apps_local_network_permission(self) -> None:
        cases = {
            "allowed": ("PASS", None),
            "denied": ("FAIL", "local_network_denied"),
            "unknown": ("INFO", None),
        }
        for permission, (status, code) in cases.items():
            with self.subTest(permission=permission):
                run = self.run_doctor_with_mocks(
                    local_network_permission=permission, skip_ssh=True, skip_bonjour=True, skip_smb=True,
                )
                result = next(result for result in run.results
                              if "Local Network permission" in result.message or "local network" in result.message)
                self.assertEqual((result.status, result.details.get("code"), result.domain), (status, code, "computer"))
                if permission == "allowed":
                    # Only what the app's Bonjour check saw: macOS can still
                    # refuse this program's own connections (4c5c2a9b).
                    self.assertEqual(result.message, "macOS lets TimeCapsuleSMB browse the local network")
                self.assertEqual(run.fatal, status == "FAIL")
        # The CLI has no such permission and says nothing about it.
        run = self.run_doctor_with_mocks(skip_ssh=True, skip_bonjour=True, skip_smb=True)
        self.assertFalse(any("Local Network permission" in result.message for result in run.results))

    def test_run_doctor_checks_reports_local_network_permission_even_without_a_config(self) -> None:
        run = self.run_doctor_with_mocks(exists=False, local_network_permission="denied")
        self.assertTrue(any(result.details.get("code") == "local_network_denied" for result in run.results))

    def test_run_doctor_checks_reports_this_macs_nsmb_conf_in_the_computer_section(self) -> None:
        nsmb_fail = CheckResult("FAIL", "/etc/nsmb.conf sets protocol_vers_map=2", {"code": "mac_smb3_disabled"})
        summary = {"global": {"present": True, "sections": [{"kind": "default", "protocol_vers_map": "2"}]}}
        for exists in (True, False):
            with self.subTest(config_exists=exists):
                debug_fields: dict[str, object] = {}
                run = self.run_doctor_with_mocks(
                    exists=exists,
                    skip_ssh=True,
                    skip_bonjour=True,
                    skip_smb=True,
                    debug_fields=debug_fields,
                    extra_patches={
                        "timecapsulesmb.checks.doctor_steps.check_nsmb_conf": mock.Mock(
                            return_value=([CheckResult(nsmb_fail.status, nsmb_fail.message, nsmb_fail.details)], summary)
                        ),
                    },
                )
                # Reported even before a configuration exists.
                result = next(result for result in run.results if result.details.get("code") == "mac_smb3_disabled")
                self.assertEqual((result.status, result.domain), ("FAIL", "computer"))
                self.assertTrue(run.fatal)
                self.assertEqual(debug_fields["nsmb_conf"], summary)

    def test_check_ssh_login_names_who_a_failure_points_at(self) -> None:
        connection = SshConnection("root@10.0.0.5", "pw", "")
        cases = (
            (SshLocalNetworkFilteredError("filtered"), "local_network_filtered"),
            (SshClientCrashedError(11, platform="darwin"), "local_network_filtered"),
            (SshClientConfigError("ssh too old"), "ssh_client_failed"),
            (SshAuthenticationError("denied"), "ssh_auth_rejected"),
            (SshAlgorithmNegotiationError("no shared key exchange", algorithm="kex", offered=("diffie-hellman-group1-sha1",)),
             "ssh_algorithm_negotiation_failed"),
            (SshNetworkError("timed out"), "ssh_unreachable"),
        )
        for error, code in cases:
            with self.subTest(code=code, error=type(error).__name__):
                # Port 22 answers: the failure is the SSH session's.
                with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=error), \
                        mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=None):
                    result = check_ssh_login(connection)
                self.assertEqual((result.status, result.details["code"]), ("FAIL", code))
        # ssh ran, and the command itself failed on the device.
        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=mock.Mock(returncode=1, stdout="")):
            result = check_ssh_login(connection)
        self.assertEqual(result.details["code"], "ssh_command_failed")

    def test_doctor_sink_counts_a_failure_the_device_explains_against_the_device(self) -> None:
        sink = DoctorSink(on_result=None, debug_fields=None)
        sink.blocked_by_device = _doctor_device_blocks(False, NATIVE_NBNS_READY, None)
        with sink.in_section("computer"):
            sink.add(CheckResult("FAIL", "SMB IPv4 is not reachable at 10.0.0.2:445", {"code": "smb_port_unreachable"}))
            sink.add(CheckResult("FAIL", "no discovered _smb._tcp instance", {"code": "bonjour_instance_not_seen"}))
        sink.add(CheckResult("FAIL", "device failure", {"code": "smb_port_unreachable"}))

        port, bonjour, device = sink.results
        self.assertEqual((port.status, port.details["code"], port.details["blocked_by_device"]),
                         ("SKIP", "smb_port_unreachable", True))
        self.assertTrue(port.message.endswith("; not counted against this computer: Samba is not running on the device (see Device)"))
        # Bonjour registration was not reported down, and device results are never changed.
        self.assertEqual(bonjour.status, "FAIL")
        self.assertEqual(device.status, "FAIL")

    def test_run_doctor_checks_does_not_blame_this_computer_when_samba_is_down_on_the_device(self) -> None:
        refused = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 10.0.0.2: NT_STATUS_CONNECTION_REFUSED",
            {"attempts": []},
        )
        smbd_down = ReadinessProbeResult(
            ready=False,
            detail="managed smbd parent process is not running",
            steps=(
                ProbeStepResult("smbd_config", "pass", "managed runtime smb.conf present"),
                ProbeStepResult("smbd_parent", "fail", "managed smbd parent process is not running"),
            ),
        )
        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep"):
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_listing=refused,
                smbd_probe=smbd_down,
                skip_bonjour=True,
            )

        listing = next(result for result in run.results if result.details.get("code") == "smb_listing_failed")
        self.assertEqual((listing.status, listing.domain), ("SKIP", "computer"))
        self.assertIn("not counted against this computer: Samba is not running on the device", listing.message)
        sections = doctor_report(run.results)["sections"]
        self.assertEqual(sections["device"]["status"], "fail")
        self.assertNotIn("smb_listing_failed", sections["computer"]["fail_codes"])

    def test_a_samba_check_without_an_answer_says_nothing_of_samba(self) -> None:
        # Its own line stays, and the manager's says nothing of Samba either. What this computer finds is then not excused by a
        # Samba that is off, nor the kernel's disk errors by one that serves.
        for failures, serving in (
            ((), True),
            (("managed smbd parent process is not running",), False),
            (("managed smbd readiness probe timed out",), None),
            (("the device's process list could not be read",), None),
            ((device_probe.MANAGER_UNREADABLE,), True),
            ((device_probe.MANAGER_UNREADABLE, "managed smbd parent process is not running"), False),
        ):
            with self.subTest(failures=failures):
                sink = DoctorSink(on_result=None, debug_fields=None)
                probe = ReadinessProbeResult(
                    not failures, "; ".join(failures) or "ready",
                    tuple(ProbeStepResult("smbd", "fail", failure) for failure in failures) or
                    (ProbeStepResult("smbd", "pass", "ready"),))
                answer = doctor_steps_module._doctor_check_managed_smbd(
                    mock.Mock(), mock.Mock(remote_checks_enabled=True), sink, probe, None)
                self.assertIs(answer, serving)
                self.assertEqual([r.message for r in sink.results if r.status == "FAIL"], [*failures])

    def test_doctor_device_blocks_name_only_services_the_device_reported_down(self) -> None:
        self.assertEqual(_doctor_device_blocks(None, None, None), {})
        self.assertEqual(_doctor_device_blocks(True, NATIVE_NBNS_READY, True), {})
        # Off is not down: there is no NBNS failure for the device to explain.
        self.assertEqual(_doctor_device_blocks(True, NATIVE_NBNS_OFF, True), {})
        self.assertEqual(set(_doctor_device_blocks(False, NATIVE_NBNS_NOT_READY, False)), {
            "smb_port_unreachable", "smb_listing_failed", NBNS_QUERY_TIMEOUT_CODE, NBNS_NEGATIVE_RESPONSE_CODE,
            "bonjour_instance_not_seen",
        })

    def test_doctor_report_sections_and_overall_status(self) -> None:
        def report(*results):
            return doctor_report(list(results))

        computer_fail = CheckResult("FAIL", "a", {"code": "smb_port_unreachable"}, domain="computer")
        computer_warn = CheckResult("WARN", "c", {"code": "smb_listing_host_unreachable"}, domain="computer")
        device_pass = CheckResult("PASS", "d", domain="device")
        not_checked = CheckResult("SKIP", "n", {"code": "device_not_checked"}, domain="device")

        both = report(computer_fail, CheckResult(computer_fail.status, "b", computer_fail.details, domain="computer"),
                      computer_warn, device_pass)
        self.assertEqual(both["sections"]["computer"]["fail_codes"], ["smb_port_unreachable"])
        self.assertEqual(both["sections"]["computer"]["warn_codes"], ["smb_listing_host_unreachable"])
        self.assertEqual(both["sections"]["computer"]["counts"], {"PASS": 0, "WARN": 1, "FAIL": 2, "INFO": 0})
        # A healthy device next to a failing computer: the device stays green.
        self.assertEqual(both["sections"]["device"]["status"], "pass")
        self.assertEqual(both["status"], "fail")

        # An untagged result is the device's.
        self.assertEqual(report(CheckResult("FAIL", "u"))["sections"]["device"]["status"], "fail")
        self.assertEqual(report(device_pass, computer_warn)["status"], "warn")
        # SSH skipped: nothing on the device, and that alone is no failure.
        skipped = report(CheckResult("PASS", "tools", domain="computer"))
        self.assertEqual((skipped["sections"]["device"]["status"], skipped["status"]), ("not_checked", "pass"))
        # SSH refused: only the "not checked" note.
        refused = report(CheckResult("FAIL", "ssh", {"code": "ssh_unreachable"}, domain="computer"), not_checked)
        self.assertEqual((refused["sections"]["device"]["status"], refused["status"]), ("not_checked", "fail"))
    def test_check_ssh_login_uses_configured_ssh_transport(self) -> None:
        connection = SshConnection("root@192.168.1.118", "pw", "-o ProxyCommand=jump")
        with mock.patch(
            "timecapsulesmb.checks.connection.probe_ssh_command_conn",
            return_value=mock.Mock(ok=True, detail="ok"),
        ) as probe_mock:
            result = check_ssh_login(connection)
        self.assertEqual(result.status, "PASS")
        probe_mock.assert_called_once_with(
            connection,
            "/bin/echo ok",
            timeout=30,
            expected_stdout_suffix="ok",
        )

    def test_check_ssh_login_reports_friendlier_ssh_transport_error(self) -> None:
        connection = SshConnection("root@192.168.1.118", "pw", "-o LocalForward=127.0.0.1:108:127.0.0.1:108")
        with mock.patch(
            "timecapsulesmb.checks.connection.probe_ssh_command_conn",
            return_value=mock.Mock(ok=False, detail="Connecting to the device failed, SSH error: bind [127.0.0.1]:108: Permission denied"),
        ), mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value=None):
            result = check_ssh_login(connection)
        self.assertEqual(result.status, "FAIL")
        self.assertEqual(
            result.message,
            "Connecting to the device failed, SSH error: bind [127.0.0.1]:108: Permission denied",
        )

    def check_unanswered_ssh(self, ports: dict[int, str | None]):
        connection = SshConnection("root@10.0.0.5", "pw", "")
        connect = mock.Mock(side_effect=lambda _host, port, _timeout: ports[port])
        timed_out = SshCommandTimeout("Timed out waiting for ssh command to finish: /bin/echo ok")
        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=timed_out), \
                mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", connect):
            return check_ssh_login(connection), connect

    def test_an_address_nothing_answers_at_is_unreachable_not_a_slow_command(self) -> None:
        # ssh waits out its connect timeout, so a dead address looked like a
        # command that timed out (telemetry install 079bca09, a device DHCP moved).
        result, connect = self.check_unanswered_ssh({22: "timed out", 5009: "timed out"})

        self.assertEqual(result.status, "FAIL")
        self.assertEqual(result.details["code"], "device_unreachable")
        self.assertEqual(
            result.message,
            "The device is not answering at 10.0.0.5: neither SSH port 22 nor AirPort ACP port 5009 is reachable (timed out).",
        )
        self.assertEqual((result.details["ssh_port_error"], result.details["acp_port_error"]), ("timed out", "timed out"))
        self.assertEqual([call.args[:2] for call in connect.call_args_list], [("10.0.0.5", 22), ("10.0.0.5", 5009)])

    def test_an_address_nothing_answers_at_says_where_this_computer_is(self) -> None:
        # Checkup's line adds whether this computer is on the network it last
        # reached the device on, by the router toward it.
        from timecapsulesmb.checks.network import LocalInterfaceNetwork, NetworkPlace
        from timecapsulesmb.transport.local import Router

        networks = (LocalInterfaceNetwork("en0", "10.0.0.20", ipaddress.ip_network("10.0.0.0/24")),)
        for now, code, words in (
            ("aa:00:00:00:00:01", "device_silent", "on the same network as when it last reached the device"),
            ("aa:00:00:00:00:02", "device_off_network", "on a different network than when it last reached the device"),
        ):
            with self.subTest(code=code):
                connection = SshConnection("root@10.0.0.5", "pw", "")
                timed_out = SshCommandTimeout("Timed out waiting for ssh command to finish: /bin/echo ok")
                place = NetworkPlace(networks, (Router("en0", "10.0.0.1", now),))
                with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=timed_out), \
                        mock.patch("timecapsulesmb.checks.connection.tcp_connect_error", return_value="timed out"), \
                        mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=place):
                    result = check_ssh_login(replace(connection, home=HomeNetwork("aa:00:00:00:00:01")))
                self.assertEqual(result.status, "FAIL")
                self.assertEqual(result.details["code"], code)
                self.assertIn("either SSH port 22 nor AirPort ACP port 5009 is reachable", result.message)
                self.assertIn(words, result.message)
                self.assertEqual(result.details["router_mac_now"], now)

    def test_a_refused_acp_port_is_a_host_that_answers(self) -> None:
        # The device without its services, or another host: not silent.
        result, _connect = self.check_unanswered_ssh({22: "timed out", 5009: "Connection refused"})

        self.assertEqual(result.details["code"], "device_unreachable")
        self.assertIn("Something answers at the device's address", result.message)

    def test_ssh_off_with_acp_answering_says_so(self) -> None:
        result, _connect = self.check_unanswered_ssh({22: "Connection refused", 5009: None})

        self.assertEqual(result.details["code"], "ssh_disabled")
        self.assertEqual(result.message, "SSH is turned off on 10.0.0.5: AirPort ACP answers on port 5009, but SSH port 22 is closed.")

    def test_an_answering_ssh_port_keeps_the_session_failure(self) -> None:
        result, connect = self.check_unanswered_ssh({22: None, 5009: None})

        self.assertEqual(result.details["code"], "ssh_unreachable")
        self.assertIn("Timed out waiting for ssh command to finish", result.message)
        connect.assert_called_once()

    def test_acp_silent_while_ssh_refuses_says_acpd_is_stuck(self) -> None:
        # The device is up (port 22 refuses at once) and ACPd's port drops
        # every connect: only unplugging the device clears it.
        cases = {
            "one address": ({22: "Connection refused", 5009: "timed out"}, "timed out"),
            # IPv6 has no route; IPv4 answers: each address counts on its own.
            "two addresses": (
                {22: "timed out; Connection refused", 5009: "timed out; [Errno 65] No route to host"},
                "timed out; [Errno 65] No route to host",
            ),
        }
        for case, (ports, acp_error) in cases.items():
            with self.subTest(case=case):
                result, connect = self.check_unanswered_ssh(ports)

                self.assertEqual(result.status, "FAIL")
                # The ACPd step's own code: that step needs SSH and does not run.
                self.assertEqual(result.details["code"], "apple_acpd_broken")
                self.assertEqual(result.details["acpd_problem"], "acp_port_unanswered")
                self.assertEqual(
                    result.message,
                    # The firmware bug is ACPd's silence; the ports' answers follow as facts.
                    "Apple ACPd is broken: the AirPort service does not answer the network, a bug in Apple's firmware. "
                    f"AirPort ACP port 5009 does not answer at 10.0.0.5 ({acp_error}), while SSH port 22 refused a "
                    "connection. Unplug the device, wait 10 seconds, plug it back in and wait 2 minutes, then check again",
                )
                self.assertEqual((result.details["ssh_port_error"], result.details["acp_port_error"]), (ports[22], acp_error))
                # An unplug needs it seen twice, on both ports.
                # The login's own look comes first, and its refusal is asked for again.
                self.assertEqual([call.args[1] for call in connect.call_args_list[:3]], [22, 22, 5009])
                self.assertEqual(sorted(call.args[1] for call in connect.call_args_list[3:]), [22, 5009])

    def test_a_password_or_filter_failure_does_not_probe_the_ports(self) -> None:
        connection = SshConnection("root@10.0.0.5", "pw", "")
        for error in (SshAuthenticationError("denied"), SshLocalNetworkFilteredError("filtered")):
            with self.subTest(error=type(error).__name__):
                with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=error), \
                        mock.patch("timecapsulesmb.checks.connection.tcp_connect_error") as connect:
                    check_ssh_login(connection)
                connect.assert_not_called()

    def test_check_ssh_login_reports_a_connection_this_mac_dropped_as_it_is(self) -> None:
        connection = SshConnection("root@10.0.0.5", "pw", "")
        # The real classifier, so the wording is this platform's, as doctor's is.
        dropped = parse_ssh_client_diagnostics("ssh: connect to host 10.0.0.5 port 22: Bad file descriptor\n").error
        self.assertIsInstance(dropped, SshLocalNetworkFilteredError)
        with mock.patch("timecapsulesmb.device.probe.run_ssh", side_effect=dropped):
            result = check_ssh_login(connection)

        self.assertEqual((result.status, result.message), ("FAIL", str(dropped)))

    def test_run_doctor_checks_skip_ssh_does_not_probe_nbns_flash_config(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_local_tools", return_value=[]):
            with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_artifacts", return_value=[]):
                with mock.patch("timecapsulesmb.checks.doctor_steps.check_smb_port", return_value=mock.Mock(status="PASS", message="445 ok")):
                    with mock.patch("timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution") as nbns_config_mock:
                        with mock.patch("timecapsulesmb.device.probe.run_ssh") as run_ssh_mock:
                            results, fatal = run_doctor_checks(
                                self.doctor_config(values),
                                repo_root=REPO_ROOT,
                                skip_ssh=True,
                                skip_bonjour=True,
                                skip_smb=True,
                            )
        self.assertFalse(fatal)
        nbns_config_mock.assert_not_called()
        run_ssh_mock.assert_not_called()

    def test_check_xattr_tdb_persistence_passes_for_disk_path(self) -> None:
        smb_conf = "    xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n"
        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=mock.Mock(stdout=smb_conf)):
            result = check_xattr_tdb_persistence(SshConnection("root@tc", "pw", "-o foo"))
        self.assertEqual(result.status, "PASS")
        self.assertIn("/Volumes/dk2/samba4/private/xattr.tdb", result.message)

    def test_check_xattr_tdb_persistence_fails_for_ramdisk_path(self) -> None:
        smb_conf = "    xattr_tdb:file = /mnt/Memory/samba4/private/xattr.tdb\n"
        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=mock.Mock(stdout=smb_conf)):
            result = check_xattr_tdb_persistence(SshConnection("root@tc", "pw", "-o foo"))
        self.assertEqual(result.status, "FAIL")
        self.assertIn("non-persistent ramdisk", result.message)

    def test_check_xattr_tdb_persistence_warns_when_missing(self) -> None:
        with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=mock.Mock(stdout="[global]\n")):
            result = check_xattr_tdb_persistence(SshConnection("root@tc", "pw", "-o foo"))
        self.assertEqual(result.status, "WARN")
        self.assertIn("does not contain xattr_tdb:file", result.message)

    def test_check_xattr_tdb_persistence_uses_supplied_config_text(self) -> None:
        smb_conf = "    xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n"
        read_active_smb_conf = mock.Mock(side_effect=AssertionError("active smb.conf should not be read again"))
        with mock.patch("timecapsulesmb.checks.doctor_steps.read_active_smb_conf_conn", read_active_smb_conf):
            result = check_xattr_tdb_persistence(SshConnection("root@tc", "pw", "-o foo"), config_text=smb_conf)
        self.assertEqual(result.status, "PASS")
        read_active_smb_conf.assert_not_called()

    def test_run_doctor_checks_reuses_active_smb_conf_for_xattr_check(self) -> None:
        active_smb_conf = "[global]\n    xattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n"
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            read_active_smb_conf=active_smb_conf,
            xattr_result=CheckResult("PASS", "xattr ok"),
            skip_bonjour=True,
            skip_smb=True,
        )
        self.assertFalse(run.fatal)
        run.mocks.check_xattr_tdb_persistence.assert_called_once()
        self.assertIsInstance(run.mocks.check_xattr_tdb_persistence.call_args.args[0], SshConnection)
        self.assertEqual(run.mocks.check_xattr_tdb_persistence.call_args.args[1], active_smb_conf)

    def test_run_doctor_checks_reports_results_as_they_complete(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        emitted: list[str] = []
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_instance=[mock.Mock(status="PASS", message="bonjour ok")],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            run_ssh_side_effect=self.run_ssh_with_active_smb_conf(),
            on_result=lambda result: emitted.append(result.message),
        )
        self.assertFalse(run.fatal)
        self.assertEqual([result.message for result in run.results], emitted)

    def test_run_doctor_checks_emits_detailed_smb_operation_results(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        smb_results = [
            mock.Mock(status="PASS", message="SMB directory create works"),
            mock.Mock(status="PASS", message="SMB file create works"),
            mock.Mock(status="PASS", message="SMB file overwrite/edit works"),
            mock.Mock(status="PASS", message="SMB file read works"),
            mock.Mock(status="PASS", message="SMB file rename works"),
            mock.Mock(status="PASS", message="SMB file copy works"),
            mock.Mock(status="PASS", message="SMB file delete works"),
            mock.Mock(status="PASS", message="SMB directory ls list works"),
            mock.Mock(status="PASS", message="SMB directory delete works"),
            mock.Mock(status="PASS", message="SMB final cleanup check passed"),
        ]
        run = self.run_doctor_with_mocks(
            values,
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=smb_results,
            run_ssh_side_effect=self.run_ssh_with_active_smb_conf(),
            skip_bonjour=True,
        )
        self.assertFalse(run.fatal)
        # The device's own SMB check changes files through the SSH tunnel to
        # its loopback; this computer's LAN check only lists shares.
        messages = [result.message for result in run.results]
        start = messages.index(smb_results[0].message)
        self.assertEqual(messages[start:start + 10], [result.message for result in smb_results])
        run.mocks.check_authenticated_smb_file_ops_detailed.assert_called_once_with(
            "admin", "pw", "127.0.0.1", "Data", port=2445,
        )
        run.mocks.ssh_local_forward.assert_called_once_with(
            mock.ANY, remote_host="127.0.0.1", remote_port=445,
        )

    def test_run_doctor_checks_emits_naming_diagnostics(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "HomeSamba",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Home-Samba",
            "TC_MDNS_HOST_LABEL": "home-samba",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        active_smb_conf = """
[global]
    netbios name = HomeSamba

[Data]
    path = /Volumes/dk2/ShareRoot

[Data_Kitchen]
    path = /Volumes/dk2/Other
"""
        bonjour_instance = BonjourServiceInstance("_smb._tcp.local.", "Home-Samba", "Home-Samba._smb._tcp.local.")
        bonjour_record = BonjourResolvedService("Home-Samba", "home-samba.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.2"])
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            read_active_smb_conf=active_smb_conf,
            runtime_naming_identity=self.runtime_identity_from_values(values),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot([bonjour_instance], [bonjour_record]), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.resolve_smb_instance": mock.Mock(return_value=(bonjour_record, None)),
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(
                    return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.2", 0))]
                ),
            },
        )
        self.assertFalse(run.fatal)
        info_messages = [result.message for result in run.results if result.status == "INFO"]
        self.assertIn("advertised Bonjour instance: Home-Samba", info_messages)
        self.assertIn("advertised Bonjour host label: home-samba", info_messages)
        self.assertIn("active Samba NetBIOS name: HomeSamba", info_messages)
        self.assertIn("active Samba share names: Data, Data_Kitchen", info_messages)

    def test_run_doctor_checks_fails_when_same_bonjour_instance_uses_inconsistent_service_targets(self) -> None:
        values = {
            "TC_HOST": "root@192.168.1.217",
            "TC_PASSWORD": "pw",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_PAYLOAD_DIR_NAME": ".samba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        instance_name = "James's AirPort Time Capsule"
        instances = [
            BonjourServiceInstance("_airport._tcp.local.", instance_name, f"{instance_name}._airport._tcp.local."),
            BonjourServiceInstance("_smb._tcp.local.", instance_name, f"{instance_name}._smb._tcp.local."),
            BonjourServiceInstance("_adisk._tcp.local.", instance_name, f"{instance_name}._adisk._tcp.local."),
            BonjourServiceInstance("_device-info._tcp.local.", instance_name, f"{instance_name}._device-info._tcp.local."),
        ]
        records = [
            BonjourResolvedService(instance_name, "Jamess-AirPort-Time-Capsule.local", "_airport._tcp.local.", port=5009),
            BonjourResolvedService(instance_name, "james-s-airport-time-capsule.local", "_smb._tcp.local.", port=445, ipv4=["192.168.1.217"]),
            BonjourResolvedService(instance_name, "james-s-airport-time-capsule.local", "_adisk._tcp.local.", port=9),
            BonjourResolvedService(instance_name, "james-s-airport-time-capsule.local", "_device-info._tcp.local.", port=0),
        ]
        probed_identity = RuntimeNamingIdentityProbeResult(
            system_name=instance_name,
            hostname="jamess-airport-time-capsule",
            mdns_instance_name=instance_name,
            mdns_host_label="jamess-airport-time-capsule",
            netbios_name="jamess-airport-",
            detail="ok",
        )
        active_smb_conf = """
        [global]
            netbios name = jamess-airport-

        [AirPort Disk]
            path = /Volumes/dk2/ShareRoot
        """

        with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_local_tools", return_value=[]), \
             mock.patch("timecapsulesmb.checks.doctor_steps.check_nsmb_conf", return_value=([], None)), \
             mock.patch("timecapsulesmb.checks.doctor_steps._add_tunneled_authenticated_smb_results",
                        return_value=DEVICE_SMB_PASSED):
            with mock.patch("timecapsulesmb.checks.doctor_steps.check_required_artifacts", return_value=[]):
                with mock.patch("timecapsulesmb.checks.doctor_steps.check_ssh_login", return_value=mock.Mock(status="PASS", message="ssh ok")):
                    with mock.patch("timecapsulesmb.checks.doctor_steps.check_smb_port", return_value=mock.Mock(status="PASS", message="445 ok")):
                        with mock.patch(
                            "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed",
                            return_value=(BonjourDiscoverySnapshot(instances, records), None, None),
                        ):
                            with mock.patch("timecapsulesmb.core.net.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.1.217", 0))]):
                                with mock.patch("timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing", return_value=self.smb_listing_result("james-s-airport-time-capsule.local")):
                                    with mock.patch("timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed", return_value=[mock.Mock(status="PASS", message="file ops ok")]):
                                        with mock.patch("timecapsulesmb.checks.doctor_steps.probe_remote_runtime_naming_identity_conn", return_value=probed_identity):
                                            with mock.patch("timecapsulesmb.device.probe.run_ssh", return_value=mock.Mock(stdout=active_smb_conf)), \
                                                    mock.patch("timecapsulesmb.checks.doctor_steps.probe_migration_activity", return_value=MigrationActivity(())):
                                                with mock.patch("timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution",
                                                                return_value=CheckResult("PASS", "native NBNS resolved")):
                                                    results, fatal = run_doctor_checks(self.doctor_config(values), repo_root=REPO_ROOT)

        self.assertTrue(fatal)
        messages = [result.message for result in results]
        self.assertIn(
            "Bonjour IPv4: advertised Bonjour service targets for \"James's AirPort Time Capsule\": _airport=Jamess-AirPort-Time-Capsule.local; _smb=james-s-airport-time-capsule.local; _adisk=james-s-airport-time-capsule.local; _device-info=james-s-airport-time-capsule.local",
            messages,
        )
        self.assertIn(
            "Bonjour IPv4: Bonjour services for \"James's AirPort Time Capsule\" advertise inconsistent host targets: _airport=Jamess-AirPort-Time-Capsule.local; _smb=james-s-airport-time-capsule.local; _adisk=james-s-airport-time-capsule.local; _device-info=james-s-airport-time-capsule.local",
            messages,
        )

    def test_run_doctor_checks_accepts_punctuated_instance_with_dns_safe_time_machine_target(self) -> None:
        instance_name = "A.B.'s AirPort Time Capsule"
        values = self.valid_doctor_values(
            TC_HOST="root@192.168.1.217",
            TC_MDNS_INSTANCE_NAME=instance_name,
            TC_MDNS_HOST_LABEL="time-capsule",
            TC_NETBIOS_NAME="TimeCapsule",
        )
        instances = [
            BonjourServiceInstance("_smb._tcp.local.", instance_name, f"{instance_name}._smb._tcp.local."),
            BonjourServiceInstance("_adisk._tcp.local.", instance_name, f"{instance_name}._adisk._tcp.local."),
        ]
        records = [
            BonjourResolvedService(instance_name, "time-capsule.local", "_smb._tcp.local.", port=445, ipv4=["192.168.1.217"]),
            BonjourResolvedService(
                instance_name,
                "time-capsule.local",
                "_adisk._tcp.local.",
                port=9,
                properties={
                    "sys": "waMA=80:EA:96:E6:58:68,adVF=0x1010",
                    "adVF": "0x1010",
                    "dk2": "adVF=0x82,adVN=AirPort Disk,adVU=117b94b1-3cf3-5600-b192-cc0dd671b852",
                },
            ),
        ]
        active_smb_conf = """
        [global]
            netbios name = TimeCapsule

        [AirPort Disk]
            path = /Volumes/dk2/ShareRoot
        """
        identity = RuntimeNamingIdentityProbeResult(
            system_name=instance_name,
            hostname="time-capsule.local",
            mdns_instance_name=instance_name,
            mdns_host_label="time-capsule",
            netbios_name="TimeCapsule",
            detail="ok",
        )

        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            read_active_smb_conf=active_smb_conf,
            runtime_naming_identity=identity,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot(instances, records), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(side_effect=OSError("no dns")),
            },
        )

        self.assertFalse(run.fatal)
        messages = [result.message for result in run.results]
        self.assertIn("Bonjour IPv4: Bonjour _smb._tcp target host label is DNS-safe for Time Machine: time-capsule", messages)
        self.assertIn("Bonjour IPv4: Bonjour _adisk._tcp target host label is DNS-safe for Time Machine: time-capsule", messages)
        self.assertIn("Bonjour IPv4: _smb._tcp target host label matches runtime mDNS host label 'time-capsule'", messages)
        self.assertIn("Bonjour IPv4: _adisk._tcp TXT advertises active Time Machine shares: AirPort Disk", messages)
        self.assertFalse(any("unsafe label" in result.message for result in run.results))

    def test_run_doctor_checks_fails_when_time_machine_srv_target_uses_display_name_label(self) -> None:
        instance_name = "James's AirPort Time Capsule"
        values = self.valid_doctor_values(
            TC_HOST="root@192.168.1.217",
            TC_MDNS_INSTANCE_NAME=instance_name,
            TC_MDNS_HOST_LABEL="jamess-airport-time-capsule",
            TC_NETBIOS_NAME="jamess-airport-",
        )
        unsafe_host = "James's AirPort Time Capsule.local"
        instances = [
            BonjourServiceInstance("_smb._tcp.local.", instance_name, f"{instance_name}._smb._tcp.local."),
            BonjourServiceInstance("_adisk._tcp.local.", instance_name, f"{instance_name}._adisk._tcp.local."),
        ]
        records = [
            BonjourResolvedService(instance_name, unsafe_host, "_smb._tcp.local.", port=445, ipv4=["192.168.1.217"]),
            BonjourResolvedService(
                instance_name,
                unsafe_host,
                "_adisk._tcp.local.",
                port=9,
                properties={
                    "sys": "waMA=80:EA:96:E6:58:68,adVF=0x1010",
                    "adVF": "0x1010",
                    "dk2": "adVF=0x82,adVN=AirPort Disk,adVU=117b94b1-3cf3-5600-b192-cc0dd671b852",
                },
            ),
        ]
        active_smb_conf = """
        [global]
            netbios name = jamess-airport-

        [AirPort Disk]
            path = /Volumes/dk2/ShareRoot
        """
        identity = RuntimeNamingIdentityProbeResult(
            system_name=instance_name,
            hostname="jamess-airport-time-capsule",
            mdns_instance_name=instance_name,
            mdns_host_label="jamess-airport-time-capsule",
            netbios_name="jamess-airport-",
            detail="ok",
        )

        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            read_active_smb_conf=active_smb_conf,
            runtime_naming_identity=identity,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot(instances, records), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(side_effect=OSError("no dns")),
                "timecapsulesmb.discovery.bonjour.command_exists": mock.Mock(return_value=False),
            },
        )

        self.assertTrue(run.fatal)
        messages = [result.message for result in run.results]
        self.assertIn(
            "Bonjour IPv4: Bonjour _smb._tcp target host \"James's AirPort Time Capsule.local\" uses unsafe label \"James's AirPort Time Capsule\"; Time Machine Settings may ignore SRV targets with spaces or punctuation",
            messages,
        )
        self.assertIn(
            "Bonjour IPv4: _smb._tcp target host label \"James's AirPort Time Capsule\" does not match runtime mDNS host label 'jamess-airport-time-capsule'",
            messages,
        )

    def test_run_doctor_checks_fails_when_adisk_txt_does_not_match_active_samba_shares(self) -> None:
        instance_name = "Home"
        values = self.valid_doctor_values(
            TC_HOST="root@10.0.0.2",
            TC_MDNS_INSTANCE_NAME=instance_name,
            TC_MDNS_HOST_LABEL="home",
            TC_NETBIOS_NAME="Home",
        )
        instances = [
            BonjourServiceInstance("_smb._tcp.local.", instance_name, "Home._smb._tcp.local."),
            BonjourServiceInstance("_adisk._tcp.local.", instance_name, "Home._adisk._tcp.local."),
        ]
        records = [
            BonjourResolvedService(instance_name, "home.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.2"]),
            BonjourResolvedService(
                instance_name,
                "home.local",
                "_adisk._tcp.local.",
                port=9,
                properties={
                    "sys": "waMA=80:EA:96:E6:58:68,adVF=0x1010",
                    "adVF": "0x1010",
                    "dk2": "adVF=0x82,adVN=Backup,adVU=117b94b1-3cf3-5600-b192-cc0dd671b852",
                },
            ),
        ]

        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            runtime_naming_identity=self.runtime_identity_from_values(values),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot(instances, records), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(side_effect=OSError("no dns")),
                "timecapsulesmb.discovery.bonjour.command_exists": mock.Mock(return_value=False),
            },
        )

        self.assertTrue(run.fatal)
        messages = [result.message for result in run.results]
        self.assertIn("Bonjour IPv4: _adisk._tcp TXT does not advertise active Samba share(s): Data", messages)
        self.assertIn("Bonjour IPv4: _adisk._tcp TXT advertises stale share(s) not present in active Samba config: Backup", messages)

    def test_run_doctor_checks_reports_adisk_name_samba_cannot_serve(self) -> None:
        # Samba serves "[Home  Disk]" as "Home Disk" and matches tree connects
        # exactly, so Time Machine cannot mount an ADisk name with two spaces.
        instance_name = "Home"
        values = self.valid_doctor_values(
            TC_HOST="root@10.0.0.2",
            TC_MDNS_INSTANCE_NAME=instance_name,
            TC_MDNS_HOST_LABEL="home",
            TC_NETBIOS_NAME="Home",
        )
        instances = [
            BonjourServiceInstance("_smb._tcp.local.", instance_name, "Home._smb._tcp.local."),
            BonjourServiceInstance("_adisk._tcp.local.", instance_name, "Home._adisk._tcp.local."),
        ]
        records = [
            BonjourResolvedService(instance_name, "home.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.2"]),
            BonjourResolvedService(
                instance_name,
                "home.local",
                "_adisk._tcp.local.",
                port=9,
                properties={
                    "sys": "waMA=80:EA:96:E6:58:68,adVF=0x1010",
                    "adVF": "0x1010",
                    "dk2": "adVF=0x82,adVN=Home  Disk,adVU=117b94b1-3cf3-5600-b192-cc0dd671b852",
                },
            ),
        ]
        active_smb_conf = DEFAULT_ACTIVE_SMB_CONF.replace("[Data]", "[Home  Disk]")

        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            read_active_smb_conf=active_smb_conf,
            runtime_naming_identity=self.runtime_identity_from_values(values),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot(instances, records), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(side_effect=OSError("no dns")),
                "timecapsulesmb.discovery.bonjour.command_exists": mock.Mock(return_value=False),
            },
        )

        self.assertTrue(run.fatal)
        messages = [result.message for result in run.results]
        self.assertIn("Bonjour IPv4: _adisk._tcp TXT does not advertise active Samba share(s): Home Disk", messages)
        self.assertIn(
            "Bonjour IPv4: _adisk._tcp TXT advertises stale share(s) not present in active Samba config: Home  Disk",
            messages,
        )

    def _apple_responder_doctor_run(self, instances, records, *, advertise_afp: bool = False):
        values = self.valid_doctor_values(
            TC_HOST="root@10.0.0.2",
            TC_MDNS_INSTANCE_NAME="Home",
            TC_MDNS_HOST_LABEL="home",
            TC_NETBIOS_NAME="Home",
            TC_MDNS_ADVERTISE_AFP="true" if advertise_afp else "false",
        )
        return self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            runtime_naming_identity=self.runtime_identity_from_values(values),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot(instances, records), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(side_effect=OSError("no dns")),
                "timecapsulesmb.discovery.bonjour.command_exists": mock.Mock(return_value=False),
            },
        )

    def _apple_responder_records(self, *, model: str | None = "TimeCapsule6,116"):
        records = [
            BonjourResolvedService("Home", "home.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.2"]),
            BonjourResolvedService(
                "Home", "home.local", "_adisk._tcp.local.", port=9,
                properties={"sys": "waMA=80:EA:96:E6:58:68,adVF=0x1010",
                            "dk2": "adVF=0x82,adVN=Data,adVU=117b94b1-3cf3-5600-b192-cc0dd671b852"},
            ),
        ]
        if model is not None:
            records.append(BonjourResolvedService("Home", "home.local", "_device-info._tcp.local.", port=0, properties={"model": model}))
        return records

    def test_run_doctor_checks_passes_apple_responder_expectations(self) -> None:
        instances = [
            BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local."),
            BonjourServiceInstance("_adisk._tcp.local.", "Home", "Home._adisk._tcp.local."),
            BonjourServiceInstance("_device-info._tcp.local.", "Home", "Home._device-info._tcp.local."),
            # Another device with a similar name is not a rename of ours.
            BonjourServiceInstance("_smb._tcp.local.", "Home (Office)", "Home (Office)._smb._tcp.local."),
        ]
        run = self._apple_responder_doctor_run(instances, self._apple_responder_records())
        messages = [result.message for result in run.results]
        self.assertIn("Bonjour IPv4: _adisk._tcp TXT advertises SMB only as configured", messages)
        self.assertIn("Bonjour IPv4: no duplicate SMB/ADisk registrations for device home.local", messages)
        self.assertIn("Bonjour IPv4: _device-info._tcp model is Apple's: TimeCapsule6,116", messages)
        self.assertFalse(any(result.status == "FAIL" and "Apple" in result.message for result in run.results), messages)

    def test_run_doctor_checks_fails_on_duplicate_device_services_and_foreign_model(self) -> None:
        instances = [
            BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local."),
            BonjourServiceInstance("_smb._tcp.local.", "Home (2)", "Home (2)._smb._tcp.local."),
            BonjourServiceInstance("_adisk._tcp.local.", "Home (2)", "Home (2)._adisk._tcp.local."),
            BonjourServiceInstance("_device-info._tcp.local.", "Home", "Home._device-info._tcp.local."),
        ]
        records = self._apple_responder_records(model="Macmini9,1")
        records += [replace(record, name="Home (2)") for record in records[:2]]
        run = self._apple_responder_doctor_run(instances, records)
        self.assertTrue(run.fatal)
        failures = [result.message for result in run.results if result.status == "FAIL"]
        self.assertTrue(any("duplicate Bonjour registrations for device home.local" in m
                            and "_smb: Home, Home (2)" in m and "_adisk: Home, Home (2)" in m for m in failures), failures)
        self.assertTrue(any("_device-info._tcp model for 'Home' is Macmini9,1" in m for m in failures), failures)

    def test_doctor_accepts_apples_shared_conflict_name_and_ignores_original_name_on_peer(self) -> None:
        # Stock diskd on 2026-09-19 moved SMB and ADisk to '(2)' after only
        # SMB collided. syNm/hostname stayed unchanged. Identify the NAS by
        # its resolved endpoint, not the display name owned by the competitor.
        records = [replace(record, name="Home (2)") for record in self._apple_responder_records()]
        records.insert(0, BonjourResolvedService("Home", "peer.local", "_smb._tcp.local.", port=59431, ipv4=["10.0.0.9"]))
        instances = [BonjourServiceInstance(record.service_type, record.name, f"{record.name}.{record.service_type}")
                     for record in records]
        run = self._apple_responder_doctor_run(instances, records)
        self.assertFalse(run.fatal, [r.message for r in run.results if r.status == "FAIL"])
        self.assertTrue(any("resolved _smb._tcp instance 'Home (2)' to home.local:445" in r.message for r in run.results))
        self.assertTrue(any("_adisk._tcp TXT advertises active Time Machine shares: Data" in r.message for r in run.results))

    def test_doctor_rejects_wrong_endpoint_even_when_name_has_an_apple_suffix(self) -> None:
        for address, port in (("10.0.0.99", 445), ("10.0.0.2", 1234), ("10.0.0.2", 0)):
            with self.subTest(address=address, port=port):
                records = [replace(record, name="Home (2)") for record in self._apple_responder_records()]
                records[0] = replace(records[0], ipv4=[address], port=port)
                instances = [BonjourServiceInstance(r.service_type, r.name, f"{r.name}.{r.service_type}") for r in records]
                run = self._apple_responder_doctor_run(instances, records)
                self.assertTrue(run.fatal)
                self.assertTrue(any(r.status == "FAIL" and ("expected 10.0.0.2" in r.message or "expected 445" in r.message)
                                    for r in run.results), [r.message for r in run.results])

    def test_resolve_observed_apple_suffix_verifies_device_before_selecting_it(self) -> None:
        ours = BonjourServiceInstance("_smb._tcp.local.", "Home (2)", "Home (2)._smb._tcp.local.")
        peer = BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")
        record = BonjourResolvedService("Home (2)", "home.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.2"])
        resolver = mock.Mock(return_value=(record, None))
        resolution = resolve_expected_smb_record(
            [peer, ours], [BonjourResolvedService("Home", "peer.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.9"])],
            expected_instance_name="Home", expected_host_label="home", target_ip="10.0.0.2", resolver=resolver,
        )
        self.assertEqual(resolution.instance, ours)
        self.assertEqual(resolution.record, record)
        self.assertEqual(resolver.call_args.args[0], ours)

    def test_original_name_on_peer_is_not_a_concrete_failure_for_expected_device(self) -> None:
        peer = BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")
        record = BonjourResolvedService("Home", "peer.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.9"])
        resolution = resolve_expected_smb_record([peer], [record], expected_instance_name="Home",
                                                  expected_host_label="home", target_ip="10.0.0.2")
        self.assertIsNone(resolution.record)
        self.assertIn("belongs to another device", resolution.error.message)

    def test_renamed_link_local_service_still_requires_the_correct_scope(self) -> None:
        # A native conflict suffix does not make equal fe80 address bytes on
        # two different links the same device.
        instance = BonjourServiceInstance("_smb._tcp.local.", "Home (2)", "Home (2)._smb._tcp.local.")
        record = BonjourResolvedService("Home (2)", "home.local", "_smb._tcp.local.",
                                         port=445, ipv6=["fe80::1234%2"])
        resolver = mock.Mock(return_value=(None, CheckResult("FAIL", "not resolved")))
        wrong = resolve_expected_smb_record([instance], [record], expected_instance_name="Home",
                                            target_ip="fe80::1234%1", resolver=resolver)
        self.assertIsNone(wrong.record)
        right = resolve_expected_smb_record([instance], [record], expected_instance_name="Home",
                                            target_ip="fe80::1234%2", resolver=resolver)
        self.assertIs(right.record, record)

    def test_run_doctor_checks_gives_no_model_verdict_without_device_info(self) -> None:
        instances = [BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")]
        run = self._apple_responder_doctor_run(instances, self._apple_responder_records(model=None))
        messages = [result.message for result in run.results]
        self.assertFalse(any("_device-info._tcp model" in m for m in messages))   # nothing resolved: no verdict

    def test_run_doctor_checks_fails_when_adisk_service_is_missing_for_active_shares(self) -> None:
        instance_name = "Home"
        values = self.valid_doctor_values(
            TC_HOST="root@10.0.0.2",
            TC_MDNS_INSTANCE_NAME=instance_name,
            TC_MDNS_HOST_LABEL="home",
            TC_NETBIOS_NAME="Home",
        )
        instances = [
            BonjourServiceInstance("_smb._tcp.local.", instance_name, "Home._smb._tcp.local."),
            BonjourServiceInstance("_device-info._tcp.local.", instance_name, "Home._device-info._tcp.local."),
        ]
        records = [
            BonjourResolvedService(instance_name, "home.local", "_smb._tcp.local.", port=445, ipv4=["10.0.0.2"]),
            BonjourResolvedService(instance_name, "home.local", "_device-info._tcp.local.", port=0),
        ]

        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_smb=True,
            runtime_naming_identity=self.runtime_identity_from_values(values),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot(instances, records), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(side_effect=OSError("no dns")),
                "timecapsulesmb.discovery.bonjour.command_exists": mock.Mock(return_value=False),
            },
        )

        self.assertTrue(run.fatal)
        self.assertIn(
            "Bonjour IPv4: _adisk._tcp Time Machine service missing for 'Home'; Time Machine Settings will not list active shares: Data",
            [result.message for result in run.results],
        )

    def test_run_doctor_checks_passes_bonjour_when_service_record_lacks_embedded_ip_but_host_resolves(self) -> None:
        values = {
            "TC_HOST": "root@10.0.1.1",
            "TC_PASSWORD": "pw",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "Home",
            "TC_PAYLOAD_DIR_NAME": ".samba4",
            "TC_MDNS_INSTANCE_NAME": "Home",
            "TC_MDNS_HOST_LABEL": "home",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        bonjour_instance = BonjourServiceInstance("_smb._tcp.local.", "Home", "Home._smb._tcp.local.")
        bonjour_record = BonjourResolvedService("Home", "home.local", "_smb._tcp.local.", port=445)
        addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.1.1", 0))]
        resolve_mock = mock.Mock(side_effect=AssertionError("fallback resolve should not run"))
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            run_ssh_side_effect=self.run_ssh_with_active_smb_conf(),
            runtime_naming_identity=self.runtime_identity_from_values(values),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": mock.Mock(
                    return_value=(BonjourDiscoverySnapshot([bonjour_instance], [bonjour_record]), None, None)
                ),
                "timecapsulesmb.checks.doctor_steps.resolve_smb_instance": resolve_mock,
                "timecapsulesmb.core.net.socket.getaddrinfo": mock.Mock(return_value=addrinfo),
                "timecapsulesmb.checks.doctor_steps.check_bonjour_host_ip": mock.Mock(side_effect=check_bonjour_host_ip),
            },
        )

        self.assertFalse(run.fatal)
        resolve_mock.assert_not_called()
        pass_messages = [result.message for result in run.results if result.status == "PASS"]
        self.assertIn("Bonjour IPv4: discovered _smb._tcp instance 'Home'", pass_messages)
        self.assertIn("Bonjour IPv4: resolved _smb._tcp instance 'Home' to home.local:445", pass_messages)
        self.assertIn("Bonjour IPv4: resolved Bonjour host home.local to 10.0.1.1", pass_messages)

    def test_run_doctor_checks_lists_shares_before_selecting_active_file_ops_share(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        run = self.run_doctor_with_mocks(
            values,
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            run_ssh_side_effect=self.run_ssh_with_active_smb_conf(),
            runtime_naming_identity=self.runtime_identity_from_values(values),
        )
        self.assertFalse(run.fatal)
        # The device lists and changes files through the SSH tunnel first;
        # this computer then lists the shares over the LAN.
        self.assertEqual(run.mocks.check_authenticated_smb_listing.call_args_list, [
            mock.call("admin", "pw", "127.0.0.1", port=2445),
            mock.call("admin", "pw", [SmbClientTarget("timecapsulesamba4.local", "10.0.0.2")], port=445),
        ])
        run.mocks.check_authenticated_smb_file_ops_detailed.assert_called_once_with(
            "admin",
            "pw",
            "127.0.0.1",
            "Data",
            port=2445,
        )
        self.assertTrue(any(result.status == "PASS" and "includes active share 'Data'" in result.message for result in run.results))

    def test_run_doctor_checks_matches_active_share_whose_volume_name_has_double_spaces(self) -> None:
        # A v3.1.1 smb.conf keeps the volume name's two spaces; Samba serves
        # and lists the share with one. Doctor must match it and test that share.
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        active_smb_conf = DEFAULT_ACTIVE_SMB_CONF.replace("[Data]", "[Nicholas  McBride's Time Ca]")
        run = self.run_doctor_with_mocks(
            values,
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            skip_bonjour=True,
            smb_listing=self.smb_listing_result(disk_shares=["Nicholas McBride's Time Ca"]),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            run_ssh_side_effect=self.run_ssh_with_active_smb_conf(active_smb_conf=active_smb_conf),
            read_active_smb_conf=active_smb_conf,
            runtime_naming_identity=self.runtime_identity_from_values(values),
        )

        self.assertFalse(run.fatal)
        run.mocks.check_authenticated_smb_file_ops_detailed.assert_called_once_with(
            "admin",
            "pw",
            "127.0.0.1",
            "Nicholas McBride's Time Ca",
            port=2445,
        )
        self.assertIn(
            "authenticated SMB listing includes active share \"Nicholas McBride's Time Ca\"",
            [result.message for result in run.results if result.status == "PASS"],
        )

    def test_run_doctor_checks_fails_when_active_share_missing_from_smb_listing(self) -> None:
        listing_mock = mock.Mock(return_value=self.smb_listing_result(disk_shares=["Public"]))
        file_ops_mock = mock.Mock(return_value=[mock.Mock(status="PASS", message="file ops ok")])

        run = self.run_doctor_with_mocks(
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            skip_bonjour=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertTrue(run.fatal)
        self.assertTrue(
            any(
                result.status == "FAIL"
                and "authenticated SMB listing did not include any active Samba share" in result.message
                and "Data" in result.message
                and "Public" in result.message
                for result in run.results
            )
        )
        file_ops_mock.assert_not_called()

    def test_run_doctor_checks_skip_ssh_uses_listed_smb_share_for_file_ops(self) -> None:
        listing_mock = mock.Mock(return_value=self.smb_listing_result("10.0.0.2", disk_shares=["Public"]))
        file_ops_mock = mock.Mock(return_value=[mock.Mock(status="PASS", message="file ops ok")])

        run = self.run_doctor_with_mocks(
            skip_ssh=True,
            skip_bonjour=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertFalse(run.fatal)
        self.assertTrue(any(result.status == "INFO" and "active Samba share comparison skipped; SSH check skipped" in result.message for result in run.results))
        listing_mock.assert_called_once_with(
            "admin",
            "pw",
            [SmbClientTarget("10.0.0.2", "10.0.0.2")],
            port=445,
        )
        file_ops_mock.assert_called_once_with(
            "admin",
            "pw",
            "10.0.0.2",
            "Public",
            port=445,
        )

    def test_run_doctor_checks_skip_ssh_fails_when_smb_listing_has_no_disk_shares(self) -> None:
        listing_mock = mock.Mock(return_value=self.smb_listing_result(disk_shares=[]))
        file_ops_mock = mock.Mock(return_value=[mock.Mock(status="PASS", message="file ops ok")])

        run = self.run_doctor_with_mocks(
            skip_ssh=True,
            skip_bonjour=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertTrue(run.fatal)
        self.assertTrue(any(result.status == "FAIL" and "no disk shares were advertised" in result.message for result in run.results))
        file_ops_mock.assert_not_called()

    def test_run_doctor_checks_ssh_ok_skips_authenticated_smb_when_requested(self) -> None:
        listing_mock = mock.Mock(return_value=self.smb_listing_result())
        file_ops_mock = mock.Mock(return_value=[mock.Mock(status="PASS", message="file ops ok")])

        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            skip_bonjour=True,
            skip_smb=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertFalse(run.fatal)
        listing_mock.assert_not_called()
        file_ops_mock.assert_not_called()

    def test_run_doctor_checks_skip_ssh_and_skip_smb_runs_no_authenticated_smb(self) -> None:
        listing_mock = mock.Mock(return_value=self.smb_listing_result())
        file_ops_mock = mock.Mock(return_value=[mock.Mock(status="PASS", message="file ops ok")])

        run = self.run_doctor_with_mocks(
            skip_ssh=True,
            skip_bonjour=True,
            skip_smb=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertFalse(run.fatal)
        listing_mock.assert_not_called()
        file_ops_mock.assert_not_called()

    def test_run_doctor_checks_ignores_legacy_mdns_host_label_for_smb_targets(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "10.0.1.99",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        probed_identity = RuntimeNamingIdentityProbeResult(
            system_name="Time Capsule",
            hostname="time-capsule",
            mdns_instance_name="Time Capsule",
            mdns_host_label="time-capsule",
            netbios_name="time-capsule",
            detail="ok",
        )
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_listing=self.smb_listing_result("time-capsule.local"),
            smb_file_ops=[],
            run_ssh_side_effect=self.run_ssh_with_active_smb_conf(),
            runtime_naming_identity=probed_identity,
            skip_bonjour=True,
        )
        self.assertFalse(any("TC_MDNS_HOST_LABEL" in result.message for result in run.results))
        self.assertFalse(run.fatal)
        called_servers = run.mocks.check_authenticated_smb_listing.call_args.args[2]
        self.assertIn(SmbClientTarget("time-capsule.local", "10.0.0.2"), called_servers)
        self.assertNotIn("10.0.1.99.local", called_servers)

    def test_check_authenticated_smb_listing_passes_on_share_table_when_ipv6_name_exits_1(self) -> None:
        # smbclient -L exits 1 after listing the shares when the server name
        # has no IPv4 address; the listing itself worked.
        proc = subprocess.CompletedProcess(
            ["smbclient"],
            1,
            "Disk|Data|\nIPC|IPC$|IPC Service (Samba)\ntc.local is an IPv6 address -- no workgroup available\n",
            "",
        )
        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", return_value=proc):
                result = check_authenticated_smb_listing("admin", "pw", SmbClientTarget("tc.local", "fe80::1%en0"))
        self.assertEqual(result.status, "PASS")
        self.assertIn("listing works", result.message)
        self.assertEqual(result.details["server"], "tc.local")
        self.assertEqual(result.details["disk_shares"], ["Data"])
        self.assertEqual(result.details["attempts"][0]["returncode"], 1)

    def test_check_authenticated_smb_listing_fails_without_share_table_despite_exit_0(self) -> None:
        # -L exits 0 once IPC$ accepts the login, even when the share
        # enumeration that follows fails.
        # The reason is on stdout; stderr noise must not replace it.
        proc = subprocess.CompletedProcess(
            ["smbclient"],
            0,
            "Error returning browse list: NT_STATUS_ACCESS_DENIED\n",
            "lpcfg_do_global_parameter: WARNING: The \"client lanman auth\" option is deprecated\n",
        )
        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", return_value=proc):
                result = check_authenticated_smb_listing("admin", "pw", "server.local")
        self.assertEqual(result.status, "FAIL")
        self.assertIn("Error returning browse list: NT_STATUS_ACCESS_DENIED", result.message)
        self.assertEqual(result.details["attempts"][0]["failure"], "Error returning browse list: NT_STATUS_ACCESS_DENIED")
        self.assertEqual(result.details["attempts"][0]["outcome"], "error")
        self.assertNotIn("disk_shares", result.details)

    def test_check_authenticated_smb_listing_fails_on_logon_failure(self) -> None:
        proc = subprocess.CompletedProcess(["smbclient"], 1, "session setup failed: NT_STATUS_LOGON_FAILURE\n", "")
        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", return_value=proc):
                result = check_authenticated_smb_listing("admin", "pw", "server.local")
        self.assertEqual(result.status, "FAIL")
        self.assertIn("NT_STATUS_LOGON_FAILURE", result.message)

    def test_check_authenticated_smb_listing_fails_without_smbclient(self) -> None:
        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here(path=None)):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture") as run_mock:
                result = check_authenticated_smb_listing("admin", "pw", ["server.local"])
        self.assertEqual(result.status, "FAIL")
        self.assertEqual(result.message, "missing local tool smbclient, please install smbclient on your computer")
        run_mock.assert_not_called()

    def test_parse_smbclient_disk_shares_uses_machine_listing_types(self) -> None:
        output = "\n".join([
            "Disk|Data|Main storage",
            "IPC|IPC$|IPC Service",
            "Printer|lp|Printer",
            "Disk|Archive Data|",
            "Disk|Data|Duplicate",
            "SMB1 disabled -- no workgroup available",
            "Server|TC|Time Capsule",
            "Workgroup|WORKGROUP|TC",
        ])

        self.assertEqual(parse_smbclient_disk_shares(output), ["Data", "Archive Data"])

    def test_parse_smbclient_disk_shares_tells_no_table_from_no_disk_shares(self) -> None:
        self.assertIsNone(parse_smbclient_disk_shares(""))
        self.assertIsNone(parse_smbclient_disk_shares("session setup failed: NT_STATUS_LOGON_FAILURE\nData\n"))
        self.assertEqual(parse_smbclient_disk_shares("IPC|IPC$|IPC Service (Samba)\n"), [])

    def test_check_authenticated_smb_listing_falls_back_to_second_server_when_first_times_out(self) -> None:
        proc = subprocess.CompletedProcess(["smbclient"], 0, "Disk|Data|\nDisk|Public|\nIPC|IPC$|IPC Service (Samba)\nSMB1 disabled -- no workgroup available\n", "")
        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch(
                "timecapsulesmb.checks.smb.run_local_capture",
                side_effect=[
                    subprocess.TimeoutExpired(cmd=["smbclient"], timeout=30),
                    proc,
                ],
            ):
                result = check_authenticated_smb_listing(
                    "admin",
                    "pw",
                    ["home.local", "10.0.1.1"],
                )
        self.assertEqual(result.status, "PASS")
        self.assertIn("admin@10.0.1.1", result.message)
        self.assertEqual(result.details["server"], "10.0.1.1")

    def test_check_authenticated_smb_listing_continues_when_first_server_returns_no_share_table(self) -> None:
        missing_proc = subprocess.CompletedProcess(["smbclient"], 0, "Error returning browse list: NT_STATUS_ACCESS_DENIED\n", "")
        good_proc = subprocess.CompletedProcess(["smbclient"], 0, "Disk|Data|\nDisk|Public|\nIPC|IPC$|IPC Service (Samba)\nSMB1 disabled -- no workgroup available\n", "")
        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch(
                "timecapsulesmb.checks.smb.run_local_capture",
                side_effect=[missing_proc, good_proc],
            ):
                result = check_authenticated_smb_listing(
                    "admin",
                    "pw",
                    ["home.local", "10.0.1.1"],
                )
        self.assertEqual(result.status, "PASS")
        self.assertIn("admin@10.0.1.1", result.message)
        self.assertEqual(result.details["server"], "10.0.1.1")
        self.assertEqual([attempt["outcome"] for attempt in result.details["attempts"]], ["error", "pass"])

    def test_check_authenticated_smb_listing_records_attempt_debug_details(self) -> None:
        failed_proc = subprocess.CompletedProcess(["smbclient"], 1, "", "NT_STATUS_IO_TIMEOUT\n")
        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch(
                "timecapsulesmb.checks.smb.run_local_capture",
                side_effect=[
                    subprocess.TimeoutExpired(cmd=["smbclient"], timeout=30),
                    failed_proc,
                ],
            ):
                result = check_authenticated_smb_listing(
                    "admin",
                    "secret-password",
                    ["home.local", "10.0.1.1"],
                )

        self.assertEqual(result.status, "FAIL")
        attempts = result.details["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["server"], "home.local")
        self.assertEqual(attempts[0]["outcome"], "timeout")
        self.assertEqual(attempts[0]["timeout_sec"], 20)
        self.assertEqual(attempts[1]["server"], "10.0.1.1")
        self.assertEqual(attempts[1]["outcome"], "error")
        self.assertEqual(attempts[1]["returncode"], 1)
        self.assertEqual(attempts[1]["failure"], "NT_STATUS_IO_TIMEOUT")
        self.assertNotIn("secret-password", str(attempts))
        self.assertIn("authenticated SMB listing failed after 2 attempt(s)", result.message)
        self.assertIn("attempt 1 home.local", result.message)
        self.assertIn("attempt 2 10.0.1.1", result.message)
        self.assertIn("NT_STATUS_IO_TIMEOUT", result.message)
        self.assertNotIn("secret-password", result.message)

    def test_run_doctor_checks_retries_transient_smb_listing_after_shared_delay(self) -> None:
        transient = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 home.local: NT_STATUS_IO_TIMEOUT",
            {"attempts": [{"server": "home.local", "outcome": "error", "failure": "NT_STATUS_IO_TIMEOUT"}]},
        )
        listing_mock = mock.Mock(side_effect=[transient, self.smb_listing_result()])

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_port=mock.Mock(status="PASS", message="445 ok"),
                skip_bonjour=True,
                smb_file_ops=[],
                extra_patches={"timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock},
            )

        self.assertFalse(run.fatal)
        self.assertEqual(listing_mock.call_count, 2)
        sleep_mock.assert_called_once_with(10)
        listing_results = [result for result in run.results if result.message == "listing ok"]
        self.assertEqual(len(listing_results), 1)
        self.assertEqual(listing_results[0].details["attempts"][0]["next_retry_delay_sec"], 10)

    def test_run_doctor_checks_retries_smb_listing_targets_by_round(self) -> None:
        first_round = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 2 attempt(s)",
            {
                "attempts": [
                    {"server": "home.local", "outcome": "error", "failure": "NT_STATUS_CONNECTION_REFUSED"},
                    {"server": "10.0.1.1", "outcome": "error", "failure": "NT_STATUS_CONNECTION_REFUSED"},
                ]
            },
        )
        listing_mock = mock.Mock(side_effect=[first_round, self.smb_listing_result("home.local")])

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_port=mock.Mock(status="PASS", message="445 ok"),
                skip_bonjour=True,
                smb_file_ops=[],
                extra_patches={"timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock},
            )

        self.assertFalse(run.fatal)
        self.assertEqual(listing_mock.call_count, 2)
        sleep_mock.assert_called_once_with(10)
        listing_result = next(result for result in run.results if result.message == "listing ok")
        self.assertEqual([attempt["server"] for attempt in listing_result.details["attempts"]], ["home.local", "10.0.1.1"])

    def test_run_doctor_checks_exhausts_transient_smb_listing_retries(self) -> None:
        failures = [
            CheckResult("FAIL", "listing failed", {"attempts": [{"server": "home.local", "outcome": "error", "failure": "NT_STATUS_IO_TIMEOUT"}]}),
            CheckResult("FAIL", "listing failed", {"attempts": [{"server": "home.local", "outcome": "error", "failure": "NT_STATUS_IO_TIMEOUT"}]}),
            CheckResult("FAIL", "listing failed", {"attempts": [{"server": "home.local", "outcome": "error", "failure": "NT_STATUS_IO_TIMEOUT"}]}),
        ]
        listing_mock = mock.Mock(side_effect=failures)

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_port=mock.Mock(status="PASS", message="445 ok"),
                skip_bonjour=True,
                extra_patches={"timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock},
            )

        self.assertTrue(run.fatal)
        self.assertEqual(listing_mock.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [10, 15])
        final_listing = next(result for result in run.results if result.message.startswith("authenticated SMB listing failed after 3 attempt(s)"))
        attempts = final_listing.details["attempts"]
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[0]["next_retry_delay_sec"], 10)
        self.assertEqual(attempts[1]["next_retry_delay_sec"], 15)
        self.assertNotIn("next_retry_delay_sec", attempts[2])

    def test_run_doctor_checks_does_not_retry_smb_listing_auth_failure(self) -> None:
        failure = CheckResult(
            "FAIL",
            "listing failed",
            {"attempts": [{"server": "home.local", "outcome": "error", "failure": "NT_STATUS_LOGON_FAILURE"}]},
        )
        listing_mock = mock.Mock(return_value=failure)

        with mock.patch("timecapsulesmb.checks.doctor_steps.time.sleep") as sleep_mock:
            run = self.run_doctor_with_mocks(
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_port=mock.Mock(status="PASS", message="445 ok"),
                skip_bonjour=True,
                extra_patches={"timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock},
            )

        self.assertTrue(run.fatal)
        listing_mock.assert_called_once()
        sleep_mock.assert_not_called()

    def test_run_doctor_checks_adds_smb_listing_attempts_to_debug_fields(self) -> None:
        debug_fields: dict[str, object] = {}
        listing_attempts = [
            {"server": "timecapsulesamba4.local", "outcome": "error", "failure": "NT_STATUS_LOGON_FAILURE"},
            {"server": "10.0.0.2", "outcome": "error", "failure": "NT_STATUS_LOGON_FAILURE"},
        ]
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            smb_listing=CheckResult(
                "FAIL",
                "authenticated SMB listing failed: NT_STATUS_LOGON_FAILURE",
                {"attempts": listing_attempts},
            ),
            smb_file_ops=[],
            debug_fields=debug_fields,
        )

        self.assertTrue(run.fatal)
        self.assertEqual(
            debug_fields["authenticated_smb_listing_servers"],
            ["timecapsulesamba4.local via 10.0.0.2"],
        )
        self.assertEqual(debug_fields["authenticated_smb_listing_active_shares"], ["Data"])
        self.assertEqual(debug_fields["authenticated_smb_listing_attempts"], listing_attempts)

    def test_run_doctor_checks_warns_when_this_mac_cannot_reach_smb_that_works_on_the_device(self) -> None:
        # macOS refuses the LAN connection (NT_STATUS_HOST_UNREACHABLE) when the
        # app lacks Local Network permission; the device's own SMB check
        # through SSH still passes, so the device stays healthy.
        debug_fields: dict[str, object] = {}
        direct_attempts = [
            {
                "server": "timecapsulesamba4.local",
                "ip_address": "10.0.0.2",
                "outcome": "error",
                "failure": "do_connect: Connection to timecapsulesamba4.local failed (Error NT_STATUS_HOST_UNREACHABLE)",
            }
        ]
        direct_failure = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 timecapsulesamba4.local via 10.0.0.2: NT_STATUS_HOST_UNREACHABLE",
            {"attempts": direct_attempts},
        )
        listing_mock = mock.Mock(side_effect=[self.smb_listing_result("127.0.0.1"), direct_failure])
        file_ops_mock = mock.Mock(return_value=[CheckResult("PASS", "file ops ok")])

        with mock.patch.dict("os.environ", {"TCAPSULE_CLIENT": APP_CLIENT}):
            run = self.run_doctor_with_mocks(
                real_device_smb=True,
                ssh_login=mock.Mock(status="PASS", message="ssh ok"),
                smb_port=mock.Mock(status="PASS", message="445 ok"),
                debug_fields=debug_fields,
                extra_patches={
                    "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                    "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
                },
            )

        self.assertFalse(run.fatal)
        run.mocks.ssh_local_forward.assert_called_once_with(mock.ANY, remote_host="127.0.0.1", remote_port=445)
        self.assertEqual(listing_mock.call_args_list[0], mock.call("admin", "pw", "127.0.0.1", port=2445))
        file_ops_mock.assert_called_once_with("admin", "pw", "127.0.0.1", "Data", port=2445)
        self.assertEqual(next(r for r in run.results if r.message == "file ops ok").domain, "device")
        warning = next(result for result in run.results if result.details.get("code") == "smb_listing_host_unreachable")
        self.assertEqual((warning.status, warning.domain), ("WARN", "computer"))
        self.assertIn("Local Network permission", warning.message)
        self.assertEqual(debug_fields["authenticated_smb_listing_attempts"], direct_attempts)
        self.assertEqual(debug_fields["device_smb_listing_servers"], ["127.0.0.1"])

    def test_run_doctor_checks_uses_the_loopback_address_the_tunnel_answers_on(self) -> None:
        # A tunnel that could bind only ::1 on this computer: both checks go there.
        debug_fields: dict[str, object] = {}
        listing_mock = mock.Mock(return_value=self.smb_listing_result("::1"))
        file_ops_mock = mock.Mock(return_value=[CheckResult("PASS", "file ops ok")])
        run = self.run_doctor_with_mocks(
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            debug_fields=debug_fields,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.ssh_local_forward": mock.Mock(return_value=nullcontext(("::1", 2445))),
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertEqual(listing_mock.call_args_list[0], mock.call("admin", "pw", "::1", port=2445))
        file_ops_mock.assert_called_once_with("admin", "pw", "::1", "Data", port=2445)
        self.assertEqual(debug_fields["device_smb_listing_servers"], ["::1"])
        self.assertIn("file ops ok", [result.message for result in run.results])

    def device_smb_run(self, listing, **kwargs):
        return self.run_doctor_with_mocks(
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": mock.Mock(return_value=[]),
                **kwargs.pop("extra_patches", {}),
            },
            **kwargs,
        )

    def test_run_doctor_checks_says_in_each_section_that_the_smb_checks_were_skipped(self) -> None:
        listing = mock.Mock(return_value=self.smb_listing_result())
        run = self.device_smb_run(listing, skip_smb=True)

        listing.assert_not_called()
        run.mocks.ssh_local_forward.assert_not_called()
        skipped = [result for result in run.results if result.details.get("code") == "smb_checks_skipped"]
        self.assertEqual(
            [(result.status, result.domain, result.message) for result in skipped],
            [
                ("SKIP", "device", "SMB login and file checks skipped (Checkup option in the macOS app, or --skip-smb)"),
                ("SKIP", "computer", "SMB login and file checks skipped (Checkup option in the macOS app, or --skip-smb)"),
            ],
        )
        self.assertFalse(run.fatal)

        # Without SSH only this computer would have run them.
        run = self.run_doctor_with_mocks(skip_ssh=True, skip_bonjour=True, skip_smb=True)
        self.assertEqual(
            [result.domain for result in run.results if result.details.get("code") == "smb_checks_skipped"],
            ["computer"],
        )

    def test_run_doctor_checks_blames_the_device_when_samba_rejects_the_airport_password(self) -> None:
        # The password check said the saved password is the AirPort admin
        # password, so Samba rejecting it means the device may not have applied
        # it. A rejection alone does not say why, so the message says "may".
        rejected = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 127.0.0.1: NT_STATUS_LOGON_FAILURE",
            {"attempts": []},
        )
        listing = mock.Mock(return_value=rejected)
        run = self.device_smb_run(listing, device_reading=acp_reading(True))

        failure = next(result for result in run.results if result.details.get("code") == "device_smb_password_stale")
        self.assertEqual((failure.status, failure.domain), ("FAIL", "device"))
        self.assertIn("the device may not have applied its current password to Samba", failure.message)
        self.assertNotIn("has not applied", failure.message)
        self.assertIn("restart the device", failure.message)
        self.assertNotIn("smb_login_rejected", doctor_report(run.results)["sections"]["computer"]["fail_codes"])
        listing.assert_called_once()

    def test_run_doctor_checks_reports_other_errors_on_the_device_without_blaming_the_tunnel(self) -> None:
        def listing(username, password, server, port=None):
            # Only the device's listing, through the tunnel, breaks.
            if server == "127.0.0.1":
                raise RuntimeError("smbclient crashed")
            return self.smb_listing_result()

        run = self.device_smb_run(mock.Mock(side_effect=listing))

        failure = next(result for result in run.results if "smbclient crashed" in result.message)
        self.assertEqual((failure.status, failure.domain), ("FAIL", "device"))
        self.assertEqual(failure.message, "authenticated SMB checks on the device failed: smbclient crashed")
        self.assertNotIn("code", failure.details)

    def test_run_doctor_checks_blames_this_computer_when_samba_rejects_the_saved_password(self) -> None:
        rejected = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 127.0.0.1: NT_STATUS_LOGON_FAILURE",
            {"attempts": []},
        )
        listing = mock.Mock(return_value=rejected)
        # ACP did not answer, so whether the password is right is unknown.
        run = self.device_smb_run(listing, device_reading=acp_reading(None))

        self.assertTrue(run.fatal)
        sections = doctor_report(run.results)["sections"]
        self.assertEqual(sections["computer"]["fail_codes"], ["smb_login_rejected"])
        # The device is not broken, only not checked: yellow.
        self.assertEqual(sections["device"]["status"], "warn")
        self.assertEqual(sections["device"]["warn_codes"], ["device_smb_not_checked"])
        # The LAN listing would only be rejected again.
        listing.assert_called_once_with("admin", "pw", "127.0.0.1", port=2445)

    def test_run_doctor_checks_does_not_check_samba_with_a_password_known_not_to_match(self) -> None:
        listing = mock.Mock(return_value=self.smb_listing_result())
        run = self.device_smb_run(listing, device_reading=acp_reading(False))

        listing.assert_not_called()
        run.mocks.ssh_local_forward.assert_not_called()
        warning = next(result for result in run.results if result.details.get("code") == "device_smb_not_checked")
        self.assertEqual((warning.status, warning.domain), ("WARN", "device"))
        self.assertIn("not the AirPort admin password", warning.message)
        mismatch = next(result for result in run.results if "not the AirPort admin password" in result.message
                        and result is not warning)
        self.assertEqual((mismatch.status, mismatch.domain), ("WARN", "computer"))
        # It runs with this computer's setup, before anything on the device.
        self.assertLess(run.results.index(mismatch), next(
            index for index, result in enumerate(run.results) if result.domain == "device"
        ))

    def test_run_doctor_checks_reports_the_device_not_checked_without_smbclient_here(self) -> None:
        listing = mock.Mock(return_value=self.smb_listing_result())
        run = self.device_smb_run(
            listing,
            extra_patches={"timecapsulesmb.checks.smb.local_smb_client": mock.Mock(return_value=smbclient_here(path=None))},
        )

        run.mocks.ssh_local_forward.assert_not_called()
        sections = doctor_report(run.results)["sections"]
        self.assertEqual(sections["device"]["status"], "warn")
        self.assertEqual(sections["device"]["warn_codes"], ["device_smb_not_checked"])
        # The LAN listing would only report the missing tool a second time.
        listing.assert_not_called()
        self.assertNotIn("smb_listing_failed", sections["computer"]["fail_codes"])

    APPLE_CLIENT = {"timecapsulesmb.checks.smb.local_smb_client": mock.Mock(return_value=apple_client_here())}

    def test_run_doctor_checks_names_apples_client_when_this_mac_cannot_reach_smb(self) -> None:
        # Apple's client reports a connection macOS refused as EHOSTUNREACH.
        refused = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 timecapsulesamba4.local via 10.0.0.2: "
            "smbutil: server connection failed: No route to host",
            {"attempts": [{"outcome": "error", "failure": "smbutil: server connection failed: No route to host"}]},
        )
        unreachable = "Apple's SMB client on this computer could not reach the device's SMB service (No route to host)"
        for client, words in (
            ({"TCAPSULE_CLIENT": APP_CLIENT},
             f"{unreachable}; this usually means TimeCapsuleSMB lacks Local Network permission "
             "(System Settings > Privacy & Security > Local Network)"),
            # The line names TimeCapsuleSMB only in the app.
            ({}, unreachable),
        ):
            with self.subTest(client=client), mock.patch.dict("os.environ", client):
                listing = mock.Mock(side_effect=[self.smb_listing_result("127.0.0.1"), refused])
                run = self.device_smb_run(listing, extra_patches=self.APPLE_CLIENT)
                warning = next(result for result in run.results if result.details.get("code") == "smb_listing_host_unreachable")
                self.assertEqual((warning.status, warning.domain, warning.message), ("WARN", "computer", words))

    def test_run_doctor_checks_reads_apples_authentication_error_as_a_rejected_password(self) -> None:
        rejected = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 127.0.0.1: "
            "smbutil: server rejected the authentication: Authentication error",
            {"attempts": [{"outcome": "error", "failure": "smbutil: server rejected the authentication: Authentication error"}]},
        )
        listing = mock.Mock(return_value=rejected)
        run = self.device_smb_run(listing, device_reading=acp_reading(None), extra_patches=self.APPLE_CLIENT)

        sections = doctor_report(run.results)["sections"]
        self.assertEqual(sections["computer"]["fail_codes"], ["smb_login_rejected"])
        listing.assert_called_once_with("admin", "pw", "127.0.0.1", port=2445)

    def test_run_doctor_checks_names_apples_client_when_it_is_missing_or_broken(self) -> None:
        listing = mock.Mock(return_value=self.smb_listing_result())
        run = self.device_smb_run(listing, extra_patches={
            "timecapsulesmb.checks.smb.local_smb_client": mock.Mock(return_value=apple_client_here(path=None)),
        })
        warning = next(result for result in run.results if result.details.get("code") == "device_smb_not_checked")
        self.assertIn("Apple's SMB client is missing on this computer", warning.message)
        listing.assert_not_called()

        run = self.device_smb_run(listing, extra_patches={
            "timecapsulesmb.checks.smb.local_smb_client": mock.Mock(
                return_value=apple_client_here(problem="NetFS.framework could not be loaded"),
            ),
        })
        failure = next(result for result in run.results if "does not work" in result.message and result.status == "FAIL")
        self.assertEqual(
            failure.message,
            "Apple's SMB client at /usr/bin/smbutil does not work; doctor cannot run its SMB checks until it does",
        )
        warning = next(result for result in run.results if result.details.get("code") == "device_smb_not_checked")
        self.assertIn("Apple's SMB client on this computer does not work", warning.message)
        listing.assert_not_called()

    def broken_smbclient_patches(self) -> dict[str, object]:
        client = smbclient_here(path="/opt/local/bin/smbclient", problem="BACKTRACE")
        return {"timecapsulesmb.checks.smb.local_smb_client": mock.Mock(return_value=client)}

    def test_run_doctor_checks_blames_a_smbclient_here_that_does_not_work(self) -> None:
        listing = mock.Mock(return_value=self.smb_listing_result())
        debug_fields: dict[str, object] = {}
        run = self.device_smb_run(listing, debug_fields=debug_fields, extra_patches=self.broken_smbclient_patches())

        # Nothing runs smbclient against the device, through the tunnel or over the LAN.
        listing.assert_not_called()
        run.mocks.ssh_local_forward.assert_not_called()
        failure = next(result for result in run.results if "does not work" in result.message and result.status == "FAIL")
        self.assertEqual(failure.domain, "computer")
        self.assertEqual(
            failure.message,
            "smbclient at /opt/local/bin/smbclient does not work; doctor cannot run its SMB checks until it does",
        )
        warning = next(result for result in run.results if result.details.get("code") == "device_smb_not_checked")
        self.assertEqual((warning.status, warning.domain), ("WARN", "device"))
        self.assertIn("smbclient on this computer does not work", warning.message)
        sections = doctor_report(run.results)["sections"]
        self.assertEqual(sections["device"]["status"], "warn")
        self.assertNotIn("smb_listing_failed", sections["computer"]["fail_codes"])
        # The tool's own output goes to telemetry, not to the user.
        self.assertEqual(debug_fields["local_smbclient_self_test"], "BACKTRACE")
        self.assertNotIn("BACKTRACE", failure.message)

    def test_run_doctor_checks_blames_a_broken_smbclient_here_without_ssh(self) -> None:
        # With no SSH the device's check never runs; this computer's check still says why no SMB check ran.
        listing = mock.Mock(return_value=self.smb_listing_result())
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="FAIL", message="ssh refused"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing,
                **self.broken_smbclient_patches(),
            },
        )

        listing.assert_not_called()
        self.assertEqual(
            [result.domain for result in run.results if result.status == "FAIL" and "does not work" in result.message],
            ["computer"],
        )

    def test_run_doctor_checks_blames_a_broken_smbclient_here_when_the_device_does_not_answer(self) -> None:
        # The network checks never run against a dead address; this computer's check still says why.
        query = mock.Mock()
        query.return_value.browse.return_value = (BonjourDiscoverySnapshot([], []), None)
        run = self.run_doctor_with_mocks(
            ssh_login=self.UNREACHABLE,
            extra_patches={"timecapsulesmb.checks.doctor_steps.BonjourQuery": query, **self.broken_smbclient_patches()},
        )

        failures = [(r.domain, r.details.get("code")) for r in run.results if r.status == "FAIL"]
        self.assertIn(("computer", "device_unreachable"), failures)
        self.assertEqual(
            [r.domain for r in run.results if r.status == "FAIL" and "does not work" in r.message], ["computer"],
        )

    def test_run_doctor_checks_reports_a_missing_smbclient_once_without_ssh(self) -> None:
        # Without SSH only the LAN checks would use smbclient, and they could only report it missing again.
        listing = mock.Mock(return_value=self.smb_listing_result())
        missing = CheckResult("FAIL", "missing local tool smbclient, please install smbclient on your computer")
        run = self.run_doctor_with_mocks(
            local_tools=[missing],
            ssh_login=mock.Mock(status="FAIL", message="ssh refused"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing,
                "timecapsulesmb.checks.smb.local_smb_client": mock.Mock(return_value=smbclient_here(path=None)),
            },
        )

        listing.assert_not_called()
        self.assertEqual([r for r in run.results if "local tool smbclient" in r.message], [missing])

    def test_run_doctor_checks_does_not_test_smbclient_when_smb_checks_are_skipped(self) -> None:
        # Skipping the SMB checks is how people get past a broken smbclient; it must not fail doctor.
        listing = mock.Mock(return_value=self.smb_listing_result())
        patches = self.broken_smbclient_patches()
        run = self.device_smb_run(listing, skip_smb=True, extra_patches=patches)

        patches["timecapsulesmb.checks.smb.local_smb_client"].return_value.self_test.assert_not_called()
        self.assertFalse([result for result in run.results if "does not work" in result.message])

    def test_run_doctor_checks_fails_the_device_when_its_ssh_tunnel_cannot_open(self) -> None:
        # Deploy needs SSH too, so the device is not green without it.
        listing = mock.Mock(return_value=self.smb_listing_result())
        run = self.device_smb_run(
            listing,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.ssh_local_forward": mock.Mock(side_effect=SshError("tunnel refused")),
            },
        )

        failure = next(result for result in run.results if result.details.get("code") == "device_smb_tunnel_failed")
        self.assertEqual((failure.status, failure.domain), ("FAIL", "device"))
        self.assertEqual(failure.details["ssh_failure"], "remote_error")
        self.assertIn("tunnel refused", failure.message)
        # This computer's LAN listing still runs, without file operations.
        listing.assert_called_once()

    def test_run_doctor_checks_blames_this_computer_when_its_ssh_cannot_open_the_tunnel(self) -> None:
        # The tunnel failed on this computer (no address could listen, ssh would
        # not run, ssh crashed, or a filter here dropped it): the device was
        # never asked, so its Samba is not marked failed and the LAN checks do
        # the file operations. The details say which kind of failure it was.
        cases = {
            "cannot listen": (SshClientError(
                "This computer could not listen on local port 2445 for an SSH forward: bind [127.0.0.1]:2445: Permission denied"
            ), "ssh_client_failed"),
            "would not run": (SshClientConfigError("Could not start local SSH client: not found"), "ssh_client_failed"),
            "crashed": (SshClientCrashedError(signal.SIGSEGV), "local_network_filtered"),
            "filtered": (
                SshLocalNetworkFilteredError("This computer dropped the connection before it reached the device."),
                "local_network_filtered",
            ),
        }
        for name, (error, ssh_failure) in cases.items():
            with self.subTest(name):
                listing = mock.Mock(return_value=self.smb_listing_result())
                file_ops = mock.Mock(return_value=[CheckResult("PASS", "file ops ok")])
                run = self.device_smb_run(
                    listing,
                    extra_patches={
                        "timecapsulesmb.checks.doctor_steps.ssh_local_forward": mock.Mock(side_effect=error),
                        "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops,
                    },
                )

                failure = next(result for result in run.results if result.details.get("code") == "device_smb_tunnel_failed")
                self.assertEqual((failure.status, failure.domain), ("FAIL", "computer"))
                self.assertEqual(failure.message, f"authenticated SMB checks could not open an SSH tunnel: {error}")
                self.assertEqual(failure.details["ssh_failure"], ssh_failure)
                not_checked = next(result for result in run.results if result.details.get("code") == "device_smb_not_checked")
                self.assertEqual((not_checked.status, not_checked.domain), ("WARN", "device"))
                self.assertIn("the SSH tunnel did not open (see this computer's checks)", not_checked.message)
                listing.assert_called_once()
                file_ops.assert_called_once()
                self.assertNotEqual(file_ops.call_args.kwargs.get("port"), 2445)

    def test_run_doctor_checks_fails_an_unreachable_lan_listing_when_nothing_checked_smb(self) -> None:
        # Without SSH, a refused LAN connection is all doctor knows about SMB.
        unreachable = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 10.0.0.2: NT_STATUS_HOST_UNREACHABLE",
            {"attempts": []},
        )
        run = self.run_doctor_with_mocks(
            skip_ssh=True,
            skip_bonjour=True,
            extra_patches={"timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": mock.Mock(return_value=unreachable)},
        )

        result = next(result for result in run.results if result.details.get("code") == "smb_listing_host_unreachable")
        self.assertEqual((result.status, result.domain), ("FAIL", "computer"))
        self.assertTrue(run.fatal)

    def test_run_doctor_checks_fails_the_device_when_its_own_smb_listing_fails(self) -> None:
        # The listing through SSH reaches smbd on the device's loopback: its
        # failure is the device's, whatever this computer's LAN listing says.
        tunnel_failure = CheckResult(
            "FAIL",
            "authenticated SMB listing failed after 1 attempt(s): attempt 1 127.0.0.1: NT_STATUS_BAD_NETWORK_NAME",
            {"attempts": []},
        )
        listing_mock = mock.Mock(side_effect=[tunnel_failure, self.smb_listing_result()])
        file_ops_mock = mock.Mock(return_value=[])

        run = self.run_doctor_with_mocks(
            real_device_smb=True,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_port=mock.Mock(status="PASS", message="445 ok"),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertTrue(run.fatal)
        failure = next(result for result in run.results if result.message == tunnel_failure.message)
        self.assertEqual(failure.domain, "device")
        file_ops_mock.assert_not_called()
        sections = doctor_report(run.results)["sections"]
        self.assertEqual(sections["device"]["status"], "fail")
        self.assertEqual(sections["computer"]["status"], "pass")

    def test_check_authenticated_smb_file_ops_detailed_reports_each_step(self) -> None:
        def fake_run_local_capture(args, timeout=15, **kwargs):
            self.assertEqual(args[0], SMBCLIENT_PATH)
            self.assertEqual(args[1:3], ["-s", "/dev/null"])
            command_text = args[-1]
            if 'get ".sample.txt"' in command_text:
                download_target = Path(command_text.split('get ".sample.txt" "', 1)[1].split('"', 1)[0])
                download_target.write_text("line1\nline2\nline3\nline4-updated\n", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")
            if 'get ".sample-renamed.txt"' in command_text and 'get ".sample-copy.txt"' in command_text:
                renamed_target = Path(command_text.split('get ".sample-renamed.txt" "', 1)[1].split('"', 1)[0])
                copy_target = Path(command_text.split('get ".sample-copy.txt" "', 1)[1].split('"', 1)[0])
                renamed_target.write_text("line1\nline2\nline3\nline4-updated\n", encoding="utf-8")
                copy_target.write_text("line1\nline2\nline3\nline4-updated\n", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")
            if 'get ".sample-renamed.txt"' in command_text:
                download_target = Path(command_text.split('get ".sample-renamed.txt" "', 1)[1].split('"', 1)[0])
                download_target.write_text("line1\nline2\nline3\nline4-updated\n", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")
            if 'get ".sample-copy.txt"' in command_text:
                download_target = Path(command_text.split('get ".sample-copy.txt" "', 1)[1].split('"', 1)[0])
                download_target.write_text("line1\nline2\nline3\nline4-updated\n", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")
            if 'del ".sample-copy.txt"; ls' in command_text:
                return subprocess.CompletedProcess(args, 0, ".sample-renamed.txt\n", "")
            if command_text == "ls":
                return subprocess.CompletedProcess(args, 0, "Public\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                results = check_authenticated_smb_file_ops_detailed("admin", "pw", "server.local", "Data")
        self.assertEqual([result.status for result in results], ["PASS"] * 10)
        self.assertEqual(
            [result.message for result in results],
            [
                "SMB directory create works for admin@server.local/Data",
                "SMB file create works for admin@server.local/Data",
                "SMB file overwrite/edit works for admin@server.local/Data",
                "SMB file read works for admin@server.local/Data",
                "SMB file rename works for admin@server.local/Data",
                "SMB file copy works for admin@server.local/Data",
                "SMB file delete works for admin@server.local/Data",
                "SMB directory ls list works for admin@server.local/Data",
                "SMB directory delete works for admin@server.local/Data",
                "SMB final cleanup check passed for admin@server.local/Data",
            ],
        )

    def test_check_authenticated_smb_file_ops_detailed_reports_initial_timeout(self) -> None:
        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch(
                "timecapsulesmb.checks.smb.run_local_capture",
                side_effect=subprocess.TimeoutExpired(cmd=["smbclient"], timeout=20),
            ):
                results = check_authenticated_smb_file_ops_detailed("admin", "pw", "server.local", "Data")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "FAIL")
        self.assertEqual(results[0].message, "SMB directory create timed out for admin@server.local/Data")

    def test_check_authenticated_smb_file_ops_detailed_preserves_passes_before_later_timeout(self) -> None:
        def fake_run_local_capture(args, timeout=15, **kwargs):
            command_text = args[-1]
            if 'get ".sample.txt"' in command_text:
                raise subprocess.TimeoutExpired(cmd=args, timeout=timeout)
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                results = check_authenticated_smb_file_ops_detailed("admin", "pw", "server.local", "Data")

        self.assertEqual(
            [(result.status, result.message) for result in results],
            [
                ("PASS", "SMB directory create works for admin@server.local/Data"),
                ("PASS", "SMB file create works for admin@server.local/Data"),
                ("PASS", "SMB file overwrite/edit works for admin@server.local/Data"),
                ("FAIL", "SMB file read timed out for admin@server.local/Data"),
            ],
        )

    def test_check_authenticated_smb_file_ops_detailed_surfaces_nt_status_over_smb1_fallback_noise(self) -> None:
        # smbclient prints the real NT status on stdout and misleading SMB1
        # fallback noise as the last stderr line; the failure message must keep
        # the NT status and the details must preserve both streams.
        nt_status_line = "NT_STATUS_INVALID_PARAMETER opening remote file .sample.txt"
        smb1_noise = "smb1cli_req_writev_submit: called for dialect[SMB3_11] server[server.local]"

        def fake_run_local_capture(args, timeout=15, **kwargs):
            command_text = args[-1]
            if 'put "' in command_text:
                return subprocess.CompletedProcess(args, 1, f"{nt_status_line}\n", f"session setup ok\n{smb1_noise}\n")
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                results = check_authenticated_smb_file_ops_detailed("admin", "pw", "server.local", "Data")

        self.assertEqual(
            [(result.status, result.message) for result in results],
            [
                ("PASS", "SMB directory create works for admin@server.local/Data"),
                ("FAIL", f"SMB file create failed: {nt_status_line}"),
            ],
        )
        failure = results[-1]
        self.assertEqual(failure.details["returncode"], 1)
        self.assertEqual(failure.details["stdout_tail"], nt_status_line)
        self.assertEqual(failure.details["stderr_tail"], f"session setup ok\n{smb1_noise}")

    def test_check_authenticated_smb_file_ops_detailed_directory_create_failure_prefers_nt_status(self) -> None:
        def fake_run_local_capture(args, timeout=15, **kwargs):
            command_text = args[-1]
            if 'mkdir "' in command_text:
                return subprocess.CompletedProcess(
                    args,
                    1,
                    "NT_STATUS_MEDIA_WRITE_PROTECTED making remote directory\n",
                    "smb1cli_req_writev_submit: called for dialect[SMB3_11] server[server.local]\n",
                )
            self.fail(f"unexpected smbclient invocation after mkdir failure: {command_text}")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                results = check_authenticated_smb_file_ops_detailed("admin", "pw", "server.local", "Data")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "FAIL")
        self.assertEqual(
            results[0].message,
            "SMB directory create failed: NT_STATUS_MEDIA_WRITE_PROTECTED making remote directory",
        )
        self.assertEqual(results[0].details["returncode"], 1)
        self.assertIn("stderr_tail", results[0].details)

    def test_check_authenticated_smb_file_ops_detailed_failure_without_nt_status_uses_last_line(self) -> None:
        def fake_run_local_capture(args, timeout=15, **kwargs):
            command_text = args[-1]
            if 'put "' in command_text:
                return subprocess.CompletedProcess(args, 1, "", "first noise line\nfinal error line\n")
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                results = check_authenticated_smb_file_ops_detailed("admin", "pw", "server.local", "Data")

        failure = results[-1]
        self.assertEqual(failure.status, "FAIL")
        self.assertEqual(failure.message, "SMB file create failed: final error line")
        self.assertNotIn("stdout_tail", failure.details)
        self.assertEqual(failure.details["stderr_tail"], "first noise line\nfinal error line")

    def test_check_authenticated_smb_file_ops_detailed_failure_without_output_reports_returncode(self) -> None:
        def fake_run_local_capture(args, timeout=15, **kwargs):
            command_text = args[-1]
            if 'put "' in command_text:
                return subprocess.CompletedProcess(args, 3, "", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                results = check_authenticated_smb_file_ops_detailed("admin", "pw", "server.local", "Data")

        failure = results[-1]
        self.assertEqual(failure.status, "FAIL")
        self.assertEqual(failure.message, "SMB file create failed: failed with rc=3")
        self.assertEqual(failure.details, {"returncode": 3})

    def test_check_authenticated_smb_listing_uses_neutral_smbclient_config(self) -> None:
        captured_args = None
        captured_env = None

        def fake_run_local_capture(args, timeout=20, **kwargs):
            nonlocal captured_args
            nonlocal captured_env
            captured_args = args
            captured_env = kwargs.get("env")
            return subprocess.CompletedProcess(args, 0, "Disk|Data|\nDisk|Public|\nIPC|IPC$|IPC Service (Samba)\nSMB1 disabled -- no workgroup available\n", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                result = check_authenticated_smb_listing("admin", "pw", "server.local")
        self.assertEqual(result.status, "PASS")
        self.assertIsNotNone(captured_args)
        self.assertEqual(captured_args[:3], [SMBCLIENT_PATH, "-s", "/dev/null"])
        self.assertIsInstance(captured_env, dict)
        self.assertNotIn("KRB5CCNAME", captured_env)
        self.assertNotIn("DYLD_LIBRARY_PATH", captured_env)

    def test_check_authenticated_smb_listing_places_custom_port_before_dash_l_target(self) -> None:
        captured_args = None

        def fake_run_local_capture(args, timeout=20, **kwargs):
            nonlocal captured_args
            captured_args = args
            return subprocess.CompletedProcess(args, 0, "Disk|Data|\nDisk|Public|\nIPC|IPC$|IPC Service (Samba)\nSMB1 disabled -- no workgroup available\n", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                result = check_authenticated_smb_listing(
                    "admin",
                    "pw",
                    "127.0.0.1",
                    port=1445,
                )
        self.assertEqual(result.status, "PASS")
        self.assertEqual(
            captured_args,
            [SMBCLIENT_PATH, "-s", "/dev/null", "-g", "-p", "1445", "-I", "127.0.0.1", "-L", "//127.0.0.1", "-U", "admin%pw"],
        )

    def test_check_authenticated_smb_listing_can_pin_connect_address(self) -> None:
        captured_args = None

        def fake_run_local_capture(args, timeout=20, **kwargs):
            nonlocal captured_args
            captured_args = args
            return subprocess.CompletedProcess(args, 0, "Disk|Data|\nDisk|Public|\nIPC|IPC$|IPC Service (Samba)\nSMB1 disabled -- no workgroup available\n", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                result = check_authenticated_smb_listing(
                    "admin",
                    "pw",
                    SmbClientTarget("server.local", "192.168.1.217"),
                )
        self.assertEqual(result.status, "PASS")
        self.assertEqual(result.details["server"], "server.local")
        self.assertEqual(result.details["ip_address"], "192.168.1.217")
        self.assertEqual(
            captured_args,
            [SMBCLIENT_PATH, "-s", "/dev/null", "-g", "-I", "192.168.1.217", "-L", "//server.local", "-U", "admin%pw"],
        )

    def test_authenticated_smb_listing_passes_a_scoped_server_unbracketed(self) -> None:
        # smbclient fails on [fe80::…%en0] and lists shares for the bare form.
        captured_args = None

        def fake_run_local_capture(args, timeout=30, **kwargs):
            nonlocal captured_args
            captured_args = args
            return subprocess.CompletedProcess(args, 0, "Disk|Data|\nDisk|Public|\nIPC|IPC$|IPC Service (Samba)\nSMB1 disabled -- no workgroup available\n", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                result = check_authenticated_smb_listing(
                    "admin",
                    "pw",
                    SmbClientTarget("fe80::1%en0", "fe80::1%en0"),
                )
        self.assertEqual(result.status, "PASS")
        self.assertEqual(
            captured_args,
            [SMBCLIENT_PATH, "-s", "/dev/null", "-g", "-I", "fe80::1%en0", "-L", "//fe80::1%en0", "-U", "admin%pw"],
        )

    def test_check_authenticated_smb_listing_forwards_custom_port_for_server_lists(self) -> None:
        captured_args = None

        def fake_run_local_capture(args, timeout=30, **kwargs):
            nonlocal captured_args
            captured_args = args
            return subprocess.CompletedProcess(args, 0, "Disk|Data|\nDisk|Public|\nIPC|IPC$|IPC Service (Samba)\nSMB1 disabled -- no workgroup available\n", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                result = check_authenticated_smb_listing("admin", "pw", ["127.0.0.1"], port=2445)
        self.assertEqual(result.status, "PASS")
        self.assertEqual(captured_args[3:6], ["-g", "-p", "2445"])

    def test_parse_nbns_response_reads_single_answer_ipv4(self) -> None:
        packet = (
            b"\x13\x37\x85\x00\x00\x01\x00\x01\x00\x00\x00\x00"
            + b"\x20" + b"FEEFFDFECACACACACACACACACACACAAA" + b"\x00"
            + b"\x00\x20\x00\x01"
            + b"\xc0\x0c\x00\x20\x00\x01\x00\x00\x01,\x00\x06\x00\x00"
            + b"\xc0\xa8\x01\xd9"
        )
        self.assertEqual(parse_nbns_response(packet), NbnsResponse(0, ("192.168.1.217",)))

    def test_parse_nbns_response_reads_every_apple_interface_entry(self) -> None:
        # Apple's wcifsnd in router mode: no question, the full owner name,
        # TTL 0 and one NB entry per registered interface, WAN first.
        for entries in (["203.0.113.5", "10.0.1.1"], ["203.0.113.5", "10.0.1.1", "172.16.42.1"]):
            with self.subTest(entries=entries):
                rdata = b"".join(b"\x00\x00" + socket.inet_aton(address) for address in entries)
                packet = (
                    b"\x13\x37\x85\x00\x00\x00\x00\x01\x00\x00\x00\x00"
                    + _nbns_owner_name("TimeCapsule")
                    + b"\x00\x20\x00\x01\x00\x00\x00\x00" + struct.pack("!H", len(rdata)) + rdata
                )
                self.assertEqual(parse_nbns_response(packet), NbnsResponse(0, tuple(entries)))

    def test_parse_nbns_response_rejects_bad_rdlength(self) -> None:
        for rdlength, rdata in ((0, b""), (7, b"\x00" * 7), (12, b"\x00" * 6)):
            with self.subTest(rdlength=rdlength):
                packet = (
                    b"\x13\x37\x85\x00\x00\x00\x00\x01\x00\x00\x00\x00"
                    + _nbns_owner_name("TimeCapsule")
                    + b"\x00\x20\x00\x01\x00\x00\x00\x00" + struct.pack("!H", rdlength) + rdata
                )
                self.assertIsNone(parse_nbns_response(packet))

    def test_parse_nbns_response_rejects_non_query_opcode_and_requests(self) -> None:
        answer = (
            _nbns_owner_name("TimeCapsule")
            + b"\x00\x20\x00\x01\x00\x00\x00\x00\x00\x06\x00\x00\xc0\xa8\x01\xd9"
        )
        self.assertIsNone(parse_nbns_response(b"\x13\x37\xad\x00\x00\x00\x00\x01\x00\x00\x00\x00" + answer))
        self.assertIsNone(parse_nbns_response(b"\x13\x37\x05\x00\x00\x00\x00\x01\x00\x00\x00\x00" + answer))

    def test_parse_nbns_response_reports_negative_rcode(self) -> None:
        packet = b"\x13\x37\x85\x03\x00\x00\x00\x00\x00\x00\x00\x00" + _nbns_owner_name("TimeCapsule")
        self.assertEqual(parse_nbns_response(packet), NbnsResponse(3))

    def test_parse_nbns_response_returns_none_for_truncated_name(self) -> None:
        packet = (
            b"\x13\x37\x85\x00\x00\x01\x00\x01\x00\x00\x00\x00"
            + b"\x20" + b"FEEFFDFECACACACACACACACACACACAAA"
        )
        self.assertIsNone(parse_nbns_response(packet))

    def test_parse_nbns_response_returns_none_for_truncated_answer_header(self) -> None:
        packet = (
            b"\x13\x37\x85\x00\x00\x01\x00\x01\x00\x00\x00\x00"
            + b"\x20" + b"FEEFFDFECACACACACACACACACACACAAA" + b"\x00"
            + b"\x00\x20\x00\x01"
            + b"\xc0\x0c\x00\x20\x00\x01\x00\x00"
        )
        self.assertIsNone(parse_nbns_response(packet))

    def test_build_nbns_query_has_expected_header_and_question(self) -> None:
        packet = build_nbns_query("TimeCapsule", transaction_id=0x1337)
        self.assertEqual(packet[:2], b"\x13\x37")
        self.assertEqual(packet[2:4], b"\x00\x00")
        self.assertEqual(packet[4:6], b"\x00\x01")
        self.assertEqual(packet[-4:], b"\x00\x20\x00\x01")

    def test_check_nbns_name_resolution_reports_timeout(self) -> None:
        fake_sock = mock.Mock()
        fake_sock.recvfrom.side_effect = TimeoutError()
        with mock.patch("timecapsulesmb.checks.nbns.socket.socket", return_value=fake_sock):
            result = check_nbns_name_resolution("TimeCapsule", "192.168.1.217", "192.168.1.217")
        self.assertEqual(result.status, "FAIL")
        self.assertIn("timed out", result.message)

    def test_check_nbns_name_resolution_without_expected_ip_accepts_the_devices_answer(self) -> None:
        answer = (
            b"\x13\x37\x85\x00\x00\x01\x00\x01\x00\x00\x00\x00"
            + b"\x20" + b"FEEFFDFECACACACACACACACACACACAAA" + b"\x00"
            + b"\x00\x20\x00\x01"
            + b"\xc0\x0c\x00\x20\x00\x01\x00\x00\x01,\x00\x06\x00\x00"
            + b"\xc0\xa8\x01\xda"
        )
        fake_sock = mock.Mock()
        fake_sock.recvfrom.return_value = (answer, ("169.254.155.207", 137))
        with mock.patch("timecapsulesmb.checks.nbns.socket.socket", return_value=fake_sock):
            result = check_nbns_name_resolution("TimeCapsule", "169.254.155.207", None)

        self.assertEqual(result.status, "PASS")
        self.assertIn("at 169.254.155.207 resolved to 192.168.1.218", result.message)
        fake_sock.sendto.assert_called_once_with(mock.ANY, ("169.254.155.207", 137))
        # With an expected address, the same answer is still a mismatch.
        with mock.patch("timecapsulesmb.checks.nbns.socket.socket", return_value=fake_sock):
            result = check_nbns_name_resolution("TimeCapsule", "169.254.155.207", "169.254.155.207")
        self.assertEqual(result.status, "FAIL")

    def test_check_nbns_name_resolution_reports_success(self) -> None:
        fake_sock = mock.Mock()
        fake_sock.recvfrom.return_value = (
            b"\x13\x37\x85\x00\x00\x01\x00\x01\x00\x00\x00\x00"
            + b"\x20" + b"FEEFFDFECACACACACACACACACACACAAA" + b"\x00"
            + b"\x00\x20\x00\x01"
            + b"\xc0\x0c\x00\x20\x00\x01\x00\x00\x01,\x00\x06\x00\x00"
            + b"\xc0\xa8\x01\xd9",
            ("192.168.1.217", 137),
        )
        with mock.patch("timecapsulesmb.checks.nbns.socket.socket", return_value=fake_sock):
            result = check_nbns_name_resolution("TimeCapsule", "192.168.1.217", "192.168.1.217")
        self.assertEqual(result.status, "PASS")
        self.assertIn("192.168.1.217", result.message)
        fake_sock.sendto.assert_called_once()

    def test_check_nbns_name_resolution_rejects_ipv6_expected_ip(self) -> None:
        with mock.patch("timecapsulesmb.checks.nbns.socket.socket") as socket_mock:
            result = check_nbns_name_resolution("TimeCapsule", "fd00::217", "fd00::217")
        self.assertEqual(result.status, "FAIL")
        self.assertIn("NBNS only supports IPv4", result.message)
        socket_mock.assert_not_called()

    def test_check_nbns_name_resolution_names_the_address_it_rejects(self) -> None:
        cases = {
            ("fd00::217", None): "NBNS only supports IPv4 addresses, got fd00::217",
            ("192.168.1.217", "fd00::217"): "NBNS only supports IPv4 addresses, got fd00::217",
            ("capsule.local", None): "NBNS check address is invalid: capsule.local",
            ("192.168.1.217", "bogus"): "NBNS check address is invalid: bogus",
        }
        for (target, expected), message in cases.items():
            with self.subTest(target=target, expected=expected):
                with mock.patch("timecapsulesmb.checks.nbns.socket.socket") as socket_mock:
                    result = check_nbns_name_resolution("TimeCapsule", target, expected)
                self.assertEqual((result.status, result.message), ("FAIL", message))
                socket_mock.assert_not_called()

    def test_check_nbns_name_resolution_reports_wrong_ip(self) -> None:
        fake_sock = mock.Mock()
        fake_sock.recvfrom.return_value = (
            b"\x13\x37\x85\x00\x00\x01\x00\x01\x00\x00\x00\x00"
            + b"\x20" + b"FEEFFDFECACACACACACACACACACACAAA" + b"\x00"
            + b"\x00\x20\x00\x01"
            + b"\xc0\x0c\x00\x20\x00\x01\x00\x00\x01,\x00\x06\x00\x00"
            + b"\xc0\xa8\x01\x10",
            ("192.168.1.217", 137),
        )
        with mock.patch("timecapsulesmb.checks.nbns.socket.socket", return_value=fake_sock):
            result = check_nbns_name_resolution("TimeCapsule", "192.168.1.217", "192.168.1.217")
        self.assertEqual(result.status, "FAIL")
        self.assertIn("resolved to 192.168.1.16", result.message)

    def _nbns_check_with_reply(self, packet: bytes, expected_ip: str = "10.0.1.1"):
        fake_sock = mock.Mock()
        fake_sock.recvfrom.return_value = (packet, (expected_ip, 137))
        with mock.patch("timecapsulesmb.checks.nbns.socket.socket", return_value=fake_sock):
            return check_nbns_name_resolution("TimeCapsule", expected_ip, expected_ip)

    def test_check_nbns_name_resolution_passes_router_mode_answer_listing_lan_second(self) -> None:
        rdata = b"\x00\x00" + socket.inet_aton("203.0.113.5") + b"\x00\x00" + socket.inet_aton("10.0.1.1")
        result = self._nbns_check_with_reply(
            b"\x13\x37\x85\x00\x00\x00\x00\x01\x00\x00\x00\x00" + _nbns_owner_name("TimeCapsule")
            + b"\x00\x20\x00\x01\x00\x00\x00\x00\x00\x0c" + rdata
        )
        self.assertEqual(result.status, "PASS")
        self.assertEqual(result.message, "NBNS query for 'TimeCapsule' resolved to 10.0.1.1 (also lists 203.0.113.5)")

    def test_check_nbns_name_resolution_never_matches_ipv6_extension_answer(self) -> None:
        # An 18-byte IPv6 extension answer happens to be three 6-byte entries;
        # its bytes must never be read as the device's IPv4 address.
        result = self._nbns_check_with_reply(
            b"\x13\x37\x85\x00\x00\x01\x00\x01\x00\x00\x00\x00"
            + b"\x20" + b"FEEFFDFECACACACACACACACACACACAAA" + b"\x00"
            + b"\x00\x20\x00\x01"
            + b"\xc0\x0c\x00\x20\x00\x01\x00\x00\x01,\x00\x12\x00\x00"
            + socket.inet_pton(socket.AF_INET6, "fd00::217"),
            expected_ip="192.168.1.217",
        )
        self.assertEqual(result.status, "FAIL")
        self.assertIn("expected 192.168.1.217", result.message)

    def test_check_nbns_name_resolution_reports_negative_response(self) -> None:
        result = self._nbns_check_with_reply(
            b"\x13\x37\x85\x03\x00\x00\x00\x00\x00\x00\x00\x00" + _nbns_owner_name("TimeCapsule")
        )
        self.assertEqual(result.status, "FAIL")
        self.assertEqual(result.message, "NBNS query for 'TimeCapsule' returned a negative response (rcode 3)")
        self.assertEqual(result.details, {"code": NBNS_NEGATIVE_RESPONSE_CODE, "rcode": 3})

    def test_check_nbns_name_resolution_reports_invalid_response(self) -> None:
        result = self._nbns_check_with_reply(b"\x13\x37\x85")
        self.assertEqual(result.status, "FAIL")
        self.assertEqual(result.message, "NBNS query for 'TimeCapsule' returned an invalid response")

    # Trimmed from `/sbin/ifconfig -a` on the NetBSD 6 and NetBSD 4 LAN devices.
    IFCONFIG_NETBSD6 = """bcmeth1: flags=ffffe802<BROADCAST,SIMPLEX,LINK1,LINK2,MULTICAST> metric 0 mtu 1500
	options=80000<LRO4>
	ether 80:ea:96:e6:58:68
bcmeth0: flags=ffffe943<UP,BROADCAST,RUNNING,PROMISC,SIMPLEX,LINK1,LINK2,MULTICAST> metric 0 mtu 1500
	options=80000<LRO4>
	extra flag=1<NOINET6>
lo0: flags=ffff8049<UP,LOOPBACK,RUNNING,MULTICAST> metric 0 mtu 33188
	extra flag=0<>
	inet 127.0.0.1 netmask 0xff000000 
	inet6 ::1 prefixlen 128 
	inet6 fe80::1%lo0 prefixlen 64 scopeid 0x3 
bridge0: flags=ffffe043<UP,BROADCAST,RUNNING,LINK1,LINK2,MULTICAST> metric 0 mtu 1500
	extra flag=2<PFQUICKPASS>
	ether 80:ea:96:e6:58:68
	inet6 fe80::82ea:96ff:fee6:5868%bridge0 prefixlen 64 scopeid 0x9 
	inet 192.168.1.218 netmask 0xffffff00 broadcast 192.168.1.255
	inet 169.254.155.207 netmask 0xffff0000 broadcast 169.254.255.255
	member: wlan0 flags=3<LEARNING,DISCOVER>
	member: bcmeth0 flags=3<LEARNING,DISCOVER>
bridge1: flags=ffffe043<UP,BROADCAST,RUNNING,LINK1,LINK2,MULTICAST> metric 0 mtu 1500
	member: vlan0 flags=3<LEARNING,DISCOVER>
"""
    IFCONFIG_NETBSD4 = """mgi1: flags=e802<BROADCAST,SIMPLEX,LINK1,LINK2,MULTICAST> metric 0 mtu 1500
	ether e8:8d:28:58:f1:5c
lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> metric 0 mtu 33172
	inet 127.0.0.1 netmask 0xff000000 
bridge0: flags=e043<UP,BROADCAST,RUNNING,LINK1,LINK2,MULTICAST> metric 0 mtu 1500
	inet6 fe80::ea8d:28ff:fe58:f15c%bridge0 prefixlen 64 scopeid 0x9 
	inet 192.168.1.10 netmask 0xffffff00 broadcast 192.168.1.255
	inet6 2600:1700:83b7:20f:ea8d:28ff:fe58:f15c prefixlen 64 autoconf 
	inet 169.254.147.85 netmask 0xffff0000 broadcast 169.254.255.255
	member: wlan0 flags=3<LEARNING,DISCOVER>
bridge1: flags=e002<BROADCAST,LINK1,LINK2,MULTICAST> metric 0 mtu 1500
"""

    def test_parse_ifconfig_keeps_the_routable_lan_address_on_netbsd6(self) -> None:
        self.assertEqual(
            parse_ifconfig_ipv4_entries(self.IFCONFIG_NETBSD6),
            (DeviceIpv4Entry("bridge0", "192.168.1.218", "255.255.255.0", "192.168.1.255"),),
        )

    def test_parse_ifconfig_keeps_the_routable_lan_address_on_netbsd4(self) -> None:
        entries = parse_ifconfig_ipv4_entries(self.IFCONFIG_NETBSD4)
        self.assertEqual(entries, (DeviceIpv4Entry("bridge0", "192.168.1.10", "255.255.255.0", "192.168.1.255"),))
        self.assertEqual(entries[0].network, "192.168.1.0/24")

    def test_parse_ifconfig_keeps_a_link_local_address_when_it_is_the_only_one(self) -> None:
        text = (
            "bridge0: flags=e043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 169.254.147.85 netmask 0xffff0000 broadcast 169.254.255.255\n"
        )
        self.assertEqual(
            parse_ifconfig_ipv4_entries(text),
            (DeviceIpv4Entry("bridge0", "169.254.147.85", "255.255.0.0", "169.254.255.255"),),
        )

    def test_parse_ifconfig_skips_interfaces_wcifsnd_does_not_use(self) -> None:
        text = (
            "lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> metric 0 mtu 33172\n"
            "\tinet 127.0.0.1 netmask 0xff000000 broadcast 127.255.255.255\n"
            "bridge1: flags=e002<BROADCAST,LINK1,LINK2,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 10.0.2.1 netmask 0xffffff00 broadcast 10.0.2.255\n"
            "ppp0: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> metric 0 mtu 1492\n"
            "\tinet 198.51.100.4 -> 198.51.100.1 netmask 0xffffffff\n"
        )
        self.assertEqual(parse_ifconfig_ipv4_entries(text), ())

    def test_parse_ifconfig_keeps_each_alias_as_its_own_entry(self) -> None:
        text = (
            "bridge0: flags=e043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 10.0.1.1 netmask 0xffffff00 broadcast 10.0.1.255\n"
            "\tinet alias 10.0.5.1 netmask 0xffffff00 broadcast 10.0.5.255\n"
        )
        self.assertEqual(
            [entry.address for entry in parse_ifconfig_ipv4_entries(text)],
            ["10.0.1.1", "10.0.5.1"],
        )

    def test_parse_ifconfig_keeps_router_mode_wan_and_lan_in_interface_order(self) -> None:
        text = (
            "bcmeth1: flags=ffffe843<UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 203.0.113.7 netmask 0xffffff00 broadcast 203.0.113.255\n"
            "bridge0: flags=ffffe043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 10.0.1.1 netmask 0xffffff00 broadcast 10.0.1.255\n"
        )
        self.assertEqual(
            [(entry.interface, entry.network) for entry in parse_ifconfig_ipv4_entries(text)],
            [("bcmeth1", "203.0.113.0/24"), ("bridge0", "10.0.1.0/24")],
        )

    def test_parse_ifconfig_reads_dotted_netmasks_and_derives_a_missing_broadcast(self) -> None:
        text = (
            "bridge0: flags=e043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 192.168.28.229 netmask 255.255.252.0\n"
        )
        self.assertEqual(
            parse_ifconfig_ipv4_entries(text),
            (DeviceIpv4Entry("bridge0", "192.168.28.229", "255.255.252.0", "192.168.31.255"),),
        )

    def test_parse_ifconfig_ignores_lines_it_cannot_read(self) -> None:
        text = (
            "bridge0: flags=e043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 999.1.1.1 netmask 0xffffff00 broadcast 999.1.1.255\n"
            "\tinet 10.0.0.2 netmask 0xnothex\n"
            "\tinet 10.0.0.3 netmask 0x00000000\n"
            "\tinet 0.0.0.0 netmask 0xffffff00\n"
            "\tinet 10.0.0.4 netmask 0xff00ff00\n"
            "\tinet 10.0.0.5\n"
            "\tinet6 fd00::2 prefixlen 64\n"
            "pass out proto udp from any to any port = domain keep state\n"
            "\tinet 10.9.9.9 netmask 0xffffff00 broadcast 10.9.9.255\n"
            "\tinet 10.0.0.6 netmask 0xffffff00 broadcast 10.0.0.255\n"
        )
        self.assertEqual(parse_ifconfig_ipv4_entries(text), ())

    def test_parse_ifconfig_follows_wcifsnd_and_drops_link_local_beside_zero(self) -> None:
        # No DHCP server: dhclient-script's 0.0.0.0 rules out the 169.254
        # address, and 0.0.0.0 itself is never answered on.
        no_lease = (
            "bridge0: flags=ffffe043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 0.0.0.0 netmask 0x0 broadcast 255.255.255.255\n"
            "\tinet alias 169.254.155.207 netmask 0xffff0000 broadcast 169.254.255.255\n"
        )
        self.assertEqual(parse_ifconfig_ipv4_entries(no_lease), ())
        self.assertEqual(parse_ifconfig_ipv4_entries(no_lease.replace("\tinet 0.0.0.0 netmask 0x0 broadcast 255.255.255.255\n", "")),
                         (DeviceIpv4Entry("bridge0", "169.254.155.207", "255.255.0.0", "169.254.255.255"),))
        # An address this parser cannot read still counts as another address.
        unreadable = no_lease.replace("inet 0.0.0.0 netmask 0x0 broadcast 255.255.255.255", "inet 10.0.0.3 netmask 0x00000000")
        self.assertEqual(parse_ifconfig_ipv4_entries(unreadable), ())
        # The rule is per interface: another interface's zero changes nothing here.
        two = (
            "bcmeth1: flags=ffffe843<UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 0.0.0.0 netmask 0x0 broadcast 255.255.255.255\n"
            "bridge0: flags=ffffe043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 169.254.155.207 netmask 0xffff0000 broadcast 169.254.255.255\n"
        )
        self.assertEqual([entry.address for entry in parse_ifconfig_ipv4_entries(two)], ["169.254.155.207"])

    def test_ipv4_address_kind_names_each_kind_without_the_address(self) -> None:
        cases = {
            "0.0.0.0": "zero",
            "127.0.0.1": "loopback",
            "169.254.147.85": "link_local",
            "10.0.1.1": "private",
            "172.16.42.1": "private",
            "192.168.1.10": "private",
            "203.0.113.7": "public",
            "8.8.8.8": "public",
            "999.1.1.1": None,
            "fe80::1": None,
            "": None,
        }
        for address, kind in cases.items():
            with self.subTest(address=address):
                self.assertEqual(ipv4_address_kind(address), kind)

    def test_parse_ifconfig_interface_ipv4_keeps_dhclients_zero_address_beside_link_local(self) -> None:
        # A device with no DHCP server: dhclient-script's PREINIT leaves
        # 0.0.0.0 on bridge0, link_local adds its 169.254 alias.
        text = (
            "bridge0: flags=ffffe043<UP,BROADCAST,RUNNING,LINK1,LINK2,MULTICAST> metric 0 mtu 1500\n"
            "\tinet6 fe80::82ea:96ff:fee6:5868%bridge0 prefixlen 64 scopeid 0x9 \n"
            "\tinet 0.0.0.0 netmask 0x0 broadcast 255.255.255.255\n"
            "\tinet 169.254.155.207 netmask 0xffff0000 broadcast 169.254.255.255\n"
        )
        self.assertEqual(
            parse_ifconfig_interface_ipv4(text),
            (DeviceInterfaceIpv4("bridge0", "0xffffe043", ("zero", "link_local")),),
        )

    def test_parse_ifconfig_interface_ipv4_lists_up_interfaces_and_aliases_in_order(self) -> None:
        self.assertEqual(
            parse_ifconfig_interface_ipv4(self.IFCONFIG_NETBSD4),
            (DeviceInterfaceIpv4("bridge0", "0xe043", ("private", "link_local")),),
        )
        text = (
            "bcmeth1: flags=ffffe843<UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 203.0.113.7 netmask 0xffffff00 broadcast 203.0.113.255\n"
            "bridge0: flags=E043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 10.0.1.1 netmask 0xffffff00 broadcast 10.0.1.255\n"
            "\tinet alias 10.0.5.1 netmask 0xffffff00 broadcast 10.0.5.255\n"
        )
        self.assertEqual(parse_ifconfig_interface_ipv4(text), (
            DeviceInterfaceIpv4("bcmeth1", "0xffffe843", ("public",)),
            DeviceInterfaceIpv4("bridge0", "0xe043", ("private", "private")),
        ))

    def test_parse_ifconfig_interface_ipv4_leaves_out_down_loopback_and_addressless_interfaces(self) -> None:
        text = (
            "lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> metric 0 mtu 33172\n"
            "\tinet 127.0.0.1 netmask 0xff000000\n"
            "bridge1: flags=e002<BROADCAST,LINK1,LINK2,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 10.0.2.1 netmask 0xffffff00 broadcast 10.0.2.255\n"
            "wlan0: flags=8843<UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST> metric 0 mtu 1500\n"
            "\tinet6 fe80::1%wlan0 prefixlen 64 scopeid 0x3\n"
            "pass out proto udp from any to any port = domain keep state\n"
            "\tinet 10.9.9.9 netmask 0xffffff00\n"
            "ppp0: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> metric 0 mtu 1492\n"
            "\tinet 198.51.100.4 -> 198.51.100.1 netmask 0xffffffff\n"
            "\tinet 999.1.1.1 netmask 0xffffffff\n"
        )
        # ppp0 is UP and not loopback, so it is listed; its unreadable line is not.
        self.assertEqual(parse_ifconfig_interface_ipv4(text), (DeviceInterfaceIpv4("ppp0", "0x8051", ("public",)),))

    def test_link_plan_ipv4_kinds_reads_only_the_links_sharing_smb(self) -> None:
        plan = _parse_link_plan(router_plan(wan_ipv4="203.0.113.7"))
        self.assertEqual(link_plan_ipv4_kinds(plan), {"bridge0": ["private", "link_local"]})
        shared_wan = _parse_link_plan(router_plan(wan_ipv4="203.0.113.7", wan_mask="smb,adisk"))
        self.assertEqual(link_plan_ipv4_kinds(shared_wan), {"mgi1": ["public"], "bridge0": ["private", "link_local"]})
        zero_alias = _parse_link_plan(router_plan().replace(
            "addr: link=9 family=inet addr=10.0.1.1 prefix=24", "addr: link=9 family=inet addr=0.0.0.0 prefix=0"))
        self.assertEqual(link_plan_ipv4_kinds(zero_alias), {"bridge0": ["zero", "link_local"]})
        self.assertEqual(link_plan_ipv4_kinds(_parse_link_plan(router_plan(lan_mask="none"))), {})
        self.assertEqual(link_plan_ipv4_kinds(None), {})
        self.assertEqual(link_plan_ipv4_kinds({"links": "bad", "addresses": []}), {})

    def test_apple_nbns_client_on_subnet_follows_wcifsnd_broadcast_match(self) -> None:
        device = DeviceIpv4Entry("bridge0", "192.168.28.229", "255.255.255.0", "192.168.28.255")
        wide = DeviceIpv4Entry("bridge0", "192.168.28.229", "255.255.248.0", "192.168.31.255")
        wan = DeviceIpv4Entry("bcmeth1", "192.168.24.1", "255.255.255.0", "192.168.24.255")
        cases = (
            ((device,), "192.168.24.102", False),
            ((wide,), "192.168.24.102", True),
            ((device,), "192.168.28.17", True),
            ((device, wan), "192.168.24.102", True),
            ((), "192.168.24.102", False),
        )
        for entries, client, expected in cases:
            with self.subTest(entries=entries, client=client):
                self.assertEqual(apple_nbns_client_on_subnet(entries, client), expected)

    def test_apple_nbns_client_on_subnet_compares_the_stored_broadcast(self) -> None:
        # wcifsnd compares the interface's own broadcast, not one derived from its mask.
        odd = DeviceIpv4Entry("bridge0", "10.0.0.2", "255.255.255.0", "10.0.0.0")
        self.assertFalse(apple_nbns_client_on_subnet((odd,), "10.0.0.50"))

    def test_parse_ifconfig_networks_lists_both_families_on_both_devices(self) -> None:
        self.assertEqual(parse_ifconfig_networks(self.IFCONFIG_NETBSD6), ("192.168.1.0/24",))
        self.assertEqual(parse_ifconfig_networks(self.IFCONFIG_NETBSD4), ("192.168.1.0/24", "2600:1700:83b7:20f::/64"))

    def test_parse_ifconfig_networks_keeps_up_interfaces_and_drops_link_local_and_unreadable_lines(self) -> None:
        text = (
            "lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> metric 0 mtu 33172\n"
            "\tinet 127.0.0.1 netmask 0xff000000\n"
            "\tinet6 ::1 prefixlen 128\n"
            "bcmeth1: flags=ffffe843<UP,BROADCAST,RUNNING,SIMPLEX,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 203.0.113.7 netmask 0xffffff00 broadcast 203.0.113.255\n"
            "bridge0: flags=ffffe043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 10.0.1.1 netmask 0xffffff00 broadcast 10.0.1.255\n"
            "\tinet 169.254.147.85 netmask 0xffff0000 broadcast 169.254.255.255\n"
            "\tinet6 fe80::1%bridge0 prefixlen 64 scopeid 0x9\n"
            "\tinet6 fd00::2 prefixlen 64\n"
            "\tinet6 fd00::3 prefixlen 64\n"
            "\tinet6 nonsense prefixlen 64\n"
            "\tinet6 2001:db8::1 prefixlen 999\n"
            "bridge1: flags=e002<BROADCAST,LINK1,LINK2,MULTICAST> metric 0 mtu 1500\n"
            "\tinet 10.0.2.1 netmask 0xffffff00 broadcast 10.0.2.255\n"
            "\tinet6 2001:db8:2::1 prefixlen 64\n"
        )

        self.assertEqual(parse_ifconfig_networks(text), ("203.0.113.0/24", "10.0.1.0/24", "fd00::/64"))

    def test_probe_device_networks_reads_ifconfig_once_for_both_uses(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        with mock.patch(
            "timecapsulesmb.device.probe.run_ssh",
            return_value=subprocess.CompletedProcess([], 0, self.IFCONFIG_NETBSD4, ""),
        ) as run_ssh_mock:
            result = probe_device_networks_conn(connection)

        run_ssh_mock.assert_called_once()
        self.assertEqual(run_ssh_mock.call_args.args, (connection, "/sbin/ifconfig -a"))
        self.assertEqual(result.networks, ("192.168.1.0/24", "2600:1700:83b7:20f::/64"))
        self.assertEqual(
            result.ipv4_subnets,
            DeviceIpv4SubnetsProbeResult((DeviceIpv4Entry("bridge0", "192.168.1.10", "255.255.255.0", "192.168.1.255"),)),
        )

    def test_probe_device_networks_reports_errors_and_ipv6_only_devices(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        ipv6_only = (
            "bridge0: flags=e043<UP,BROADCAST,RUNNING,MULTICAST> metric 0 mtu 1500\n"
            "\tinet6 2001:db8:1::5 prefixlen 64\n"
        )
        cases = (
            (mock.Mock(side_effect=SshCommandTimeout("timed out")), DeviceNetworksProbeResult(error="ifconfig timed out")),
            (mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "")), DeviceNetworksProbeResult(error="ifconfig exited 1")),
            (mock.Mock(return_value=subprocess.CompletedProcess([], 0, ipv6_only, "")),
             DeviceNetworksProbeResult(networks=("2001:db8:1::/64",))),
        )
        for run_ssh_mock, expected in cases:
            with self.subTest(expected=expected):
                with mock.patch("timecapsulesmb.device.probe.run_ssh", run_ssh_mock):
                    result = probe_device_networks_conn(connection)
                self.assertEqual(result, expected)
                # NBNS keeps seeing the same errors as before.
                self.assertEqual(
                    result.ipv4_subnets.error,
                    expected.error or "ifconfig listed no broadcast IPv4 address",
                )

    def test_probe_device_ipv4_subnets_reads_ifconfig(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        with mock.patch(
            "timecapsulesmb.device.probe.run_ssh",
            return_value=subprocess.CompletedProcess([], 0, self.IFCONFIG_NETBSD6, ""),
        ) as run_ssh_mock:
            result = probe_device_networks_conn(connection).ipv4_subnets

        # /sbin is not on the device's ssh PATH.
        run_ssh_mock.assert_called_once()
        self.assertEqual(run_ssh_mock.call_args.args, (connection, "/sbin/ifconfig -a"))
        self.assertIsNone(result.error)
        self.assertEqual([entry.network for entry in result.entries], ["192.168.1.0/24"])

    def test_probe_device_ipv4_subnets_reports_errors(self) -> None:
        connection = SshConnection("root@10.0.0.2", "pw", "-o foo")
        cases = (
            (mock.Mock(return_value=subprocess.CompletedProcess([], 127, "", "not found")), "ifconfig exited 127"),
            (mock.Mock(side_effect=SshCommandTimeout("timed out")), "ifconfig timed out"),
            (mock.Mock(return_value=subprocess.CompletedProcess([], 0, self.IFCONFIG_NETBSD4.split("bridge0")[0], "")),
             "ifconfig listed no broadcast IPv4 address"),
        )
        for run_ssh_mock, error in cases:
            with self.subTest(error=error):
                with mock.patch("timecapsulesmb.device.probe.run_ssh", run_ssh_mock):
                    result = probe_device_networks_conn(connection).ipv4_subnets
                self.assertEqual(result, DeviceIpv4SubnetsProbeResult(error=error))

    def test_run_doctor_checks_checks_nbns_without_flash_preference(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": mock.Mock(return_value=CheckResult("PASS", "native nbns ok")),
            },
        )
        self.assertFalse(run.fatal)
        nbns_result = next(result for result in run.results if "native nbns ok" in result.message)
        self.assertEqual(nbns_result.status, "PASS")
        nbns_index = run.results.index(nbns_result)
        listing_index = next(i for i, result in enumerate(run.results) if result.message == "listing ok")
        self.assertLess(nbns_index, listing_index)

    def test_run_doctor_checks_checks_nbns_automatically(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        nbns_mock = mock.Mock(return_value=mock.Mock(status="PASS", message="nbns ok"))
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\nxattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            runtime_naming_identity=self.runtime_identity_from_values(values),
            skip_bonjour=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_usb_printer_conn": mock.Mock(return_value=UsbPrinterProbeResult(present=False, name=None)),
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": nbns_mock,
            },
        )
        self.assertFalse(run.fatal)
        nbns_result = next(result for result in run.results if result.message == "nbns ok")
        self.assertEqual(nbns_result.status, "PASS")
        nbns_index = run.results.index(nbns_result)
        listing_index = next(i for i, result in enumerate(run.results) if result.message == "listing ok")
        self.assertLess(nbns_index, listing_index)
        nbns_mock.assert_called_once_with("TimeCapsule", "10.0.0.2", "10.0.0.2")

    def test_run_doctor_checks_uses_discovered_ipv4_for_hostname_target_nbns(self) -> None:
        values = {
            "TC_HOST": "root@timecapsule.local",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        nbns_mock = mock.Mock(return_value=mock.Mock(status="PASS", message="nbns ok"))
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\nxattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            runtime_naming_identity=self.runtime_identity_from_values(values),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_usb_printer_conn": mock.Mock(return_value=UsbPrinterProbeResult(present=False, name=None)),
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": self.dual_stack_discovery(),
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": nbns_mock,
            },
        )
        self.assertFalse(run.fatal)
        self.assertEqual(next(result for result in run.results if result.message == "nbns ok").status, "PASS")
        nbns_mock.assert_called_once_with("TimeCapsule", "10.0.0.2", "10.0.0.2")

    def test_run_doctor_checks_uses_discovered_ipv4_instead_of_ssh_hostname_for_nbns(self) -> None:
        values = {
            "TC_HOST": "root@wan.example.com",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        nbns_mock = mock.Mock(return_value=mock.Mock(status="PASS", message="nbns ok"))
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\nxattr_tdb:file = /Volumes/dk2/samba4/private/xattr.tdb\n[Data]\n",
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            runtime_naming_identity=self.runtime_identity_from_values(values),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.probe_usb_printer_conn": mock.Mock(return_value=UsbPrinterProbeResult(present=False, name=None)),
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": self.dual_stack_discovery(),
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": nbns_mock,
            },
        )
        self.assertFalse(run.fatal)
        self.assertEqual(next(result for result in run.results if result.message == "nbns ok").status, "PASS")
        nbns_mock.assert_called_once_with("TimeCapsule", "10.0.0.2", "10.0.0.2")

    def test_run_doctor_checks_nbns_prefers_non_link_local_reachable_ipv4(self) -> None:
        nbns_mock = mock.Mock(return_value=mock.Mock(status="PASS", message="nbns ok"))
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
            skip_smb=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": self.dual_stack_discovery(
                    ("169.254.1.2", "10.0.0.2")
                ),
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": nbns_mock,
            },
        )

        self.assertFalse(run.fatal)
        self.assertEqual(
            nbns_mock.call_args_list,
            [
                mock.call("TimeCapsule", "10.0.0.2", "10.0.0.2"),
            ],
        )

    def test_run_doctor_checks_nbns_queries_a_link_local_only_address_for_any_answer(self) -> None:
        # The Mac reaches the device only at its 169.254 address (another IPv4
        # subnet of the same wire); the device answers with its LAN address.
        nbns_mock = mock.Mock(return_value=mock.Mock(status="PASS", message="nbns ok"))
        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
            skip_smb=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": self.dual_stack_discovery(
                    ("169.254.1.2",)
                ),
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": nbns_mock,
            },
        )

        self.assertFalse(run.fatal)
        self.assertEqual(nbns_mock.call_args_list, [mock.call("TimeCapsule", "169.254.1.2", None)])

    def test_run_doctor_checks_pins_authenticated_smb_to_runtime_addresses(self) -> None:
        listing_result_v4 = CheckResult(
            "PASS",
            "authenticated SMB listing works for admin@timecapsulesamba4.local via 10.0.0.2",
            {
                "server": "timecapsulesamba4.local",
                "ip_address": "10.0.0.2",
                "disk_shares": ["Data"],
                "attempts": [],
            },
        )
        listing_result_v6 = CheckResult(
            "PASS",
            "authenticated SMB listing works for admin@timecapsulesamba4.local via fd00::2",
            {
                "server": "timecapsulesamba4.local",
                "ip_address": "fd00::2",
                "disk_shares": ["Data"],
                "attempts": [],
            },
        )
        listing_mock = mock.Mock(side_effect=[listing_result_v4, listing_result_v6])
        file_ops_mock = mock.Mock(return_value=[mock.Mock(status="PASS", message="file ops ok")])

        run = self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": self.dual_stack_discovery(),
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertFalse(run.fatal)
        self.assertEqual(
            [call.args[2] for call in listing_mock.call_args_list],
            [
                [SmbClientTarget("timecapsulesamba4.local", "10.0.0.2")],
                [SmbClientTarget("timecapsulesamba4.local", "fd00::2")],
            ],
        )
        self.assertTrue(all(call.kwargs["port"] == 445 for call in listing_mock.call_args_list))
        # SSH works, so the device changes files itself; the LAN only lists.
        file_ops_mock.assert_not_called()

    def test_run_doctor_checks_warns_when_only_routable_ipv6_authenticated_listing_fails(self) -> None:
        listing_v4 = CheckResult(
            "PASS",
            "authenticated SMB listing works over IPv4",
            {
                "server": "timecapsulesamba4.local",
                "ip_address": "10.0.0.2",
                "disk_shares": ["Data"],
                "attempts": [],
            },
        )
        listing_v6 = CheckResult(
            "FAIL",
            "authenticated SMB listing failed over IPv6: NT_STATUS_INVALID_NETWORK_RESPONSE",
            {
                "attempts": [
                    {
                        "server": "timecapsulesamba4.local",
                        "ip_address": "fd00::2",
                        "outcome": "error",
                        "failure": "NT_STATUS_INVALID_NETWORK_RESPONSE",
                    }
                ]
            },
        )
        listing_mock = mock.Mock(side_effect=[listing_v4, listing_v6])
        file_ops_mock = mock.Mock(return_value=[CheckResult("PASS", "file ops ok")])

        run = self.run_doctor_with_mocks(
            ssh_login=CheckResult("PASS", "ssh ok"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": self.dual_stack_discovery(),
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertFalse(run.fatal)
        ipv6_warning = next(result for result in run.results if "authenticated SMB IPv6 listing failed" in result.message)
        self.assertEqual(ipv6_warning.status, "WARN")
        self.assertEqual(listing_mock.call_count, 2)
        # SSH works, so the device changes files itself; the LAN only lists.
        file_ops_mock.assert_not_called()

    def test_run_doctor_checks_uses_working_ipv6_when_client_has_no_ipv4_route(self) -> None:
        routes = {
            "10.0.0.2": RouteSelection("unavailable", error="no route", error_number=51),
            "fd00::2": RouteSelection("available", source="fd00::9"),
        }
        port_mock = mock.Mock(return_value=CheckResult("PASS", "SMB reachable at fd00::2:445"))
        listing_result = CheckResult(
            "PASS",
            "authenticated SMB listing works over IPv6",
            {
                "server": "timecapsulesamba4.local",
                "ip_address": "fd00::2",
                "disk_shares": ["Data"],
                "attempts": [],
            },
        )
        listing_mock = mock.Mock(return_value=listing_result)
        file_ops_mock = mock.Mock(return_value=[CheckResult("PASS", "file ops ok")])

        run = self.run_doctor_with_mocks(
            ssh_login=CheckResult("PASS", "ssh ok"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
            smb_port=REAL_SMB_PORT_CHECK,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": self.dual_stack_discovery(),
                "timecapsulesmb.checks.doctor_steps.select_route_to_address": mock.Mock(side_effect=routes.__getitem__),
                "timecapsulesmb.checks.doctor_steps.check_smb_port": port_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": listing_mock,
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertFalse(run.fatal)
        port_mock.assert_called_once_with("fd00::2")
        self.assertEqual(
            listing_mock.call_args.args[2],
            [SmbClientTarget("timecapsulesamba4.local", "fd00::2")],
        )
        # SSH works, so the device changes files itself; the LAN only lists.
        file_ops_mock.assert_not_called()

    def test_run_doctor_checks_passes_ipv6_only_listing_when_smbclient_exits_1_after_the_table(self) -> None:
        # The only address this computer reaches is IPv6, and the device's name
        # has no IPv4 address here: smbclient -L lists the shares, then exits
        # 1 for the workgroup step. The listing worked.
        routes = {
            "10.0.0.2": RouteSelection("unavailable", error="no route", error_number=51),
            "fd00::2": RouteSelection("available", source="fd00::9"),
        }
        smbclient_calls: list[list[str]] = []

        def fake_smbclient(args, timeout=20, **kwargs):
            smbclient_calls.append(args)
            return subprocess.CompletedProcess(
                args,
                1,
                "Disk|Data|\nIPC|IPC$|IPC Service (Samba)\n"
                "timecapsulesamba4.local is an IPv6 address -- no workgroup available\n",
                "",
            )

        run = self.run_doctor_with_mocks(
            ssh_login=CheckResult("PASS", "ssh ok"),
            xattr_result=CheckResult("PASS", "xattr ok"),
            read_active_smb_conf="[global]\n    netbios name = TimeCapsule\n[Data]\n",
            smb_port=REAL_SMB_PORT_CHECK,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.discover_smb_services_detailed": self.dual_stack_discovery(),
                "timecapsulesmb.checks.doctor_steps.select_route_to_address": mock.Mock(side_effect=routes.__getitem__),
                "timecapsulesmb.checks.doctor_steps.check_smb_port": mock.Mock(
                    return_value=CheckResult("PASS", "SMB reachable at fd00::2:445"),
                ),
                "timecapsulesmb.checks.smb.run_local_capture": mock.Mock(side_effect=fake_smbclient),
            },
        )

        self.assertFalse(run.fatal)
        self.assertEqual(len(smbclient_calls), 1)
        self.assertEqual(smbclient_calls[0][-4:-2], ["-L", "//timecapsulesamba4.local"])
        self.assertIn("fd00::2", smbclient_calls[0])
        listing = next(result for result in run.results if result.message.startswith("authenticated SMB listing"))
        self.assertEqual(
            (listing.status, listing.message),
            ("PASS", "authenticated SMB listing works for admin@timecapsulesamba4.local via fd00::2"),
        )
        self.assertEqual(listing.details["disk_shares"], ["Data"])
        self.assertFalse([result for result in run.results if result.status != "PASS" and "SMB listing" in result.message])


    def test_run_doctor_checks_changes_files_over_the_lan_pinned_to_the_listed_address_without_ssh(self) -> None:
        # Without SSH nothing checks file operations on the device, so this
        # computer runs them over the LAN, on the address its listing used.
        listing_result = CheckResult(
            "PASS",
            "authenticated SMB listing works for admin@timecapsulesamba4.local via 10.0.0.2",
            {"server": "timecapsulesamba4.local", "ip_address": "10.0.0.2", "disk_shares": ["Data"], "attempts": []},
        )
        file_ops_mock = mock.Mock(return_value=[CheckResult("PASS", "file ops ok")])

        run = self.run_doctor_with_mocks(
            skip_ssh=True,
            skip_bonjour=True,
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_listing": mock.Mock(return_value=listing_result),
                "timecapsulesmb.checks.doctor_steps.check_authenticated_smb_file_ops_detailed": file_ops_mock,
            },
        )

        self.assertFalse(run.fatal)
        run.mocks.device_smb.assert_not_called()
        file_ops_mock.assert_called_once_with(
            "admin",
            "pw",
            "timecapsulesamba4.local",
            "Data",
            port=445,
            ip_address="10.0.0.2",
        )
        file_ops_result = next(result for result in run.results if result.message == "file ops ok")
        self.assertEqual(file_ops_result.domain, "computer")
    def test_run_doctor_checks_browses_once_and_evaluates_both_families(self):
        run, _debug, browse, _diagnostics = self.run_selected_bonjour(self.selected_snapshot())
        self.assertFalse(run.fatal)
        browse.assert_called_once()
        self.assertEqual(browse.call_args.kwargs["target_ip"], "10.0.0.2")
        self.assertTrue(browse.call_args.kwargs["include_related"])
        self.assertTrue(any("Bonjour IPv4: resolved Bonjour host home.local" in r.message for r in run.results))
        self.assertTrue(any("Bonjour IPv6: resolved Bonjour host home.local" in r.message for r in run.results))

    def test_run_doctor_checks_warns_when_nbns_query_fails(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": mock.Mock(
                    side_effect=RuntimeError("NBNS query failed")
                ),
            },
        )
        self.assertFalse(run.fatal)
        nbns_result = next(result for result in run.results if result.status == "WARN" and result.message.startswith("NBNS check skipped:"))
        self.assertIn("NBNS query failed", nbns_result.message)

    def test_run_doctor_checks_warns_when_nbns_query_raises_transport_error(self) -> None:
        values = {
            "TC_HOST": "root@10.0.0.2",
            "TC_PASSWORD": "pw",
            "TC_SSH_OPTS": "-o foo",
            "TC_NET_IFACE": "bridge0",
            "TC_SAMBA_USER": "admin",
            "TC_NETBIOS_NAME": "TimeCapsule",
            "TC_PAYLOAD_DIR_NAME": "samba4",
            "TC_MDNS_INSTANCE_NAME": "Time Capsule Samba 4",
            "TC_MDNS_HOST_LABEL": "timecapsulesamba4",
            "TC_MDNS_DEVICE_MODEL": "TimeCapsule8,119",
            "TC_AIRPORT_SYAP": "119",
        }
        run = self.run_doctor_with_mocks(
            values,
            ssh_login=mock.Mock(status="PASS", message="ssh ok"),
            smb_instance=[],
            smb_listing=self.smb_listing_result(),
            smb_file_ops=[mock.Mock(status="PASS", message="file ops ok")],
            mdns_probe=mock.Mock(ready=True, detail="managed mDNS registrant active"),
            extra_patches={
                "timecapsulesmb.checks.doctor_steps.check_nbns_name_resolution": mock.Mock(side_effect=SshError("ssh failed")),
            },
        )
        self.assertFalse(run.fatal)
        nbns_result = next(result for result in run.results if result.status == "WARN" and result.message.startswith("NBNS check skipped:"))
        self.assertIn("ssh failed", nbns_result.message)

    def test_check_authenticated_smb_file_ops_detailed_passes_custom_port_to_smbclient(self) -> None:
        captured_args: list[list[str]] = []

        def fake_run_local_capture(args, timeout=15, **kwargs):
            captured_args.append(args)
            command_text = args[-1]
            if 'get ".sample.txt"' in command_text:
                download_target = Path(command_text.split('get ".sample.txt" "', 1)[1].split('"', 1)[0])
                download_target.write_text("line1\nline2\nline3\nline4-updated\n", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")
            if 'get ".sample-renamed.txt"' in command_text and 'get ".sample-copy.txt"' in command_text:
                renamed_target = Path(command_text.split('get ".sample-renamed.txt" "', 1)[1].split('"', 1)[0])
                copy_target = Path(command_text.split('get ".sample-copy.txt" "', 1)[1].split('"', 1)[0])
                renamed_target.write_text("line1\nline2\nline3\nline4-updated\n", encoding="utf-8")
                copy_target.write_text("line1\nline2\nline3\nline4-updated\n", encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")
            if 'del ".sample-copy.txt"; ls' in command_text:
                return subprocess.CompletedProcess(args, 0, ".sample-renamed.txt\n", "")
            if command_text == "ls":
                return subprocess.CompletedProcess(args, 0, "Public\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                results = check_authenticated_smb_file_ops_detailed("admin", "pw", "127.0.0.1", "Data", port=3445)
        self.assertEqual(len(results), 10)
        self.assertTrue(all(args[:5] == [SMBCLIENT_PATH, "-s", "/dev/null", "-p", "3445"] for args in captured_args))

    def test_check_authenticated_smb_file_ops_detailed_can_pin_connect_address(self) -> None:
        captured_args: list[list[str]] = []

        def fake_run_local_capture(args, timeout=15, **kwargs):
            captured_args.append(args)
            command_text = args[-1]
            if 'get ".sample.txt"' in command_text:
                Path(command_text.split('get ".sample.txt" "', 1)[1].split('"', 1)[0]).write_text(
                    "line1\nline2\nline3\nline4-updated\n",
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(args, 0, "", "")
            if 'get ".sample-renamed.txt"' in command_text and 'get ".sample-copy.txt"' in command_text:
                Path(command_text.split('get ".sample-renamed.txt" "', 1)[1].split('"', 1)[0]).write_text(
                    "line1\nline2\nline3\nline4-updated\n",
                    encoding="utf-8",
                )
                Path(command_text.split('get ".sample-copy.txt" "', 1)[1].split('"', 1)[0]).write_text(
                    "line1\nline2\nline3\nline4-updated\n",
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(args, 0, "", "")
            if 'del ".sample-copy.txt"; ls' in command_text:
                return subprocess.CompletedProcess(args, 0, ".sample-renamed.txt\n", "")
            if command_text == "ls":
                return subprocess.CompletedProcess(args, 0, "Public\n", "")
            return subprocess.CompletedProcess(args, 0, "", "")

        with mock.patch("timecapsulesmb.checks.smb.local_smb_client", return_value=smbclient_here()):
            with mock.patch("timecapsulesmb.checks.smb.run_local_capture", side_effect=fake_run_local_capture):
                results = check_authenticated_smb_file_ops_detailed(
                    "admin",
                    "pw",
                    "server.local",
                    "Data",
                    ip_address="fd00::217",
                )
        self.assertEqual(len(results), 10)
        self.assertTrue(all(args[:5] == [SMBCLIENT_PATH, "-s", "/dev/null", "-I", "fd00::217"] for args in captured_args))

    # The disks MaSt lists: diskd's SMART verdict and each volume's space.

    DISK_CODES = {DOCTOR_CODE_DISK_INFO, DOCTOR_CODE_DISK_SMART_FAILING, DOCTOR_CODE_DISK_INFO_UNAVAILABLE}

    def give_mast(self, text: str, *, status: int = 0, ssh_noise: str = "") -> None:
        self._mast_read.side_effect = None
        self._mast_read.return_value = acp_ran(text, status, ssh_noise=ssh_noise)

    def disk_rows(self, run) -> list[CheckResult]:
        return [result for result in run.results if result.details.get("code") in self.DISK_CODES]

    def run_healthy_doctor(self, **kwargs):
        return self.run_doctor_with_mocks(
            ssh_login=mock.Mock(status="PASS", message="ssh ok"), skip_bonjour=True, skip_smb=True, **kwargs,
        )

    @staticmethod
    def disk(*, builtin=True, smart_status="verified", label="Disk 1", partitions=None) -> MaStDiskSnapshot:
        if partitions is None:
            partitions = (MaStPartitionSnapshot("dk2", "Data", "hfs", 1905681, 8977, 1896704),)
        return MaStDiskSnapshot("sd0", "", None, builtin, partitions, label=label, smart_status=smart_status)

    def test_disk_row_says_smart_status_and_space(self) -> None:
        cases = {
            "internal, verified": (
                self.disk(), "INFO", DOCTOR_CODE_DISK_INFO,
                "Disk 1 (internal): SMART verified. Data: 9.4 GB used, 2.0 TB free of 2.0 TB",
            ),
            "internal, no status": (
                self.disk(smart_status=None), "INFO", DOCTOR_CODE_DISK_INFO,
                "Disk 1 (internal): SMART not reported. Data: 9.4 GB used, 2.0 TB free of 2.0 TB",
            ),
            # diskd checks only the built-in disk, so a USB disk says so too.
            "USB, no status": (
                self.disk(builtin=False, smart_status=None, label="Disk 2"), "INFO", DOCTOR_CODE_DISK_INFO,
                "Disk 2 (USB): SMART not reported. Data: 9.4 GB used, 2.0 TB free of 2.0 TB",
            ),
            "USB that reports": (
                self.disk(builtin=False, label="Disk 2"), "INFO", DOCTOR_CODE_DISK_INFO,
                "Disk 2 (USB): SMART verified. Data: 9.4 GB used, 2.0 TB free of 2.0 TB",
            ),
            "a value diskd has not been seen to give": (
                self.disk(smart_status="unknownStatus"), "INFO", DOCTOR_CODE_DISK_INFO,
                "Disk 1 (internal): SMART unknownStatus. Data: 9.4 GB used, 2.0 TB free of 2.0 TB",
            ),
            "failing": (
                self.disk(smart_status="failing"), "WARN", DOCTOR_CODE_DISK_SMART_FAILING,
                "Disk 1 (internal) reports that it is failing (SMART); copy off the files you need and replace "
                "the disk. Data: 9.4 GB used, 2.0 TB free of 2.0 TB",
            ),
            "USB failing": (
                self.disk(builtin=False, smart_status="failing", label="Disk 2"), "WARN", DOCTOR_CODE_DISK_SMART_FAILING,
                "Disk 2 (USB) reports that it is failing (SMART); copy off the files you need and replace "
                "the disk. Data: 9.4 GB used, 2.0 TB free of 2.0 TB",
            ),
            "no label": (
                self.disk(label=None), "INFO", DOCTOR_CODE_DISK_INFO,
                "sd0 (internal): SMART verified. Data: 9.4 GB used, 2.0 TB free of 2.0 TB",
            ),
        }
        for case, (disk, status, code, message) in cases.items():
            with self.subTest(case):
                result = _disk_health_result(disk)
                self.assertEqual((result.status, result.details["code"], result.message), (status, code, message))
                self.assertEqual(
                    {key: result.details[key] for key in ("disk", "builtin", "smart_status")},
                    {"disk": "sd0", "builtin": disk.builtin, "smart_status": disk.smart_status},
                )

    def test_disk_row_lists_every_volume_with_space_whatever_its_format(self) -> None:
        partitions = (
            MaStPartitionSnapshot("dk2", "Data", "hfs", 1905681, 1392180, 513501),
            # FAT32 USB disks mount through mount_msdos.
            MaStPartitionSnapshot("dk3", "", "msdos", 15000, 1000, 14000),
            # Not mounted: diskd reports no space, or none at all.
            MaStPartitionSnapshot("dk4", "Gone", "hfs", 1000, 0, 0),
            MaStPartitionSnapshot("dk5", "No sizes", "hfs"),
            MaStPartitionSnapshot("dk6", "No size", "hfs", None, 1, 1),
            MaStPartitionSnapshot("dk7", "Zero size", "hfs", 0, 1, 1),
        )
        self.assertEqual(
            _disk_health_result(self.disk(partitions=partitions)).message,
            "Disk 1 (internal): SMART verified. Data: 1.5 TB used, 538.4 GB free of 2.0 TB; "
            "dk3: 1.0 GB used, 14.7 GB free of 15.7 GB",
        )

    def test_disk_row_without_space_ends_at_its_smart_status(self) -> None:
        for partitions in ((), (MaStPartitionSnapshot("dk2", "Data", "hfs", 1000, 0, 0),)):
            with self.subTest(partitions=partitions):
                self.assertEqual(_disk_health_result(self.disk(partitions=partitions)).message,
                                 "Disk 1 (internal): SMART verified")

    def test_decimal_size_picks_the_unit_finder_would(self) -> None:
        self.assertEqual(
            [_decimal_size(mib) for mib in (0, 1, 900, 953, 954, 953674, 953675, 1905681)],
            # Just under a unit rounds up into it, never to "1000.0".
            ["0.0 MB", "1.0 MB", "943.7 MB", "1.0 GB", "1.0 GB", "1.0 TB", "1.0 TB", "2.0 TB"],
        )

    def test_doctor_lists_each_disk_mast_reports(self) -> None:
        self.give_mast(disk_lists.mast_text(*disk_lists.netbsd6_internal_and_usb()))
        debug_fields: dict[str, object] = {}
        run = self.run_healthy_doctor(debug_fields=debug_fields)

        rows = self.disk_rows(run)
        self.assertEqual([(row.status, row.message) for row in rows], [
            ("INFO", "Disk 1 (internal): SMART verified. AirPort Disk: 1.5 TB used, 538.4 GB free of 2.0 TB"),
            ("INFO", "Disk 2 (USB): SMART not reported. 4TB: 77.6 GB used, 3.9 TB free of 4.0 TB"),
        ])
        self.assertTrue(all(row.domain == "device" for row in rows))
        self.assertEqual([(row.details["disk"], row.details["builtin"]) for row in rows], [("wd0", True), ("sd0", False)])
        # One read; it never asks ACPd anything else.
        self._mast_read.assert_called_once()
        self.assertEqual(acp_key(self._mast_read.call_args.args[1]), "MaSt")
        # Telemetry gets every disk whole: label, model, firmware, diskd's
        # state, and each volume's name and sizes. Never the serial number.
        health = debug_fields["disk_health"]
        self.assertIsNone(health["error"])
        self.assertEqual(
            [(disk["device"], disk["label"], disk["builtin"], disk["smart_status"], disk["model"], disk["revision"],
              disk["soft_disconnected"]) for disk in health["disks"]],
            [("wd0", "Disk 1", True, "verified", "PALP EDH DTS0200MD00 1", "PA45", False),
             ("sd0", "Disk 2", False, None, "WD", "1014", False)],
        )
        self.assertEqual(health["disks"][0]["partitions"][0], {
            "device": "dk2", "name": "AirPort Disk", "format": "hfs",
            "size_mib": 1905681, "used_mib": 1392180, "free_mib": 513501, "users": 1,
            "uuid": "0a000000-0000-0000-0000-000000000002",
        })
        self.assertNotIn("SERIAL6", json.dumps(health))

    def test_doctor_reads_mast_behind_lines_the_ssh_client_printed(self) -> None:
        self.give_mast(disk_lists.mast_text(*disk_lists.netbsd6_internal_and_usb()),
                       ssh_noise="Warning: Permanently added '10.0.0.2' (RSA) to the list of known hosts.\n")
        rows = self.disk_rows(self.run_healthy_doctor())
        self.assertEqual([row.details["code"] for row in rows], [DOCTOR_CODE_DISK_INFO, DOCTOR_CODE_DISK_INFO])

    def test_doctor_lists_no_disks_for_a_device_without_any(self) -> None:
        # An AirPort Extreme with nothing plugged in: acp prints an empty array.
        debug_fields: dict[str, object] = {}
        run = self.run_healthy_doctor(debug_fields=debug_fields)
        self.assertEqual(self.disk_rows(run), [])
        self._mast_read.assert_called_once()
        self.assertEqual(debug_fields["disk_health"], {"error": None, "disks": []})

    def test_a_failing_disk_warns_without_failing_the_checkup(self) -> None:
        baseline = self.run_healthy_doctor()
        self.give_mast(disk_lists.mast_text(*disk_lists.netbsd6_internal_and_usb("failing")))
        run = self.run_healthy_doctor()

        self.assertEqual([row.status for row in self.disk_rows(run)], ["WARN", "INFO"])
        self.assertEqual(run.fatal, baseline.fatal)
        self.assertIn(DOCTOR_CODE_DISK_SMART_FAILING, doctor_report(run.results)["sections"]["device"]["warn_codes"])

    # Debug logging: the running Samba's config decides, not the saved profile.

    def debug_rows(self, run) -> list[CheckResult]:
        return [result for result in run.results if result.details.get("code") == DOCTOR_CODE_DEBUG_LOGGING_ON]

    def test_debug_logging_on_the_device_warns_without_failing_the_checkup(self) -> None:
        baseline = self.run_healthy_doctor()
        run = self.run_healthy_doctor(
            read_active_smb_conf=DEFAULT_ACTIVE_SMB_CONF.replace("[global]\n", "[global]\n    log level = 10\n"),
        )

        self.assertEqual([row.status for row in self.debug_rows(run)], ["WARN"])
        self.assertEqual(
            self.debug_rows(run)[0].message,
            "debug logging is on, which slows the device down; "
            "disable debug logging unless you are troubleshooting a problem",
        )
        self.assertEqual(run.fatal, baseline.fatal)
        self.assertIn(DOCTOR_CODE_DEBUG_LOGGING_ON, doctor_report(run.results)["sections"]["device"]["warn_codes"])

    def test_no_debug_warning_without_a_global_log_level(self) -> None:
        for name, conf in (
            ("debug logging off", DEFAULT_ACTIVE_SMB_CONF),
            ("only in a share", DEFAULT_ACTIVE_SMB_CONF + "    log level = 10\n"),
            ("unreadable", ""),
        ):
            with self.subTest(name):
                self.assertEqual(self.debug_rows(self.run_healthy_doctor(read_active_smb_conf=conf)), [])

    def test_doctor_says_when_mast_cannot_be_read_and_goes_on(self) -> None:
        prefix = "Attempt to read Apple ACPd's MaSt to get disk information failed: "
        failed = failed_get("MaSt").strip()
        ssh_warning = "Warning: Permanently added '10.0.0.2' (RSA) to the list of known hosts.\n"
        cases = {
            "transport error": (dict(side_effect=SshError("connection reset")), "connection reset"),
            "timeout": (dict(side_effect=SshCommandTimeout("Timed out waiting for ssh command")),
                        "Timed out waiting for ssh command"),
            "ended on the device": (
                dict(text="", status=143), "acp -q MaSt got no answer from the device's AirPort service within 30 seconds"),
            "failed get": (dict(text=failed_get("MaSt"), ssh_noise=ssh_warning), failed),
            "another failure": (dict(text="### can't create socket\n", status=1), "acp exited with status 1: ### can't create socket"),
            "an empty line": (dict(text="\n"), "no output"),
            "no acp": (dict(text="sh: /usr/bin/acp: not found\n", status=127), "sh: /usr/bin/acp: not found"),
        }
        for case, (probe, reason) in cases.items():
            with self.subTest(case):
                if "side_effect" in probe:
                    self._mast_read.side_effect = probe["side_effect"]
                else:
                    self.give_mast(**probe)
                debug_fields: dict[str, object] = {}
                run = self.run_healthy_doctor(debug_fields=debug_fields)

                rows = self.disk_rows(run)
                self.assertEqual([(row.status, row.details["code"], row.message) for row in rows],
                                 [("INFO", DOCTOR_CODE_DISK_INFO_UNAVAILABLE, prefix + reason)])
                self.assertEqual(debug_fields["disk_health"], {"error": reason, "disks": []})
                # The checks after it still ran.
                self.assertIn("diskd RPC: getVolumeCounts answered", [result.message for result in run.results])

    def test_doctor_says_when_mast_is_not_a_plist_it_can_read(self) -> None:
        prefix = "Attempt to read Apple ACPd's MaSt to get disk information failed: "
        cases = {
            "not a plist": ("not a plist\n", "MaSt is not a list of disks: not a plist"),
            "a dictionary": (plist({"MaSt": []}), "MaSt is not a list of disks"),
            "partitions not an array": (
                plist([{"deviceName": "wd0", "partitions": "dk2"}]), "MaSt is not a list of disks"),
            "a plist cut off": ("<?xml version=\"1.0\"?>\n<plist><array><dict>",
                                "acp's plist cannot be read: no element found: line 2, column 20"),
        }
        for case, (output, reason) in cases.items():
            with self.subTest(case):
                self.give_mast(output)
                debug_fields: dict[str, object] = {}
                rows = self.disk_rows(self.run_healthy_doctor(debug_fields=debug_fields))

                self.assertEqual([row.details["code"] for row in rows], [DOCTOR_CODE_DISK_INFO_UNAVAILABLE])
                self.assertTrue(rows[0].message.startswith(prefix))
                error = debug_fields["disk_health"]["error"]
                self.assertEqual(rows[0].message, prefix + error)
                self.assertEqual(debug_fields["disk_health"]["disks"], [])
                self.assertEqual(error, reason)

    def test_disks_are_listed_ahead_of_checks_that_stop_doctor(self) -> None:
        # Apple's diskd reports the disks whether or not the runtime is installed.
        self.give_mast(disk_lists.mast_text(*disk_lists.netbsd6_internal_and_usb()))
        not_installed = self.run_healthy_doctor(deployed_config_present=False)
        missing = next(problem for problem in DISK_PAYLOAD_PROBLEMS if problem.token == "payload=missing")
        payload_missing, _ = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(12.0, "manager started 12s ago", payload_problems=(missing,)), (),
        )
        not_mounting, _ = self.run_doctor_with_disk_errors(
            ManagerStartupAgeProbeResult(14400.0, "manager started 14400s ago", unmounted_since=1260), (),
        )
        for name, run in (("not installed", not_installed), ("payload missing", payload_missing),
                          ("disk not mounting", not_mounting)):
            with self.subTest(name):
                self.assertTrue(run.fatal)
                rows = self.disk_rows(run)
                self.assertEqual(len(rows), 2)
                first_fail = next(i for i, result in enumerate(run.results) if result.status == "FAIL")
                self.assertLess(run.results.index(rows[-1]), first_fail)

    def test_doctor_reads_no_mast_when_acpd_is_gone_or_ssh_is_skipped(self) -> None:
        with mock.patch("timecapsulesmb.device.acpd.acpd_answers", return_value=False), \
                mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=self.QUIT_LISTING):
            acpd_gone = self.run_doctor_with_process_snapshot(f"{self.HEALTHY_SMBD_ROW}\n{self.QUIT_LISTING}")
        self.assertTrue(acpd_gone.fatal)
        self._mast_read.assert_not_called()

        self.run_doctor_with_mocks(skip_ssh=True, skip_bonjour=True, skip_smb=True)
        self._mast_read.assert_not_called()

    def test_doctor_does_not_ask_an_acpd_that_quit_while_samba_serves(self) -> None:
        # Doctor goes on past it, but acp would only wait out its timeout.
        serving = f"  107 1 15 S 0 select 0:00.32 sshd\n{self.HEALTHY_SMBD_ROW}\ntcapsule-ps: end"
        with mock.patch("timecapsulesmb.device.acpd.read_processes", return_value=serving):
            run = self.run_doctor_with_process_snapshot(serving)

        self.assertEqual([result.details["acpd_problem"] for result in self.apple_acpd_failures(run)], ["quit"])
        self._mast_read.assert_not_called()
        self.assertEqual(
            [(row.details["code"], row.message) for row in self.disk_rows(run)],
            [(DOCTOR_CODE_DISK_INFO_UNAVAILABLE,
              "Attempt to read Apple ACPd's MaSt to get disk information failed: Apple ACPd is not answering")],
        )
        self.assertEqual(run.debug_fields["disk_health"], {"error": "Apple ACPd is not answering", "disks": []})

    def test_disk_health_skips_only_an_acpd_that_cannot_answer_acp(self) -> None:
        # Each problem as _doctor_check_apple_acpd records it, ahead of this step.
        self.give_mast(disk_lists.mast_text(*disk_lists.netbsd6_internal_and_usb()))
        target = SimpleNamespace(connection=SshConnection("root@10.0.0.2", "pw", ""))
        remote = SimpleNamespace(remote_checks_enabled=True)
        for problem, gone, asked in (("quit", True, False), ("restart_never_happened", True, False),
                                     ("syut_silent", False, False), ("stuck_child", False, True),
                                     ("network_silent", False, True)):
            with self.subTest(problem):
                self._mast_read.reset_mock()
                sink = DoctorSink(on_result=None, debug_fields={})
                sink.add(CheckResult("FAIL", "Apple ACPd is broken", {
                    "code": APPLE_ACPD_BROKEN_CODE, "acpd_problem": problem, "acpd_gone": gone,
                }))

                _doctor_check_disk_health(target, remote, IDLE_PROCESSES, sink)

                self.assertEqual(self._mast_read.called, asked)
                codes = [result.details["code"] for result in sink.results[1:]]
                self.assertEqual(codes, [DOCTOR_CODE_DISK_INFO] * 2 if asked else [DOCTOR_CODE_DISK_INFO_UNAVAILABLE])
        # Another check's FAIL with the same details is not ACPd's.
        sink = DoctorSink(on_result=None, debug_fields={})
        sink.add(CheckResult("FAIL", "other", {"code": "other", "acpd_problem": "syut_silent", "acpd_gone": True}))
        self._mast_read.reset_mock()
        _doctor_check_disk_health(target, remote, IDLE_PROCESSES, sink)
        self._mast_read.assert_called_once()

    def test_only_an_acpd_that_can_answer_acp_is_asked_by_the_later_checks(self) -> None:
        # Four checks that each run acp, and would each wait out its deadline.
        target = SimpleNamespace(connection=SshConnection("root@10.0.0.2", "pw", ""))
        remote = SimpleNamespace(remote_checks_enabled=True)
        checks = {
            "probe_remote_runtime_naming_identity_conn": _doctor_check_runtime_naming_identity,
            "probe_connection_state": _doctor_check_device_compatibility,
            "diskd_rpc_status_conn": _doctor_check_diskd_rpc,
            "probe_usb_printer_conn": lambda *args: _doctor_check_usb_printer(
                args[0], args[1], SimpleNamespace(target=None), args[2]),
        }
        for problem, asked in (("syut_silent", False), ("network_silent", True)):
            for reads, check in checks.items():
                with self.subTest(problem=problem, reads=reads), mock.patch(
                        f"timecapsulesmb.checks.doctor_steps.{reads}", side_effect=OSError("not faked")) as read:
                    sink = DoctorSink(on_result=None, debug_fields={})
                    sink.add(CheckResult("FAIL", "Apple ACPd is broken", {
                        "code": APPLE_ACPD_BROKEN_CODE, "acpd_problem": problem, "acpd_gone": False,
                    }))
                    try:
                        check(target, remote, sink)
                    except OSError:
                        pass
                    self.assertEqual(read.called, asked)
                    if not asked:
                        [_acpd, said] = sink.results
                        self.assertIn("Apple ACPd is not answering", said.message)
                        self.assertNotIn(said.status, {"FAIL", "PASS"})

    def test_disk_health_reads_nothing_without_remote_checks(self) -> None:
        sink = DoctorSink(on_result=None, debug_fields={})
        _doctor_check_disk_health(
            SimpleNamespace(connection=None), SimpleNamespace(remote_checks_enabled=False), IDLE_PROCESSES, sink)
        self._mast_read.assert_not_called()
        self.assertEqual((sink.results, sink.debug_fields), ([], {}))

    def test_disk_health_keeps_no_telemetry_without_debug_fields(self) -> None:
        self.give_mast(disk_lists.mast_text(*disk_lists.netbsd6_internal_and_usb()))
        sink = DoctorSink(on_result=None, debug_fields=None)
        _doctor_check_disk_health(
            SimpleNamespace(connection=None), SimpleNamespace(remote_checks_enabled=True), IDLE_PROCESSES, sink)
        self.assertEqual(len(sink.results), 2)

if __name__ == "__main__":
    unittest.main()


class DiscoveryLogMergeTests(unittest.TestCase):
    # Discovery logs to RAM while smbd is not ready and to the payload after,
    # so the latest registrant plan can be in either file.
    RAM = "remote_diskless_discovery_log_tail"
    PAYLOAD = "remote_discovery_log_tail"
    INCOMPLETE = "registrant: plan incomplete mode=bridge reason=mode"
    VALIDATED = "registrant: plan validated mode=bridge desired=1 [if=9 _smb._tcp]"

    def _plan_line(self, fields: dict[str, str]) -> str:
        from timecapsulesmb.services.doctor import build_mdns_boot_context
        return next(line for line in build_mdns_boot_context(fields) if "registrant" in line)

    def test_newest_plan_wins_when_it_is_in_the_payload_log(self) -> None:
        line = self._plan_line({
            self.RAM: f"2026-09-16 07:35:21 {self.INCOMPLETE}",
            self.PAYLOAD: f"2026-09-16 07:40:00 {self.VALIDATED}",
        })
        self.assertIn("validated", line)

    def test_newest_plan_wins_when_it_is_in_the_ram_log(self) -> None:
        line = self._plan_line({
            self.RAM: f"2026-09-16 07:45:00 {self.INCOMPLETE}",
            self.PAYLOAD: f"2026-09-16 07:40:00 {self.VALIDATED}",
        })
        self.assertIn("incomplete", line)

    def test_either_log_alone_is_summarized_and_no_logs_give_nothing(self) -> None:
        from timecapsulesmb.services.doctor import build_mdns_boot_context
        self.assertIn("validated", self._plan_line({self.RAM: f"2026-09-16 07:40:00 {self.VALIDATED}"}))
        self.assertIn("validated", self._plan_line({self.PAYLOAD: f"2026-09-16 07:40:00 {self.VALIDATED}"}))
        self.assertEqual(build_mdns_boot_context({}), [])
        self.assertEqual(build_mdns_boot_context({self.RAM: None, self.PAYLOAD: 7}), [])


class LegacyMetadataCheckTests(unittest.TestCase):
    """A legacy xattr.tdb still on a mounted volume: metadata no deploy has
    migrated yet, reported as INFO."""

    DISKS = (MaStDiskSnapshot("wd0", "Internal", None, True, (
        MaStPartitionSnapshot("dk1", "APswap", "unknown"),
        MaStPartitionSnapshot("dk2", "Data", "hfs"),
    )), MaStDiskSnapshot("sd0", "USB", None, False, (MaStPartitionSnapshot("dk4", "Photos", "hfs"),)))

    def check(self, found=(), *, enabled=True, error=None):
        sink = DoctorSink(None, None)
        target = SimpleNamespace(connection=object())
        with mock.patch.object(doctor_steps_module, "find_legacy_databases",
                               **({"side_effect": error} if error else {"return_value": found})) as finder:
            doctor_steps_module._doctor_check_legacy_metadata(
                target, SimpleNamespace(remote_checks_enabled=enabled), self.DISKS, sink)
        return sink.results, finder

    def test_a_database_still_there_is_reported_with_its_count(self) -> None:
        found = ("/Volumes/dk2/.samba4/private/xattr.tdb", "/Volumes/dk4/tc-netbsd7/private/xattr.tdb")
        results, finder = self.check(found)
        # Only HFS volumes are looked at.
        self.assertEqual(sorted(finder.call_args.args[1]), ["/Volumes/dk2", "/Volumes/dk4"])
        self.assertEqual([(r.status, r.details) for r in results],
                         [("INFO", {"code": "legacy_metadata_pending", "databases": 2})])
        self.assertIn("/Volumes/dk4/tc-netbsd7/private/xattr.tdb", results[0].message)

    def test_nothing_is_reported_without_a_database_a_reading_or_remote_checks(self) -> None:
        self.assertEqual(self.check(())[0], [])
        self.assertEqual(self.check(error=SshCommandTimeout("timed out"))[0], [])
        results, finder = self.check(("/Volumes/dk2/.samba4/private/xattr.tdb",), enabled=False)
        self.assertEqual(results, [])
        finder.assert_not_called()
