"""Wipe Internal Disk: format the internal disk the way AirPort Utility's
Erase Disk does, after zeroing both ends of it so Apple's `gpt` can replace
any partition table. Only the internal disk: Apple's erase of a USB disk
beside it formats the internal disk instead (disks_with_apple_labels).

The flow (CLI `tcapsule wipe-internal-disk`, the app's Wipe Internal Disk):
1. prepare_wipe reads only: MaSt, the kernel's geometry (drvctl), the raw
   partition, the other disks' GPT labels, `gpt show` and where the Samba
   files are. Nothing in diskd is called and nothing is mounted or claimed.
2. The user confirms.
3. run_wipe re-checks the disk's identity and the other disks' labels, then
   probes diskd.eraseDisk with an invalid method (only now: the probe's
   harmlessness rests on the handler's check order, verified on two diskd
   builds), stops file sharing and AFP, zeroes 10 MiB at each end with the
   volumes still mounted and idle, reads the ends back, and asks diskd for a
   Quick erase by the disk's uuid. Apple's erase unmounts the disk's volumes
   itself (whatever their diskd.useVolume count), deletes the wedges, and
   partitions and formats.
4. It waits on diskd's erase jobs, reboots through ACP, checks the new volume
   persisted, and starts file sharing again as fsck does, unless the wiped
   disk held the Samba files (then Install comes next).

Known gaps, not fixed: two Macs could wipe the same disk at once (diskd's busy
flag is cleared by any second call, and the app serializes only its own
operations; a device-side lock would need a state file), and a multi-pass
erase started in AirPort Utility runs without a process this can see.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import functools
import re
import shlex
import time

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device import acpd
from timecapsulesmb.device.acp import AcpNoAnswer
from timecapsulesmb.device.command import NEVER_RAN
from timecapsulesmb.device.compat import airport_has_no_internal_disk
from timecapsulesmb.device.disk_errors import (
    DiskFailingEvidence,
    disk_check_running_message,
    read_disk_failing_evidence_conn,
)
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.held_up import held_up
from timecapsulesmb.device.probe import (
    KERNEL_DISKS_COMMAND,
    probe_remote_airport_identity_conn,
    read_disk_evidence_conn,
)
from timecapsulesmb.device.processes import is_disk_check, stop_failure
from timecapsulesmb.device.storage import (
    MaStDiskSnapshot,
    MaStPartitionSnapshot,
    StorageDeviceError,
    diskd_rpc_conn,
    disks_unreadable_error,
    mast_disk_inventory_debug_summary,
    payload_on_disk,
    raise_if_acpd_silent,
    raise_if_held_up,
    read_mast_conn,
    read_mast_list_conn,
    wipe_refusal,
)
from timecapsulesmb.device.wipe import (
    APPLE_PARTITION_NAMES,
    PS_DISK_JOBS_COMMAND,
    RAW_PARTITION_COMMAND,
    SEAGATE_FAILED_MESSAGE,
    WIPE_DONE_LINE,
    WIPE_LINE_PREFIX,
    DiskGeometry,
    GptVerdict,
    WipeOffsets,
    check_wipe_output,
    dd_failure,
    decimal_size,
    disk_jobs_in,
    drvctl_command,
    erase_disk_arguments,
    erase_volume_name,
    gpt_partition_names,
    gpt_tables_command,
    gpt_verdict_description,
    parse_drvctl_geometry,
    raw_disk_path,
    readback_command,
    read_gpt_verdict_conn,
    readback_is_blank,
    render_wipe_script,
    size_misreported_message,
    wipe_offsets,
)
from timecapsulesmb.services import storage as storage_service
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.maintenance import render_disk_maintenance_preamble, reboot_and_restart_sharing
from timecapsulesmb.services.reboot import RebootFlowError
from timecapsulesmb.services.runtime import DiskCheckRunningError, require_no_disk_check
from timecapsulesmb.transport.errors import CANNOT_START_PROGRAMS_MESSAGE, SshCannotForkError, SshConnectTimeout, TransportError
from timecapsulesmb.transport.ssh import SshCommandTimeout, SshConnection, run_ssh, run_ssh_capture_bytes, run_ssh_input


# 20 MiB at a failing disk's worst seen 32 KB/s is 640 s.
WIPE_REMOTE_TIMEOUT_SECONDS = 20 * 60
ERASE_POLL_SECONDS = 3
# No erase job for this long, and no new volume: the erase failed.
ERASE_IDLE_SECONDS = 60
# Nothing could be read from the device for this long: the wait gives up. A
# device that is back within it goes on being waited for.
ERASE_UNREACHED_SECONDS = 5 * 60
# A disk job still running at this point is left to finish; nothing reboots.
ERASE_CAP_SECONDS = 30 * 60
PERSIST_READS = 20
# After the restart, this many MaSt reads in a row without a usable answer (a
# timeout, a dropped connection, output that could not be read) end the
# wait: the volume is then unconfirmed, not gone.
PERSIST_UNANSWERED_READS = 3
PROBE_METHOD = 9
QUICK_ERASE_METHOD = 0
RPC_STATUS_BAD_ARGUMENT = -6705
RPC_STATUS_BUSY = -6721
RPC_STATUS_UNKNOWN_DISK = -6727

SOFT_DISCONNECTED_MESSAGE = "The device has lost contact with this disk, so it is probably failing."
OTHER_DISK_MESSAGE = (
    "Another connected disk has partitions named like an internal disk's (APconfig, APswap, APdata), or could not "
    "be read. While it is connected, the device's erase can format that disk instead of the internal one."
)
NO_INTERNAL_DISK_MESSAGE = "This device has no internal disk."
NOT_DETECTED_MESSAGE = "No internal disk was detected."
MISSING_AFTER_RESTART_MESSAGE = (
    "The disk was wiped and formatted, but the device did not detect its internal disk after it restarted."
)
# diskd's jobs name no disk: gpt and newfs_hfs format one, fsck_hfs and
# mount_hfs check or mount a volume, possibly on another disk.
DISK_JOB_RUNNING_MESSAGE = "The device is formatting a disk, or checking or mounting a volume."
BUSY_MESSAGE = (
    "The device is already erasing this disk, for example a secure erase started in AirPort Utility, which can take hours."
)
STILL_FORMATTING_MESSAGE = "The disk is still being formatted."
DISK_CHANGED_MESSAGE = "The device stopped reporting the internal disk the way it did when the wipe was confirmed."
GEOMETRY_UNREADABLE_MESSAGE = "The device did not report this disk's size."
RPC_MISSING_MESSAGE = "The device's disk service did not accept the erase request."
STOP_FAILED_MESSAGE = "File sharing could not be stopped, so the disk was not wiped."
NO_RESPONSE_MESSAGE = "The disk did not finish being wiped in time."
WRITE_FAILED_MESSAGE = "The disk failed a write while it was being wiped."
CONNECTION_LOST_MESSAGE = "The connection to the device was lost while the disk was being wiped."
READBACK_MESSAGE = "The disk did not keep the zeros written to it."
READ_FAILED_MESSAGE = "The disk failed a read right after it was wiped."
READBACK_NO_RESPONSE_MESSAGE = "Reading the disk back after the wipe did not finish in time."
DISKS_UNLISTED_MESSAGE = "The device did not list its disks in time, so the check for other disks could not run."
UNCONFIRMED_MESSAGE = (
    "The device restarted after the wipe but did not list its disks, so the new volume could not be confirmed."
)
UNKNOWN_DISK_MESSAGE = "The device did not find this disk when it tried to format it."
ERASE_FAILED_MESSAGE = "The device did not finish formatting the disk."
ERASE_NOT_STARTED_MESSAGE = "The device could not start formatting the disk."
ERASE_TABLE_CLEARED = "The disk's partition table was already cleared."
ERASE_SHARING_OFF = "File sharing stays off until the device restarts."
ERASE_STILL_FORMATTING = "The device is still formatting the disk."
NOT_PERSISTED_MESSAGE = "The new volume was gone after the device restarted."


class WipeDiskError(DeviceError):
    """A Wipe Internal Disk failure: `code` says what the user does next,
    `reason` the specific cause (telemetry's wipe_reason)."""

    def __init__(self, message: str, *, code: ErrorCode, reason: str, detail: str | None = None) -> None:
        super().__init__(message, code=code, detail=detail)
        self.reason = reason


def require_wipeable(disk: MaStDiskSnapshot) -> None:
    """Refuse a failed Seagate internal disk, an internal disk that reports
    the wrong size (an erase would format it as that size), or one that diskd
    has lost (its RPCs about it can hang). Other disks:
    disks_with_apple_labels."""
    refusal = wipe_refusal(disk)
    if refusal == "seagate_failed":
        raise WipeDiskError(SEAGATE_FAILED_MESSAGE, code=ErrorCode.DISK_SEAGATE_FAILED, reason=refusal)
    if refusal == "size_misreported":
        raise WipeDiskError(size_misreported_message(disk.size_mib), code=ErrorCode.DISK_SIZE_MISREPORTED,
                            reason=refusal)
    if refusal == "soft_disconnected":
        raise WipeDiskError(SOFT_DISCONNECTED_MESSAGE, code=ErrorCode.DISK_FAILING, reason=refusal)


def describe_disk(disk: MaStDiskSnapshot) -> str:
    """The internal disk: Apple's label, device, size, model."""
    size = decimal_size(disk.size_mib) if disk.size_mib is not None else "unknown size"
    model = f", {disk.model}" if disk.model else ""
    return f"{disk.label or disk.device} ({disk.device}, internal, {size}{model})"


def volume_summaries(disk: MaStDiskSnapshot) -> list[str]:
    """The disk's named volumes with their used space ("Data (9 GB used)")."""
    return [
        partition.name + (f" ({decimal_size(partition.used_mib)} used)" if partition.used_mib is not None else "")
        for partition in disk.partitions
        if partition.name
    ]


def read_disks_conn(connection: SshConnection) -> tuple[MaStDiskSnapshot, ...]:
    """MaSt's disks; raises disks_unreadable when it gave no list. Nothing is
    mounted or claimed (no diskd.useVolume)."""
    read = read_mast_list_conn(connection)
    if read.disks is None:
        raise disks_unreadable_error(
            read, functools.partial(WipeDiskError, reason="disks_unreadable"),
        )
    return read.disks


def no_internal_disk_error(
    connection: SshConnection, disks: tuple[MaStDiskSnapshot, ...], callbacks: OperationCallbacks,
) -> WipeDiskError:
    """Why there is nothing to wipe: `disks`, MaSt's, has no internal disk.
    An AirPort Extreme never has one. A Time Capsule's was not detected, and
    its kernel looks for it only while it starts, so that card says to unplug
    the device first; a model that could not be read gets the same card,
    whose words fit an Extreme too. A diskd stuck on the disk lists none
    either: the preflight refused it (services.runtime.require_ready)."""
    callbacks.debug(mast_disk_inventory=mast_disk_inventory_debug_summary(disks))
    try:
        identity = probe_remote_airport_identity_conn(connection)
    except TransportError:
        # Nothing more is asked of a device that did not answer this.
        pass
    else:
        callbacks.update(device_model=identity.model, device_syap=identity.syap)
        if airport_has_no_internal_disk(model=identity.model, syap=identity.syap):
            return WipeDiskError(NO_INTERNAL_DISK_MESSAGE, code=ErrorCode.WIPE_DISK_NO_INTERNAL_DISK,
                                 reason="no_internal_disk")
        callbacks.debug(**read_disk_evidence_conn(connection, stop_at_failure=True))
    return WipeDiskError(NOT_DETECTED_MESSAGE, code=ErrorCode.WIPE_DISK_NOT_DETECTED, reason="not_detected")


def read_raw_partition_conn(connection: SshConnection) -> int | None:
    text = (_read_text(connection, RAW_PARTITION_COMMAND, timeout=30) or "").strip()
    return int(text) if text.isdigit() else None


# Short reads of the kernel's disks; a Wi-Fi link that loses packets for
# seconds can hold one this long (probe.PROCESS_SNAPSHOT_TIMEOUT_SECONDS).
WIPE_READ_TIMEOUT_SECONDS = 30
# The kernel's own disks (probe.KERNEL_DISKS_COMMAND) count: the wedge names
# that clash live in the kernel, and a disk diskd has not listed (just plugged
# in, or diskd slow) has wedges all the same.
_KERNEL_DISK = re.compile(r"(?:sd|wd)\d+")
OTHER_DISK_APPLE_LABELS = "apple_labels"
# The verdict's key when the kernel's list was not read.
KERNEL_DISKS_KEY = "hw.disknames"
OTHER_DISK_UNREADABLE = "unreadable"


def kernel_disks_conn(connection: SshConnection) -> tuple[str, ...] | None:
    """The `sd` and `wd` disks in hw.disknames (no flash, RAM disk or wedge);
    None when the device did not answer."""
    text = _read_text(connection, KERNEL_DISKS_COMMAND, timeout=WIPE_READ_TIMEOUT_SECONDS)
    if text is None:
        return None
    return tuple(name for name in text.split() if _KERNEL_DISK.fullmatch(name))


@dataclass(frozen=True)
class OtherDisks:
    """disks_with_apple_labels' answer: every disk looked at besides the
    target (`checked`), and the ones that refuse the wipe with why
    (`verdicts`: device -> "apple_labels" or "unreadable"; KERNEL_DISKS_KEY
    when the kernel's list could not be read)."""

    checked: tuple[str, ...]
    verdicts: dict[str, str]


def disks_with_apple_labels(
    connection: SshConnection, disks: tuple[MaStDiskSnapshot, ...], target: MaStDiskSnapshot, raw_partition: int,
) -> OtherDisks:
    """The other disks (MaSt's and the kernel's) that carry a partition named
    APconfig, APswap or APdata in either GPT table ("apple_labels"), or whose
    tables could not be read ("unreadable"). Reads only. A kernel list
    without the target was not read, and refuses too: an empty list would
    otherwise pass with nothing checked.

    Apple's erase deletes the target's wedges, then asks the kernel for new
    ones under those names (DIOCAWEDGE), ignores a refusal and runs newfs_hfs
    on its own guesses, dk0 to dk2. The kernel refuses a name another disk's
    wedge has, and names a disk's wedges after its GPT labels when the disk
    attaches (when the name is free). So a disk with those labels can hold
    those names and dk0 to dk2 (it attached while the internal disk had no
    wedges), and the erase would format it.

    The labels stand in for the wedge names, which nothing on the device can
    list. Known limits: labels changed after the disk attached (by hand)
    differ from its live wedge names; and if the erase cannot delete one of
    the internal disk's own wedges (one in use), that wedge's name clashes
    and dk0 to dk2 are formatted, which is wrong only if another disk owns
    them."""
    kernel = kernel_disks_conn(connection)
    if kernel is None:
        # No list to check against: nothing says another disk is there, but
        # nothing rules one out either.
        raise WipeDiskError(DISKS_UNLISTED_MESSAGE, code=ErrorCode.WIPE_DISK_CHECK_UNANSWERED, reason="disks_unlisted")
    found: dict[str, str] = {}
    if target.device not in kernel:
        found[KERNEL_DISKS_KEY] = OTHER_DISK_UNREADABLE
    devices = [device for device in dict.fromkeys([*(disk.device for disk in disks), *kernel])
               if device != target.device]
    for device in devices:
        geometry = parse_drvctl_geometry(_read_text(connection, drvctl_command(device), timeout=WIPE_READ_TIMEOUT_SECONDS) or "")
        names = None
        if geometry is not None:
            # A disk too small for both tables reads short: unreadable.
            try:
                # Long enough for a sleeping USB disk to spin up.
                data = run_ssh_capture_bytes(
                    connection, f"/bin/sh -c {shlex.quote(gpt_tables_command(device, raw_partition, geometry))}",
                    timeout=45,
                )
            except SshCannotForkError:
                raise
            except TransportError:
                data = b""
            names = gpt_partition_names(data, geometry)
        if names is None:
            found[device] = OTHER_DISK_UNREADABLE
        elif APPLE_PARTITION_NAMES.intersection(names):
            found[device] = OTHER_DISK_APPLE_LABELS
    return OtherDisks(tuple(devices), found)


def require_no_apple_labels_elsewhere(
    connection: SshConnection,
    disks: tuple[MaStDiskSnapshot, ...],
    target: MaStDiskSnapshot,
    raw_partition: int,
    *,
    callbacks: OperationCallbacks,
    field: str,
) -> None:
    """Refuse when disks_with_apple_labels names any disk; its verdicts go to
    telemetry under `field` (one per check, so a later check keeps an
    earlier one's answer)."""
    others = disks_with_apple_labels(connection, disks, target, raw_partition)
    callbacks.update(**{field: others.verdicts, f"{field}_checked": len(others.checked)})
    if others.verdicts:
        raise WipeDiskError(OTHER_DISK_MESSAGE, code=ErrorCode.WIPE_DISK_OTHER_DISK, reason="other_disk",
                            detail=", ".join(f"{device}: {verdict}" for device, verdict in others.verdicts.items()))


def disk_jobs_conn(connection: SshConnection) -> tuple[str, ...] | None:
    """diskd's erase and mount jobs now running; None when the process list
    could not be read."""
    try:
        proc = run_ssh(connection, PS_DISK_JOBS_COMMAND, check=False, timeout=30)
    except TransportError:
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    return disk_jobs_in(proc.stdout)


def require_no_disk_jobs(connection: SshConnection, callbacks: OperationCallbacks) -> None:
    """The strict disk-job check (runtime.require_no_disk_check): a wipe would
    cut off a disk check, and diskd's erase, format and mount steps, which
    name no disk; a process list that cannot be read refuses too. diskd's
    short checks of one volume after another are waited out.

    That check leaves what holds the device up (device.held_up) for its
    caller to report, as the preflight does; after the CLI's prompts no
    preflight runs, so this reports it."""
    try:
        listing = require_no_disk_check(connection, callbacks, strict=True)
    except DiskCheckRunningError as exc:
        if exc.unreadable:
            raise WipeDiskError(str(exc), code=ErrorCode.WIPE_DISK_JOB_RUNNING, reason="process_list_unreadable") from None
        checkers = [check for check in exc.checks if is_disk_check(check.ucomm)]
        if checkers:
            message = disk_check_running_message(checkers, unanswered=exc.unanswered, interrupted_by="Wiping the disk")
            raise WipeDiskError(f"{message} Nothing was changed.", code=ErrorCode.FSCK_ALREADY_RUNNING,
                                reason="disk_check_running", detail=exc.detail) from None
        raise WipeDiskError(DISK_JOB_RUNNING_MESSAGE, code=ErrorCode.WIPE_DISK_JOB_RUNNING, reason="disk_job_running",
                            detail=exc.detail) from None
    held = held_up(listing, preflight=True)
    if held is not None:
        callbacks.debug(**held.fields)
        raise WipeDiskError(f"{held.message} Nothing was changed.", code=held.code, detail=held.facts,
                            reason="cannot_start_programs" if held.cannot_fork else "disk_stalled")


@dataclass(frozen=True)
class WipePlan:
    """What prepare_wipe read, and what run_wipe will do."""

    disk: MaStDiskSnapshot
    geometry: DiskGeometry
    offsets: WipeOffsets
    raw_partition: int
    volume_name: str
    gpt_verdict: GptVerdict
    # The wiped disk holds (or may hold) the Samba files, or no disk does:
    # nothing is started after the reboot, and Install comes next.
    offer_install: bool

    @property
    def old_volume_uuids(self) -> frozenset[str]:
        return frozenset(partition.uuid for partition in self.disk.partitions if partition.uuid)

    def confirmation_context(self) -> dict[str, object]:
        """Only what cannot change between the app's two calls: the
        confirmation id hashes it, so used space or gpt text here would ask
        again forever. A different disk under the same name gets a new id."""
        return {"disk": self.disk.device, "disk_uuid": self.disk.uuid, "volume_name": self.volume_name}


def partition_table_text(verdict: GptVerdict) -> str:
    """What `gpt show` found, in words, for the dry run."""
    if verdict.kind == "apple_hfs":
        return "Apple HFS partitions."
    if verdict.kind == "unreadable":
        return "could not be read."
    return gpt_verdict_description(verdict) or "partitions of another system."


def format_wipe_plan(plan: WipePlan) -> str:
    volumes = volume_summaries(plan.disk)
    erase = " ".join(erase_disk_arguments(plan.disk.uuid, plan.disk.device, plan.volume_name, QUICK_ERASE_METHOD))
    lines = [
        "Dry run: Wipe Internal Disk plan",
        "",
        f"Disk: {describe_disk(plan.disk)}" + (f": {'; '.join(volumes)}" if volumes else ""),
        f"Partition table: {partition_table_text(plan.gpt_verdict)}",
        "",
        "Actions:",
        "  stop file sharing and AFP",
        f"  zero {plan.offsets.head_count} x {plan.offsets.block_size} bytes at the start of {raw_disk_path(plan.disk.device, plan.raw_partition)}",
        f"  zero {plan.offsets.tail_count} x {plan.offsets.block_size} bytes from block {plan.offsets.tail_seek}",
        f"  erase (Quick): diskd.eraseDisk {erase}",
        "  reboot, then check the new volume",
        f"Volume name: {plan.volume_name}",
    ]
    if plan.offer_install:
        lines.append("Afterwards: install Samba again (tcapsule deploy).")
    return "\n".join(lines)


def _read_text(connection: SshConnection, command: str, *, timeout: int) -> str | None:
    """The command's output, None when it could not be read. Raises
    SshCannotForkError: a caller that reads None as one more thing it could not
    check would refuse the wipe with advice about a disk."""
    try:
        proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(command)}", check=False, timeout=timeout)
    except SshCannotForkError:
        raise
    except TransportError:
        return None
    return proc.stdout or ""


