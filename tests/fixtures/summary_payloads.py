"""Generate the helper summary contract fixture shared with the macOS app.

Every branch of every result summary (and each keyed log message) is built by
the real payload builders and serialized through the real event sink, so the
Swift tests decode exactly what the helper emits.

    python -m tests.fixtures.summary_payloads --write
"""
from __future__ import annotations

import argparse
import functools
import json
import sys
from pathlib import Path

from types import SimpleNamespace
from unittest import mock

from tests import flash_fixtures
from tests.reboot_support import FakeAcpDevice
from timecapsulesmb.app import contracts
from timecapsulesmb.app.events import AppEvent, EventSink
from timecapsulesmb.app.ops.configure import SETTINGS_SYNCHRONIZED
from timecapsulesmb.app.service import OPERATION_EXITED
from timecapsulesmb.checks.models import CheckResult
from timecapsulesmb.core.config import AppConfig
from timecapsulesmb.device.disk_state import DiskState
from timecapsulesmb.device.storage import MaStVolume, PayloadHome
from timecapsulesmb.core.messages import netbsd4_activation_summary
from timecapsulesmb.core.summaries import Summary
from timecapsulesmb.deploy.executor import uninstall_files_left
from timecapsulesmb.deploy.migration import OversizedSummary, OversizedValue, SkippedEntry, SkippedSummary
from timecapsulesmb.flash import PATCHED_LOGIN_SCRIPT, STOCK_LOGIN_NETBSD4_DUMMY, FlashInspection
from timecapsulesmb.flash_boot import FollowUp
from timecapsulesmb.flash_catalog import BuildCheck, BuildOutcome, catalog_verdict
from timecapsulesmb.flash_payloads import AcpFlashPayload, AppleFirmwareMatch, FirmwareNotPublishedError
from timecapsulesmb.flash_record import WriteRecord
from timecapsulesmb.flash_state import BankContent
from timecapsulesmb.flash_workflow import (
    BankAppleFirmwareMatch,
    FlashPlan,
    plan_check_apple,
    plan_download_only,
    plan_patch_primary,
    plan_restore_apple,
)
from timecapsulesmb.services.acp_ssh import SshTurnedOn
from timecapsulesmb.services.flash import (
    FlashInputs,
    manifest_from_inspection,
    save_acp_flash_payload,
    save_write_record,
)
from timecapsulesmb.device.dhcp6_release import STOPPED_STUCK_RELEASE, WAITING_FOR_AIRPORT_SERVICE
from timecapsulesmb.services.maintenance import (
    UNINSTALL_DISKS_UNREAD,
    UNINSTALL_INTERNAL_DISK_MISSING,
    FsckTarget,
    fsck_failure_message,
    fsck_plan_to_jsonable,
    fsck_target_to_jsonable,
    uninstall_disks_not_mounted,
)
from timecapsulesmb.services.reachability import ReachabilityCheck, ReachabilityResult, result_from_checks, run_reachability
from timecapsulesmb.services.deploy import (
    FULL_DISK_HAS_ERRORS,
    INTERNAL_METADATA_LEFT,
    WAITING_FOR_PREVIOUS_MIGRATION,
    _oversized_summaries,
    _skipped_summaries,
    disk_space_summary,
    migration_not_converted_summary,
    migration_not_removed_summary,
    old_copy_left_summary,
    unreadable_folder_summary,
)
from timecapsulesmb.services.payload_disk import PayloadDiskChoice
from timecapsulesmb.services.set_ssh import SetSshResult, SetSshStatusResult, disable_set_ssh, enable_set_ssh
from timecapsulesmb.services.version_check import VersionCheckResult
from timecapsulesmb.transport.ssh import SshConnection


FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "macos/TimeCapsuleSMB/Tests/TimeCapsuleSMBAppTests/Fixtures/summary_payloads.json"
)

FSCK_TARGET = FsckTarget(device="/dev/dk2", mountpoint="/Volumes/dk2", name="Data", builtin=True)


def _disk_choice_summary(*, internal: str | None = None, builtin: bool = False, usb_agreed: bool = False) -> Summary:
    """What Install says about the disk it picked, from the choice itself."""
    name, device = ("Data", "dk2") if builtin else ("Backups", "dk3")
    volume = MaStVolume("sd0", device, f"/Volumes/{device}", name, "", builtin, "hfs")
    summary = PayloadDiskChoice(
        PayloadHome(volume.volume_root, volume.device_path, ".samba4"), volume,
        DiskState(internal) if internal else None,
        usb_volumes=(volume, volume), installed_roots=frozenset({"/Volumes/dk3"}), usb_agreed=usb_agreed,
    ).summary
    assert summary is not None
    return summary


