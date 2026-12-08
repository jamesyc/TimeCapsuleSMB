from __future__ import annotations

import zlib

from dataclasses import replace
from types import SimpleNamespace
import struct
import unittest
from unittest import mock

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.flash import (
    FlashAnalysisError,
    FlashInspection,
    analyze_bank,
    sha256_hex,
)
from timecapsulesmb.flash_boot import BootState
from timecapsulesmb.flash_boot import FollowUp
from timecapsulesmb.flash_catalog import BuildOutcome
from timecapsulesmb.flash_payloads import AppleFirmwareMatch
from timecapsulesmb.flash_state import BankContent
from timecapsulesmb.flash_workflow import (
    FORCED_PAST_READ_MISMATCH,
    FORCED_WITHOUT_BACKUPS,
    REPLACES_UNRECOGNIZED_SCRIPT,
    BankAppleFirmwareMatch,
    FlashPlan,
    PatchChange,
    plan_check_apple,
    plan_download_only,
    plan_patch_primary,
    plan_restore_apple,
    require_primary_patch_ready,
    write_and_validate_plan,
    write_plan_summary,
    written_bank_problem,
    written_build_name,
)
from timecapsulesmb.integrations.acp import ACPConnectionError, ACPError, ACPFlashResult
from tests.flash_fixtures import (
    acp_flash_write,
    acpd_checksum,
    acpd_wrote,
    bank_analysis,
    bank_end_offset,
    full_broken_secondary,
    full_old_secondary,
    inspect_banks,
    make_bank,
    make_inspection,
    make_payload,
    patched_bank,
)
from timecapsulesmb.transport.ssh import SshConnection, SshError


class WrittenBankTests(unittest.TestCase):
    """What a bank must read back as after ACPd writes an image of any length."""

    PREVIOUS = make_bank(release=b"NetBSD 4.0_STABLE #0: current")

    def test_images_of_any_length_with_the_tail_erased_or_left(self) -> None:
        end = bank_end_offset(self.PREVIOUS)
        for length in (end, end - 40, end + 10):
            for erase_tail in (True, False):
                with self.subTest(length=length - end, erase_tail=erase_tail):
                    prefix = bytes(range(256)) * (length // 256) + bytes(length % 256)
                    self.assertIsNone(written_bank_problem(self.PREVIOUS, acpd_wrote(self.PREVIOUS, prefix, erase_tail=erase_tail), prefix))

    def test_what_a_wrong_read_back_says(self) -> None:
        prefix = b"P" * 200
        good = acpd_wrote(self.PREVIOUS, prefix)
        footer = len(self.PREVIOUS) - 32
        stray = bytearray(good)
        stray[250] = 0x42
        cases = [
            (good + b"x", "read back"),
            (b"Q" + good[1:], f"the firmware image does not match: read back {sha256_hex(b'Q' + prefix[1:])}, "
                              f"expected {sha256_hex(prefix)}"),
            (good[:footer] + struct.pack(">II", 0, len(prefix)) + good[footer + 8 :], "footer slot"),
            (bytes(stray), "byte 250 outside the image is neither erased nor what it was"),
            # The first byte after the image, and the first after the footer's checksum and length.
            (good[:200] + b"\x42" + good[201:], "byte 200 outside the image is neither erased nor what it was"),
            (good[: footer + 8] + b"\x42" + good[footer + 9 :],
             f"byte {footer + 8} outside the image is neither erased nor what it was"),
            (good[:-1] + b"\x42", f"byte {len(good) - 1} outside the image is neither erased nor what it was"),
        ]
        for readback, problem in cases:
            with self.subTest(problem=problem):
                self.assertIn(problem, written_bank_problem(self.PREVIOUS, readback, prefix))


def replace_namespace(namespace: SimpleNamespace, **fields: object) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(namespace), **fields})


