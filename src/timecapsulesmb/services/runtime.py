from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
import time

from timecapsulesmb.checks.connection import (
    ACP_UNREACHABLE_MESSAGE,
    Attempt,
    Diagnosis,
    Verdict,
    away_from_home,
    diagnose,
    interrupted,
)
from timecapsulesmb.services.credentials import saved_airport_mac
from timecapsulesmb.checks.home import HomeNetwork, home_of
from timecapsulesmb.checks.network import SSH_PORT, router_mac_toward, saved_router_mac
from timecapsulesmb.core.config import DEFAULTS, AppConfig, ConfigError, load_app_config, require_valid_app_config
from timecapsulesmb.core.error_codes import ErrorCode, coded_error_in, exception_chain, unplug_may_help
from timecapsulesmb.core.install import running_in_app
from timecapsulesmb.core.net import canonical_ssh_target, endpoint_host, parse_endpoint
from timecapsulesmb.core.paths import AppPaths, resolve_app_paths
from timecapsulesmb.device.compat import DeviceCompatibility
from timecapsulesmb.device.errors import DeviceError, DeviceRestartingError
from timecapsulesmb.device.probe import (
    ProbeResult,
    ProbedDeviceState,
    SshAccessStatus,
    apple_bonjour_host_label,
    password_check_fields,
    read_admin_password,
    probe_connection_state,
)
from timecapsulesmb.device import probe as device_probe
from timecapsulesmb.device.acp import AcpNoAnswer
from timecapsulesmb.device import acpd
from timecapsulesmb.device.disk_errors import (
    PROCESS_LIST_UNREADABLE_MESSAGE,
    disk_check_facts,
    disk_check_running_message,
)
from timecapsulesmb.device.held_up import HeldUp, held_up
from timecapsulesmb.device.processes import (
    Process, cannot_fork_line, disk_io_stalls, disk_jobs_running, is_disk_check, is_disk_format, listing_complete,
    wifi_client,
)
from timecapsulesmb.device.storage import StorageDeviceError, raise_if_acpd_silent
from timecapsulesmb.integrations.acp import ACP_PORT
from timecapsulesmb.services.acpd_release import settled_reading
from timecapsulesmb.services.callbacks import OperationCallbacks, OperationProgress
from timecapsulesmb.services.locate import locate_airport
from timecapsulesmb.transport.local import connect_answered, connect_unanswered, tcp_connect_error
from timecapsulesmb.transport.errors import SshAuthenticationError, TransportError, bare_timeout, ssh_connection_failed
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection

PasswordProvider = Callable[[str], str]

# The error code for each way an SSH probe can stop short of a login session.
# Configure uses the same codes. An unsupported model is never one of these:
# that needs a successful login, and its callers raise `unsupported_device`.
PROBE_STATUS_ERROR_CODES: dict[SshAccessStatus, ErrorCode] = {
    SshAccessStatus.AUTH_REJECTED: ErrorCode.AUTH_FAILED,
    SshAccessStatus.ALGORITHM_NEGOTIATION_FAILED: ErrorCode.SSH_COMPATIBILITY_FAILED,
    SshAccessStatus.CLIENT_FAILED: ErrorCode.SSH_CLIENT_FAILED,
    SshAccessStatus.TRANSPORT_FAILED: ErrorCode.SSH_TRANSPORT_FAILED,
    SshAccessStatus.LOCAL_NETWORK_FILTERED: ErrorCode.LOCAL_NETWORK_FILTERED,
    SshAccessStatus.DEVICE_PROBE_FAILED: ErrorCode.DEVICE_PROBE_FAILED,
    SshAccessStatus.CANNOT_START_PROGRAMS: ErrorCode.DEVICE_CANNOT_START_PROGRAMS,
}
# How long a probe of an already set up device keeps trying a closed SSH port.
# The probe tries port 22 once, for 2 s; in v3.1.2 telemetry several deploys
# stopped on that one timeout although SSH was on.
CLOSED_SSH_RECHECK_WINDOW_SECONDS = 6.0
CLOSED_SSH_RECHECK_INTERVAL_SECONDS = 1.0


class DeviceAccessError(DeviceError):
    """The device cannot take the work: the SSH probe did not reach a login
    session, or a preflight refused it before anything changed
    (require_acpd_ready). `code` says why."""

    code: ErrorCode


def connection_error(found: Diagnosis) -> DeviceAccessError:
    """The error for a diagnosis, with what its words leave out as the cause,
    for telemetry."""
    error = DeviceAccessError(found.message, code=found.code, detail=found.detail)
    error.unplug_may_help = found.unplug_may_help
    error.__cause__ = OSError(found.telemetry)
    return error


AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE = "The AirPort admin password did not work."
SSH_PASSWORD_NOT_APPLIED_MESSAGE = (
    "SSH on the device rejects the AirPort admin password that the device's AirPort service accepts: the device "
    "may not have applied its current settings."
)
SSH_PASSWORD_REJECTED_MESSAGE = "SSH on the device rejected the saved password."
# Key-only SSH: there is no password to ask the AirPort service about.
SSH_LOGIN_REJECTED_MESSAGE = "SSH on the device rejected this computer's login."
# An SSH target naming another user: the AirPort service ignores the user, so
# its answer says nothing of this login (ssh_password_error).
SSH_USER_NOT_ROOT_MESSAGE = (
    "SSH rejected the saved password for user {user}. TimeCapsuleSMB logs in to the device as root: "
    "change the address to root@{host}."
)


