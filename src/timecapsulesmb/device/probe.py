from __future__ import annotations

import ipaddress
import shlex
import subprocess
import time
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Literal, Union

from timecapsulesmb.transport import deadline as transport_deadline
from timecapsulesmb.core.runtime_settings import COMPARED_FLASH_KEYS
from timecapsulesmb.core.smb_config import parse_active_payload_dir, parse_global_option
from timecapsulesmb.device.acp import read_acp_conn
from timecapsulesmb.device.command import ProgramNotStarted
from timecapsulesmb.device.compat import compatibility_from_probe_result
from timecapsulesmb.device.diskd import DiskdHandoff, parse_diskd_handoff
from timecapsulesmb.device.errors import (
    DeviceError,
    DiskPayloadDamagedError,
    DiskPayloadError,
    DiskPayloadMissingError,
    DiskPayloadUnreadableError,
    RsyncDamagedError,
    RsyncMissingError,
    RsyncUnreadableError,
)
from timecapsulesmb.device.processes import (
    PROBE_PROCESS_HELPERS,
    PROCESS_SNAPSHOT_COMMAND,
    PS_CAPTURE_COMMAND,
    STUCK_PROCESS_PS_COMMAND,
    PS_ROWS_FUNCTION,
    acpd_running,
    argv_has_pair,
    describe_uninterruptible,
    listing_complete,
    parse_ps_rows,
    service_role_processes,
    service_unreadable,
)
from timecapsulesmb.core.net import endpoint_host
from timecapsulesmb.integrations import acp
from timecapsulesmb.transport.local import mac_network_filters, tcp_connect_error
from timecapsulesmb.transport.errors import (
    CANNOT_START_PROGRAMS_MESSAGE,
    SshAlgorithmNegotiationError,
    SshAuthenticationError,
    SshCannotForkError,
    SshLocalNetworkFilteredError,
    SshClientError,
    TransportError,
    is_cannot_fork_line,
    ssh_connection_failed,
)
from timecapsulesmb.transport.ssh import (
    SshCommandTimeout,
    SshConnection,
    close_ssh_masters,
    run_ssh,
)
from timecapsulesmb.core.config import (
    AIRPORT_IDENTITIES_BY_MODEL,
    AIRPORT_IDENTITIES_BY_SYAP,
    MAX_DNS_LABEL_BYTES,
    MAX_NETBIOS_NAME_BYTES,
    device_ata_idle_seconds,
)
from timecapsulesmb.discovery.models import normalize_airport_mac

if TYPE_CHECKING:
    from timecapsulesmb.device.compat import DeviceCompatibility
    from timecapsulesmb.services.home_wait import HomeWait


RUNTIME_RAM_ROOT = "/mnt/Memory/samba4"
RUNTIME_SMB_CONF = f"{RUNTIME_RAM_ROOT}/etc/smb.conf"
RUNTIME_RSYNC_BIN = f"{RUNTIME_RAM_ROOT}/sbin/rsync"
RUNTIME_RSYNC_CONF = f"{RUNTIME_RAM_ROOT}/etc/rsyncd.conf"
FLASH_RUNTIME_CONFIG = "/mnt/Flash/tcapsulesmb.conf"
REMOTE_STATE_PROBE_TIMEOUT_SECONDS = 30
REMOTE_LOG_TAIL_LINES = 80

REMOTE_LOG_TAIL_MAX_CHARS = 8192
REMOTE_LOG_TAIL_TIMEOUT_SECONDS = 30
# The listing answers in a second or two on both kernels, even with processes
# stuck on the disk (a second more when a service or diskd is asleep in the
# kernel); taking much longer means the device is short of processes, or one
# of those went to sleep holding its map lock between two reads. The rest of
# the deadline is for a Time Capsule that joins another Wi-Fi network, whose
# link can lose packets for seconds at a time.
PROCESS_SNAPSHOT_TIMEOUT_SECONDS = 30
# A listing without command lines, read after one that timed out.
UNINTERRUPTIBLE_LISTING_TIMEOUT_SECONDS = 30
# A process whose command line a listing did not read (UNREADABLE_COMMAND)
# may hold the role a check looks for: the check says so, never that the role
# is missing. Such a process is nearly always waiting on the disk briefly.
_UNREADABLE_NOTE = "did not show its command line (it may be waiting on the disk)"
MANAGER_UNREADABLE = f"manager could not be identified: a service process {_UNREADABLE_NOTE}"
DISCOVERY_UNREADABLE = f"discovery process could not be identified: a service process {_UNREADABLE_NOTE}"
DISKD_UNREADABLE = f"Apple diskd {_UNREADABLE_NOTE}; its interface was not checked"
SMBD_READINESS_PROBE_TIMEOUT_SECONDS = 30
SMBD_PROBE_TIMED_OUT = "managed smbd readiness probe timed out"
# A check whose process listing failed says this, never that nothing runs.
PROCESS_LIST_FAILED = "the device's process list could not be read"
MDNS_BINARY_PROBE_TIMEOUT_SECONDS = 30
MDNS_BINARY_PROBE_ATTEMPTS = 2
MDNS_PROCESS_TABLE_PROBE_TIMEOUT_SECONDS = 30
MDNS_SOCKET_FAMILIES_PROBE_TIMEOUT_SECONDS = 30
MDNS_FSTAT_PROBE_TIMEOUT_SECONDS = 30
RUNTIME_READINESS_FINAL_ATTEMPTS = 2
NETBSD4_LOGIN_RC_LOCAL_MARKER = b"/mnt/Flash/rc.local"
NETBSD4_LOGIN_PATH = "/etc/rc.d/LOGIN"
REMOTE_RUNTIME_RAM_LOG_PATHS = {
    "remote_rc_local_log_tail": "/mnt/Memory/samba4/var/rc.local.log",
    "remote_manager_log_tail": "/mnt/Memory/samba4/var/runtime.log",
    "remote_rsync_log_tail": "/mnt/Memory/samba4/var/rsync.log",
    "remote_telemetry_log_tail": "/mnt/Memory/samba4/var/telemetry.log",
    # Discovery logs here, not to the payload, whenever smbd is not ready.
    "remote_diskless_discovery_log_tail": "/mnt/Memory/samba4/var/discovery.log",
    # smbd logs here; with debug logging on, and in releases up to v3.9.1, to
    # the payload.
    "remote_smbd_ram_log_tail": "/mnt/Memory/samba4/var/log.smbd",
}
REMOTE_PAYLOAD_LOG_FILENAMES = {
    "remote_smbd_log_tail": "log.smbd",
    "remote_smbd_console_log_tail": "smbd-console.log",
    "remote_discovery_log_tail": "discovery.log",
}
# Whether fstat output ($3) holds command $2's IPv4 and IPv6 wildcard listeners
# on port $1: smbd and rsync each serve both families. When not, it sets
# listener_missing to the family it found no listener for: one of
# DUAL_STACK_MISSING_FAMILIES.
DUAL_STACK_LISTENER_HELPER = r"""dual_stack_listener() {
    port=$1
    command=$2
    has_ipv4=0
    has_ipv6=0
    while IFS= read -r line; do
        case "$line" in
            *"$command"*" internet stream tcp "*\*:"$port"|*"$command"*" internet stream tcp "*"0.0.0.0:$port") has_ipv4=1 ;;
            *"$command"*" internet6 stream tcp "*\*:"$port"|*"$command"*" internet6 stream tcp "*"[::]:$port"|*"$command"*" internet6 stream tcp "*"[*]:$port") has_ipv6=1 ;;
        esac
    done <<EOF
$3
EOF
    if [ "$has_ipv4" -eq 1 ] && [ "$has_ipv6" -eq 1 ]; then
        listener_missing=
        return 0
    fi
    if [ "$has_ipv4" -eq 1 ]; then
        listener_missing=IPv6
    elif [ "$has_ipv6" -eq 1 ]; then
        listener_missing=IPv4
    else
        listener_missing="IPv4 or IPv6"
    fi
    return 1
}
"""
DUAL_STACK_MISSING_FAMILIES = ("IPv4", "IPv6", "IPv4 or IPv6")


def dual_stack_listener_failure(program: str, port: int, families: str) -> str:
    """What a probe says when program has no wildcard listener on port for
    families (one of DUAL_STACK_MISSING_FAMILIES, or the shell's
    $listener_missing)."""
    return f"{program} has no wildcard TCP {port} listener for {families}"


def dual_stack_listener_failures(program: str, port: int) -> frozenset[str]:
    """Every failure dual_stack_listener_failure can report for program."""
    return frozenset(dual_stack_listener_failure(program, port, families) for families in DUAL_STACK_MISSING_FAMILIES)


SMBD_DUAL_STACK_FAILURES = dual_stack_listener_failures("smbd", 445)
RSYNC_DUAL_STACK_PASS = "managed rsync owns IPv4 and IPv6 wildcard TCP 873 listeners"
RSYNC_DUAL_STACK_FAILURES = dual_stack_listener_failures("managed rsync", 873)


SMBD_STATUS_HELPERS = rf'''
    RUNTIME_RAM_ROOT=${{RUNTIME_RAM_ROOT:-/mnt/Memory/samba4}}
    RUNTIME_RAM_SBIN="$RUNTIME_RAM_ROOT/sbin"
    RUNTIME_RAM_PRIVATE="$RUNTIME_RAM_ROOT/private"
    RUNTIME_SERVICE_BIN=${{RUNTIME_SERVICE_BIN:-/mnt/Flash/service}}
    RUNTIME_SMB_CONF_PATH=${{RUNTIME_SMB_CONF_PATH:-{RUNTIME_SMB_CONF}}}
RUNTIME_PERSISTENT_ROOT_PREFIX=${{RUNTIME_PERSISTENT_ROOT_PREFIX:-/Volumes/}}

runtime_smb_conf_present() {{
    [ -f "$RUNTIME_SMB_CONF_PATH" ]
}}

runtime_smbd_binary_present() {{
    [ -x "$RUNTIME_RAM_SBIN/smbd" ]
}}

describe_runtime_smbd_version() {{
    if ! runtime_smbd_binary_present; then
        echo "FAIL:device Samba version unavailable (managed runtime smbd binary missing)"
        return 1
    fi

    smbd_version_output=$("$RUNTIME_RAM_SBIN/smbd" --version 2>&1)
    smbd_version_status=$?
    smbd_version=$(printf '%s\n' "$smbd_version_output" | /usr/bin/sed -n 's/^Version[[:space:]][[:space:]]*//p' | /usr/bin/sed -n '1p')
    if [ "$smbd_version_status" -eq 0 ] && [ -n "$smbd_version" ]; then
        echo "PASS:device Samba version: $smbd_version"
        return 0
    fi

    smbd_version_detail=$(printf '%s\n' "$smbd_version_output" | /usr/bin/sed -n '1p')
    if [ -z "$smbd_version_detail" ]; then
        smbd_version_detail="exit code $smbd_version_status"
    fi
    echo "FAIL:device Samba version unavailable ($smbd_version_detail)"
    return 1
}}

read_smb_conf_value() {{
    key=$1
    if ! runtime_smb_conf_present; then
        return 1
    fi
    /usr/bin/sed -n "s/^[[:space:]]*$key[[:space:]]*=[[:space:]]*//p" "$RUNTIME_SMB_CONF_PATH" | /usr/bin/sed -n '1p'
}}

runtime_passdb_path() {{
    passdb_backend=$(read_smb_conf_value "passdb backend" || true)
    case "$passdb_backend" in
        smbpasswd:*)
            printf '%s\n' "${{passdb_backend#smbpasswd:}}"
            return 0
            ;;
    esac
    return 1
}}

runtime_username_map_path() {{
    read_smb_conf_value "username map"
}}

runtime_xattr_tdb_path() {{
    read_smb_conf_value "xattr_tdb:file"
}}

runtime_share_data_paths() {{
    if ! runtime_smb_conf_present; then
        return 1
    fi
    /usr/bin/sed -n '/^[[:space:]]*[#;]/d;s/^[[:space:]]*[Pp][Aa][Tt][Hh][[:space:]]*=[[:space:]]*//p' "$RUNTIME_SMB_CONF_PATH"
}}

runtime_volume_root_for_data_path() {{
    data_root=$1
    case "$data_root" in
        "$RUNTIME_PERSISTENT_ROOT_PREFIX"*)
            rest=${{data_root#"$RUNTIME_PERSISTENT_ROOT_PREFIX"}}
            device_name=${{rest%%/*}}
            if [ -n "$device_name" ]; then
                printf '%s%s\n' "$RUNTIME_PERSISTENT_ROOT_PREFIX" "$device_name"
                return 0
            fi
            ;;
    esac
    return 1
}}

runtime_share_volume_roots() {{
    seen_roots=""
    share_paths=$(runtime_share_data_paths || true)
    [ -n "$share_paths" ] || return 1
    while IFS= read -r data_root; do
        volume_root=$(runtime_volume_root_for_data_path "$data_root" || true)
        [ -n "$volume_root" ] || continue
        case " $seen_roots " in
            *" $volume_root "*) ;;
            *)
                seen_roots="$seen_roots $volume_root"
                printf '%s\n' "$volume_root"
                ;;
        esac
    done <<EOF
$share_paths
EOF
    [ -n "$seen_roots" ]
}}

capture_df_for_volume_root() {{
    volume_root=$1
    /bin/df -k "$volume_root" 2>/dev/null | /usr/bin/tail -n +2 || true
}}

runtime_share_volumes_mounted() {{
    found=0
    status=0
    for volume_root in $(runtime_share_volume_roots); do
        found=1
        df_line=$(capture_df_for_volume_root "$volume_root")
        case "$df_line" in
            *" $volume_root") ;;
            *) status=1 ;;
        esac
    done
    [ "$found" -eq 1 ] || return 1
    return "$status"
}}

{PROBE_PROCESS_HELPERS}

{DUAL_STACK_LISTENER_HELPER}

describe_managed_smbd_status() {{
    ps_out=$1
    fstat_out=$2
    status=0
    if runtime_smbd_binary_present; then
        echo "PASS:managed runtime smbd binary present"
    else
        echo "FAIL:managed runtime smbd binary missing"
        status=1
    fi
    if runtime_smb_conf_present; then
        echo "PASS:managed runtime smb.conf present"
    else
        echo "FAIL:managed runtime smb.conf missing"
        status=1
    fi
    passdb_path=$(runtime_passdb_path || true)
    if [ "$passdb_path" = "$RUNTIME_RAM_PRIVATE/smbpasswd" ] && [ -f "$passdb_path" ]; then
        echo "PASS:active smb.conf passdb backend uses RAM smbpasswd"
    else
        echo "FAIL:active smb.conf passdb backend is not staged in RAM"
        status=1
    fi
    username_map_path=$(runtime_username_map_path || true)
    if [ "$username_map_path" = "$RUNTIME_RAM_PRIVATE/username.map" ] && [ -f "$username_map_path" ]; then
        echo "PASS:active smb.conf username map uses RAM username.map"
    else
        echo "FAIL:active smb.conf username map is not staged in RAM"
        status=1
    fi
    xattr_tdb_path=$(runtime_xattr_tdb_path || true)
    case "$xattr_tdb_path" in
        "$RUNTIME_PERSISTENT_ROOT_PREFIX"*)
            xattr_tdb_parent=${{xattr_tdb_path%/*}}
            if [ -d "$xattr_tdb_parent" ]; then
                echo "PASS:active smb.conf xattr_tdb:file is persistent"
            else
                echo "FAIL:active smb.conf xattr_tdb:file parent is missing"
                status=1
            fi
            ;;
        *)
            echo "FAIL:active smb.conf xattr_tdb:file is not persistent disk storage"
            status=1
            ;;
    esac
    if runtime_share_volumes_mounted; then
        echo "PASS:all managed share volumes are mounted"
    else
        echo "FAIL:one or more managed share volumes are not mounted"
        status=1
    fi
    if manager_process_present_for_volume "$ps_out"; then
        echo "PASS:manager is running for managed runtime"
    elif [ -n "$role_unreadable" ]; then
        echo "FAIL:{MANAGER_UNREADABLE}"
        status=1
    else
        echo "FAIL:manager is not running for managed runtime"
        status=1
    fi
    if smbd_parent_process_present "$ps_out"; then
        echo "PASS:managed smbd parent process is running"
    else
        echo "FAIL:managed smbd parent process is not running"
        status=1
    fi
    if dual_stack_listener 445 smbd "$fstat_out"; then
        echo "PASS:smbd owns IPv4 and IPv6 wildcard TCP 445 listeners"
    else
        echo "FAIL:{dual_stack_listener_failure("smbd", 445, "$listener_missing")}"
        status=1
    fi
    if ! describe_runtime_smbd_version; then
        status=1
    fi
    return "$status"
}}

'''


class SshAccessStatus(str, Enum):
    OPEN_AUTHENTICATED = "open_authenticated"
    CLOSED = "closed"
    AUTH_REJECTED = "auth_rejected"
    ALGORITHM_NEGOTIATION_FAILED = "algorithm_negotiation_failed"
    TRANSPORT_FAILED = "transport_failed"
    CLIENT_FAILED = "client_failed"
    # This computer dropped the connection (SshLocalNetworkFilteredError).
    LOCAL_NETWORK_FILTERED = "local_network_filtered"
    DEVICE_PROBE_FAILED = "device_probe_failed"
    # The login worked, but the device could not start a program (SshCannotForkError).
    CANNOT_START_PROGRAMS = "cannot_start_programs"


@dataclass(frozen=True)
class ProbeResult:
    ssh_status: SshAccessStatus
    error: str | None
    os_name: str
    os_release: str
    arch: str
    elf_endianness: str
    airport_model: str | None = None
    airport_syap: str | None = None
    elf_endianness_detail: str | None = None
    airport_mac: str | None = None
    # Whether /etc/rc.d/LOGIN runs /mnt/Flash/rc.local at boot: the NetBSD4
    # firmware autostart patch. Stock NetBSD4 firmware does not.
    rc_local_autostart: bool = False
    # For LOCAL_NETWORK_FILTERED: transport.local.mac_network_filters().
    # Left out of the hash: a dict cannot be hashed, and every other field can.
    mac_network_filters: dict[str, object] | None = field(default=None, hash=False)
    # For TRANSPORT_FAILED and CANNOT_START_PROGRAMS: the SSH error itself. An
    # error raised for a timeout keeps the timeout's guidance
    # (transport.errors.bare_timeout), and Checkup asks again after a refusal.
    failure: TransportError | None = field(default=None, hash=False, compare=False)
    # For CLOSED: transport.local.tcp_connect_error's text for port 22. A
    # refused connect is SSH off; one that timed out may be a slow device.
    ssh_port_error: str | None = None
    # For CLOSED: the error that says why, once services.runtime looked into it.
    closed_port_error: Exception | None = field(default=None, hash=False, compare=False)

    @property
    def ssh_port_reachable(self) -> bool:
        return self.ssh_status != SshAccessStatus.CLOSED

    @property
    def ssh_authenticated(self) -> bool:
        return self.ssh_status == SshAccessStatus.OPEN_AUTHENTICATED


@dataclass(frozen=True)
class ProbedDeviceState:
    probe_result: ProbeResult
    compatibility: DeviceCompatibility | None


@dataclass(frozen=True)
class ElfEndiannessProbeResult:
    endianness: str
    detail: str | None = None