class FlashWorkflowTests(unittest.TestCase):
    def test_patch_does_not_need_the_primarys_own_kernel_or_boot_script(self) -> None:
        # Patch replaces what the primary holds; only the build it writes must run the device's kernel.
        for primary, active in (
            (bank_analysis("primary"), False),
            (bank_analysis("primary", classification="already_patched"), True),
            (bank_analysis("primary", classification="unknown"), True),
        ):
            with self.subTest(classification=primary.login.classification, active=active):
                inspection = make_inspection(primary=primary, primary_passes_bank_checks=active)
                self.assertIs(require_primary_patch_ready(inspection), primary)

    def test_require_primary_patch_ready_rejects_bad_backup_bank(self) -> None:
        # Only the secondary is bad, in both its reads: restore can rewrite
        # it, so say so. (The inspections built here carry no footer slot.)
        with self.assertRaises(FlashAnalysisError) as invalid:
            require_primary_patch_ready(inspect_banks())
        self.assertIs(invalid.exception.code, ErrorCode.SECONDARY_BANK_INVALID)
        # A bad primary is not something restore's secondary rewrite fixes.
        with self.assertRaises(FlashAnalysisError) as raised:
            require_primary_patch_ready(make_inspection(primary_backup_valid=False))
        self.assertIn("both firmware banks must be valid backups", str(raised.exception))
        # The CLI alone can patch anyway; its next steps say how.
        self.assertEqual(raised.exception.code, ErrorCode.FLASH_PATCH_REFUSED)

    def test_require_primary_patch_ready_force_skips_the_backup_checks(self) -> None:
        primary = bank_analysis("primary")
        inspection = make_inspection(primary=primary, secondary_backup_valid=False)

        self.assertIs(require_primary_patch_ready(inspection, force=True), primary)

    def plan_patch(self, inspection: FlashInspection, image: bytes, **kwargs: object) -> tuple[FlashPlan, mock.Mock]:
        """Plan a patch whose chosen Apple build holds `image`; the hooked payload is make_payload()."""
        build = SimpleNamespace(image=image, name="Apple firmware 7.8.1")
        with mock.patch("timecapsulesmb.flash_workflow.choose_patch_build", return_value=build) as choose, \
                mock.patch("timecapsulesmb.flash_workflow.hooked_payload", return_value=make_payload()) as hook:
            plan = plan_patch_primary(inspection, syap="116", firmware_template=None, **kwargs)
        if plan.write_requested:
            hook.assert_called_once_with(build)
        else:
            # Nothing to write: the 15-second recompression is skipped.
            hook.assert_not_called()
        return plan, choose

    def test_only_a_primary_write_plan_speaks_for_the_boot_state(self) -> None:
        # A secondary rewrite leaves the primary, and what it waits for, to the boot note.
        refresh = SimpleNamespace(image_sha256="image")
        for mode, secondary, speaks in (("patch", None, True), ("restore", None, True), ("restore", refresh, False),
                                        ("check_apple", None, False), ("download_only", None, False)):
            with self.subTest(mode=mode, secondary=secondary is not None):
                plan = FlashPlan(mode=mode, target_bank=None, payload=None, apple_match=None, already_satisfied=False,
                                 secondary_refresh=secondary)
                self.assertIs(plan.speaks_for_boot_state, speaks)

    def test_a_forced_patch_warns_about_each_refusal_it_skips(self) -> None:
        secondary = full_old_secondary()
        misread = bytes(byte ^ 0xFF for byte in secondary[-32:])
        cases = [
            # Both banks are valid backups; only the second read of the secondary's footer slot differs.
            ("secondary reads disagree", inspect_banks(secondary=secondary, secondary_footer_reread=misread),
             (FORCED_PAST_READ_MISMATCH,)),
            ("secondary to rewrite", inspect_banks(secondary=full_broken_secondary()), (FORCED_WITHOUT_BACKUPS,)),
            ("nothing skipped", inspect_banks(secondary=secondary), ()),
        ]
        for name, inspection, warnings in cases:
            with self.subTest(name):
                if warnings:
                    with self.assertRaises(FlashAnalysisError):
                        self.plan_patch(inspection, b"x" * 64)
                plan, _ = self.plan_patch(inspection, b"x" * 64, force=True)
                self.assertEqual(plan.warnings, warnings)

    def test_patch_writes_the_target_build_and_says_what_it_changes(self) -> None:
        primary = bank_analysis("primary")
        inspection = make_inspection(primary=primary)
        cases = [
            # (the target build, what the write changes, what follows it)
            (primary.data[: primary.footer.end_offset], PatchChange.ADDS_HOOK, FollowUp.POWER_CYCLE),
            (b"newbuild", PatchChange.REPLACES_FIRMWARE, FollowUp.POWER_CYCLE),
        ]
        for build, change, follow in cases:
            with self.subTest(change=change.value):
                plan, choose = self.plan_patch(inspection, build, firmware_version="7.8.1")

                choose.assert_called_once_with(
                    syap="116", os_release="4.0_STABLE", firmware_template=None, firmware_version="7.8.1",
                    cache_dir=None,
                )
                self.assertTrue(plan.write_requested)
                self.assertEqual(plan.payload.expected_prefix, b"PATCHED!")
                self.assertIs(plan.patch_change, change)
                self.assertIs(plan.follow_up, follow)
                self.assertEqual(plan.to_jsonable()["patch_change"], change.value)

    def test_a_patch_that_replaces_the_firmware_needs_a_power_cycle_even_when_the_hook_runs(self) -> None:
        # After a restore and before its restart the device runs the boot hook,
        # but the old build: only adding the hook back needs nothing more.
        primary = bank_analysis("primary")
        inspection = make_inspection(primary=primary, boot=BootState.UNHOOK_WAITS_FOR_RESTART, running_login="already_patched")

        same, _ = self.plan_patch(inspection, primary.data[: primary.footer.end_offset])
        other, _ = self.plan_patch(inspection, b"newbuild")

        self.assertIs(same.follow_up, FollowUp.NONE)
        self.assertIs(other.follow_up, FollowUp.POWER_CYCLE)

    def test_a_forced_patch_says_what_it_skipped(self) -> None:
        plan, _ = self.plan_patch(inspect_banks(secondary=full_broken_secondary()), b"newbuild", force=True)

        self.assertEqual(plan.warnings, (FORCED_WITHOUT_BACKUPS,))
        self.assertEqual(plan.to_jsonable()["warnings"], [{
            "summary": "Patching is forced even though a firmware bank is not a valid copy.",
            "summary_key": "flash.plan_warning.forced_without_backups",
            "summary_args": [],
        }])
        self.assertTrue(plan.write_requested)

    def test_a_patch_over_a_boot_script_this_program_does_not_know_says_it_replaces_it(self) -> None:
        for classification, warnings in (
            ("unknown", (REPLACES_UNRECOGNIZED_SCRIPT,)),
            ("stock", ()),
            ("already_patched", ()),
        ):
            with self.subTest(classification=classification):
                plan, _ = self.plan_patch(make_inspection(primary=bank_analysis("primary", classification=classification)),
                                          b"newbuild")

                self.assertIs(plan.patch_change, PatchChange.REPLACES_FIRMWARE)
                self.assertEqual(plan.warnings, warnings)

    def test_a_patch_with_nothing_to_write_adds_no_boot_hook(self) -> None:
        patched = bank_analysis("primary", classification="already_patched")
        with mock.patch("timecapsulesmb.flash_workflow.compare_bank_with_build", return_value=BuildOutcome.MATCHED_WITH_HOOK):
            plan, _ = self.plan_patch(make_inspection(primary=patched), b"newbuild")

        self.assertTrue(plan.already_satisfied)
        self.assertIsNone(plan.payload)
        self.assertIsNone(plan.patch_change)

    def test_a_build_that_does_not_fit_the_bank_is_refused_before_the_hook_is_added(self) -> None:
        primary = bank_analysis("primary")
        build = SimpleNamespace(image=b"x" * (primary.size - 31), name="Apple firmware 7.8.1")
        with mock.patch("timecapsulesmb.flash_workflow.choose_patch_build", return_value=build), \
                mock.patch("timecapsulesmb.flash_workflow.hooked_payload") as hook:
            with self.assertRaisesRegex(FlashAnalysisError, "does not fit the primary bank") as raised:
                plan_patch_primary(make_inspection(primary=primary), syap="116", firmware_template=None)
        hook.assert_not_called()
        self.assertEqual(raised.exception.code, ErrorCode.FLASH_FIRMWARE_INCOMPATIBLE)

    def test_the_largest_build_that_fits_leaves_a_byte_before_the_footer(self) -> None:
        # find_footer needs the image to end before the footer slot.
        primary = bank_analysis("primary")
        for size, fits in ((primary.size - 33, True), (primary.size - 32, False)):
            build = SimpleNamespace(image=b"x" * size, name="Apple firmware 7.8.1")
            with self.subTest(size=size), \
                    mock.patch("timecapsulesmb.flash_workflow.choose_patch_build", return_value=build), \
                    mock.patch("timecapsulesmb.flash_workflow.hooked_payload", return_value=make_payload()):
                if fits:
                    self.assertFalse(plan_patch_primary(make_inspection(primary=primary), syap="116",
                                                        firmware_template=None).already_satisfied)
                else:
                    with self.assertRaisesRegex(FlashAnalysisError, "does not fit the primary bank"):
                        plan_patch_primary(make_inspection(primary=primary), syap="116", firmware_template=None)

    def test_a_primary_this_program_cannot_read_is_not_patched(self) -> None:
        inspection = make_inspection()
        unread = replace(inspection, primary=replace(inspection.primary, analysis=None, error="no gzip member"))
        with mock.patch("timecapsulesmb.flash_workflow.choose_patch_build") as choose:
            with self.assertRaisesRegex(FlashAnalysisError, "primary firmware bank could not be analyzed") as raised:
                plan_patch_primary(unread, force=True, syap="116", firmware_template=None)
        choose.assert_not_called()
        # AirPort Utility can write Apple's firmware over it; this program cannot check a write.
        self.assertEqual(raised.exception.code, ErrorCode.FLASH_BANK_UNREADABLE)

    def test_restore_refuses_a_primary_this_program_cannot_read(self) -> None:
        # The secondary's case, with a real inspection, is in test_flash_secondary.
        inspection = make_inspection()
        unread = replace(inspection, primary=replace(inspection.primary, analysis=None, backup_valid=False,
                                                     error="no gzip member"))
        with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank") as build:
            with self.assertRaisesRegex(FlashAnalysisError, "primary firmware bank could not be analyzed") as raised:
                plan_restore_apple(unread, syap="116", firmware_template=None)
        build.assert_not_called()
        self.assertEqual(raised.exception.code, ErrorCode.FLASH_BANK_UNREADABLE)

    def test_check_apple_compares_every_bank_it_can_read(self) -> None:
        # A bank's own checks say whether the device could run it, not whether its bytes are Apple's.
        match = AppleFirmwareMatch(True, "template", None, "116", "7.8.1", "sha", "inner", 8, "key", 116, 0x70801)
        inspection = make_inspection(primary_passes_bank_checks=False, secondary_passes_bank_checks=False)
        with mock.patch("timecapsulesmb.flash_workflow.find_apple_firmware_match", return_value=match) as find:
            plan = plan_check_apple(inspection, syap="116", firmware_template=None)

        self.assertEqual([call.args[0].name for call in find.call_args_list], ["primary", "secondary"])
        self.assertEqual([result.bank for result in plan.apple_matches], ["primary", "secondary"])

    def test_check_apple_with_no_readable_bank_refuses_with_the_boot_states_own_code(self) -> None:
        # What that means for starting the device comes first.
        cases = [
            (BootState.NOTHING_BOOTABLE, ErrorCode.FLASH_NO_BOOTABLE_BANK),
            (BootState.READS_DISAGREE, ErrorCode.FLASH_READS_DISAGREE),
            (BootState.IN_SYNC, ErrorCode.FLASH_BANK_UNREADABLE),
        ]
        for state, code in cases:
            inspection = make_inspection(boot=state)
            unread = replace(
                inspection,
                primary=replace(inspection.primary, analysis=None, backup_valid=False, error="no gzip member"),
                secondary=replace(inspection.secondary, analysis=None, backup_valid=False, error="no gzip member"),
            )
            with self.subTest(state=state.value), \
                    mock.patch("timecapsulesmb.flash_workflow.find_apple_firmware_match") as find:
                with self.assertRaises(FlashAnalysisError) as raised:
                    plan_check_apple(unread, syap="116", firmware_template=None)
            find.assert_not_called()
            self.assertIs(raised.exception.code, code)

    def test_restore_and_check_plans_cover_already_satisfied_states(self) -> None:
        payload = make_payload(expected_prefix=b"abcdefgh")
        match = AppleFirmwareMatch(True, "template", None, "116", "7.8.1", "sha", "inner", 8, "key", 116, 0x70801)

        with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank", return_value=payload):
            restore_plan = plan_restore_apple(make_inspection(), syap="116", firmware_template=None)
        with mock.patch("timecapsulesmb.flash_workflow.find_apple_firmware_match", return_value=match):
            check_plan = plan_check_apple(make_inspection(), syap="116", firmware_template=None)

        self.assertTrue(restore_plan.already_satisfied)
        self.assertFalse(restore_plan.write_requested)
        self.assertIs(restore_plan.follow_up, FollowUp.NONE)
        self.assertEqual(write_plan_summary(restore_plan.to_jsonable()).key, "flash_plan_already_satisfied")
        self.assertTrue(check_plan.already_satisfied)
        self.assertFalse(check_plan.write_requested)

    def test_a_check_leaves_nothing_to_do_exactly_when_it_is_complete(self) -> None:
        # As the app's title says: an unlisted backup bank is fine, a bank not checked is not.
        apple = AppleFirmwareMatch(True, "template", None, "116", "7.8.1", "sha", "inner", 8, "key", 116, 0x70801)
        cases = [
            ((BankContent.APPLE, BankContent.NO_MATCH), True),
            ((BankContent.APPLE_WITH_BOOT_HOOK, BankContent.APPLE), True),
            ((BankContent.APPLE, BankContent.UNCHECKED), False),
            ((BankContent.UNRECOGNIZED, BankContent.APPLE), False),
        ]
        for contents, satisfied in cases:
            matches = tuple(
                BankAppleFirmwareMatch(bank=bank, match=apple, content=content)
                for bank, content in zip(("primary", "secondary"), contents)
            )
            with self.subTest(contents=[content.value for content in contents]), \
                    mock.patch("timecapsulesmb.flash_workflow._match_apple_firmware_for_candidates", return_value=matches):
                plan = plan_check_apple(make_inspection(secondary_passes_bank_checks=True), syap="116",
                                        firmware_template=None)
            self.assertIs(plan.already_satisfied, satisfied)

    def test_a_satisfied_restore_beside_a_pending_restart_says_to_restart(self) -> None:
        payload = make_payload(expected_prefix=b"abcdefgh")
        inspection = make_inspection(boot=BootState.UNHOOK_WAITS_FOR_RESTART)
        with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank", return_value=payload):
            plan = plan_restore_apple(inspection, syap="116", firmware_template=None)

        self.assertTrue(plan.already_satisfied)
        self.assertIs(plan.follow_up, FollowUp.RESTART)
        self.assertTrue(plan.restart_follows)
        self.assertEqual(write_plan_summary(plan.to_jsonable()).key, "flash.restore_satisfied_restart_pending")

    def test_restore_with_an_unknown_running_script_restarts_only_after_a_write(self) -> None:
        # Not knowing what the device runs, a write asks for the restart that
        # is sure to finish it; with nothing written, nothing is asked.
        inspection = make_inspection(boot=BootState.UNKNOWN, running_login=None)
        cases = [(b"PATCHED!", False, FollowUp.RESTART), (b"abcdefgh", True, FollowUp.NONE)]
        for prefix, satisfied, follow in cases:
            with self.subTest(satisfied=satisfied), mock.patch(
                "timecapsulesmb.flash_workflow.build_restore_payload_for_bank",
                return_value=make_payload(expected_prefix=prefix),
            ):
                plan = plan_restore_apple(inspection, syap="116", firmware_template=None)
            self.assertIs(plan.already_satisfied, satisfied)
            self.assertIs(plan.follow_up, follow)

    def test_download_only_reports_the_bank_the_device_starts(self) -> None:
        # Both banks pass their checks; the bootloader decides which one is "the" bank.
        primary = bank_analysis("primary", data=b"PRIMARY!" * 2 + b"\xff" * 48)
        secondary = bank_analysis("secondary", data=b"SECOND!!" * 2 + b"\xff" * 48)
        payload = make_payload(expected_prefix=b"SECOND!!")
        cases = [
            (BootState.IN_SYNC, "primary", False),
            (BootState.PRIMARY_DAMAGED, "secondary", True),
            # Nothing is claimed about which bank starts: matched only when every bank is.
            (BootState.READS_DISAGREE, None, False),
        ]
        for state, target, matched in cases:
            inspection = make_inspection(primary=primary, secondary=secondary, boot=state, secondary_passes_bank_checks=True)
            with self.subTest(state=state.value), \
                    mock.patch("timecapsulesmb.flash_workflow.build_download_payload_for_syap", return_value=payload):
                plan = plan_download_only(inspection, syap="116", firmware_template=None)
            self.assertEqual(plan.target_name, target)
            self.assertIs(plan.apple_match.matched, matched)
            self.assertEqual([result.match.matched for result in plan.apple_matches], [False, True])
            self.assertFalse(plan.already_satisfied)

    def test_download_only_matches_a_bank_only_when_it_is_the_whole_build(self) -> None:
        # A bank that only starts with the build holds a longer image: another build.
        secondary = bank_analysis("secondary", data=b"SECOND!!" * 2 + b"\xff" * 48)
        inspection = make_inspection(secondary=secondary, secondary_passes_bank_checks=True)
        for prefix, matched in ((b"SECOND!!", True), (b"SECOND", False)):
            with self.subTest(prefix=prefix), mock.patch(
                "timecapsulesmb.flash_workflow.build_download_payload_for_syap", return_value=make_payload(expected_prefix=prefix),
            ):
                plan = plan_download_only(inspection, syap="116", firmware_template=None)
            self.assertEqual([result.match.matched for result in plan.apple_matches if result.bank == "secondary"], [matched])

    def test_plan_restore_writes_the_primary_while_the_device_still_runs_its_old_build(self) -> None:
        # The primary is the bank the device starts and the only one ACPd can
        # write, even when both banks pass and a patch still waits for its power cycle.
        payload = make_payload()
        inspection = make_inspection(secondary_passes_bank_checks=True, boot=BootState.HOOK_WAITS_FOR_POWER_CYCLE)
        with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank", return_value=payload) as build:
            plan = plan_restore_apple(inspection, syap="116", firmware_template=None)

        self.assertEqual(plan.target_bank.name, "primary")
        self.assertEqual(plan.warnings, ())
        self.assertIs(plan.boot, inspection.boot)
        build.assert_called_once_with(
            inspection.primary.analysis, syap="116", firmware_template=None, firmware_version=None, cache_dir=None,
        )

    def test_plan_restore_does_not_need_the_primary_to_pass_its_kernel_check(self) -> None:
        # A primary whose kernel differs from the running one is still the bank to restore.
        payload = make_payload()
        inspection = make_inspection(primary_passes_bank_checks=False)

        with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank", return_value=payload):
            plan = plan_restore_apple(inspection, syap="116", firmware_template=None)

        self.assertEqual(plan.target_bank.name, "primary")

    def test_writes_refuse_a_primary_that_would_not_start(self) -> None:
        cases = [
            (BootState.PRIMARY_DAMAGED, ErrorCode.FLASH_PRIMARY_DAMAGED),
            (BootState.NOTHING_BOOTABLE, ErrorCode.FLASH_NO_BOOTABLE_BANK),
            # Which bank starts is not known.
            (BootState.READS_DISAGREE, ErrorCode.FLASH_READS_DISAGREE),
        ]
        for state, code in cases:
            inspection = make_inspection(boot=state)
            plans = [
                ("patch", lambda: plan_patch_primary(inspection, syap="116", firmware_template=None)),
                # Not even forced: the bootloader skips that bank.
                ("forced patch", lambda: plan_patch_primary(inspection, force=True, syap="116", firmware_template=None)),
                ("restore", lambda: plan_restore_apple(inspection, syap="116", firmware_template=None)),
            ]
            for name, plan in plans:
                with self.subTest(state=state.value, plan=name):
                    with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank") as restore_build, \
                            mock.patch("timecapsulesmb.flash_workflow.choose_patch_build") as patch_build:
                        with self.assertRaises(FlashAnalysisError) as raised:
                            plan()
                    self.assertEqual(raised.exception.code, code)
                    restore_build.assert_not_called()
                    patch_build.assert_not_called()

    def test_a_satisfied_patch_beside_a_pending_power_cycle_says_to_unplug(self) -> None:
        from tests.flash_fixtures import STOCK, analysis, build_of

        inspection = make_inspection(primary=analysis(patched_bank(STOCK)), boot=BootState.HOOK_WAITS_FOR_POWER_CYCLE)
        plan, _ = self.plan_patch(inspection, build_of(STOCK))

        self.assertTrue(plan.already_satisfied)
        self.assertIs(plan.follow_up, FollowUp.POWER_CYCLE)
        self.assertFalse(plan.restart_follows)
        self.assertEqual(plan.to_jsonable()["boot"],
                         {"state": "hook_waits_for_power_cycle", "needs_attention": True, "refusal_code": None})
        self.assertEqual(write_plan_summary(plan.to_jsonable()).key, "flash.patch_satisfied_power_cycle_pending")

    def write_plan(self, *, prefix: bytes = b"PATCHED!" * 8) -> tuple[FlashPlan, bytes]:
        data = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
        active = analyze_bank(name="primary", device="/dev/rflash0.raw", data=data, acp_checksum=acpd_checksum(data),
                              os_release="4.0_STABLE")
        plan = FlashPlan("patch", active, make_payload(expected_prefix=prefix), None, False)
        return plan, acpd_wrote(data, prefix)

    def test_a_build_is_named_by_a_value_that_fills_translated_text(self) -> None:
        # The version, else the file's name; never English words, which would land inside a translation.
        self.assertEqual(written_build_name({"template_version": "7.8.1", "template_source": "http://x/a.basebinary"}), "7.8.1")
        self.assertEqual(written_build_name({"template_version": None, "template_source": "/Users/x/TC-7.8.1.basebinary"}),
                         "TC-7.8.1.basebinary")
        self.assertEqual(written_build_name({"template_version": " ", "template_source": ""}), "")
        self.assertEqual(written_build_name(None), "")

    def test_write_and_validate_plan_rejects_missing_payload(self) -> None:
        with self.assertRaisesRegex(FlashAnalysisError, "no write payload"):
            write_and_validate_plan(
                connection=SshConnection("root@10.0.0.2", "pw", "-o test"),
                acp_host="10.0.0.2",
                plan=FlashPlan("patch", bank_analysis("primary"), None, None, False),
                os_release="4.0",
                flash_firmware_bank_func=mock.Mock(),
                dump_remote_bank_func=mock.Mock(),
                get_property_int_func=mock.Mock(),
                timeout=30,
            )

    def test_write_and_validate_plan_writes_only_the_primary(self) -> None:
        payload = make_payload()
        flash = mock.Mock()
        with self.assertRaisesRegex(FlashAnalysisError, "ACPd writes only the primary"):
            write_and_validate_plan(
                connection=SshConnection("root@10.0.0.2", "pw", "-o test"),
                acp_host="10.0.0.2",
                plan=FlashPlan("restore", bank_analysis("secondary"), payload, None, False),
                os_release="4.0",
                flash_firmware_bank_func=flash,
                dump_remote_bank_func=mock.Mock(),
                get_property_int_func=mock.Mock(),
                timeout=30,
            )
        flash.assert_not_called()

    def test_every_failure_once_the_write_is_sent_says_it_is_not_verified(self) -> None:
        # From the ACP command on, the primary may have changed: each failure
        # sends the user to inspect the banks before any restart.
        plan, readback = self.write_plan()
        sent = acp_flash_write(ACPFlashResult(0x26, b"ok"))
        cks1 = mock.Mock(return_value=0x11111111)
        checked = SimpleNamespace(acp_checksum_matches=True,
                                  login=SimpleNamespace(classification="stock"), footer=SimpleNamespace(checksum=0x11111111))
        cases = [
            ("command", dict(flash=acp_flash_write(fails=ACPError("bad write"))), None, "ACP flash command failed: bad write"),
            ("read-back over SSH", dict(dump=mock.Mock(side_effect=SshError("rc=255"))), None,
             "primary firmware bank could not be read back after the ACP write: rc=255"),
            ("image", dict(dump=mock.Mock(return_value=b"WRONG!!!" + readback[8:])), None,
             "does not hold what was written(.|\n)*the firmware image does not match"),
            ("length", dict(dump=mock.Mock(return_value=readback + b"extra")), None, "does not hold what was written"),
            ("cks1 read", dict(cks1=mock.Mock(side_effect=ACPError("no cks"))), None, "ACP checksum property cks1 read failed"),
            ("analysis", {}, mock.Mock(side_effect=FlashAnalysisError("no gzip member")),
             "read-back firmware bank could not be analyzed: no gzip member"),
            ("cks1", {}, mock.Mock(return_value=replace_namespace(checked, acp_checksum_matches=False)), "ACP cks1 does not match"),
            ("boot script", {}, mock.Mock(return_value=checked), "LOGIN classification is not the expected one.\nGot stock"),
        ]
        for name, funcs, analyze, expected_error in cases:
            with self.subTest(name):
                with mock.patch("timecapsulesmb.flash_workflow.analyze_bank", analyze or analyze_bank), \
                        self.assertRaisesRegex(FlashAnalysisError, expected_error) as raised:
                    write_and_validate_plan(
                        connection=SshConnection("root@10.0.0.2", "pw", "-o test"),
                        acp_host="10.0.0.2",
                        plan=plan,
                        os_release="4.0",
                        flash_firmware_bank_func=funcs.get("flash", sent),
                        dump_remote_bank_func=funcs.get("dump", mock.Mock(return_value=readback)),
                        get_property_int_func=funcs.get("cks1", cks1),
                        timeout=30,
                    )
                self.assertEqual(raised.exception.code, ErrorCode.FLASH_WRITE_NOT_VERIFIED)

    def test_the_write_callbacks_come_just_before_the_acp_write_and_once_it_answers(self) -> None:
        plan, readback = self.write_plan()
        events: list[str] = []
        analysis = SimpleNamespace(acp_checksum_matches=True, footer=SimpleNamespace(checksum=0x11111111),
                                   login=SimpleNamespace(classification="already_patched"))

        def write(target_plan: FlashPlan, flash: mock.Mock) -> None:
            with mock.patch("timecapsulesmb.flash_workflow.analyze_bank", return_value=analysis):
                write_and_validate_plan(
                    connection=SshConnection("root@10.0.0.2", "pw", "-o test"),
                    acp_host="10.0.0.2",
                    plan=target_plan,
                    os_release="4.0",
                    flash_firmware_bank_func=flash,
                    dump_remote_bank_func=mock.Mock(side_effect=lambda *_a, **_k: events.append("read back") or readback),
                    get_property_int_func=mock.Mock(return_value=0x11111111),
                    timeout=30,
                    on_writing=lambda: events.append("writing"),
                    on_written=lambda: events.append("written"),
                )

        write(plan, mock.Mock(side_effect=lambda *_a, on_sending, **_k: on_sending() or events.append("acp write")
                              or ACPFlashResult(0x26, b"ok")))
        self.assertEqual(events, ["writing", "acp write", "written", "read back"])

        # A plan refused before anything is sent starts no write.
        events.clear()
        secondary = FlashPlan("patch", bank_analysis("secondary"), plan.payload, None, False)
        with self.assertRaisesRegex(FlashAnalysisError, "ACPd writes only the primary"):
            write(secondary, mock.Mock())
        self.assertEqual(events, [])

    def test_a_connection_acpd_refuses_writes_nothing(self) -> None:
        # Nothing reached ACPd: the primary is as it was, so the write never
        # started and the backup still describes the banks.
        plan, _readback = self.write_plan()
        events: list[str] = []
        dump = mock.Mock()
        with self.assertRaises(FlashAnalysisError) as raised:
            write_and_validate_plan(
                connection=SshConnection("root@10.0.0.2", "pw", "-o test"),
                acp_host="10.0.0.2",
                plan=plan,
                os_release="4.0",
                flash_firmware_bank_func=acp_flash_write(refused=ACPConnectionError(
                    "Could not connect to ACP on 10.0.0.2:5009: [Errno 61] Connection refused")),
                dump_remote_bank_func=dump,
                get_property_int_func=mock.Mock(),
                timeout=30,
                on_writing=lambda: events.append("writing"),
                on_written=lambda: events.append("written"),
            )

        self.assertEqual(raised.exception.code, ErrorCode.REMOTE_ERROR)
        self.assertIn("so nothing was written: Could not connect to ACP", str(raised.exception))
        self.assertEqual(events, [])
        dump.assert_not_called()

    def test_one_misread_of_acpds_cks1_after_the_write_is_read_again(self) -> None:
        # ACPd's checksum is its own read of the bank, which can misread once.
        plan, readback = self.write_plan()
        right = zlib.adler32(plan.payload.expected_prefix) & 0xFFFFFFFF  # type: ignore[union-attr]

        def analyzed(**kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(acp_checksum_matches=kwargs["acp_checksum"] == right, footer=SimpleNamespace(checksum=right),
                                   login=SimpleNamespace(classification=plan.payload.expected_login_classification))  # type: ignore[union-attr]

        for reads, verified in (([right], True), ([right ^ 1, right], True), ([right ^ 1, right ^ 1], False)):
            with self.subTest(reads=[hex(value) for value in reads]):
                cks1 = mock.Mock(side_effect=reads)

                def write() -> dict[str, object]:
                    with mock.patch("timecapsulesmb.flash_workflow.analyze_bank", side_effect=analyzed):
                        return write_and_validate_plan(
                            connection=SshConnection("root@10.0.0.2", "pw", "-o test"),
                            acp_host="10.0.0.2",
                            plan=plan,
                            os_release="4.0",
                            flash_firmware_bank_func=acp_flash_write(ACPFlashResult(0x26, b"ok")),
                            dump_remote_bank_func=mock.Mock(return_value=readback),
                            get_property_int_func=cks1,
                            timeout=30,
                        )

                if verified:
                    self.assertEqual(write()["bank"], "primary")
                else:
                    with self.assertRaisesRegex(FlashAnalysisError, "ACP cks1 does not match") as raised:
                        write()
                    self.assertEqual(raised.exception.code, ErrorCode.FLASH_WRITE_NOT_VERIFIED)
                self.assertEqual(cks1.call_count, len(reads))

    def test_a_read_back_that_misreads_once_is_read_again(self) -> None:
        # Some units' flash reads differently from one read to the next.
        plan, readback = self.write_plan()
        misread = b"WRONG!!!" + readback[8:]
        analysis = SimpleNamespace(acp_checksum_matches=True, footer=SimpleNamespace(checksum=0x11111111),
                                   login=SimpleNamespace(classification="already_patched"))

        def write(dump: mock.Mock) -> dict[str, object]:
            with mock.patch("timecapsulesmb.flash_workflow.analyze_bank", return_value=analysis):
                return write_and_validate_plan(
                    connection=SshConnection("root@10.0.0.2", "pw", "-o test"),
                    acp_host="10.0.0.2",
                    plan=plan,
                    os_release="4.0",
                    flash_firmware_bank_func=mock.Mock(return_value=ACPFlashResult(0x26, b"ok")),
                    dump_remote_bank_func=dump,
                    get_property_int_func=mock.Mock(return_value=0x11111111),
                    timeout=30,
                )

        once = mock.Mock(side_effect=[misread, readback])
        self.assertEqual(write(once)["readback_sha256"], sha256_hex(readback))
        self.assertEqual(once.call_count, 2)
        good = mock.Mock(return_value=readback)
        write(good)
        self.assertEqual(good.call_count, 1)
        twice = mock.Mock(return_value=misread)
        with self.assertRaisesRegex(FlashAnalysisError, "does not hold what was written") as raised:
            write(twice)
        self.assertEqual(twice.call_count, 2)
        self.assertEqual(raised.exception.code, ErrorCode.FLASH_WRITE_NOT_VERIFIED)
        # A read that fails over SSH is read again the same way.
        dropped = mock.Mock(side_effect=[SshError("connection reset"), readback])
        self.assertEqual(write(dropped)["readback_sha256"], sha256_hex(readback))
        self.assertEqual(dropped.call_count, 2)
        lost = mock.Mock(side_effect=SshError("connection reset"))
        with self.assertRaisesRegex(FlashAnalysisError, "could not be read back after the ACP write") as raised:
            write(lost)
        self.assertEqual(lost.call_count, 2)
        self.assertEqual(raised.exception.code, ErrorCode.FLASH_WRITE_NOT_VERIFIED)

    def test_write_and_validate_plan_returns_summary_on_success(self) -> None:
        plan, readback = self.write_plan()
        readback_analysis = SimpleNamespace(
            acp_checksum_matches=True,
            login=SimpleNamespace(classification="already_patched"),
            footer=SimpleNamespace(checksum=0x11111111),
        )

        with mock.patch("timecapsulesmb.flash_workflow.analyze_bank", return_value=readback_analysis):
            result = write_and_validate_plan(
                connection=SshConnection("root@10.0.0.2", "pw", "-o test"),
                acp_host="10.0.0.2",
                plan=plan,
                os_release="4.0",
                flash_firmware_bank_func=mock.Mock(return_value=ACPFlashResult(0x26, b"reply")),
                dump_remote_bank_func=mock.Mock(return_value=readback),
                get_property_int_func=mock.Mock(return_value=0x11111111),
                timeout=30,
            )

        self.assertEqual(result["mode"], "patch")
        self.assertEqual(result["bank"], "primary")
        self.assertEqual(result["login_classification"], "already_patched")


if __name__ == "__main__":
    unittest.main()