def airport_identity_fields(
    airport_mac: str | None,
    system_name: str | None,
    system_dns_name: str | None = None,
) -> dict[str, object]:
    """The device identity a command reports, for the app to save with its profile.

    The app saves the MAC only for a profile without one, and only when the
    names match the ones the profile was saved with (DeviceRegistryStore). The
    names are the ones Apple advertises before any conflict rename: the
    instance name from syNm and ACPd's host label from syDN or syNm, so the
    app needs no copy of Apple's rules. A device with no name sends none.
    `airport_host_label_source` says which one: a label from syDN stays when
    the device is renamed, so it still names the device then.
    """
    if not airport_mac:
        return {}
    fields: dict[str, object] = {"airport_mac": airport_mac}
    naming = device_probe.derive_runtime_naming_identity(system_name, None, system_dns_name=system_dns_name)
    if naming.mdns_instance_name:
        fields["airport_instance_name"] = naming.mdns_instance_name
    from_dns_name = bool(apple_bonjour_host_label(system_dns_name or ""))
    if from_dns_name or apple_bonjour_host_label(system_name or ""):
        fields["airport_host_label"] = naming.mdns_host_label
        fields["airport_host_label_source"] = "syDN" if from_dns_name else "syNm"
    return fields


def report_airport_identity(
    callbacks: OperationCallbacks, reading: device_probe.AirportAcpReading, host: str | None = None,
) -> None:
    """Report the device a read with the right password reached at `host`,
    and, in the macOS app, this computer's router toward it there
    (lan_router_mac): the app saves it, so a device that later answers
    nothing is told apart from this computer being on another network
    (checks.connection). The CLI saves its router only in
    configure, so it does not read one here. A device reached through a
    router, not on one of this computer's networks, has none."""
    if not reading.password_matches:
        return
    fields = airport_identity_fields(reading.airport_mac, reading.airport_name, reading.airport_dns_name)
    router_mac = router_mac_toward(endpoint_host(host)) if host and running_in_app() else None
    if router_mac is not None:
        fields["lan_router_mac"] = router_mac
    if fields:
        callbacks.update(**fields)


def acpd_problems_or_held_up(
    connection: SshConnection,
    callbacks: OperationCallbacks,
    *,
    network_reading: device_probe.AirportAcpReading | None = None,
    disk_check: bool = True,
) -> tuple[list[acpd.AcpdProblem], HeldUp | None]:
    """acpd.acpd_problems, with what holds the device up
    (device.held_up), which callers report instead of the problems: ACPd
    waits behind a process stuck on the disk, a device that cannot start a
    process cannot be asked about ACPd either, and work would fail or hang on
    both anyway. One in the first listing returns before
    ACPd is read; the list is read again when a problem is one a stuck disk
    causes (acpd.disk_stall_could_explain), as ACPd's slow reads can let a
    disk process pass the stall threshold. With `disk_check`, a disk checker
    that keeps running raises DiskCheckRunningError first
    (require_no_disk_check): the unplug that a stall or ACPd's problems ask
    for would interrupt it. Work that neither restarts the device nor uses
    the disk leaves it out. A restart under way raises
    DeviceRestartingError, with the marker's fields recorded."""

    def held_up_in(ps_output: str) -> HeldUp | None:
        held = held_up(ps_output, preflight=True)
        if held is not None:
            callbacks.debug(**held.fields)
        return held

    listing = require_no_disk_check(connection, callbacks) if disk_check else acpd.read_processes(connection)
    record_wifi_client(callbacks, listing)
    held = held_up_in(listing)
    if held is not None:
        return [], held
    try:
        problems = acpd.acpd_problems(connection, listing, network_reading=network_reading)
    except DeviceRestartingError as exc:
        callbacks.debug(**exc.details)
        raise
    if acpd.disk_stall_could_explain(problems):
        held = held_up_in(acpd.read_processes(connection))
        if held is not None:
            # Callers report only what holds the device up; what ACPd showed is still recorded.
            callbacks.debug(acpd_problems=[problem.code for problem in problems],
                            **{key: value for problem in problems for key, value in problem.details.items()})
    return problems, held


class DiskCheckRunningError(DeviceAccessError):
    """A disk job kept running (require_no_disk_check): `checks`, disk
    checkers, a format (disk_format_running, a code of its own) and, for a
    strict check, diskd's other steps; or, `unreadable`, a strict check got no
    process list. `prefix` and `suffix` frame the message for the
    command that stopped, as held_up.DeviceHeldUpError's do. It is a
    DeviceAccessError, which that one is not, because the app and CLI
    preflights catch DeviceAccessError for every refusal."""

    code = ErrorCode.FSCK_ALREADY_RUNNING

    def __init__(
        self,
        checks: Iterable[Process],
        *,
        unanswered: bool = False,
        unreadable: bool = False,
        prefix: str = "",
        suffix: str = "Nothing was changed.",
    ) -> None:
        self.checks = tuple(checks)
        self.unanswered = unanswered
        self.unreadable = unreadable
        if unreadable:
            running, detail = PROCESS_LIST_UNREADABLE_MESSAGE, None
        else:
            running, detail = disk_check_running_message(self.checks, unanswered=unanswered), disk_check_facts(self.checks)
        message = " ".join(part for part in (prefix, running, suffix) if part)
        code = ErrorCode.DISK_FORMAT_RUNNING if any(is_disk_format(check.ucomm) for check in self.checks) else None
        super().__init__(message, code=code, detail=detail)


# Apple's diskd checks a volume with fsck_hfs for a few seconds before it
# mounts it, one volume after another. The same checker still listed this much
# later is a longer check, such as a Disk Repair, which the work would have to
# wait for. Another checker each time is diskd's next short one, so the list
# is read again, this many times at most; a read that cannot be used counts
# as one of them.
DISK_CHECK_RECHECK_SECONDS = 10.0
DISK_CHECK_RECHECKS = 3