@dataclass(frozen=True)
class SshCommandProbeResult:
    ok: bool
    detail: str
    # The transport failure, when ssh did not run the command at all.
    error: TransportError | None = None


@dataclass(frozen=True)
class DeployedVersionProbeResult:
    release_tag: str | None
    cli_version_code: int | None
    detail: str
    # The compared settings (runtime_settings.COMPARED_FLASH_KEYS) the Flash
    # config sets, as (key, value) pairs; a key it does not set is absent.
    # A tuple keeps the result hashable; `installed` reads it by key.
    installed_settings: tuple[tuple[str, str], ...] = ()

    @property
    def installed(self) -> dict[str, str]:
        return dict(self.installed_settings)


# "info" reports an advisory finding that never blocks readiness.
ProbeStepStatus = Literal["pass", "fail", "timeout", "skip", "info"]
NativeNbnsCheck = Literal["required", "advisory"]
RuntimeProbeAttemptPhase = Literal["soft_window", "final_check"]


@dataclass(frozen=True)
class ProbeStepResult:
    id: str
    status: ProbeStepStatus
    detail: str
    timeout_seconds: int | None = None
    duration_seconds: float | None = None
    stdout: str = ""
    stderr: str = ""
    returncode: int | None = None
    # A process listing that timed out: the processes asleep in the kernel
    # (describe_uninterruptible), from a listing without command lines, which
    # is then this step's stdout. Kept out of detail, so the detail stays one
    # text for every such timeout.
    asleep_in_kernel: str = ""

    @property
    def line(self) -> str:
        if self.status == "pass":
            return f"PASS:{self.detail}"
        if self.status == "skip":
            return f"SKIP:{self.detail}"
        if self.status == "info":
            return f"INFO:{self.detail}"
        return f"FAIL:{self.detail}"


@dataclass(frozen=True)
class ReadinessProbeResult:
    ready: bool
    detail: str
    steps: tuple[ProbeStepResult, ...] = ()
    # The parsed `--print-link-plan` output, from the mDNS probe only. Kept out
    # of equality and hashing: it is a dict.
    link_plan: dict[str, object] | None = field(default=None, compare=False)
    # The nbns= state in discovery's process title, from the mDNS probe only.
    nbns_state: str | None = field(default=None, compare=False)

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(step.line for step in self.steps if step.detail)


@dataclass(frozen=True)
class RuntimeProbeAttemptSummary:
    index: int
    phase: RuntimeProbeAttemptPhase
    duration_seconds: float
    ready: bool
    smbd_ready: bool
    mdns_ready: bool
    detail: str
    final_blocker_step: str | None = None
    final_blocker_status: ProbeStepStatus | None = None
    final_blocker_detail: str | None = None


@dataclass(frozen=True)
class ManagedRuntimeProbeResult:
    ready: bool
    detail: str
    smbd: ReadinessProbeResult
    mdns: ReadinessProbeResult
    extra_steps: tuple[ProbeStepResult, ...] = ()
    # File sharing serves (smbd and settled mDNS), whatever rsync, which is
    # optional, does: ready also needs rsync.
    samba_ready: bool = False
    attempts: tuple[RuntimeProbeAttemptSummary, ...] = ()
    soft_timeout_seconds: int | None = None
    final_attempts_allowed: int = 0
    # Whether the manager runs, as the last listing that could tell saw it
    # (ManagerState.present; None when none could).
    manager_present: bool | None = None

    @property
    def steps(self) -> tuple[ProbeStepResult, ...]:
        return self.smbd.steps + self.mdns.steps + self.extra_steps

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(step.line for step in self.steps if step.detail)


@dataclass(frozen=True)
class AirportIdentityProbeResult:
    model: str | None
    syap: str | None
    detail: str
    airport_mac: str | None = None


@dataclass(frozen=True)
class RuntimeNamingIdentityProbeResult:
    system_name: str | None
    hostname: str | None
    mdns_instance_name: str | None
    mdns_host_label: str
    netbios_name: str
    detail: str
    system_dns_name: str | None = None


def probe_device_conn(connection: SshConnection, *, ssh_works: bool = False) -> ProbeResult:
    """What SSH shows of the device. Port 22 is tried first, so one that is
    closed or silent does not cost a login's timeout; `ssh_works` leaves that
    out when a login has just got through. This program's own connects may be
    refused where ssh's are not (checks.connection)."""
    probe_host = connection.host.split("@", 1)[1] if "@" in connection.host else connection.host
    port_error = None if ssh_works else tcp_connect_error(probe_host, 22)
    if port_error is not None:
        return ProbeResult(
            ssh_status=SshAccessStatus.CLOSED,
            error="SSH is not reachable yet.",
            os_name="",
            os_release="",
            arch="",
            elf_endianness="unknown",
            ssh_port_error=port_error,
        )

    try:
        os_name, os_release, arch, rc_local_autostart = _probe_remote_os_info_conn(connection)
        elf_endianness_probe = _probe_remote_elf_endianness_result_conn(connection)
        airport_identity = probe_remote_airport_identity_conn(connection)
    except SshAuthenticationError as exc:
        return ProbeResult(
            ssh_status=SshAccessStatus.AUTH_REJECTED,
            error=str(exc) or "SSH authentication failed.",
            os_name="",
            os_release="",
            arch="",
            elf_endianness="unknown",
        )
    except SshAlgorithmNegotiationError as exc:
        return ProbeResult(
            ssh_status=SshAccessStatus.ALGORITHM_NEGOTIATION_FAILED,
            error=str(exc) or "SSH algorithm negotiation failed.",
            os_name="",
            os_release="",
            arch="",
            elf_endianness="unknown",
        )
    except SshLocalNetworkFilteredError as exc:
        return ProbeResult(
            ssh_status=SshAccessStatus.LOCAL_NETWORK_FILTERED,
            error=str(exc),
            os_name="",
            os_release="",
            arch="",
            elf_endianness="unknown",
            mac_network_filters=mac_network_filters(),
        )
    except SshClientError as exc:
        return ProbeResult(
            ssh_status=SshAccessStatus.CLIENT_FAILED,
            error=str(exc), os_name="", os_release="", arch="", elf_endianness="unknown",
        )
    except SshCannotForkError as exc:
        return ProbeResult(
            ssh_status=SshAccessStatus.CANNOT_START_PROGRAMS,
            error=str(exc), os_name="", os_release="", arch="", elf_endianness="unknown", failure=exc,
        )
    except TransportError as exc:
        return ProbeResult(
            ssh_status=SshAccessStatus.TRANSPORT_FAILED,
            error=str(exc) or "SSH transport failed.",
            os_name="",
            os_release="",
            arch="",
            elf_endianness="unknown",
            failure=exc,
        )
    except DeviceError as exc:
        return ProbeResult(
            ssh_status=SshAccessStatus.DEVICE_PROBE_FAILED,
            error=str(exc) or "Failed to probe device compatibility.",
            os_name="",
            os_release="",
            arch="",
            elf_endianness="unknown",
        )

    return ProbeResult(
        ssh_status=SshAccessStatus.OPEN_AUTHENTICATED,
        error=None,
        os_name=os_name,
        os_release=os_release,
        arch=arch,
        elf_endianness=elf_endianness_probe.endianness,
        airport_model=airport_identity.model,
        airport_syap=airport_identity.syap,
        elf_endianness_detail=elf_endianness_probe.detail,
        airport_mac=airport_identity.airport_mac,
        rc_local_autostart=rc_local_autostart,
    )


def probe_connection_state(connection: SshConnection, *, ssh_works: bool = False) -> ProbedDeviceState:
    probe_result = probe_device_conn(connection, ssh_works=ssh_works)
    compatibility = compatibility_from_probe_result(probe_result)
    return ProbedDeviceState(probe_result=probe_result, compatibility=compatibility)


# Apple's sshd checks the root password with DES crypt, which reads only its
# first 8 characters, while ACPd checks the whole admin password (syPW) on each
# network ACP request. A password with a typo past the 8th character logs in
# over SSH and then fails every ACP reboot with -0x10, so the check is a network
# ACP read, the same kind of request a reboot makes. It reads waMA, the
# device's AirPort MAC, which also tells which device answered.
ACP_IDENTITY_READ_TIMEOUT_SECONDS = 5.0
# A network ACP read sometimes fails while ACPd is busy and works seconds later:
# since v3.0, 17 reads taken just before a reboot timed out with SSH up, and
# those devices answered on a later run. A second read 5 s later costs little.
ACP_IDENTITY_RETRY_DELAY_SECONDS = 5.0
PASSWORD_CHECK_RESULTS = {True: "match", False: "mismatch", None: "unknown"}


@dataclass(frozen=True)
class AirportAcpReading:
    """One network ACP read of the AirPort's MAC, name (syNm) and DNS name (syDN).

    `password_matches` is None when ACP did not answer either read.
    `airport_mac` is None when the device answered but could not read waMA;
    the names are None when the device has none or could not read them.
    `saved_mac`: for a read that failed there, the MAC of the device the
    command is for, so a later read at this address can tell another one.
    `release_held`: a DHCPv6 release of Apple's held ACPd's listener when the
    wait for it was over, which is why this read went unanswered
    (device.dhcp6_release.settled_reading).
    """

    password_matches: bool | None
    airport_mac: str | None = None
    error: str | None = None
    airport_name: str | None = None
    airport_dns_name: str | None = None
    saved_mac: str | None = None
    release_held: bool = False
    peer: str | None = field(default=None, compare=False)

    @property
    def unanswered(self) -> bool:
        """ACP was asked and did not answer. A read without a password has no
        error: it never asked the device."""
        return self.password_matches is None and bool(self.error)


# Every read asks for the names that identify a device as well: one request,
# and ACPd answers a name it cannot read with an error element while the rest
# still follow (integrations.acp.get_properties). syDN comes last: an unset one
# is the error element seen on both firmware families. ACPd builds its Bonjour
# host label from syDN, else syNm (derive_runtime_naming_identity).
AIRPORT_IDENTITY_PROPERTIES = ("waMA", "syNm", "syDN")


def read_airport_acp(host: str, password: str, *, attempts: int = 2) -> AirportAcpReading:
    """The password check reads twice; finding a device reads each address once."""
    target = endpoint_host(host)
    error: str | None = None
    for attempt in range(attempts):
        if attempt:
            transport_deadline.sleep(ACP_IDENTITY_RETRY_DELAY_SECONDS, time.sleep)
        try:
            values = acp.get_properties(target, password, AIRPORT_IDENTITY_PROPERTIES,
                                        timeout=ACP_IDENTITY_READ_TIMEOUT_SECONDS)
        except acp.ACPAuthError:
            return AirportAcpReading(password_matches=False)
        except acp.ACPError as exc:
            error = str(exc)
            continue
        mac = values.get("waMA")
        return AirportAcpReading(
            password_matches=True,
            airport_mac=normalize_airport_mac(mac.hex(":")) if isinstance(mac, bytes) else None,
            peer=getattr(values, "peer", None),
            airport_name=_acp_text(values.get("syNm")),
            airport_dns_name=_acp_text(values.get("syDN")),
        )
    return AirportAcpReading(password_matches=None, error=error)


def _acp_text(value: object) -> str | None:
    """An ACP string property, without the NUL padding some firmware adds.

    Other whitespace stays: Apple advertises syNm byte for byte.
    """
    if not isinstance(value, bytes):
        return None
    return value.decode("utf-8", "replace").rstrip("\0") or None


def read_admin_password(connection: SshConnection) -> AirportAcpReading:
    """The read that tells whether the password is the device's AirPort admin password.

    Unknown, without asking the device, when there is no password.
    """
    if not connection.password:
        return AirportAcpReading(password_matches=None)
    return read_airport_acp(connection.host, connection.password)


def password_check_fields(reading: AirportAcpReading) -> dict[str, object]:
    """Debug fields for a password check; an unknown result says why."""
    fields: dict[str, object] = {"sypw_check": PASSWORD_CHECK_RESULTS[reading.password_matches]}
    if reading.unanswered:
        fields["acp_read_error"] = reading.error[:200]
    return fields


def probe_ssh_command_conn(
    connection: SshConnection,
    command: str,
    *,
    timeout: int = 30,
    expected_stdout_suffix: str | None = None,
    logs_in: bool = True,
) -> SshCommandProbeResult:
    try:
        proc = run_ssh(connection, command, check=False, timeout=timeout, logs_in=logs_in)
    except TransportError as exc:
        return SshCommandProbeResult(ok=False, detail=str(exc), error=exc)
    if proc.returncode == 0:
        stdout = proc.stdout.strip()
        if expected_stdout_suffix is None or stdout.endswith(expected_stdout_suffix):
            return SshCommandProbeResult(ok=True, detail=stdout)
    return SshCommandProbeResult(ok=False, detail=proc.stdout.strip() or f"rc={proc.returncode}")


NETBSD4_AUTOSTART_YES = "rc.local-autostart"
NETBSD4_AUTOSTART_NO = "no-rc.local-autostart"


def _probe_remote_os_info_conn(connection: SshConnection) -> tuple[str, str, str, bool]:
    # The uname triplet, then whether /etc/rc.d/LOGIN runs /mnt/Flash/rc.local.
    # Deploy and fsck reboot a NetBSD4 device; whether its firmware starts the
    # runtime afterwards is read here, before the reboot, in the same command.
    marker = NETBSD4_LOGIN_RC_LOCAL_MARKER.decode("ascii")
    script = (
        "printf '%s\\n%s\\n%s\\n' \"$(uname -s)\" \"$(uname -r)\" \"$(uname -m)\"; "
        f"case \"$(/bin/dd if={NETBSD4_LOGIN_PATH} bs=4096 2>/dev/null)\" in "
        f"*{marker}*) echo {NETBSD4_AUTOSTART_YES} ;; *) echo {NETBSD4_AUTOSTART_NO} ;; esac"
    )
    proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(script)}")
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) < 4 or lines[-1] not in (NETBSD4_AUTOSTART_YES, NETBSD4_AUTOSTART_NO):
        raise DeviceError("Failed to determine remote device OS compatibility.")
    # SSH client warnings from user config can be emitted before command stdout.
    # The probe command's own output is the trailing four lines.
    return lines[-4], lines[-3], lines[-2], lines[-1] == NETBSD4_AUTOSTART_YES


def _probe_remote_elf_endianness_result_conn(connection: SshConnection, path: str = "/bin/sh") -> ElfEndiannessProbeResult:
    script = rf"""
path={shlex.quote(path)}
if [ ! -f "$path" ]; then
  printf 'path_missing=%s\n' "$path"
  echo unknown
  exit 0
fi
b5=$(/bin/dd if="$path" bs=1 skip=5 count=1 2>/dev/null | /usr/bin/sed -n l 2>/dev/null)
case "$b5" in
  "\\001$") echo little ;;
  "\\002$") echo big ;;
  *) printf 'sed_b5=%s\n' "$b5"; echo unknown ;;
esac
"""
    proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(script)}", check=False)
    value = _endianness_probe_value(proc.stdout)
    if value != "unknown":
        return ElfEndiannessProbeResult(value)

    sed_detail = _elf_endianness_probe_detail("sed", proc, value)
    raw_script = rf"""
path={shlex.quote(path)}
if [ ! -f "$path" ]; then
  printf 'path_missing=%s\n' "$path"
  echo unknown
  exit 0
fi
b5=$(/bin/dd if="$path" bs=1 skip=5 count=1 2>/dev/null)
one=$(printf '\001')
two=$(printf '\002')
case "$b5" in
  "$one") echo little ;;
  "$two") echo big ;;
  *) printf 'raw_compare=nomatch\n'; echo unknown ;;
esac
"""
    raw_proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(raw_script)}", check=False)
    raw_value = _endianness_probe_value(raw_proc.stdout)
    return ElfEndiannessProbeResult(
        raw_value,
        f"{sed_detail}; {_elf_endianness_probe_detail('raw', raw_proc, raw_value)}",
    )


def _endianness_probe_value(stdout: str | None) -> str:
    endianness = (stdout or "").strip().splitlines()
    value = endianness[-1].strip() if endianness else ""
    if value in {"little", "big", "unknown"}:
        return value
    return "unknown"


def _elf_endianness_probe_detail(method: str, proc: subprocess.CompletedProcess[str], value: str) -> str:
    return f"{method}={value},rc={proc.returncode},stdout={_summarize_elf_endianness_stdout(proc.stdout)}"


def _summarize_elf_endianness_stdout(stdout: str | None, *, limit: int = 240) -> str:
    text = (stdout or "").strip()
    if not text:
        return "<empty>"
    escaped = text.encode("unicode_escape", errors="backslashreplace").decode("ascii")
    if len(escaped) <= limit:
        return escaped
    return escaped[: limit - 3] + "..."


def airport_identity(model: str | None, syap: str | None) -> AirportIdentityProbeResult:
    """The device `acp -q syAM` and `acp -q syAP` name. Either one is enough;
    two that disagree name none."""
    by_model = AIRPORT_IDENTITIES_BY_MODEL.get((model or "").strip())
    number = _airport_syap(syap)
    unreadable = f"AirPort identity syAP was not parseable: {syap}" if syap and number is None else None
    if by_model is not None:
        if number is not None and number != by_model.syap:
            return AirportIdentityProbeResult(
                model=None, syap=None,
                detail=f"AirPort identity mismatch: syAM {by_model.mdns_model} expects syAP {by_model.syap}, got {number}")
        found = f"found AirPort model {by_model.mdns_model}"
        return AirportIdentityProbeResult(
            model=by_model.mdns_model, syap=by_model.syap, detail=f"{found}; {unreadable}" if unreadable else found)
    if number is None:
        return AirportIdentityProbeResult(
            model=None, syap=None, detail=unreadable or "no supported AirPort identity found")
    by_syap = AIRPORT_IDENTITIES_BY_SYAP.get(number)
    if by_syap is None:
        return AirportIdentityProbeResult(model=None, syap=None, detail=f"unsupported AirPort syAP {number}")
    return AirportIdentityProbeResult(
        model=by_syap.mdns_model, syap=by_syap.syap, detail=f"found AirPort syAP {by_syap.syap}")


def _airport_syap(value: str | None) -> str | None:
    """syAP in decimal: `acp -q` prints it as 0x00000077."""
    value = (value or "").strip()
    return str(int(value, 16)) if re.fullmatch(r"0[xX][0-9A-Fa-f]+", value) else None


def probe_remote_airport_identity_conn(connection: SshConnection) -> AirportIdentityProbeResult:
    try:
        syap, model, mac = (_acp_line(connection, key) for key in ("syAP", "syAM", "waMA"))
    except ProgramNotStarted as exc:
        return AirportIdentityProbeResult(model=None, syap=None, detail=f"AirPort identity unavailable: {exc}")
    return replace(airport_identity(model, syap), airport_mac=normalize_airport_mac(mac))


def _acp_line(connection: SshConnection, key: str) -> str | None:
    value = read_acp_conn(connection, key).value
    return value if isinstance(value, str) else None


def _truncate_utf8(value: str, max_bytes: int) -> str:
    output: list[str] = []
    used = 0
    for char in value:
        char_len = len(char.encode("utf-8"))
        if used + char_len > max_bytes:
            break
        output.append(char)
        used += char_len
    return "".join(output)


def _hostname_first_label(value: str) -> str:
    return value.strip().split(".", 1)[0].strip()