def prepare_wipe(connection: SshConnection, *, callbacks: OperationCallbacks) -> WipePlan:
    """Everything before the confirmation, for the internal disk. Reads only."""
    callbacks.stage("read_disks")
    disks = read_disks_conn(connection)
    disk = next((disk for disk in disks if disk.builtin), None)
    if disk is None:
        raise no_internal_disk_error(connection, disks, callbacks)
    callbacks.update(
        wipe_disk=disk.device,
        wipe_disk_model=disk.model,
        wipe_disk_serial=disk.product,
        wipe_disk_size_mib=disk.size_mib,
    )
    require_wipeable(disk)
    callbacks.stage("check_disk_jobs")
    require_no_disk_jobs(connection, callbacks)
    # The wipe ends by restarting the device: a USB volume that exists only
    # until then would go with it. The internal disk's is what the wipe fixes.
    callbacks.stage("check_in_memory_volumes")
    storage_service.require_no_in_memory_volumes(
        connection, callbacks, disks=disks, usb_only=True,
        error=functools.partial(WipeDiskError, reason="volumes_in_memory"),
    )

    callbacks.stage("read_disk_geometry")
    geometry_text = _read_text(connection, drvctl_command(disk.device), timeout=30)
    geometry = parse_drvctl_geometry(geometry_text or "")
    raw_partition = read_raw_partition_conn(connection)
    if geometry is None or raw_partition is None:
        raise WipeDiskError(GEOMETRY_UNREADABLE_MESSAGE, code=ErrorCode.WIPE_DISK_RESTART_NEEDED,
                            reason="geometry_unreadable")
    callbacks.stage("check_other_disks")
    require_no_apple_labels_elsewhere(connection, disks, disk, raw_partition, callbacks=callbacks,
                                      field="wipe_other_disks")
    try:
        offsets = wipe_offsets(geometry)
    except ValueError as exc:
        raise WipeDiskError(f"This disk cannot be wiped: {exc}.", code=ErrorCode.VALIDATION_FAILED,
                            reason="unsupported_geometry") from exc
    callbacks.update(wipe_sector_size=geometry.sector_size, wipe_sectors=geometry.sectors)

    callbacks.stage("read_partition_table")
    verdict = read_gpt_verdict_conn(connection, disk.device)
    callbacks.update(wipe_gpt_verdict=verdict.kind, wipe_gpt_formats=list(verdict.formats))

    callbacks.stage("find_payload_home")
    # Install comes next when the wiped disk holds, or may hold, the files.
    offer_install = payload_on_disk(connection, disks, disk.device)
    volume_name = erase_volume_name(tuple(partition.name for partition in disk.partitions
                                          if partition.format == "hfs" and partition.name))
    return WipePlan(disk, geometry, offsets, raw_partition, volume_name, verdict, offer_install)