def require_no_disk_check(connection: SshConnection, callbacks: OperationCallbacks, *, strict: bool = False) -> str:
    """The process listing (acpd.read_processes), once no disk checker
    or formatter (processes.disk_jobs_running) runs in it; raises
    DiskCheckRunningError for one that keeps running: its volume is unmounted
    until it ends, and a restart or an unplug would interrupt it. `strict`, for
    work that writes the disk itself (Wipe Internal Disk), counts diskd's other
    erase and mount steps too, and refuses a first listing that cannot be read: going on
    there could write a disk that another job is changing. A listing that says
    why it did not finish (processes.cannot_fork_line) is returned instead: the
    caller refuses with that (device.held_up).

    A checker stuck on the disk itself does not count: the caller reports it
    as the disk (processes.disk_io_stalls). Another process stuck on the disk
    beside a live checker does not hide the checker, as that report's unplug
    would cut it off. Once a checker is seen, only a complete listing
    (processes.listing_complete) can show it gone: SSH or ps that does not
    answer, as on a disk kept busy, uses up a look. A first listing that
    cannot be read shows nothing, and the work goes on as it would without
    this check; a refusal after a last look that could not be read says the
    checker was running when the device stopped answering. Every wait is a
    measurement (disk_check_wait), so it reaches telemetry whether the work
    then goes on or not. The app runs its preflight in the confirmation pass
    and again in the run pass, so one operation can record two waits."""

    def live_checks(ps_output: str) -> list[Process]:
        stuck = {stall.pid for stall in disk_io_stalls(ps_output)}
        return [check for check in disk_jobs_running(ps_output, diskd_jobs=strict) if check.pid not in stuck]

    listing = acpd.read_processes(connection)
    if strict and not listing_complete(listing) and not cannot_fork_line(listing):
        callbacks.measurement("disk_check_wait", result="unreadable", looks=["unreadable"], duration_sec=0.0, strict=True)
        raise DiskCheckRunningError((), unreadable=True)
    checks = live_checks(listing)
    if not checks:
        return listing
    started = time.monotonic()
    # Each look's checkers, or "unreadable" for a listing that did not finish.
    looks: list[list[str] | str] = [[check.describe() for check in checks]]
    lasting: list[Process] = []
    ended = False
    for _recheck in range(DISK_CHECK_RECHECKS):
        programs = ", ".join(sorted({check.ucomm for check in checks}))
        kind = "disk check" if all(is_disk_check(check.ucomm) for check in checks) else "disk job"
        callbacks.message(
            f"A {kind} ({programs}) is running on the device. "
            f"Checking again in {DISK_CHECK_RECHECK_SECONDS:.0f} seconds..."
        )
        acpd.pause(DISK_CHECK_RECHECK_SECONDS)
        later_listing = acpd.read_processes(connection)
        if not listing_complete(later_listing):
            looks.append("unreadable")
            continue
        listing = later_listing
        earlier = {check.pid for check in checks}
        later = live_checks(listing)
        looks.append([check.describe() for check in later])
        if not later:
            ended = True
            break
        checks = later
        lasting = [check for check in later if check.pid in earlier]
        if lasting:
            break
    callbacks.measurement(
        "disk_check_wait",
        result="ended" if ended else "refused",
        looks=looks,
        duration_sec=round(time.monotonic() - started, 3),
        strict=strict,
    )
    if ended:
        return listing
    refused = lasting or checks
    callbacks.debug(disk_checks_running=[check.describe() for check in refused])
    raise DiskCheckRunningError(refused, unanswered=not lasting and looks[-1] == "unreadable")


WIFI_LINK_SLOW_MESSAGE = (
    "The device reaches your network over Wi-Fi rather than an Ethernet cable, and it did not answer in time. "
    "A slow Wi-Fi link can cause this."
)


def record_wifi_client(callbacks: OperationCallbacks, listing: str) -> None:
    """Record, as an operation field (telemetry on every run, and
    wifi_link_error's answer later in the operation), whether a finished
    listing shows the device reaching its network over Wi-Fi
    (processes.wifi_client). The link does not change during an operation:
    changing it takes AirPort Utility and a restart."""
    callbacks.update(wifi_client=wifi_client(listing))


# Coded errors that are an SSH deadline running out, which a slow link hits
# as surely as a slow disk.
_SLOW_LINK_CODES = frozenset({
    ErrorCode.PAYLOAD_UPLOAD_TIMEOUT,
    ErrorCode.DISK_WRITE_TEST_UNRESPONSIVE,
    ErrorCode.XATTR_MIGRATION_TIMEOUT,
    ErrorCode.RUNTIME_NOT_ANSWERED,
})


def _slow_link_symptom(exc: BaseException) -> bool:
    """An SSH command that timed out (transport.errors.bare_timeout), or a
    coded error that is one (_SLOW_LINK_CODES), even behind a wrapper such as
    a command's exit message: what a crawling link does. Other coded errors
    keep their own diagnosis."""
    coded = coded_error_in(exc)
    if coded is not None and coded.code in _SLOW_LINK_CODES:
        return True
    # The device ends an acp that waits too long (AcpNoAnswer): the link brought
    # that answer back, and is no reason for it.
    return bare_timeout(exc) and any(
        isinstance(error, SshCommandTimeout) and not isinstance(error, AcpNoAnswer) for error in exception_chain(exc))