def normalize_runtime_mdns_instance_name(value: str) -> str:
    """The default Bonjour name Apple's mDNSResponder takes from syNm, or "".

    Apple advertises syNm byte for byte, so surrounding whitespace is part of
    the label (NetBSD 4 LE, 2026-10-03). mDNSResponder copies it into its
    64-byte label all or nothing (CFStringGetPascalString, LE ACPd 0x45102c):
    an empty name or one over 63 bytes gets mDNSResponder's own
    "<model>-<MAC>" name instead, which "" stands for. Control characters
    become "-" so zeroconf can query the name; no device is known to hold one.
    """
    normalized = "".join("-" if ord(char) < 0x20 or ord(char) == 0x7F else char for char in value)
    if len(normalized.encode("utf-8")) > MAX_DNS_LABEL_BYTES:
        return ""
    return normalized


def normalize_runtime_mdns_host_label(value: str) -> str:
    candidate = _hostname_first_label(value).lower()
    normalized = re.sub(r"[^a-z0-9-]", "-", candidate).strip("-")
    return _truncate_utf8(normalized, MAX_DNS_LABEL_BYTES).strip("-")


def apple_bonjour_host_label(name: str) -> str:
    """ACPd's conversion of syNm to its Bonjour host label (LE ACPd 0x442194).

    ASCII letters and digits are kept with their case; an apostrophe or a UTF-8
    right single quote is dropped; a hyphen inside the name is kept as-is; any
    other byte becomes one hyphen. The label never starts or ends with a
    hyphen and stops at 63 bytes. An empty result makes ACPd fall back to
    Base-Station-<last three raMA bytes>.
    """
    data = name.encode("utf-8")
    out = bytearray()
    index = 0
    while index < len(data) and len(out) < MAX_DNS_LABEL_BYTES:
        byte = data[index]
        if byte == 0x27 or data[index:index + 3] == b"\xe2\x80\x99":
            index += 3 if byte == 0xE2 else 1
            continue
        if 0x30 <= byte <= 0x39 or 0x41 <= byte <= 0x5A or 0x61 <= byte <= 0x7A:
            out.append(byte)
        elif out and byte == 0x2D and index < len(data) - 1:
            out.append(byte)
        elif out and out[-1] != 0x2D:
            out.append(0x2D)
        index += 1
    return out.decode("ascii").rstrip("-")


# Apple's mDNSCore renames a name that another device on the link already uses
# (DNSCommon.c IncrementLabelSuffix, unchanged since mDNSResponder-108 and
# matched by emulating it from the 7.8.1 and 7.9.1 firmware): a service name
# gets " (N)", a host label "-N". An existing suffix is taken off and its
# number raised; the first rename is 2, 2-9 go up by one and from 10 the
# number jumps at random. Before " (N)" trailing spaces are dropped, and the
# name is cut on a UTF-8 boundary so that it and the suffix fit 63 bytes.
def _apple_label_suffix(label: bytes, rich_text: bool) -> tuple[bytes, int] | None:
    """The label without the suffix mDNSCore adds, and its number (LabelContainsSuffix, RemoveLabelSuffix)."""
    end = len(label)
    if rich_text:
        if end < 4 or label[end - 1] != 0x29 or not 0x30 <= label[end - 2] <= 0x39:
            return None
        start = end - 2
        while start > 2 and 0x30 <= label[start - 1] <= 0x39:
            start -= 1
        if label[start - 1] != 0x28 or label[start - 2] != 0x20:
            return None
        return label[:start - 2], int(label[start:end - 1])
    if end < 2 or not 0x30 <= label[end - 1] <= 0x39:
        return None
    start = end - 1
    while start > 2 and 0x30 <= label[start - 1] <= 0x39:
        start -= 1
    if label[start - 1] != 0x2D:
        return None
    return label[:start - 1], int(label[start:end])


def _apple_truncate_utf8(label: bytes, max_bytes: int) -> bytes:
    """mDNSCore's TruncateUTF8ToLength: cut on a character boundary, then drop trailing whitespace."""
    if len(label) <= max_bytes:
        return label
    length = max_bytes
    after = label[length]
    following = label[length + 1] if length + 1 < len(label) else 0xB0
    while length > 0 and ((after & 0xC0) == 0x80 or (after == 0xED and (following & 0xF0) == 0xB0)):
        following = after
        length -= 1
        after = label[length]
    while length > 0 and label[length - 1] <= 0x20:
        length -= 1
    return label[:length]


def apple_conflict_name(name: str, number: int, *, host_label: bool) -> str:
    """The name mDNSCore gives `name` once its conflict number reaches `number` (AppendLabelSuffix)."""
    base = name.encode("utf-8")
    suffix = _apple_label_suffix(base, not host_label)
    if suffix is not None:
        base = suffix[0]
    if not host_label:
        base = base.rstrip(b" ")
    text = f"-{number}" if host_label else f" ({number})"
    return (_apple_truncate_utf8(base, MAX_DNS_LABEL_BYTES - len(text)) + text.encode("ascii")).decode("utf-8")


def apple_conflict_rename(advertised: str, original: str, *, host_label: bool) -> bool:
    """Whether Apple's mDNSResponder renames `original` to `advertised` after name conflicts.

    Host labels compare without case, as DNS names do. The number only goes
    up, so a name already ending in one is never renamed to a lower one.
    """
    renamed = _apple_label_suffix(advertised.encode("utf-8"), not host_label)
    if renamed is None:
        return False
    number = renamed[1]
    own = _apple_label_suffix(original.encode("utf-8"), not host_label)
    if number < max(2, (own[1] if own is not None else 0) + 1):
        return False
    expected = apple_conflict_name(original, number, host_label=host_label)
    return apple_name_key(expected) == apple_name_key(advertised) if host_label else expected == advertised


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def apple_name_key(name: str) -> str:
    """`name` as mDNSCore compares it: SameDomainLabel folds ASCII A-Z and
    nothing else (ACPd 0x2ba0b8 4 LE, 0x2e9a44 NetBSD 6), so "Home" and
    "home" conflict while "É" and "é" do not."""
    return name.translate(_ASCII_LOWER)


def apple_conflict_base(name: str, *, host_label: bool) -> str:
    """`name` without the suffix mDNSCore adds after a conflict, for telling
    whether two names collide. Its numbers start at 2, so "Office-1" and
    "Office (1)" are names of their own. Host labels come back as compared."""
    suffix = _apple_label_suffix(name.encode("utf-8"), not host_label)
    if suffix is not None and suffix[1] >= 2:
        name = suffix[0].decode("utf-8", "replace")
    return apple_name_key(name) if host_label else name.rstrip(" ")


def normalize_runtime_netbios_name(value: str) -> str:
    candidate = _hostname_first_label(value)
    normalized = re.sub(r"[^A-Za-z0-9_-]", "", candidate)
    if not re.search(r"[A-Za-z0-9]", normalized):
        return ""
    return _truncate_utf8(normalized, MAX_NETBIOS_NAME_BYTES)


def derive_runtime_naming_identity(
    system_name: str | None,
    hostname: str | None,
    *,
    system_dns_name: str | None = None,
    radio_mac: str | None = None,
    airport_mac: str | None = None,
) -> RuntimeNamingIdentityProbeResult:
    raw_system_name = system_name or None
    raw_system_dns_name = system_dns_name or None
    raw_hostname = (hostname or "").strip() or None

    # Apple's mDNSResponder advertises ACPd's host label, not /bin/hostname.
    # Every ACPd checked (products 106 and 116 at 7.5.2-7.8.1, 119 and 120 at
    # 7.7.3-7.9.1) builds it from syDN (ACPd's SYSDNSNAME), else syNm, else
    # Base-Station-<raMA, else waMA> (LE 7.8.1 0x42e110, 7.9.1 0x4eebb8), and
    # skips syDN when its converted label is empty. The kernel hostname
    # routine tests syDN before converting it and fills its fallback from
    # unchecked stack bytes (base-station-edffbf on NetBSD 4 LE), so
    # /bin/hostname only stands in when nothing else names the host.
    mdns_host_label = (apple_bonjour_host_label(raw_system_dns_name or "")
                       or apple_bonjour_host_label(raw_system_name or "")).lower()
    if not mdns_host_label:
        mac = normalize_airport_mac(radio_mac) or normalize_airport_mac(airport_mac)
        if mac:
            mdns_host_label = "base-station-" + mac.replace(":", "")[6:]
    if not mdns_host_label:
        mdns_host_label = normalize_runtime_mdns_host_label(raw_hostname or "")
    if not mdns_host_label:
        mdns_host_label = "timecapsule"

    # None: mDNSResponder advertises its own default name, which this
    # computer cannot predict (normalize_runtime_mdns_instance_name).
    mdns_instance_name = normalize_runtime_mdns_instance_name(raw_system_name or "") or None

    netbios_name = normalize_runtime_netbios_name(raw_hostname or "")
    if not netbios_name:
        netbios_name = normalize_runtime_netbios_name(raw_system_name or "")
    if not netbios_name:
        netbios_name = "TimeCapsule"

    return RuntimeNamingIdentityProbeResult(
        system_name=raw_system_name,
        hostname=raw_hostname,
        system_dns_name=raw_system_dns_name,
        mdns_instance_name=mdns_instance_name,
        mdns_host_label=mdns_host_label,
        netbios_name=netbios_name,
        detail=(
            "derived runtime naming identity: "
            f"mdns_instance={mdns_instance_name!r} mdns_host={mdns_host_label!r} netbios={netbios_name}"
        ),
    )


def probe_remote_runtime_naming_identity_conn(connection: SshConnection) -> RuntimeNamingIdentityProbeResult:
    system_name, system_dns_name, radio_mac, airport_mac = (
        _acp_line(connection, key) for key in ("syNm", "syDN", "raMA", "waMA"))
    # The last line: ssh's own messages can come first.
    hostname = (run_ssh(connection, "/bin/hostname", timeout=30).stdout or "").strip().split("\n")[-1]
    return derive_runtime_naming_identity(
        system_name, hostname, system_dns_name=system_dns_name, radio_mac=radio_mac, airport_mac=airport_mac)


def read_active_smb_conf_conn(
    connection: SshConnection,
    *,
    timeout_seconds: int = REMOTE_STATE_PROBE_TIMEOUT_SECONDS,
) -> str:
    quoted_conf = shlex.quote(RUNTIME_SMB_CONF)
    script = f"if [ -f {quoted_conf} ]; then cat {quoted_conf}; fi"
    proc = run_ssh(
        connection,
        f"/bin/sh -c {shlex.quote(script)}",
        check=False,
        timeout=timeout_seconds,
    )
    return proc.stdout


def _probe_lines(stdout: str) -> tuple[str, ...]:
    return tuple(line.strip() for line in stdout.splitlines() if line.strip())


def _probe_step_from_line(index: int, line: str) -> ProbeStepResult:
    if line.startswith("PASS:"):
        return ProbeStepResult(id=f"remote_{index}", status="pass", detail=line.removeprefix("PASS:"))
    if line.startswith("FAIL:"):
        return ProbeStepResult(id=f"remote_{index}", status="fail", detail=line.removeprefix("FAIL:"))
    if line.startswith("SKIP:"):
        return ProbeStepResult(id=f"remote_{index}", status="skip", detail=line.removeprefix("SKIP:"))
    return ProbeStepResult(id=f"remote_{index}", status="fail", detail=line)


def _probe_steps_from_lines(lines: tuple[str, ...]) -> tuple[ProbeStepResult, ...]:
    return tuple(_probe_step_from_line(index, line) for index, line in enumerate(lines))


def _probe_detail_from_steps(steps: tuple[ProbeStepResult, ...], default: str) -> str:
    failures = [step.detail for step in steps if step.status in {"fail", "timeout"}]
    if failures:
        return "; ".join(failures)
    passes = [step.detail for step in steps if step.status == "pass"]
    if passes:
        return "; ".join(passes)
    return default


def _readiness_result_from_lines(
    *,
    ready: bool,
    lines: tuple[str, ...],
    default_detail: str,
) -> ReadinessProbeResult:
    steps = _probe_steps_from_lines(lines)
    return ReadinessProbeResult(
        ready=ready,
        detail=_probe_detail_from_steps(steps, default_detail),
        steps=steps,
    )


def _readiness_result_from_steps(
    *,
    ready: bool,
    steps: list[ProbeStepResult],
    default_detail: str,
) -> ReadinessProbeResult:
    tuple_steps = tuple(steps)
    return ReadinessProbeResult(
        ready=ready,
        detail=_probe_detail_from_steps(tuple_steps, default_detail),
        steps=tuple_steps,
    )


def _run_script(connection: SshConnection, command: str, *, timeout: int) -> subprocess.CompletedProcess[str]:
    """run_ssh for a script whose output has no line but its own, never a log.
    Raises SshCannotForkError when the device had no process for any step of
    it, not only for the last one: sh goes on without that step's answer, and
    what it prints next says that something is missing."""
    proc = run_ssh(connection, command, check=False, timeout=timeout)
    for line in (proc.stdout or "").splitlines():
        if is_cannot_fork_line(line):
            raise SshCannotForkError(line.strip())
    return proc


def _run_timed_probe_step(
    connection: SshConnection,
    *,
    step_id: str,
    timeout_detail: str,
    script: str,
    timeout_seconds: int,
) -> tuple[ProbeStepResult, subprocess.CompletedProcess[str] | None]:
    started = time.monotonic()
    try:
        proc = _run_script(
            connection,
            f"/bin/sh -c {shlex.quote(script)}",
            timeout=transport_deadline.cap(timeout_seconds),
        )
    except SshCommandTimeout:
        return (
            ProbeStepResult(
                id=step_id,
                status="timeout",
                detail=f"{timeout_detail} timed out after {timeout_seconds}s",
                timeout_seconds=timeout_seconds,
                duration_seconds=time.monotonic() - started,
            ),
            None,
        )
    status: ProbeStepStatus = "pass" if proc.returncode == 0 else "fail"
    return (
        ProbeStepResult(
            id=step_id,
            status=status,
            detail=f"{timeout_detail} completed" if status == "pass" else f"{timeout_detail} failed with exit code {proc.returncode}",
            timeout_seconds=timeout_seconds,
            duration_seconds=time.monotonic() - started,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            returncode=proc.returncode,
        ),
        proc,
    )


def _append_step(steps: list[ProbeStepResult], step_id: str, status: ProbeStepStatus, detail: str) -> None:
    steps.append(ProbeStepResult(id=step_id, status=status, detail=detail))


def read_uninterruptible_processes_conn(connection: SshConnection) -> tuple[str, str]:
    """After a process listing timed out: the table without command lines,
    which never waits, and describe_uninterruptible of it. Empty when that
    read fails too."""
    try:
        proc = run_ssh(
            connection, STUCK_PROCESS_PS_COMMAND, check=False, timeout=UNINTERRUPTIBLE_LISTING_TIMEOUT_SECONDS
        )
    except TransportError:
        return "", ""
    listing = (proc.stdout or "") if proc.returncode == 0 else ""
    return listing, describe_uninterruptible(listing)


def _with_uninterruptible_processes(connection: SshConnection, step: ProbeStepResult) -> ProbeStepResult:
    listing, asleep = read_uninterruptible_processes_conn(connection)
    return replace(step, stdout=listing, asleep_in_kernel=asleep)


def _fstat_has_udp_port(fstat_out: str, proc_name: str, family: str, port: int) -> bool:
    socket_family = "internet6" if family == "ipv6" else "internet"
    needle = f" {socket_family} dgram udp "
    port_suffix = f":{port}"
    for line in fstat_out.splitlines():
        if proc_name in line and needle in line and port_suffix in line:
            return True
    return False


def probe_managed_smbd_conn(
    connection: SshConnection,
    *,
    timeout_seconds: int = SMBD_READINESS_PROBE_TIMEOUT_SECONDS,
) -> ReadinessProbeResult:
    script = rf'''
{SMBD_STATUS_HELPERS}
if [ ! -x /usr/bin/fstat ]; then
    echo "FAIL:fstat missing"
    exit 1
fi
ps_out="$(capture_ps_out)" || {{ echo "FAIL:{PROCESS_LIST_FAILED}"; exit 1; }}
out="$(capture_fstat_for_ucomm "$ps_out" smbd)"
status=0
if ! describe_managed_smbd_status "$ps_out" "$out"; then
    status=1
fi
exit "$status"
'''
    try:
        proc = _run_script(
            connection,
            f"/bin/sh -c {shlex.quote(script)}",
            timeout=transport_deadline.cap(timeout_seconds),
        )
    except SshCommandTimeout:
        return ReadinessProbeResult(
            False, SMBD_PROBE_TIMED_OUT, (ProbeStepResult("smbd", "timeout", SMBD_PROBE_TIMED_OUT),))
    lines = _probe_lines(proc.stdout)
    if proc.returncode == 0:
        return _readiness_result_from_lines(ready=True, lines=lines, default_detail="managed smbd ready")
    return _readiness_result_from_lines(ready=False, lines=lines, default_detail="managed smbd not ready")


def _fstat_5353_listeners(fstat_out: str) -> dict[str, set[str]]:
    """Process name -> socket families ("ipv4"/"ipv6") bound on UDP 5353."""
    listeners: dict[str, set[str]] = {}
    for line in fstat_out.splitlines():
        fields = line.split()
        if len(fields) < 2 or " dgram udp " not in line or ":5353" not in line:
            continue
        family = "ipv6" if " internet6 " in line else "ipv4" if " internet " in line else None
        if family is None:
            continue
        listeners.setdefault(fields[1], set()).add(family)
    return listeners


def _parse_link_plan(text: str) -> dict[str, object]:
    """Parses `--print-link-plan` output (guide C.2): status, mode, links with
    masks, their addresses, and the probe script's `session:` line (the
    device address the SSH session reached)."""
    status = ""
    mode = ""
    reason = ""
    session_server = ""
    links: list[dict[str, str]] = []
    addresses: list[dict[str, str]] = []
    for raw_line in text.splitlines():
        kind, _, rest = raw_line.partition(": ")
        fields: dict[str, str] = {}
        try:
            tokens = shlex.split(rest) if rest else []
        except ValueError as e:
            # C.2: quoted fields escape `"` and `\\`; anything else is a
            # malformed line and a diagnostic, never an uncaught exception.
            fields["malformed"] = f"{raw_line!r}: {e}"
            tokens = []
        for token in tokens:
            key, _, value = token.partition("=")
            fields[key] = value
        if kind == "plan":
            status = fields.get("status", "")
            mode = fields.get("mode", "")
            reason = fields.get("reason", "")
        elif kind == "link":
            links.append(fields)
        elif kind == "addr":
            addresses.append(fields)
        elif kind == "session":
            session_server = fields.get("server", "")
    return {
        "status": status,
        "mode": mode,
        "reason": reason,
        "links": links,
        "addresses": addresses,
        "session_server": session_server,
    }


LinkPlanNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]


def link_shares_smb(link: object) -> bool:
    """Whether a parsed `--print-link-plan` link carries SMB in its mask."""
    return isinstance(link, dict) and "smb" in str(link.get("mask", "")).split(",")


