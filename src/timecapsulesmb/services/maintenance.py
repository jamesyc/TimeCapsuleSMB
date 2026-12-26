from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
import re
import shlex
import time
from typing import Literal

from timecapsulesmb.core.config import MANAGED_PAYLOAD_DIR_NAME
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.deploy.commands import managed_stop_actions, render_remote_actions
from timecapsulesmb.deploy.planner import UninstallPlan, build_runtime_start_actions, build_uninstall_plan
from timecapsulesmb.deploy.verify import render_post_uninstall_verification, verify_post_uninstall
from timecapsulesmb.device.disk_errors import PROCESS_LIST_UNREADABLE_MESSAGE, DiskFailingError
from timecapsulesmb.device.disk_state import DiskState
from timecapsulesmb.device.errors import AcpdQuitError, DeviceError, DiskPayloadError, RsyncNotRunningError
from timecapsulesmb.device import acpd
from timecapsulesmb.device.held_up import DeviceHeldUpError
from timecapsulesmb.device.processes import DISK_CHECK_UCOMM, render_process_present, stop_failure
from timecapsulesmb.device.storage import UNINSTALL_DRY_RUN_VOLUME_ROOT_PLACEHOLDER, VolumeClaims, read_mounted_hfs_volumes_conn
from timecapsulesmb.services import storage as storage_service
from timecapsulesmb.services.activation import (
    MANUAL_START_AFTER_REBOOT_MESSAGE,
    RESTART_AFTER_REBOOT_MESSAGES,
    RUNTIME_RESTART_FAILURE_MESSAGE,
    start_netbsd4_runtime_after_reboot,
)
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.payload_disk import internal_disk_out_text
from timecapsulesmb.services.reboot import RebootFlowError, followed, reboot_device
from timecapsulesmb.services.runtime import require_not_held_up
from timecapsulesmb.transport.errors import CANNOT_START_PROGRAMS_MESSAGE, TransportError, ends_cannot_fork
from timecapsulesmb.transport.ssh import SshConnection, run_ssh


FSCK_REMOTE_COMMAND_TIMEOUT_SECONDS = 3 * 60 * 60
UNINSTALL_REBOOT_NO_DOWN_MESSAGE = (
    "Reboot was requested but the device did not restart. "
    "The uninstall removed managed TimeCapsuleSMB files before the reboot."
)
UNINSTALL_FILES_REMAIN_MESSAGE = "Managed TimeCapsuleSMB files are still present after reboot."
# The warning before the removal, and the app's result.
UNINSTALL_DISKS_UNREAD = Summary(
    "uninstall_disks_unread",
    "The device did not return its list of disks, so TimeCapsuleSMB files may remain on a disk that was not mounted. "
    "A later uninstall removes them.",
)
UNINSTALL_INTERNAL_DISK_MISSING = Summary(
    "uninstall_internal_disk_missing",
    "The device could not use its internal disk, so TimeCapsuleSMB files may remain on it. A later uninstall removes "
    "them once the disk is back.",
)


def uninstall_disks_not_mounted(names: tuple[str, ...]) -> Summary:
    text = ", ".join(names)
    return Summary(
        "uninstall_disks_not_mounted",
        f"TimeCapsuleSMB files may remain on “{text}”, which did not mount. A later uninstall removes them.",
        (text,),
    )


def unreached_disks(mounted: storage_service.MountedVolumes) -> tuple[Summary, ...]:
    """What the uninstall leaves unchecked. A disk without a volume (outcome
    format) holds no files of ours, and a failed Seagate gives none back; a
    disk that is failing besides may hold some all the same. An
    internal volume that did not mount is named with the others."""
    found = []
    internal = mounted.internal_out
    if (internal is not None and internal.remedy == "restart"
            and not any(volume.builtin for volume in mounted.unmounted)):
        found.append(UNINSTALL_INTERNAL_DISK_MISSING)
    if mounted.unmounted:
        found.append(uninstall_disks_not_mounted(
            tuple(volume.name or volume.volume_root for volume in mounted.unmounted)))
    return tuple(found)