def left_network_error(
    exc: BaseException, connection: SshConnection | None, *, came_back: object = None,
) -> DeviceAccessError | None:
    """The error for work that ended because SSH failed, when this computer is
    not on the device's network by then: whatever the work was, that is why.
    None for an error that names another cause, and for a computer that is
    still there or is back. `came_back` is the operation's
    device_came_back_after_reboot field: what is left to say then is that the
    restart's result is not known, as the work before it is done."""
    if connection is None:
        return None
    coded = coded_error_in(exc)
    if coded is not None and coded.code not in {ErrorCode.REMOTE_ERROR, *_SLOW_LINK_CODES}:
        return None
    if not any(isinstance(error, TransportError) and ssh_connection_failed(error) for error in exception_chain(exc)) and not _slow_link_symptom(exc):
        return None
    away = away_from_home(connection.host, home_of(connection))
    if away is None:
        return None
    if came_back is not True:
        return connection_error(away)
    return DeviceAccessError(
        f"The device restarted, but its result could not be checked. {away.message}",
        code=ErrorCode.RESTART_NOT_CHECKED, detail=away.detail,
    )


@dataclass(frozen=True)
class Recovery:
    """The same cause and recovery decision for helper cards and CLI steps."""
    cause: BaseException
    code: ErrorCode | None = None
    message: str | None = None
    slow_timeout: bool = False
    unplug: bool = False


def recovery_decision(
    exc: BaseException, connection: SshConnection | None, work: OperationProgress, fields: Mapping[str, object],
) -> Recovery:
    left = left_network_error(exc, connection, came_back=work.boot_observed or fields.get("device_came_back_after_reboot"))
    if left is not None:
        return Recovery(exc, left.code, left.message)
    if wifi_link_error(exc, known=fields.get("wifi_client")):
        return Recovery(exc, ErrorCode.WIFI_LINK_SLOW, WIFI_LINK_SLOW_MESSAGE)
    if bare_timeout(exc):
        return Recovery(exc, slow_timeout=True)
    unplug = unplug_may_help(exc)
    coded = coded_error_in(exc)
    if unplug and connection is not None and coded and coded.code in (
        ErrorCode.DEVICE_UNREACHABLE, ErrorCode.SSH_NOT_ANSWERING, ErrorCode.REBOOT_NOT_FINISHED,
    ):
        unplug = away_from_home(connection.host, home_of(connection)) is None
    return Recovery(exc, unplug=unplug)


def wifi_link_error(exc: BaseException, *, known: object) -> bool:
    """Whether the error an operation ends with is the device's Wi-Fi link
    (code wifi_link_slow): an SSH or upload timeout on a device that reaches
    its network over Wi-Fi. `known` is the operation's wifi_client field
    (record_wifi_client); unrecorded counts as no, and the error keeps its
    own message, so a restart is still advised for a device that is just slow.
    It does not look at the device itself when nothing was recorded: that
    happens when the preflight's listing did not finish, on a link that was
    already not answering, or before any preflight, and a new login after a
    timeout could add more than a minute of silence before the error."""
    return known is True and _slow_link_symptom(exc)


# require_acpd_ready's look at port 22: a Wi-Fi link that crawls at a few
# KB/s takes seconds to complete a connect, so a short limit would call a
# device with SSH on silent.
SSH_PORT_LOOK_TIMEOUT_SECONDS = 10.0


def ssh_port_error(host: str) -> str | None:
    """require_acpd_ready's look at port 22: tcp_connect_error, None when it connected."""
    return tcp_connect_error(host, SSH_PORT, SSH_PORT_LOOK_TIMEOUT_SECONDS)


def require_ssh_port(
    connection: SshConnection, *, say: Callable[[str], None] | None = None,
) -> None:
    """Refuse, before anything changes, a device whose port 22 does not let
    this computer in, for work with no ACP step whose preflight would look
    (require_acpd_ready): the same verdicts (checks.connection). A port that
    only timed out while ACP's answers is let through, as require_acpd_ready
    lets it: it may be a slow link or a full sshd queue, not SSH turned off,
    and the work's own SSH waits it out."""
    ssh_error = ssh_port_error(endpoint_host(connection.host))
    if ssh_error is None:
        return
    found = diagnose(connection.host, home_of(connection), ssh=Attempt(ssh_error), say=say)
    if found.verdict is Verdict.WORKS_NOW or found.verdict is Verdict.SSH_SILENT and connect_unanswered(ssh_error):
        return
    raise connection_error(found)


def held_up_error(held: HeldUp) -> DeviceAccessError:
    """The refusal, before anything changed, of work that what holds the
    device up would fail or hang (device.held_up)."""
    return DeviceAccessError(f"{held.message} Nothing was changed.", code=held.code, detail=held.facts)


def require_not_held_up(listing: str, callbacks: OperationCallbacks) -> None:
    """Refuse, before anything changes, work on a device that this process
    listing shows held up (device.held_up): held_up_error."""
    held = held_up(listing, preflight=True)
    if held is not None:
        callbacks.debug(**held.fields)
        raise held_up_error(held)


def require_ready_without_restart(
    connection: SshConnection,
    callbacks: OperationCallbacks,
    *,
    disk_check: bool = True,
) -> None:
    """The preflight of work that does not restart the device, so has no ACP
    step whose preflight (require_acpd_ready) would look: port 22 lets this
    computer in (require_ssh_port), no disk checker runs (require_no_disk_check,
    left out with `disk_check` False for Disk Repair, which checks for its
    own), and nothing holds the device up (require_not_held_up), which that
    check leaves for its caller to report. require_acpd_ready covers the same
    three, and ACPd."""
    require_ssh_port(connection, say=callbacks.message)
    listing = require_no_disk_check(connection, callbacks) if disk_check else acpd.read_processes(connection)
    home_of(connection).confirm(connection.host)
    require_not_held_up(listing, callbacks)