def _set_ssh_results() -> list[tuple[str, SetSshResult]]:
    """Every set-ssh result branch, from the real enable/disable flows with the
    device calls mocked."""
    connection = SshConnection("root@10.0.0.2", "pw", "")
    ssh_open = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=True)
    ssh_closed = SetSshStatusResult(host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False)
    with (
        # The generator also runs outside pytest, on a different LAN from the fake device.
        mock.patch("timecapsulesmb.checks.home.read_network_place", return_value=None),
        mock.patch("timecapsulesmb.services.set_ssh.enable_ssh_with_port_preflight", side_effect=lambda host, *_args, **_kwargs: SshTurnedOn(host)),
        mock.patch("timecapsulesmb.services.set_ssh.disable_ssh_over_ssh"),
        # A no-wait disable also checks for a DHCPv6 release over SSH.
        mock.patch("timecapsulesmb.services.reboot.clear_release_before_restart"),
        # Disabling restarts the device, so it runs the restart guard (its own
        # tests are in tests/test_wipe_disk.py): here it finds nothing, without
        # an SSH read of the made-up address.
        mock.patch("timecapsulesmb.services.storage.require_no_in_memory_volumes"),
    ):
        results = [
            ("ssh_already_enabled", enable_set_ssh(connection, no_wait=False, initial=ssh_open)),
            ("ssh_already_disabled", disable_set_ssh(connection, no_wait=False, initial=ssh_closed)),
        ]
        with FakeAcpDevice().patched():
            results.append(("ssh_enable_requested", enable_set_ssh(connection, no_wait=True, initial=ssh_closed)))
            results.append(("ssh_disable_requested", disable_set_ssh(connection, no_wait=True, initial=ssh_open)))
        with FakeAcpDevice(ssh_open=False).patched():
            results.append(("ssh_configured", enable_set_ssh(connection, no_wait=False, initial=ssh_closed)))
        with FakeAcpDevice(ssh_up_after_boot=None).patched():
            results.append(("ssh_disabled", disable_set_ssh(connection, no_wait=False, initial=ssh_open)))
    order = ("ssh_already_enabled", "ssh_enable_requested", "ssh_configured",
             "ssh_already_disabled", "ssh_disable_requested", "ssh_disabled")
    return sorted(results, key=lambda item: order.index(item[0]))


def _reachability(ssh: str | None, smb: str | None, auth: str | None = None) -> ReachabilityResult:
    """A reachability result from the real check classifier."""
    checks = [ReachabilityCheck(id=check_id, status=status, message="checked", host="10.0.0.2")
              for check_id, status in (("ssh_port", ssh), ("smb_port", smb), ("ssh_auth", auth)) if status]
    return result_from_checks(ssh_target="root@10.0.0.2", smb_hosts=["10.0.0.2"], checks=checks)


def _no_reachability_candidates() -> ReachabilityResult:
    config = AppConfig.from_values({}, path=Path("/nonexistent/.env"), exists=False, file_values={})
    return run_reachability(config, {})


# The flash operation passes its backup directory through every flash payload.
BACKUP_DIR = "/tmp/flash-backup"
FLASH_OS_RELEASE = "4.0_STABLE"
FLASH_SYAP = "119"


def _flash_bank(release: bytes = b"current", *, login: bytes = STOCK_LOGIN_NETBSD4_DUMMY) -> bytes:
    """A small kernel bank; its release decides whether it is an active
    candidate, its LOGIN how the helper classifies it."""
    return flash_fixtures.make_bank(release=b"NetBSD " + FLASH_OS_RELEASE.encode() + b" #0: " + release, login=login)


def _old_flash_bank() -> bytes:
    return flash_fixtures.make_bank(release=b"NetBSD 4.0_BETA2 #0: old")


# What reading two banks returns: the checksums ACPd reports and the LOGIN the running system booted with.
_flash_inputs = functools.partial(flash_fixtures.flash_inputs, syap=FLASH_SYAP)


def _flash_inspection(inputs: FlashInputs) -> FlashInspection:
    # As save_flash_backup inspects what it read.
    return flash_fixtures.inspect_banks(inputs.primary, inputs.secondary, cks1=inputs.cks1, cks2=inputs.cks2,
                                        os_release=FLASH_OS_RELEASE, live_login=inputs.live_login,
                                        primary_footer_reread=inputs.primary_footer_reread,
                                        secondary_footer_reread=inputs.secondary_footer_reread)


def _flash_backup(primary: bytes, secondary: bytes, *, live_login: bytes = STOCK_LOGIN_NETBSD4_DUMMY) -> dict[str, object]:
    """A backup result as save_flash_backup builds it from these two banks."""
    inputs = _flash_inputs(primary, secondary, live_login=live_login)
    target = SimpleNamespace(acp_host="10.0.0.2", compatibility=SimpleNamespace(os_release=FLASH_OS_RELEASE))
    return contracts.flash_backup_payload(manifest_from_inspection(
        operation="read_only", inspection=_flash_inspection(inputs), target=target, inputs=inputs,
        backup_dir=Path(BACKUP_DIR)))