FSCK_STATUS_PREFIX = "tcapsule-fsck: fsck_hfs exit status "
FSCK_DID_NOT_RUN_MESSAGE = (
    "fsck did not run: file sharing could not be stopped, or the connection "
    "ended before fsck_hfs finished. File sharing may be off until the device restarts."
)
# The device could not start one of the script's programs, before fsck_hfs.
FSCK_CANNOT_START_MESSAGE = f"{CANNOT_START_PROGRAMS_MESSAGE} File sharing may be off until the device restarts."
# The preamble's stop left a process waiting for the disk, or the manager
# (processes.StopFailure.stuck), as deploy and uninstall report it.
FSCK_STOP_TIMEOUT_MESSAGE = (
    "fsck did not run: a service on the device is stuck and did not stop. It may be waiting on the disk. "
    "File sharing may be off until the device restarts."
)
FSCK_NOT_UNMOUNTED_LINE = "tcapsule-fsck: volume not unmounted"
FSCK_NOT_UNMOUNTED_MESSAGE = (
    "fsck did not run: the volume could not be confirmed unmounted. "
    "File sharing stays off until the device restarts."
)
FSCK_ALREADY_RUNNING_LINE = "tcapsule-fsck: disk check already running"
FSCK_ALREADY_RUNNING_MESSAGE = (
    "fsck did not run: a disk check, such as an earlier disk repair, is still running on the device."
)
FSCK_PROCESS_LIST_UNREADABLE_LINE = "tcapsule-fsck: process list unreadable"
FSCK_PROCESS_LIST_UNREADABLE_MESSAGE = f"fsck did not run: {PROCESS_LIST_UNREADABLE_MESSAGE}"
FSCK_SESSION_DROPPED_MESSAGE = (
    "The connection to the device ended while fsck_hfs was running. The repair keeps running on the device."
)
FSCK_STARTED_LINE_PREFIX = "--- fsck_hfs "
FSCK_DURATION_WARNING = (
    "This can take an hour or more on a large disk. "
    "Keep the Time Capsule plugged in until it finishes."
)
# fsck_hfs prints a line for each damaged file; past this many, the log
# keeps only its "** " step lines and the script's own.
FSCK_DETAIL_LINE_LIMIT = 200
# A failed run's last fsck_hfs lines go into its debug fields (telemetry), as
# many as this, each cut to FSCK_OUTPUT_TAIL_LINE_CHARS: what it found last.
FSCK_OUTPUT_TAIL_LINES = 20
FSCK_OUTPUT_TAIL_LINE_CHARS = 200
# The remote shell reports a program that a signal ended as exit status
# 128 + the signal's number. NetBSD numbers these signals as below; the host's
# signal module cannot name them, as Linux numbers some differently (its SIGBUS
# is 7). Each is fsck_hfs crashing, not something ending it.
FSCK_CRASH_SIGNALS = {
    4: "SIGILL", 5: "SIGTRAP", 6: "SIGABRT", 7: "SIGEMT", 8: "SIGFPE", 10: "SIGBUS", 11: "SIGSEGV", 12: "SIGSYS",
}
# Apple's fsck_hfs crashes at the same place on the same damage, so another
# repair on the device stops the same way; Disk Utility on a Mac has its own
# checker. The app shows these as the fsck_crashed summaries: an internal disk
# comes out and connects through an adapter, a USB disk connects as it is.
_FSCK_CRASHED = (
    "fsck_hfs crashed with {signal} (exit status {status}) before it finished. Apple's disk checker usually "
    "crashes the same way again on this volume, so repairing it again on the device will not get further. "
)
FSCK_CRASHED_MESSAGE = _FSCK_CRASHED + (
    "To repair the volume, take the disk out, connect it to a Mac with a SATA-to-USB adapter and run First "
    "Aid in Disk Utility."
)
FSCK_CRASHED_USB_MESSAGE = _FSCK_CRASHED + "To repair the volume, connect the disk to a Mac and run First Aid in Disk Utility."
# fsck_hfs's "** " lines that start a step, as the progress phase they report.
# A repair runs every check again after "Rechecking volume.", and may repair
# and recheck more than once.
FSCK_PHASES = (
    (re.compile(r"Checking (Journaled )?HFS.* volume\.", re.IGNORECASE), "start"),
    (re.compile(r"Checking Extents Overflow file\.", re.IGNORECASE), "extents"),
    (re.compile(r"Checking Catalog file\.", re.IGNORECASE), "catalog"),
    (re.compile(r"Checking multi-linked (files|directories)\.", re.IGNORECASE), "multilinked"),
    (re.compile(r"Checking Catalog hierarchy\.", re.IGNORECASE), "hierarchy"),
    (re.compile(r"Checking Extended Attributes file\.", re.IGNORECASE), "attributes"),
    (re.compile(r"Checking volume bitmap\.", re.IGNORECASE), "bitmap"),
    (re.compile(r"Checking volume information\.", re.IGNORECASE), "volume_info"),
    (re.compile(r"Repairing volume\.", re.IGNORECASE), "repairing"),
    (re.compile(r"Rechecking volume\.", re.IGNORECASE), "rechecking"),
)

