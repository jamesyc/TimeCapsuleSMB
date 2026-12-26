from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
import re
import shlex
import time
import tempfile
from typing import Any, NoReturn
import zlib

from timecapsulesmb.core.install import running_in_app
from timecapsulesmb.core.config import (
    MANAGED_PAYLOAD_DIR_NAME,
    AppConfig,
    effective_smb_security,
    shell_quote,
)
from timecapsulesmb.core.error_codes import ErrorCode, coded_error_in, exception_chain
from timecapsulesmb.core.messages import NETBSD4_ACTIVATION_COMPLETED, netbsd4_activation_summary
from timecapsulesmb.core.release import CLI_VERSION_CODE, RELEASE_TAG
from timecapsulesmb.core.runtime_settings import (
    ManagedSettings,
    effective_internal_root as _effective_internal_root,
    managed_flash_values,
)
from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.deploy.migration import (
    MigrationExitError,
    MigrationInventory,
    MemoryFigures,
    MigrationMemoryError,
    MigrationStalledError,
    NATIVE_TIMEOUT_SECONDS,
    NATIVE_XATTR_LIMIT,
    OversizedSummary,
    RAM_HELPER,
    SKIP_REASONS,
    STALL_SECONDS,
    SkippedSummary,
    inspect_sources,
    inventory_metadata,
    set_aside_reason,
    set_databases_aside,
    source_being_read,
    source_rank,
    uninstall_removes_sources,
    unreadable_folder,
)
from timecapsulesmb.deploy.artifact_resolver import resolve_payload_artifacts
from timecapsulesmb.deploy.artifacts import validate_artifacts
from timecapsulesmb.deploy.boot_assets import boot_asset_path
from timecapsulesmb.deploy.dry_run import (
    deployment_plan_to_jsonable as _deployment_plan_to_jsonable,
    format_deployment_plan as _format_deployment_plan,
)
from timecapsulesmb.deploy.executor import (
    PAYLOAD_VOLUME_UNMOUNTED_MESSAGE,
    flush_remote_filesystem_writes,
    migrate_xattr_tdb_to_hfs,
    run_remote_actions,
    stuck_stop_as,
    upload_deployment_payload,
)
from timecapsulesmb.deploy.commands import EnsureVolumeMountedAction, InstallPermissionsAction, RemoteAction, RemotePermission, RemovePathsAction, StopProcessesAction
from timecapsulesmb.deploy.planner import (
    BINARY_SERVICE_SOURCE,
    BINARY_RSYNC_SOURCE,
    BINARY_SMBD_SOURCE,
    BINARY_XATTR_MIGRATOR_SOURCE,
    DeploymentPlan,
    GENERATED_FLASH_CONFIG_SOURCE,
    GENERATED_RSYNC_CONFIG_SOURCE,
    PACKAGED_BOOT_SOURCE,
    PACKAGED_DFREE_SH_SOURCE,
    PACKAGED_RC_LOCAL_SOURCE,
    FileTransfer,
)
from timecapsulesmb.deploy.planner import (
    DEFAULT_APPLE_MOUNT_WAIT_SECONDS,
    DEFAULT_DISKD_USE_VOLUME_ATTEMPTS,
    DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE,
    DEPLOY_STARTUP_REBOOT_THEN_VERIFY,
    DeploymentStartupMode,
    build_deployment_plan,
)
from timecapsulesmb.device.compat import (
    DeviceCompatibility,
    # Re-exported for the callers that read it from here.
    device_has_no_internal_disk as device_has_no_internal_disk,
    is_netbsd4_payload_family,
    # Re-exported: deploy adapters must not import device modules directly.
    payload_family_description as payload_family_description,
    render_compatibility_message,
)
from timecapsulesmb.device.disk_errors import (
    DiskFailingDisk,
    DiskFailingError,
    DiskFailingEvidence,
    disk_errors_of_volume,
    read_disk_errors_conn,
    read_disk_inventory_conn,
)
from timecapsulesmb.device.disk_state import (
    DiskEvidence,
    DiskState,
    VolumeState,
    best_volume,
    internal_disk_failing,
    internal_disk_model,
    internal_disk_step,
    settle_internal_disk_conn,
    volume_after_test,
)
from timecapsulesmb.device.errors import DeviceError
from timecapsulesmb.device.migration_jobs import (
    MigrationActivity,
    MigrationProgress,
    MigrationProgressPoller,
    legacy_payload_names,
    probe_migration_activity,
)
from timecapsulesmb.device.storage import (
    MAST_DISCOVERY_ATTEMPTS,
    MAST_DISCOVERY_DELAY_SECONDS,
    MaStDiscoveryResult,
    MaStVolume,
    PayloadCandidateCheck,
    PayloadHome,
    PayloadVerificationResult,
    VolumeClaims,
    VolumeSpace,
    build_dry_run_payload_home,
    disks_unreadable_error,
    mast_disk_inventory_debug_summary,
    PAYLOAD_DISK_KEY,
    PAYLOAD_VOLUME_KEY,
    PayloadCopies,
    payload_candidate_checks_debug_summary,
    read_payload_copies_conn,
    read_volume_space_conn,
    select_payload_home_with_diagnostics_conn,
    verify_payload_home_conn,
    usable_partitions,
)
from timecapsulesmb.device.wipe import (
    SEAGATE_FAILED_MESSAGE,
    gpt_verdict_description,
    GptVerdict,
    read_gpt_verdict_conn,
    size_misreported_message,
)
from timecapsulesmb.services import storage as storage_service
from timecapsulesmb.services.payload_disk import PayloadDiskChoice
from timecapsulesmb.services.activation import Netbsd4StartMessages, start_netbsd4_runtime_after_reboot
from timecapsulesmb.services.callbacks import OperationCallbacks
from timecapsulesmb.services.reboot import followed, reboot_device
from timecapsulesmb.device.probe import (
    AirportAcpReading,
    read_disk_evidence_conn,
    read_flash_evidence_conn,
    read_runtime_payload_dir_conn,
)
from timecapsulesmb.device import acpd
from timecapsulesmb.device.held_up import DeviceHeldUpError, held_up
from timecapsulesmb.device.processes import disk_jobs_running
from timecapsulesmb.services.runtime import (
    ManagedTargetState,
    held_up_error,
    probe_failure_error,
    require_acpd_ready,
    require_no_disk_check,
)
from timecapsulesmb.services.runtime_verification import (
    RUNTIME_REBOOT_WAIT_SECONDS,
    verify_managed_runtime_ready,
)
from timecapsulesmb.telemetry.execution import MAX_STRING_FIELD_CHARS
from timecapsulesmb.transport.ssh import (
    SshConnection,
    run_ssh,
    run_ssh_capture_bytes,
    ssh_master_alive,
    upload_timeout_seconds,
)
from timecapsulesmb.transport.errors import (
    SshCannotForkError, SshCommandTimeout, SshError, SshUploadTimeout, TransportError, bare_timeout,
    is_ssh_timeout_error,
)


DEPLOY_REBOOT_UP_TIMEOUT_MESSAGE = (
    "Timed out waiting for SSH after reboot. The payload was uploaded and the reboot request succeeded, "
    "but the device did not accept SSH again in time. It may still be booting, or it may have come back "
    "with a different IP address."
)
UPDATE_STARTS_NOTE = "The update is installed and starts with the device."


def update_waits_note() -> str:
    """For a NetBSD 4 device without the firmware startup hook, which starts
    nothing at boot."""
    activate = "choose \u201cActivate\u201d" if running_in_app() else "run `tcapsule activate`"
    return f"The update is installed, but this device does not start it by itself: once it answers, {activate}."


DEPLOY_REBOOT_NO_DOWN_MESSAGE = (
    "Reboot was requested but the device did not restart. "
    "The deploy stopped the managed runtime before the reboot, so file sharing is off until the device restarts."
)
DEPLOY_UPLOAD_BOOT_SOURCES = frozenset({
    BINARY_SERVICE_SOURCE,
    PACKAGED_DFREE_SH_SOURCE,
    PACKAGED_BOOT_SOURCE,
})
INSTALL_INTERRUPTED_MESSAGE = "The install was interrupted."
INSTALL_DISKS_UNREADABLE_MESSAGE = (
    "The AirPort service on the device did not return its list of disks during the install."
)
MANAGER_STOP_TIMEOUT_MESSAGE = "A service on the device is stuck and did not stop for the install. It may be waiting on the disk."
PAYLOAD_UPLOAD_TIMEOUT_MESSAGE = (
    "Copying the SMB payload timed out. A slow connection between this computer and the device can cause this, "
    "and so can a disk that is slow to respond."
)
# rsync serves every SMB share writable, as root, with no password
# (render_rsync_daemon_config, build/native/samba/staging.c).
RSYNC_ENABLED_WARNING = (
    "Warning: rsync runs on TCP 873 as root and asks for no password. Anyone on this network can read, "
    "change or delete every file in the device's SMB shares. Turn it on only on a network you trust."
)
# The migrator itself has no deadline (migration.NATIVE_TIMEOUT_SECONDS): a
# command around it, such as saving its progress, timed out.
XATTR_MIGRATION_TIMEOUT_MESSAGE = (
    "A command sent to the device during the Samba metadata migration timed out. "
    "Verified exports may already be committed; unexported metadata is retained."
)
XATTR_MIGRATION_STALLED_MESSAGE = (
    "Samba metadata migration stopped after making no progress. "
    "Verified exports may already be committed; unexported metadata is retained."
)
# No cause is offered for a stopped migrator: a signal 9 can be the kernel out
# of memory, uninstall stopping it, or someone killing it by hand. A signal
# that means the migrator itself crashed never gets here (set_aside_reason).
XATTR_MIGRATION_STOPPED_MESSAGE = (
    "The device stopped the Samba metadata migration (signal {signal}). "
    "Verified exports may already be committed; unexported metadata is retained."
)
# The migrator outlives a dropped ssh session, but the drop may also be the
# device restarting, so it may or may not still be running.
XATTR_MIGRATION_CONNECTION_LOST_MESSAGE = (
    "The connection to the device was lost during the Samba metadata migration. The migration may still be "
    "running on the device; the next deploy waits for a running migration to finish first."
)
# The device could not list a folder the migration must walk. Whether
# Uninstall is a way out (uninstall_removes_sources) chooses the code, and so
# the next steps.
XATTR_MIGRATION_UNREADABLE_FOLDER_MESSAGE = (
    "The device could not read the folder \"{folder}\", so the Samba metadata migration failed. "
    "Samba was stopped for the install and is not running now."
)


def unreadable_folder_summary(folder: str) -> Summary:
    """The app's error line is fixed text: this line names the folder in its log."""
    return Summary("migration.unreadable_folder", f"The device could not read this folder: {folder}", (folder,))


PREVIOUS_MIGRATION_STALLED_MESSAGE = (
    "A metadata migration left on the device by an earlier installation stopped making progress. "
    "It may be waiting on the disk."
)
# A migrator left by an interrupted deploy is polled this often. It kills
# itself after STALL_SECONDS without progress, so one that still runs a
# minute past that is stuck in the kernel, maybe on the disk.
PREVIOUS_MIGRATION_POLL_SECONDS = 5
PREVIOUS_MIGRATION_STALL_SECONDS = STALL_SECONDS + 60
PREVIOUS_MIGRATION_PROBE_ATTEMPTS = 3
WAITING_FOR_PREVIOUS_MIGRATION = Summary(
    "migration.waiting_for_previous",
    "Waiting for the metadata migration from an earlier installation to finish...",
)


# Said without looking: reading that disk is what the install avoids
# (PayloadDiskChoice.leaves_internal_alone).
INTERNAL_METADATA_LEFT = Summary(
    "deploy.internal_metadata_left",
    "The install does not use the internal disk, so any Mac metadata an older version saved there is not migrated. "
    "An install that uses that disk migrates it.",
)


# The migrator could not use some or all of the legacy databases
# (migration.set_aside_reason), so those were renamed and the install went on
# without them. `kept`: their new paths. Neither sentence says why: the reason is in the telemetry, and
# nothing the user can do depends on it. A database also holds metadata for
# disks other than its own, which waits for one that is not connected; a
# renamed one never delivers it.
def migration_not_converted_summary(kept: Sequence[str]) -> Summary:
    """Before or during copy: what was already copied is visible, the rest is
    not, so "may"."""
    names = ", ".join(kept)
    return Summary(
        "migration.not_converted",
        "The legacy Samba database could not be migrated, so some Mac metadata may not be visible over SMB. "
        f"The database was kept on the disk as {names}. Later installs do not use it, so any metadata it holds for a "
        "disk that is not connected now will not be copied.",
        (names,),
    )


def migration_not_removed_summary(kept: Sequence[str]) -> Summary:
    """During cleanup: copy finished on every connected disk, so their
    metadata is in place, and only the old database and its ._ files remain."""
    names = ", ".join(kept)
    return Summary(
        "migration.not_removed",
        "The Mac metadata on the connected disks was copied, but removing the legacy Samba database failed. "
        f"The database was kept on the disk as {names}. Later installs do not use it, so any metadata it holds for a "
        "disk that is not connected now will not be copied.",
        (names,),
    )


OVERSIZED_MESSAGE_EXAMPLES = 10
OVERSIZED_TELEMETRY_NAMES = 10


def _counted(count: int, one: str, other: str) -> str:
    return (one if count == 1 else other).replace("%lld", str(count))


def _share_path(path: str, volumes: Sequence[MaStVolume], internal_root: bool) -> str:
    """A device path as a Mac sees it over SMB: the share's name, then the
    path inside the share. A share is named after its volume; the device adds
    a suffix only when two volumes have the same name and shortens only a
    name too long for its Bonjour record, which this does not repeat. A path
    in no share stays as it is."""
    for volume in volumes:
        root = volume.volume_root.rstrip("/")
        share = f"{root}/ShareRoot" if volume.builtin and not internal_root else root
        if path.startswith(share + "/"):
            return f"{volume.name}/{path[len(share) + 1:]}"
    return path