def _apple_firmware_match(matched: bool, version: str | None, *, content: str = "apple", scope: str = "catalog",
                          compared: tuple[str, ...] = ()) -> AppleFirmwareMatch:
    """What the search reports for one bank, ending as `content` says; an
    unchecked bank may name why after a colon ("unchecked:key_missing")."""
    outcome = {
        "apple": BuildOutcome.MATCHED,
        "apple_with_boot_hook": BuildOutcome.MATCHED_WITH_HOOK,
        "unchecked": BuildOutcome.DOWNLOAD_FAILED,
        "unchecked:key_missing": BuildOutcome.KEY_MISSING,
        "unchecked:unusable": BuildOutcome.UNUSABLE,
    }.get(content, BuildOutcome.CONTENT_MISMATCH)
    versions = compared if outcome is BuildOutcome.CONTENT_MISMATCH and compared else (version or "7.8.1",)
    checks = [BuildCheck(source="catalog", version=item, outcome=outcome, detail=outcome.value) for item in versions]
    return AppleFirmwareMatch(
        matched=matched, template_source="catalog", template_path=None, template_product_id=FLASH_SYAP,
        template_version=version, template_sha256="template-sha", inner_sha256="inner-sha", inner_size=123,
        key_id="key-one", inner_model=int(FLASH_SYAP), inner_version=0x00070801,
        matched_with_boot_hook=content == "apple_with_boot_hook", verdict=catalog_verdict(checks, scope=scope),
    )


def _acp_payload(prefix: bytes, *, version: str | None = "7.8.1", product: str | None = FLASH_SYAP,
                 login: str = "stock") -> AcpFlashPayload:
    """A firmware payload as the helper builds one from Apple's firmware,
    which these fixtures never download."""
    return AcpFlashPayload(
        data=b"basebinary", expected_prefix=prefix, expected_login_classification=login,
        template_source="catalog", template_path=Path("/tmp/firmware.basebinary"), template_product_id=product,
        template_version=version, template_sha256="template-sha", payload_sha256="payload-sha", key_id="key-one",
        inner_model=int(product or FLASH_SYAP), inner_version=0x00070801, inner_payload_size=len(prefix),
    )


def _flash_plan(mode: str, **plan: object) -> dict[str, object]:
    """A plan result built from plan JSON alone (tests/test_summaries.py)."""
    return contracts.flash_plan_payload({"backup_dir": BACKUP_DIR, "flash_plan": {"mode": mode, **plan}})


def _plan_result(plan: FlashPlan) -> dict[str, object]:
    """The parts of a plan result the app reads, as plan_flash_from_backup
    records them: the plan, and where save_acp_flash_payload saves its payload,
    under the key it files it as. The helper's record also carries the rest of
    the backup manifest, such as its banks, which the app does not read."""
    with mock.patch.object(Path, "write_bytes"):
        path = save_acp_flash_payload(backup_dir=Path(BACKUP_DIR), plan=plan)
    key = plan.mode if plan.target_name is None else f"{plan.target_name}_{plan.mode}"
    files = {} if path is None else {f"{key}_basebinary_payload": str(path)}
    return contracts.flash_plan_payload({"backup_dir": BACKUP_DIR, "files": files, "flash_plan": plan.to_jsonable()})


def _plan_patch(inputs: FlashInputs, *, force: bool = False) -> FlashPlan:
    """Plan Patch for these banks. Apple's newest build, which these fixtures
    never download, is _flash_bank()'s; the boot hook added to it is stubbed."""
    newest = _flash_bank()
    build = SimpleNamespace(image=newest[: flash_fixtures.bank_end_offset(newest)], name="Apple firmware 7.8.1")
    with mock.patch("timecapsulesmb.flash_workflow.choose_patch_build", return_value=build), \
            mock.patch("timecapsulesmb.flash_workflow.hooked_payload",
                       return_value=_acp_payload(b"PATCHED!" * 8, login="already_patched")):
        return plan_patch_primary(_flash_inspection(inputs), force=force, syap=FLASH_SYAP, firmware_template=None)


def _hooked_newest_bank() -> bytes:
    """Apple's newest build with the boot hook, as a patch writes it."""
    return flash_fixtures.patched_bank(_flash_bank())


@functools.cache
def _patch_plan() -> FlashPlan:
    """Plan Patch for a stock primary bank of the newest build: only the boot hook changes."""
    return _plan_patch(_flash_inputs(_flash_bank(), _old_flash_bank()))


@functools.cache
def _patch_update_plan() -> FlashPlan:
    """Plan Patch for a stock primary bank of another build: patch writes the newest one."""
    return _plan_patch(_flash_inputs(_flash_bank(b"factory"), _old_flash_bank()))


@functools.cache
def _patch_warnings_plan() -> FlashPlan:
    """Plan Patch, forced past an invalid secondary bank, over a boot script
    this program does not know: both warnings."""
    custom = _flash_bank(b"factory", login=STOCK_LOGIN_NETBSD4_DUMMY.replace(b"operational", b"customized!"))
    broken_secondary = flash_fixtures.without_footer(_old_flash_bank())
    return _plan_patch(_flash_inputs(custom, broken_secondary), force=True)


def _patch_read_mismatch_warning_plan() -> FlashPlan:
    """Plan Patch, forced past a secondary whose footer slot read differently
    the second time: both banks are valid backups, so this is its only warning."""
    secondary = _old_flash_bank()
    misread = bytes(byte ^ 0xFF for byte in secondary[-32:])
    return _plan_patch(_flash_inputs(_flash_bank(), secondary, secondary_footer_reread=misread), force=True)


@functools.cache
def _satisfied_patch_plan() -> FlashPlan:
    """Plan Patch for a primary bank that is already patched: nothing to write."""
    return _plan_patch(_flash_inputs(_hooked_newest_bank(), _old_flash_bank(), live_login=PATCHED_LOGIN_SCRIPT))