NO_HFS_VOLUMES_MESSAGE = "no HFS volumes found"
MULTIPLE_HFS_VOLUMES_MESSAGE = "multiple HFS volumes found; specify --volume to select one"


@dataclass(frozen=True)
class FsckTarget:
    device: str
    mountpoint: str
    name: str
    builtin: bool
    mounted: bool = True

    @property
    def place(self) -> str:
        return f"{self.device} on {self.mountpoint}" if self.mounted else f"{self.device}, not mounted"


def fsck_targets(found: storage_service.MountedVolumes) -> tuple[FsckTarget, ...]:
    """Every HFS volume the device lists: one that does not mount may be the
    one to repair, and is never passed over for one that does."""
    return tuple(
        FsckTarget(volume.device_path, volume.volume_root, volume.name, volume.builtin, mounted)
        for volumes, mounted in ((found.volumes, True), (found.unmounted, False)) for volume in volumes
    )


def normalize_volume_selector(selector: str) -> str:
    selector = selector.strip()
    if selector.startswith("/dev/"):
        return selector.removeprefix("/dev/")
    return selector


def lone_usb_target(targets: tuple[FsckTarget, ...], internal_out: DiskState | None) -> bool:
    """Whether the only volume to repair is on USB because the internal disk
    is out: the disk to repair is probably the other one, so the user picks."""
    return internal_out is not None and len(targets) == 1 and not targets[0].builtin


def select_fsck_target(
    targets: tuple[FsckTarget, ...], selector: str | None, internal_out: DiskState | None = None, *,
    client: Literal["app", "cli"] = "cli",
) -> FsckTarget:
    if not targets:
        why = "" if internal_out is None else f". {internal_disk_out_text(internal_out, client)}"
        raise RuntimeError(NO_HFS_VOLUMES_MESSAGE + why)
    if selector:
        selected_device = normalize_volume_selector(selector)
        for target in targets:
            if target.device == selector or target.device.removeprefix("/dev/") == selected_device:
                return target
        raise RuntimeError(f"HFS volume not found: {selector}")
    if internal_out is not None and lone_usb_target(targets, internal_out):
        raise RuntimeError(f"{internal_disk_out_text(internal_out, client)} {_only_usb(targets[0])}")
    if len(targets) == 1:
        return targets[0]
    raise RuntimeError(MULTIPLE_HFS_VOLUMES_MESSAGE)


def _only_usb(target: FsckTarget) -> str:
    device = target.device.removeprefix("/dev/")
    return f"To repair the USB volume “{target.name or device}” instead, choose it: tcapsule fsck --volume {device}"


def fsck_target_to_jsonable(target: FsckTarget) -> dict[str, object]:
    return {
        "device": target.device,
        "mountpoint": target.mountpoint,
        "name": target.name,
        "builtin": target.builtin,
        "mounted": target.mounted,
    }


def format_fsck_targets(targets: tuple[FsckTarget, ...]) -> str:
    lines = ["HFS volumes:"]
    if not targets:
        lines.append("  none")
        return "\n".join(lines)
    for index, target in enumerate(targets, start=1):
        kind = "internal" if target.builtin else "external"
        lines.append(f"  {index}. {target.place} ({target.name}, {kind})")
    return "\n".join(lines)


def fsck_plan_to_jsonable(target: FsckTarget, *, reboot: bool, wait: bool) -> dict[str, object]:
    return {
        "target": fsck_target_to_jsonable(target),
        "device": target.device,
        "mountpoint": target.mountpoint,
        "reboot_required": reboot,
        "wait_after_reboot": bool(reboot and wait),
    }


