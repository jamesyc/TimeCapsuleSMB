"""Stable keys for helper result summaries.

Every result payload carries its English ``summary`` (for the CLI, telemetry
and older consumers) plus a ``summary_key`` and positional ``summary_args``.
The macOS app translates ``backend.summary.<summary_key>`` from its
``Localizable`` catalogs and falls back to the English text.

This registry is a contract with those files: each key lists its argument
types, which must match the placeholders of every translation (``"int"`` for
``%d``/``%ld``/``%lld`` and ``%#@plural@`` variables, ``"str"`` for ``%@``). To
add or rename a key, update this registry, all ten ``Localizable.strings`` (or,
for a count sentence, ``Localizable.stringsdict``) files and the summary contract
fixture (``python -m tests.fixtures.summary_payloads --write``) together;
``tests/test_summaries.py`` checks all three.
"""
from __future__ import annotations

from dataclasses import dataclass


SUMMARY_KEYS: dict[str, tuple[str, ...]] = {
    "helper_capabilities_resolved": (),
    "operation_exited": (),
    "discovered_devices": ("int",),
    "install_validation_passed": (),
    "install_validation_failed": (),
    "telemetry_enabled": (),
    "telemetry_disabled": (),
    "update_required": (),
    "version_supported": (),
    "version_metadata_unavailable": (),
    "configuration_saved": (),
    "settings_synchronized": (),
    "reachability.all_reachable": (),
    "reachability.ssh_only": (),
    "reachability.smb_only": (),
    "reachability.unreachable": (),
    "reachability.auth_failed": (),
    "reachability.no_candidates": (),
    "ssh.reachable": (),
    "ssh.acp_reachable_ssh_closed": (),
    "ssh.acp_reachable_ssh_unanswered": (),
    "ssh.unreachable": (),
    "ssh.already_enabled": (),
    "ssh.enable_requested": (),
    "ssh.configured": (),
    "ssh.already_disabled": (),
    "ssh.disable_requested": (),
    "ssh.disabled": (),
    "deploy_completed": (),
    "deploy.usb_disk_instead": ("str",),
    "deploy.usb_disk_chosen": ("str",),
    "deploy.back_to_internal": (),
    "deploy.internal_disk_back": (),
    "deploy.old_copy_left": ("str",),
    "deploy.internal_metadata_left": (),
    "activation_already_active": (),
    "activation_completed": (),
    "activation_completed_followup": (),
    "uninstall_completed": (),
    "uninstall_unverified": (),
    "uninstall_disks_unread": (),
    "uninstall_internal_disk_missing": (),
    "uninstall_disks_not_mounted": ("str",),
    "uninstall_files_left": ("str",),
    "hfs_volumes_found": ("int",),
    "fsck_plan_generated": (),
    "fsck_completed": (),
    "fsck_failed": ("int",),
    "fsck_crashed": ("str", "int"),
    "fsck_crashed_usb": ("str", "int"),
    "wipe_disk_completed": (),
    "doctor_checks_passed": (),
    "doctor_found_fatal": (),
    "flash_backup_saved": ("str",),
    "flash.apple_all_match": (),
    "flash.apple_all_match_version": ("str",),
    "flash.apple_stock_match": (),
    "flash.apple_stock_match_version": ("str",),
    "flash.apple_check_incomplete": (),
    "flash.apple_check_incomplete_key": (),
    "flash.apple_check_incomplete_unusable": (),
    "flash.apple_check_boot_hook_unpublished": (),
    "flash.apple_check_unrecognized": (),
    "flash.apple_check_no_match_selected": (),
    "flash.apple_check_primary_unpublished": (),
    "flash.apple_check_secondary_unpublished": (),
    "flash.apple_check_boot_hook": (),
    "flash.patch_satisfied_power_cycle_pending": (),
    "flash.restore_satisfied_restart_pending": (),
    "flash.restore_not_needed_unpublished": (),
    "flash.apple_restore_validated": (),
    "flash.apple_restore_validated_version": ("str",),
    "flash.apple_restore_validated_product": ("str",),
    "flash.apple_restore_validated_version_product": ("str", "str"),
    "flash.patch_write_plan_generated": (),
    "flash.patch_write_plan_running": (),
    "flash.patch_update_plan": ("str",),
    "flash.plan_warning.forced_without_backups": (),
    "flash.plan_warning.forced_past_read_mismatch": (),
    "flash.plan_warning.replaces_unrecognized_script": (),
    "flash.restore_write_plan_generated": (),
    "flash.restore_write_plan_running": (),
    "flash.restore_secondary_write_plan_generated": (),
    "flash_plan_already_satisfied": (),
    "flash_write_not_needed": (),
    "flash_patch_write_validated_power_cycle": (),
    "flash_patch_write_validated_running": (),
    "flash_patch_update_validated": ("str",),
    "flash_restore_write_validated_running": (),
    "flash_restore_write_validated_rebooted": (),
    "flash_restore_write_validated_reboot_requested": (),
    "flash_restore_write_validated_manual_reboot": (),
    "flash_restore_secondary_write_validated": (),
    "flash_write_completed": (),
    # Apple's AirPort service left its network port unanswered, and a command
    # waits for it, or stopped Apple's stuck program behind it
    # (device.dhcp6_release.settle_release).
    "acpd.waiting_for_network": (),
    "acpd.stopped_stuck_release": (),
    # Deploy found a migration an interrupted deploy left running.
    "migration.waiting_for_previous": (),
    # Metadata migration: values kept in legacy storage (issue 345), one
    # sentence per key; the app shows the ones that apply, in this order.
    "migration.kept_too_large": ("int",),
    "migration.kept_folder_forks": ("int",),
    "migration.kept_not_visible": ("int",),
    "migration.kept_in_database_quarantined": ("int",),
    "migration.kept_in_database_in_place": ("int",),
    "migration.kept_in_appledouble": ("int",),
    "migration.kept_value": ("str", "str", "int"),
    "migration.kept_folder_fork": ("str", "int"),
    "migration.kept_more": ("int",),
    # Entries the migration left alone, one sentence per reason, each followed
    # by example paths and migration.skipped_more.
    "migration.skipped_name_too_long": ("int",),
    "migration.skipped_malformed": ("int",),
    "migration.skipped_unsupported": ("int",),
    "migration.skipped_not_a_file": ("int",),
    "migration.skipped_path": ("str",),
    "migration.skipped_more": ("int",),
    # The folder the device could not list when that failed the migration.
    "migration.unreadable_folder": ("str",),
    # Deploy installed without migrating: the migrator could not use the legacy
    # databases, which were renamed. Their new paths, joined by commas.
    "migration.not_converted": ("str",),
    # The same during cleanup: the metadata was copied.
    "migration.not_removed": ("str",),
    # The payload volume's name, its free space and what the install needs, in
    # whole MB as text (a size, not a count), when deploy refuses an install it
    # has no room for.
    "deploy.disk_space": ("str", "str", "str"),
    # Beside a full disk that also logged errors this boot.
    "deploy.disk_errors": (),
}


def english_count(count: int, singular: str, plural: str) -> str:
    """The count and its noun in English: "1 device", "0 devices", "2 devices".

    Only the English ``text`` uses this; translations choose their own plural
    forms from the count argument (see ``Localizable.stringsdict``).
    """
    return f"{count} {singular if count == 1 else plural}"


def _arg_type(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return "int"
    if isinstance(value, str):
        return "str"
    return None


@dataclass(frozen=True)
class Summary:
    """An English summary with the stable key and arguments that translate it."""

    key: str
    text: str
    args: tuple[object, ...] = ()

    def __post_init__(self) -> None:
        expected = SUMMARY_KEYS.get(self.key)
        if expected is None:
            raise ValueError(f"unregistered summary key: {self.key}")
        actual = tuple(_arg_type(arg) for arg in self.args)
        if actual != expected:
            raise ValueError(f"summary key {self.key} expects {expected} arguments, got {actual}")

    def fields(self) -> dict[str, object]:
        return {"summary": self.text, "summary_key": self.key, "summary_args": list(self.args)}

    def message_fields(self) -> dict[str, object]:
        return {"message": self.text, "message_key": self.key, "message_args": list(self.args)}