def wipe_failing_evidence(
    connection: SshConnection, plan: WipePlan, *, update_fields: Callable[..., None] | None = None,
) -> DiskFailingEvidence | None:
    """What says the disk to be wiped is failing: its own kernel errors, or
    the Samba files unreadable when they may be on it. Another disk's
    errors are no reason to warn about this one. `update_fields`: as
    read_disk_failing_evidence_conn's."""
    return read_disk_failing_evidence_conn(
        connection, internal_device=plan.disk.device, holds_payload=plan.offer_install, update_fields=update_fields,
    )


@dataclass(frozen=True)
class WipeOutcome:
    new_volume_uuid: str
    volume_name: str
    offer_install: bool
    runtime_restart_error: str | None = None
    runtime_restart_code: ErrorCode | None = None

    @property
    def error_code(self) -> ErrorCode | None:
        """The code whose next steps the CLI prints and the app shows when file
        sharing did not start again after the wipe; None when it did."""
        if self.runtime_restart_error is None:
            return None
        return self.runtime_restart_code or ErrorCode.RUNTIME_NOT_RESTARTED


def _check_identity(connection: SshConnection, plan: WipePlan, callbacks: OperationCallbacks) -> None:
    """The disk is still the one confirmed, and no other disk carries Apple's
    partition names: one plugged in since the confirmation refuses too. This
    is the last check before anything is written (see run_wipe)."""
    disks = read_disks_conn(connection)
    current = next((disk for disk in disks if disk.device == plan.disk.device), None)
    if current is None or not plan.disk.uuid or current.uuid != plan.disk.uuid:
        raise WipeDiskError(DISK_CHANGED_MESSAGE, code=ErrorCode.WIPE_DISK_CHANGED, reason="identity_changed")
    require_no_apple_labels_elsewhere(connection, disks, current, plan.raw_partition, callbacks=callbacks,
                                      field="wipe_other_disks_confirmed")