def require_ready(
    connection: SshConnection,
    callbacks: OperationCallbacks,
    *,
    restarts: bool,
    disk_check: bool = True,
    reading: device_probe.AirportAcpReading | None = None,
) -> None:
    """The preflight of a command that opens the device to work on its disks,
    before it reads or changes anything, in each of its modes: one that only
    looks (a list, a dry run) would meet the same closed port or stuck disk
    later, with no words for it. An uninstall's dry run reads nothing from the
    device, so it does not come here.

    | Command                | Restarts the device | No restart         | Only looks             |
    |------------------------|---------------------|--------------------|------------------------|
    | Install / Update Samba | require_acpd_ready  | (always restarts)  | (reads no disk)        |
    | Uninstall              | require_acpd_ready  | disk_check=True    | (reads nothing)        |
    | Disk Repair            | require_acpd_ready  | disk_check=False   | volume list, dry run:  |
    |                        |                     |                    | the same               |
    | Wipe Internal Disk     | require_acpd_ready  | (always restarts)  | dry run:               |
    |                        |                     |                    | disk_check=True        |

    `disk_check` False leaves a running disk checker to the command: Disk
    Repair looks for one itself (services.maintenance.run_fsck). Work that
    restarts the device always looks, as the restart would cut a check off."""
    if restarts:
        require_acpd_ready(connection, callbacks, reading=reading)
    else:
        require_ready_without_restart(connection, callbacks, disk_check=disk_check)


def require_acpd_ready(
    connection: SshConnection,
    callbacks: OperationCallbacks,
    *,
    reading: device_probe.AirportAcpReading | None = None,
    restarts: bool = True,
) -> None:
    """Refuse, before anything changes, a device whose ACPd cannot take the work.

    Every reboot and every flash command goes through Apple's ACPd: the
    password must be the one ACP takes, ACPd must answer the device's own acp
    and the network, the last restart requested must have happened, and no
    stuck fork of ACPd may be waiting to hang the next reboot. What holds the
    device up (device.held_up, which has the codes) refuses the work too,
    before ACPd is read: ACPd waits behind a stuck disk process, so the stall
    is what to report, and the work would hang on it anyway; and a device that
    cannot start a process cannot run the work, nor its own acp. A disk checker that keeps running, such
    as a Disk Repair whose connection ended, refuses it before either
    (require_no_disk_check), unless `restarts` is False: a flash backup,
    plan or patch neither restarts the device nor uses its disk, so it
    cannot interrupt the check. A restart under way, such as another
    command's, refuses it as well (code device_restarting). The first
    listing also records whether the device reaches its network over Wi-Fi
    (record_wifi_client). `reading` is
    this command's earlier network read of the device at this address
    (confirm_device_address). An unanswered one says nothing while one of
    Apple's own programs holds ACPd's listener, or when it ended since: the
    device is read again once none does (_settled_reading), before anything
    else is read from it, as that can take minutes. Work with `restarts`
    False stops such a program as well: a flash backup reads ACPd's listener
    too, and the app takes one before it writes. A read still unanswered is
    that program's (acpd_release_held), or ACPd's or this computer's path's,
    which its listener read through SSH tells apart (acpd.acpd_problems).
    """
    home = home_of(connection)
    started = home.observe()
    read_here = reading is None
    if reading is None:
        reading = read_admin_password(connection)
    callbacks.debug(**password_check_fields(reading))
    if reading.password_matches is False:
        raise DeviceAccessError(AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE, code=ErrorCode.AUTH_FAILED)
    if reading.password_matches and not home.accepts(reading.airport_mac):
        raise _another_airport(connection.host)
    # Reported before the port look: a device reset to factory settings with
    # SSH off still tells the app which device answered. The router toward it
    # only for a read taken here: confirm_device_address already reported it
    # with the read it passed in.
    report_airport_identity(callbacks, reading, connection.host if read_here else None)
    ssh_error = ssh_port_error(endpoint_host(connection.host))
    if ssh_error is not None and (connect_answered(ssh_error) or reading.error):
        # The checks below read through SSH, and would blame ACPd or this
        # computer's ACP traffic. A refused port 22 is SSH off: ssh_disabled
        # while ACP answers (a device reset to factory settings that kept its
        # password), acpd_broken when it does not. A port that does not answer
        # counts only beside an ACP read that did not either: alone it may be a
        # slow link, which the SSH checks below wait out.
        found = diagnose(connection.host, home_of(connection), ssh=Attempt(ssh_error), say=callbacks.message)
        if found.verdict is not Verdict.WORKS_NOW:
            raise connection_error(found)
    if reading.unanswered:
        reading = _settled_reading(connection, callbacks, reading)
    try:
        problems, held = acpd_problems_or_held_up(
            connection, callbacks, network_reading=reading, disk_check=restarts,
        )
    except DeviceRestartingError as exc:
        raise DeviceAccessError(f"{exc.message} Nothing was changed.", code=exc.code) from None
    if held is not None:
        raise held_up_error(held)
    if problems:
        details = {key: value for problem in problems for key, value in problem.details.items()}
        callbacks.debug(acpd_problems=[problem.code for problem in problems], **details)
        # Apple's firmware, not ours (build/native/README.md, "Apple ACPd").
        raise DeviceAccessError(
            acpd.problem_message(problems[0], note=f"{problems[0].note}Nothing was changed."),
            code=problems[0].error_code,
        )
    if reading.unanswered:
        # ACPd answered its own acp and, through SSH, the network: the path
        # from here is what is blocked, unless it works by now.
        found = diagnose(
            connection.host, home_of(connection), ssh=Attempt(ssh_error), needs=ACP_PORT, acpd_healthy=True,
            say=callbacks.message,
        )
        if found.verdict is not Verdict.WORKS_NOW:
            raise connection_error(found)
        reading = _checked_reading(connection, callbacks, read_admin_password(connection), reading)
        if reading.unanswered:
            raise DeviceAccessError(
                ACP_UNREACHABLE_MESSAGE, code=ErrorCode.ACP_UNREACHABLE,
                detail=f"Device address {endpoint_host(connection.host)}.",
            )
    if not reading.password_matches or home.accept_read(connection.host, reading.airport_mac, started, peer=reading.peer):
        return
    found = interrupted(connection.host, home, started, refused=True)
    if found.verdict is Verdict.SLEPT:
        # The reads were from before the sleep, and nothing says that the
        # device is not here: it is asked again.
        started = home.observe()
        reading = read_admin_password(connection)
        if reading.password_matches and home.accept_read(connection.host, reading.airport_mac, started, peer=reading.peer):
            return
        found = interrupted(connection.host, home, started, refused=True)
    if found.verdict not in (Verdict.OFFLINE, Verdict.OTHER_NETWORK) and not home.accepts(reading.airport_mac):
        raise _another_airport(connection.host)
    raise connection_error(found)