def format_fsck_plan(target: FsckTarget, *, reboot: bool, wait: bool) -> str:
    lines = [
        "Dry run: fsck plan",
        "",
        "Target:",
        f"  device: {target.device}",
        f"  mountpoint: {target.mountpoint if target.mounted else 'not mounted'}",
        f"  name: {target.name}",
        f"  type: {'internal' if target.builtin else 'external'}",
        "",
        "Actions:",
        "  stop managed file sharing processes",
        *([f"  unmount: {target.mountpoint}"] if target.mounted else []),
        f"  run: /sbin/fsck_hfs -fy {target.device}",
        "",
        "Reboot:",
        f"  {'yes' if reboot else 'no'}",
    ]
    if reboot:
        lines.append(f"  follow-up: {'wait for the ACP uptime (syUT) to restart, then SSH up' if wait else 'do not wait'}")
    return "\n".join(lines)


def render_disk_maintenance_preamble(disk_check_lines: tuple[str, str] | None = None) -> list[str]:
    """The start of a script that works on a disk with file sharing stopped
    (fsck, Wipe Internal Disk): ignore a hangup, with `disk_check_lines`
    (busy, unreadable) refuse while a disk checker runs or when ps fails, and
    stop every managed process and afpserver, aborting unless they stopped.

    A dropped session hangs up the script (fsck's runs on a terminal), and the
    disk job it started must not stop halfway. Nothing may write the disk while
    it is worked on: the manager could remount it and smbd write it, and AFP
    could write it too, so afpserver stops even without a reboot; file sharing
    then stays off until the next reboot either way."""
    lines = ["trap '' HUP"]
    if disk_check_lines is not None:
        busy_line, unreadable_line = disk_check_lines
        lines.append(
            f"( {render_process_present(DISK_CHECK_UCOMM, when_ps_fails=2)} ); case $? in "
            f"0) echo '{busy_line}'; exit 1 ;; 2) echo '{unreadable_line}'; exit 1 ;; esac"
        )
    lines += [
        f"( {command} ) || exit 1"
        for command in render_remote_actions(managed_stop_actions(stop_afpserver=True))
    ]
    return lines


def build_remote_fsck_script(device: str, mountpoint: str) -> str:
    # The host gives this script a terminal so that fsck_hfs writes each step
    # as it starts. A fsck_hfs from an earlier session can outlive the session
    # that started it; a second one on the same disk would repair it while the
    # first still writes, so touch nothing while any disk checker runs, nor
    # when the process list cannot be read. The preflight waited out diskd's
    # short checks just before (services.runtime.require_no_disk_check).
    lines = render_disk_maintenance_preamble((FSCK_ALREADY_RUNNING_LINE, FSCK_PROCESS_LIST_UNREADABLE_LINE))
    # umount can fail harmlessly when Apple already unmounted the disk to save
    # power, so its status is not the test: the mount table is. A volume still
    # mounted (anywhere) must never be repaired. Stopping here skips the reboot
    # too, like the stop failure above; file sharing stays off until then.
    # The status line in the output is what reports fsck's result.
    lines += [
        f"/sbin/umount -f {shlex.quote(mountpoint)} 2>&1",
        f"mounts=$(/sbin/mount) || {{ echo '{FSCK_NOT_UNMOUNTED_LINE}'; exit 1; }}",
        'case "\n$mounts" in',
        f'    *"\n"{shlex.quote(device + " on ")}*) echo \'{FSCK_NOT_UNMOUNTED_LINE}\'; exit 1 ;;',
        "esac",
        f"echo '{FSCK_STARTED_LINE_PREFIX}{device} ---'",
        f"/sbin/fsck_hfs -fy {shlex.quote(device)} 2>&1",
        "fsck_status=$?",
        f'echo "{FSCK_STATUS_PREFIX}$fsck_status"',
    ]
    # The reboot that restarts file sharing is requested from the host once
    # this script has reported, through the same ACP request as every flow.
    lines.append('exit "$fsck_status"')
    return "\n".join(lines)


def fsck_phase(line: str) -> str | None:
    """The progress phase a fsck_hfs output line starts, if it starts one."""
    if not line.startswith("** "):
        return None
    text = line[3:].strip()
    for pattern, phase in FSCK_PHASES:
        if pattern.fullmatch(text):
            return phase
    return None