def _probe_erase_rpc(connection: SshConnection, plan: WipePlan, callbacks: OperationCallbacks) -> None:
    reply = diskd_rpc_conn(connection, "eraseDisk", *erase_disk_arguments(
        plan.disk.uuid, plan.disk.device, plan.volume_name, PROBE_METHOD,
    ))
    callbacks.update(wipe_probe_status=reply.status, wipe_probe_error=reply.error_code)
    if reply.status == RPC_STATUS_BAD_ARGUMENT:
        return
    if reply.status == RPC_STATUS_BUSY:
        raise WipeDiskError(BUSY_MESSAGE, code=ErrorCode.WIPE_DISK_BUSY, reason="erase_busy")
    # Status 0 would be an erase that started (a diskd that skipped the method
    # check); it is reported like any other unexpected answer.
    reason = "rpc_missing" if reply.error_code is not None else "probe_unexpected"
    raise WipeDiskError(RPC_MISSING_MESSAGE, code=ErrorCode.WIPE_DISK_RESTART_NEEDED, reason=reason,
                        detail=f"status {reply.status}, error {reply.error_code}")


def _raise_if_acpd_silent_after_wipe(connection: SshConnection, exc: TransportError) -> None:
    """After an erase request that got no answer: raise when ACPd itself is
    silent. The reboot goes through ACPd, so none is requested; the guidance
    says to unplug the device, after any format still running finishes.
    Returns when ACPd answers, or when the device cannot be asked: diskd may
    be erasing, and the wait decides."""
    try:
        raise_if_acpd_silent(connection, after=exc if isinstance(exc, SshCommandTimeout) else None)
    except StorageDeviceError as silent:
        jobs = disk_jobs_conn(connection)
        formatting = f" {ERASE_STILL_FORMATTING}" if jobs else ""
        # A process stuck on the disk, or holding it up while it waits for
        # kernel memory, which ACPd waits behind, is what to report, and so is
        # a device that cannot start the programs asking ACPd: this stage has a
        # card for each. Any other cause left ACPd without an answer, and its
        # card has the steps for that.
        code, reason = {
            ErrorCode.DISK_NOT_RESPONDING: (silent.code, "disk_stalled"),
            ErrorCode.KERNEL_MEMORY_LOW: (silent.code, "disk_stalled"),
            ErrorCode.DEVICE_CANNOT_START_PROGRAMS: (silent.code, "cannot_start_programs"),
        }.get(silent.code, (ErrorCode.ACPD_BROKEN, "acpd_silent"))
        raise WipeDiskError(
            f"{silent.message} {ERASE_TABLE_CLEARED}{formatting}", detail=silent.detail, code=code, reason=reason,
        ) from exc
    except TransportError:
        return