def link_plan_networks(
    plan: dict[str, object] | None,
) -> tuple[tuple[LinkPlanNetwork, ...], tuple[tuple[str, LinkPlanNetwork], ...]]:
    """The networks a validated plan shares disks on, and (role, network) for
    its WAN side and guest network where it does not.

    In router mode the runtime shares disks on those two only with "Share
    disks over WAN", as Apple's firmware does. Other links without disks
    (6to4's stf0, say) are left out: a client is never told it is on them. A
    network that a sharing link also has counts as shared, so a router-mode
    device whose WAN and LAN use the same subnet never puts that subnet in the
    second list. Both lists are empty unless the plan is validated and shares
    disks somewhere (a diskless plan shares nothing anywhere).
    """
    if plan is None or plan.get("status") != "validated":
        return (), ()
    by_link: dict[str, list[LinkPlanNetwork]] = {}
    for addr in plan.get("addresses") or ():
        address = str(addr.get("addr", "")).partition("%")[0]
        try:
            network = ipaddress.ip_interface(f"{address}/{addr.get('prefix', '')}").network
        except ValueError:
            continue
        # Every link has a link-local network, so it says nothing about which
        # network a client is on.
        if network.network_address.is_link_local or network.network_address.is_loopback:
            continue
        by_link.setdefault(str(addr.get("link", "")), []).append(network)
    served: list[LinkPlanNetwork] = []
    unserved: list[tuple[str, LinkPlanNetwork]] = []
    for link in plan.get("links") or ():
        networks = by_link.get(str(link.get("index", "")), [])
        role = str(link.get("role", ""))
        if link_shares_smb(link):
            served.extend(networks)
        elif role in ("wan", "guest"):
            unserved.extend((role, network) for network in networks)
    if not served:
        return (), ()
    unserved = [(role, network) for role, network in unserved if not any(network.overlaps(item) for item in served)]
    return tuple(dict.fromkeys(served)), tuple(dict.fromkeys(unserved))


def _scoped_address(text: str) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address | None, str]:
    """An address and its %scope ("" without one), an IPv4-mapped one as
    IPv4; (None, "") for text that is not an address."""
    address_text, _, scope = text.partition("%")
    try:
        address = ipaddress.ip_address(address_text)
    except ValueError:
        return None, ""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped, ""
    return address, scope


def link_plan_session_link(plan: dict[str, object] | None) -> tuple[str, LinkPlanNetwork] | None:
    """(role, network) of the WAN or guest link this SSH session reached the
    device on, when that link does not share disks and the address reached is
    link-local.

    fe80::/64 is on every link, and 169.254.0.0/16 can be on the WAN port or
    the LAN bridge, so link_plan_networks leaves link-local networks out; the
    exact address reached names one link. A link-local address is
    never routed, so reaching one puts this computer on that link. A routed
    WAN address says nothing about where this computer is.

    The same link-local address can sit on more than one link. A %scope then
    names the link (by name or index); without one, an address on several
    links names none.
    """
    if plan is None:
        return None
    reached, scope = _scoped_address(str(plan.get("session_server") or ""))
    if reached is None or not reached.is_link_local:
        return None
    links = {str(link.get("index", "")): link for link in plan.get("links") or ()}
    holders: list[tuple[dict[str, str] | None, str]] = []
    for addr in plan.get("addresses") or ():
        if _scoped_address(str(addr.get("addr", "")))[0] != reached:
            continue
        index = str(addr.get("link", ""))
        link = links.get(index)
        if scope and scope not in (index, str(addr.get("scope", "")), str((link or {}).get("name", ""))):
            continue
        holders.append((link, str(addr.get("prefix", ""))))
    if len(holders) != 1:
        return None
    link, prefix = holders[0]
    role = str(link.get("role", "")) if link is not None else ""
    if role not in ("wan", "guest") or link_shares_smb(link):
        return None
    try:
        return role, ipaddress.ip_interface(f"{reached}/{prefix}").network
    except ValueError:
        return None


MDNS_REGISTRATIONS_STILL_STARTING = "discovery Bonjour registrations are still starting"
NATIVE_NBNS_OFF_DETAIL = "native NBNS is off: the device has no IPv4 address Apple's NetBIOS service answers on"
# A wcifsnd discovery did not start (an orphan, or ACPd's where boot.sh could
# not guard /sbin/wcifsnd) holds the NBNS ports until the manager stops it,
# within about a second (SIGKILL after 10 s).
FOREIGN_WCIFSND_RUNNING = "an Apple wcifsnd that discovery did not start is running; the manager stops it"
MDNS_REGISTRATION_STATE_UNAVAILABLE = "discovery Bonjour registration state is not available yet"
# A registration that failed or conflicted waits for discovery's retry (1 to
# 30 s), so doctor retries before reporting it.
MDNS_REGISTRATIONS_DEGRADED = (
    "Apple mDNSResponder has not accepted every Bonjour registration; discovery retries them "
    "(a name conflict or registration error, see discovery.log)"
)


def _bonjour_registration_step(title: str, *, expected: bool) -> tuple[str, str]:
    """discovery's mdns=<state>:<accepted>/<desired>: whether Apple's
    mDNSResponder accepted the _smb/_adisk registrations, read on the device,
    so a network that hides them from the Mac is not mistaken for this."""
    marker = re.search(r"\bmdns=(unreachable|degraded|ready|starting|waiting):(\d+)/(\d+)\b", title)
    if not marker:
        return "fail", MDNS_REGISTRATION_STATE_UNAVAILABLE
    state, desired = marker.group(1), int(marker.group(3))
    if state == "ready":
        return "pass", f"Apple mDNSResponder accepted all {desired} Bonjour registrations"
    if state == "unreachable":
        return "fail", "Apple mDNSResponder is not answering discovery's Bonjour registrations; nothing restarts it, reboot the device"
    if state == "degraded":
        return "fail", MDNS_REGISTRATIONS_DEGRADED
    if state == "waiting" and not expected:
        return "pass", "no Bonjour registrations are due (diskless, or no link grants SMB)"
    # "starting", or "waiting" just after a plan grants SMB.
    return "fail", MDNS_REGISTRATIONS_STILL_STARTING


def _append_guard_steps(steps: list[ProbeStepResult], listing: str, native_nbns: NativeNbnsCheck) -> None:
    """boot.sh replaces Apple's /sbin/diskd, /sbin/wcifsnd and (5th generation
    firmware only) /sbin/statsd, hard links to the multi-call /sbin/ACPd, with
    guards that ignore ACPd's starts. A name still on ACPd's inode means
    boot.sh could not install its guard (rc.local.log says why)."""
    inodes: dict[str, str] = {}
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit():
            inodes[fields[1].rsplit("/", 1)[-1]] = fields[0]
    apple = inodes.get("ACPd")
    for name, harm, required, firmware_may_lack in (
        ("diskd", "an ACPd start of diskd can delete diskd.useVolume until reboot", True, False),
        ("wcifsnd", "ACPd's wcifsnd starts take the NBNS ports until the manager stops them",
         native_nbns == "required", False),
        # Older firmware has no statsd, so ls lists nothing for it there.
        ("statsd", "Apple's statsd can wake the internal disk every hour", False, True),
    ):
        path = f"/sbin/{name}"
        if firmware_may_lack and name not in inodes:
            continue
        if apple is None or name not in inodes:
            status, detail = "fail", f"could not read {path} and /sbin/ACPd to check boot.sh's {name} guard"
        elif inodes[name] == apple:
            status = "fail" if required else "info"
            detail = f"boot.sh's {path} guard is missing: {harm} (see /mnt/Memory/samba4/var/rc.local.log)"
        else:
            status, detail = "pass", f"boot.sh guards {path} against ACPd's starts"
        _append_step(steps, f"{name}_guard", status, detail)


def probe_managed_mdns_conn(
    connection: SshConnection,
    *,
    binary_timeout_seconds: int = MDNS_BINARY_PROBE_TIMEOUT_SECONDS,
    process_timeout_seconds: int = MDNS_PROCESS_TABLE_PROBE_TIMEOUT_SECONDS,
    plan_timeout_seconds: int = MDNS_SOCKET_FAMILIES_PROBE_TIMEOUT_SECONDS,
    fstat_timeout_seconds: int = MDNS_FSTAT_PROBE_TIMEOUT_SECONDS,
    native_nbns: NativeNbnsCheck = "required",
    bonjour_registrations: NativeNbnsCheck = "required",
) -> ReadinessProbeResult:
    """v3.1.0 mDNS health (guide C.9): Apple's mDNSResponder is the only
    responder on the device, diskd runs on loopback, and our registrant is
    alive with a plan that grants SMB somewhere when a payload is active.

    Doctor requires native NBNS. Deploy only reports it ("advisory"): NetBIOS
    is rarely used, and registration may still be running when Samba and
    Bonjour are already up, so it must never fail or delay a deploy. Bonjour
    registration (discovery's mdns= title field) is the same: doctor requires
    it, deploy reports it."""
    steps: list[ProbeStepResult] = []
    not_ready = "managed mDNS registrant not active"

    binary_script = r'''
RUNTIME_SERVICE_BIN=${RUNTIME_SERVICE_BIN:-/mnt/Flash/service}
if [ ! -e "$RUNTIME_SERVICE_BIN" ]; then
    echo "missing"
    exit 2
fi
if [ ! -x "$RUNTIME_SERVICE_BIN" ]; then
    echo "not_executable"
    exit 3
fi
echo "$RUNTIME_SERVICE_BIN"
/bin/ls -i /sbin/ACPd /sbin/diskd /sbin/wcifsnd /sbin/statsd 2>/dev/null
exit 0
'''
    binary_step, binary_proc = _run_timed_probe_step(
        connection,
        step_id="mdns_binary_probe",
        timeout_detail="mdns binary probe",
        script=binary_script,
        timeout_seconds=binary_timeout_seconds,
    )
    for _attempt in range(1, MDNS_BINARY_PROBE_ATTEMPTS):
        if binary_step.status != "timeout":
            break
        binary_step, binary_proc = _run_timed_probe_step(
            connection,
            step_id="mdns_binary_probe",
            timeout_detail="mdns binary probe",
            script=binary_script,
            timeout_seconds=binary_timeout_seconds,
        )
    if binary_step.status == "timeout":
        steps.append(binary_step)
        return _readiness_result_from_steps(ready=False, steps=steps, default_detail=not_ready)
    if binary_proc is None or binary_proc.returncode != 0:
        stdout = ("" if binary_proc is None else binary_proc.stdout).strip()
        if stdout == "missing":
            detail = "native service binary missing at /mnt/Flash/service"
        elif stdout == "not_executable":
            detail = "native service binary is not executable at /mnt/Flash/service"
        else:
            rc = "unknown" if binary_proc is None else str(binary_proc.returncode)
            detail = f"native service binary probe failed with exit code {rc}"
        _append_step(steps, "mdns_binary", "fail", detail)
        return _readiness_result_from_steps(ready=False, steps=steps, default_detail=not_ready)
    _append_step(steps, "mdns_binary", "pass", "native service binary is executable")
    _append_guard_steps(steps, binary_proc.stdout, native_nbns)

    ps_step, ps_proc = _run_timed_probe_step(
        connection,
        step_id="mdns_process_table_probe",
        timeout_detail="mDNS process table probe",
        script=PS_CAPTURE_COMMAND,
        timeout_seconds=process_timeout_seconds,
    )
    if ps_step.status == "fail":
        steps.append(replace(ps_step, detail=PROCESS_LIST_FAILED))
        return _readiness_result_from_steps(ready=False, steps=steps, default_detail=not_ready)
    if ps_step.status == "timeout":
        steps.append(_with_uninterruptible_processes(connection, ps_step))
        return _readiness_result_from_steps(ready=False, steps=steps, default_detail=not_ready)
    ps_out = "" if ps_proc is None else ps_proc.stdout
    processes = [process for process in parse_ps_rows(ps_out) if not process.zombie]
    discovery = service_role_processes(ps_out, "discovery")
    apple_pids = [process.pid for process in processes if process.ucomm == "mDNSResponder"]
    diskd = [process for process in processes if process.ucomm == "diskd"]
    unreadable_diskd = [process for process in diskd if process.unreadable]
    # Same classification as the runtime's tc_apple_diskd_probe: a diskd is
    # ours only if its argv carries the `-i lo0` pair; every other live diskd
    # is ACPd's and advertises on the LAN regardless of ours (review 2, R8).
    loopback_diskd = [process for process in diskd if argv_has_pair(process.argv, "-i", "lo0")]
    stray_diskd = [process for process in diskd if process not in loopback_diskd and process not in unreadable_diskd]
    diskless = any("--diskless" in process.argv for process in discovery)

    fstat_proc: subprocess.CompletedProcess[str] | None = None
    if apple_pids:
        _append_step(steps, "apple_mdns", "pass", "Apple mDNSResponder is running")
    else:
        # F11: nothing respawns it and a hand-started one lacks _airport.
        _append_step(steps, "apple_mdns", "fail", "Apple mDNSResponder is not running (reboot the device; it cannot be restarted by hand)")
    if unreadable_diskd and not stray_diskd:
        # Apple's diskd waits on the disks it serves; a stray one shows on
        # the next check, as the manager's own probe retries every disk pass.
        _append_step(steps, "diskd_loopback", "skip", DISKD_UNREADABLE)
    elif loopback_diskd and not stray_diskd:
        _append_step(steps, "diskd_loopback", "pass", "Apple diskd runs on loopback (-i lo0)")
    elif stray_diskd:
        stray_pids = ", ".join(str(process.pid) for process in stray_diskd)
        _append_step(
            steps, "diskd_loopback", "fail",
            f"Apple diskd pid(s) {stray_pids} are not on loopback; their _smb/_adisk/_afpovertcp names may be visible"
            + (" (a loopback diskd also runs; the manager retries the cleanup every disk pass)" if loopback_diskd else ""),
        )
    else:
        _append_step(steps, "diskd_loopback", "fail", "Apple diskd is not running")
    if len(discovery) == 1:
        _append_step(steps, "mdns_process", "pass", "discovery process is running")
    elif len(discovery) > 1:
        _append_step(steps, "mdns_process", "fail", "multiple discovery processes are running")
    elif service_unreadable(ps_out):
        _append_step(steps, "mdns_process", "fail", DISCOVERY_UNREADABLE)
    else:
        _append_step(steps, "mdns_process", "fail", "discovery process is not running")

    if apple_pids:
        fstat_script = "if [ ! -x /usr/bin/fstat ]; then echo fstat_missing; exit 127; fi; /usr/bin/fstat 2>/dev/null | /usr/bin/sed -n '/internet/p'; exit 0"
        fstat_step, fstat_proc = _run_timed_probe_step(
            connection,
            step_id="mdns_fstat_probe",
            timeout_detail="mdns fstat probe",
            script=fstat_script,
            timeout_seconds=fstat_timeout_seconds,
        )
        if fstat_step.status == "timeout":
            steps.append(fstat_step)
            return _readiness_result_from_steps(ready=False, steps=steps, default_detail=not_ready)
        if fstat_proc is None or fstat_proc.returncode == 127:
            _append_step(steps, "mdns_fstat", "fail", "fstat missing")
            return _readiness_result_from_steps(ready=False, steps=steps, default_detail=not_ready)
        listeners = _fstat_5353_listeners("" if fstat_proc is None else fstat_proc.stdout)
        apple_families = listeners.get("mDNSResponder", set())
        if apple_families >= {"ipv4", "ipv6"}:
            _append_step(steps, "apple_mdns_5353", "pass", "Apple mDNSResponder listens on UDP 5353 for IPv4 and IPv6")
        else:
            _append_step(steps, "apple_mdns_5353", "fail", "Apple mDNSResponder is not bound to UDP 5353 for both IPv4 and IPv6")
        others = sorted(name for name in listeners if name != "mDNSResponder")
        if others:
            _append_step(steps, "mdns_5353_exclusive", "fail", f"other processes hold UDP 5353: {' '.join(others)}")
        else:
            _append_step(steps, "mdns_5353_exclusive", "pass", "no other process holds UDP 5353")

    # sshd sets SSH_CONNECTION to "client_ip client_port server_ip
    # server_port"; server_ip is the device address this session reached,
    # which says which link this computer is on (link_plan_session_link).
    # exec keeps the plan's own exit status.
    plan_script = r'''
RUNTIME_SERVICE_BIN=${RUNTIME_SERVICE_BIN:-/mnt/Flash/service}
set -- $SSH_CONNECTION
echo "session: server=$3"
exec "$RUNTIME_SERVICE_BIN" --print-link-plan
'''
    plan_step, plan_proc = _run_timed_probe_step(
        connection,
        step_id="mdns_link_plan_probe",
        timeout_detail="mdns link plan probe",
        script=plan_script,
        timeout_seconds=plan_timeout_seconds,
    )
    if plan_step.status == "timeout":
        steps.append(plan_step)
        return _readiness_result_from_steps(ready=False, steps=steps, default_detail=not_ready)
    plan: dict[str, object] | None = None
    nbns_state: str | None = None
    if plan_proc is None or plan_proc.returncode != 0:
        rc = "unknown" if plan_proc is None else str(plan_proc.returncode)
        _append_step(steps, "mdns_link_plan", "fail", f"mdns link plan probe failed with exit code {rc}")
    else:
        plan = _parse_link_plan(plan_proc.stdout)
        status = str(plan["status"])
        links = plan["links"]
        addresses = plan["addresses"]
        smb_links = [link for link in links if link_shares_smb(link)]
        smb_indexes = {str(link.get("index", "")) for link in smb_links}
        def service_ipv4(address: str) -> bool:
            try:
                parsed = ipaddress.IPv4Address(address)
            except ipaddress.AddressValueError:
                return False
            first = int(str(parsed).split(".", 1)[0])
            return 1 <= first <= 223 and first != 127

        smb_ipv4 = any(
            addr.get("family") == "inet"
            and addr.get("link") in smb_indexes
            and service_ipv4(str(addr.get("addr", "")))
            for addr in addresses
        )
        if status not in {"validated", "incomplete", "cold-start"}:
            _append_step(steps, "mdns_link_plan", "fail", "mdns link plan output could not be parsed")
        elif diskless:
            _append_step(steps, "mdns_link_plan", "pass", f"mdns link plan {status} (diskless; nothing advertised)")
        elif status != "validated":
            _append_step(steps, "mdns_link_plan", "fail", f"sharing facts are incomplete ({plan.get('reason') or 'unknown'}); the registrant waits or retains its previous validated policy")
        elif smb_links:
            names = " ".join(f"{link.get('name') or '?'}({link.get('role')})" for link in smb_links)
            _append_step(steps, "mdns_link_plan", "pass", f"mdns link plan {status} mode={plan['mode']}; SMB on {names}")
        else:
            _append_step(steps, "mdns_link_plan", "fail", f"mdns link plan {status} mode={plan['mode']} grants SMB on no link")

        title = " ".join(discovery[0].argv) if len(discovery) == 1 else ""
        marker = re.search(r"\bnbns=(disabled|waiting|starting|ready|none)\b", title)
        nbns_state = marker.group(1) if marker else None
        eligible = not diskless and status == "validated" and smb_ipv4
        wcifsnd = [process for process in processes if process.ucomm == "wcifsnd"]
        controller_pid = discovery[0].pid if len(discovery) == 1 else None
        owned_wcifsnd = [process for process in wcifsnd if process.ppid == controller_pid]
        foreign_wcifsnd = [process for process in wcifsnd if process not in owned_wcifsnd]
        registers_nothing = nbns_state in {"none", "disabled", "waiting"}
        fstat_out = "" if fstat_proc is None else fstat_proc.stdout
        owned_fstat = "\n".join(
            line for line in fstat_out.splitlines()
            if len(line.split()) >= 3 and line.split()[1] == "wcifsnd" and line.split()[2] == (str(owned_wcifsnd[0].pid) if len(owned_wcifsnd) == 1 else "")
        )
        ports_ready = (
            _fstat_has_udp_port(owned_fstat, "wcifsnd", "ipv4", 137)
            and _fstat_has_udp_port(owned_fstat, "wcifsnd", "ipv4", 138)
        )
        if not marker:
            nbns_status, nbns_detail = "fail", "discovery NBNS state is not available yet"
        elif foreign_wcifsnd and ((registers_nothing and not owned_wcifsnd)
                                  or (nbns_state == "ready" and len(owned_wcifsnd) == 1)):
            # Not discovery's state: the manager clears the other daemon.
            nbns_status, nbns_detail = "fail", FOREIGN_WCIFSND_RUNNING
        elif nbns_state == "none":
            # Discovery found no IPv4 address Apple's wcifsnd answers NBNS on
            # (169.254 beside the 0.0.0.0 dhclient leaves while it has no
            # lease), so it runs none; the manager stops any other.
            if not diskless and status == "validated" and not wcifsnd:
                nbns_status, nbns_detail = "pass", NATIVE_NBNS_OFF_DETAIL
            else:
                nbns_status, nbns_detail = "fail", "discovery native NBNS state does not match the active plan"
        elif eligible and nbns_state == "starting":
            nbns_status, nbns_detail = "fail", "discovery native NBNS is still starting"
        elif eligible and nbns_state == "ready" and len(owned_wcifsnd) == 1 and len(wcifsnd) == 1 and ports_ready:
            nbns_status, nbns_detail = "pass", "Apple wcifsnd is ready on UDP 137 and 138"
        elif eligible:
            nbns_status, nbns_detail = "fail", "discovery native NBNS is not ready"
        elif nbns_state in {"disabled", "waiting"} and not wcifsnd:
            nbns_status, nbns_detail = "pass", f"native NBNS is {nbns_state}"
        else:
            nbns_status, nbns_detail = "fail", "discovery native NBNS state does not match the active plan"
        if native_nbns == "advisory" and nbns_status == "fail":
            # "waiting" with a validated plan is discovery between retries.
            # After a reboot that is normal: the first registration often gets
            # no reply, and discovery replaces its child after a 30 s wait.
            if nbns_detail == FOREIGN_WCIFSND_RUNNING:
                nbns_status, nbns_detail = "skip", f"{FOREIGN_WCIFSND_RUNNING}; deploy does not wait for it"
            elif eligible and nbns_state in {"starting", "waiting"}:
                nbns_status, nbns_detail = "skip", "native NBNS is still starting; deploy does not wait for it"
            else:
                nbns_status = "info"
                nbns_detail += "; NetBIOS name lookups may fail, SMB and Bonjour are unaffected"
        _append_step(steps, "native_nbns", nbns_status, nbns_detail)
        mdns_status, mdns_detail = _bonjour_registration_step(
            title,
            expected=not diskless and status == "validated" and bool(smb_links),
        )
        if bonjour_registrations == "advisory" and mdns_status == "fail":
            mdns_status = "skip" if mdns_detail == MDNS_REGISTRATIONS_STILL_STARTING else "info"
        _append_step(steps, "mdns_registered", mdns_status, mdns_detail)

    ready = all(step.status in {"pass", "skip", "info"} for step in steps)
    result = _readiness_result_from_steps(
        ready=ready,
        steps=steps,
        default_detail="managed mDNS registrant active" if ready else not_ready,
    )
    return replace(result, link_plan=plan, nbns_state=nbns_state)


