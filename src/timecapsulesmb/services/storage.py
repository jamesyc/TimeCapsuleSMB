from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.device.disk_state import DiskEvidence, DiskState, settle_internal_disk_conn
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.storage import (
    MAST_DISCOVERY_ATTEMPTS,
    MAST_DISCOVERY_DELAY_SECONDS,
    MaStDiscoveryResult,
    MaStDiskSnapshot,
    MaStReadResult,
    MaStVolume,
    VolumeClaims,
    disks_unreadable_error,
    mast_volumes_debug_summary,
    mounted_mast_volumes_conn,
    read_mast_list_conn,
    wait_for_mast_volumes_conn,
)
from timecapsulesmb.device.wipe import in_memory_volume_message, read_in_memory_volumes_conn
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.transport.errors import TransportError
from timecapsulesmb.transport.ssh import SshConnection


MAST_ACP_OUTPUT_DEBUG_LIMIT = 8192


def mast_acp_output_debug_text(raw_output: str) -> str:
    if not raw_output:
        return "<empty>"
    if len(raw_output) <= MAST_ACP_OUTPUT_DEBUG_LIMIT:
        return raw_output
    omitted = len(raw_output) - MAST_ACP_OUTPUT_DEBUG_LIMIT
    return f"{raw_output[:MAST_ACP_OUTPUT_DEBUG_LIMIT]}...<truncated {omitted} chars>"


def _best_effort_mast_debug_summary(volumes: object) -> object | None:
    try:
        return mast_volumes_debug_summary(volumes)
    except Exception:
        return None


@dataclass(frozen=True)
class MountedVolumes:
    """What Uninstall and Disk Repair can reach, and what they must say they
    cannot."""

    volumes: tuple[MaStVolume, ...]
    # Listed, but did not mount. Disk Repair offers these too: fsck_hfs needs
    # the volume unmounted anyway. One the device failed to mount as it started
    # is not listed at all (build/native/README.md, F17), so not offered.
    unmounted: tuple[MaStVolume, ...] = ()
    # Why no volume of the internal disk is among `volumes`; None when one is,
    # on an AirPort Extreme, and when the device gave no answer.
    internal_out: DiskState | None = None


def _internal_disk_out(
    connection: SshConnection, read: MaStReadResult, mounted: tuple[MaStVolume, ...], callbacks: OperationCallbacks,
) -> DiskState | None:
    state: DiskState | None
    if any(volume.builtin for volume in mounted):
        state = DiskState("usable")
    else:
        # Nothing of it mounted. The list says why (a disk that is missing,
        # holds no volume, reports the wrong size or fails its SMART check),
        # and an Extreme has none.
        try:
            state = settle_internal_disk_conn(connection, DiskEvidence(
                read.disks, volumes={volume.volume_root: "not_mounted" for volume in read.volumes if volume not in mounted}))
        except TransportError:
            # A side note to what the command does; it goes on without it.
            state = None
    if state is None:
        return None
    callbacks.update(internal_disk_state=state.reason)
    return None if state.usable else state


def mount_mast_volumes_with_diagnostics(
    connection: SshConnection,
    *,
    callbacks: OperationCallbacks,
    wait_seconds: int,
    claims: VolumeClaims,
    mount_stage: str = "mount_mast_volumes",
) -> MountedVolumes:
    callbacks.stage("read_mast")
    read = read_mast_list_conn(connection)
    if read.disks is None:
        raise disks_unreadable_error(read)
    callbacks.debug(
        mast_volume_count=len(read.volumes),
        mast_candidates=_best_effort_mast_debug_summary(read.volumes),
    )
    callbacks.stage(mount_stage)
    mounted_volumes = mounted_mast_volumes_conn(connection, read.volumes, wait_seconds=wait_seconds, claims=claims)
    callbacks.debug(
        mast_mounted_volume_count=len(mounted_volumes),
        mast_mounted_candidates=_best_effort_mast_debug_summary(mounted_volumes),
    )
    return MountedVolumes(
        mounted_volumes,
        unmounted=tuple(volume for volume in read.volumes if volume not in mounted_volumes),
        internal_out=_internal_disk_out(connection, read, mounted_volumes, callbacks),
    )


def wait_for_mast_volumes_with_diagnostics(
    connection: SshConnection,
    *,
    callbacks: OperationCallbacks,
    attempts: int = MAST_DISCOVERY_ATTEMPTS,
    delay_seconds: int = MAST_DISCOVERY_DELAY_SECONDS,
    stage: str = "read_mast",
    expect_internal: bool = False,
    usb_agreed: Callable[[str], bool] | None = None,
) -> MaStDiscoveryResult:
    callbacks.stage(stage)
    mast_discovery = wait_for_mast_volumes_conn(
        connection,
        attempts=attempts,
        delay_seconds=delay_seconds,
        expect_internal=expect_internal,
        usb_agreed=usb_agreed,
    )
    mast_volumes = mast_discovery.volumes
    # On the finished event: how often the wait was needed, on installs that
    # went on too.
    callbacks.update(mast_read_attempts=mast_discovery.attempts)
    fields: dict[str, object] = {
        "mast_reads_without_a_list": mast_discovery.unread,
        "mast_volume_count": len(mast_volumes),
        "mast_candidates": _best_effort_mast_debug_summary(mast_volumes),
    }
    if not mast_volumes:
        fields["mast_acp_output_chars"] = len(mast_discovery.reply.text)
        fields["mast_acp_output"] = mast_acp_output_debug_text(mast_discovery.reply.text)
    callbacks.debug(**fields)
    return mast_discovery


RESTARTS_MESSAGE = "This restarts the device, so it stopped before changing anything."


def require_no_in_memory_volumes(
    connection: SshConnection,
    callbacks: OperationCallbacks,
    *,
    disks: tuple[MaStDiskSnapshot, ...] | None = None,
    usb_only: bool = False,
    error: Callable[..., DeviceError] = DeviceError,
) -> None:
    """Stop a command that restarts the device (Install, Disk Repair,
    Uninstall, Wipe Internal Disk, Disable SSH) before it changes anything while a volume
    exists only until the next restart (device.wipe.read_in_memory_volumes_conn):
    the restart would take the volume and everything saved on it. `disks`
    defaults to a MaSt read; without a list the log of this boot's erases,
    which is in RAM, still shows them. A log that cannot be read, or shows no
    such erase, stops nothing. usb_only: Wipe Internal Disk, whose wipe is what
    fixes the internal disk. The internal disk's volume is named first: its
    recovery is the Wipe button."""
    unread = None
    if disks is None:
        try:
            read = read_mast_list_conn(connection)
            disks = read.disks
            if disks is None:
                unread = f"MaSt: {read.failure}"
        except Exception as e:
            unread = f"MaSt: {e or type(e).__name__}"
    if disks is not None and not any(disk.partitions for disk in disks):
        # Nothing to flag: no log read.
        return
    check = read_in_memory_volumes_conn(connection, disks)
    # On the finished event, so commands that went on count too.
    callbacks.update(erase_log={**check.debug(), **({"disk_list_error": unread} if unread else {})})
    flagged = [pair for pair in check.flagged if not (usb_only and pair[0].builtin)]
    if not flagged:
        return
    disk, partition = min(flagged, key=lambda pair: not pair[0].builtin)
    raise error(
        f"{in_memory_volume_message(disk, partition)} {RESTARTS_MESSAGE}",
        code=ErrorCode.DISK_VOLUMES_IN_MEMORY if disk.builtin else ErrorCode.USB_DISK_VOLUMES_IN_MEMORY,
        detail=f"{partition.device} on {disk.device}",
    )