def _settled_reading(
    connection: SshConnection, callbacks: OperationCallbacks, unanswered: device_probe.AirportAcpReading,
) -> device_probe.AirportAcpReading:
    """The device read again once no DHCPv6 release holds ACPd's listener
    (acpd_release.settled_reading), an answer checked as the first read's is.
    Raises TransportError."""
    return _checked_reading(connection, callbacks, settled_reading(connection, unanswered, callbacks), unanswered)


def _checked_reading(
    connection: SshConnection, callbacks: OperationCallbacks, latest: device_probe.AirportAcpReading,
    unanswered: device_probe.AirportAcpReading,
) -> device_probe.AirportAcpReading:
    """`latest`, a read of the device after the `unanswered` one, refused for
    a rejected password or another AirPort's answer."""
    if latest.unanswered:
        return latest
    callbacks.debug(**password_check_fields(latest))
    if latest.password_matches is False:
        raise DeviceAccessError(AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE, code=ErrorCode.AUTH_FAILED)
    if unanswered.saved_mac and latest.airport_mac not in (None, unanswered.saved_mac):
        raise _another_airport(connection.host)
    report_airport_identity(callbacks, latest, connection.host)
    return latest


def learn_airport_identity(host: str, password: str, callbacks: OperationCallbacks) -> None:
    """Report what answers at a saved address that has no MAC yet.

    The app's background SSH check runs this for each saved device it sees at
    its address, so an old profile learns the MAC before DHCP moves the device.
    One try: a device that does not answer is looked at again next time.
    """
    report_airport_identity(callbacks, device_probe.read_airport_acp(host, password, attempts=1), host)


def confirm_device_address(
    host: str,
    password: str,
    airport_mac: str,
    callbacks: OperationCallbacks,
    *,
    attempts: int = 2,
) -> tuple[str, device_probe.AirportAcpReading]:
    """The SSH target of the AirPort with this MAC, and the read that showed it.

    A saved address goes stale when DHCP gives the device another one, and
    another AirPort may then answer at it. Either way the device is looked
    for by its MAC (services.locate). Where it is not found, `host` stays and
    the command's own checks report what answers there. `attempts` is how
    many times the address is read before that.
    """
    reading = device_probe.read_airport_acp(host, password, attempts=attempts)
    if reading.password_matches and reading.airport_mac in (None, airport_mac):
        report_airport_identity(callbacks, reading, host)
        return host, reading
    if reading.password_matches is None:
        trigger = "unreachable"
    elif reading.password_matches is False:
        trigger = "password_rejected"
    else:
        trigger = "identity_mismatch"
    located = locate_airport(airport_mac, password, current_host=host, trigger=trigger, callbacks=callbacks)
    if located.host is not None:
        callbacks.message(f"The device now answers at {endpoint_host(located.host)}; the saved address is out of date.")
        callbacks.update(current_host=located.host)
        # locate accepted it only after its read took the password and gave this MAC.
        return located.host, device_probe.AirportAcpReading(password_matches=True, airport_mac=airport_mac)
    if located.outcome == "password_rejected":
        callbacks.message(located.rejected_note)
    if trigger == "identity_mismatch":
        raise _another_airport(host)
    return host, replace(reading, saved_mac=airport_mac)


def _confirmed(connection: SshConnection, state: ProbedDeviceState) -> ProbedDeviceState:
    """`state`, and the network this computer is on noted as the device's when
    SSH logged in."""
    if state.probe_result.ssh_authenticated:
        home_of(connection).confirm(connection.host)
    return state


def _another_airport(host: str) -> DeviceAccessError:
    return DeviceAccessError(
        "A different AirPort answers at the saved address, and this device was not found on the network.",
        code=ErrorCode.DEVICE_IDENTITY_MISMATCH,
        detail=f"Saved address {endpoint_host(host)}.",
    )


def follow_saved_device(
    config: AppConfig,
    airport_mac: str | None,
    callbacks: OperationCallbacks,
) -> tuple[AppConfig, tuple[str, device_probe.AirportAcpReading] | None]:
    """The config with TC_HOST where the saved device answers now, and that read.

    A device that answered as itself also says which router leads to it, which
    may have been replaced since one was saved (checks.home). Only this
    command's copy changes: the app saves a new address after the user
    confirms it, the CLI with `tcapsule configure`. Without a saved MAC or a
    password nothing is read, and the read is None.
    """
    host = config.get("TC_HOST")
    password = config.get("TC_PASSWORD")
    if not airport_mac or not host or not password:
        return config, None
    current, reading = confirm_device_address(host, password, airport_mac, callbacks)
    device_reading = (current, reading)
    router_mac = router_mac_toward(endpoint_host(current)) if reading.password_matches else None
    found = {"TC_HOST": current, **({"TC_LAN_ROUTER_MAC": router_mac} if router_mac is not None else {})}
    if all(config.get(key) == value for key, value in found.items()):
        return config, device_reading
    moved = AppConfig.from_values(
        {**config.values, **found},
        path=config.path,
        exists=config.exists,
        file_values=config.file_values,
    )
    return moved, device_reading