def probe_managed_rsync_conn(
    connection: SshConnection,
    *,
    timeout_seconds: int = REMOTE_STATE_PROBE_TIMEOUT_SECONDS,
) -> ReadinessProbeResult:
    detail = "managed rsync readiness probe timed out"
    timed_out = ReadinessProbeResult(False, detail, (ProbeStepResult("rsync", "timeout", detail),))
    try:
        payload_dir = read_runtime_payload_dir_conn(connection, timeout_seconds=timeout_seconds) or ""
    except SshCommandTimeout:
        return timed_out
    script = rf'''
RUNTIME_CONFIG_FILE=${{RUNTIME_CONFIG_FILE:-{FLASH_RUNTIME_CONFIG}}}
RUNTIME_RSYNC_BIN=${{RUNTIME_RSYNC_BIN:-{RUNTIME_RSYNC_BIN}}}
RUNTIME_RSYNC_CONF=${{RUNTIME_RSYNC_CONF:-{RUNTIME_RSYNC_CONF}}}
RSYNC_ENABLED=0
RUNTIME_PAYLOAD_DIR={shlex.quote(payload_dir)}
if [ -f "$RUNTIME_CONFIG_FILE" ]; then
    . "$RUNTIME_CONFIG_FILE"
fi
case "$RSYNC_ENABLED" in
    1|true|TRUE|yes|YES) RSYNC_ENABLED=1 ;;
    *) RSYNC_ENABLED=0 ;;
esac

status=0
if [ -n "$RUNTIME_PAYLOAD_DIR" ] && [ -x "$RUNTIME_PAYLOAD_DIR/rsync" ]; then
    echo "PASS:persistent rsync binary is executable"
else
    echo "FAIL:persistent rsync binary is missing"
    status=1
fi
if [ -n "$RUNTIME_PAYLOAD_DIR" ] && [ -r "$RUNTIME_PAYLOAD_DIR/rsyncd.conf" ]; then
    echo "PASS:persistent rsync config is present"
else
    echo "FAIL:persistent rsync config is missing"
    status=1
fi

# Only the daemon is managed. One-shot clients and the "rsync --server"
# processes sshd starts for a remote client are the user's transfers
# (issue #346), so they neither satisfy nor fail these checks.
rsync_pids=
{PS_ROWS_FUNCTION}
ps_out=$(ps_rows rsync) || {{ echo "FAIL:{PROCESS_LIST_FAILED}"; exit 1; }}
old_ifs=$IFS
IFS='
'
# A client's arguments may hold glob patterns; never expand them.
set -f
for line in $ps_out; do
    [ -n "$line" ] || continue
    line_ifs=$IFS
    IFS=' 	'
    set -- $line
    IFS=$line_ifs
    [ "$#" -ge 8 ] || continue
    case "$4" in Z*) continue ;; esac
    [ "$8" = rsync ] || continue
    rsync_pid=$1
    rsync_daemon=0
    rsync_server=0
    shift 8
    for rsync_arg in "$@"; do
        case "$rsync_arg" in
            --daemon) rsync_daemon=1 ;;
            --server) rsync_server=1 ;;
        esac
    done
    [ "$rsync_daemon" = 1 ] && [ "$rsync_server" = 0 ] || continue
    rsync_pids="$rsync_pids $rsync_pid"
done
set +f
IFS=$old_ifs

if [ "$RSYNC_ENABLED" != "1" ]; then
    if [ -n "$rsync_pids" ]; then
        echo "FAIL:rsync daemon is disabled but an rsync process is running"
        status=1
    else
        echo "SKIP:rsync daemon is disabled and not running"
    fi
    exit "$status"
fi

if [ -x "$RUNTIME_RSYNC_BIN" ]; then
    echo "PASS:managed rsync binary is executable in RAM"
else
    echo "FAIL:managed rsync binary is missing from RAM"
    status=1
fi
if [ -r "$RUNTIME_RSYNC_CONF" ]; then
    echo "PASS:managed rsync config is present in RAM"
else
    echo "FAIL:managed rsync config is missing from RAM"
    status=1
fi
if [ -n "$rsync_pids" ]; then
    echo "PASS:managed rsync process is running"
else
    echo "FAIL:managed rsync process is not running"
    status=1
fi

{DUAL_STACK_LISTENER_HELPER}
rsync_bound=0
# The family the daemon lacks: a connection child holds no listener, so a
# process with one family speaks for rsync over one with none.
rsync_missing="IPv4 or IPv6"
for rsync_pid in $rsync_pids; do
    if fstat_out=$(/usr/bin/fstat -p "$rsync_pid" 2>/dev/null); then
        if dual_stack_listener 873 rsync "$fstat_out"; then
            rsync_bound=1
        elif [ "$listener_missing" != "IPv4 or IPv6" ]; then
            rsync_missing=$listener_missing
        fi
    fi
done
if [ "$rsync_bound" -eq 1 ]; then
    echo "PASS:{RSYNC_DUAL_STACK_PASS}"
else
    echo "FAIL:{dual_stack_listener_failure("managed rsync", 873, "$rsync_missing")}"
    status=1
fi
exit "$status"
'''
    try:
        proc = _run_script(
            connection,
            f"/bin/sh -c {shlex.quote(script)}",
            timeout=transport_deadline.cap(timeout_seconds),
        )
    except SshCommandTimeout:
        return timed_out
    lines = _probe_lines(proc.stdout)
    return _readiness_result_from_lines(
        ready=proc.returncode == 0,
        lines=lines,
        default_detail="managed rsync ready" if proc.returncode == 0 else "managed rsync not ready",
    )


@dataclass(frozen=True)
class UsbPrinterProbeResult:
    """What ACP's `prni` says about a USB printer (guide G6, release gate).

    `present` means a printer entry with `pluggedIn=true`; `name` is its
    ACP name (what Apple's printd advertises the queue as); `error` is set
    when the read itself failed, which is distinct from "no printer"."""
    present: bool
    name: str | None
    error: str | None = None
    make: str | None = None
    model: str | None = None


def usb_printer_from_prni(prni: object) -> UsbPrinterProbeResult:
    """The first printer that is plugged in, of `acp -q prni`'s
    {"printers": [{"name": ..., "pluggedIn": true, ...}]}."""
    printers = prni.get("printers") if isinstance(prni, dict) else None
    for printer in printers if isinstance(printers, list) else ():
        if isinstance(printer, dict) and printer.get("pluggedIn") is True and printer.get("name"):
            return UsbPrinterProbeResult(
                present=True, name=printer["name"], make=printer.get("make") or None, model=printer.get("model") or None)
    return UsbPrinterProbeResult(present=False, name=None)


def probe_usb_printer_conn(connection: SshConnection, *, timeout_seconds: int = REMOTE_STATE_PROBE_TIMEOUT_SECONDS) -> UsbPrinterProbeResult:
    try:
        reply = read_acp_conn(connection, "prni", timeout=timeout_seconds)
    except TransportError as exc:
        return UsbPrinterProbeResult(present=False, name=None, error=str(exc))
    if reply.value is None:
        return UsbPrinterProbeResult(present=False, name=None, error=reply.failure)
    return usb_printer_from_prni(reply.value)


def _managed_runtime_detail(
    smbd: ReadinessProbeResult,
    mdns: ReadinessProbeResult,
    rsync: ReadinessProbeResult | None = None,
) -> str:
    details = tuple(detail for detail in (smbd.detail, mdns.detail, None if rsync is None else rsync.detail) if detail)
    return "; ".join(details) if details else "managed runtime not ready"


def _runtime_final_blocker(result: ManagedRuntimeProbeResult) -> ProbeStepResult | None:
    failed_steps = [
        step
        for step in result.steps
        if step.status in {"fail", "timeout"} and step.id != "runtime_timeout"
    ]
    return failed_steps[-1] if failed_steps else None


def _runtime_attempt_summary(
    *,
    index: int,
    phase: RuntimeProbeAttemptPhase,
    duration_seconds: float,
    result: ManagedRuntimeProbeResult,
) -> RuntimeProbeAttemptSummary:
    final_blocker = _runtime_final_blocker(result)
    return RuntimeProbeAttemptSummary(
        index=index,
        phase=phase,
        duration_seconds=round(duration_seconds, 3),
        ready=result.ready,
        smbd_ready=result.smbd.ready,
        mdns_ready=result.mdns.ready,
        detail=result.detail,
        final_blocker_step=None if final_blocker is None else final_blocker.id,
        final_blocker_status=None if final_blocker is None else final_blocker.status,
        final_blocker_detail=None if final_blocker is None else final_blocker.detail,
    )


def _runtime_result_with_attempts(
    result: ManagedRuntimeProbeResult,
    *,
    attempts: list[RuntimeProbeAttemptSummary],
    soft_timeout_seconds: int,
    final_attempts_allowed: int,
) -> ManagedRuntimeProbeResult:
    return replace(
        result,
        attempts=tuple(attempts),
        soft_timeout_seconds=soft_timeout_seconds,
        final_attempts_allowed=final_attempts_allowed,
    )


def probe_managed_runtime_once_conn(
    connection: SshConnection,
    *,
    smbd_timeout_seconds: int = SMBD_READINESS_PROBE_TIMEOUT_SECONDS,
    smbd_mdns_stagger_seconds: float = 1.0,
    mdns_settle_seconds: float = 3.0,
) -> ManagedRuntimeProbeResult:
    smbd = probe_managed_smbd_conn(connection, timeout_seconds=smbd_timeout_seconds)
    if not smbd.ready and smbd_mdns_stagger_seconds > 0:
        transport_deadline.sleep(smbd_mdns_stagger_seconds, time.sleep)
    mdns = probe_managed_mdns_conn(connection, native_nbns="advisory", bonjour_registrations="advisory")
    rsync = probe_managed_rsync_conn(connection)

    if smbd.ready and mdns.ready:
        transport_deadline.sleep(mdns_settle_seconds, time.sleep)
        settled_mdns = probe_managed_mdns_conn(connection, native_nbns="advisory", bonjour_registrations="advisory")
        if settled_mdns.ready:
            settled = (
                ProbeStepResult(
                    id="mdns_settle",
                    status="pass",
                    detail="mdns remained healthy after settle delay",
                ),
            )
            return ManagedRuntimeProbeResult(
                ready=rsync.ready,
                detail="managed runtime is ready" if rsync.ready else _managed_runtime_detail(smbd, settled_mdns, rsync),
                smbd=smbd,
                mdns=settled_mdns,
                extra_steps=rsync.steps + settled,
                samba_ready=True,
            )
        mdns = ReadinessProbeResult(
            ready=False,
            detail=f"{settled_mdns.detail}; mdns did not survive settle delay",
            steps=settled_mdns.steps + (
                ProbeStepResult(
                    id="mdns_settle",
                    status="fail",
                    detail="mdns did not remain healthy after settle delay",
                ),
            ),
        )

    return ManagedRuntimeProbeResult(
        ready=False,
        detail=_managed_runtime_detail(smbd, mdns, rsync),
        smbd=smbd,
        mdns=mdns,
        extra_steps=rsync.steps,
    )


def _run_runtime_probe_attempt(
    connection: SshConnection,
    *,
    index: int,
    phase: RuntimeProbeAttemptPhase,
    smbd_mdns_stagger_seconds: float,
    mdns_settle_seconds: float,
) -> tuple[ManagedRuntimeProbeResult, RuntimeProbeAttemptSummary]:
    started = time.monotonic()
    result = probe_managed_runtime_once_conn(
        connection,
        smbd_mdns_stagger_seconds=smbd_mdns_stagger_seconds,
        mdns_settle_seconds=mdns_settle_seconds,
    )
    duration_seconds = time.monotonic() - started
    return (
        result,
        _runtime_attempt_summary(
            index=index,
            phase=phase,
            duration_seconds=duration_seconds,
            result=result,
        ),
    )


def _sleep_until_next_runtime_attempt(
    *,
    attempt_duration_seconds: float,
    poll_interval_seconds: float,
    deadline: float,
) -> None:
    sleep_for = max(0.0, poll_interval_seconds - attempt_duration_seconds)
    remaining = deadline - time.monotonic()
    if sleep_for <= 0 or remaining <= 0:
        return
    time.sleep(min(sleep_for, remaining))


def _runtime_timeout_detail(timeout_seconds: int, final_attempts_allowed: int) -> str:
    if final_attempts_allowed == 1:
        return f"runtime verification timed out after {timeout_seconds}s plus 1 final check"
    return f"runtime verification timed out after {timeout_seconds}s plus {final_attempts_allowed} final checks"


# Checkup's results say what to do; an error's next steps come from its code.
_PAYLOAD_REINSTALL = 'run "Install / Update Samba" in the macOS app, or tcapsule deploy from the command line'
# The same for a disk that stopped responding (device.held_up.HeldUp): which
# disk it is goes unsaid, and a USB disk connects to a Mac as it is.
DISK_STALL_REPLACE = (
    "copy off the files you need (connect a USB disk to a Mac; if file sharing is off, take an internal disk "
    "out and connect it to a Mac with a SATA-to-USB adapter), replace the disk, then erase the new disk in "
    f"AirPort Utility and {_PAYLOAD_REINSTALL}"
)
# A failing disk's way out (device.disk_errors.DISK_FAILING_WAY_OUT).
DISK_REPLACE = (
    "copy off the files you need (if file sharing is off, take the disk out and connect it to a Mac with a "
    "SATA-to-USB adapter), replace the disk, then erase the new disk in AirPort Utility and "
    f"{_PAYLOAD_REINSTALL}"
)
# The same for the USB disk Samba runs from, which these words name where the
# others say "the device's disk".
SAMBA_USB_DISK = "the USB disk Samba is installed on"
USB_DISK_REPLACE = (
    "connect the USB disk to a Mac and copy off the files you need, replace the disk, then erase the new disk in "
    f"AirPort Utility and {_PAYLOAD_REINSTALL}"
)


@dataclass(frozen=True)
class DiskPayloadProblem:
    """A verdict the manager's title carries (token), which holds however
    long anything waits. samba_off: Samba is off for it; otherwise Samba
    serves and only rsync, which is optional, is off. replaces_disk: the disk
    could not read the files, so a new disk is the fix, not a reinstall."""

    token: str
    step_id: str
    cause: str
    error_type: type[DiskPayloadError]

    @property
    def code(self) -> str:
        return self.error_type.code

    @property
    def samba_off(self) -> bool:
        return self.error_type.samba_off

    @property
    def replaces_disk(self) -> bool:
        return self.error_type.replaces_disk

    @property
    def fix(self) -> str:
        """What ends it, as Checkup's line says."""
        return DISK_REPLACE if self.replaces_disk else _PAYLOAD_REINSTALL

    @property
    def message(self) -> str:
        """A check result's line."""
        return f"{self.cause}; {self.fix}"

    @property
    def usb_message(self) -> str:
        """The same when the files are on a USB disk, named where the disk
        matters: a disk to replace."""
        if not self.replaces_disk:
            return self.message
        return self.message.replace("the device's disk", SAMBA_USB_DISK, 1).replace(DISK_REPLACE, USB_DISK_REPLACE)

    @property
    def error(self) -> str:
        """The sentence an operation's error ends with; its code's next steps
        say what fixes it."""
        cause = self.cause if self.samba_off else f"file sharing and Time Machine are running, but {self.cause}"
        return f"{cause[:1].upper()}{cause[1:]}."

    def error_after(self, failure: str) -> str:
        """An operation's error: its own failure line when Samba is off for
        the verdict, which a verdict that leaves Samba on would contradict."""
        return f"{failure.rstrip()} {self.error}" if self.samba_off else self.error

    @property
    def debug_key(self) -> str:
        """Doctor's flag for it, the same key in every release's telemetry."""
        return self.token.replace("=", "_")