@functools.cache
def _patch_waits_for_power_cycle_plan() -> FlashPlan:
    """Plan Patch right after a patch write, before the power cycle: the device still runs Apple's LOGIN."""
    return _plan_patch(_flash_inputs(_hooked_newest_bank(), _old_flash_bank(), live_login=STOCK_LOGIN_NETBSD4_DUMMY))


@functools.cache
def _restore_waits_for_restart_plan() -> FlashPlan:
    """Plan Restore right after a restore write, before the restart: the device still runs the boot hook."""
    primary = _flash_bank()
    inputs = _flash_inputs(primary, _old_flash_bank(), live_login=PATCHED_LOGIN_SCRIPT)
    end = flash_fixtures.bank_end_offset(primary)
    with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank", return_value=_acp_payload(primary[:end])):
        return plan_restore_apple(_flash_inspection(inputs), syap=FLASH_SYAP, firmware_template=None)


@functools.cache
def _patch_over_unrestarted_restore_plan() -> FlashPlan:
    """Plan Patch right after a restore write, before the restart: the device still runs the boot hook."""
    return _plan_patch(_flash_inputs(_flash_bank(), _old_flash_bank(), live_login=PATCHED_LOGIN_SCRIPT))


@functools.cache
def _restore_before_power_cycle_plan() -> FlashPlan:
    """Plan Restore right after a patch write, before the power cycle: the device still runs Apple's LOGIN."""
    patched = _flash_bank(login=PATCHED_LOGIN_SCRIPT)
    inputs = _flash_inputs(patched, _old_flash_bank(), live_login=STOCK_LOGIN_NETBSD4_DUMMY)
    with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank",
                    return_value=_acp_payload(b"APPLE!!!" * 8)):
        return plan_restore_apple(_flash_inspection(inputs), syap=FLASH_SYAP, firmware_template=None)


@functools.cache
def _restore_not_in_catalog_plan() -> FlashPlan:
    """Plan Restore for a stock primary that matches no build in Apple's catalog: nothing to write."""
    inspection = _flash_inspection(_flash_inputs(_flash_bank(), _old_flash_bank()))
    with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank",
                    side_effect=FirmwareNotPublishedError("The primary firmware bank matches none of the firmware")):
        return plan_restore_apple(inspection, syap=FLASH_SYAP, firmware_template=None)


@functools.cache
def _restore_plan() -> FlashPlan:
    """Plan Restore for a primary bank with the boot hook, which the device runs."""
    patched = _flash_bank(login=PATCHED_LOGIN_SCRIPT)
    inspection = _flash_inspection(_flash_inputs(patched, _old_flash_bank(), live_login=PATCHED_LOGIN_SCRIPT))
    with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank",
                    return_value=_acp_payload(b"APPLE!!!" * 8)):
        return plan_restore_apple(inspection, syap=FLASH_SYAP, firmware_template=None)


@functools.cache
def _secondary_refresh_plan() -> FlashPlan:
    """Plan Restore when the secondary bank is not a valid backup: the helper
    rewrites it from Apple's newest firmware. It does that only for the models
    in SECONDARY_REFRESH_SYAPS, which full-size banks of 116 stand in for."""
    prefix = flash_fixtures.newest_firmware_prefix()
    payload = _acp_payload(prefix, product="116")
    with (
        mock.patch("timecapsulesmb.flash_workflow.build_download_payload_for_syap", return_value=payload),
        mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank", return_value=payload),
    ):
        return plan_restore_apple(flash_fixtures.inspect_banks(), syap="116", firmware_template=None)


def _check_apple(contents: list[str], version: str | None, *, scope: str = "catalog",
                 compared: tuple[str, ...] = ()) -> dict[str, object]:
    """Check Apple Firmware from the real planner: one bank compared, the
    other unreadable, or both when several results are given, each ending with
    the bank content listed. A bank that matched nothing was compared with
    the `compared` builds."""
    if len(contents) > 1:
        second = _flash_bank(b"other")
    else:
        # A footer that fails its checksum: the bank's firmware is not read.
        unreadable = bytearray(_old_flash_bank())
        unreadable[-32] ^= 0x01
        second = bytes(unreadable)
    inspection = _flash_inspection(_flash_inputs(_flash_bank(), second))

    def matches(candidates, **_kwargs):
        assert len(candidates) == len(contents), f"{len(candidates)} candidate banks for {len(contents)} results"
        return tuple(
            BankAppleFirmwareMatch(
                bank=bank.name,
                match=_apple_firmware_match(content == "apple", version, content=content, scope=scope, compared=compared),
                content=BankContent(content.split(":")[0]),
            )
            for bank, content in zip(candidates, contents)
        )

    with mock.patch("timecapsulesmb.flash_workflow._match_apple_firmware_for_candidates", side_effect=matches):
        return _plan_result(plan_check_apple(inspection, syap=FLASH_SYAP, firmware_template=None,
                                             firmware_version=version))


def _validate_apple_restore(version: str | None, product: str | None) -> dict[str, object]:
    """Validate Apple Restore Firmware from the real planner, with the download
    stubbed."""
    primary = _flash_bank()
    # The build downloaded is the one the primary holds.
    payload = _acp_payload(primary[: flash_fixtures.bank_end_offset(primary)], version=version, product=product)
    with mock.patch("timecapsulesmb.flash_workflow.build_download_payload_for_syap", return_value=payload):
        return _plan_result(plan_download_only(_flash_inspection(_flash_inputs(primary, _old_flash_bank())),
                                               syap=FLASH_SYAP, firmware_template=None, firmware_version=version))