def _oversized_summaries(oversized: OversizedSummary,
                         display: Callable[[str], str] = lambda path: path,
                         *, finished: bool = True) -> list[Summary]:
    """Shown after cleanup, when the kept values and their database's fate are
    final. Each line is one whole sentence the app translates by its key; the
    sentences that do not apply are left out, not rephrased. finished is False
    when cleanup failed and the databases were set aside: "everything else was
    migrated" is then not known, so that sentence is left out."""
    total = oversized.total
    too_large = total - oversized.folder_forks
    limit = f"{NATIVE_XATTR_LIMIT:,}"
    lines: list[Summary] = []
    if too_large:
        lines.append(Summary("migration.kept_too_large", _counted(
            too_large,
            f"%lld Mac metadata value is larger than a native HFS attribute can hold ({limit} bytes).",
            f"%lld Mac metadata values are larger than a native HFS attribute can hold ({limit} bytes).",
        ), (too_large,)))
    if oversized.folder_forks:
        lines.append(Summary("migration.kept_folder_forks", _counted(
            oversized.folder_forks,
            "%lld folder has a resource fork, which an HFS folder cannot hold.",
            "%lld folders have a resource fork, which an HFS folder cannot hold.",
        ), (oversized.folder_forks,)))
    if finished:
        lines.append(Summary("migration.kept_not_visible", _counted(
            total,
            "Apple's firmware cannot store it either, so it stays in legacy storage and is not visible over SMB; "
            "everything else was migrated.",
            "Apple's firmware cannot store them either, so they stay in legacy storage and are not visible over SMB; "
            "everything else was migrated.",
        ), (total,)))
    if oversized.tdb:
        quarantined = oversized.database_outcome == "quarantined"
        where = ("which was kept as xattr.tdb.orphaned.N instead of being deleted" if quarantined
                 else "which stays in place until migration finishes on every disk")
        lines.append(Summary(
            "migration.kept_in_database_quarantined" if quarantined else "migration.kept_in_database_in_place",
            _counted(oversized.tdb, f"%lld of these values is in the legacy Samba database, {where}.",
                     f"%lld of these values are in the legacy Samba database, {where}."),
            (oversized.tdb,),
        ))
    if oversized.appledouble:
        lines.append(Summary("migration.kept_in_appledouble", _counted(
            oversized.appledouble,
            "%lld of these values is in a ._ file, which was kept.",
            "%lld of these values are in ._ files, which were kept.",
        ), (oversized.appledouble,)))
    shown = oversized.values[:OVERSIZED_MESSAGE_EXAMPLES]
    for value in shown:
        size = _counted(value.size, "%lld byte", "%lld bytes")
        if value.reason == "folder_fork":
            path = display(value.path)
            lines.append(Summary("migration.kept_folder_fork", f"  {path} (folder resource fork, {size})",
                                 (path, value.size)))
        else:
            path = display(value.path)
            lines.append(Summary("migration.kept_value", f"  {path} ({value.name}, {size})",
                                 (path, value.name, value.size)))
    if total > len(shown):
        more = total - len(shown)
        lines.append(Summary("migration.kept_more", f"  ...and {more} more", (more,)))
    return lines


# One sentence per reason the user is told about, singular and plural, in
# SKIP_REASONS order. Files that vanished mid-walk are left out: afpserver and
# Time Machine keep working during deploy, so it is routine and leaves nothing
# to do. Their counts still go to the log and telemetry.
SKIPPED_SENTENCES = {
    "name_too_long": (
        "%lld file has a name too long for Samba on this device to open, so it is not visible over SMB. "
        "To reach it, connect the disk to a Mac.",
        "%lld files have names too long for Samba on this device to open, so they are not visible over SMB. "
        "To reach them, connect the disk to a Mac.",
    ),
    "malformed": (
        "%lld ._ file is damaged and was kept unchanged.",
        "%lld ._ files are damaged and were kept unchanged.",
    ),
    "unsupported": (
        "%lld ._ file holds entries TimeCapsuleSMB does not convert. Its supported metadata was migrated, "
        "and the file was kept.",
        "%lld ._ files hold entries TimeCapsuleSMB does not convert. Their supported metadata was migrated, "
        "and the files were kept.",
    ),
    "not_a_file": (
        "%lld ._ entry is not a regular file and was kept.",
        "%lld ._ entries are not regular files and were kept.",
    ),
}


def _skipped_summaries(skipped: SkippedSummary,
                       display: Callable[[str], str] = lambda path: path) -> list[Summary]:
    """Shown after cleanup, like the kept values: each reason that occurred,
    then the paths the native report listed for it (SKIPPED_EXAMPLES)."""
    lines: list[Summary] = []
    for reason, sentences in SKIPPED_SENTENCES.items():
        count = skipped.counts[reason]
        if not count:
            continue
        lines.append(Summary(f"migration.skipped_{reason}", _counted(count, *sentences), (count,)))
        listed = [entry for entry in skipped.entries if entry.reason == reason]
        lines.extend(Summary("migration.skipped_path", f"  {path}", (path,))
                     for path in (display(entry.path) for entry in listed))
        if count > len(listed):
            more = count - len(listed)
            lines.append(Summary("migration.skipped_more", f"  ...and {more} more", (more,)))
    return lines


def _skipped_measurement(skipped: SkippedSummary | None) -> dict[str, object]:
    """Counts only: paths name the user's files."""
    if skipped is None:
        return {}
    return {f"skipped_{reason}": skipped.counts[reason] for reason in SKIP_REASONS}


def _memory_measurement(memory: MemoryFigures | None) -> dict[str, object]:
    """The most rows a run held and the least memory any run had, the same
    fields a run that found too little memory records."""
    if memory is None or not memory.records:
        return {}
    return {"records": memory.records, "need_kib": memory.need_kib, "available_kib": memory.available_kib}


def _oversized_measurement(oversized: OversizedSummary | None) -> dict[str, object]:
    """Counts and Apple attribute names only: paths name the user's files."""
    if oversized is None:
        return {}
    names: list[str] = []
    for value in oversized.values:
        name = value.name if value.name.startswith("com.apple.") else "other"
        if name not in names and len(names) < OVERSIZED_TELEMETRY_NAMES:
            names.append(name)
    fields: dict[str, object] = {
        "oversized_tdb": oversized.tdb,
        "oversized_appledouble": oversized.appledouble,
        # Of the two counts above.
        "oversized_folder_forks": oversized.folder_forks,
        # Of the listed values (the native report lists at most 50).
        "oversized_max_size": max((value.size for value in oversized.values), default=0),
        "oversized_names": names,
    }
    if oversized.database_outcome is not None:
        fields["oversized_database"] = oversized.database_outcome
    return fields


@dataclass(frozen=True)
class DeployPayloadContext:
    compatibility: DeviceCompatibility
    payload_family: str
    is_netbsd4: bool
    startup_mode: DeploymentStartupMode
    # From the device probe before the reboot: whether /etc/rc.d/LOGIN runs
    # /mnt/Flash/rc.local (the NetBSD4 firmware autostart patch).
    rc_local_autostart: bool


@dataclass(frozen=True)
class DeployArtifactPaths:
    smbd: Path
    xattr_migrator: Path
    rsync: Path
    service: Path


@dataclass(frozen=True)
class PreparedDeployPlan:
    payload_context: DeployPayloadContext
    artifacts: DeployArtifactPaths
    payload_home: PayloadHome
    plan: DeploymentPlan
    # The volumes this deploy claimed from diskd, from choosing the payload
    # home through the upload and verification; the plan's mount actions skip
    # their claim when payload_home's volume is among them.
    volume_claims: VolumeClaims
    # What was read about the disks when payload_home was picked.
    disk: PayloadDiskChoice


@dataclass(frozen=True)
class DeployRuntimeConfig:
    telemetry_enabled: bool = True
    rsync_enabled: bool = False
    debug_logging: bool | None = None
    internal_share_use_disk_root: bool | None = None
    smb_browse_compatibility: bool | None = None
    mdns_advertise_afp: bool | None = None
    any_protocol: bool | None = None
    require_smb_signing: bool | None = None
    require_smb_encryption: bool | None = None
    disable_smb_encryption: bool | None = None
    fruit_metadata_netatalk: bool | None = None
    vfs_aio_fork_enabled: bool | None = None
    ata_idle_seconds: str | int | None = None

    @classmethod
    def from_settings(cls, settings: ManagedSettings, *, telemetry_enabled: bool) -> DeployRuntimeConfig:
        return cls(
            telemetry_enabled=telemetry_enabled,
            rsync_enabled=bool(settings.rsync_enabled),
            debug_logging=settings.debug_logging,
            internal_share_use_disk_root=settings.internal_share_use_disk_root,
            smb_browse_compatibility=settings.smb_browse_compatibility,
            mdns_advertise_afp=settings.mdns_advertise_afp,
            any_protocol=settings.any_protocol,
            require_smb_signing=settings.require_smb_signing,
            require_smb_encryption=settings.require_smb_encryption,
            disable_smb_encryption=settings.disable_smb_encryption,
            fruit_metadata_netatalk=settings.fruit_metadata_netatalk,
            vfs_aio_fork_enabled=settings.vfs_aio_fork_enabled,
            ata_idle_seconds=settings.ata_idle_seconds,
        )


@dataclass(frozen=True)
class DeployCompletionMessages:
    post_reboot_activation_message: str = "Activating deployed runtime after reboot."
    netbsd4_autostart_message: str = "NetBSD 4 firmware autostart is enabled; waiting for managed runtime."
    netbsd4_heading: str = "Waiting for managed runtime to finish starting..."
    netbsd4_failure: str = "NetBSD 4 activation failed."
    reboot_request_message: str | None = None
    reboot_runtime_wait_message: str | None = None
    reboot_heading: str = "Waiting for managed runtime to finish starting..."
    reboot_failure: str = "Managed runtime did not become ready after reboot."


@dataclass(frozen=True)
class DeployCompletionResult:
    payload_dir: str
    payload_family: str
    is_netbsd4: bool
    rebooted: bool
    reboot_requested: bool
    waited: bool
    verified: bool
    message: str | None = None
    # Set when the deploy ends with its own result summary (a NetBSD 4
    # activation); otherwise the generic deploy summary applies.
    summary: Summary | None = None


@dataclass(frozen=True)
class DeployOptions:
    dry_run: bool
    no_wait: bool
    rsync_enabled: bool = False
    mount_wait_seconds: int = DEFAULT_APPLE_MOUNT_WAIT_SECONDS
    allow_unsupported: bool = False
    payload_dir_name: str = MANAGED_PAYLOAD_DIR_NAME


@dataclass(frozen=True)
class DeployPreflight:
    payload_context: DeployPayloadContext
    artifacts: DeployArtifactPaths
    plan: DeploymentPlan

    @property
    def payload_family(self) -> str:
        return self.payload_context.payload_family

    @property
    def is_netbsd4(self) -> bool:
        return self.payload_context.is_netbsd4

    @property
    def startup_mode(self) -> DeploymentStartupMode:
        return self.payload_context.startup_mode

    @property
    def requires_reboot(self) -> bool:
        return bool(self.plan.reboot_required)


class DeployArtifactValidationError(ValueError):
    """Raised when local deploy artifacts fail validation."""


class DeployDeviceError(DeviceError):
    """`disk`: whose problem an error of the disk choice is, so that only that
    disk's kernel errors explain it (explained_by_disk_errors), and its card
    offers Wipe Internal Disk for no USB disk (error_codes.about_usb_disk)."""

    code: ErrorCode

    def __init__(
        self, message: str, *, code: ErrorCode, detail: str | None = None, disk: DiskFailingDisk = "unknown",
    ) -> None:
        super().__init__(message, code=code, detail=detail)
        self.disk = disk


FLASH_CAPACITY_MARGIN_BYTES = 16 * 1024
FLASH_CAPACITY_UNREADABLE_MESSAGE = "Could not read free flash space after cleanup. Installation is incomplete."