DISK_PAYLOAD_MISSING = DiskPayloadProblem(
    "payload=missing", "disk_payload",
    "no mounted disk holds this install's Samba files",
    DiskPayloadMissingError,
)
DISK_PAYLOAD_DAMAGED = DiskPayloadProblem(
    "payload=damaged", "disk_payload_damaged",
    "the Samba files on the disk are damaged and no longer match what was installed",
    DiskPayloadDamagedError,
)
# The disk returned an error reading the files, or returned them too slowly
# (the manager's read budget): it is failing, and a reinstall writes to it in
# vain.
DISK_PAYLOAD_UNREADABLE = DiskPayloadProblem(
    "payload=unreadable", "disk_payload_unreadable",
    "the device's disk could not read the Samba files, or only too slowly, so it is probably failing and file "
    "sharing is off",
    DiskPayloadUnreadableError,
)
RSYNC_MISSING = DiskPayloadProblem(
    "rsync=missing", "rsync_missing",
    "the rsync files are missing from the disk, so rsync is off",
    RsyncMissingError,
)
RSYNC_DAMAGED = DiskPayloadProblem(
    "rsync=damaged", "rsync_damaged",
    "the rsync file on the disk is damaged and no longer matches what was installed, so rsync is off",
    RsyncDamagedError,
)
RSYNC_UNREADABLE = DiskPayloadProblem(
    "rsync=unreadable", "rsync_unreadable",
    "the device's disk could not read the rsync file, or only too slowly, so rsync is off and the disk is "
    "probably failing",
    RsyncUnreadableError,
)
# Every verdict the manager's title can carry (stuck.h tc_manager_title),
# those that turn Samba off first. Doctor, deploy, activation and the restart
# after a disk repair all go through this list, so a new verdict reaches each.
DISK_PAYLOAD_PROBLEMS = (
    DISK_PAYLOAD_MISSING, DISK_PAYLOAD_DAMAGED, DISK_PAYLOAD_UNREADABLE,
    RSYNC_MISSING, RSYNC_DAMAGED, RSYNC_UNREADABLE,
)
# The verdicts that say the disk is failing (fix: a new disk).
DISK_UNREADABLE_PROBLEMS = tuple(problem for problem in DISK_PAYLOAD_PROBLEMS if problem.replaces_disk)


@dataclass(frozen=True)
class ManagerState:
    """One process listing's word on the runtime: the verdicts the manager's
    title carries, those that turn Samba off first, and whether Apple's ACPd
    runs (processes.acpd_running: None when the listing did not finish)."""

    problems: tuple[DiskPayloadProblem, ...] = ()
    acpd_running: bool | None = None
    # One manager runs (True), a finished listing shows none (False), or the
    # listing cannot tell (None: unfinished, an unreadable service, several).
    present: bool | None = None


def _manager_presence(output: str, rows: list) -> bool | None:
    if len(rows) == 1:
        return True
    if not rows and listing_complete(output) and not service_unreadable(output):
        return False
    return None


def read_manager_state(connection: SshConnection) -> ManagerState | None:
    """The manager's verdicts and ACPd, from one listing; None when ps could
    not be read, which says nothing about them (a caller keeps what it read
    before). ps only: the startup-age probe also execs the service for a clock
    reading this does not need."""
    try:
        proc = run_ssh(connection, PROCESS_SNAPSHOT_COMMAND, check=False, timeout=transport_deadline.cap(REMOTE_STATE_PROBE_TIMEOUT_SECONDS))
    except TransportError:
        return None
    if proc.returncode != 0:
        return None
    output = proc.stdout or ""
    rows = service_role_processes(output, "manager")
    title = list(rows[0].argv[1:]) if len(rows) == 1 else []
    return ManagerState(_title_payload_problems(title), acpd_running(output), _manager_presence(output, rows))


def manager_payload_problems(connection: SshConnection) -> tuple[DiskPayloadProblem, ...] | None:
    """The verdicts the manager's title carries now (read_manager_state)."""
    state = read_manager_state(connection)
    return None if state is None else state.problems


# A wait for the runtime ends when this many listings in a row, one attempt
# apart, show no ACPd. NetBSD 4 never starts ACPd again; on NetBSD 6 that is
# not known, so the second listing rules out a moment between two ACPds.
ACPD_GONE_LISTINGS = 2


class ManagerVerdicts:
    """The verdicts the manager's title carried at the last read that worked.
    A read that failed (manager_payload_problems' None) says nothing about
    them, so it leaves them as they were; an empty reading clears them.
    acpd_gone counts the listings in a row that finished without ACPd; any
    other read starts the count again."""

    def __init__(self, problems: tuple[DiskPayloadProblem, ...] = (), *, acpd_gone: int = 0,
                 manager_present: bool | None = None) -> None:
        self.problems = tuple(problems)
        self.acpd_gone = acpd_gone
        # Whether the manager runs, at the last listing that could tell.
        self.manager_present = manager_present

    def update(self, read: tuple[DiskPayloadProblem, ...] | None) -> None:
        if read is not None:
            self.problems = tuple(read)

    def update_state(self, state: ManagerState | None) -> None:
        """Take one read_manager_state reading."""
        self.update(None if state is None else state.problems)
        self.acpd_gone = self.acpd_gone + 1 if state is not None and state.acpd_running is False else 0
        if state is not None and state.present is not None:
            self.manager_present = state.present

    @property
    def acpd_quit(self) -> bool:
        """ACPd is gone: ACPD_GONE_LISTINGS listings in a row showed none."""
        return self.acpd_gone >= ACPD_GONE_LISTINGS

    @property
    def samba_off(self) -> DiskPayloadProblem | None:
        """The verdict that keeps Samba off, if any."""
        return next((problem for problem in self.problems if problem.samba_off), None)

    @property
    def rsync(self) -> DiskPayloadProblem | None:
        """rsync's verdict, if any: it keeps only rsync off."""
        return next((problem for problem in self.problems if not problem.samba_off), None)

    def ending(self, samba_ready: bool) -> DiskPayloadProblem | None:
        """The verdict a wait for the runtime ends at: one that keeps Samba
        off at once; rsync's once Samba serves, so the result says how Samba
        is and that only rsync failed."""
        return self.samba_off or (self.rsync if samba_ready else None)

    def lasting(self) -> ManagerVerdicts:
        """The verdicts that end a wait before its window is over: all but
        those for files the disk could not read. The manager reads those
        again within seconds and clears the verdict once the disk returns
        them, as after one slow read while a cold disk settles, so a wait
        goes on through it and reports it only at its end."""
        return ManagerVerdicts(
            tuple(problem for problem in self.problems if not problem.replaces_disk), acpd_gone=self.acpd_gone,
            manager_present=self.manager_present,
        )


def _title_payload_problems(title: list[str]) -> tuple[DiskPayloadProblem, ...]:
    return tuple(problem for problem in DISK_PAYLOAD_PROBLEMS if problem.token in title)


def _title_held(title: list[str]) -> int:
    values = [word.removeprefix("held=") for word in title if word.startswith("held=")]
    return int(values[0]) if len(values) == 1 and _DECIMAL.fullmatch(values[0]) else 0


def _title_unmounted_since(title: list[str]) -> int | None:
    values = [word.removeprefix("unmounted=") for word in title if word.startswith("unmounted=")]
    return int(values[0]) if len(values) == 1 and _DECIMAL.fullmatch(values[0]) else None


@dataclass(frozen=True)
class ListenerWait:
    """A program the manager keeps running on one family while its restart
    waits (the title's wait=, build/native/service/lifecycle.h): the family it
    lacks, and what the restart waits for, its deadline or its clients."""
    program: str
    family: str
    until: str

    @property
    def served(self) -> str:
        return "IPv6" if self.family == "IPv4" else "IPv4"


def _title_listener_waits(title: list[str]) -> tuple[ListenerWait, ...]:
    values = [word.removeprefix("wait=") for word in title if word.startswith("wait=")]
    if len(values) != 1:
        return ()
    waits = []
    for item in values[0].split(","):
        parts = item.split(":")
        if len(parts) == 3 and parts[1] in ("IPv4", "IPv6") and parts[2] in ("deadline", "clients"):
            waits.append(ListenerWait(*parts))
    return tuple(waits)


RSYNC_NOT_RUNNING_STEP = "rsync_not_running"
# The step a wait ends with when a finished listing shows no manager.
MANAGER_NOT_RUNNING_STEP = "manager_not_running"
MANAGER_NOT_RUNNING_DETAIL = "The runtime manager is not running"
# The step a wait for the runtime ends with when ACPd is gone (ManagerVerdicts.acpd_quit).
ACPD_QUIT_STEP = "acpd_quit"
ACPD_QUIT_STEP_DETAIL = "Apple ACPd is not running"


def _rsync_not_running(result: ManagedRuntimeProbeResult) -> ManagedRuntimeProbeResult:
    """Samba serves, but rsync is not: the result says so in a step of its own."""
    detail = "; ".join(step.detail for step in result.extra_steps if step.status == "fail" and step.detail)
    step = ProbeStepResult(id=RSYNC_NOT_RUNNING_STEP, status="fail", detail=detail or "rsync is not running")
    return replace(result, ready=False, detail=step.detail, extra_steps=result.extra_steps + (step,))


def runtime_payload_problem(result: ManagedRuntimeProbeResult) -> DiskPayloadProblem | None:
    ids = {step.id for step in result.steps}
    return next((problem for problem in DISK_PAYLOAD_PROBLEMS if problem.step_id in ids), None)


def probe_managed_runtime_conn(
    connection: SshConnection,
    *,
    timeout_seconds: int = 120,
    poll_interval_seconds: float = 5.0,
    smbd_mdns_stagger_seconds: float = 1.0,
    mdns_settle_seconds: float = 3.0,
    final_attempts: int = RUNTIME_READINESS_FINAL_ATTEMPTS,
    wait: HomeWait | None = None,
) -> ManagedRuntimeProbeResult:
    final_attempts = max(0, final_attempts)
    deadline = time.monotonic() + timeout_seconds
    attempts: list[RuntimeProbeAttemptSummary] = []
    last_result: ManagedRuntimeProbeResult | None = None
    verdicts = ManagerVerdicts()
    phase: RuntimeProbeAttemptPhase = "soft_window"
    finals_left = final_attempts
    lost: TransportError | None = None
    refused = told = False

    def finish(result: ManagedRuntimeProbeResult) -> ManagedRuntimeProbeResult:
        return _runtime_result_with_attempts(
            result,
            attempts=attempts,
            soft_timeout_seconds=timeout_seconds,
            final_attempts_allowed=final_attempts,
        )

    # The soft window polls until the deadline, then a few final checks run
    # back to back. Each attempt in either ends the same way (_runtime_outcome),
    # except that in the soft window a verdict the manager may still clear
    # (ManagerVerdicts.lasting) does not end it.
    # The service supplies one clock for the whole verification. A dropped
    # connection interrupts a single pass, never the whole polling window.
    def remaining() -> float:
        return wait.remaining() if wait else deadline - time.monotonic()

    while True:
        if wait and wait.away():
            close_ssh_masters(endpoint_host(connection.host))
            verdicts, last_result = ManagerVerdicts(), None
            if not wait.until_home():
                break
        if phase == "soft_window" and remaining() <= 0:
            phase = "final_check"
        if phase == "final_check":
            if not finals_left or (wait and wait.limit() <= 0):
                break
            finals_left -= 1
        start = wait.begin() if wait else None
        spent = 0.0
        try:
            result, summary = _run_runtime_probe_attempt(
                connection,
                index=len(attempts) + 1,
                phase=phase,
                smbd_mdns_stagger_seconds=smbd_mdns_stagger_seconds,
                mdns_settle_seconds=mdns_settle_seconds,
            )
            attempts.append(summary)
            try:
                manager = read_manager_state(connection)
            except transport_deadline.Expired:
                # The pass is complete, and only its result decides.
                manager = None
            ended, lost, refused, spent = "complete", None, False, summary.duration_seconds
        except transport_deadline.Expired:
            if not wait:
                raise
            ended = "cut"
        except SshCannotForkError:
            # The device had no process or memory to spare for one of the
            # checks, as while it starts: that says nothing of its services,
            # and the pass may find them ready once it has.
            ended, refused = "refused", True
        except TransportError as exc:
            if not wait or not ssh_connection_failed(exc):
                raise
            ended, lost = "lost", exc
        # A complete pass counts however late it is, and one that was refused
        # or cut off by the time leaves what the ones before it found. This
        # computer's move or sleep, or a lost connection, voids that too.
        if wait and wait.interrupted(start):
            ended = "moved"
        if ended == "cut":
            continue
        if ended in ("lost", "moved"):
            verdicts, last_result = ManagerVerdicts(), None
            close_ssh_masters(endpoint_host(connection.host))
            if lost and not told:
                told = True
                wait.callbacks.message("The connection to the device was lost. Trying again...")
            if not wait.pause() and finals_left:
                # The connection gets a moment before the last passes too.
                time.sleep(min(poll_interval_seconds, max(0.0, wait.limit())))
            continue
        if ended == "complete":
            last_result = result
            verdicts.update_state(manager)
            outcome = _runtime_outcome(result, verdicts if phase == "final_check" else verdicts.lasting())
            if outcome is not None:
                return finish(outcome)
        if wait and phase == "soft_window":
            wait.pause(max(0, poll_interval_seconds - spent))
        elif phase == "soft_window":
            _sleep_until_next_runtime_attempt(
                attempt_duration_seconds=spent,
                poll_interval_seconds=poll_interval_seconds,
                deadline=deadline,
            )
        elif ended == "refused" and finals_left:
            # The final passes run back to back; the device gets a moment too.
            time.sleep(min(poll_interval_seconds, max(0.0, wait.limit())) if wait else poll_interval_seconds)

    if last_result is None and lost:
        raise lost
    if last_result is None and refused:
        # The process list the caller reads next says whether it still is so
        # (device.held_up).
        no_room = ReadinessProbeResult(
            False, CANNOT_START_PROGRAMS_MESSAGE, (ProbeStepResult("runtime", "fail", CANNOT_START_PROGRAMS_MESSAGE),))
        last_result = ManagedRuntimeProbeResult(False, CANNOT_START_PROGRAMS_MESSAGE, no_room, no_room)
    if last_result is None and wait:
        detail = "The device did not answer the service checks in time."
        silent = ReadinessProbeResult(False, detail, (ProbeStepResult("runtime", "timeout", detail),))
        last_result = ManagedRuntimeProbeResult(False, detail, silent, silent)
    if last_result is None:
        last_result = ManagedRuntimeProbeResult(
            ready=False,
            detail="managed runtime not ready",
            smbd=ReadinessProbeResult(ready=False, detail="managed smbd not ready"),
            mdns=ReadinessProbeResult(ready=False, detail="managed mDNS registrant not active"),
        )
    return finish(_runtime_outcome(
        last_result, verdicts, timeout_detail=_runtime_timeout_detail(timeout_seconds, final_attempts),
    ))


def _runtime_outcome(
    result: ManagedRuntimeProbeResult,
    verdicts: ManagerVerdicts,
    *,
    timeout_detail: str | None = None,
) -> ManagedRuntimeProbeResult | None:
    """How a wait for the runtime ends after an attempt. Samba and rsync are
    judged alike: ready, unless a finished listing shows no manager behind
    the listeners (a listing that cannot tell leaves the listeners to
    decide); once ACPd is gone while Samba is off, which no wait brings back
    (a verdict seen while the last listing lacked ACPd waits for the next
    one); at a verdict in the manager's title, which holds however long it
    waits (rsync's once Samba serves, so the result says how Samba is);
    else, at the deadline (timeout_detail), whichever is not ready: no
    manager, rsync alone while Samba serves, or the runtime timed out. None:
    wait on."""
    result = replace(result, manager_present=verdicts.manager_present)
    if result.ready and verdicts.manager_present is not False:
        return result
    if result.ready:
        return _manager_not_running(result) if timeout_detail is not None else None
    if verdicts.acpd_quit and not result.samba_ready:
        # Without ACPd the manager can read no disk and no setting, so it
        # never starts Samba; its title's verdicts may be out of date too.
        step = ProbeStepResult(id=ACPD_QUIT_STEP, status="fail", detail=ACPD_QUIT_STEP_DETAIL)
        return replace(
            result, detail=f"{ACPD_QUIT_STEP_DETAIL}; {result.detail}", extra_steps=result.extra_steps + (step,),
        )
    problem = verdicts.ending(result.samba_ready)
    if problem is not None and verdicts.acpd_gone and not result.samba_ready and timeout_detail is None:
        # The last listing had no ACPd: the next one says whether the
        # verdict stands (ACPd back) or ACPd quit, which comes first.
        return None
    if problem is not None:
        step = ProbeStepResult(id=problem.step_id, status="fail", detail=problem.message)
        return replace(result, detail=problem.message, extra_steps=result.extra_steps + (step,))
    if timeout_detail is None:
        return None
    if verdicts.manager_present is False:
        return _manager_not_running(result)
    if result.samba_ready:
        return _rsync_not_running(result)
    step = ProbeStepResult(id="runtime_timeout", status="fail", detail=timeout_detail)
    return replace(
        result,
        ready=False,
        detail=f"{timeout_detail}; {result.detail}",
        extra_steps=result.extra_steps + (step,),
    )


def _manager_not_running(result: ManagedRuntimeProbeResult) -> ManagedRuntimeProbeResult:
    step = ProbeStepResult(id=MANAGER_NOT_RUNNING_STEP, status="fail", detail=MANAGER_NOT_RUNNING_DETAIL)
    return replace(result, ready=False, detail=f"{step.detail}; {result.detail}", extra_steps=result.extra_steps + (step,))


def flash_runtime_config_present_conn(connection: SshConnection) -> bool:
    script = f"[ -f {shlex.quote(FLASH_RUNTIME_CONFIG)} ]"
    proc = run_ssh(
        connection,
        f"/bin/sh -c {shlex.quote(script)}",
        check=False,
        timeout=REMOTE_STATE_PROBE_TIMEOUT_SECONDS,
    )
    return proc.returncode == 0


def deployed_version_script() -> str:
    """Shell that prints the installed release tag and version code from the
    Flash config, each empty when the config or the key is missing, and a
    `setting.KEY=value` line for each compared setting the config sets."""
    settings = "".join(
        f'[ "${{{key}+set}}" = set ] && printf "setting.{key}=%s\\n" "${key}"; '
        for key in COMPARED_FLASH_KEYS
    )
    return (
        f"config={shlex.quote(FLASH_RUNTIME_CONFIG)}; "
        "TC_DEPLOY_RELEASE_TAG=; "
        "TC_DEPLOY_CLI_VERSION_CODE=; "
        f"unset {' '.join(COMPARED_FLASH_KEYS)}; "
        'if [ -f "$config" ]; then . "$config" >/dev/null 2>&1 || true; fi; '
        'printf "release_tag=%s\\n" "$TC_DEPLOY_RELEASE_TAG"; '
        'printf "cli_version_code=%s\\n" "$TC_DEPLOY_CLI_VERSION_CODE"; '
        f"{settings}true"
    )


def read_deployed_version_conn(connection: SshConnection) -> DeployedVersionProbeResult:
    proc = run_ssh(
        connection,
        f"/bin/sh -c {shlex.quote(deployed_version_script())}",
        check=False,
        timeout=REMOTE_STATE_PROBE_TIMEOUT_SECONDS,
    )
    return parse_deployed_version(proc.stdout)


