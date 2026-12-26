from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import time
from typing import TYPE_CHECKING, Callable, Iterable, Mapping, Sequence

from timecapsulesmb.deploy.commands import REMOVAL_REFUSED_LINE, RemoteAction, RemovePathsAction, render_remote_actions
from timecapsulesmb.deploy.planner import DeploymentPlan, FileTransfer, UninstallPlan
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.processes import stop_failure
from timecapsulesmb.device.storage import MaStVolume, StorageDeviceError, VolumeClaims, ensure_volume_root_mounted_conn
from timecapsulesmb.transport.errors import SshCommandTimeout, SshError
from timecapsulesmb.transport.ssh import SshConnection, run_ssh, upload_file

if TYPE_CHECKING:
    from timecapsulesmb.deploy.migration import MemoryFigures, OversizedSummary, SkippedSummary
    from timecapsulesmb.services.callbacks import OperationCallbacks


# One sync, no settle wait. /mnt/Flash is mounted synchronously, so a Flash
# write is on flash when it returns; the sync is for the HFS payload disk. The
# ACP restart that follows deploy runs its own sync before its SIGKILL.
FLUSH_REMOTE_FILESYSTEMS_COMMAND = "/bin/sync"
# Time Capsule HFS disks can spend well over 30 seconds flushing the Samba
# payload after a slow upload. Keep this bounded, but long enough for real disks.
FLUSH_REMOTE_FILESYSTEMS_TIMEOUT_SECONDS = 300
REMOTE_ACTION_TIMEOUT_SECONDS = 120
# One rm removes every listed path. NetBSD 4's synchronous flash frees the
# 333 KB service in 28 s, and an older release left several binaries there.
REMOVE_PATHS_TIMEOUT_SECONDS = 300
# The uninstall's stop left a process waiting for the disk, or the manager,
# as the install's stop reports it (services.deploy.MANAGER_STOP_TIMEOUT_MESSAGE).
UNINSTALL_STOP_TIMEOUT_MESSAGE = (
    "A service on the device is stuck and did not stop for the uninstall. It may be waiting on the disk."
)


def uninstall_files_left(disks: Sequence[str]) -> Summary:
    """The warning after the removal, and the app's result."""
    names = ", ".join(disks)
    return Summary(
        "uninstall_files_left",
        f"TimeCapsuleSMB files remain on “{names}”: the disk refused to delete them. The device no "
        "longer uses them.",
        (names,),
    )


@contextmanager
def stuck_stop_as(
    message: str, *, callbacks: OperationCallbacks, error: Callable[..., DeviceError] = DeviceError,
) -> Iterator[None]:
    """Raise a stop that left a process waiting for the disk, or the manager
    (processes.StopFailure.stuck), as `error` with `message` and
    manager_stop_timeout, whose card says to unplug. A stop that left other
    processes still exiting, which a later try may find gone, and any other
    SSH failure are raised as they are. What the stop left goes to
    telemetry either way."""
    try:
        yield
    except SshError as exc:
        failure = stop_failure(str(exc))
        if failure is not None:
            callbacks.debug(**failure.debug_fields())
            if failure.stuck:
                raise error(message, code=ErrorCode.MANAGER_STOP_TIMEOUT) from exc
        raise


@dataclass(frozen=True)
class XattrMigrationResult:
    output: str
    roots: tuple[MaStVolume, ...]
    unavailable_roots: tuple[str, ...] = ()
    # Values too large for a native HFS attribute, kept in legacy storage.
    oversized: OversizedSummary | None = None
    # Verified rows a lone retained database dropped, and whether it was
    # copied first (the path names the user's disk, so telemetry gets a flag).
    dropped_rows: int = 0
    backup: bool = False
    # Entries the walk left alone: names it could not open, unusable ._ files.
    skipped: SkippedSummary | None = None
    # How close the phase came to the device's memory, for telemetry.
    memory: MemoryFigures | None = None


def migrate_xattr_tdb_to_hfs(
    connection: SshConnection, plan: DeploymentPlan, *, phase: str, inventory, claims: VolumeClaims,
) -> XattrMigrationResult:
    from timecapsulesmb.deploy.migration import migrate_phase
    output = migrate_phase(connection, plan, inventory, phase, claims=claims)
    return XattrMigrationResult(output, inventory.volumes, tuple(inventory.unavailable), inventory.oversized.get(phase),
                                inventory.dropped_rows, inventory.backup is not None, inventory.skipped.get(phase),
                                inventory.memory.get(phase))


def _resolve_transfer_source(source_resolver: Mapping[str, Path], transfer: FileTransfer) -> Path:
    try:
        return source_resolver[transfer.source_id]
    except KeyError as e:
        raise KeyError(f"No local source for planned transfer {transfer.source_id!r}") from e


def _upload_transfer(connection: SshConnection, source: Path, transfer: FileTransfer) -> None:
    if transfer.timeout_seconds is None:
        upload_file(connection, source, transfer.destination)
        return
    upload_file(connection, source, transfer.destination, timeout=transfer.timeout_seconds)


