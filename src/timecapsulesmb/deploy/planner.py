from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.deploy.commands import (
    EnsureVolumeMountedAction,
    InstallPermissionsAction,
    PrepareDirsAction,
    RemovePathsAction,
    RemoteAction,
    RemotePermission,
    RemoteSymlink,
    RunScriptAction,
    StopIdleJobsAction,
    WaitForIdleJobsAction,
    managed_stop_actions,
)
from timecapsulesmb.device.storage import PayloadHome


DeploymentStartupMode = Literal["reboot_then_verify", "reboot_then_activate"]

BINARY_SMBD_SOURCE = "binary:smbd"
BINARY_XATTR_MIGRATOR_SOURCE = "binary:xattr-migrator"
BINARY_SERVICE_SOURCE = "binary:service"
BINARY_RSYNC_SOURCE = "binary:rsync"
PACKAGED_RC_LOCAL_SOURCE = "packaged:rc.local"
PACKAGED_DFREE_SH_SOURCE = "packaged:dfree.sh"
PACKAGED_BOOT_SOURCE = "packaged:boot.sh"
GENERATED_FLASH_CONFIG_SOURCE = "generated:tcapsulesmb.conf"
GENERATED_RSYNC_CONFIG_SOURCE = "generated:rsyncd.conf"
GENERATED_PAYLOAD_CHECKSUMS_SOURCE = "generated:checksums"
DEFAULT_APPLE_MOUNT_WAIT_SECONDS = 30
DEFAULT_DISKD_USE_VOLUME_ATTEMPTS = 2
PAYLOAD_BINARY_UPLOAD_TIMEOUT_SECONDS = 180
XATTR_MIGRATOR_UPLOAD_TIMEOUT_SECONDS = 180
FLASH_TEXT_UPLOAD_TIMEOUT_SECONDS = 120
DEPLOY_STARTUP_REBOOT_THEN_VERIFY: DeploymentStartupMode = "reboot_then_verify"
DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE: DeploymentStartupMode = "reboot_then_activate"


@dataclass(frozen=True)
class FileTransfer:
    source_id: str
    destination: str
    timeout_seconds: int | None
    description: str


@dataclass(frozen=True)
class PlannedCheck:
    id: str
    description: str


@dataclass(frozen=True)
class DeploymentPlan:
    host: str
    volume_root: str
    device_path: str
    payload_dir: str
    disk_key: str
    smbd_path: Path
    xattr_migrator_path: Path
    rsync_path: Path
    service_path: Path
    rsync_enabled: bool
    flash_targets: dict[str, str]
    payload_targets: dict[str, str]
    private_dir: str
    remote_directories: list[str]
    legacy_symlinks: list[RemoteSymlink]
    permissions: list[RemotePermission]
    migration_upload: FileTransfer
    uploads: list[FileTransfer]
    pre_upload_actions: list[RemoteAction]
    replace_software_actions: list[RemoteAction]
    config_upload: FileTransfer
    post_upload_actions: list[RemoteAction]
    boot_upload: FileTransfer
    startup_mode: DeploymentStartupMode
    activation_actions: list[RemoteAction]
    reboot_required: bool
    wait_after_reboot: bool
    post_deploy_checks: list[PlannedCheck]
    apple_mount_wait_seconds: int

    def payload_removals(self, directory: str) -> list[RemovePathsAction]:
        """What deploy deletes from a payload folder before it uploads: the
        plan's own removals under its payload folder, mapped onto
        `directory`. Software comes first, so its removal never waits behind
        a slow log's."""
        prefix = self.payload_dir + "/"
        removals = []
        for action in (*self.replace_software_actions, *self.pre_upload_actions):
            if not isinstance(action, RemovePathsAction):
                continue
            paths = tuple(directory + path[len(self.payload_dir):] for path in action.paths if path.startswith(prefix))
            if paths:
                removals.append(RemovePathsAction(paths, action.best_effort))
        return removals


@dataclass(frozen=True)
class ActivationPlan:
    actions: list[RemoteAction]
    post_activation_checks: list[PlannedCheck]