class WipePhase(str, Enum):
    """How far run_wipe got: what a failure leaves, and whether the run
    restarts the device after it (_restarts_after_failure).

        phase      from                 the device and disk                 a failure
        checking   the confirmation     as they were, sharing on            is reported; nothing to undo
        zeroing    the wipe script      sharing stopping or stopped; the    is reported; its card says to
                                        partition table may be cleared      restart the device
        erasing    the erase request    sharing off, the table cleared      restarts the device when the
                                                                            erase never started, or diskd
                                                                            refused, lost or abandoned it;
                                                                            otherwise as zeroing
        rebooting  the final restart    the new volume formatted            is the restart's own, or what
                                                                            _check_persisted found after it

    An erase failure that restarts nothing: diskd already erasing the disk (a
    restart could cut that erase short), ACPd silent or waiting behind a
    process stuck on the disk (the restart goes through ACPd), the device out
    of reach for ERASE_UNREACHED_SECONDS, or diskd still formatting when the
    wait ends.

    While erasing, every failure is a WipeDiskError, or the RebootFlowError
    of the restart after it: a bare connection error would not say that the
    table is cleared.
    """

    CHECKING = "checking"
    ZEROING = "zeroing"
    ERASING = "erasing"
    REBOOTING = "rebooting"


# Erase failures after which the run restarts the device itself.
_RESTART_AFTER_ERASE = frozenset({
    "erase_not_started", "erase_refused", "unknown_disk", "rpc_missing", "erase_cap", "erase_idle",
})