_VALIDATED = WriteRecord().attempting(stage="write_primary_bank").validated()


def _flash_write(plan: FlashPlan, record: WriteRecord) -> dict[str, object]:
    """A write result as the write operation records it (flash_record)."""
    bundle = SimpleNamespace(manifest={"backup_dir": BACKUP_DIR}, backup_dir=Path(BACKUP_DIR))
    with mock.patch("timecapsulesmb.services.flash.save_flash_manifest"):
        save_write_record(bundle=bundle, plan=plan, record=record)
    return contracts.flash_write_payload(bundle.manifest)


def _no_reboot(follow_up: FollowUp) -> WriteRecord:
    return _VALIDATED.without_reboot(follow_up)


def _kept_values_logs() -> list[tuple[str, str, str, bool, object]]:
    """The metadata migration's kept-values report, for mixes that together
    use every sentence key with both a count of 1 and a larger count."""
    big = OversizedValue("tdb", "/Volumes/dk2/Music/song", "com.apple.big", 41409)
    folder = OversizedValue("appledouble", "/Volumes/dk2/pass.txt.rtfd", "com.apple.ResourceFork", 64, "folder_fork")
    tiny = OversizedValue("appledouble", "/Volumes/dk2/b.rtfd", "com.apple.ResourceFork", 1, "folder_fork")
    mixes = {
        "one_folder": OversizedSummary(appledouble=1, values=[tiny], folder_forks=1),
        "one_in_place": OversizedSummary(tdb=1, values=[big], database_outcome="in_place"),
        "mixed_quarantined": OversizedSummary(tdb=1, appledouble=2, values=[big, folder, tiny], folder_forks=2,
                                              database_outcome="quarantined"),
        "many_quarantined": OversizedSummary(tdb=12, values=[big], database_outcome="quarantined"),
        "two_in_place": OversizedSummary(tdb=2, values=[big], database_outcome="in_place"),
    }
    return [
        (f"log_kept_{name}_{index}", "log", "deploy", True, line)
        for name, summary in mixes.items()
        for index, line in enumerate(_oversized_summaries(summary))
    ]


def _skipped_logs() -> list[tuple[str, str, str, bool, object]]:
    """The metadata migration's skipped-entries report: every reason with a
    count of 1 and a larger count, and a list cut short by its examples."""
    long_name = SkippedEntry("name_too_long", "/Volumes/dk2/Music/Song#7A45B.tmp")
    mixes = {
        "one_each": SkippedSummary(dict.fromkeys(("name_too_long", "not_found", "malformed", "unsupported",
                                                  "not_a_file"), 1), [
            long_name, SkippedEntry("not_found", "/Volumes/dk2/Downloads/part.tmp"),
            SkippedEntry("malformed", "/Volumes/dk2/Photos/._x.jpg"),
            SkippedEntry("unsupported", "/Volumes/dk2/Docs/._report.pdf"),
            SkippedEntry("not_a_file", "/Volumes/dk2/._link")]),
        "many": SkippedSummary({"name_too_long": 12, "not_found": 2, "malformed": 3, "unsupported": 2,
                                "not_a_file": 2}, [long_name]),
    }
    return [
        (f"log_skipped_{name}_{index}", "log", "deploy", True, line)
        for name, summary in mixes.items()
        for index, line in enumerate(_skipped_summaries(summary))
    ]