@dataclass(frozen=True)
class UninstallPlan:
    host: str
    volume_roots: list[str]
    payload_dirs: list[str]
    flash_targets: dict[str, str]
    verify_absent_targets: list[str]
    remote_actions: list[RemoteAction]
    reboot_required: bool
    wait_after_reboot: bool
    post_uninstall_checks: list[PlannedCheck]
    # What the removal could not reach, for the app's result
    # (services.maintenance.prepare_uninstall).
    unreached: tuple[Summary, ...] = ()
    # Each volume's name, by its root; the root itself for one without a name.
    disk_names: dict[str, str] = field(default_factory=dict)
    # Set by the removal: the payload folders a disk refused to delete, such
    # as a failing one. They hold nothing that starts, so the uninstall goes on
    # and the check after the restart does not look for them.
    refused_dirs: list[str] = field(default_factory=list)

    @property
    def refused_disks(self) -> tuple[str, ...]:
        return tuple(self.disk_names.get(root, root) for root, payload_dir in zip(self.volume_roots, self.payload_dirs)
                     if payload_dir in self.refused_dirs)


RUNTIME_ACTIVATION_CHECKS = [
    PlannedCheck("managed_runtime_smbd_binary_present", "managed runtime smbd binary is present"),
    PlannedCheck("managed_runtime_smb_conf_present", "managed runtime smb.conf is present"),
    PlannedCheck("active_smb_conf_passdb_ram", "active smb.conf passdb backend uses RAM smbpasswd"),
    PlannedCheck("active_smb_conf_username_map_ram", "active smb.conf username map uses RAM username.map"),
    PlannedCheck("active_smb_conf_xattr_tdb_persistent", "active smb.conf xattr_tdb:file is persistent disk storage"),
    PlannedCheck("managed_share_volumes_mounted", "all managed share volumes are mounted"),
    PlannedCheck("managed_runtime_manager_process", "manager is running for managed runtime"),
    PlannedCheck("managed_smbd_parent_process", "managed smbd parent process is running"),
    PlannedCheck("managed_smbd_bound_445", "smbd owns IPv4 and IPv6 wildcard TCP 445 listeners"),
    PlannedCheck("managed_mdns_registrant_ready", "managed mDNS registrant becomes ready"),
    PlannedCheck("managed_mdns_settle_healthy", "mdns remains healthy after settle delay"),
]

NETBSD6_REBOOT_DEPLOY_CHECKS = [
    PlannedCheck("ssh_goes_down_after_reboot", "SSH goes down after reboot request"),
    PlannedCheck("ssh_returns_after_reboot", "SSH returns after reboot"),
    *RUNTIME_ACTIVATION_CHECKS,
]

REBOOT_THEN_ACTIVATION_CHECKS = [
    PlannedCheck("ssh_goes_down_after_reboot", "SSH goes down after reboot request"),
    PlannedCheck("ssh_returns_after_reboot", "SSH returns after reboot"),
    *RUNTIME_ACTIVATION_CHECKS,
]

UNINSTALL_REBOOT_CHECKS = [
    PlannedCheck("ssh_goes_down_after_reboot", "SSH goes down after reboot request"),
    PlannedCheck("ssh_returns_after_reboot", "SSH returns after reboot"),
    PlannedCheck("managed_files_absent", "managed payload and flash hooks are absent"),
]


def build_runtime_start_actions() -> list[RemoteAction]:
    return [RunScriptAction("/mnt/Flash/rc.local")]


def build_runtime_activation_actions() -> list[RemoteAction]:
    return [
        # Activation does not reboot, so afpserver must survive it.
        *managed_stop_actions(stop_afpserver=False),
        *build_runtime_start_actions(),
    ]


def build_runtime_activation_plan() -> ActivationPlan:
    return ActivationPlan(
        actions=build_runtime_activation_actions(),
        post_activation_checks=RUNTIME_ACTIVATION_CHECKS,
    )


def _deploy_activation_actions(startup_mode: DeploymentStartupMode, *, wait_after_reboot: bool) -> list[RemoteAction]:
    if startup_mode == DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE and wait_after_reboot:
        return build_runtime_start_actions()
    return []