def ssh_user_not_root_error(connection: SshConnection, ssh_error: str | None) -> DeviceAccessError | None:
    """The error for SSH rejecting a target that names a user other than
    root, else None. The AirPort service ignores the SSH user, so what it says
    of the password says nothing of such a login. A target without a user is
    root: commands build their targets with canonical_ssh_target."""
    endpoint = parse_endpoint(connection.host)
    if endpoint.user in ("", "root"):
        return None
    return DeviceAccessError(
        SSH_USER_NOT_ROOT_MESSAGE.format(user=endpoint.user, host=endpoint.host),
        code=ErrorCode.AUTH_FAILED,
        detail=ssh_error,
    )


def ssh_password_error(
    connection: SshConnection, ssh_error: str | None, *, reading: device_probe.AirportAcpReading | None = None,
) -> DeviceAccessError:
    """The error for SSH rejecting the saved password, by what the device's
    AirPort service says of the same password: accepted means the device may
    not have applied its current settings (a restart applies them), rejected
    means the password is wrong, and no answer says only that SSH rejected it.
    `reading` is this command's earlier read of the password at this address,
    which saves asking again; key-only SSH has no password to ask about. A
    target naming a user other than root is not asked about either
    (ssh_user_not_root_error)."""
    if not connection.password:
        return DeviceAccessError(SSH_LOGIN_REJECTED_MESSAGE, code=ErrorCode.AUTH_FAILED, detail=ssh_error)
    if (not_root := ssh_user_not_root_error(connection, ssh_error)) is not None:
        return not_root
    if reading is None:
        reading = read_admin_password(connection)
    if reading.password_matches is None:
        away = away_from_home(connection.host, home_of(connection), answered=True)
        if away is not None:
            # Another host rejected it: this computer is not on the device's network.
            return connection_error(away)
    if reading.password_matches is True:
        return DeviceAccessError(SSH_PASSWORD_NOT_APPLIED_MESSAGE, code=ErrorCode.SSH_PASSWORD_NOT_APPLIED, detail=ssh_error)
    message = AIRPORT_ADMIN_PASSWORD_REJECTED_MESSAGE if reading.password_matches is False else SSH_PASSWORD_REJECTED_MESSAGE
    return DeviceAccessError(message, code=ErrorCode.AUTH_FAILED, detail=ssh_error)


def ssh_login_rejection(
    exc: BaseException, connection: SshConnection | None, reading: device_probe.AirportAcpReading | None,
) -> DeviceAccessError | None:
    """ssh_password_error for an SSH login rejected outside a probe (any
    command's first SSH call), so every command says the same of it; None
    for any other error, or before the command knew its connection."""
    if not isinstance(exc, SshAuthenticationError) or connection is None:
        return None
    error = ssh_password_error(connection, str(exc), reading=reading)
    error.__cause__ = exc
    return error


def acpd_silence(probe_result: ProbeResult, connection: SshConnection) -> StorageDeviceError | None:
    """Why Apple's AirPort service left the probe's model read waiting
    (storage.raise_if_acpd_silent): None when it answers by now, or when the
    probe ended otherwise."""
    if isinstance(probe_result.failure, AcpNoAnswer):
        try:
            raise_if_acpd_silent(connection, after=probe_result.failure)
        except StorageDeviceError as exc:
            return exc
    return None


def probe_failure_error(
    probe_result: ProbeResult, connection: SshConnection, *,
    reading: device_probe.AirportAcpReading | None = None,
) -> DeviceError:
    """The error for a probe that did not finish. A closed SSH port says why:
    probe_managed_connection_state found out, or it is diagnosed here
    (checks.connection). So does an AirPort service that left the probe's
    model read waiting (acpd_silence)."""
    if probe_result.ssh_status == SshAccessStatus.CLOSED:
        if isinstance(probe_result.closed_port_error, DeviceAccessError):
            return probe_result.closed_port_error
        ssh = Attempt(probe_result.ssh_port_error) if probe_result.ssh_port_error else None
        return connection_error(diagnose(connection.host, home_of(connection), ssh=ssh))
    if probe_result.ssh_status == SshAccessStatus.AUTH_REJECTED:
        return ssh_password_error(connection, probe_result.error, reading=reading)
    silence = acpd_silence(probe_result, connection)
    if silence is not None:
        return silence
    if isinstance(probe_result.failure, SshCommandTimeout):
        # The device did not answer in time; nothing closed the connection.
        # The timeout stays the cause, so the error gets its guidance.
        timed_out = DeviceAccessError(probe_result.error or str(probe_result.failure), code=ErrorCode.REMOTE_ERROR)
        timed_out.__cause__ = probe_result.failure
        return timed_out
    return DeviceAccessError(
        probe_result.error or "Failed to probe device compatibility.",
        code=PROBE_STATUS_ERROR_CODES.get(probe_result.ssh_status, ErrorCode.REMOTE_ERROR),
    )