def cases() -> list[tuple[str, str, str, bool, object]]:
    """(name, event type, operation, ok, payload or Summary) for every branch."""
    version_blocked = VersionCheckResult(should_block=True, source="remote", current_version=10, local_version_code=5)
    version_current = VersionCheckResult(should_block=False, source="remote", current_version=5, local_version_code=5)
    version_unavailable = VersionCheckResult(should_block=False, source="unavailable")
    doctor_fail = [CheckResult("FAIL", "smbd is not running")]
    result = "result"
    rows: list[tuple[str, str, str, bool, object]] = [
        ("capabilities", result, "capabilities", True, contracts.capabilities_payload(
            helper_version="1.0", helper_version_code=1, operations=["doctor"],
            distribution_root="/tmp/dist", artifact_manifest_sha256=None)),
        ("operation_exited", result, "doctor", True, OPERATION_EXITED.fields()),
        ("discover", result, "discover", True, contracts.discover_payload({"devices": [{"name": "A"}, {"name": "B"}]})),
        ("validate_install_passed", result, "validate-install", True, contracts.install_validation_payload(ok=True, checks=[])),
        ("validate_install_failed", result, "validate-install", False, contracts.install_validation_payload(ok=False, checks=[])),
        ("telemetry_enabled", result, "set-telemetry", True, contracts.telemetry_preference_payload(
            install_id="id", telemetry_enabled=True, bootstrap_path="/tmp/b")),
        ("telemetry_disabled", result, "set-telemetry", True, contracts.telemetry_preference_payload(
            install_id="id", telemetry_enabled=False, bootstrap_path="/tmp/b")),
        ("version_required", result, "version-check", True, contracts.version_check_payload(version_blocked)),
        ("version_current", result, "version-check", True, contracts.version_check_payload(version_current)),
        ("version_unavailable", result, "version-check", True, contracts.version_check_payload(version_unavailable)),
        ("configure", result, "configure", True, contracts.configure_payload(
            config_path="/tmp/.env", host="root@10.0.0.2", configure_id="c", ssh_authenticated=True,
            device_syap="119", device_model="TimeCapsule8,119", compatibility=None)),
        ("settings_synchronized", result, "update-config-settings", True,
         {"config_path": "/tmp/.env", **SETTINGS_SYNCHRONIZED.fields()}),
        ("reachability_all", result, "reachability", True, contracts.reachability_payload(_reachability("PASS", "PASS"))),
        ("reachability_ssh_only", result, "reachability", True, contracts.reachability_payload(_reachability("PASS", "FAIL"))),
        ("reachability_smb_only", result, "reachability", True, contracts.reachability_payload(_reachability("FAIL", "PASS"))),
        ("reachability_unreachable", result, "reachability", True, contracts.reachability_payload(
            _reachability("FAIL", "FAIL"))),
        ("reachability_auth_failed", result, "reachability", True, contracts.reachability_payload(
            _reachability("PASS", "PASS", auth="FAIL"))),
        ("reachability_no_candidates", result, "reachability", True, contracts.reachability_payload(
            _no_reachability_candidates())),
        ("ssh_status_reachable", result, "set-ssh", True, contracts.set_ssh_payload(SetSshStatusResult(
            host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=True))),
        ("ssh_status_acp_only", result, "set-ssh", True, contracts.set_ssh_payload(SetSshStatusResult(
            host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False, ssh_port_error="Connection refused"))),
        ("ssh_status_unanswered", result, "set-ssh", True, contracts.set_ssh_payload(SetSshStatusResult(
            host="10.0.0.2", acp_port_reachable=True, ssh_port_reachable=False, ssh_port_error="timed out"))),
        ("ssh_status_unreachable", result, "set-ssh", True, contracts.set_ssh_payload(SetSshStatusResult(
            host="10.0.0.2", acp_port_reachable=False, ssh_port_reachable=False))),
        ("deploy_completed", result, "deploy", True, contracts.deploy_result_payload(payload_dir="/Volumes/dk2/.samba4")),
        ("deploy_netbsd4_followup", result, "deploy", True, contracts.deploy_result_payload(
            payload_dir="/Volumes/dk2/.samba4", netbsd4=True, message=netbsd4_activation_summary().text,
            summary=netbsd4_activation_summary())),
        ("activation_already_active", result, "activate", True, contracts.activation_result_payload(already_active=True)),
        ("activation_completed", result, "activate", True, contracts.activation_result_payload(already_active=False)),
        ("activation_followup", result, "activate", True, contracts.activation_result_payload(
            already_active=False, summary=netbsd4_activation_summary())),
        ("uninstall_completed", result, "uninstall", True, contracts.uninstall_result_payload(rebooted=True, verified=True)),
        ("uninstall_unverified", result, "uninstall", True, contracts.uninstall_result_payload(rebooted=True, verified=False)),
        ("uninstall_disks_unread", result, "uninstall", True, contracts.uninstall_result_payload(
            rebooted=True, verified=True, left=UNINSTALL_DISKS_UNREAD)),
        ("uninstall_internal_disk_missing", result, "uninstall", True, contracts.uninstall_result_payload(
            rebooted=True, verified=True, left=UNINSTALL_INTERNAL_DISK_MISSING)),
        ("uninstall_disks_not_mounted", result, "uninstall", True, contracts.uninstall_result_payload(
            rebooted=True, verified=True, left=uninstall_disks_not_mounted(("Backup",)))),
        ("uninstall_files_left", result, "uninstall", True, contracts.uninstall_result_payload(
            rebooted=True, verified=True, left=uninstall_files_left(("Data",)))),
        ("fsck_volumes", result, "fsck", True, contracts.fsck_volume_list_payload({"targets": [fsck_target_to_jsonable(FSCK_TARGET)]})),
        ("fsck_plan", result, "fsck", True, contracts.fsck_plan_payload(fsck_plan_to_jsonable(FSCK_TARGET, reboot=True, wait=True))),
        ("fsck_completed", result, "fsck", True, contracts.fsck_result_payload(
            device="/dev/dk2", mountpoint="/Volumes/dk2", returncode=0, reboot_requested=True, waited=True, verified=True)),
        ("fsck_failed", result, "fsck", False, contracts.fsck_result_payload(
            device="/dev/dk2", mountpoint="/Volumes/dk2", returncode=8, reboot_requested=True, waited=True,
            verified=True, error=fsck_failure_message(8))),
        ("fsck_crashed", result, "fsck", False, contracts.fsck_result_payload(
            device="/dev/dk2", mountpoint="/Volumes/dk2", returncode=138, reboot_requested=True, waited=True,
            verified=True, error=fsck_failure_message(138))),
        ("fsck_crashed_usb", result, "fsck", False, contracts.fsck_result_payload(
            device="/dev/dk5", mountpoint="/Volumes/dk5", returncode=138, reboot_requested=True, waited=True,
            verified=True, error=fsck_failure_message(138, builtin=False), builtin=False)),
        ("wipe_disk_completed", result, "wipe-disk", True, contracts.wipe_disk_result_payload(
            disk="wd0", volume_name="Data", new_volume_uuid="0a000000-0000-0000-0000-000000000003", offer_install=True)),
        ("doctor_passed", result, "doctor", True, contracts.doctor_payload(fatal=False, results=[])),
        ("doctor_fatal", result, "doctor", False, contracts.doctor_payload(
            fatal=True, results=doctor_fail, error="Doctor failures:\nFAIL smbd is not running")),
        # The Swift boot hook tests (BootHookTestSupport.swift) build their
        # helper replies from these flash rows by name; rename or drop one
        # there too.
        ("flash_backup", result, "flash", True, _flash_backup(_flash_bank(), _old_flash_bank())),
        # The running system booted the patched primary, so its LOGIN is patched.
        ("flash_backup_patched_primary", result, "flash", True, _flash_backup(
            _flash_bank(login=PATCHED_LOGIN_SCRIPT), _old_flash_bank(), live_login=PATCHED_LOGIN_SCRIPT)),
        # An unrecognized LOGIN in the primary bank; a secondary bank with no
        # valid footer, which the helper cannot analyze.
        ("flash_backup_unrecognized_banks", result, "flash", True, _flash_backup(
            _flash_bank(login=b""), flash_fixtures.without_footer(_old_flash_bank()))),
        ("flash_apple_stock_match", result, "flash", True, _check_apple(["apple"], None)),
        ("flash_apple_stock_match_version", result, "flash", True, _check_apple(["apple"], "7.8.1")),
        ("flash_apple_all_match", result, "flash", True, _check_apple(["apple", "apple"], None)),
        ("flash_apple_all_match_version", result, "flash", True, _check_apple(["apple", "apple"], "7.8.1")),
        ("flash_apple_check_incomplete", result, "flash", True, _check_apple(["apple", "unchecked"], "7.8.1")),
        ("flash_apple_check_incomplete_key", result, "flash", True,
         _check_apple(["apple", "unchecked:key_missing"], "7.8.1")),
        ("flash_apple_check_incomplete_unusable", result, "flash", True,
         _check_apple(["apple", "unchecked:unusable"], "7.8.1")),
        ("flash_apple_check_unrecognized", result, "flash", True, _check_apple(["unrecognized"], "7.8.1")),
        ("flash_apple_check_no_match_selected", result, "flash", True,
         _check_apple(["no_match"], "7.8.1", scope="version")),
        ("flash_apple_check_primary_unpublished", result, "flash", True, _check_apple(["no_match", "apple"], "7.8.1")),
        # The app shows the range of builds a bank that matched none was compared with.
        ("flash_apple_check_secondary_unpublished_range", result, "flash", True,
         _check_apple(["apple", "no_match"], "7.8.1", compared=("7.8.1", "7.6.9", "7.5.2"))),
        ("flash_apple_check_secondary_unpublished", result, "flash", True,
         _check_apple(["apple_with_boot_hook", "no_match"], "7.8.1")),
        ("flash_apple_check_boot_hook", result, "flash", True, _check_apple(["apple_with_boot_hook", "apple"], "7.8.1")),
        ("flash_apple_check_boot_hook_unpublished", result, "flash", True,
         _check_apple(["boot_hook_not_in_catalog", "apple"], "7.8.1")),
        ("flash_patch_satisfied_power_cycle_pending", result, "flash", True, _plan_result(_patch_waits_for_power_cycle_plan())),
        ("flash_restore_satisfied_restart_pending", result, "flash", True, _plan_result(_restore_waits_for_restart_plan())),
        ("flash_restore_not_needed_unpublished", result, "flash", True, _plan_result(_restore_not_in_catalog_plan())),
        ("flash_restore_validated", result, "flash", True, _validate_apple_restore(None, None)),
        ("flash_restore_validated_version", result, "flash", True, _validate_apple_restore("7.8.1", None)),
        ("flash_restore_validated_product", result, "flash", True, _validate_apple_restore(None, FLASH_SYAP)),
        ("flash_restore_validated_version_product", result, "flash", True, _validate_apple_restore("7.8.1", FLASH_SYAP)),
        ("flash_plan_satisfied", result, "flash", True, _plan_result(_satisfied_patch_plan())),
        ("flash_patch_write_plan", result, "flash", True, _plan_result(_patch_plan())),
        ("flash_patch_update_plan", result, "flash", True, _plan_result(_patch_update_plan())),
        ("flash_patch_plan_warnings", result, "flash", True, _plan_result(_patch_warnings_plan())),
        ("flash_patch_plan_read_mismatch_warning", result, "flash", True, _plan_result(_patch_read_mismatch_warning_plan())),
        ("flash_patch_update_validated", result, "flash", True, _flash_write(
            _patch_update_plan(), _no_reboot(FollowUp.POWER_CYCLE))),
        ("flash_restore_write_plan", result, "flash", True, _plan_result(_restore_plan())),
        ("flash_restore_secondary_write_plan", result, "flash", True, _plan_result(_secondary_refresh_plan())),
        ("flash_write_not_needed", result, "flash", True, _flash_write(_satisfied_patch_plan(), WriteRecord().not_needed())),
        ("flash_patch_write_validated", result, "flash", True, _flash_write(
            _patch_plan(), _no_reboot(FollowUp.POWER_CYCLE))),
        ("flash_patch_write_validated_running", result, "flash", True, _flash_write(
            _patch_over_unrestarted_restore_plan(), _no_reboot(FollowUp.NONE))),
        ("flash_restore_write_validated_running", result, "flash", True, _flash_write(
            _restore_before_power_cycle_plan(), _no_reboot(FollowUp.NONE))),
        # Writes that leave the device running what the flash then holds.
        ("flash_patch_write_plan_running", result, "flash", True, _plan_result(_patch_over_unrestarted_restore_plan())),
        ("flash_restore_write_plan_running", result, "flash", True, _plan_result(_restore_before_power_cycle_plan())),
        ("flash_restore_write_rebooted", result, "flash", True, _flash_write(
            _restore_plan(), _VALIDATED.reboot_requested(wait=True).rebooted())),
        ("flash_restore_write_reboot_requested", result, "flash", True, _flash_write(
            _restore_plan(), _VALIDATED.reboot_requested(wait=False))),
        ("flash_restore_write_manual_reboot", result, "flash", True, _flash_write(
            _restore_plan(), _no_reboot(FollowUp.RESTART))),
        ("flash_restore_secondary_write_validated", result, "flash", True, _flash_write(
            _secondary_refresh_plan(), _no_reboot(FollowUp.NONE))),
        # The secondary rewritten while the primary waits for its own power cycle or restart.
        ("flash_restore_secondary_write_power_cycle_pending", result, "flash", True, _flash_write(
            _secondary_refresh_plan(), _no_reboot(FollowUp.POWER_CYCLE))),
        ("flash_restore_secondary_write_restart_pending", result, "flash", True, _flash_write(
            _secondary_refresh_plan(), _no_reboot(FollowUp.RESTART))),
        # A write recorded as started and never validated. The app never gets
        # such a result (a failed write arrives as an error); this row gives
        # the contract's last branch a fixture.
        ("flash_write_completed", result, "flash", True, _flash_write(
            _patch_plan(), WriteRecord().attempting(stage="write_primary_bank"))),
    ]
    for name, ssh_result in _set_ssh_results():
        rows.append((name, result, "set-ssh", True, contracts.set_ssh_payload(ssh_result)))
    rows.extend(_kept_values_logs())
    rows.extend(_skipped_logs())
    rows.append(("log_stopped_stuck_release", "log", "deploy", True, STOPPED_STUCK_RELEASE))
    rows.append(("log_waiting_for_airport_service", "log", "deploy", True, WAITING_FOR_AIRPORT_SERVICE))
    rows.append(("log_waiting_for_previous_migration", "log", "deploy", True, WAITING_FOR_PREVIOUS_MIGRATION))
    set_aside = "/Volumes/dk2/.samba4/private/xattr.tdb.orphaned.1"
    rows.append(("log_migration_not_converted", "log", "deploy", True, migration_not_converted_summary([set_aside])))
    rows.append(("log_migration_not_removed", "log", "deploy", True,
                 migration_not_removed_summary([set_aside, set_aside.replace("dk2", "dk3")])))
    rows.append(("log_unreadable_folder", "log", "deploy", True,
                 unreadable_folder_summary("Data/MacBook Pro.incomplete/bands")))
    rows.append(("log_disk_space", "log", "deploy", True, disk_space_summary("Data", 0, 13)))
    rows.append(("log_disk_errors", "log", "deploy", True, FULL_DISK_HAS_ERRORS))
    rows.append(("log_old_copy_left", "log", "deploy", True, old_copy_left_summary("Data")))
    rows.append(("log_internal_metadata_left", "log", "deploy", True, INTERNAL_METADATA_LEFT))
    for name, summary in (
        ("usb_disk_instead", _disk_choice_summary(internal="not_listed")),
        ("usb_disk_chosen", _disk_choice_summary()),
        ("back_to_internal", _disk_choice_summary(internal="usable", builtin=True)),
        ("internal_disk_back", _disk_choice_summary(internal="usable", builtin=True, usb_agreed=True)),
    ):
        rows.append((f"log_{name}", "log", "deploy", True, summary))
    return rows


def build() -> list[dict[str, object]]:
    events: list[AppEvent] = []
    sink = EventSink(events.append, request_id="fixture")
    names: list[str] = []
    for name, kind, operation, ok, value in cases():
        names.append(name)
        if kind == "log":
            assert isinstance(value, Summary)
            sink.log(operation, value.text, summary=value)
        else:
            sink.result(operation, ok=ok, payload=value)
    return [{"name": name, "event": event.to_jsonable()} for name, event in zip(names, events)]


def render() -> str:
    return json.dumps(build(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="rewrite the fixture instead of checking it")
    args = parser.parse_args(argv)
    text = render()
    if args.write:
        FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE_PATH.write_text(text)
        return 0
    if not FIXTURE_PATH.exists() or FIXTURE_PATH.read_text() != text:
        print(f"{FIXTURE_PATH} is stale; run python -m tests.fixtures.summary_payloads --write", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