@dataclass
class FsckOutputLog:
    """Logs the remote fsck script's output as it arrives and reports fsck_hfs's steps.

    Each step is a progress event with its phase and whether it rechecks a
    repaired volume, and is timed for telemetry. A damaged disk
    prints a line per file: the log keeps the first FSCK_DETAIL_LINE_LIMIT.
    """

    callbacks: OperationCallbacks
    now: Callable[[], float] = time.monotonic
    started: bool = False
    recheck: bool = False
    phase_seconds: dict[str, float] = field(default_factory=dict)
    detail_lines: int = 0
    hidden_lines: int = 0
    # fsck_hfs's last lines, its steps and findings, for a failed run's debug
    # fields (FSCK_OUTPUT_TAIL_LINES).
    tail: deque[str] = field(default_factory=lambda: deque(maxlen=FSCK_OUTPUT_TAIL_LINES))
    _phase_key: str | None = None
    _phase_start: float = 0.0

    def line(self, text: str) -> None:
        if text.startswith(FSCK_STARTED_LINE_PREFIX):
            self.started = True
        phase = fsck_phase(text)
        if phase is not None:
            self._start_phase(phase)
        if self.started and not text.startswith((FSCK_STATUS_PREFIX, FSCK_STARTED_LINE_PREFIX)):
            self.tail.append(text[:FSCK_OUTPUT_TAIL_LINE_CHARS])
        if not self.started or text.startswith(("** ", FSCK_STATUS_PREFIX, FSCK_STARTED_LINE_PREFIX)):
            self.callbacks.message(text)
            return
        self.detail_lines += 1
        if self.detail_lines <= FSCK_DETAIL_LINE_LIMIT:
            self.callbacks.message(text)
        else:
            self.hidden_lines += 1

    def finish(self, status: int | None) -> None:
        self._end_phase()
        if self.hidden_lines:
            self.callbacks.message(f"{self.hidden_lines} more fsck_hfs lines were not logged.")
        self.callbacks.measurement(
            "fsck_run",
            started=self.started,
            last_phase=self._phase_key,
            phase_seconds={key: round(seconds, 1) for key, seconds in self.phase_seconds.items()},
            # fsck_hfs started but its result never arrived: the connection
            # dropped or the device restarted while it ran.
            session_dropped=self.started and status is None,
            detail_lines=self.detail_lines,
        )

    def _start_phase(self, phase: str) -> None:
        self._end_phase()
        if phase == "rechecking":
            self.recheck = True
        self._phase_key = f"recheck_{phase}" if self.recheck and phase != "rechecking" else phase
        self._phase_start = self.now()
        self.callbacks.progress("run_fsck", phase=phase, recheck=self.recheck and phase != "rechecking")

    def _end_phase(self) -> None:
        if self._phase_key is not None:
            elapsed = self.now() - self._phase_start
            self.phase_seconds[self._phase_key] = self.phase_seconds.get(self._phase_key, 0.0) + elapsed


def fsck_exit_status(output: str) -> int | None:
    """Return fsck_hfs's exit status from the remote script output.

    None means fsck never ran: stopping file sharing failed (the script exits
    before unmounting or rebooting), or the session ended before fsck finished.
    """
    for line in reversed(output.splitlines()):
        line = line.strip()
        if line.startswith(FSCK_STATUS_PREFIX):
            value = line.removeprefix(FSCK_STATUS_PREFIX)
            return int(value) if value.isdigit() else None
    return None


def fsck_failure_code(status: int | None, output: str = "", *, started: bool = False) -> ErrorCode | None:
    """The error code of a run without a status line, when it has its own.

    `started` says fsck_hfs started: its result was lost, not never made.
    """
    if status is not None:
        return None
    if any(line.strip() in (FSCK_ALREADY_RUNNING_LINE, FSCK_PROCESS_LIST_UNREADABLE_LINE) for line in output.splitlines()):
        return ErrorCode.FSCK_ALREADY_RUNNING
    if started:
        return ErrorCode.FSCK_SESSION_DROPPED
    if any(line.strip() == FSCK_NOT_UNMOUNTED_LINE for line in output.splitlines()):
        return ErrorCode.FSCK_VOLUME_NOT_UNMOUNTED
    if ends_cannot_fork(output):
        return ErrorCode.DEVICE_CANNOT_START_PROGRAMS
    # A stop that left other processes still exiting says only that fsck did not run.
    failure = stop_failure(output)
    if failure is not None and failure.stuck:
        return ErrorCode.MANAGER_STOP_TIMEOUT
    return None