def probe_managed_connection_state(
    connection: SshConnection,
    *,
    say: Callable[[str], None] | None = None,
    probe: Callable[[SshConnection], ProbedDeviceState] | None = None,
    tcp_connect_error_func: Callable[[str, int], str | None] | None = None,
    sleep_func: Callable[[float], None] = time.sleep,
    monotonic_func: Callable[[], float] = time.monotonic,
) -> ProbedDeviceState:
    """Probe a device that should already have SSH on.

    A closed port gets a few more seconds before the probe's answer stands,
    and the device is probed again as soon as port 22 opens. A port still
    closed then is diagnosed (checks.connection, `say` as there), and a
    device whose SSH works after all is probed by ssh alone: this program's
    own connects may be refused where ssh's are not. Configure does not use
    this: there SSH is usually off and ACP turns it on.
    """
    probe = probe or probe_connection_state
    recheck = tcp_connect_error_func or tcp_connect_error
    state = probe(connection)
    if state.probe_result.ssh_status != SshAccessStatus.CLOSED:
        return _confirmed(connection, state)
    host = endpoint_host(connection.host)
    closed = Attempt(state.probe_result.ssh_port_error or "connection failed")
    deadline = monotonic_func() + CLOSED_SSH_RECHECK_WINDOW_SECONDS
    # Trying again opens neither a port this computer refuses to connect to
    # nor a name without an address.
    while not (closed.turned_down or closed.filtered or closed.unresolved) and (remaining := deadline - monotonic_func()) > 0:
        sleep_func(min(CLOSED_SSH_RECHECK_INTERVAL_SECONDS, remaining))
        # A later failure can change the diagnosis even if the port never opens.
        closed = Attempt(recheck(host, SSH_PORT))
        if closed.opened:
            state = probe(connection)
            if state.probe_result.ssh_status != SshAccessStatus.CLOSED:
                return _confirmed(connection, state)
            # On a link that loses packets the probe's own connect may fail again.
            closed = Attempt(state.probe_result.ssh_port_error or "connection failed")
            break
    found = diagnose(connection.host, home_of(connection), ssh=closed, say=say)
    if found.verdict is Verdict.WORKS_NOW:
        return _confirmed(connection, probe_connection_state(connection, ssh_works=True))
    result = replace(state.probe_result, ssh_port_error=closed.error, closed_port_error=connection_error(found))
    return replace(state, probe_result=result)


@dataclass(frozen=True)
class ManagedTargetState:
    connection: SshConnection
    probe_state: ProbedDeviceState | None


def load_env_config(
    *,
    env_path: Path | None = None,
    defaults: dict[str, str] | None = None,
    resolve_paths: Callable[..., AppPaths] | None = None,
) -> AppConfig:
    if resolve_paths is None:
        resolve_paths = resolve_app_paths
    resolved_path = resolve_paths(config_path=env_path).config_path
    return load_app_config(resolved_path, defaults=defaults)


def load_optional_env_config(
    *,
    env_path: Path | None = None,
    defaults: dict[str, str] | None = None,
    resolve_paths: Callable[..., AppPaths] | None = None,
) -> AppConfig:
    try:
        if resolve_paths is None:
            resolve_paths = resolve_app_paths
        resolved_path = resolve_paths(config_path=env_path).config_path
    except Exception:
        return AppConfig.missing(path=env_path or Path.cwd() / ".env")
    if not resolved_path.exists():
        return AppConfig.missing(path=resolved_path)
    try:
        return load_app_config(resolved_path, defaults=defaults)
    except OSError:
        return AppConfig.missing(path=resolved_path)


def resolve_ssh_credentials(
    config: AppConfig,
    *,
    allow_empty_password: bool = False,
    password_provider: PasswordProvider | None = None,
) -> tuple[str, str]:
    raw_host = config.require("TC_HOST")
    try:
        host = canonical_ssh_target(raw_host)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    password = config.get("TC_PASSWORD")
    if not password and not allow_empty_password:
        if password_provider is None:
            raise ConfigError("TC_PASSWORD is required when --no-input is used.")
        password = password_provider("Device root password: ")
    return host, password


def resolve_env_connection(
    config: AppConfig,
    *,
    required_keys: tuple[str, ...] = (),
    allow_empty_password: bool = False,
    password_provider: PasswordProvider | None = None,
) -> SshConnection:
    for key in required_keys:
        config.require(key)
    host, password = resolve_ssh_credentials(
        config,
        allow_empty_password=allow_empty_password,
        password_provider=password_provider,
    )
    return SshConnection(
        host=host, password=password, ssh_opts=config.get("TC_SSH_OPTS", DEFAULTS["TC_SSH_OPTS"]),
        home=HomeNetwork(saved_router_mac(config), airport_mac=saved_airport_mac(config)),
    )


def resolve_validated_managed_target(
    config: AppConfig,
    *,
    command_name: str,
    profile: str,
    include_probe: bool = False,
    password_provider: PasswordProvider | None = None,
    say: Callable[[str], None] | None = None,
) -> ManagedTargetState:
    require_valid_app_config(config, profile=profile, command_name=command_name)
    connection = resolve_env_connection(
        config,
        password_provider=password_provider,
    )
    if profile == "flash":
        return ManagedTargetState(connection=connection, probe_state=None)
    probe_state = probe_managed_connection_state(connection, say=say) if include_probe else None
    return ManagedTargetState(connection=connection, probe_state=probe_state)


def require_connection_compatibility(
    connection: SshConnection, *,
    reading: device_probe.AirportAcpReading | None = None, say: Callable[[str], None] | None = None,
) -> DeviceCompatibility:
    state = probe_managed_connection_state(connection, say=say)
    if state.compatibility is None:
        raise probe_failure_error(state.probe_result, connection, reading=reading)
    return state.compatibility