def _deploy_post_checks(
    startup_mode: DeploymentStartupMode,
    *,
    wait_after_reboot: bool,
    rsync_enabled: bool,
) -> list[PlannedCheck]:
    if startup_mode in {DEPLOY_STARTUP_REBOOT_THEN_VERIFY, DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE} and not wait_after_reboot:
        return []
    if startup_mode == DEPLOY_STARTUP_REBOOT_THEN_VERIFY:
        checks = NETBSD6_REBOOT_DEPLOY_CHECKS
    if startup_mode == DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE:
        checks = REBOOT_THEN_ACTIVATION_CHECKS
    if startup_mode not in {
        DEPLOY_STARTUP_REBOOT_THEN_VERIFY,
        DEPLOY_STARTUP_REBOOT_THEN_ACTIVATE,
    }:
        raise ValueError(f"Unsupported deployment startup mode: {startup_mode!r}")
    rsync_check = (
        PlannedCheck("managed_rsync_ready", "managed rsync daemon is running with IPv4 and IPv6 TCP 873 listeners")
        if rsync_enabled
        else PlannedCheck("managed_rsync_disabled", "rsync daemon is disabled and not running")
    )
    return [*checks, rsync_check]


def build_deployment_plan(
    host: str,
    payload_home: PayloadHome,
    smbd_path: Path,
    *,
    xattr_migrator_path: Path,
    rsync_path: Path,
    service_path: Path,
    rsync_enabled: bool = False,
    startup_mode: DeploymentStartupMode = DEPLOY_STARTUP_REBOOT_THEN_VERIFY,
    apple_mount_wait_seconds: int = DEFAULT_APPLE_MOUNT_WAIT_SECONDS,
    wait_after_reboot: bool = True,
    payload_held: bool = False,
) -> DeploymentPlan:
    payload_dir = payload_home.payload_dir
    # `payload_held`: this deploy already claimed the payload volume from diskd
    # (choosing the payload home does), so these actions only remount it if
    # diskd unmounted it. Without it, each action claims the volume.
    ensure_payload_volume = EnsureVolumeMountedAction(
        payload_home.volume_root,
        payload_home.device_path,
        apple_mount_wait_seconds,
        held=payload_held,
    )
    flash_targets = {
        "rc.local": "/mnt/Flash/rc.local",
        "boot.sh": "/mnt/Flash/boot.sh",
        "service": "/mnt/Flash/service",
        "dfree.sh": "/mnt/Flash/dfree.sh",
        "tcapsulesmb.conf": "/mnt/Flash/tcapsulesmb.conf",
    }
    payload_targets = {
        "smbd": f"{payload_dir}/smbd",
        "xattr_migrator": f"{payload_dir}/xattr-hfs-migrate",
        "rsync": f"{payload_dir}/rsync",
        "rsyncd.conf": f"{payload_dir}/rsyncd.conf",
        "checksums": f"{payload_dir}/checksums",
    }
    private_dir = f"{payload_dir}/private"
    cache_dir = f"{payload_dir}/cache"
    remote_directories = [
        payload_dir,
        private_dir,
        cache_dir,
        "/mnt/Flash",
        "/root",
        "/mnt/Memory/samba4",
    ]
    legacy_symlinks = [
        RemoteSymlink("/root/tc-netbsd4", "/mnt/Memory/samba4"),
        RemoteSymlink("/root/tc-netbsd4le", "/mnt/Memory/samba4"),
        RemoteSymlink("/root/tc-netbsd4be", "/mnt/Memory/samba4"),
        RemoteSymlink("/root/tc-netbsd7", "/mnt/Memory/samba4"),
    ]
    permissions = [
        RemotePermission(payload_targets["smbd"], "755"),
        RemotePermission(payload_targets["rsync"], "755"),
        RemotePermission(payload_targets["rsyncd.conf"], "600"),
        RemotePermission(payload_targets["checksums"], "600"),
        RemotePermission(flash_targets["boot.sh"], "755"),
        RemotePermission(flash_targets["service"], "755"),
        RemotePermission(flash_targets["dfree.sh"], "755"),
        RemotePermission(cache_dir, "755"),
        RemotePermission(private_dir, "700"),
    ]
    # Only replace software we own. Persistent metadata, quarantines and logs
    # deliberately stay in place, including after an interrupted deployment.
    flash_software = [*(path for name, path in flash_targets.items() if name != "tcapsulesmb.conf"), *(
        f"/mnt/Flash/{name}" for name in (
            "discoveryd", "common.sh", "manager.sh", "telemetry", "migrate.sh", "xattr-migrate-wrapper.sh", "start-samba.sh", "watchdog.sh",
            "mdns", "nbns", "mdns-advertiser", "nbns-advertiser", "mdns-smbd-advertiser",
        )
    )]
    flash_software += [
        f"/mnt/Flash/.{Path(path).name}.tmp" for path in flash_software
    ]
    payload_software = [*payload_targets.values(), *(
        f"{payload_dir}/{name}" for name in (
            "service", "telemetry", "discoveryd", "smb.conf.template", "mdns", "nbns", "mdns-advertiser", "nbns-advertiser",
            "mdns-smbd-advertiser", "sbin/smbd", "sbin/mdns-smbd-advertiser",
            "sbin/service", "sbin/telemetry", "sbin/discoveryd", "sbin/mdns", "sbin/nbns",
            "sbin/mdns-advertiser", "sbin/nbns-advertiser", "manager.sh", "common.sh",
            "boot.sh", "start-samba.sh", "watchdog.sh", "migrate.sh", "xattr-migrate-wrapper.sh",
            "private/adisk.uuid", "private/nbns.enabled",
        )
    )]
    # Except Samba's own log and its rotated copy. A debug log can reach
    # gigabytes, and on a nearly full disk the space it frees makes every new
    # block fast again (lifecycle.h TC_ROLE_READY_MS), so these go as soon as
    # smbd has stopped, before metadata migration writes to the disk. Being
    # the largest files there, they are likely to meet a bad block, and a
    # delete that fails does not stop the install.
    samba_logs = [f"{payload_dir}/logs/log.smbd", f"{payload_dir}/logs/log.smbd.old"]
    return DeploymentPlan(
        host=host,
        volume_root=payload_home.volume_root,
        device_path=payload_home.device_path,
        payload_dir=payload_dir,
        disk_key=payload_home.disk_key,
        smbd_path=smbd_path,
        xattr_migrator_path=xattr_migrator_path,
        rsync_path=rsync_path,
        service_path=service_path,
        rsync_enabled=rsync_enabled,
        flash_targets=flash_targets,
        payload_targets=payload_targets,
        private_dir=private_dir,
        remote_directories=remote_directories,
        legacy_symlinks=legacy_symlinks,
        permissions=permissions,
        migration_upload=FileTransfer(
            BINARY_XATTR_MIGRATOR_SOURCE,
            "/mnt/Memory/tc-xattr-hfs-migrate",
            XATTR_MIGRATOR_UPLOAD_TIMEOUT_SECONDS,
            "one-shot HFS xattr migrator",
        ),
        uploads=[
            FileTransfer(BINARY_SMBD_SOURCE, payload_targets["smbd"], PAYLOAD_BINARY_UPLOAD_TIMEOUT_SECONDS, "checked-in smbd"),
            FileTransfer(BINARY_RSYNC_SOURCE, payload_targets["rsync"], PAYLOAD_BINARY_UPLOAD_TIMEOUT_SECONDS, "checked-in rsync"),
            FileTransfer(GENERATED_RSYNC_CONFIG_SOURCE, payload_targets["rsyncd.conf"], FLASH_TEXT_UPLOAD_TIMEOUT_SECONDS, "generated rsync daemon config"),
            # After the binaries it describes: a payload never has checksums
            # for files that are not its own (an interrupted deploy removed
            # the old ones first).
            FileTransfer(GENERATED_PAYLOAD_CHECKSUMS_SOURCE, payload_targets["checksums"], FLASH_TEXT_UPLOAD_TIMEOUT_SECONDS, "generated payload checksums"),
            FileTransfer(BINARY_SERVICE_SOURCE, flash_targets["service"], PAYLOAD_BINARY_UPLOAD_TIMEOUT_SECONDS, "native manager, discovery and telemetry service"),
            FileTransfer(PACKAGED_BOOT_SOURCE, flash_targets["boot.sh"], FLASH_TEXT_UPLOAD_TIMEOUT_SECONDS, "packaged boot.sh"),
            FileTransfer(PACKAGED_DFREE_SH_SOURCE, flash_targets["dfree.sh"], FLASH_TEXT_UPLOAD_TIMEOUT_SECONDS, "packaged dfree.sh"),
        ],
        pre_upload_actions=[
            # Deployment is an offline migration window that ends in a reboot,
            # which restores Apple's AFP server.
            *managed_stop_actions(stop_afpserver=True),
            WaitForIdleJobsAction(),
            RemovePathsAction((flash_targets["rc.local"], "/mnt/Memory/samba4")),
            ensure_payload_volume,
            RemovePathsAction(tuple(samba_logs), best_effort=True),
            ensure_payload_volume,
            PrepareDirsAction(tuple(remote_directories), tuple(legacy_symlinks)),
        ],
        replace_software_actions=[
            # rc.local is first to be removed and last to be installed. A
            # partial software tree must never start on an intervening reboot.
            RemovePathsAction((*flash_software, "/mnt/Memory/samba4")),
            ensure_payload_volume,
            RemovePathsAction(tuple(payload_software)),
            ensure_payload_volume,
            PrepareDirsAction(tuple(remote_directories), tuple(legacy_symlinks)),
        ],
        post_upload_actions=[
            ensure_payload_volume,
            InstallPermissionsAction(tuple(permissions)),
        ],
        config_upload=FileTransfer(
            GENERATED_FLASH_CONFIG_SOURCE, flash_targets["tcapsulesmb.conf"],
            FLASH_TEXT_UPLOAD_TIMEOUT_SECONDS, "generated flash runtime config",
        ),
        boot_upload=FileTransfer(
            PACKAGED_RC_LOCAL_SOURCE, flash_targets["rc.local"],
            FLASH_TEXT_UPLOAD_TIMEOUT_SECONDS, "enable boot after verified installation",
        ),
        startup_mode=startup_mode,
        activation_actions=_deploy_activation_actions(startup_mode, wait_after_reboot=wait_after_reboot),
        reboot_required=True,
        wait_after_reboot=wait_after_reboot,
        post_deploy_checks=_deploy_post_checks(
            startup_mode,
            wait_after_reboot=wait_after_reboot,
            rsync_enabled=rsync_enabled,
        ),
        apple_mount_wait_seconds=apple_mount_wait_seconds,
    )