def _destination_is_under(path: str, root: str) -> bool:
    normalized_path = path.rstrip("/")
    normalized_root = root.rstrip("/")
    return normalized_path == normalized_root or normalized_path.startswith(f"{normalized_root}/")


# Apple's diskd unmounted the volume during the install and did not mount it
# again when asked: deploy_disk_not_mounted's guidance fits.
PAYLOAD_VOLUME_UNMOUNTED_MESSAGE = (
    "The disk was not mounted when the install files were about to be copied, and the device did not mount it "
    "when asked."
)


def _ensure_payload_volume_before_transfer(
    connection: SshConnection, plan: DeploymentPlan, transfer: FileTransfer, claims: VolumeClaims,
) -> None:
    if not _destination_is_under(transfer.destination, plan.payload_dir):
        return
    # Choosing the payload home claimed the volume, so a transfer only checks
    # that it is still mounted and claims it again if diskd unmounted it
    # (VolumeClaims).
    if ensure_volume_root_mounted_conn(
        connection,
        plan.volume_root,
        wait_seconds=plan.apple_mount_wait_seconds,
        claims=claims,
    ):
        return
    raise StorageDeviceError(
        PAYLOAD_VOLUME_UNMOUNTED_MESSAGE, code=ErrorCode.DEPLOY_DISK_NOT_MOUNTED,
        detail=f"{plan.volume_root} was not mounted before the upload to {transfer.destination}.",
    )


def upload_deployment_payload(
    plan: DeploymentPlan,
    *,
    connection: SshConnection,
    source_resolver: Mapping[str, Path],
    claims: VolumeClaims,
    on_uploading: Callable[[FileTransfer], None] | None = None,
    on_uploaded: Callable[[FileTransfer], None] | None = None,
) -> None:
    for transfer in plan.uploads:
        source = _resolve_transfer_source(source_resolver, transfer)
        if on_uploading is not None:
            on_uploading(transfer)
        _ensure_payload_volume_before_transfer(connection, plan, transfer, claims)
        _upload_transfer(connection, source, transfer)
        # upload_file checks the written size in the same command.
        # HDD permissions belong to the later mount-guarded action: Apple's
        # diskd may unmount the volume after the transfer closes its files.
        if on_uploaded is not None:
            on_uploaded(transfer)


def run_remote_actions(
    connection: SshConnection,
    actions: Iterable[RemoteAction],
    *,
    on_action_done: Callable[[RemoteAction, int, int], None] | None = None,
    on_refused: Callable[[RemovePathsAction, str], None] | None = None,
) -> None:
    """`on_refused` gets each best-effort removal the device did not finish,
    with what rm printed."""
    action_list = list(actions)
    commands = render_remote_actions(action_list)
    total = len(action_list)
    for index, (action, command) in enumerate(zip(action_list, commands), start=1):
        timeout = REMOVE_PATHS_TIMEOUT_SECONDS if isinstance(action, RemovePathsAction) else REMOTE_ACTION_TIMEOUT_SECONDS
        proc = run_ssh(connection, command, timeout=timeout)
        if on_refused is not None and isinstance(action, RemovePathsAction) and action.best_effort:
            printed = proc.stdout.strip().splitlines()
            if REMOVAL_REFUSED_LINE in printed:
                on_refused(action, "\n".join(line for line in printed if line != REMOVAL_REFUSED_LINE))
        if on_action_done is not None:
            on_action_done(action, index, total)


def flush_remote_filesystem_writes(connection: SshConnection) -> None:
    run_ssh(connection, FLUSH_REMOTE_FILESYSTEMS_COMMAND, timeout=FLUSH_REMOTE_FILESYSTEMS_TIMEOUT_SECONDS)


def remote_uninstall_payload(
    connection: SshConnection,
    plan: UninstallPlan,
    *,
    callbacks: OperationCallbacks,
) -> None:
    def refused(action: RemovePathsAction, error: str) -> None:
        plan.refused_dirs.extend(action.paths)
        callbacks.update(uninstall_refused_dirs=list(plan.refused_dirs))
        callbacks.debug(uninstall_refused_error=error)

    # One SSH command per action: the stop commands chained with rm in one
    # command failed with rc=255 on NetBSD 4 Time Capsules.
    with stuck_stop_as(UNINSTALL_STOP_TIMEOUT_MESSAGE, callbacks=callbacks):
        run_remote_actions(connection, plan.remote_actions, on_refused=refused)
    if plan.refused_dirs:
        callbacks.message(uninstall_files_left(plan.refused_disks))
    # The sync is insurance for the removal on the HFS disks. Without a
    # restart, anything it fails to write out is inert payload with no boot
    # hook; ACPd's restart writes the disks out itself. So a sync that times
    # out on a disk that stopped answering must not keep the device from
    # restarting. Any other failure stops the uninstall like the removal's.
    started = time.monotonic()
    result = "ok"
    try:
        flush_remote_filesystem_writes(connection)
    except SshCommandTimeout:
        result = "timeout"
    callbacks.measurement("uninstall_sync", result=result, duration_sec=round(time.monotonic() - started, 3))
