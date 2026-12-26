"""The codes the helper's errors carry.

The app chooses its guidance for a failure by its code (app/recovery.py has an
entry for each), and telemetry counts failures by code instead of by the wording
of their messages. A code travels as its string value; every raise site names a
member, so a misspelled code fails where it is raised instead of reaching the
app as one it has no guidance for.
"""
from __future__ import annotations

from collections.abc import Iterator
from enum import Enum


class ErrorCode(str, Enum):
    # Formats as its value everywhere (f-strings, str(), JSON), as Python
    # 3.11's StrEnum does; plain str mixins print "ErrorCode.X" from 3.12.
    def __str__(self) -> str:
        return self.value

    def __format__(self, format_spec: str) -> str:
        return self.value.__format__(format_spec)

    # The app and its helper disagree about the request.
    INVALID_REQUEST = "invalid_request"
    UNKNOWN_OPERATION = "unknown_operation"
    UNKNOWN_PARAM = "unknown_param"
    VALIDATION_FAILED = "validation_failed"
    CONFIG_ERROR = "config_error"
    CONFIRMATION_REQUIRED = "confirmation_required"
    CANCELLED = "cancelled"
    # The app closed its connection to the helper; only telemetry records it.
    CLIENT_DISCONNECTED = "client_disconnected"

    # Generic: something failed, with nothing more specific known.
    OPERATION_FAILED = "operation_failed"
    REMOTE_ERROR = "remote_error"

    # Reaching the device.
    AUTH_FAILED = "auth_failed"
    # SSH rejects the saved password while the device's AirPort service
    # accepts it (services.runtime.probe_failure_error): the device has not
    # applied its current settings, as after settings it lost or never
    # finished saving. A restart applies them.
    SSH_PASSWORD_NOT_APPLIED = "ssh_password_not_applied"
    DEVICE_UNREACHABLE = "device_unreachable"
    # Nothing answers at the device's address while this computer is on the
    # network it last reached the device on (checks.connection):
    # the device is off, unplugged, or stuck.
    DEVICE_SILENT = "device_silent"
    DEVICE_OFF_NETWORK = "device_off_network"
    # This computer has no network connection at all
    # (checks.connection.Verdict.OFFLINE).
    CLIENT_OFFLINE = "client_offline"
    DEVICE_IDENTITY_MISMATCH = "device_identity_mismatch"
    # Text typed as an address that is none is taken as the device's name
    # (services.configure_target): no single AirPort on this computer's
    # networks has that name, or the search did not finish.
    DEVICE_NAME_NOT_FOUND = "device_name_not_found"
    DEVICE_NAME_SEARCH_FAILED = "device_name_search_failed"
    # The device chosen or named advertised only link-local addresses, and
    # none answered from this computer.
    DEVICE_LINK_LOCAL_ONLY = "device_link_local_only"
    # Configure found an AirPort the app has saved and stopped before writing
    # a config for it: the app sets that saved device up instead.
    DEVICE_ALREADY_SAVED = "device_already_saved"
    DEVICE_PROBE_FAILED = "device_probe_failed"
    ACP_UNREACHABLE = "acp_unreachable"
    ACP_CONNECTION_LOST = "acp_connection_lost"
    ACP_STOPPED_ANSWERING = "acp_stopped_answering"
    ACP_NO_ROUTE = "acp_no_route"
    LINK_LOCAL_INTERFACE_GONE = "link_local_interface_gone"
    ACPD_BROKEN = "acpd_broken"
    ACPD_QUIT = "acpd_quit"
    # Neither this computer's ACP read nor one through SSH answered: a slow
    # link or ACPd's network listener (device.acpd's network_silent).
    ACPD_NETWORK_SILENT = "acpd_network_silent"
    # ACPd's network listener waited for a DHCPv6 release that neither ended
    # nor could be stopped (device.acpd's release_held).
    ACPD_RELEASE_HELD = "acpd_release_held"
    LOCAL_NETWORK_FILTERED = "local_network_filtered"
    LOCAL_NETWORK_PERMISSION_DENIED = "local_network_permission_denied"
    DISCOVERY_TIMEOUT_TOO_SHORT = "discovery_timeout_too_short"
    SSH_CLIENT_FAILED = "ssh_client_failed"
    SSH_COMPATIBILITY_FAILED = "ssh_compatibility_failed"
    SSH_TRANSPORT_FAILED = "ssh_transport_failed"
    SSH_DISABLED = "ssh_disabled"
    # ACP answers and SSH answers nobody, so it may be off, or on and slow
    # (checks.connection.Verdict.SSH_SILENT).
    SSH_NOT_ANSWERING = "ssh_not_answering"
    # configure turns it into another code before the app sees it.
    SSH_UNREACHABLE = "ssh_unreachable"
    SSH_ENABLE_TIMEOUT = "ssh_enable_timeout"
    SSH_CLOSED_AFTER_RESTART = "ssh_closed_after_restart"
    SSH_STILL_ENABLED = "ssh_still_enabled"
    # SSH opened after the restart that turns it on, but the device then did
    # not answer its first checks in time (services.configure).
    SSH_ENABLED_NOT_CHECKED = "ssh_enabled_not_checked"
    # The command that turns SSH off was cut short, so it may have been taken
    # (services.set_ssh).
    SSH_DISABLE_UNCONFIRMED = "ssh_disable_unconfirmed"
    UNSUPPORTED_DEVICE = "unsupported_device"

    # Restarting the device.
    REBOOT_NOT_STARTED = "reboot_not_started"
    # The uptime read just before the request did not answer, so no restart
    # was requested (services.reboot).
    REBOOT_NOT_REQUESTED = "reboot_not_requested"
    REBOOT_NOT_FINISHED = "reboot_not_finished"
    # This Mac left the device's network during the restart wait and never
    # came back to it (services.reboot): whether the device restarted is unknown.
    CLIENT_LEFT_NETWORK = "client_left_network"
    RESTART_NOT_CHECKED = "restart_not_checked"
    CHECK_INTERRUPTED = "check_interrupted"
    # The device stayed silent through the restart wait while this computer
    # stayed on its network (services.reboot): the device may have stopped
    # partway through the restart, which only unplugging it ends.
    RESTART_STUCK = "restart_stuck"
    # A restart TimeCapsuleSMB asked for, often by another command, is under
    # way: the command stopped before doing anything.
    DEVICE_RESTARTING = "device_restarting"

    # The installed runtime.
    RUNTIME_NOT_INSTALLED = "runtime_not_installed"
    RUNTIME_OUTDATED = "runtime_outdated"
    RUNTIME_NOT_RESTARTED = "runtime_not_restarted"
    # After a restart every service check that did not pass timed out: the
    # services' state is unknown (services.runtime_verification).
    RUNTIME_NOT_ANSWERED = "runtime_not_answered"
    CLIENT_OUTDATED = "client_outdated"
    PAYLOAD_MISSING_FROM_DISK = "payload_missing_from_disk"
    PAYLOAD_DAMAGED_ON_DISK = "payload_damaged_on_disk"
    PAYLOAD_UNREADABLE_ON_DISK = "payload_unreadable_on_disk"
    RSYNC_MISSING_FROM_DISK = "rsync_missing_from_disk"
    RSYNC_DAMAGED_ON_DISK = "rsync_damaged_on_disk"
    RSYNC_UNREADABLE_ON_DISK = "rsync_unreadable_on_disk"
    RSYNC_NOT_RUNNING = "rsync_not_running"

    # The disk.
    DISK_FAILING = "disk_failing"
    DISK_NOT_RESPONDING = "disk_not_responding"
    DISKD_RESTART_NEEDED = "diskd_restart_needed"
    DISKD_HANDOFF_PENDING = "diskd_handoff_pending"
    # Apple's diskd asleep on netio for good (device.diskd.stuck_diskd).
    DISKD_STUCK = "diskd_stuck"
    DISK_CHECK_NOT_RESPONDING = "disk_check_not_responding"
    # Every process holding up the disk waits for kernel memory, not on the
    # disk (device.held_up.HeldUp).
    KERNEL_MEMORY_LOW = "kernel_memory_low"
    # sh on the device could not start a process, as when its process table is
    # full: from its process list (HeldUp), or from the command that failed
    # (transport.errors.SshCannotForkError).
    DEVICE_CANNOT_START_PROGRAMS = "device_cannot_start_programs"
    DISK_WRITE_TEST_UNRESPONSIVE = "disk_write_test_unresponsive"
    FSCK_ALREADY_RUNNING = "fsck_already_running"
    # Apple's diskd is formatting a disk (processes.is_disk_format), at the
    # preflight every command that restarts the device shares.
    DISK_FORMAT_RUNNING = "disk_format_running"
    FSCK_SESSION_DROPPED = "fsck_session_dropped"
    FSCK_VOLUME_NOT_UNMOUNTED = "fsck_volume_not_unmounted"
    # A Seagate internal disk running from its ROM (storage.seagate_disk_failed).
    DISK_SEAGATE_FAILED = "disk_seagate_failed"
    # The internal disk's SMART check says that it is failing, and the device
    # cannot use it (device.disk_state's outcome "failing").
    INTERNAL_DISK_FAILING = "internal_disk_failing"
    # Any other internal disk reporting under 15 GB (storage.disk_size_misreported).
    DISK_SIZE_MISREPORTED = "disk_size_misreported"
    WIPE_DISK_RESTART_NEEDED = "wipe_disk_restart_needed"
    WIPE_DISK_ERASE_RUNNING = "wipe_disk_erase_running"
    WIPE_DISK_JOB_RUNNING = "wipe_disk_job_running"
    WIPE_DISK_OTHER_DISK = "wipe_disk_other_disk"
    # ACPd runs, but acp gave no list of disks (storage.disks_unreadable_error):
    # nothing is known about them, which is not the same as listing none.
    DISKS_UNREADABLE = "disks_unreadable"
    # The device has no internal disk to wipe, as an AirPort Extreme
    # (services.wipe_disk.no_internal_disk_error): a USB disk is erased on a Mac.
    WIPE_DISK_NO_INTERNAL_DISK = "wipe_disk_no_internal_disk"
    # A Time Capsule, or a device whose model could not be read, that lists no
    # internal disk: the kernel looks for it only while it starts.
    WIPE_DISK_NOT_DETECTED = "wipe_disk_not_detected"
    WIPE_DISK_BUSY = "wipe_disk_busy"
    WIPE_DISK_CHANGED = "wipe_disk_changed"
    WIPE_DISK_ERASE_FAILED = "wipe_disk_erase_failed"
    # The zeroing never reported its end (the SSH deadline ran out, or its
    # output stopped short): the disk may be failing, but nothing proves it.
    WIPE_DISK_NO_RESPONSE = "wipe_disk_no_response"
    # The SSH connection dropped before the zeroing reported its end.
    WIPE_DISK_CONNECTION_LOST = "wipe_disk_connection_lost"
    # The kernel's disk list did not come back, so other disks could not be
    # checked; nothing was changed.
    WIPE_DISK_CHECK_UNANSWERED = "wipe_disk_check_unanswered"
    # After the restart, MaSt did not answer, so the new volume is
    # unconfirmed, not gone.
    WIPE_DISK_UNCONFIRMED = "wipe_disk_unconfirmed"
    # After the restart, MaSt answered without the internal disk at all, which
    # says nothing of the new volume.
    WIPE_DISK_MISSING_AFTER_RESTART = "wipe_disk_missing_after_restart"

    # Installing.
    DEPLOY_NO_DISK_DETECTED = "deploy_no_disk_detected"
    # A Time Capsule that lists only a USB disk the install cannot use.
    DEPLOY_INTERNAL_DISK_NOT_DETECTED = "deploy_internal_disk_not_detected"
    # disks_unreadable after the install stopped Samba and removed the boot
    # hook (services.deploy._install_window).
    DEPLOY_DISKS_UNREADABLE = "deploy_disks_unreadable"
    # device_cannot_start_programs at the same point.
    DEPLOY_CANNOT_START_PROGRAMS = "deploy_cannot_start_programs"
    DEPLOY_NO_USB_DISK_DETECTED = "deploy_no_usb_disk_detected"
    DEPLOY_NO_HFS_PARTITION = "deploy_no_hfs_partition"
    # The device lists the disk but could not read it: the firmware
    # disconnected it, or its partition table did not read. Nothing is known
    # about what it holds, so the card offers no erase.
    DEPLOY_DISK_NOT_USABLE = "deploy_disk_not_usable"
    # A volume exists only until the next restart (AirPort Utility's erase
    # formatted it on a partition table Apple's gpt rejected), and the command
    # would restart the device.
    DISK_VOLUMES_IN_MEMORY = "disk_volumes_in_memory"
    USB_DISK_VOLUMES_IN_MEMORY = "usb_disk_volumes_in_memory"
    DEPLOY_DISK_NOT_WRITABLE = "deploy_disk_not_writable"
    # Every volume the install could use is mounted read-only or worse, found
    # before anything was stopped (services.deploy.select_deploy_payload_home).
    DEPLOY_DISK_READ_ONLY = "deploy_disk_read_only"
    # The payload volume has no room for the install, found before anything
    # was stopped (services.deploy._check_payload_disk_capacity).
    DEPLOY_DISK_FULL = "deploy_disk_full"
    # A write of the install ran out of space on the payload volume, after
    # Samba was stopped (services.deploy._device_write_error).
    DEPLOY_DISK_FILLED_UP = "deploy_disk_filled_up"
    # A write of the install got an input/output error from an HFS disk, with
    # no kernel disk errors found this boot (services.deploy).
    DEPLOY_DISK_IO_ERROR = "deploy_disk_io_error"
    # A mounted HFS volume refused the install: mkdir could not create its
    # folder, or the volume is read-only (services.deploy).
    DEPLOY_DISK_REFUSED_FOLDER = "deploy_disk_refused_folder"
    DEPLOY_DISK_NOT_CONFIRMED = "deploy_disk_not_confirmed"
    DEPLOY_DISK_NOT_MOUNTED = "deploy_disk_not_mounted"
    # The disk picked for the install was not in the list read again just
    # before the first change (services.deploy).
    DEPLOY_DISK_CHANGED = "deploy_disk_changed"
    FLASH_CAPACITY_PROBE_FAILED = "flash_capacity_probe_failed"
    INSUFFICIENT_FLASH_SPACE = "insufficient_flash_space"
    # The device's own flash answered a write of the startup files with an
    # error, after Samba was stopped (services.deploy._device_write_error).
    # The FLASH_ codes further down are about its firmware banks instead.
    FLASH_WRITE_FAILED = "flash_write_failed"
    MANAGER_STOP_TIMEOUT = "manager_stop_timeout"
    PAYLOAD_UPLOAD_TIMEOUT = "payload_upload_timeout"
    # The device reaches its network over Wi-Fi (processes.wifi_client) and
    # timed out on a read or an upload.
    WIFI_LINK_SLOW = "wifi_link_slow"
    INSTALL_INTERRUPTED = "install_interrupted"
    PREVIOUS_MIGRATION_STALLED = "previous_migration_stalled"
    XATTR_MIGRATION_TIMEOUT = "xattr_migration_timeout"
    XATTR_MIGRATION_STALLED = "xattr_migration_stalled"
    XATTR_MIGRATION_STOPPED = "xattr_migration_stopped"
    XATTR_MIGRATION_CONNECTION_LOST = "xattr_migration_connection_lost"
    XATTR_MIGRATION_UNREADABLE_FOLDER = "xattr_migration_unreadable_folder"
    XATTR_MIGRATION_UNREADABLE_FOLDER_REPAIR_ONLY = "xattr_migration_unreadable_folder_repair_only"
    XATTR_MIGRATION_FAILED = "xattr_migration_failed"

    # Flash firmware.
    SECONDARY_BANK_INVALID = "secondary_bank_invalid"
    SECONDARY_BANK_READ_MISMATCH = "secondary_bank_read_mismatch"
    # The secondary is not a valid backup, and restore cannot rewrite it on this
    # model: its flash driver was not checked for the write, or its banks are
    # not the size checked.
    FLASH_SECONDARY_REFRESH_UNSUPPORTED = "flash_secondary_refresh_unsupported"
    FLASH_PATCH_REFUSED = "flash_patch_refused"
    # The live bank no longer matches the saved backup a write was planned from.
    FLASH_BACKUP_OUTDATED = "flash_backup_outdated"
    # The primary fails the bootloader's checksum: the device starts the secondary.
    FLASH_PRIMARY_DAMAGED = "flash_primary_damaged"
    # Neither bank passes its checksum: the device may not start again.
    FLASH_NO_BOOTABLE_BANK = "flash_no_bootable_bank"
    # Reads of a firmware bank disagree, so which bank the device starts is not known.
    FLASH_READS_DISAGREE = "flash_reads_disagree"
    # The bank is not the one build or file the user named.
    FLASH_FIRMWARE_NOT_SELECTED = "flash_firmware_not_selected"
    # Some of Apple's firmware for the model could not be downloaded.
    FLASH_FIRMWARE_UNCHECKED = "flash_firmware_unchecked"
    # No known key decrypts some of Apple's firmware for the model.
    FLASH_FIRMWARE_KEY_MISSING = "flash_firmware_key_missing"
    # A build, or the firmware file given, is not usable firmware for the model.
    FLASH_FIRMWARE_UNUSABLE = "flash_firmware_unusable"
    # Firmware for the model that this device cannot take: it runs another
    # kernel, its boot script is not Apple's, or it does not fit a bank.
    FLASH_FIRMWARE_INCOMPATIBLE = "flash_firmware_incompatible"
    # Apple's catalog lists no build of the version named for the model.
    FLASH_FIRMWARE_VERSION_UNLISTED = "flash_firmware_version_unlisted"
    # A bank passes its checksum but holds firmware this program cannot read.
    FLASH_BANK_UNREADABLE = "flash_bank_unreadable"
    # A write was sent, and reading back the primary (or ACPd's checksum of
    # it) did not show what was expected: the primary may have changed.
    FLASH_WRITE_NOT_VERIFIED = "flash_write_not_verified"
    # The secondary rewrite was sent and could not be confirmed; the primary
    # was not written.
    FLASH_SECONDARY_WRITE_NOT_VERIFIED = "flash_secondary_write_not_verified"
    # The primary has the boot hook, and the build it was patched from is not in Apple's catalog.
    FLASH_PATCHED_FIRMWARE_NOT_PUBLISHED = "flash_patched_firmware_not_published"
    # The primary's boot script is neither Apple's nor the boot hook, and it matches no catalog build.
    FLASH_RESTORE_UNRECOGNIZED = "flash_restore_unrecognized"