def fsck_failure_message(
    status: int | None, output: str = "", *, started: bool = False, builtin: bool = True,
) -> str | None:
    """Why the repair did not succeed; None when it did. `builtin` says the
    volume is on the internal disk, which a crash's way out takes out."""
    if status is None:
        code = fsck_failure_code(status, output, started=started)
        if code == ErrorCode.FSCK_ALREADY_RUNNING:
            if any(line.strip() == FSCK_PROCESS_LIST_UNREADABLE_LINE for line in output.splitlines()):
                return FSCK_PROCESS_LIST_UNREADABLE_MESSAGE
            return FSCK_ALREADY_RUNNING_MESSAGE
        if code == ErrorCode.FSCK_SESSION_DROPPED:
            return FSCK_SESSION_DROPPED_MESSAGE
        if code == ErrorCode.FSCK_VOLUME_NOT_UNMOUNTED:
            return FSCK_NOT_UNMOUNTED_MESSAGE
        if code == ErrorCode.DEVICE_CANNOT_START_PROGRAMS:
            return FSCK_CANNOT_START_MESSAGE
        if code == ErrorCode.MANAGER_STOP_TIMEOUT:
            return FSCK_STOP_TIMEOUT_MESSAGE
        return FSCK_DID_NOT_RUN_MESSAGE
    signal = fsck_crash_signal(status)
    if signal is not None:
        return (FSCK_CRASHED_MESSAGE if builtin else FSCK_CRASHED_USB_MESSAGE).format(signal=signal, status=status)
    if status != 0:
        return f"fsck_hfs exited with status {status}; the disk may still need repair."
    return None


def fsck_crash_signal(status: int | None) -> str | None:
    """The crash signal (FSCK_CRASH_SIGNALS) that ended fsck_hfs, from its
    exit status; None when it exited by itself or something else ended it."""
    if status is None or status <= 128:
        return None
    return FSCK_CRASH_SIGNALS.get(status - 128)


@dataclass(frozen=True)
class FsckOutcome:
    # None when fsck_hfs never ran; see fsck_exit_status.
    status: int | None
    failure: str | None
    reboot_requested: bool
    waited: bool
    # Set when file sharing was to be started after the reboot and did not start.
    runtime_restart_error: str | None = None
    # The error's own code when one explains it better than "did not restart":
    # the payload is gone, which a reinstall fixes.
    runtime_restart_code: str | None = None
    # fsck_failure_code's: why a run without a status line has no result.
    failure_code: str | None = None

    @property
    def error_code(self) -> str | None:
        """The code whose next steps the CLI prints and the app shows: why
        fsck_hfs never ran, else why file sharing did not start again. A plain
        fsck_hfs status has none."""
        if self.status is None:
            return self.failure_code or ErrorCode.REMOTE_ERROR
        if self.runtime_restart_error is not None:
            return self.runtime_restart_code or ErrorCode.RUNTIME_NOT_RESTARTED
        return None


@dataclass(frozen=True)
class SharingRestart:
    """After reboot_and_restart_sharing: the connection to the new boot, and
    why file sharing did not start again (`error`, with its `code` when one
    names the cause), if it did not."""

    connection: SshConnection
    error: str | None = None
    code: ErrorCode | None = None


def reboot_and_restart_sharing(
    connection: SshConnection,
    *,
    wait: bool,
    netbsd4_autostart: bool | None,
    callbacks: OperationCallbacks,
    after_reboot: Callable[[SshConnection], None] | None = None,
) -> SharingRestart:
    """Reboot through ACP after a disk job that stopped file sharing (fsck,
    Wipe Internal Disk), and start it again as deploy does.

    `netbsd4_autostart` is services.activation.installed_netbsd4_autostart,
    read before the job: None when nothing needs starting (NetBSD 6 starts the
    runtime at boot, or there is nothing to start). `after_reboot` runs once
    the new boot answers, before anything is started. Raises RebootFlowError
    when the reboot request fails or the device does not restart or come back;
    a failed start is returned, not raised."""
    if not wait and netbsd4_autostart is False:
        # Without the wait nothing starts file sharing after the reboot.
        callbacks.message(MANUAL_START_AFTER_REBOOT_MESSAGE)
    connection = followed(connection, reboot_device(
        connection.host,
        connection.password,
        wait=wait,
        callbacks=callbacks,
        start_timeout_seconds=120,
        ssh=connection,
    ))
    if not wait:
        return SharingRestart(connection)
    if after_reboot is not None:
        after_reboot(connection)
    if netbsd4_autostart is None:
        return SharingRestart(connection)
    error = None
    code = None
    runtime_restarted = False
    try:
        start_netbsd4_runtime_after_reboot(
            connection,
            build_runtime_start_actions(),
            rc_local_autostart=netbsd4_autostart,
            callbacks=callbacks,
            messages=RESTART_AFTER_REBOOT_MESSAGES,
        )
    except (AcpdQuitError, DiskPayloadError, DiskFailingError, DeviceHeldUpError, RsyncNotRunningError) as exc:
        error = str(exc)
        code = exc.code
        # File sharing did restart when only rsync is off.
        runtime_restarted = not exc.samba_off
    except DeviceError as exc:
        error = str(exc)
        # A service the start's stop left stuck (processes.StopFailure.stuck)
        # needs an unplug, which Activate alone would not give.
        code = exc.code if exc.code == ErrorCode.MANAGER_STOP_TIMEOUT else None
    except TransportError as exc:
        error = f"{RUNTIME_RESTART_FAILURE_MESSAGE} {exc}"
    else:
        runtime_restarted = True
        callbacks.message("File sharing is running again after the reboot.")
    callbacks.update(runtime_restarted=runtime_restarted)
    return SharingRestart(connection, error, code)


