from __future__ import annotations

from dataclasses import dataclass


LOCAL_READ = "local_read"
LOCAL_WRITE = "local_write"
REMOTE_READ = "remote_read"
REMOTE_WRITE = "remote_write"
DESTRUCTIVE = "destructive"
REBOOT = "reboot"

@dataclass(frozen=True)
class StagePolicy:
    risk: str
    cancellable: bool
    description: str

    def to_jsonable(self) -> dict[str, object]:
        return {
            "risk": self.risk,
            "cancellable": self.cancellable,
            "description": self.description,
        }


_POLICIES: dict[tuple[str, str], StagePolicy] = {
    ("capabilities", "resolve_paths"): StagePolicy(LOCAL_READ, True, "Resolve helper configuration and distribution paths."),
    ("capabilities", "summarize_capabilities"): StagePolicy(LOCAL_READ, True, "Summarize helper API capabilities."),
    ("discover", "local_network_preflight"): StagePolicy(LOCAL_READ, True, "Check macOS Local Network permission before browsing."),
    ("discover", "bonjour_discovery"): StagePolicy(LOCAL_READ, True, "Browse for AirPort Bonjour services."),
    ("reachability", "load_config"): StagePolicy(LOCAL_READ, True, "Read selected device reachability configuration."),
    ("reachability", "build_candidates"): StagePolicy(LOCAL_READ, True, "Build selected device host candidates."),
    ("reachability", "check_dns"): StagePolicy(LOCAL_READ, True, "Resolve selected device host candidates."),
    ("reachability", "check_ping"): StagePolicy(REMOTE_READ, True, "Ping selected device host candidates."),
    ("reachability", "check_ssh_port"): StagePolicy(REMOTE_READ, True, "Check selected device SSH port reachability."),
    ("reachability", "check_ssh_auth"): StagePolicy(REMOTE_READ, True, "Check selected device SSH authentication."),
    ("reachability", "check_smb_port"): StagePolicy(REMOTE_READ, True, "Check selected device SMB port reachability."),
    ("set-ssh", "load_config"): StagePolicy(LOCAL_READ, True, "Read selected device SSH configuration."),
    ("set-ssh", "probe_ssh"): StagePolicy(REMOTE_READ, True, "Check selected device AirPort ACP and SSH ports."),
    ("set-ssh", "local_network_preflight"): StagePolicy(LOCAL_READ, True, "Check macOS Local Network permission before enabling SSH."),
    ("set-ssh", "confirm_enable_ssh"): StagePolicy(REBOOT, True, "Confirm SSH enablement and reboot through AirPort ACP."),
    ("set-ssh", "confirm_disable_ssh"): StagePolicy(REBOOT, True, "Confirm SSH disablement and reboot."),
    ("set-ssh", "acp_port_probe"): StagePolicy(REMOTE_READ, True, "Check AirPort ACP reachability before enabling SSH."),
    ("set-ssh", "acp_enable_ssh"): StagePolicy(REMOTE_WRITE, False, "Request SSH enablement through AirPort ACP."),
    ("set-ssh", "disable_ssh"): StagePolicy(REMOTE_WRITE, False, "Request SSH disablement over SSH."),
    ("set-telemetry", "resolve_paths"): StagePolicy(LOCAL_READ, True, "Resolve local app state paths."),
    ("set-telemetry", "write_bootstrap"): StagePolicy(LOCAL_WRITE, False, "Update local telemetry preference."),
    ("validate-install", "resolve_paths"): StagePolicy(LOCAL_READ, True, "Resolve app installation paths."),
    ("validate-install", "validate_install"): StagePolicy(LOCAL_READ, True, "Validate local helper and artifact prerequisites."),
    ("version-check", "resolve_paths"): StagePolicy(LOCAL_READ, True, "Resolve version check cache path."),
    ("version-check", "check_version"): StagePolicy(LOCAL_READ, True, "Fetch or read version metadata."),
    ("configure", "local_network_preflight"): StagePolicy(LOCAL_READ, True, "Check macOS Local Network permission before configuring."),
    ("configure", "load_existing_config"): StagePolicy(LOCAL_READ, True, "Read the existing .env configuration."),
    ("configure", "check_device_model"): StagePolicy(LOCAL_READ, True, "Check that the selected device's model can run TimeCapsuleSMB."),
    ("configure", "find_device_by_name"): StagePolicy(REMOTE_READ, True, "Search Bonjour for the AirPort with the name typed as its address."),
    ("configure", "select_target"): StagePolicy(REMOTE_READ, True, "Find the selected device address that answers AirPort ACP."),
    ("configure", "ssh_probe"): StagePolicy(REMOTE_READ, True, "Probe SSH reachability and device compatibility."),
    ("configure", "confirm_enable_ssh"): StagePolicy(REBOOT, True, "Confirm SSH enablement and reboot through AirPort ACP."),
    ("configure", "acp_port_probe"): StagePolicy(REMOTE_READ, True, "Check AirPort ACP reachability before enabling SSH."),
    ("configure", "acp_enable_ssh"): StagePolicy(REMOTE_WRITE, False, "Request SSH enablement through AirPort ACP."),
    ("configure", "ssh_probe_after_acp"): StagePolicy(REMOTE_READ, True, "Probe SSH again after ACP enablement."),
    ("configure", "write_env"): StagePolicy(LOCAL_WRITE, False, "Write the app .env configuration."),
    ("update-config-settings", "load_existing_config"): StagePolicy(LOCAL_READ, True, "Read the existing device .env configuration."),
    ("update-config-settings", "write_env"): StagePolicy(LOCAL_WRITE, False, "Write profile-managed settings to the device .env configuration."),
    ("deploy", "load_config"): StagePolicy(LOCAL_READ, True, "Read deployment configuration."),
    ("deploy", "resolve_managed_target"): StagePolicy(REMOTE_READ, True, "Resolve and probe the device target."),
    ("deploy", "validate_artifacts"): StagePolicy(LOCAL_READ, True, "Validate bundled payload artifacts."),
    ("deploy", "check_compatibility"): StagePolicy(REMOTE_READ, True, "Check detected device compatibility."),
    ("deploy", "read_mast"): StagePolicy(REMOTE_READ, True, "Read mounted HFS volume metadata from MaSt."),
    ("deploy", "select_payload_home"): StagePolicy(REMOTE_READ, True, "Select a writable HFS payload location."),
    ("deploy", "inventory_legacy_metadata"): StagePolicy(REMOTE_READ, True, "Find earlier installations and legacy Samba metadata on each disk."),
    ("deploy", "build_deployment_plan"): StagePolicy(LOCAL_READ, True, "Build the deployment action plan."),
    ("deploy", "check_disk_space"): StagePolicy(REMOTE_READ, True, "Check the disk has room for the install before stopping anything."),
    ("deploy", "check_flash_capacity"): StagePolicy(REMOTE_READ, False, "Check free Flash space after removing old software."),
    ("deploy", "pre_upload_actions"): StagePolicy(REMOTE_WRITE, False, "Stop managed processes, delete Samba's logs and remove replaceable software."),
    ("deploy", "prepare_deployment_files"): StagePolicy(LOCAL_WRITE, True, "Generate temporary deployment config files."),
    ("deploy", "upload_payload"): StagePolicy(REMOTE_WRITE, False, "Upload managed Samba payload files."),
    ("deploy", "upload_smbd"): StagePolicy(REMOTE_WRITE, False, "Upload smbd."),
    ("deploy", "upload_xattr_migrator"): StagePolicy(REMOTE_WRITE, False, "Upload the one-shot HFS metadata migrator."),
    ("deploy", "upload_rsync"): StagePolicy(REMOTE_WRITE, False, "Upload rsync runtime files."),
    ("deploy", "upload_boot_files"): StagePolicy(REMOTE_WRITE, False, "Upload boot files."),
    ("deploy", "upload_runtime_config"): StagePolicy(REMOTE_WRITE, False, "Upload runtime config."),
    ("deploy", "post_upload_actions"): StagePolicy(REMOTE_WRITE, False, "Apply payload permissions."),
    ("deploy", "verify_payload_upload"): StagePolicy(REMOTE_READ, False, "Verify uploaded payload files."),
    ("deploy", "flush_payload_upload"): StagePolicy(REMOTE_WRITE, False, "Flush remote filesystem writes."),
    ("deploy", "enable_boot"): StagePolicy(REMOTE_WRITE, False, "Enable boot after payload verification and migration cleanup."),
    ("deploy", "flush_boot_hook"): StagePolicy(REMOTE_WRITE, False, "Flush the completed installation before reboot."),
    ("deploy", "wait_for_previous_migration"): StagePolicy(REMOTE_READ, True, "Wait for a metadata migration left by an interrupted installation."),
    ("deploy", "migrate_xattrs_copy"): StagePolicy(REMOTE_WRITE, False, "Copy and verify legacy Samba metadata in native HFS storage."),
    ("deploy", "inspect_migration_sources"): StagePolicy(REMOTE_WRITE, False, "Fingerprint legacy Samba metadata before migration."),
    ("deploy", "migrate_xattrs_cleanup"): StagePolicy(DESTRUCTIVE, False, "Reverify native HFS metadata and remove migrated legacy storage."),
    ("deploy", "replace_software"): StagePolicy(REMOTE_WRITE, False, "Remove previously installed software files; metadata and other logs are kept."),
    ("deploy", "install_runtime_config"): StagePolicy(REMOTE_WRITE, False, "Write service settings (tcapsulesmb.conf) to /mnt/Flash."),
    ("deploy", "post_reboot_activation"): StagePolicy(REMOTE_WRITE, False, "Start the deployed runtime after reboot."),
    ("deploy", "verify_runtime_activation"): StagePolicy(REMOTE_READ, True, "Wait for the activated runtime to become ready."),
    ("deploy", "verify_runtime_reboot"): StagePolicy(REMOTE_READ, True, "Wait for the managed runtime after reboot."),
    ("doctor", "load_config"): StagePolicy(LOCAL_READ, True, "Read diagnostic configuration."),
    ("doctor", "resolve_connection"): StagePolicy(REMOTE_READ, True, "Resolve the configured SSH connection."),
    ("doctor", "run_checks"): StagePolicy(REMOTE_READ, True, "Run local and remote diagnostic checks."),
    ("doctor", "wait_for_device_startup"): StagePolicy(REMOTE_READ, True, "Wait for device services that are still starting after a boot."),
    ("doctor", "wait_for_airport_service"): StagePolicy(REMOTE_READ, True, "Wait for Apple's AirPort service to answer over the network again."),
    ("doctor", "finish_checks"): StagePolicy(REMOTE_READ, True, "Run the remaining checks after waiting for device startup."),
    ("activate", "load_config"): StagePolicy(LOCAL_READ, True, "Read activation configuration."),
    ("activate", "resolve_connection"): StagePolicy(REMOTE_READ, True, "Resolve the configured SSH connection."),
    ("activate", "resolve_managed_target"): StagePolicy(REMOTE_READ, True, "Resolve and probe the NetBSD 4 target."),
    ("activate", "build_activation_plan"): StagePolicy(LOCAL_READ, True, "Build the NetBSD 4 activation action plan."),
    ("activate", "probe_runtime"): StagePolicy(REMOTE_READ, True, "Checking whether TimeCapsuleSMB is already running before activating it."),
    ("activate", "run_activation"): StagePolicy(REMOTE_WRITE, False, "Run NetBSD 4 activation commands."),
    ("activate", "verify_runtime_activation"): StagePolicy(REMOTE_READ, True, "Wait for the activated runtime to become ready."),
    ("uninstall", "load_config"): StagePolicy(LOCAL_READ, True, "Read uninstall configuration."),
    ("uninstall", "resolve_connection"): StagePolicy(REMOTE_READ, True, "Resolve the configured SSH connection."),
    ("uninstall", "read_mast"): StagePolicy(REMOTE_READ, True, "Read mounted HFS volume metadata from MaSt."),
    ("uninstall", "mount_mast_volumes"): StagePolicy(REMOTE_WRITE, False, "Mount HFS volumes before uninstall."),
    ("uninstall", "build_uninstall_plan"): StagePolicy(LOCAL_READ, True, "Build the uninstall action plan."),
    ("uninstall", "uninstall_payload"): StagePolicy(DESTRUCTIVE, False, "Remove managed payload files and flash hooks."),
    ("uninstall", "verify_post_uninstall"): StagePolicy(REMOTE_READ, True, "Verify managed files are absent after reboot."),
    ("fsck", "load_config"): StagePolicy(LOCAL_READ, True, "Read fsck configuration."),
    ("fsck", "resolve_connection"): StagePolicy(REMOTE_READ, True, "Resolve the configured SSH connection."),
    ("fsck", "read_mast"): StagePolicy(REMOTE_READ, True, "Read mounted HFS volume metadata from MaSt."),
    ("fsck", "mount_hfs_volumes"): StagePolicy(REMOTE_WRITE, False, "Mount HFS volumes before fsck."),
    ("fsck", "list_fsck_volumes"): StagePolicy(REMOTE_READ, True, "List mounted HFS volumes available for fsck."),
    ("fsck", "select_fsck_volume"): StagePolicy(REMOTE_READ, True, "Select the HFS volume to repair."),
    ("fsck", "run_fsck"): StagePolicy(
        DESTRUCTIVE, False,
        "Unmount the selected disk and run fsck_hfs. This can take an hour or more on a large disk. "
        "Keep the Time Capsule plugged in until it finishes.",
    ),
    ("flash", "load_config"): StagePolicy(LOCAL_READ, True, "Read flash configuration."),
    ("flash", "resolve_managed_target"): StagePolicy(REMOTE_READ, True, "Resolve the configured SSH connection."),
    ("flash", "check_compatibility"): StagePolicy(REMOTE_READ, True, "Check NetBSD 4 flash compatibility."),
    ("flash", "read_flash"): StagePolicy(REMOTE_READ, True, "Read both firmware banks from the device."),
    ("flash", "save_raw_backup"): StagePolicy(LOCAL_WRITE, False, "Save raw firmware bank backups locally."),
    ("flash", "inspect_backup"): StagePolicy(LOCAL_READ, True, "Read and inspect the saved flash backup."),
    ("flash", "analyze_flash"): StagePolicy(LOCAL_READ, True, "Analyze firmware bank safety metadata."),
    ("flash", "plan_flash"): StagePolicy(LOCAL_WRITE, True, "Build and save the firmware flash plan."),
    ("flash", "save_backup"): StagePolicy(LOCAL_WRITE, False, "Write flash backup manifest."),
    ("flash", "confirm_write"): StagePolicy(DESTRUCTIVE, True, "Confirm firmware flash write."),
    ("flash", "pre_write_validation"): StagePolicy(REMOTE_READ, True, "Verify the live target bank still matches the saved backup."),
    ("flash", "write_primary_bank"): StagePolicy(DESTRUCTIVE, False, "Write the primary firmware bank."),
    ("flash", "write_secondary_bank"): StagePolicy(DESTRUCTIVE, False, "Rewrite the invalid secondary firmware bank."),
    # Not cancellable: the write has happened, and stopping its read-back would leave it unverified.
    ("flash", "post_write_validation"): StagePolicy(REMOTE_READ, False, "Read back and validate the written firmware bank."),
}
# Wipe Internal Disk (services.wipe_disk): reads until the confirmation, then
# the steps that change the disk.
_POLICIES.update({
    ("wipe-disk", "load_config"): StagePolicy(LOCAL_READ, True, "Read Wipe Internal Disk configuration."),
    ("wipe-disk", "resolve_connection"): StagePolicy(REMOTE_READ, True, "Resolve the configured SSH connection."),
    ("wipe-disk", "read_disks"): StagePolicy(REMOTE_READ, True, "Read the device's disks from MaSt."),
    ("wipe-disk", "check_disk_jobs"): StagePolicy(REMOTE_READ, True, "Check that no disk check, erase or format is running."),
    ("wipe-disk", "read_disk_geometry"): StagePolicy(REMOTE_READ, True, "Read the disk's sector size and count."),
    ("wipe-disk", "check_other_disks"): StagePolicy(REMOTE_READ, True, "Read the other disks' partition names."),
    ("wipe-disk", "read_partition_table"): StagePolicy(REMOTE_READ, True, "Read the disk's partition table."),
    ("wipe-disk", "find_payload_home"): StagePolicy(REMOTE_READ, True, "Find which mounted volume holds the Samba files."),
    ("wipe-disk", "check_disk_identity"): StagePolicy(REMOTE_READ, True, "Check the disk is the one confirmed."),
    ("wipe-disk", "probe_erase"): StagePolicy(REMOTE_READ, True, "Check the device accepts the erase request."),
    ("wipe-disk", "wipe_disk"): StagePolicy(DESTRUCTIVE, False, "Stop file sharing and zero both ends of the disk."),
    ("wipe-disk", "check_wipe"): StagePolicy(REMOTE_READ, False, "Read back both ends of the disk."),
    ("wipe-disk", "erase_disk"): StagePolicy(DESTRUCTIVE, False, "Ask the device to erase and format the disk."),
    ("wipe-disk", "wait_for_erase"): StagePolicy(REMOTE_READ, False, "Wait for the device to format the disk."),
})
# After its reboot, fsck and Wipe Internal Disk start file sharing again where
# it does not start by itself, as deploy does
# (services.activation.start_netbsd4_runtime_after_reboot).
for _operation in ("fsck", "wipe-disk"):
    _POLICIES[(_operation, "post_reboot_activation")] = StagePolicy(REMOTE_WRITE, False, "Start the installed runtime after reboot.")
    _POLICIES[(_operation, "verify_runtime_activation")] = StagePolicy(REMOTE_READ, True, "Wait for the started runtime to become ready.")
# Each of these ends with a restart, which takes the volumes an erase left only
# in memory (storage.require_no_in_memory_volumes).
for _operation in ("set-ssh", "uninstall", "fsck", "wipe-disk"):
    _POLICIES[(_operation, "check_in_memory_volumes")] = StagePolicy(
        REMOTE_READ, True, "Check that no disk has volumes the restart would take.")
# Every reboot goes through services.reboot.reboot_device.
for _operation in ("configure", "set-ssh", "deploy", "uninstall", "fsck", "flash", "wipe-disk"):
    _POLICIES[(_operation, "reboot")] = StagePolicy(REBOOT, False, "Ask AirPort ACP to reboot the device.")
    _POLICIES[(_operation, "wait_for_reboot_down")] = StagePolicy(REBOOT, True, "Wait for the device's ACP uptime to restart.")
    _POLICIES[(_operation, "wait_for_reboot_up")] = StagePolicy(REBOOT, True, "Wait for the restarted device's SSH port.")


def stage_policy(operation: str, stage: str) -> StagePolicy | None:
    return _POLICIES.get((operation, stage))