def build_uninstall_plan(
    host: str,
    volume_roots: list[str],
    payload_dirs: list[str],
    *,
    reboot_after_uninstall: bool = True,
    wait_after_reboot: bool = True,
) -> UninstallPlan:
    volume_roots = list(dict.fromkeys(volume_roots))
    payload_dirs = list(dict.fromkeys(payload_dirs))
    wait_after_reboot = wait_after_reboot if reboot_after_uninstall else False
    flash_targets = {
        "rc.local": "/mnt/Flash/rc.local",
        "common.sh": "/mnt/Flash/common.sh",
        "boot.sh": "/mnt/Flash/boot.sh",
        "manager.sh": "/mnt/Flash/manager.sh",
        "migrate.sh": "/mnt/Flash/migrate.sh",
        "start-samba.sh": "/mnt/Flash/start-samba.sh",
        "watchdog.sh": "/mnt/Flash/watchdog.sh",
        "dfree.sh": "/mnt/Flash/dfree.sh",
        "discovery": "/mnt/Flash/discoveryd",
        "service": "/mnt/Flash/service",
        "tcapsulesmb.conf": "/mnt/Flash/tcapsulesmb.conf",
    }
    verify_absent_targets = [
        *payload_dirs,
        *flash_targets.values(),
        "/mnt/Memory/samba4",
        "/root/tc-netbsd7",
        "/root/tc-netbsd4",
        "/root/tc-netbsd4le",
        "/root/tc-netbsd4be",
    ]
    return UninstallPlan(
        host=host,
        volume_roots=volume_roots,
        payload_dirs=payload_dirs,
        flash_targets=flash_targets,
        verify_absent_targets=verify_absent_targets,
        remote_actions=[
            *managed_stop_actions(stop_afpserver=False),
            # A deployment whose app went away can leave its migrator writing
            # metadata inside a payload we are about to remove. Uninstall
            # removes everything, so it stops the migrator instead of waiting.
            StopIdleJobsAction(),
            RemovePathsAction((
                *flash_targets.values(),
                "/mnt/Flash/mdns-advertiser",
                "/mnt/Flash/mdns",
                "/mnt/Memory/samba4",
                "/root/tc-netbsd7",
                "/root/tc-netbsd4",
                "/root/tc-netbsd4le",
                "/root/tc-netbsd4be",
            )),
            # After the boot hook, and each disk apart: one that refuses keeps
            # neither the hook nor another disk's files.
            *(RemovePathsAction((payload_dir,), best_effort=True) for payload_dir in payload_dirs),
        ],
        reboot_required=reboot_after_uninstall,
        wait_after_reboot=wait_after_reboot,
        post_uninstall_checks=UNINSTALL_REBOOT_CHECKS if wait_after_reboot else [],
    )