def run_fsck(
    connection: SshConnection,
    target: FsckTarget,
    *,
    reboot: bool,
    wait: bool,
    callbacks: OperationCallbacks,
    netbsd4_autostart: bool | None = None,
    now: Callable[[], float] = time.monotonic,
) -> FsckOutcome:
    """Run the remote fsck script, log its output as it runs, then reboot if asked.

    `netbsd4_autostart` is services.activation.installed_netbsd4_autostart,
    read before the repair: None when nothing needs starting after the reboot.
    Otherwise file sharing is started after a waited reboot as deploy starts
    it, so the repair leaves sharing on as Apple's own reboot does. Raises
    RebootFlowError when the reboot request fails or the device does not
    restart or come back.
    """
    if reboot:
        callbacks.stage("check_in_memory_volumes")
        storage_service.require_no_in_memory_volumes(connection, callbacks)
    callbacks.stage("run_fsck")
    # The script stops file sharing first, and a process stuck on the disk
    # does not stop: refuse before anything is stopped. This look comes after
    # any confirmation, and a repair without a restart has no other.
    require_not_held_up(acpd.read_processes(connection), callbacks)
    script = build_remote_fsck_script(target.device, target.mountpoint)
    log = FsckOutputLog(callbacks, now=now)
    status = None
    returncode = None
    output = ""
    try:
        # fsck_hfs buffers its output on a pipe until it exits; on a terminal
        # each step arrives as it starts.
        proc = run_ssh(
            connection, f"/bin/sh -c {shlex.quote(script)}", check=False,
            # The output says how far the repair got.
            raise_no_answer=False,
            timeout=FSCK_REMOTE_COMMAND_TIMEOUT_SECONDS, tty=True, on_line=log.line,
        )
        output = proc.stdout or ""
        returncode = proc.returncode
        status = fsck_exit_status(output)
    except TransportError as exc:
        # Once fsck_hfs has started, a lost session (or the command timeout)
        # does not stop it: report that, not a connection failure.
        if not log.started:
            raise
        callbacks.debug(fsck_transport_error=str(exc))
    finally:
        log.finish(status)
    callbacks.update(returncode=status if status is not None else returncode)
    stop = stop_failure(output) if status is None else None
    if stop is not None:
        callbacks.debug(**stop.debug_fields())
    if status and log.tail:
        callbacks.debug(fsck_output_tail=list(log.tail))
    # Without a status line fsck never ran (or its result was lost), so the
    # volume may still be mounted: do not reboot. A failed repair still
    # reboots: that is what restarts file sharing. If the session dropped
    # after fsck finished, sharing stays off until the user restarts, as with
    # --no-reboot.
    rebooting = reboot and status is not None
    failure = fsck_failure_message(status, output, started=log.started, builtin=target.builtin)
    runtime_restart_error = None
    runtime_restart_code = None
    if rebooting:
        # A failed repair still starts file sharing: the reboot does on every
        # device that starts it by itself.
        try:
            restart = reboot_and_restart_sharing(
                connection, wait=wait, netbsd4_autostart=netbsd4_autostart, callbacks=callbacks,
            )
        except RebootFlowError as exc:
            if failure is None:
                raise
            # A failed reboot must not hide a failed repair. The reboot error
            # stays first so its known message prefixes still match.
            raise RebootFlowError(f"{exc}\n{failure}", code=exc.code) from exc
        runtime_restart_error, runtime_restart_code = restart.error, restart.code
    if runtime_restart_error is not None:
        failure = (
            f"{failure}\n{runtime_restart_error}"
            if failure is not None
            else f"Disk repair completed. {runtime_restart_error}"
        )
    elif failure is not None and rebooting:
        # The repair's failure is what this run reports, not the reboot or
        # the start that followed it.
        callbacks.stage("run_fsck")
    return FsckOutcome(
        status=status,
        failure=failure,
        reboot_requested=rebooting,
        waited=rebooting and wait,
        runtime_restart_error=runtime_restart_error,
        runtime_restart_code=runtime_restart_code,
        failure_code=fsck_failure_code(status, output, started=log.started),
    )