def _restarts_after_failure(phase: WipePhase, reason: str) -> bool:
    return phase is WipePhase.ERASING and reason in _RESTART_AFTER_ERASE


def _reboot_after_failure(connection: SshConnection, error: WipeDiskError, callbacks: OperationCallbacks) -> WipeDiskError:
    """After a failure past the wipe: file sharing and AFP are stopped, which
    only a reboot undoes (AGENTS.md lets afpserver stop only before one). The
    disk is blank or half-formatted, so nothing is started. The reason goes to
    telemetry first: a failed reboot raises its own error instead."""
    callbacks.update(wipe_reason=error.reason)
    callbacks.stage("reboot")
    try:
        reboot_and_restart_sharing(connection, wait=True, netbsd4_autostart=None, callbacks=callbacks)
    except RebootFlowError as exc:
        raise RebootFlowError(f"{exc}\n{error}", code=exc.code) from exc
    return error


def data_volume(disk: MaStDiskSnapshot) -> MaStPartitionSnapshot | None:
    """The disk's data volume: its largest HFS partition with a uuid. Apple's
    erase makes APconfig and APswap HFS partitions too; only the data volume
    marks the erase as done."""
    volumes = [partition for partition in disk.partitions if partition.format == "hfs" and partition.uuid]
    return max(volumes, key=lambda partition: partition.size_mib or 0, default=None)