# Codes that only say something failed, so their guidance cannot be specific.
GENERIC_CODES = frozenset({ErrorCode.OPERATION_FAILED, ErrorCode.REMOTE_ERROR})


class CodedError(Exception):
    """An error that names its cause with an ErrorCode.

    `message` says what happened and why, and never what to do: the app and the
    CLI each take the next steps for the code from app/recovery.py, in their own
    words. `detail` holds the facts of this failure (an address, a file, an exit
    status), or None. The error reads as both, each on its line, wherever its
    text is shown whole: the CLI, the app's English details, telemetry.
    A wrapper that names its step before the cause ("Failed to enable SSH via
    ACP: <cause>") keeps that form: the telemetry dashboard sorts failures by
    such prefixes, whitespace collapsed.

    A subclass may set `code` for every instance; None means the error names no
    cause, and whoever reports it chooses the generic code that fits.
    """

    code: ErrorCode | None = None
    # False where the failure may be this computer's own, so the steps shown
    # for `code` must not suggest unplugging the device.
    unplug_may_help: bool = True

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail
        if code is not None:
            # A code passed on from another error arrives as its string.
            self.code = ErrorCode(code)

    def __str__(self) -> str:
        return f"{self.message}\n{self.detail}" if self.detail else self.message


def exception_chain(exc: BaseException | None) -> Iterator[BaseException]:
    """The error, then each error it was raised from or while handling, as
    Python's traceback walks them: `raise ... from None` ends the chain."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        yield exc
        seen.add(id(exc))
        if exc.__cause__ is not None:
            exc = exc.__cause__
        elif exc.__suppress_context__:
            exc = None
        else:
            exc = exc.__context__


def unplug_may_help(exc: BaseException | None) -> bool:
    """CodedError.unplug_may_help for the error and its chain of causes."""
    return all(getattr(error, "unplug_may_help", True) for error in exception_chain(exc))


def about_usb_disk(exc: BaseException | None) -> bool:
    """Whether the error or one in its chain of causes is known to be about a
    USB disk (services.deploy.DeployDeviceError.disk), which Wipe Internal
    Disk does not take."""
    return any(getattr(error, "disk", None) == "usb" for error in exception_chain(exc))


def coded_error_in(exc: BaseException | None) -> CodedError | None:
    """The error itself or the first in its chain of causes that names a code,
    as when a command turned it into a SystemExit."""
    return next(
        (error for error in exception_chain(exc) if isinstance(error, CodedError) and error.code is not None),
        None,
    )