def _probe_flash_capacity(
    connection: SshConnection,
    transfers: list[FileTransfer],
    source_resolver: Mapping[str, Path],
) -> tuple[int, int]:
    # Run after removing owned software: no temporary copies or old/new peak.
    required = FLASH_CAPACITY_MARGIN_BYTES + sum(
        ((source_resolver[t.source_id].stat().st_size + 1023) // 1024) * 1024
        for t in transfers if t.destination.startswith("/mnt/Flash/")
    )
    result = run_ssh(connection, "/bin/df -k /mnt/Flash")
    try:
        fields = [line.split() for line in result.stdout.splitlines() if line.split()]
        if fields[-1][-1] != "/mnt/Flash":
            raise ValueError("another file system's row: the flash is not mounted")
        available = int(fields[-1][3]) * 1024
    except (IndexError, ValueError) as exc:
        raise DeployDeviceError(FLASH_CAPACITY_UNREADABLE_MESSAGE, code=ErrorCode.FLASH_CAPACITY_PROBE_FAILED) from exc
    return available, required


# The payload volume must hold the new payload before anything is stopped:
# a disk that fills during the upload leaves no runtime at all, and running
# the install again fails the same way. The margin covers block rounding,
# catalog growth and Samba's first log lines. It is not meant to cover a Time
# Machine backup still writing until pre_upload_actions stops Samba: at link
# speed that can outrun any margin worth having, and a disk it fills gets the
# deploy_disk_filled_up card. A second check after the stop would come too
# late to say nothing was changed.
PAYLOAD_DISK_MARGIN_BYTES = 1024 * 1024
# The card's own words; the numbers go in the deploy.disk_space line, and the
# exact bytes in the payload_disk_* debug fields.
DISK_FULL_PRECHECK_MESSAGE = (
    "The disk does not have enough free space for the installation files. Nothing was changed."
)


def _payload_room(
    connection: SshConnection,
    plan: DeploymentPlan,
    folders: Iterable[str],
    sources: Mapping[str, Path],
    read_space: Callable[[SshConnection, str, Sequence[str]], VolumeSpace | str],
) -> tuple[int, int] | str:
    """The free bytes on the payload volume and those the install needs there,
    or why the volume's space could not be read. Reads only.

    The room deploy makes first counts: the old software and Samba's logs in
    each of the payload `folders` on this volume, a v2 `samba4` included."""
    root = plan.volume_root.rstrip("/")
    removed = [
        path
        for folder in folders if folder.startswith(root + "/")
        for action in plan.payload_removals(folder)
        for path in action.paths
    ]
    space = read_space(connection, plan.volume_root, removed)
    if isinstance(space, str):
        return space
    new_bytes = sum(
        sources[transfer.source_id].stat().st_size
        for transfer in plan.uploads
        if transfer.source_id in sources and _upload_destination_kind(transfer, plan) == "payload"
    )
    return space.available_bytes, max(0, new_bytes + PAYLOAD_DISK_MARGIN_BYTES - space.freed_bytes)


def _no_room(room: tuple[int, int] | str, disk: str, callbacks: OperationCallbacks) -> Summary | None:
    """The line that gives the numbers when the disk is too full for the
    install. A disk whose space could not be read is not: the install goes on,
    and one that fills up during the upload still stops it
    (deploy_disk_filled_up)."""
    if isinstance(room, str):
        callbacks.debug(payload_disk_check=f"skipped:{room}")
        return None
    available, required = room
    callbacks.debug(payload_disk_available_bytes=available, payload_disk_required_bytes=required)
    if available >= required:
        return None
    # Free space rounded down and the need rounded up, so the line never
    # shows a disk with room.
    return disk_space_summary(disk, available // 1_000_000, -(-required // 1_000_000))


def _check_payload_disk_capacity(
    connection: SshConnection,
    plan: DeploymentPlan,
    source_resolver: Mapping[str, Path],
    inventory: MigrationInventory,
    callbacks: OperationCallbacks,
    read_space: Callable[[SshConnection, str, Sequence[str]], VolumeSpace | str],
) -> None:
    """Refuse an install the payload volume has no room for, while nothing has
    been stopped yet. The disk choice asks the same of an internal disk that
    has a USB disk to turn to (select_deploy_payload_home)."""
    callbacks.stage("check_disk_space")
    room = _payload_room(connection, plan, inventory.payload_dirs, source_resolver, read_space)
    volume = next((v for v in inventory.volumes if v.volume_root == plan.volume_root), None)
    full = _no_room(room, volume.name if volume and volume.name else plan.volume_root, callbacks)
    if full is not None:
        callbacks.message(full)
        raise DeployDeviceError(
            DISK_FULL_PRECHECK_MESSAGE, code=ErrorCode.DEPLOY_DISK_FULL,
            disk="unknown" if volume is None else "internal" if volume.builtin else "usb",
        )


def old_copy_left_summary(disk: str) -> Summary:
    return Summary(
        "deploy.old_copy_left",
        f"Files of an older TimeCapsuleSMB copy were left on “{disk}”. The device will not use that copy.",
        (disk,),
    )


def disk_space_summary(disk: str, free_mb: int, need_mb: int) -> Summary:
    """The app's card is fixed text: this line gives the numbers."""
    return Summary(
        "deploy.disk_space",
        f"“{disk}” has {free_mb} MB free, and the install needs about {need_mb} MB.",
        (disk, str(free_mb), str(need_mb)),
    )


def _flash_files_holding_new_bytes(
    connection: SshConnection,
    transfers: list[FileTransfer],
    source_resolver: Mapping[str, Path],
) -> set[str]:
    """Return the /mnt/Flash destinations that already hold their new bytes.

    NetBSD 4 mounts /mnt/Flash synchronously: replacing the 333 KB service
    takes 28 s to delete it and 99 s to write it, but reading it takes 0.4 s.
    A file that cannot be read is written again, and so is a symlink: cat
    would read its target, which may be on a disk Apple can unmount.
    """
    kept: set[str] = set()
    for transfer in transfers:
        if not transfer.destination.startswith("/mnt/Flash/"):
            continue
        try:
            current = run_ssh_capture_bytes(
                connection,
                f"test ! -h {shlex.quote(transfer.destination)} && cat {shlex.quote(transfer.destination)}",
            )
        except SshError:
            continue
        if current == source_resolver[transfer.source_id].read_bytes():
            kept.add(transfer.destination)
    return kept


def _best_effort_debug_summary(render, value: object) -> object | None:
    try:
        return render(value)
    except Exception:
        return None


NO_INTERNAL_DISK_MESSAGE = "No internal disk was detected."
NO_USB_DISK_MESSAGE = (
    "No USB disk was detected. An AirPort Extreme has no internal disk, so it needs a USB disk formatted for "
    "Mac (HFS+)."
)


def mast_queries_detail(*, attempts: int, delay_seconds: int) -> str:
    """How long the device was asked for its disks."""
    return f"After {attempts} MaSt queries spaced {delay_seconds} seconds apart."


NO_HFS_PARTITION_MESSAGE = "A disk was found, but no valid HFS partition was detected."
NO_WRITABLE_VOLUME_MESSAGE = "Deploy could not write to any deployable HFS volume."
READ_ONLY_VOLUME_MESSAGE = "The disk's volume is mounted read-only, so Samba cannot be installed on it."
NO_MOUNTED_VOLUME_MESSAGE = (
    "No deployable HFS volume was mounted, and the device did not mount one when asked."
)
UNCONFIRMED_VOLUME_MESSAGE = (
    "A volume is mounted, but the device would not keep it mounted for TimeCapsuleSMB, so it could be "
    "unmounted during deploy."
)


CHOSEN_VOLUME_GONE_MESSAGE = (
    "The disk chosen for the install is no longer there, or came back under another name. Nothing was changed."
)


# One code per cause: the app shows its own text for each code.
VOLUME_PROBLEM_ERRORS: Mapping[str, tuple[str, ErrorCode]] = {
    "full": (DISK_FULL_PRECHECK_MESSAGE, ErrorCode.DEPLOY_DISK_FULL),
    "not_writable": (NO_WRITABLE_VOLUME_MESSAGE, ErrorCode.DEPLOY_DISK_NOT_WRITABLE),
    "read_only": (READ_ONLY_VOLUME_MESSAGE, ErrorCode.DEPLOY_DISK_READ_ONLY),
    "not_held": (UNCONFIRMED_VOLUME_MESSAGE, ErrorCode.DEPLOY_DISK_NOT_CONFIRMED),
    "not_mounted": (NO_MOUNTED_VOLUME_MESSAGE, ErrorCode.DEPLOY_DISK_NOT_MOUNTED),
}


def mast_volumes_detail(volume_count: int) -> str:
    return f"MaSt found {volume_count} deployable HFS volume(s)."


HFS_ON_DISK_NOT_MOUNTED_MESSAGE = (
    "The disk has an HFS volume, but the device has not mounted it, and did not when asked."
)


DISK_NOT_READABLE_MESSAGE = "The device found the disk but could not read it."


def _no_volume_listed_error(verdicts: Iterable[GptVerdict]) -> tuple[str, ErrorCode]:
    """For disks MaSt lists without an HFS volume, by what `gpt show` found on
    each. A table nobody could read says nothing about what the disk holds, so
    its card offers no erase."""
    verdicts = tuple(verdicts)
    if verdicts and all(verdict.kind == "unreadable" for verdict in verdicts):
        return DISK_NOT_READABLE_MESSAGE, ErrorCode.DEPLOY_DISK_NOT_USABLE
    if any(verdict.kind == "apple_hfs" for verdict in verdicts):
        return HFS_ON_DISK_NOT_MOUNTED_MESSAGE, ErrorCode.DEPLOY_DISK_NOT_MOUNTED
    found = [text for text in (gpt_verdict_description(verdict) for verdict in verdicts) if text]
    return " ".join([NO_HFS_PARTITION_MESSAGE, *dict.fromkeys(found)]), ErrorCode.DEPLOY_NO_HFS_PARTITION


INTERNAL_DISK_FAILING_MESSAGE = (
    "The internal disk's own health check (SMART) says it is failing, and the device cannot use it."
)


def internal_disk_error(state: DiskState) -> tuple[str, ErrorCode]:
    """What an install that finds no usable disk says of the internal one."""
    if state.reason == "not_listed" or state.disk is None:
        return NO_INTERNAL_DISK_MESSAGE, ErrorCode.DEPLOY_INTERNAL_DISK_NOT_DETECTED
    # Before the reason's own error, whose steps include a restart, Disk
    # Repair or a wipe: the files come first on a disk that is failing.
    if state.outcome == "failing" and state.failing == "smart":
        return INTERNAL_DISK_FAILING_MESSAGE, ErrorCode.INTERNAL_DISK_FAILING
    if state.reason == "seagate_failed":
        return SEAGATE_FAILED_MESSAGE, ErrorCode.DISK_SEAGATE_FAILED
    # Not "no HFS volume": its card would offer Wipe Internal Disk, which
    # refuses this disk.
    if state.reason == "size_misreported":
        return size_misreported_message(state.disk.size_mib), ErrorCode.DISK_SIZE_MISREPORTED
    if state.verdict is not None:
        return _no_volume_listed_error([state.verdict])
    if state.reason == "soft_disconnected":
        return DISK_NOT_READABLE_MESSAGE, ErrorCode.DEPLOY_DISK_NOT_USABLE
    return VOLUME_PROBLEM_ERRORS[state.reason]


# What finding no usable volume says when the kernel's own errors explain it.
_EXPLAINED_BY_DISK_ERRORS = frozenset({
    ErrorCode.DEPLOY_NO_DISK_DETECTED,
    ErrorCode.DEPLOY_NO_USB_DISK_DETECTED,
    ErrorCode.DEPLOY_INTERNAL_DISK_NOT_DETECTED,
    ErrorCode.DEPLOY_NO_HFS_PARTITION,
    ErrorCode.DEPLOY_DISK_NOT_USABLE,
    ErrorCode.DEPLOY_DISK_NOT_MOUNTED,
    ErrorCode.DEPLOY_DISK_NOT_CONFIRMED,
    ErrorCode.DEPLOY_DISK_NOT_WRITABLE,
    ErrorCode.DEPLOY_DISK_READ_ONLY,
})


# Said of a full disk that also logged errors: they do not explain why it is
# full, and the files on it come before making room.
FULL_DISK_HAS_ERRORS = Summary(
    "deploy.disk_errors",
    "The device's disk reported errors it could not recover from, so it may be failing. Copy off the files you need.",
)


def _errors_of_its_disk(exc: DeviceError, evidence: DiskFailingEvidence) -> bool:
    about = exc.disk if isinstance(exc, DeployDeviceError) else "unknown"
    return bool(evidence.line) and (about == evidence.disk or "unknown" in (about, evidence.disk))


def explained_by_disk_errors(exc: DeviceError, evidence: DiskFailingEvidence | None) -> DeviceError:
    """The error of a disk choice that failed: the failing disk's own when
    this boot's kernel errors explain it. The app asks about a failing disk
    only once it has a disk to install on, so without this the errors would
    go unsaid. One disk's errors do not explain another's problem."""
    if evidence is None or exc.code not in _EXPLAINED_BY_DISK_ERRORS or not _errors_of_its_disk(exc, evidence):
        return exc
    failing = DiskFailingError((evidence.line,))
    failing.__cause__ = exc
    return failing


def mast_no_volume_error(
    mast_discovery: MaStDiscoveryResult,
    *,
    connection: SshConnection,
    callbacks: OperationCallbacks,
    no_internal_disk: bool = False,
) -> DeviceError:
    """Why MaSt lists no HFS volume, as the code whose guidance fits.
    `gpt show` (read-only) says what is on each disk itself:
    an Apple HFS partition MaSt does not list is deploy_disk_not_mounted, whose
    card at this stage (read_mast) says to wait and restart first and only
    then offers Wipe Internal Disk; the same code later in the install (a
    volume that did not mount, or one diskd unmounted) offers no wipe.
    Apple's diskd stuck on the disk lists nothing, or a disk with no
    partitions, and a device that cannot start a process answers no read of a
    disk; the process list shows both (device.held_up), so it is read
    before any verdict whose card could offer the wipe. A failed or misreported disk keeps its own verdict,
    which offers none. A read that gave no list at all says nothing about any
    disk (disks_unreadable). When a disk that belongs there is not listed, a
    Time Capsule's internal disk or an Extreme's USB disk, the kernel's side
    of it goes to telemetry (probe.read_disk_evidence_conn).

    With an internal disk and a USB disk the finding is the internal one's
    (internal_disk_error), the USB disk's verdict in its detail: a missing one
    may be back after another start, and erasing the USB disk comes last."""
    disks = mast_discovery.disks

    def internal_state(table: GptVerdict | None = None) -> DiskState | None:
        """None while only its partition table can tell."""
        state = internal_disk_step(DiskEvidence(disks, model=internal_disk_model(no_internal_disk), table=table))
        if not isinstance(state, DiskState):
            return None
        callbacks.update(internal_disk_state=state.reason)
        return state

    internal = internal_state()
    if internal is not None and internal.wrong_size and (listed := internal.disk) is not None:
        message, code = internal_disk_error(internal)
        return DeployDeviceError(message, code=code, disk="internal",
                                 detail=f"{listed.device}: {listed.model or 'unknown model'}, {listed.size_mib} MiB")
    held = held_up(acpd.read_processes(connection), preflight=True)
    if held is not None:
        callbacks.debug(**held.fields)
        return held_up_error(held)
    if disks is None:
        return disks_unreadable_error(mast_discovery, DeployDeviceError)
    if not disks or internal is not None and internal.reason == "not_listed":
        callbacks.debug(**read_disk_evidence_conn(connection, stop_at_failure=True))
    if disks:
        verdicts = {disk.device: read_gpt_verdict_conn(connection, disk.device) for disk in disks}
        internal = internal_state(next((verdicts[disk.device] for disk in disks if disk.builtin), None))
        callbacks.debug(gpt_verdicts={device: {"kind": verdict.kind, "formats": list(verdict.formats)}
                                      for device, verdict in verdicts.items()})
        if internal is None:
            message, code = _no_volume_listed_error(verdicts.values())
            return DeployDeviceError(message, code=code, disk="usb" if no_internal_disk else "unknown")
        usb = [verdicts[disk.device] for disk in disks if not disk.builtin]
        message, code = internal_disk_error(internal)
        return DeployDeviceError(message, code=code, disk="internal",
                                 detail=f"USB disk: {_no_volume_listed_error(usb)[0]}" if usb else None)
    detail = mast_queries_detail(attempts=MAST_DISCOVERY_ATTEMPTS, delay_seconds=MAST_DISCOVERY_DELAY_SECONDS)
    if no_internal_disk:
        return DeployDeviceError(NO_USB_DISK_MESSAGE, code=ErrorCode.DEPLOY_NO_USB_DISK_DETECTED, detail=detail)
    return DeployDeviceError(NO_INTERNAL_DISK_MESSAGE, code=ErrorCode.DEPLOY_NO_DISK_DETECTED, detail=detail)


def payload_verification_error(payload_home: PayloadHome, result: PayloadVerificationResult) -> DeviceError:
    return DeviceError(
        "The installed files could not be verified on the disk.",
        detail=f"managed payload verification failed at {payload_home.payload_dir}: {result.detail}",
    )


def startup_mode_for_deploy(*, is_netbsd4: bool) -> DeploymentStartupMode:
    if is_netbsd4:
        return DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE
    return DEPLOY_STARTUP_REBOOT_THEN_VERIFY


def deploy_upload_stage(transfer: FileTransfer) -> str:
    if transfer.source_id == PACKAGED_RC_LOCAL_SOURCE:
        return "enable_boot"
    if transfer.source_id == BINARY_SMBD_SOURCE:
        return "upload_smbd"
    if transfer.source_id == BINARY_XATTR_MIGRATOR_SOURCE:
        return "upload_xattr_migrator"
    if transfer.source_id in {BINARY_RSYNC_SOURCE, GENERATED_RSYNC_CONFIG_SOURCE}:
        return "upload_rsync"
    if transfer.source_id in DEPLOY_UPLOAD_BOOT_SOURCES:
        return "upload_boot_files"
    if transfer.source_id == GENERATED_FLASH_CONFIG_SOURCE:
        return "upload_runtime_config"
    return "upload_payload"


@contextmanager
def _install_window(connection: SshConnection, callbacks: OperationCallbacks) -> Iterator[None]:
    """The install window: from the stop of the old runtime until the boot hook
    is flushed, the device shares nothing until an install finishes.

    The app cannot cancel any stage in it (each one's stage policy says so),
    and a lost app lets it finish. Ctrl-C, or a lost connection, inside it is
    an interrupted install, which a rerun completes. Timeouts keep their own
    message: a slow disk or link shows up as one, and so does a device that did
    not answer a new login in time (transport.errors.SshConnectTimeout). A
    failure the device reported, or our own command killing its shell, leaves
    the shared connection up and keeps its own message too. An unread disk
    list and a device that starts no program get the window's own codes: their
    usual cards say to try again or restart, and here Samba is stopped and the
    boot hook gone.
    """
    try:
        yield
    except KeyboardInterrupt as exc:
        callbacks.debug(install_interrupted_by="keyboard_interrupt")
        raise DeployDeviceError(INSTALL_INTERRUPTED_MESSAGE, code=ErrorCode.INSTALL_INTERRUPTED) from exc
    except Exception as exc:
        if isinstance(exc, DeviceError) and exc.code == ErrorCode.DISKS_UNREADABLE:
            raise DeployDeviceError(
                INSTALL_DISKS_UNREADABLE_MESSAGE, code=ErrorCode.DEPLOY_DISKS_UNREADABLE, detail=exc.detail,
            ) from exc
        if isinstance(exc, SshCannotForkError) or (
                isinstance(exc, DeviceError) and exc.code == ErrorCode.DEVICE_CANNOT_START_PROGRAMS):
            raise DeployDeviceError(str(exc), code=ErrorCode.DEPLOY_CANNOT_START_PROGRAMS) from exc
        if is_ssh_timeout_error(exc) or ssh_master_alive(connection):
            raise
        callbacks.debug(install_interrupted_by="connection_lost")
        raise DeployDeviceError(INSTALL_INTERRUPTED_MESSAGE, code=ErrorCode.INSTALL_INTERRUPTED) from exc


def _upload_timeout_sec(transfer: FileTransfer, sources: Mapping[str, Path]) -> int | None:
    """The timeout upload_file applied, which grows with the file."""
    source = sources.get(transfer.source_id)
    if transfer.timeout_seconds is None or source is None or not source.exists():
        return transfer.timeout_seconds
    return upload_timeout_seconds(source.stat().st_size, transfer.timeout_seconds)


def _upload_timeout_fields(exc: BaseException) -> dict[str, object]:
    # How much arrived, and how fast, tells a slow disk or link from a stuck one.
    if not isinstance(exc, SshUploadTimeout):
        return {}
    fields: dict[str, object] = {"bytes_on_device": exc.bytes_on_device}
    if exc.bytes_on_device is not None and exc.elapsed_sec > 0:
        fields["upload_rate_bps"] = round(exc.bytes_on_device / exc.elapsed_sec)
    return fields


# What the disk said when a write of the install failed, for the user to act
# on: a full disk, an I/O error the kernel may also have logged, or a volume
# that would not take the files (a folder HFS would not create, or a volume
# mounted read-only).
DISK_FULL_MESSAGE = "The disk filled up during the install. Samba is not running now."
DISK_IO_ERROR_MESSAGE = "The disk reported an input/output error while the installation files were written. It may be failing."
DISK_REFUSED_FOLDER_MESSAGE = "The disk would not create the installation folder. Its volume may be damaged or no longer mounted."
DISK_READ_ONLY_MESSAGE = "The disk's volume is mounted read-only, so the installation files could not be written. It may be damaged."
# The capacity check before the upload passed, and the write still found the
# flash full: the same advice as that check's (insufficient_flash_space).
FLASH_FULL_MESSAGE = "Not enough free space on /mnt/Flash for the installation files. Installation is incomplete."
# The flash itself answered with an error. Neither another try nor a restart
# clears it, so nothing here writes the file again.
FLASH_WRITE_FAILED_MESSAGE = (
    "The device's built-in flash storage reported an error while the startup files were written. "
    "It is not the disk, so repairing or wiping the disk will not help."
)
# A tool's error line about a path on an HFS disk or the flash; the same steps
# write /mnt/Memory too, whose errors are neither's.
_DEVICE_WRITE_ERROR_LINE = re.compile(
    r"^(\S+): (/Volumes/|/mnt/Flash/)(\S.*): "
    r"(No space left on device|Input/output error|Read-only file system|Invalid argument|Bad file descriptor)$",
    re.MULTILINE,
)


def _volumes_disk_errors(connection: SshConnection, volumes: set[str]) -> tuple[str, ...] | None:
    """This boot's kernel disk errors of the disks holding `volumes` (the
    `dkN` of each `/Volumes/dkN` that a failed step read or wrote): another
    disk's errors, such as a failing USB disk's, do not make these probably
    failing. MaSt says which disk holds each volume, read only when there
    are lines; when it does not answer, or does not list a volume, every
    line counts. None when the kernel log could not be read."""
    errors = read_disk_errors_conn(connection)
    if not errors:
        return errors
    disks = read_disk_inventory_conn(connection)
    own = {line for volume in volumes for line in disk_errors_of_volume(errors, disks, volume)}
    return tuple(line for line in errors if line in own)


def _device_write_error(
    exc: BaseException, connection: SshConnection, callbacks: OperationCallbacks,
) -> DeviceError | None:
    """The device's own answer behind a failed write of the install, or None
    for any other failure. Only an error line that names a path on the flash
    or an HFS disk counts.

    - the flash full: insufficient_flash_space
    - an I/O error or a read-only file system on the flash: flash_write_failed,
      with what the device says about its flash in the telemetry
      (probe.read_flash_evidence_conn). Before the disk's rules: the flash
      starts Samba, and the disk's advice would not make it writable.
    - an HFS disk full: deploy_disk_filled_up (check_disk_space refuses a
      volume without room before anything is stopped, when it can tell)
    - an I/O error: disk_failing with this boot's kernel disk errors of the
      disk written (_volumes_disk_errors), else deploy_disk_io_error
    - a read-only volume, or a folder mkdir could not create:
      deploy_disk_refused_folder. Both are a mounted volume that refused the
      files, which Disk Repair may fix, so they share its card; each keeps
      its own message.
    """
    text = str(exc)
    lines = [match.groups() for match in _DEVICE_WRITE_ERROR_LINE.finditer(text)]
    if any(root == "/mnt/Flash/" and error == "No space left on device" for _tool, root, _path, error in lines):
        return DeployDeviceError(FLASH_FULL_MESSAGE, code=ErrorCode.INSUFFICIENT_FLASH_SPACE, detail=text)
    if any(root == "/mnt/Flash/" and error in ("Input/output error", "Read-only file system")
           for _tool, root, _path, error in lines):
        callbacks.debug(**read_flash_evidence_conn(connection))
        return DeployDeviceError(FLASH_WRITE_FAILED_MESSAGE, code=ErrorCode.FLASH_WRITE_FAILED, detail=text)
    found = {(tool, error) for tool, root, _path, error in lines if root == "/Volumes/"}
    errors_seen = {error for _tool, error in found}
    if "No space left on device" in errors_seen:
        return DeployDeviceError(DISK_FULL_MESSAGE, code=ErrorCode.DEPLOY_DISK_FILLED_UP, detail=text)
    if "Input/output error" in errors_seen:
        volumes = {path.split("/", 1)[0] for _tool, root, path, error in lines
                   if root == "/Volumes/" and error == "Input/output error"}
        kernel_errors = _volumes_disk_errors(connection, volumes)
        if kernel_errors:
            return DiskFailingError(kernel_errors)
        return DeployDeviceError(DISK_IO_ERROR_MESSAGE, code=ErrorCode.DEPLOY_DISK_IO_ERROR, detail=text)
    if "Read-only file system" in errors_seen:
        return DeployDeviceError(DISK_READ_ONLY_MESSAGE, code=ErrorCode.DEPLOY_DISK_REFUSED_FOLDER, detail=text)
    if any(tool == "mkdir" and error in ("Invalid argument", "Bad file descriptor") for tool, error in found):
        return DeployDeviceError(DISK_REFUSED_FOLDER_MESSAGE, code=ErrorCode.DEPLOY_DISK_REFUSED_FOLDER, detail=text)
    return None


@contextmanager
def _naming_device_write_errors(connection: SshConnection, callbacks: OperationCallbacks) -> Iterator[None]:
    """Raise the device's own answer (_device_write_error) for a failed write
    of the install inside the block; any other failure passes unchanged."""
    try:
        yield
    except Exception as exc:
        if (write_error := _device_write_error(exc, connection, callbacks)) is not None:
            raise write_error from exc
        raise


# A sync that outlived its timeout behind a process stuck on the disk: Samba
# is already stopped for the install by then, so nothing is "unchanged". The
# first sync runs right after the services stop, before anything is copied,
# so it names no installation files; the later ones follow the copies.
SYNC_BEFORE_INSTALL_STUCK_DISK_PREFIX = "Writing out the disk before the install timed out."
SYNC_STUCK_DISK_PREFIX = "The installation files could not be written out to the disk."


def _flush_naming_what_holds_it_up(
    flush: Callable[[SshConnection], None], prefix: str,
) -> Callable[[SshConnection], None]:
    """`flush`, whose timeout names what the process list says holds the
    device up (device.held_up), such as a process stuck on the disk, as
    MaSt's does (storage.raise_if_acpd_silent), after `prefix`, what timed out;
    any other timeout is left as it is."""

    def flushed(connection: SshConnection) -> None:
        try:
            flush(connection)
        except SshCommandTimeout as exc:
            held = held_up(acpd.read_processes(connection))
            if held is not None:
                raise DeviceHeldUpError(held, prefix=prefix) from exc
            raise

    return flushed


def _payload_upload_timed_out(exc: BaseException, transfer: FileTransfer | None, plan: DeploymentPlan) -> bool:
    """A payload file's copy itself timed out. The mount check before it
    keeps its own error: a timeout there is the device not answering, and a
    verdict its fallback found (a disk not responding, ACPd broken) names
    the cause (transport.errors.bare_timeout)."""
    return (
        transfer is not None
        and _upload_destination_kind(transfer, plan) == "payload"
        and any(isinstance(error, SshUploadTimeout) for error in exception_chain(exc))
        and bare_timeout(exc)
    )


def deploy_artifact_failures(distribution_root, *, validate=validate_artifacts) -> list[str]:
    return [message for _, ok, message in validate(distribution_root) if not ok]


def deployment_plan_to_jsonable(plan: DeploymentPlan) -> dict[str, object]:
    return _deployment_plan_to_jsonable(plan)


def format_deployment_plan(plan: DeploymentPlan) -> str:
    return _format_deployment_plan(plan)


def uploaded_file_message(transfer: FileTransfer) -> str | None:
    if transfer.source_id == BINARY_SMBD_SOURCE:
        return "Uploaded smbd."
    if transfer.source_id == BINARY_SERVICE_SOURCE:
        return "Uploaded native service."
    if transfer.source_id == GENERATED_RSYNC_CONFIG_SOURCE:
        return "Uploaded rsync runtime files."
    if transfer.source_id == PACKAGED_DFREE_SH_SOURCE:
        return "Uploaded boot files."
    if transfer.source_id == GENERATED_FLASH_CONFIG_SOURCE:
        return "Uploaded runtime config."
    return None


def _upload_destination_kind(transfer: FileTransfer, plan: DeploymentPlan) -> str:
    destination = transfer.destination.rstrip("/")
    if destination == plan.payload_dir.rstrip("/") or destination.startswith(f"{plan.payload_dir.rstrip('/')}/"):
        return "payload"
    if destination == "/mnt/Flash" or destination.startswith("/mnt/Flash/"):
        return "flash"
    if destination == "/mnt/Memory" or destination.startswith("/mnt/Memory/"):
        return "memory"
    return "other"


def pre_upload_action_message(action: RemoteAction) -> str | None:
    # Once, after the stop that ends older releases' executables.
    if isinstance(action, StopProcessesAction) and "discoveryd" in action.names:
        return "Cleaning up previous deployment files..."
    return None


def resolve_deploy_artifact_paths(
    distribution_root,
    payload_family: str,
) -> DeployArtifactPaths:
    resolved_artifacts = resolve_payload_artifacts(distribution_root, payload_family)
    return DeployArtifactPaths(
        smbd=resolved_artifacts["smbd"].absolute_path,
        xattr_migrator=resolved_artifacts["xattr_migrator"].absolute_path,
        rsync=resolved_artifacts["rsync"].absolute_path,
        service=resolved_artifacts["service"].absolute_path,
    )


def prepare_deploy_preflight(
    connection: SshConnection,
    target: ManagedTargetState,
    distribution_root,
    options: DeployOptions,
    *,
    callbacks: OperationCallbacks | None = None,
    device_reading: AirportAcpReading | None = None,
) -> DeployPreflight:
    callbacks = callbacks or OperationCallbacks()

    callbacks.stage("validate_artifacts")
    failures = deploy_artifact_failures(distribution_root, validate=validate_artifacts)
    if failures:
        raise DeployArtifactValidationError("; ".join(failures))

    callbacks.stage("check_compatibility")
    compatibility = require_supported_payload(target, allow_unsupported=options.allow_unsupported, reading=device_reading)
    if not options.dry_run:
        # Deploy ends in an ACP reboot: refuse a password ACP would reject, or
        # an ACPd that would not restart the device, before the confirmation,
        # not after the upload has stopped the runtime.
        require_acpd_ready(connection, callbacks, reading=device_reading)
    payload_context = prepare_deploy_payload_context(
        connection,
        compatibility,
        rc_local_autostart=target.probe_state.probe_result.rc_local_autostart,
    )
    callbacks.update(deploy_startup_mode=payload_context.startup_mode)
    artifacts = resolve_deploy_artifact_paths(
        distribution_root,
        payload_context.payload_family,
    )
    plan = build_deployment_plan(
        connection.host,
        build_dry_run_payload_home(options.payload_dir_name),
        artifacts.smbd,
        xattr_migrator_path=artifacts.xattr_migrator,
        rsync_path=artifacts.rsync,
        service_path=artifacts.service,
        rsync_enabled=options.rsync_enabled,
        startup_mode=payload_context.startup_mode,
        apple_mount_wait_seconds=options.mount_wait_seconds,
        wait_after_reboot=not options.no_wait,
    )
    return DeployPreflight(
        payload_context=payload_context,
        artifacts=artifacts,
        plan=plan,
    )


def require_supported_payload(
    target: ManagedTargetState, *, allow_unsupported: bool, reading: AirportAcpReading | None = None,
) -> DeviceCompatibility:
    """The device's compatibility, once SSH logged in and found a payload for it.

    A probe that did not log in raises its own access code (SSH off, device
    unreachable, password rejected, ...). `unsupported_device` is only for a
    device we logged in to and identified, such as an AirPort Express.
    `reading` is the command's ACP read at this address, which a rejected SSH
    password is judged by without reading again (runtime.ssh_password_error).
    """
    probe_state = target.probe_state
    if probe_state is None:
        raise DeviceError("Failed to determine remote device OS compatibility.")
    compatibility = probe_state.compatibility
    if compatibility is None:
        raise probe_failure_error(probe_state.probe_result, target.connection, reading=reading)
    if not compatibility.supported and not allow_unsupported:
        raise DeployDeviceError(render_compatibility_message(compatibility), code=ErrorCode.UNSUPPORTED_DEVICE)
    if not compatibility.payload_family:
        compatibility_message = render_compatibility_message(compatibility)
        raise DeployDeviceError(
            "No deployable payload is available for this detected device.",
            code=ErrorCode.UNSUPPORTED_DEVICE,
            detail=compatibility_message or None,
        )
    return compatibility


def prepare_deploy_payload_context(
    connection: SshConnection,
    compatibility: DeviceCompatibility,
    *,
    rc_local_autostart: bool,
) -> DeployPayloadContext:
    if not compatibility.payload_family:
        raise DeployDeviceError("No deployable payload is available for this detected device.", code=ErrorCode.UNSUPPORTED_DEVICE)
    payload_family = compatibility.payload_family
    is_netbsd4 = is_netbsd4_payload_family(payload_family)
    return DeployPayloadContext(
        compatibility=compatibility,
        payload_family=payload_family,
        is_netbsd4=is_netbsd4,
        startup_mode=startup_mode_for_deploy(is_netbsd4=is_netbsd4),
        rc_local_autostart=rc_local_autostart,
    )


@dataclass
class _VolumeSearch:
    """What select_deploy_payload_home has found out about the volumes, and
    how it tries them. Before the yes (`asking`) no volume is claimed or
    written to, unless which disk to ask about depends on it: there is a USB
    disk to turn to (`has_alternative`), and the mount table does not show the
    volume to try working."""

    connection: SshConnection
    payload_dir_name: str
    mount_wait_seconds: int
    claims: VolumeClaims
    asking: bool
    has_alternative: bool
    writable: Mapping[str, bool]
    states: dict[str, VolumeState] = field(default_factory=dict)
    checks: list[PayloadCandidateCheck] = field(default_factory=list)

    def first_usable(
        self, volumes: Sequence[MaStVolume], *, has_room: Callable[[MaStVolume], bool] | None = None,
    ) -> PayloadHome | None:
        """The first of `volumes`, in this order, that can be used; those tried
        before are left out."""
        left = [volume for volume in volumes if volume.volume_root not in self.states]
        while left:
            home = self._take(left)
            if home is None:
                return None
            place = next((n for n, volume in enumerate(left) if volume.volume_root == home.volume_root), None)
            if has_room is None or place is None or has_room(left[place]):
                self.states[home.volume_root] = "usable"
                return home
            self.states[home.volume_root] = "full"
            left = left[place + 1:]
        return None

    def _take(self, volumes: Sequence[MaStVolume]) -> PayloadHome | None:
        first = volumes[0]
        if self.asking and (not self.has_alternative or self.writable.get(first.volume_root, False)):
            return PayloadHome(first.volume_root, first.device_path, self.payload_dir_name)
        selection = select_payload_home_with_diagnostics_conn(
            self.connection, tuple(volumes), self.payload_dir_name, wait_seconds=self.mount_wait_seconds, claims=self.claims)
        self.checks.extend(selection.checks)
        self.states.update({check.volume.volume_root: volume_after_test(check) for check in selection.checks})
        return selection.payload_home


def _disk_job_ended(connection: SshConnection, callbacks: OperationCallbacks) -> bool:
    """Whether a disk was being formatted or checked just now, which can be why
    no volume of it could be used. It is waited out; one that keeps running
    stops the install (require_no_disk_check)."""
    if not disk_jobs_running(acpd.read_processes(connection)):
        return False
    require_no_disk_check(connection, callbacks)
    return True


def select_deploy_payload_home(
    connection: SshConnection,
    *,
    dry_run: bool,
    payload_dir_name: str,
    callbacks: OperationCallbacks | None = None,
    **choosing: Any,
) -> PayloadDiskChoice:
    """Wait for the disks, then pick the first volume that can be used
    (_choose_payload_disk). A disk that was being formatted or checked is
    looked at again once that has ended, before anything is said about it."""
    callbacks = callbacks or OperationCallbacks()
    if dry_run:
        return PayloadDiskChoice(build_dry_run_payload_home(payload_dir_name))
    try:
        choice = _choose_payload_disk(connection, payload_dir_name=payload_dir_name, callbacks=callbacks, **choosing)
    except DeployDeviceError as exc:
        if exc.code not in _EXPLAINED_BY_DISK_ERRORS or not _disk_job_ended(connection, callbacks):
            raise
    else:
        if not choice.replaces_internal or not _disk_job_ended(connection, callbacks):
            return choice
    return _choose_payload_disk(connection, payload_dir_name=payload_dir_name, callbacks=callbacks, **choosing)


def _choose_payload_disk(
    connection: SshConnection,
    *,
    payload_dir_name: str,
    mount_wait_seconds: int,
    claims: VolumeClaims,
    callbacks: OperationCallbacks,
    no_internal_disk: bool = False,
    asking: bool = False,
    usb_agreed: Callable[[str], bool] | None = None,
    logged: DiskFailingEvidence | None = None,
    has_room: Callable[[MaStVolume], bool] | None = None,
) -> PayloadDiskChoice:
    """The internal disk's volume, then the USB volume a yes was given for, the
    one holding this install, and the others in Apple's order; a failing
    internal disk comes after the one holding this install. The caller asks
    before it installs on a USB disk in place of an internal one
    (PayloadDiskChoice.needs_question).
    `asking` and `usb_agreed`: the app's two runs (services.payload_disk).
    `logged`: this boot's disk errors, of any disk. `has_room`: whether the
    install fits on a mounted volume, asked of the internal disk when there is
    a USB disk to turn to."""
    mast_discovery = storage_service.wait_for_mast_volumes_with_diagnostics(
        connection,
        callbacks=callbacks,
        attempts=MAST_DISCOVERY_ATTEMPTS,
        delay_seconds=MAST_DISCOVERY_DELAY_SECONDS,
        expect_internal=not no_internal_disk,
        usb_agreed=usb_agreed,
    )
    disks = mast_discovery.disks
    if disks is None:
        callbacks.update(erase_log={"error": f"MaSt: {mast_discovery.failure}"})
    else:
        # Deploy ends by restarting the device: stop before anything is
        # claimed, written or stopped while a volume exists only until then,
        # mounted or not, the install's or another's.
        storage_service.require_no_in_memory_volumes(
            connection, callbacks, disks=disks, error=DeployDeviceError,
        )
    volumes = mast_discovery.volumes
    if not volumes:
        if disks is not None:
            callbacks.debug(mast_disk_inventory=mast_disk_inventory_debug_summary(disks))
        raise mast_no_volume_error(
            mast_discovery, no_internal_disk=no_internal_disk, connection=connection, callbacks=callbacks,
        )

    callbacks.stage("select_payload_home")
    internal_volumes = tuple(volume for volume in volumes if volume.builtin)
    usb_volumes = tuple(volume for volume in volumes if not volume.builtin)

    def agreed(volume: MaStVolume) -> bool:
        return usb_agreed is not None and usb_agreed(volume.adisk_uuid)

    # The USB volume this install lives on is known without mounting any: Apple's
    # diskd lets a disk sleep, and another must not take its place, nor the user
    # be asked whether to move to the disk Samba is already on.
    copies = read_payload_copies_conn(connection, volumes, look=False) if usb_volumes else PayloadCopies()
    installed = frozenset(volume.volume_root for volume in usb_volumes if copies.holds(volume))
    if usb_volumes and not copies.volume_uuid:
        # An install that names no volume: the smb.conf the manager wrote names
        # its disk. There is none when Samba never started this boot.
        running = read_runtime_payload_dir_conn(connection) or ""
        installed = frozenset(
            volume.volume_root for volume in usb_volumes if running.startswith(volume.volume_root + "/"))
    search = _VolumeSearch(
        connection, payload_dir_name, mount_wait_seconds, claims,
        asking=asking, has_alternative=bool(usb_volumes) and not no_internal_disk, writable=copies.writable or {},
    )
    evidence = DiskEvidence(
        disks, model=internal_disk_model(no_internal_disk), errors=logged is not None and logged.internal_disk_errors)
    home: PayloadHome | None = None
    if internal_volumes and usb_volumes and internal_disk_failing(evidence):
        # Samba is not moved from the USB disk it lives on to a failing one.
        home = search.first_usable([volume for volume in usb_volumes if volume.volume_root in installed])
    stays_on_usb = home is not None
    if home is None:
        home = search.first_usable(internal_volumes, has_room=has_room if usb_volumes else None)
    if home is None and usb_volumes:
        # A stable sort: Apple's order within each group.
        home = search.first_usable(sorted(
            usb_volumes, key=lambda volume: (not agreed(volume), volume.volume_root not in installed)))
    if search.checks:
        callbacks.debug(mast_candidate_checks=_best_effort_debug_summary(payload_candidate_checks_debug_summary, search.checks))
    tested = {check.volume.volume_root for check in search.checks}
    states = search.states
    if stays_on_usb:
        # Nobody tried it, and it was not turned down for a volume's sake.
        states = {**{volume.volume_root: "usable" for volume in internal_volumes}, **states}
    chosen = next((volume for volume in volumes if home is not None and volume.volume_root == home.volume_root), None)
    internal = settle_internal_disk_conn(connection, replace(evidence, volumes=states))
    if internal is not None and (not internal.usable or any(volume.volume_root in tested for volume in internal_volumes)):
        callbacks.update(internal_disk_state=internal.reason)
    if home is None:
        raise _no_usable_volume_error(internal, states, usb_volumes, no_internal_disk=no_internal_disk)
    choice = PayloadDiskChoice(
        home, chosen, internal, usb_volumes, installed,
        moves=chosen is not None and copies.holds(chosen) is False,
        usb_agreed=any(agreed(volume) for volume in usb_volumes))
    if chosen is not None:
        callbacks.update(payload_disk="internal" if chosen.builtin else "usb")
    if not choice.needs_question:
        callbacks.update(usb_question="not_needed")
    return choice


def _no_usable_volume_error(
    internal: DiskState | None, tested: Mapping[str, VolumeState], usb_volumes: Sequence[MaStVolume], *,
    no_internal_disk: bool,
) -> DeployDeviceError:
    """Every volume was tried and none can be used. About the internal disk,
    where Samba belongs; about the USB disk when there is no internal one, or
    only a new disk would help. With both, the detail says which disk the error
    is about, and what is wrong with the other."""
    detail = mast_volumes_detail(len(tested))
    usb = [tested[volume.volume_root] for volume in usb_volumes if volume.volume_root in tested]
    if internal is None or internal.outcome == "replace":
        message, code = VOLUME_PROBLEM_ERRORS[best_volume(usb or tested.values())]
        if internal is not None:
            detail += f" The error is about the USB disk. Internal disk: {internal_disk_error(internal)[0]}"
        return DeployDeviceError(message, code=code, detail=detail,
                                 disk="usb" if no_internal_disk or internal is not None else "unknown")
    if usb:
        detail += f" The error is about the internal disk. USB disk: {VOLUME_PROBLEM_ERRORS[best_volume(usb)][0]}"
    message, code = internal_disk_error(internal)
    return DeployDeviceError(message, code=code, detail=detail, disk="internal")


def prepare_deployment_plan(
    connection: SshConnection,
    distribution_root,
    payload_context: DeployPayloadContext,
    *,
    dry_run: bool,
    payload_dir_name: str,
    mount_wait_seconds: int,
    wait_after_reboot: bool = True,
    rsync_enabled: bool = False,
    callbacks: OperationCallbacks | None = None,
    artifacts: DeployArtifactPaths | None = None,
    asking: bool = False,
    usb_agreed: Callable[[str], bool] | None = None,
    disk_errors: DiskFailingEvidence | None = None,
) -> PreparedDeployPlan:
    if artifacts is None:
        artifacts = resolve_deploy_artifact_paths(distribution_root, payload_context.payload_family)
    claims = VolumeClaims()
    say = callbacks or OperationCallbacks()

    def plan_for(home: PayloadHome) -> DeploymentPlan:
        return build_deployment_plan(
            connection.host,
            home,
            artifacts.smbd,
            xattr_migrator_path=artifacts.xattr_migrator,
            rsync_path=artifacts.rsync,
            service_path=artifacts.service,
            rsync_enabled=rsync_enabled,
            startup_mode=payload_context.startup_mode,
            apple_mount_wait_seconds=mount_wait_seconds,
            wait_after_reboot=wait_after_reboot,
            payload_held=claims.holds(home.volume_root),
        )

    full: list[Summary] = []

    def has_room(volume: MaStVolume) -> bool:
        # The programs are nearly all of the install; what it generates fits
        # in the margin. The check after the yes has the exact figures.
        room = _payload_room(
            connection, plan_for(PayloadHome(volume.volume_root, volume.device_path, payload_dir_name)),
            [f"{volume.volume_root}/{name}" for name in sorted(legacy_payload_names(payload_dir_name, ""))],
            {BINARY_SMBD_SOURCE: artifacts.smbd, BINARY_RSYNC_SOURCE: artifacts.rsync},
            read_volume_space_conn)
        line = _no_room(room, volume.name or volume.volume_root, say)
        if line is not None:
            full.append(line)
        return line is None

    try:
        disk = select_deploy_payload_home(
            connection,
            dry_run=dry_run,
            payload_dir_name=payload_dir_name,
            mount_wait_seconds=mount_wait_seconds,
            callbacks=callbacks,
            no_internal_disk=device_has_no_internal_disk(payload_context.compatibility),
            claims=claims,
            asking=asking,
            usb_agreed=usb_agreed,
            logged=disk_errors,
            has_room=has_room,
        )
    except DeviceError as exc:
        if exc.code == ErrorCode.DEPLOY_DISK_FULL and disk_errors is not None and _errors_of_its_disk(exc, disk_errors):
            full.append(FULL_DISK_HAS_ERRORS)
        for line in full:
            say.message(line)
        raise explained_by_disk_errors(exc, disk_errors)
    if not disk.usb_agreed:
        # Once: a yes to the USB disk was given with these lines in the log.
        for line in full:
            say.message(line)
    payload_home = disk.payload_home
    say.stage("build_deployment_plan")
    plan = plan_for(payload_home)
    say.debug(
        payload_volume_root=plan.volume_root,
        payload_device_path=plan.device_path,
        payload_dir=plan.payload_dir,
    )
    return PreparedDeployPlan(
        payload_context=payload_context,
        artifacts=artifacts,
        payload_home=payload_home,
        plan=plan,
        volume_claims=claims,
        disk=disk,
    )


def _deployment_upload_sources(
    plan: DeploymentPlan,
    flash_config_text: str,
    rsync_config_text: str,
    tmpdir: Path,
    boot_assets: ExitStack,
) -> Mapping[str, Path]:
    generated_flash_config = tmpdir / "tcapsulesmb.conf"
    generated_flash_config.write_text(flash_config_text)
    generated_rsync_config = tmpdir / "rsyncd.conf"
    generated_rsync_config.write_text(rsync_config_text)
    return {
        BINARY_SMBD_SOURCE: plan.smbd_path,
        BINARY_XATTR_MIGRATOR_SOURCE: plan.xattr_migrator_path,
        BINARY_SERVICE_SOURCE: plan.service_path,
        BINARY_RSYNC_SOURCE: plan.rsync_path,
        GENERATED_FLASH_CONFIG_SOURCE: generated_flash_config,
        GENERATED_RSYNC_CONFIG_SOURCE: generated_rsync_config,
        PACKAGED_RC_LOCAL_SOURCE: boot_assets.enter_context(boot_asset_path("rc.local")),
        PACKAGED_DFREE_SH_SOURCE: boot_assets.enter_context(boot_asset_path("dfree.sh")),
        PACKAGED_BOOT_SOURCE: boot_assets.enter_context(boot_asset_path("boot.sh")),
    }


def _verify_deployed_payload(
    callbacks: OperationCallbacks,
    connection: SshConnection,
    payload_home: PayloadHome,
    *,
    wait_seconds: int,
    claims: VolumeClaims,
    verify_payload_home=None,
    on_verified: Callable[[PayloadVerificationResult], None] | None = None,
) -> None:
    if verify_payload_home is None:
        verify_payload_home = verify_payload_home_conn
    callbacks.stage("verify_payload_upload")
    verification = verify_payload_home(connection, payload_home, wait_seconds=wait_seconds, claims=claims)
    callbacks.debug(payload_upload_verification=verification.detail)
    if on_verified is not None:
        on_verified(verification)
    if not verification.ok:
        raise payload_verification_error(payload_home, verification)


def report_migration_progress(callbacks: OperationCallbacks, stage: str, progress: MigrationProgress) -> None:
    if progress.entries is not None:
        callbacks.progress(stage, entries=progress.entries)


def wait_for_previous_migration(
    connection: SshConnection,
    *,
    callbacks: OperationCallbacks,
    probe: Callable[[SshConnection], MigrationActivity] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> None:
    """Wait for a metadata migration an interrupted deploy left running.

    The migrator outlives the SSH session that started it. Running a second one
    beside it, or removing its files, would fail or race it; waiting lets this
    deploy pick up the volumes it finished.

    A deliberate limit: a migrator of another client's live deploy looks the
    same, so it is waited for and that deploy's later stages then overlap this one.
    Concurrent deploys from two clients overlapped before too; add a device-side
    holder if telemetry shows two clients deploying one device.
    """
    probe = probe or probe_migration_activity
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    activity = probe(connection)
    if not activity.migrations:
        return
    callbacks.stage("wait_for_previous_migration")
    callbacks.message(WAITING_FOR_PREVIOUS_MIGRATION)
    phase = activity.phase
    started = last_change = monotonic()
    signature = activity.signature()
    last_progress = activity.progress
    report_migration_progress(callbacks, "wait_for_previous_migration", last_progress)
    failures = 0
    while activity.migrations:
        callbacks.stop_if_disconnected()
        if monotonic() - last_change > PREVIOUS_MIGRATION_STALL_SECONDS:
            callbacks.measurement("previous_migration_wait", waited_sec=round(monotonic() - started, 1),
                                  phase=phase, outcome="stalled")
            callbacks.debug(previous_migration_pids=[migration.pid for migration in activity.migrations])
            raise DeployDeviceError(PREVIOUS_MIGRATION_STALLED_MESSAGE, code=ErrorCode.PREVIOUS_MIGRATION_STALLED)
        sleep(PREVIOUS_MIGRATION_POLL_SECONDS)
        try:
            activity = probe(connection)
        except TransportError:
            failures += 1
            if failures >= PREVIOUS_MIGRATION_PROBE_ATTEMPTS:
                raise
            continue
        failures = 0
        phase = activity.phase or phase
        if activity.progress != last_progress:
            last_progress = activity.progress
            report_migration_progress(callbacks, "wait_for_previous_migration", last_progress)
        if activity.signature() != signature:
            signature = activity.signature()
            last_change = monotonic()
    callbacks.measurement("previous_migration_wait", waited_sec=round(monotonic() - started, 1),
                          phase=phase, outcome="finished")


def _require_chosen_volume(
    disk: PayloadDiskChoice, volumes: Sequence[MaStVolume], *, changed: bool = False,
) -> MaStVolume:
    """Stop when the volume picked is gone or another one took its name: a
    disk unplugged while the question was open, or an internal disk that came
    back and took a USB disk's dkN. Checked before anything on the device
    changes, and again (`changed`) once Samba is stopped, before the migration
    and the uploads write to the volume."""
    picked = disk.volume
    assert picked is not None  # only a dry run has none, and it installs nothing
    if any((volume.adisk_uuid, volume.volume_root) == (picked.adisk_uuid, picked.volume_root) for volume in volumes):
        return picked
    message, code = ((PAYLOAD_VOLUME_UNMOUNTED_MESSAGE, ErrorCode.DEPLOY_DISK_NOT_MOUNTED) if changed
                     else (CHOSEN_VOLUME_GONE_MESSAGE, ErrorCode.DEPLOY_DISK_CHANGED))
    raise DeployDeviceError(message, code=code, detail=f"{picked.volume_root} ({picked.name}) is not in the new list")


def upload_and_verify_deployment_payload(
    config: AppConfig,
    connection: SshConnection,
    prepared_plan: PreparedDeployPlan,
    runtime_config: DeployRuntimeConfig,
    *,
    callbacks: OperationCallbacks | None = None,
    on_pre_upload_action_done: Callable[[RemoteAction, int, int], None] | None = None,
    on_before_upload: Callable[[], None] | None = None,
    on_after_upload: Callable[[], None] | None = None,
    on_uploaded: Callable[[FileTransfer], None] | None = None,
    on_before_post_upload_actions: Callable[[], None] | None = None,
    on_before_verify: Callable[[], None] | None = None,
    on_before_flush: Callable[[], None] | None = None,
    on_verified: Callable[[PayloadVerificationResult], None] | None = None,
    run_remote_actions_func=None,
    upload_payload_func=None,
    verify_payload_home=None,
    flush_remote_writes=None,
    migrate_xattrs_func=None,
    probe_flash_capacity_func=None,
    read_volume_space_func=None,
) -> None:
    callbacks = callbacks or OperationCallbacks()
    # Each upload names its stage (deploy_upload_stage) when its first file
    # starts, unless that stage is already the current one, named by this
    # function (rc.local's enable_boot) or by an earlier file.
    named_stage: str | None = None
    reported = callbacks

    def name_stage(stage: str) -> None:
        nonlocal named_stage
        named_stage = stage
        reported.stage(stage)

    callbacks = replace(callbacks, set_stage=name_stage)
    if run_remote_actions_func is None:
        run_remote_actions_func = run_remote_actions
    if upload_payload_func is None:
        upload_payload_func = upload_deployment_payload
    flush_before_install = _flush_naming_what_holds_it_up(
        flush_remote_writes or flush_remote_filesystem_writes, SYNC_BEFORE_INSTALL_STUCK_DISK_PREFIX,
    )
    flush_remote_writes = _flush_naming_what_holds_it_up(
        flush_remote_writes or flush_remote_filesystem_writes, SYNC_STUCK_DISK_PREFIX,
    )
    if migrate_xattrs_func is None:
        migrate_xattrs_func = migrate_xattr_tdb_to_hfs
    if probe_flash_capacity_func is None:
        probe_flash_capacity_func = _probe_flash_capacity
    if read_volume_space_func is None:
        read_volume_space_func = read_volume_space_conn
    plan = prepared_plan.plan
    payload_home = prepared_plan.payload_home
    claims = prepared_plan.volume_claims
    # Before the inventory, so it sees what that migration left behind.
    wait_for_previous_migration(connection, callbacks=callbacks)
    callbacks.stage("inventory_legacy_metadata")
    skip_internal = prepared_plan.disk.leaves_internal_alone
    inventory = inventory_metadata(connection, plan, claims=claims, skip_internal=skip_internal)
    chosen_volume = _require_chosen_volume(prepared_plan.disk, inventory.volumes)
    internal = prepared_plan.disk.internal
    if skip_internal and internal is not None and internal.disk is not None and usable_partitions(internal.disk):
        callbacks.message(INTERNAL_METADATA_LEFT)
    callbacks.debug(legacy_tdb_paths=[item["path"] for item in inventory.candidates],
                    legacy_unavailable_roots=inventory.unavailable)
    # Kept and skipped paths are shown inside their shares, as a Mac sees them.
    internal_root = _effective_internal_root(config, runtime_config.internal_share_use_disk_root)

    def share_path(path: str) -> str:
        return _share_path(path, inventory.volumes, internal_root)

    def raise_migration_failure(
        phase: str, started: float, log: str | None, exc: BaseException, *, verdict: DeviceError | None = None,
    ) -> NoReturn:
        """Record and raise a phase's failure. `verdict`: its cause, when the
        caller already knows it."""
        elapsed = round(time.monotonic() - started, 3)
        stalled = isinstance(exc, MigrationStalledError)
        timed_out = is_ssh_timeout_error(exc)
        exit_status = exc.status if isinstance(exc, MigrationExitError) else None
        exit_signal = exc.signal if isinstance(exc, MigrationExitError) else None
        # The volumes this phase finished before failing.
        skipped = inventory.skipped.get(phase)
        diagnostic = (
            f"phase={phase} elapsed_seconds={elapsed} "
            f"stall_seconds={STALL_SECONDS} "
            f"stalled={str(stalled).lower()} timed_out={str(timed_out).lower()} "
            f"sources={len(inventory.sources)}\n"
            f"Migration log: {log or 'unavailable'}"
        )
        callbacks.measurement(
            "xattr_migration",
            phase=phase,
            duration_sec=elapsed,
            stall_sec=STALL_SECONDS,
            timeout_sec=NATIVE_TIMEOUT_SECONDS,
            stalled=stalled,
            timed_out=timed_out,
            log_path=log,
            result="failure",
            error_type=type(exc).__name__,
            exit_status=exit_status,
            exit_signal=exit_signal,
            **_skipped_measurement(skipped),
        )
        # A volume whose cleanup finished before the failure is saved as
        # complete and never walked again: this is the only time its skipped
        # entries can be shown.
        if phase == "cleanup" and skipped is not None:
            for line in _skipped_summaries(skipped, share_path):
                callbacks.message(line)
        callbacks.debug(**{f"xattr_migration_{phase}_failure": diagnostic,
                           f"xattr_migration_{phase}_error": str(exc)})
        if not isinstance(exc, Exception):
            # Ctrl-C: recorded like any failure, then left for the install
            # window, which reports an interrupted install.
            raise exc
        if isinstance(exc, SshCannotForkError):
            # Says nothing about the migration, which the window words too.
            raise exc
        found = verdict or coded_error_in(exc)
        if found is not None and found.code != ErrorCode.REMOTE_ERROR:
            # A cause one of the migration's reads found (a disk not
            # responding, ACPd broken), even while handling a timeout: its
            # guidance, not the migration's.
            raise found
        detail = f"{diagnostic}\n{exc}"
        if stalled:
            raise DeployDeviceError(
                XATTR_MIGRATION_STALLED_MESSAGE, code=ErrorCode.XATTR_MIGRATION_STALLED, detail=detail,
            ) from exc
        if timed_out:
            raise DeployDeviceError(
                XATTR_MIGRATION_TIMEOUT_MESSAGE, code=ErrorCode.XATTR_MIGRATION_TIMEOUT, detail=detail,
            ) from exc
        if isinstance(exc, MigrationExitError) and exc.connection_lost:
            raise DeployDeviceError(
                XATTR_MIGRATION_CONNECTION_LOST_MESSAGE, code=ErrorCode.XATTR_MIGRATION_CONNECTION_LOST, detail=detail,
            ) from exc
        if exit_signal is not None:
            raise DeployDeviceError(
                XATTR_MIGRATION_STOPPED_MESSAGE.format(signal=exit_signal), code=ErrorCode.XATTR_MIGRATION_STOPPED,
                detail=detail,
            ) from exc
        folder = unreadable_folder(connection, log) if isinstance(exc, MigrationExitError) and log else None
        if folder:
            shown = share_path(folder)
            callbacks.message(unreadable_folder_summary(shown))
            uninstall = uninstall_removes_sources(inventory)
            raise DeployDeviceError(
                XATTR_MIGRATION_UNREADABLE_FOLDER_MESSAGE.format(folder=shown),
                code=ErrorCode.XATTR_MIGRATION_UNREADABLE_FOLDER if uninstall else ErrorCode.XATTR_MIGRATION_UNREADABLE_FOLDER_REPAIR_ONLY,
                detail=detail,
            ) from exc
        raise DeployDeviceError(
            f"Native HFS metadata migration ({phase}) failed.", code=ErrorCode.XATTR_MIGRATION_FAILED, detail=detail,
        ) from exc

    def settle_migration_failure(phase: str, started: float, log: str | None, exc: BaseException) -> None:
        """What a failed phase does to the install. A migrator that cannot use
        the databases (set_aside_reason) has them set aside, and the install
        goes on: they leave the inventory, so neither a later phase nor the
        next install migrates them. A copy that failed while it read one
        database keeps the newer ones, and runs again with them. One whose
        records did not fit in memory together does without the oldest, whose
        values count least, and so on until they fit. Every other phase sets
        all of them aside, which loses nothing during cleanup, as copy
        finished with their values. Every other failure ends the install
        (raise_migration_failure), and so does a crash or a damaged database
        on a disk the kernel reported errors for, which says the disk is
        failing; memory running short says nothing about a disk."""
        reason = set_aside_reason(exc)
        if reason is None:
            raise_migration_failure(phase, started, log, exc)
        assert isinstance(exc, MigrationExitError)
        failed = None
        if phase == "copy":
            failed = (min(inventory.sources, key=source_rank) if reason == "insufficient_memory"
                      else source_being_read(inventory, exc))
        if reason != "insufficient_memory":
            # A walk reads every volume the inventory found, a damaged
            # database only its own.
            damaged = [item["path"] for item in (inventory.candidates if failed is None else [failed])]
            read = {
                volume.volume_root.rsplit("/", 1)[-1] for volume in inventory.volumes
                if volume.volume_root not in inventory.unavailable and (reason == "crashed" or any(
                    path.startswith(volume.volume_root + "/") for path in damaged))
            }
            if kernel_errors := _volumes_disk_errors(connection, read):
                raise_migration_failure(phase, started, log, exc, verdict=DiskFailingError(kernel_errors))
        callbacks.debug(**{f"xattr_migration_{phase}_skipped": str(exc)})
        try:
            kept = set_databases_aside(connection, plan, inventory, claims=claims, failed=failed)
        except BaseException as failure:
            raise_migration_failure(phase, started, log, failure)
        # The volumes this phase finished before it failed.
        skipped = inventory.skipped.get(phase)
        oversized = inventory.oversized.get(phase)
        if phase == "cleanup" and oversized is not None and oversized.tdb:
            oversized.database_outcome = "quarantined"
        callbacks.measurement(
            "xattr_migration",
            phase=phase,
            duration_sec=round(time.monotonic() - started, 3),
            stall_sec=STALL_SECONDS,
            timeout_sec=NATIVE_TIMEOUT_SECONDS,
            log_path=log,
            result="skipped",
            reason=reason,
            exit_status=exc.status,
            exit_signal=exc.signal,
            # The log's last lines: a measurement cuts a longer text at its end.
            log_tail=exc.detail[-MAX_STRING_FIELD_CHARS:],
            databases_kept=len(kept),
            databases_left=len(inventory.candidates),
            **({"records": exc.records, "need_kib": exc.need_kib, "available_kib": exc.available_kib}
               if isinstance(exc, MigrationMemoryError) else {}),
            **_oversized_measurement(oversized),
            **_skipped_measurement(skipped),
        )
        # No later deploy walks these volumes for this database again, so the
        # kept values and skipped entries of the finished ones show now.
        if phase == "cleanup":
            if oversized is not None and oversized.total:
                for line in _oversized_summaries(oversized, share_path, finished=False):
                    callbacks.message(line)
            if skipped is not None:
                for line in _skipped_summaries(skipped, share_path):
                    callbacks.message(line)
        if kept:
            # None: the migrator had already retired them when it failed.
            callbacks.message(
                migration_not_removed_summary(kept) if phase == "cleanup" else migration_not_converted_summary(kept))

    def run_xattr_migration_phase(phase: str) -> bool:
        """Whether the phase finished; False when it set databases aside."""
        callbacks.stage(f"migrate_xattrs_{phase}")
        callbacks.message(
            "Copying legacy Samba metadata into native HFS storage..."
            if phase == "copy"
            else "Verifying native HFS metadata and removing migrated legacy storage..."
        )
        migration_started = time.monotonic()
        migration_log = f"{plan.payload_dir}/logs/xattr-migration-{phase}.log"
        stage = f"migrate_xattrs_{phase}"
        try:
            with MigrationProgressPoller(
                connection, migration_log, lambda progress: report_migration_progress(callbacks, stage, progress)
            ):
                migration_result = migrate_xattrs_func(
                    connection,
                    plan,
                    phase=phase,
                    inventory=inventory,
                    claims=claims,
                )
        except BaseException as exc:
            settle_migration_failure(phase, migration_started, migration_log, exc)
            return False
        oversized = migration_result.oversized
        # Only cleanup's retirement drops verified rows from a lone database.
        dropped: dict[str, object] = (
            {"dropped_rows": migration_result.dropped_rows, "backup": migration_result.backup}
            if phase == "cleanup" else {}
        )
        callbacks.measurement(
            "xattr_migration",
            phase=phase,
            duration_sec=round(time.monotonic() - migration_started, 3),
            stall_sec=STALL_SECONDS,
            timeout_sec=NATIVE_TIMEOUT_SECONDS,
            log_path=migration_log,
            result="success",
            **_oversized_measurement(oversized),
            **_skipped_measurement(migration_result.skipped),
            **_memory_measurement(migration_result.memory),
            **dropped,
        )
        # Copy and cleanup find the same values; tell the user once, after
        # cleanup has verified the rest and retired (or kept) the database.
        if phase == "cleanup" and oversized is not None and oversized.total:
            for line in _oversized_summaries(oversized, share_path):
                callbacks.message(line)
        # Copy and cleanup walk the same tree, so cleanup's list is complete.
        if phase == "cleanup" and migration_result.skipped is not None:
            for line in _skipped_summaries(migration_result.skipped, share_path):
                callbacks.message(line)
        callbacks.debug(
            **{
                f"xattr_migration_{phase}": migration_result.output.strip(),
                f"xattr_migration_{phase}_unavailable_roots": list(migration_result.unavailable_roots),
            }
        )
        return True

    callbacks.stage("prepare_deployment_files")
    callbacks.update(upload_transport="ssh_pipe")
    flash_config_text = render_flash_runtime_config(
        config,
        payload_home,
        payload=payload_record(
            volume_uuid=chosen_volume.adisk_uuid, builtin=chosen_volume.builtin, smbd_path=plan.smbd_path,
            rsync_path=plan.rsync_path),
        telemetry_enabled=runtime_config.telemetry_enabled,
        rsync_enabled=runtime_config.rsync_enabled,
        debug_logging=runtime_config.debug_logging,
        internal_share_use_disk_root=runtime_config.internal_share_use_disk_root,
        smb_browse_compatibility=runtime_config.smb_browse_compatibility,
        mdns_advertise_afp=runtime_config.mdns_advertise_afp,
        any_protocol=runtime_config.any_protocol,
        require_smb_signing=runtime_config.require_smb_signing,
        require_smb_encryption=runtime_config.require_smb_encryption,
        disable_smb_encryption=runtime_config.disable_smb_encryption,
        fruit_metadata_netatalk=runtime_config.fruit_metadata_netatalk,
        vfs_aio_fork_enabled=runtime_config.vfs_aio_fork_enabled,
        ata_idle_seconds=runtime_config.ata_idle_seconds,
    )
    # What the device will run, whether saved or overridden for this deploy:
    # the CLI's option fields only show the flags that were passed.
    smb = effective_smb_security(
        config,
        any_protocol=runtime_config.any_protocol,
        require_smb_signing=runtime_config.require_smb_signing,
        require_smb_encryption=runtime_config.require_smb_encryption,
        disable_smb_encryption=runtime_config.disable_smb_encryption,
    )
    callbacks.update(
        effective_any_protocol=smb.any_protocol,
        effective_require_smb_signing=smb.require_smb_signing,
        effective_require_smb_encryption=smb.require_smb_encryption,
        effective_disable_smb_encryption=smb.disable_smb_encryption,
    )
    rsync_config_text = render_rsync_daemon_config()
    migration_helper_cleanup_safe = False
    with tempfile.TemporaryDirectory(prefix="tc-deploy-") as tmp, ExitStack() as boot_assets:
        upload_sources = _deployment_upload_sources(
            plan,
            flash_config_text,
            rsync_config_text,
            Path(tmp),
            boot_assets,
        )
        _check_payload_disk_capacity(connection, plan, upload_sources, inventory, callbacks, read_volume_space_func)
        # Closed once the boot hook is flushed: the install is complete, so a
        # Ctrl-C in the cleanup after it is a plain cancel, not an interrupted
        # install; file sharing then stays off until the device restarts.
        install_window = boot_assets.enter_context(ExitStack())
        install_window.enter_context(_install_window(connection, callbacks))
        callbacks.stage("pre_upload_actions")
        with _naming_device_write_errors(connection, callbacks), \
                stuck_stop_as(MANAGER_STOP_TIMEOUT_MESSAGE, callbacks=callbacks, error=DeployDeviceError):
            run_remote_actions_func(connection, plan.pre_upload_actions, on_action_done=on_pre_upload_action_done)
        # rc.local is gone before any metadata conversion or removal of the
        # historical runtime. The synchronous Flash mount already wrote the
        # removal; the sync also writes out the new payload directories.
        flush_before_install(connection)
        # A legacy writer could create its first TDB between the initial
        # inventory and shutdown. Probe again now that writers are stopped;
        # old configuration and payload software are still available.
        inventory = inventory_metadata(connection, plan, claims=claims, skip_internal=skip_internal)
        _require_chosen_volume(prepared_plan.disk, inventory.volumes, changed=True)
        callbacks.debug(legacy_tdb_paths=[item["path"] for item in inventory.candidates],
                        legacy_unavailable_roots=inventory.unavailable)

        if on_before_upload is not None:
            on_before_upload()
        active_upload: FileTransfer | None = None
        upload_starts: dict[str, float] = {}

        def record_uploading(transfer: FileTransfer) -> None:
            nonlocal active_upload
            active_upload = transfer
            upload_starts[transfer.source_id] = time.monotonic()
            if (stage := deploy_upload_stage(transfer)) != named_stage:
                callbacks.stage(stage)

        def record_uploaded(transfer: FileTransfer) -> None:
            nonlocal active_upload
            started = upload_starts.pop(transfer.source_id, None)
            source = upload_sources.get(transfer.source_id)
            callbacks.measurement(
                "upload",
                source_id=transfer.source_id,
                transport="ssh_pipe",
                destination_kind=_upload_destination_kind(transfer, plan),
                timeout_sec=_upload_timeout_sec(transfer, upload_sources),
                bytes=source.stat().st_size if source is not None and source.exists() else None,
                duration_sec=round(time.monotonic() - started, 3) if started is not None else None,
                result="success",
            )
            if active_upload == transfer:
                active_upload = None
            if on_uploaded is not None:
                on_uploaded(transfer)

        if inventory.candidates:
            migration_transfer = plan.migration_upload
            record_uploading(migration_transfer)
            try:
                migration_plan = replace(plan, uploads=[migration_transfer])
                migration_upload_kwargs: dict[str, object] = {
                    "connection": connection,
                    "source_resolver": upload_sources,
                    "claims": claims,
                }
                upload_payload_func(migration_plan, **migration_upload_kwargs)
            except BaseException as exc:
                # Ctrl-C included, as for the payload batch below.
                started = upload_starts.get(migration_transfer.source_id)
                callbacks.measurement(
                    "upload",
                    source_id=migration_transfer.source_id,
                    transport="ssh_pipe",
                    destination_kind=_upload_destination_kind(migration_transfer, plan),
                    timeout_sec=_upload_timeout_sec(migration_transfer, upload_sources),
                    duration_sec=round(time.monotonic() - started, 3) if started is not None else None,
                    result="failure",
                    error_type=type(exc).__name__,
                    **_upload_timeout_fields(exc),
                )
                if _payload_upload_timed_out(exc, migration_transfer, plan):
                    raise DeployDeviceError(PAYLOAD_UPLOAD_TIMEOUT_MESSAGE, code=ErrorCode.PAYLOAD_UPLOAD_TIMEOUT) from exc
                raise
            record_uploaded(migration_transfer)
            def remove_migration_helper() -> None:
                if not migration_helper_cleanup_safe:
                    return
                try:
                    run_remote_actions_func(connection, [RemovePathsAction((RAM_HELPER,))])
                except Exception as exc:
                    callbacks.debug(migration_helper_cleanup_error=str(exc))
            boot_assets.callback(remove_migration_helper)
            run_remote_actions_func(connection, [InstallPermissionsAction((RemotePermission(RAM_HELPER, "755"),))])
            # A turn either finishes the copy, ends the install, or sets at
            # least one database aside and copies again from the ones left.
            while inventory.candidates:
                callbacks.stage("inspect_migration_sources")
                inspection_started = time.monotonic()
                try:
                    inspect_sources(connection, inventory)
                except BaseException as exc:
                    settle_migration_failure("inspect", inspection_started, None, exc)
                    continue
                if run_xattr_migration_phase("copy"):
                    break
        else:
            callbacks.debug(xattr_migration="skipped reason=no_legacy_tdb")

        callbacks.stage("replace_software")
        # Flash files that already hold the new bytes are neither removed nor
        # written, so they need no flash space either.
        kept = _flash_files_holding_new_bytes(connection, [*plan.uploads, plan.config_upload], upload_sources)
        callbacks.debug(flash_files_kept=sorted(kept))
        plan = replace(
            plan,
            uploads=[transfer for transfer in plan.uploads if transfer.destination not in kept],
            replace_software_actions=[
                RemovePathsAction(tuple(path for path in action.paths if path not in kept))
                if isinstance(action, RemovePathsAction) else action
                for action in plan.replace_software_actions
            ],
        )
        config_uploads = [] if plan.config_upload.destination in kept else [plan.config_upload]
        with _naming_device_write_errors(connection, callbacks):
            run_remote_actions_func(connection, plan.replace_software_actions)
        # Apply the same explicit ownership list to other detected payloads
        # (DeploymentPlan.payload_removals), Samba's logs included. Their metadata,
        # receipts, other logs and quarantines stay intact.
        old_copy_errors: dict[str, str] = {}
        for directory in inventory.payload_dirs:
            if directory == plan.payload_dir:
                continue
            volume = next(v for v in inventory.volumes if directory.startswith(v.volume_root + "/"))

            def refused(_action: RemovePathsAction, error: str, directory: str = directory) -> None:
                old_copy_errors.setdefault(directory, error)

            try:
                run_remote_actions_func(connection, [
                    # The inventory claimed every volume it found a payload on.
                    EnsureVolumeMountedAction(
                        volume.volume_root, volume.device_path, plan.apple_mount_wait_seconds,
                        held=claims.holds(volume.volume_root),
                    ),
                    *plan.old_copy_removals(directory),
                ], on_refused=refused)
            except SshError as exc:
                # The device ran the mount and it failed. A subclass is the
                # connection's, or a command that hung: those stop the install.
                if type(exc) is not SshError:
                    raise
                old_copy_errors.setdefault(directory, str(exc))
            if directory in old_copy_errors:
                callbacks.message(old_copy_left_summary(volume.name or volume.volume_root))
        callbacks.update(other_copies_left=len(old_copy_errors))
        if old_copy_errors:
            callbacks.debug(other_copies_errors=old_copy_errors)
        callbacks.stage("check_flash_capacity")
        try:
            available_flash_bytes, required_flash_bytes = probe_flash_capacity_func(
                connection, [*plan.uploads, *config_uploads, plan.boot_upload], upload_sources
            )
        except (DeployDeviceError, SshCannotForkError):
            raise
        except Exception as exc:
            raise DeployDeviceError(FLASH_CAPACITY_UNREADABLE_MESSAGE, code=ErrorCode.FLASH_CAPACITY_PROBE_FAILED) from exc
        callbacks.debug(
            flash_available_bytes=available_flash_bytes,
            flash_required_bytes=required_flash_bytes,
        )
        if available_flash_bytes < required_flash_bytes:
            raise DeployDeviceError(
                "Not enough free space on /mnt/Flash after cleanup. Installation is incomplete.",
                code=ErrorCode.INSUFFICIENT_FLASH_SPACE,
                detail=f"Available {available_flash_bytes} bytes, need {required_flash_bytes} bytes.",
            )

        upload_batch_started = time.monotonic()
        upload_batch_result = "success"

        upload_kwargs: dict[str, object] = {
            "connection": connection,
            "source_resolver": upload_sources,
            "claims": claims,
            "on_uploaded": record_uploaded,
            "on_uploading": record_uploading,
        }
        try:
            upload_payload_func(plan, **upload_kwargs)
        except BaseException as exc:
            # Ctrl-C included: neither the batch nor the file in flight finished.
            upload_batch_result = "failure"
            if active_upload is not None:
                started = upload_starts.get(active_upload.source_id)
                callbacks.measurement(
                    "upload",
                    source_id=active_upload.source_id,
                    transport="ssh_pipe",
                    destination_kind=_upload_destination_kind(active_upload, plan),
                    timeout_sec=_upload_timeout_sec(active_upload, upload_sources),
                    duration_sec=round(time.monotonic() - started, 3) if started is not None else None,
                    result="failure",
                    error_type=type(exc).__name__,
                    **_upload_timeout_fields(exc),
                )
            if _payload_upload_timed_out(exc, active_upload, plan):
                raise DeployDeviceError(PAYLOAD_UPLOAD_TIMEOUT_MESSAGE, code=ErrorCode.PAYLOAD_UPLOAD_TIMEOUT) from exc
            if (write_error := _device_write_error(exc, connection, callbacks)) is not None:
                raise write_error from exc
            raise
        finally:
            callbacks.measurement(
                "upload_batch",
                file_count=len(plan.uploads),
                duration_sec=round(time.monotonic() - upload_batch_started, 3),
                result=upload_batch_result,
            )
        if on_after_upload is not None:
            on_after_upload()

        callbacks.stage("post_upload_actions")
        if on_before_post_upload_actions is not None:
            on_before_post_upload_actions()
        with _naming_device_write_errors(connection, callbacks):
            run_remote_actions_func(connection, plan.post_upload_actions)
        if on_before_verify is not None:
            on_before_verify()
        _verify_deployed_payload(
            callbacks,
            connection,
            payload_home,
            wait_seconds=plan.apple_mount_wait_seconds,
            claims=claims,
            verify_payload_home=verify_payload_home,
            on_verified=on_verified,
        )
        # The payload reaches the disk before the config and rc.local, which
        # the synchronous Flash mount makes durable as soon as they are
        # written: a restart in between must never boot a partial payload.
        callbacks.stage("flush_payload_upload")
        if on_before_flush is not None:
            on_before_flush()
        flush_remote_writes(connection)
        if inventory.candidates:
            run_xattr_migration_phase("cleanup")

        # The capacity check counted these files, but it estimates from df
        # with a small margin: a write here can still find the flash full.
        callbacks.stage("install_runtime_config")
        with _naming_device_write_errors(connection, callbacks):
            if config_uploads:
                upload_payload_func(
                    replace(plan, uploads=config_uploads),
                    **upload_kwargs,
                )
            # A kept config also gets its mode, like the kept software files.
            run_remote_actions_func(connection, [
                InstallPermissionsAction((RemotePermission(plan.config_upload.destination, "600"),)),
            ])
        callbacks.stage("enable_boot")
        with _naming_device_write_errors(connection, callbacks):
            upload_payload_func(
                replace(plan, uploads=[plan.boot_upload]),
                **upload_kwargs,
            )
            run_remote_actions_func(connection, [
                InstallPermissionsAction((RemotePermission(plan.boot_upload.destination, "755"),)),
            ])
        # Last write before the reboot. NetBSD 4's ACP restart can leave an
        # HFS volume unmounted uncleanly, so what was written must be on disk.
        callbacks.stage("flush_boot_hook")
        flush_remote_writes(connection)
        migration_helper_cleanup_safe = True
        install_window.close()


def complete_deployment_after_upload(
    connection: SshConnection,
    prepared_plan: PreparedDeployPlan,
    *,
    no_wait: bool,
    callbacks: OperationCallbacks | None = None,
    messages: DeployCompletionMessages | None = None,
    run_remote_actions_func=None,
    verify_runtime_func=None,
) -> DeployCompletionResult:
    callbacks = callbacks or OperationCallbacks()
    messages = messages or DeployCompletionMessages()
    if run_remote_actions_func is None:
        run_remote_actions_func = run_remote_actions
    if verify_runtime_func is None:
        verify_runtime_func = verify_managed_runtime_ready
    plan = prepared_plan.plan
    payload_context = prepared_plan.payload_context
    payload_family = payload_context.payload_family
    is_netbsd4 = payload_context.is_netbsd4
    startup_mode = payload_context.startup_mode

    if no_wait:
        if messages.reboot_request_message:
            callbacks.message(messages.reboot_request_message)
        reboot_device(connection.host, connection.password, wait=False, callbacks=callbacks, ssh=connection)
        return DeployCompletionResult(
            payload_dir=plan.payload_dir,
            payload_family=payload_family,
            is_netbsd4=is_netbsd4,
            rebooted=False,
            reboot_requested=True,
            waited=False,
            verified=False,
        )

    if messages.reboot_request_message:
        callbacks.message(messages.reboot_request_message)
    # A NetBSD 4 device without the firmware startup hook starts nothing at boot.
    activates_by_hand = startup_mode == DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE and not payload_context.rc_local_autostart
    connection = followed(connection, reboot_device(
        connection.host,
        connection.password,
        wait=True,
        callbacks=callbacks,
        no_down_message=DEPLOY_REBOOT_NO_DOWN_MESSAGE,
        up_timeout_message=DEPLOY_REBOOT_UP_TIMEOUT_MESSAGE,
        work_note=update_waits_note() if activates_by_hand else UPDATE_STARTS_NOTE,
        ssh=connection,
    ))

    if startup_mode == DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE:
        start_netbsd4_runtime_after_reboot(
            connection,
            plan.activation_actions,
            rc_local_autostart=payload_context.rc_local_autostart,
            callbacks=callbacks,
            messages=Netbsd4StartMessages(
                activation_message=messages.post_reboot_activation_message,
                autostart_message=messages.netbsd4_autostart_message,
                heading=messages.netbsd4_heading,
                failure_message=messages.netbsd4_failure,
            ),
            run_remote_actions_func=run_remote_actions_func,
            verify_runtime_func=verify_runtime_func,
        )
        return DeployCompletionResult(
            payload_dir=plan.payload_dir,
            payload_family=payload_family,
            is_netbsd4=True,
            rebooted=True,
            reboot_requested=True,
            waited=True,
            verified=True,
            message=NETBSD4_ACTIVATION_COMPLETED,
            summary=netbsd4_activation_summary(),
        )

    if messages.reboot_runtime_wait_message:
        callbacks.message(messages.reboot_runtime_wait_message)
    verify_runtime_func(
        connection,
        callbacks=callbacks,
        stage="verify_runtime_reboot",
        timeout_seconds=RUNTIME_REBOOT_WAIT_SECONDS,
        heading=messages.reboot_heading,
        failure_message=messages.reboot_failure,
    )
    return DeployCompletionResult(
        payload_dir=plan.payload_dir,
        payload_family=payload_family,
        is_netbsd4=is_netbsd4,
        rebooted=True,
        reboot_requested=True,
        waited=True,
        verified=True,
    )


def _render_flash_config_assignment(key: str, value: str | int) -> str:
    if isinstance(value, int):
        return f"{key}={value}"
    return f"{key}={shell_quote(value)}"


def payload_record(*, volume_uuid: str, builtin: bool, smbd_path: Path, rsync_path: Path) -> dict[str, str]:
    """The Flash config's lines about the payload this install writes: its
    volume, and the CRC-32 of each binary, which the manager copies to RAM at
    every boot. A copy that a failing disk would not let deploy delete never
    runs: the manager uses that volume, or, when none has its UUID, one on the
    same kind of disk with that smbd (build/native/samba/runtime.h,
    tc_payload_name). It takes the volume and both CRC-32s, or none."""
    return {
        PAYLOAD_VOLUME_KEY: volume_uuid,
        PAYLOAD_DISK_KEY: "internal" if builtin else "usb",
        "TC_SMBD_CRC32": f"{zlib.crc32(smbd_path.read_bytes()):08x}",
        "TC_RSYNC_CRC32": f"{zlib.crc32(rsync_path.read_bytes()):08x}",
    }


def render_flash_runtime_config(
    config: AppConfig,
    payload_home: PayloadHome,
    *,
    payload: Mapping[str, str],
    telemetry_enabled: bool = True,
    rsync_enabled: bool = False,
    debug_logging: bool | None = None,
    internal_share_use_disk_root: bool | None = None,
    smb_browse_compatibility: bool | None = None,
    mdns_advertise_afp: bool | None = None,
    any_protocol: bool | None = None,
    require_smb_signing: bool | None = None,
    require_smb_encryption: bool | None = None,
    disable_smb_encryption: bool | None = None,
    fruit_metadata_netatalk: bool | None = None,
    vfs_aio_fork_enabled: bool | None = None,
    ata_idle_seconds: str | int | None = None,
    diskd_use_volume_attempts: int = DEFAULT_DISKD_USE_VOLUME_ATTEMPTS,
) -> str:
    """The device's /mnt/Flash/tcapsulesmb.conf. Each managed setting is the
    one passed, else the .env's (managed_flash_values, which doctor compares
    with the device's copy)."""
    managed = managed_flash_values(config, ManagedSettings(
        debug_logging=debug_logging,
        internal_share_use_disk_root=internal_share_use_disk_root,
        smb_browse_compatibility=smb_browse_compatibility,
        mdns_advertise_afp=mdns_advertise_afp,
        any_protocol=any_protocol,
        require_smb_signing=require_smb_signing,
        require_smb_encryption=require_smb_encryption,
        disable_smb_encryption=disable_smb_encryption,
        fruit_metadata_netatalk=fruit_metadata_netatalk,
        vfs_aio_fork_enabled=vfs_aio_fork_enabled,
        ata_idle_seconds=ata_idle_seconds,
        rsync_enabled=rsync_enabled,
    ))
    values: list[tuple[str, str | int]] = [
        ("TC_DEPLOY_RELEASE_TAG", RELEASE_TAG),
        ("TC_DEPLOY_CLI_VERSION_CODE", CLI_VERSION_CODE),
        *payload.items(),
        ("TELEMETRY", "true" if telemetry_enabled else "false"),
        *((key, managed[key]) for key in (
            "INTERNAL_SHARE_USE_DISK_ROOT",
            "SMB_BROWSE_COMPATIBILITY",
            "MDNS_ADVERTISE_AFP",
            "ANY_PROTOCOL",
            "REQUIRE_SMB_SIGNING",
            "REQUIRE_SMB_ENCRYPTION",
            "DISABLE_SMB_ENCRYPTION",
            "FRUIT_METADATA_NETATALK",
            "VFS_AIO_FORK_ENABLED",
        )),
        ("DISKD_USE_VOLUME_ATTEMPTS", diskd_use_volume_attempts),
        ("ATA_IDLE_SECONDS", managed["ATA_IDLE_SECONDS"]),
        ("RSYNC_ENABLED", managed["RSYNC_ENABLED"]),
        ("SMBD_DEBUG_LOGGING", managed["SMBD_DEBUG_LOGGING"]),
        ("MDNS_DEBUG_LOGGING", managed["MDNS_DEBUG_LOGGING"]),
    ]
    return "\n".join(_render_flash_config_assignment(key, value) for key, value in values) + "\n"


def render_rsync_daemon_config() -> str:
    # The daemon's global settings. The manager adds one module for each SMB
    # share when it stages rsync: the share's name and folder, the chroot, and
    # the rules that keep clients inside it (build/native/samba/staging.c).
    # timeout: a connection that sends nothing for 10 minutes ends, so an idle
    # client does not keep a process; the device has about 84. reverse lookup:
    # the log names client addresses without a DNS query per connection, which
    # an IPv6 address seldom answers; nothing here allows hosts by name.
    # refuse options = suffix: rsync never checks a backup's name against the
    # modules' exclude rules, so -b --suffix=4 on a file named .samba would
    # make a .samba4 file the rules then hide for good. -b keeps its ~.
    return (
        "port = 873\n"
        "log file = /mnt/Memory/samba4/var/rsync.log\n"
        "uid = root\n"
        "gid = wheel\n"
        "read only = false\n"
        "list = true\n"
        "timeout = 600\n"
        "reverse lookup = no\n"
        "refuse options = suffix\n"
    )