def _wait_for_erase(
    connection: SshConnection,
    plan: WipePlan,
    *,
    callbacks: OperationCallbacks,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> str:
    """The new volume's uuid once MaSt lists it on the disk. diskd's erase jobs
    decide whether it is still working: a MaSt read can block or fail while
    they run (diskd erases on its main loop), and that never counts as an
    ACPd failure here."""
    started = last_job = last_read = clock()
    while True:
        jobs = disk_jobs_conn(connection)
        if jobs is None or jobs:
            last_job = clock()
        disks: tuple[MaStDiskSnapshot, ...] = ()
        unreached: TransportError | None = None
        try:
            disks = read_mast_conn(connection).disks or ()
        except AcpNoAnswer:
            # The device ran acp: ACPd waits for diskd.
            pass
        except TransportError as exc:
            unreached = exc
        if jobs is not None or unreached is None:
            last_read = clock()
        elif clock() - last_read >= ERASE_UNREACHED_SECONDS:
            lost, code = (
                (CANNOT_START_PROGRAMS_MESSAGE, ErrorCode.DEVICE_CANNOT_START_PROGRAMS)
                if isinstance(unreached, SshCannotForkError)
                else (CONNECTION_LOST_MESSAGE, ErrorCode.WIPE_DISK_CONNECTION_LOST)
            )
            raise WipeDiskError(f"{lost} {ERASE_TABLE_CLEARED} {ERASE_SHARING_OFF}", code=code,
                                reason="erase_unreached", detail=str(unreached)) from unreached
        for disk in disks:
            if disk.uuid != plan.disk.uuid:
                continue
            data = data_volume(disk)
            if data is not None and data.uuid not in plan.old_volume_uuids:
                return data.uuid
        now = clock()
        if now - started >= ERASE_CAP_SECONDS:
            if jobs is None or jobs:
                raise WipeDiskError(STILL_FORMATTING_MESSAGE, code=ErrorCode.WIPE_DISK_ERASE_RUNNING,
                                    reason="still_formatting")
            raise WipeDiskError(ERASE_FAILED_MESSAGE, code=ErrorCode.WIPE_DISK_ERASE_FAILED, reason="erase_cap")
        if not jobs and jobs is not None and now - last_job >= ERASE_IDLE_SECONDS:
            raise WipeDiskError(ERASE_FAILED_MESSAGE, code=ErrorCode.WIPE_DISK_ERASE_FAILED, reason="erase_idle")
        sleep(ERASE_POLL_SECONDS)


def _check_persisted(
    plan: WipePlan, new_uuid: str, callbacks: OperationCallbacks, sleep: Callable[[float], None],
) -> Callable[[SshConnection], None]:
    """After the reboot: the new volume must still be there.

        the last list MaSt gave              the verdict
        the internal disk with the volume    confirmed, at once
        the internal disk without it         the volume is gone: wipe again
        no internal disk                     a process stuck on the disk, if there is one.
                                             Otherwise the restarted device does not list the
                                             disk; the volume was there before the restart, and
                                             nothing says it is gone: another start, not
                                             another wipe
        no list, three reads in a row        unconfirmed, or the verdict a read's fallback found
    """
    def check(connection: SshConnection) -> None:
        # Only reads with a usable answer can show the volume gone. A run of
        # reads without one (a timeout, a dropped connection, MaSt output
        # that could not be parsed) ends the wait unconfirmed, or with the
        # verdict a read's fallback found in that run (a disk not responding,
        # ACPd broken). A usable answer ends the run, and the run's verdict
        # with it: ACPd answered since. remote_error names no cause, as in
        # transport.errors.bare_timeout, and disks_unreadable is that same
        # missing answer, whose own card knows nothing of the wipe; so is a
        # device that cannot start a process, whose card says to try again.
        unanswered = 0
        verdict: DeviceError | None = None
        listed: tuple[MaStDiskSnapshot, ...] = ()
        for read in range(PERSIST_READS):
            try:
                disks = read_disks_conn(connection)
            except (DeviceError, TransportError) as exc:
                if (isinstance(exc, DeviceError) and exc.code is not None
                        and exc.code not in (ErrorCode.REMOTE_ERROR, ErrorCode.DISKS_UNREADABLE,
                                             ErrorCode.DEVICE_CANNOT_START_PROGRAMS)):
                    verdict = exc
                unanswered += 1
                if unanswered >= PERSIST_UNANSWERED_READS:
                    if verdict is not None:
                        raise verdict
                    raise WipeDiskError(UNCONFIRMED_MESSAGE, code=ErrorCode.WIPE_DISK_UNCONFIRMED,
                                        reason="unconfirmed") from exc
            else:
                unanswered = 0
                verdict = None
                listed = disks
                for disk in disks:
                    if disk.uuid == plan.disk.uuid and any(partition.uuid == new_uuid for partition in disk.partitions):
                        return
            if read + 1 < PERSIST_READS:
                sleep(ERASE_POLL_SECONDS)
        if not any(disk.builtin for disk in listed):
            callbacks.debug(mast_disk_inventory=mast_disk_inventory_debug_summary(listed))
            raise_if_held_up(acpd.read_processes(connection))
            callbacks.debug(**read_disk_evidence_conn(connection, stop_at_failure=True))
            raise WipeDiskError(MISSING_AFTER_RESTART_MESSAGE, code=ErrorCode.WIPE_DISK_MISSING_AFTER_RESTART,
                                reason="missing_after_restart")
        raise WipeDiskError(NOT_PERSISTED_MESSAGE, code=ErrorCode.WIPE_DISK_ERASE_FAILED, reason="not_persisted")
    return check


def run_wipe(
    connection: SshConnection,
    plan: WipePlan,
    *,
    netbsd4_autostart: bool | None,
    callbacks: OperationCallbacks,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> WipeOutcome:
    """Everything after the confirmation. Raises WipeDiskError (or
    RebootFlowError for the reboot)."""
    phase = WipePhase.CHECKING
    try:
        callbacks.stage("check_disk_identity")
        _check_identity(connection, plan, callbacks)
        # The CLI's prompts can take minutes after prepare_wipe's check.
        require_no_disk_jobs(connection, callbacks)
        callbacks.stage("probe_erase")
        _probe_erase_rpc(connection, plan, callbacks)

        phase = WipePhase.ZEROING
        callbacks.stage("wipe_disk")
        script = "\n".join([
            *render_disk_maintenance_preamble(),
            render_wipe_script(plan.disk.device, plan.raw_partition, plan.geometry, plan.offsets),
        ])
        wipe_started = clock()
        timed_out = False
        try:
            # The script's lines say how far it got (check_wipe_output).
            proc = run_ssh(connection, f"/bin/sh -c {shlex.quote(script)}", check=False, raise_no_answer=False,
                           timeout=WIPE_REMOTE_TIMEOUT_SECONDS)
            output = proc.stdout or ""
        except SshConnectTimeout:
            # The device did not answer the connection: the wipe never started,
            # so this is the connection's error, not the disk's.
            raise
        except SshCommandTimeout:
            output, timed_out = "", True
        callbacks.update(wipe_seconds=round(clock() - wipe_started, 1))
        # ssh exits 255 when the connection drops after logging in; the script
        # itself exits 0 or 1. Whatever it printed so far says nothing of the disk.
        if not timed_out and proc.returncode == 255 and WIPE_DONE_LINE not in output:
            raise WipeDiskError(CONNECTION_LOST_MESSAGE, code=ErrorCode.WIPE_DISK_CONNECTION_LOST, reason="connection_lost",
                                detail=output.strip()[-500:] or None)
        if WIPE_LINE_PREFIX not in output:
            if timed_out:
                raise WipeDiskError(NO_RESPONSE_MESSAGE, code=ErrorCode.WIPE_DISK_NO_RESPONSE, reason="no_response")
            # The managed stop failed before anything was written. A process it
            # left waiting for the disk, or the manager, needs an unplug, as
            # deploy reports it; one still exiting, or any other failure, a restart.
            stop = stop_failure(output)
            if stop is not None:
                callbacks.debug(**stop.debug_fields())
            code = ErrorCode.MANAGER_STOP_TIMEOUT if stop is not None and stop.stuck else ErrorCode.WIPE_DISK_RESTART_NEEDED
            raise WipeDiskError(STOP_FAILED_MESSAGE, code=code, reason="stop_failed", detail=output.strip()[-500:] or None)
        report = check_wipe_output(output, plan.offsets)
        if not report.complete:
            if report.reason == "disk_changed":
                raise WipeDiskError(DISK_CHANGED_MESSAGE, code=ErrorCode.WIPE_DISK_CHANGED, reason="target_changed")
            if report.reason == "cannot_start":
                raise WipeDiskError(f"{CANNOT_START_PROGRAMS_MESSAGE} {ERASE_SHARING_OFF}",
                                    code=ErrorCode.DEVICE_CANNOT_START_PROGRAMS, reason="cannot_start",
                                    detail=output.strip()[-500:])
            # A write the device saw fail is evidence of a failing disk; output
            # that stopped short says only that the zeroing did not finish.
            if report.reason in ("write_failed", "short_write"):
                raise WipeDiskError(WRITE_FAILED_MESSAGE, code=ErrorCode.DISK_FAILING, reason=report.reason,
                                    detail=output.strip()[-500:])
            raise WipeDiskError(NO_RESPONSE_MESSAGE, code=ErrorCode.WIPE_DISK_NO_RESPONSE, reason="no_response",
                                detail=output.strip()[-500:])

        callbacks.stage("check_wipe")
        readback = f"/bin/sh -c {shlex.quote(readback_command(plan.disk.device, plan.raw_partition, plan.geometry))}"
        try:
            proc = run_ssh_input(connection, readback, timeout=120, raw_remote_status=True)
        except SshCannotForkError as exc:
            raise WipeDiskError(f"{CANNOT_START_PROGRAMS_MESSAGE} {ERASE_TABLE_CLEARED} {ERASE_SHARING_OFF}",
                                code=ErrorCode.DEVICE_CANNOT_START_PROGRAMS, reason="readback_cannot_start",
                                detail=str(exc)) from exc
        except SshCommandTimeout as exc:
            # Nothing was read back: the disk may be stuck, or the link stalled.
            raise WipeDiskError(READBACK_NO_RESPONSE_MESSAGE, code=ErrorCode.WIPE_DISK_NO_RESPONSE,
                                reason="readback_no_response") from exc
        except TransportError as exc:
            raise WipeDiskError(CONNECTION_LOST_MESSAGE, code=ErrorCode.WIPE_DISK_CONNECTION_LOST,
                                reason="readback_connection_lost", detail=str(exc)) from exc
        data = proc.stdout or b""
        if proc.returncode == 255:
            raise WipeDiskError(CONNECTION_LOST_MESSAGE, code=ErrorCode.WIPE_DISK_CONNECTION_LOST,
                                reason="readback_connection_lost")
        if proc.returncode != 0:
            printed = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            detail = f"exit status {proc.returncode}, read {len(data)} bytes: {printed[-500:]}"
            if dd_failure(proc.returncode, printed) == "unfinished":
                raise WipeDiskError(READBACK_NO_RESPONSE_MESSAGE, code=ErrorCode.WIPE_DISK_NO_RESPONSE,
                                    reason="readback_unfinished", detail=detail)
            raise WipeDiskError(READ_FAILED_MESSAGE, code=ErrorCode.DISK_FAILING, reason="readback_read_failed",
                                detail=detail)
        if not readback_is_blank(data, plan.geometry):
            raise WipeDiskError(READBACK_MESSAGE, code=ErrorCode.DISK_FAILING, reason="readback",
                                detail=f"read {len(data)} bytes")

        # The other disks were last checked after the confirmation
        # (_check_identity), before anything was written. A disk with Apple's
        # labels plugged in during the zeroing (seconds; minutes on a failing
        # disk) is not caught: a check here would refuse with the internal disk
        # already cleared and file sharing stopped, and the window is too short
        # to be worth that.
        phase = WipePhase.ERASING
        callbacks.stage("erase_disk")
        erase_started = clock()
        try:
            reply = diskd_rpc_conn(connection, "eraseDisk", *erase_disk_arguments(
                plan.disk.uuid, plan.disk.device, plan.volume_name, QUICK_ERASE_METHOD,
            ), timeout=120)
        except NEVER_RAN as exc:
            callbacks.update(wipe_erase_status=None, wipe_erase_error="not_started")
            raise WipeDiskError(f"{ERASE_NOT_STARTED_MESSAGE} {ERASE_TABLE_CLEARED}",
                                code=ErrorCode.WIPE_DISK_ERASE_FAILED, reason="erase_not_started",
                                detail=str(exc)) from exc
        except TransportError as exc:
            # No answer: ACPd may have stopped (then nothing can reboot the
            # device), or diskd may be busy with the erase it was asked for.
            _raise_if_acpd_silent_after_wipe(connection, exc)
            callbacks.update(wipe_erase_status=None, wipe_erase_error="no_answer")
            reply = None
        if reply is not None:
            callbacks.update(wipe_erase_status=reply.status, wipe_erase_error=reply.error_code)
        if reply is not None and reply.status == RPC_STATUS_BUSY:
            # Unlike the same answer to the probe, the zeroing has cleared the
            # table: the CLI and telemetry say so, as the app's card does.
            raise WipeDiskError(f"{BUSY_MESSAGE} {ERASE_TABLE_CLEARED} {ERASE_SHARING_OFF}",
                                code=ErrorCode.WIPE_DISK_BUSY, reason="erase_busy")
        if reply is not None and reply.status != 0:
            reason = "unknown_disk" if reply.status == RPC_STATUS_UNKNOWN_DISK else (
                "rpc_missing" if reply.error_code is not None else "erase_refused")
            message = UNKNOWN_DISK_MESSAGE if reason == "unknown_disk" else ERASE_FAILED_MESSAGE
            raise WipeDiskError(message, code=ErrorCode.WIPE_DISK_ERASE_FAILED, reason=reason,
                                detail=f"status {reply.status}, error {reply.error_code}")

        callbacks.stage("wait_for_erase")
        new_uuid = _wait_for_erase(connection, plan, callbacks=callbacks, clock=clock, sleep=sleep)
        callbacks.update(wipe_erase_seconds=round(clock() - erase_started, 1), wipe_new_volume_uuid=new_uuid)

        phase = WipePhase.REBOOTING
        callbacks.stage("reboot")
        restart = reboot_and_restart_sharing(
            connection,
            wait=True,
            netbsd4_autostart=None if plan.offer_install else netbsd4_autostart,
            callbacks=callbacks,
            after_reboot=_check_persisted(plan, new_uuid, callbacks, sleep),
        )
        callbacks.update(wipe_persisted=True)
        return WipeOutcome(new_uuid, plan.volume_name, plan.offer_install, restart.error, restart.code)
    except WipeDiskError as error:
        if _restarts_after_failure(phase, error.reason):
            raise _reboot_after_failure(connection, error, callbacks)
        raise