def _installed_setting_value(key: str, value: str) -> str:
    """A Flash config value as the device reads it, in the form deploy
    writes: a boolean config_bool_value (common/config.c) accepts as 1 or 0,
    and the idle timer's digits without leading zeros, or its fallback for a
    value the device ignores. Anything the device would
    refuse stays as written, so it differs from every setting."""
    if key == "ATA_IDLE_SECONDS":
        return device_ata_idle_seconds(value)
    lowered = value.lower()
    if lowered in ("1", "true", "yes"):
        return "1"
    if lowered in ("0", "false", "no"):
        return "0"
    return value


def parse_deployed_version(stdout: str) -> DeployedVersionProbeResult:
    values: dict[str, str] = {}
    for raw_line in stdout.splitlines():
        key, sep, value = raw_line.partition("=")
        if sep:
            values[key.strip()] = value.strip()

    release_tag = values.get("release_tag") or None
    raw_version_code = values.get("cli_version_code") or ""
    try:
        version_code = int(raw_version_code)
    except ValueError:
        version_code = None

    detail = "ok" if release_tag is not None and version_code is not None else "missing version metadata"
    installed_settings = tuple(
        (key.removeprefix("setting."), _installed_setting_value(key.removeprefix("setting."), value))
        for key, value in values.items()
        if key.startswith("setting.") and key.removeprefix("setting.") in COMPARED_FLASH_KEYS
    )
    return DeployedVersionProbeResult(release_tag, version_code, detail, installed_settings)


def runtime_ram_root_present_conn(connection: SshConnection) -> bool:
    script = f"[ -d {shlex.quote(RUNTIME_RAM_ROOT)} ]"
    proc = run_ssh(
        connection,
        f"/bin/sh -c {shlex.quote(script)}",
        check=False,
        timeout=REMOTE_STATE_PROBE_TIMEOUT_SECONDS,
    )
    return proc.returncode == 0


DEVICE_IFCONFIG_COMMAND = "/sbin/ifconfig -a"
_IFCONFIG_HEADER_RE = re.compile(r"^(\S+): flags=([0-9a-fA-F]+)<([^>]*)>")
_IFCONFIG_INET_RE = re.compile(r"^\s+inet\s+(?:alias\s+)?(\S+)\s+netmask\s+(\S+)(?:\s+broadcast\s+(\S+))?")
_IFCONFIG_INET_ADDRESS_RE = re.compile(r"^\s+inet\s+(?:alias\s+)?(\S+)")
_IFCONFIG_INET6_RE = re.compile(r"^\s+inet6\s+(?:alias\s+)?(\S+)\s+prefixlen\s+(\d+)")


@dataclass(frozen=True)
class DeviceIpv4Entry:
    interface: str
    address: str
    netmask: str
    broadcast: str

    @property
    def network(self) -> str:
        return str(ipaddress.IPv4Network(f"{self.address}/{self.netmask}", strict=False))


@dataclass(frozen=True)
class DeviceIpv4SubnetsProbeResult:
    entries: tuple[DeviceIpv4Entry, ...] = ()
    error: str | None = None


def _parse_ifconfig_netmask(value: str) -> ipaddress.IPv4Address | None:
    try:
        if value.lower().startswith("0x"):
            return ipaddress.IPv4Address(int(value, 16))
        return ipaddress.IPv4Address(value)
    except ValueError:
        return None


def _parse_ifconfig_inet(interface: str, line: str) -> DeviceIpv4Entry | None:
    match = _IFCONFIG_INET_RE.match(line)
    if match is None:
        return None
    try:
        address = ipaddress.IPv4Address(match.group(1))
    except ValueError:
        return None
    netmask = _parse_ifconfig_netmask(match.group(2))
    if netmask is None or int(address) == 0 or int(netmask) == 0:
        return None
    try:
        network = ipaddress.IPv4Network(f"{address}/{netmask}", strict=False)
    except ValueError:
        return None
    broadcast = network.broadcast_address
    if match.group(3) is not None:
        try:
            broadcast = ipaddress.IPv4Address(match.group(3))
        except ValueError:
            return None
    return DeviceIpv4Entry(interface, str(address), str(netmask), str(broadcast))


def parse_ifconfig_ipv4_entries(text: str) -> tuple[DeviceIpv4Entry, ...]:
    """Return the IPv4 addresses Apple's wcifsnd answers NBNS queries on.

    Its interface scan (NetBSD 6 `0x4a56ac`, NetBSD 4 `0x3dffd8`) keeps each
    nonzero AF_INET address on an interface that is UP and BROADCAST and not
    LOOPBACK, and a 169.254/16 address only when that interface has no IPv4
    address outside 169.254/16, 0.0.0.0 included: dhclient-script leaves
    0.0.0.0 on the interface while it looks for a lease. Aliases are separate
    entries. Apple can also filter by the configured `Interfaces` name; the
    discovery role runs wcifsnd without that filter.
    """
    interfaces: list[tuple[list[DeviceIpv4Entry], list[bool]]] = []
    interface: str | None = None
    for line in text.splitlines():
        header = _IFCONFIG_HEADER_RE.match(line)
        if header is not None:
            flags = set(header.group(3).split(","))
            interface = None
            if {"UP", "BROADCAST"} <= flags and "LOOPBACK" not in flags:
                interface = header.group(1)
                interfaces.append(([], [False]))
            continue
        if not line[:1].isspace():
            interface = None
            continue
        if interface is None:
            continue
        entries, outside_link_local = interfaces[-1]
        raw = _IFCONFIG_INET_ADDRESS_RE.match(line)
        if raw is not None and ipv4_address_kind(raw.group(1)) not in (None, "link_local"):
            # Any other address counts, 0.0.0.0 and one whose netmask this
            # parser cannot read included: the kernel lists it to wcifsnd.
            outside_link_local[0] = True
        entry = _parse_ifconfig_inet(interface, line)
        if entry is not None:
            entries.append(entry)

    result: list[DeviceIpv4Entry] = []
    for entries, outside_link_local in interfaces:
        result.extend(
            entry for entry in entries
            if not (outside_link_local[0] and ipaddress.IPv4Address(entry.address).is_link_local)
        )
    return tuple(result)