def prepare_uninstall(
    connection: SshConnection,
    *,
    dry_run: bool,
    reboot: bool,
    wait: bool,
    mount_wait: int,
    callbacks: OperationCallbacks,
) -> UninstallPlan:
    """Mount the HFS volumes (placeholders for a dry run) and plan the removal.

    A disk that is missing or does not mount gets a warning, and the rest is
    uninstalled: an old copy that comes back never runs. A device that does not
    return its list of disks is still uninstalled, with a warning: the volumes
    mounted now stand in for the list."""
    unreached: tuple[Summary, ...] = ()
    if dry_run:
        volume_roots = [UNINSTALL_DRY_RUN_VOLUME_ROOT_PLACEHOLDER]
        disk_names = {}
    else:
        if reboot:
            callbacks.stage("check_in_memory_volumes")
            storage_service.require_no_in_memory_volumes(connection, callbacks)
        try:
            mounted = storage_service.mount_mast_volumes_with_diagnostics(
                connection,
                callbacks=callbacks,
                wait_seconds=mount_wait,
                claims=VolumeClaims(),
            )
            mounted_volumes = mounted.volumes
            unreached = unreached_disks(mounted)
            for warning in unreached:
                callbacks.message(warning)
        except DeviceError as exc:
            if exc.code != ErrorCode.DISKS_UNREADABLE:
                raise
            unreached = (UNINSTALL_DISKS_UNREAD,)
            callbacks.update(uninstall_disks_unread=True)
            callbacks.message(UNINSTALL_DISKS_UNREAD)
            # Nothing is claimed: that goes through ACPd too, and the removal
            # follows at once.
            mounted_volumes = acpd.ask_twice(lambda: read_mounted_hfs_volumes_conn(connection))
        volume_roots = [volume.volume_root for volume in mounted_volumes]
        disk_names = {volume.volume_root: volume.name or volume.volume_root for volume in mounted_volumes}
    payload_dirs = [f"{volume_root}/{MANAGED_PAYLOAD_DIR_NAME}" for volume_root in volume_roots]
    callbacks.update(volume_roots=volume_roots, payload_dirs=payload_dirs)
    callbacks.stage("build_uninstall_plan")
    plan = build_uninstall_plan(
        connection.host,
        volume_roots,
        payload_dirs,
        reboot_after_uninstall=reboot,
        wait_after_reboot=wait,
    )
    return replace(plan, unreached=unreached, disk_names=disk_names)


def reboot_after_uninstall(connection: SshConnection, plan: UninstallPlan, *, callbacks: OperationCallbacks) -> bool:
    """Reboot as the plan asks and, after a waited reboot, verify the removal.

    Returns whether the removal was verified. Raises RebootFlowError when the
    reboot fails, and DeviceError when managed files survive the reboot.
    """
    if not plan.reboot_required:
        return False
    connection = followed(connection, reboot_device(
        connection.host,
        connection.password,
        wait=plan.wait_after_reboot,
        callbacks=callbacks,
        no_down_message=UNINSTALL_REBOOT_NO_DOWN_MESSAGE,
        ssh=connection,
    ))
    if not plan.wait_after_reboot:
        return False
    callbacks.stage("verify_post_uninstall")
    verification = verify_post_uninstall(connection, plan)
    for line in render_post_uninstall_verification(verification):
        callbacks.message(line)
    if not verification:
        raise DeviceError(UNINSTALL_FILES_REMAIN_MESSAGE)
    return True