_RFC1918_NETWORKS = tuple(ipaddress.IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def ipv4_address_kind(address: str) -> str | None:
    """What kind of IPv4 address this is, for telemetry that must not carry
    the address: zero, loopback, link_local, private or public (None when it
    is not an IPv4 address)."""
    try:
        parsed = ipaddress.IPv4Address(address)
    except ValueError:
        return None
    if int(parsed) == 0:
        return "zero"
    if parsed.is_loopback:
        return "loopback"
    if parsed.is_link_local:
        return "link_local"
    # RFC 1918, as native addr4_kind counts it: ipaddress's is_private also
    # takes documentation and benchmarking ranges.
    if any(parsed in network for network in _RFC1918_NETWORKS):
        return "private"
    return "public"


@dataclass(frozen=True)
class DeviceInterfaceIpv4:
    """One interface's IPv4 addresses as ifconfig lists them, reduced to the
    interface flags and each address's kind (ipv4_address_kind)."""
    interface: str
    flags: str
    kinds: tuple[str, ...]


def parse_ifconfig_interface_ipv4(text: str) -> tuple[DeviceInterfaceIpv4, ...]:
    """Every UP, non-loopback interface that has an IPv4 address, with every
    such address: aliases, 0.0.0.0 (dhclient-script sets it while it looks
    for a lease) and 169.254 included. Apple's wcifsnd decides which of them
    it answers NBNS on from exactly this list (parse_ifconfig_ipv4_entries)."""
    interfaces: list[DeviceInterfaceIpv4] = []
    current: tuple[str, str] | None = None
    kinds: list[str] = []

    def flush() -> None:
        if current is not None and kinds:
            interfaces.append(DeviceInterfaceIpv4(current[0], current[1], tuple(kinds)))

    for line in text.splitlines():
        header = _IFCONFIG_HEADER_RE.match(line)
        if header is not None:
            flush()
            names = set(header.group(3).split(","))
            current = None
            kinds = []
            if "UP" in names and "LOOPBACK" not in names:
                current = (header.group(1), f"0x{header.group(2).lower()}")
            continue
        if not line[:1].isspace():
            flush()
            current = None
            kinds = []
            continue
        if current is None:
            continue
        match = _IFCONFIG_INET_ADDRESS_RE.match(line)
        kind = ipv4_address_kind(match.group(1)) if match is not None else None
        if kind is not None:
            kinds.append(kind)
    flush()
    return tuple(interfaces)


def link_plan_ipv4_kinds(plan: dict[str, object] | None) -> dict[str, list[str]]:
    """The kind of each IPv4 address discovery's link plan holds on each link
    it shares SMB on, by link name: the addresses native NBNS is decided from."""
    if not isinstance(plan, dict):
        return {}
    links = plan.get("links")
    addresses = plan.get("addresses")
    if not isinstance(links, list) or not isinstance(addresses, list):
        return {}
    kinds: dict[str, list[str]] = {}
    for link in links:
        if not link_shares_smb(link):
            continue
        index = link.get("index")
        name = str(link.get("name") or f"#{index}")
        kinds[name] = [
            kind for address in addresses
            if isinstance(address, dict) and address.get("family") == "inet" and address.get("link") == index
            and (kind := ipv4_address_kind(str(address.get("addr", "")))) is not None
        ]
    return kinds


def _parse_ifconfig_network(line: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    entry = _parse_ifconfig_inet("", line)
    if entry is not None:
        return ipaddress.IPv4Network(entry.network)
    match = _IFCONFIG_INET6_RE.match(line)
    if match is None:
        return None
    try:
        return ipaddress.IPv6Interface(f"{match.group(1).partition('%')[0]}/{match.group(2)}").network
    except ValueError:
        return None


def parse_ifconfig_networks(text: str) -> tuple[str, ...]:
    """The networks the device is on, in both address families.

    Every interface that is UP and not LOOPBACK counts, so a router-mode
    device lists its WAN network too. Link-local networks are left out: every
    link has one, so they cannot tell two networks apart.
    """
    networks: list[str] = []
    interface_up = False
    for line in text.splitlines():
        header = _IFCONFIG_HEADER_RE.match(line)
        if header is not None:
            flags = set(header.group(3).split(","))
            interface_up = "UP" in flags and "LOOPBACK" not in flags
            continue
        if not line[:1].isspace():
            interface_up = False
            continue
        if not interface_up:
            continue
        network = _parse_ifconfig_network(line)
        if network is None or network.network_address.is_link_local or network.network_address.is_loopback:
            continue
        if str(network) not in networks:
            networks.append(str(network))
    return tuple(networks)


@dataclass(frozen=True)
class DeviceNetworksProbeResult:
    ipv4_entries: tuple[DeviceIpv4Entry, ...] = ()
    networks: tuple[str, ...] = ()
    error: str | None = None
    interfaces: tuple[DeviceInterfaceIpv4, ...] = ()

    def ipv4_kinds_telemetry(self) -> dict[str, object]:
        """Each interface's flags and address kinds, or the probe error."""
        if self.error is not None:
            return {"error": self.error}
        return {item.interface: {"flags": item.flags, "kinds": list(item.kinds)} for item in self.interfaces}

    @property
    def ipv4_subnets(self) -> DeviceIpv4SubnetsProbeResult:
        if self.error is not None:
            return DeviceIpv4SubnetsProbeResult(error=self.error)
        if not self.ipv4_entries:
            return DeviceIpv4SubnetsProbeResult(error="ifconfig listed no broadcast IPv4 address")
        return DeviceIpv4SubnetsProbeResult(self.ipv4_entries)


def probe_device_networks_conn(connection: SshConnection) -> DeviceNetworksProbeResult:
    try:
        proc = run_ssh(connection, DEVICE_IFCONFIG_COMMAND, check=False, timeout=REMOTE_STATE_PROBE_TIMEOUT_SECONDS)
    except SshCommandTimeout:
        return DeviceNetworksProbeResult(error="ifconfig timed out")
    if proc.returncode != 0:
        return DeviceNetworksProbeResult(error=f"ifconfig exited {proc.returncode}")
    text = proc.stdout or ""
    return DeviceNetworksProbeResult(
        parse_ifconfig_ipv4_entries(text), parse_ifconfig_networks(text), interfaces=parse_ifconfig_interface_ipv4(text),
    )


# The manager's title (build/native/service/stuck.h tc_manager_title) is read
# from PROCESS_SNAPSHOT_COMMAND. The title's started= and this reading are the
# same clock, the kernel's monotonic one, read in that order so the age cannot
# come out negative.
# The manager's lines on the stock diskd's TERM and the acpd reads after it
# (build/native/service/acpd_reads.h), as term=LINE without the timestamp.
# The device has no grep, and NetBSD 4's sed has no \|.
HANDOFF_LOG_SED = (
    "sed -n -e 's/.*manager: diskd: \\(TERM .*\\)/term=\\1/p' "
    "-e 's/.*manager: diskd: \\(acpd reads .*\\)/term=\\1/p'"
)
MANAGER_STARTUP_AGE_COMMAND = (
    PROCESS_SNAPSHOT_COMMAND
    + ' | sed "s/^/ps=/"; '
    'echo "now_ms=$("${RUNTIME_SERVICE_BIN:-/mnt/Flash/service}" --print-monotonic-ms 2>/dev/null)"; '
    + HANDOFF_LOG_SED + " " + RUNTIME_RAM_ROOT + "/var/runtime.log 2>/dev/null; true"
)
_DECIMAL = re.compile(r"[0-9]+")


@dataclass(frozen=True)
class ManagerStartupAgeProbeResult:
    manager_started_seconds_ago: float | None
    detail: str
    started_monotonic_s: int | None = None
    # The clock reading itself, kept whatever the manager's state, for a
    # check's own time (runtime_verification's acpd_after_start).
    now_monotonic_ms: int | None = None
    # The verdicts the title carries (DISK_PAYLOAD_PROBLEMS), in its order.
    payload_problems: tuple[DiskPayloadProblem, ...] = ()
    # The title's unmounted=: since when a disk MaSt lists has kept Samba off
    # by not mounting, in seconds on the started= clock. The manager shows it
    # only once that has lasted 10 minutes (TC_UNMOUNTED_MS). diskd can hang on
    # a disk that stopped answering; a restart clears it.
    unmounted_since: int | None = None
    # Whether Apple's ACPd runs, from the same listing (processes.acpd_running):
    # None when the listing did not finish or was not read. Its pids then: a
    # different pid on a unit whose uptime ran on is an ACPd started again.
    acpd_running: bool | None = None
    acpd_pids: tuple[int, ...] = ()
    # The title's diskd= word (diskd.parse_diskd_handoff): None when there is
    # none (a manager before v3.8.5) or this release cannot read it.
    handoff: DiskdHandoff | None = None
    # The title's held=: seconds the stock diskd's TERM waited for it to idle
    # (README F19), 0 without the word; None without a diskd= word.
    handoff_held_s: int | None = None
    # The manager's log lines on the stock diskd's TERM and the acpd reads
    # after it, oldest first, each without its timestamp and prefix
    # ("TERM diskd=...", "acpd reads ms=..."); empty when it sent none.
    handoff_log: tuple[str, ...] = ()
    # The title's wait=: programs answering on one family while their
    # restart waits (doctor says why their listener is missing).
    listener_waits: tuple[ListenerWait, ...] = ()
    # False when the device did not answer: everything above is then unknown.
    answered: bool = True


def probe_manager_startup_age_conn(connection: SshConnection) -> ManagerStartupAgeProbeResult:
    # The age is now minus the manager's start, both on the device kernel's
    # monotonic clock. A boot can start from a clock a day behind; sntpd then
    # steps it, and ps's elapsed time (now minus a start recorded before the
    # step, both wall clock) showed a 55 s old manager as 86577 s old.
    try:
        proc = _run_script(
            connection,
            MANAGER_STARTUP_AGE_COMMAND,
            timeout=REMOTE_STATE_PROBE_TIMEOUT_SECONDS,
        )
    except SshCommandTimeout:
        return ManagerStartupAgeProbeResult(None, "manager startup age probe timed out", answered=False)
    if proc.returncode != 0:
        return ManagerStartupAgeProbeResult(None, f"manager startup age probe failed (rc={proc.returncode})", answered=False)
    ps_rows: list[str] = []
    handoff_log: list[str] = []
    now_text = ""
    for line in (proc.stdout or "").splitlines():
        key, _, value = line.partition("=")
        if key == "ps":
            ps_rows.append(value)
        elif key == "now_ms":
            now_text = value.strip()
        elif key == "term":
            handoff_log.append(value.strip())
    # ps's status is lost in the pipe (NetBSD 4's sh has no pipefail); a
    # listing that always includes this shell's own processes came back empty.
    if not ps_rows:
        return ManagerStartupAgeProbeResult(None, "process listing failed", answered=False)
    listing = "\n".join(ps_rows)
    running = acpd_running(listing)
    acpd = {
        "acpd_running": running,
        "acpd_pids": tuple(p.pid for p in parse_ps_rows(listing) if p.ucomm == "ACPd" and not p.zombie)
        if running is not None else (),
        "now_monotonic_ms": int(now_text) if _DECIMAL.fullmatch(now_text) else None,
        "handoff_log": tuple(handoff_log),
    }
    rows = service_role_processes(listing, "manager")
    if not rows and service_unreadable(listing):
        return ManagerStartupAgeProbeResult(None, MANAGER_UNREADABLE, **acpd)
    if not rows:
        return ManagerStartupAgeProbeResult(None, "manager is not running", **acpd)
    if len(rows) > 1:
        return ManagerStartupAgeProbeResult(None, f"{len(rows)} manager processes are running", **acpd)
    title = list(rows[0].argv[1:])
    return replace(
        _manager_startup_age(title, now_text),
        payload_problems=_title_payload_problems(title),
        unmounted_since=_title_unmounted_since(title),
        listener_waits=_title_listener_waits(title),
        handoff=parse_diskd_handoff(title),
        handoff_held_s=_title_held(title) if any(word.startswith("diskd=") for word in title) else None,
        **acpd,
    )


def _manager_startup_age(title: list[str], now_text: str) -> ManagerStartupAgeProbeResult:
    started_words = [word.removeprefix("started=") for word in title if word.startswith("started=")]
    if len(started_words) != 1 or not _DECIMAL.fullmatch(started_words[0]):
        return ManagerStartupAgeProbeResult(None, "manager title has no start time (an older release, or its clock read failed)")
    started = int(started_words[0])
    if not _DECIMAL.fullmatch(now_text):
        return ManagerStartupAgeProbeResult(
            None, "device monotonic clock unavailable (service --print-monotonic-ms failed)", started
        )
    now_ms = int(now_text)
    seconds_ago = now_ms // 1000 - started
    if seconds_ago < 0:
        return ManagerStartupAgeProbeResult(
            None, f"manager start {started}s is after the device clock reading {now_ms} ms", started, now_ms
        )
    return ManagerStartupAgeProbeResult(float(seconds_ago), f"manager started {seconds_ago}s ago", started, now_ms)


# smbd resolves the device hostname at every login (issue #54), so the manager
# holds Samba until ACPd has set it, and staging maps it in /etc/hosts. One
# command reads the name, the manager's title, the hosts file, and the wait the
# manager logged at boot (best effort: the manager trims runtime.log).
DEVICE_HOSTNAME_PROBE_COMMAND = (
    'echo "hostname=$(/bin/hostname 2>/dev/null)"; '
    + PROCESS_SNAPSHOT_COMMAND
    + ' | sed "s/^/ps=/"; '
    'sed "s/^/hosts=/" /etc/hosts 2>/dev/null; '
    "sed -n 's/.*manager: hostname found: [^ ]* after \\([0-9]*\\) ms.*/found=\\1/p' "
    + RUNTIME_RAM_ROOT
    + "/var/runtime.log 2>/dev/null; true"
)
# What the manager's our_line() and maps() (build/native/service/hosts.c) read
# in an /etc/hosts line, byte for byte; tests/native/test_hosts.py runs both on
# the same lines. The probe's SSH output is decoded as UTF-8 with replacement,
# so a line that is not valid UTF-8 reaches doctor with other bytes, and its
# lengths can differ from the manager's.
_OUR_HOSTS_LINE_PREFIX = b"127.0.0.1\t"
_HOSTS_NAME_MAX_BYTES = 255
_HOSTS_LINE_MAX_BYTES = 1023
_HOSTS_SEPARATORS = re.compile(rb"[ \t\r]+")


def _our_hosts_line_name(line: str) -> str | None:
    """The name in a line of the manager's form, 127.0.0.1<TAB><n> <n>.local."""
    data = line.encode("utf-8")
    if not data.startswith(_OUR_HOSTS_LINE_PREFIX):
        return None
    rest = data[len(_OUR_HOSTS_LINE_PREFIX):]
    length = rest.find(b" ")
    if not 0 < length <= _HOSTS_NAME_MAX_BYTES:
        return None
    name = rest[:length]
    if rest != name + b" " + name + b".local":
        return None
    return name.decode("utf-8")


def _hosts_line_names(line: str) -> list[bytes]:
    """The names a line maps: its words after the address, before any '#'."""
    data = line.encode("utf-8")[:_HOSTS_LINE_MAX_BYTES].split(b"#", 1)[0]
    return [word for word in _HOSTS_SEPARATORS.split(data) if word][1:]


@dataclass(frozen=True)
class DeviceHostnameProbeResult:
    hostname: str
    hosts_lines: tuple[str, ...] = ()
    manager_waiting: bool = False
    boot_wait_ms: int | None = None
    error: str | None = None

    @property
    def mapped(self) -> bool:
        """Whether any line (comments ignored) maps the hostname or hostname.local."""
        if not self.hostname:
            return False
        names = {self.hostname.encode("utf-8"), f"{self.hostname}.local".encode("utf-8")}
        return any(name in names for line in self.hosts_lines for name in _hosts_line_names(line))

    @property
    def stale_names(self) -> tuple[str, ...]:
        """Other names still mapped by lines in the manager's own form."""
        if not self.hostname:
            return ()  # with no current name, no mapping is "earlier"
        stale = []
        for line in self.hosts_lines:
            name = _our_hosts_line_name(line)
            if name is not None and name != self.hostname:
                stale.append(name)
        return tuple(stale)


def parse_device_hostname_probe(stdout: str) -> DeviceHostnameProbeResult:
    hostname = ""
    ps_rows: list[str] = []
    hosts_lines: list[str] = []
    boot_wait_ms = None
    # Split only at LF, as the manager does: a CR or other line separator
    # inside an /etc/hosts line belongs to that line.
    for line in stdout.split("\n"):
        key, _, value = line.partition("=")
        if key == "hostname":
            hostname = value  # the manager uses the kernel name as it is
        elif key == "ps":
            ps_rows.append(value)
        elif key == "hosts":
            hosts_lines.append(value)
        elif key == "found" and value.isdigit():
            boot_wait_ms = int(value)  # the latest manager's line is the last one
    waiting = any("waiting=hostname" in row.argv[1:] for row in service_role_processes("\n".join(ps_rows), "manager"))
    return DeviceHostnameProbeResult(hostname, tuple(hosts_lines), waiting, boot_wait_ms)


def probe_device_hostname_conn(connection: SshConnection) -> DeviceHostnameProbeResult:
    try:
        proc = _run_script(connection, DEVICE_HOSTNAME_PROBE_COMMAND, timeout=REMOTE_STATE_PROBE_TIMEOUT_SECONDS)
    except SshCommandTimeout:
        return DeviceHostnameProbeResult("", error="device hostname probe timed out")
    if proc.returncode != 0:
        return DeviceHostnameProbeResult("", error=f"device hostname probe failed (rc={proc.returncode})")
    return parse_device_hostname_probe(proc.stdout or "")


def limit_remote_log_tail(text: str) -> str:
    if len(text) <= REMOTE_LOG_TAIL_MAX_CHARS:
        return text
    return f"(truncated to last {REMOTE_LOG_TAIL_MAX_CHARS} chars)\n{text[-REMOTE_LOG_TAIL_MAX_CHARS:]}"


def read_remote_log_tail_conn(connection: SshConnection, path: str) -> str:
    quoted_path = shlex.quote(path)
    script = (
        f"if [ -f {quoted_path} ]; then "
        f"/usr/bin/tail -n {REMOTE_LOG_TAIL_LINES} {quoted_path}; "
        f"else echo '(missing {path})'; fi"
    )
    proc = run_ssh(
        connection,
        f"/bin/sh -c {shlex.quote(script)}",
        check=False,
        timeout=REMOTE_LOG_TAIL_TIMEOUT_SECONDS,
    )
    parts = []
    stdout = (proc.stdout or "").rstrip()
    stderr = (proc.stderr or "").rstrip()
    if stdout:
        parts.append(stdout)
    if stderr:
        parts.append(f"stderr: {stderr}")
    if proc.returncode != 0:
        parts.append(f"(exit {proc.returncode})")
    text = "\n".join(parts) if parts else "(empty)"
    return limit_remote_log_tail(text)


def read_runtime_payload_dir_conn(
    connection: SshConnection,
    *,
    timeout_seconds: int = REMOTE_STATE_PROBE_TIMEOUT_SECONDS,
) -> str | None:
    return parse_active_payload_dir(read_active_smb_conf_conn(connection, timeout_seconds=timeout_seconds))


def read_runtime_log_tails_conn(connection: SshConnection, *, skip_data_disk: str | None = None) -> dict[str, str]:
    """Tail the runtime logs; skip_data_disk, when given, is why the data-disk
    logs are not read. The first of those that times out ends their reading: a
    disk that did not answer one would hold a process for each of the rest."""
    logs: dict[str, str] = {}
    for key, path in REMOTE_RUNTIME_RAM_LOG_PATHS.items():
        try:
            logs[key] = read_remote_log_tail_conn(connection, path)
        except Exception as e:
            logs[key] = f"(unavailable: {e})"
    if skip_data_disk is not None:
        logs["remote_payload_log_dir"] = f"(skipped: {skip_data_disk})"
        for key in REMOTE_PAYLOAD_LOG_FILENAMES:
            logs[key] = f"(skipped: {skip_data_disk})"
        return logs
    payload_dir = smbd_log = None
    try:
        smb_conf = read_active_smb_conf_conn(connection, timeout_seconds=REMOTE_LOG_TAIL_TIMEOUT_SECONDS)
        payload_dir = parse_active_payload_dir(smb_conf)
        smbd_log = parse_global_option(smb_conf, "log file")
    except Exception as e:
        logs["remote_payload_log_dir"] = f"(unavailable: {e})"
    if payload_dir:
        logs["remote_payload_log_dir"] = payload_dir
        timed_out = None
        for key, filename in REMOTE_PAYLOAD_LOG_FILENAMES.items():
            if timed_out is not None:
                logs[key] = f"(skipped: reading {timed_out} timed out)"
                continue
            path = f"{payload_dir.rstrip('/')}/logs/{filename}"
            if key == "remote_smbd_log_tail" and smbd_log not in (None, path):
                # Only a debug log is on the payload; its absence is no fault.
                logs[key] = f"(not in use: smbd logs to {smbd_log})"
                continue
            try:
                logs[key] = read_remote_log_tail_conn(connection, path)
            except Exception as e:
                logs[key] = f"(unavailable: {e})"
                if isinstance(e, SshCommandTimeout):
                    timed_out = filename
    else:
        logs.setdefault("remote_payload_log_dir", f"(unavailable from active {RUNTIME_SMB_CONF})")
    return logs


def read_remote_service_socket_diagnostics_conn(connection: SshConnection) -> str:
    script = rf'''
{SMBD_STATUS_HELPERS}
if [ ! -x /usr/bin/fstat ]; then
    echo "fstat missing"
    exit 0
fi
ps_out="$(capture_ps_out)"
for proc_name in smbd wcifsnd rsync; do
    echo "$proc_name:"
    socket_lines=$(capture_fstat_for_ucomm "$ps_out" "$proc_name" | /usr/bin/sed -n '/internet/p' | /usr/bin/sed -n '1,40p')
    if [ -n "$socket_lines" ]; then
        printf '%s\n' "$socket_lines"
    else
        echo "(no internet sockets reported)"
    fi
done
'''
    proc = run_ssh(
        connection,
        f"/bin/sh -c {shlex.quote(script)}",
        check=False,
        timeout=REMOTE_STATE_PROBE_TIMEOUT_SECONDS,
    )
    return proc.stdout.strip()


def read_process_snapshot_conn(connection: SshConnection) -> str:
    """Run PROCESS_SNAPSHOT_COMMAND; raises SshCommandTimeout when ps does not
    answer. A refusal stays in the listing, as in acpd.read_processes."""
    proc = run_ssh(
        connection,
        PROCESS_SNAPSHOT_COMMAND,
        check=False,
        raise_no_answer=False,
        timeout=PROCESS_SNAPSHOT_TIMEOUT_SECONDS,
    )
    return proc.stdout or ""


# The kernel limits the manager sets before every smbd start
# (build/native/samba/runtime.h).
KERN_LIMITS_COMMAND = "/sbin/sysctl kern.sbmax kern.maxfiles kern.maxproc"


def read_kern_limits_conn(connection: SshConnection) -> str:
    """KERN_LIMITS_COMMAND's output, errors included."""
    proc = run_ssh(connection, f"{KERN_LIMITS_COMMAND} 2>&1", check=False, timeout=PROCESS_SNAPSHOT_TIMEOUT_SECONDS)
    return proc.stdout or ""


# The kernel's disks, what it said about them, and diskd's threads: on a disk
# that is missing or stopped mounting, these tell a drive timeout or reset from
# an idle unmount, and one long-lived diskd thread from a new one per claim.
# None reads the data disk, and each is its own command so that one timing out
# keeps the others. dmesg's buffer is 16 KB on NetBSD 6 and 4 KB on NetBSD 4, and Wi-Fi
# lines fill NetBSD 6's, so only disk lines are kept. The wd0/sd0 patterns also
# keep the wedge lines (`dk2 at wd0: APdata`, `dk0 at sd0 (primary) deleted`),
# which show the partition table the kernel found; device sed has no \|.
# `ps -s` lists threads, with no argv column on NetBSD 6 so it never waits on a
# process's map lock. NetBSD 4's adds its default columns, the command line
# among them, and its diskd has one thread, so it is not run there.
#
# Every disk the kernel attached: an internal disk (wd0 on NetBSD 6, sd0 on
# NetBSD 4) here but not in MaSt is one diskd could not open; one in neither is
# a disk the kernel, which looks for it only while it starts, did not find. A
# USB disk is an sd too, so on NetBSD 4 this says something only beside MaSt.
KERNEL_DISKS_COMMAND = "/sbin/sysctl -n hw.disknames"
DISK_EVIDENCE_COMMANDS = {
    "remote_kernel_disknames": KERNEL_DISKS_COMMAND,
    "remote_kernel_disk_messages": "/sbin/dmesg | sed -n"
    + "".join(
        f" -e '/{pattern}/p'"
        # The kernel banner marks each boot: NetBSD 6 keeps an earlier boot's
        # lines across a soft restart (device.disk_errors).
        for pattern in ("^NetBSD [0-9]", "wd[0-9]", "sd[0-9]", "atabus", "ahcisata", "umass", "HFS", "rror", "imeout", "reset")
    ),
    "remote_diskd_threads": "case $(uname -r) in 4.*) echo '(not listed on NetBSD 4)' ;; "
    "*) /bin/ps -axs -o pid,lid,stat,wchan,sl,ucomm | sed -n -e 1p -e '/diskd/p' -e '/fsck_hfs/p' -e '/newfs_hfs/p' ;; esac",
}


def read_remote_command_conn(connection: SshConnection, command: str) -> str:
    """A diagnostic command's output, errors included."""
    proc = run_ssh(connection, f"{{ {command}; }} 2>&1", check=False, timeout=PROCESS_SNAPSHOT_TIMEOUT_SECONDS)
    return proc.stdout or ""


# What the device says about its own flash, for an error it answered a write
# there with: how /mnt/Flash is mounted (read-only, or not at all), how full it
# is, and the kernel's last messages, whose wording for this flash is unknown.
FLASH_EVIDENCE_COMMANDS = {
    "remote_flash_mount": "/sbin/mount | sed -n '/ on \\/mnt\\/Flash /p'",
    "remote_flash_space": "/bin/df -k /mnt/Flash",
    "remote_kernel_messages": "/sbin/dmesg | /usr/bin/tail -n 40",
}


def read_disk_evidence_conn(connection: SshConnection, *, stop_at_failure: bool = False) -> dict[str, object]:
    """DISK_EVIDENCE_COMMANDS' output as debug fields (_read_evidence_conn)."""
    return _read_evidence_conn(connection, DISK_EVIDENCE_COMMANDS, stop_at_failure=stop_at_failure)


def read_flash_evidence_conn(connection: SshConnection) -> dict[str, object]:
    """FLASH_EVIDENCE_COMMANDS' output as debug fields, for a command about
    to report its own error (_read_evidence_conn)."""
    return _read_evidence_conn(connection, FLASH_EVIDENCE_COMMANDS, stop_at_failure=True)


def _read_evidence_conn(
    connection: SshConnection, commands: Mapping[str, str], *, stop_at_failure: bool,
) -> dict[str, object]:
    """The commands' output as debug fields; a read that fails is
    recorded as `<field>_error` and never raised. `stop_at_failure`: a command
    about to report its own error asks nothing more of a device that did not
    answer one read, so a dead link costs one timeout, not one per command."""
    evidence: dict[str, object] = {}
    for field, command in commands.items():
        try:
            evidence[field] = limit_remote_log_tail(read_remote_command_conn(connection, command).rstrip() or "(empty)")
        except Exception as e:
            evidence[f"{field}_error"] = f"{type(e).__name__}: {e}"
            if stop_at_failure:
                break
    return evidence


# Samba's TDBs in RAM: the lock, state and private directories.
FILE_LOCKS_RAM_TDBS = ("/mnt/Locks/*.tdb", f"{RUNTIME_RAM_ROOT}/var/*.tdb", f"{RUNTIME_RAM_ROOT}/private/*.tdb")
# Samba's TDBs on the data disks: xattr_tdb's file and, on NetBSD 4, the cache
# directory. Listed in a call of their own, after the RAM ones: a disk that
# stopped answering blocks the listing there.
FILE_LOCKS_DISK_TDBS = ("/Volumes/dk*/.samba4/private/*.tdb", "/Volumes/dk*/.samba4/cache/*.tdb")


def file_locks_command(patterns: tuple[str, ...], service: str = "/mnt/Flash/service") -> str:
    """List the locks on the files the patterns match. A pattern that matches
    nothing stays literal in sh, so only existing files are passed on."""
    return (f"set --; for f in {' '.join(patterns)}; do [ -f \"$f\" ] && set -- \"$@\" \"$f\"; done; "
            f"[ $# -eq 0 ] || {service} --print-file-locks \"$@\" 2>&1")


def read_file_locks_conn(connection: SshConnection, patterns: tuple[str, ...]) -> str:
    """Each fcntl() lock another process holds on the matching TDBs, with its PID."""
    proc = run_ssh(connection, file_locks_command(patterns), check=False, timeout=PROCESS_SNAPSHOT_TIMEOUT_SECONDS)
    return proc.stdout or ""


def lock_waiters_command(pids: Iterable[int], service: str = "/mnt/Flash/service",
                         fstat: str = "/usr/bin/fstat", *, descriptors: bool = True) -> str:
    """The registers each process entered its sleeping system call with, then,
    when descriptors is true, fstat's descriptor table for it. The registers
    come from kernel structures, never the process's memory or a disk. fstat
    reads kernel structures too, but whether it can wait on a disk that
    stopped answering is untested, so callers leave it out while a process is
    stuck in the kernel."""
    listed = " ".join(str(int(pid)) for pid in pids)
    command = f"{service} --print-syscall-registers {listed}"
    if descriptors:
        command += f"; for p in {listed}; do {fstat} -p \"$p\"; done"
    return command


def read_runtime_ram_diagnostics_conn(connection: SshConnection) -> str:
    script = rf'''
RUNTIME_RAM_ROOT={RUNTIME_RAM_ROOT}
RUNTIME_RAM_SBIN="$RUNTIME_RAM_ROOT/sbin"
RUNTIME_RAM_ETC="$RUNTIME_RAM_ROOT/etc"
RUNTIME_RAM_PRIVATE="$RUNTIME_RAM_ROOT/private"
RUNTIME_RAM_VAR="$RUNTIME_RAM_ROOT/var"

echo "df:"
/bin/df -k /mnt/Memory /mnt/Locks 2>&1 || true
echo "runtime paths:"
for runtime_path in \
    "$RUNTIME_RAM_ROOT" \
    "$RUNTIME_RAM_SBIN" \
    "$RUNTIME_RAM_ETC" \
    "$RUNTIME_RAM_PRIVATE" \
    "$RUNTIME_RAM_VAR" \
    "$RUNTIME_RAM_SBIN/smbd" \
    "$RUNTIME_RAM_SBIN/rsync" \
    "$RUNTIME_RAM_PRIVATE/smbpasswd" \
    "$RUNTIME_RAM_PRIVATE/username.map" \
    "$RUNTIME_RAM_ETC/smb.conf" \
    "$RUNTIME_RAM_ETC/rsyncd.conf" \
    "$RUNTIME_RAM_VAR/rsync.log"
do
    if [ -e "$runtime_path" ]; then
        /bin/ls -ldn "$runtime_path" 2>&1 || true
    else
        echo "missing $runtime_path"
    fi
done
'''
    proc = run_ssh(
        connection,
        f"/bin/sh -c {shlex.quote(script)}",
        check=False,
        timeout=REMOTE_STATE_PROBE_TIMEOUT_SECONDS,
    )
    parts = []
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if stdout:
        parts.append(stdout)
    if stderr:
        parts.append(f"stderr: {stderr}")
    if proc.returncode != 0:
        parts.append(f"(exit {proc.returncode})")
    return limit_remote_log_tail("\n".join(parts) if parts else "(empty)")


def probe_paths_absent_conn(
    connection: SshConnection,
    paths: Iterable[str],
) -> subprocess.CompletedProcess[str]:
    script_lines = [
        "missing=0",
    ]
    for target in paths:
        quoted = shlex.quote(target)
        script_lines.append(f"if [ -e {quoted} ]; then echo PRESENT:{target}; missing=1; else echo ABSENT:{target}; fi")
    script_lines.append("exit \"$missing\"")
    return run_ssh(connection, f"/bin/sh -c {shlex.quote('; '.join(script_lines))}", check=False)
