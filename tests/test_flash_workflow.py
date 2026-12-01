from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.flash import (
    BankAnalysis,
    BankInspection,
    FlashAnalysisError,
    FlashInspection,
    FooterInfo,
    GzipMemberInfo,
    LoginInfo,
    PatchBuildInfo,
    sha256_hex,
)
from timecapsulesmb.flash_boot import BootInfo, BootState
from timecapsulesmb.flash_payloads import AcpFlashPayload, AppleFirmwareMatch
from timecapsulesmb.flash_workflow import (
    FlashPlan,
    NoBootableBankError,
    PrimaryBankDamagedError,
    expected_bank_after_write,
    plan_check_apple,
    plan_patch_primary,
    plan_restore_apple,
    SecondaryBankInvalidError,
    require_primary_patch_ready,
    write_and_validate_plan,
)
from timecapsulesmb.integrations.acp import ACPError, ACPFlashResult
from tests.flash_fixtures import inspect_full_banks
from timecapsulesmb.transport.ssh import SshConnection


def make_bank(
    name: str = "primary",
    *,
    classification: str = "stock",
    acp_checksum_matches: bool | None = True,
    patch: PatchBuildInfo | None = None,
    patch_error: str | None = None,
    data: bytes | None = None,
) -> BankAnalysis:
    data = data or b"abcdefghABCDEFGH"
    return BankAnalysis(
        name=name,
        device=f"/dev/{name}",
        data=data,
        sha256=sha256_hex(data),
        size=len(data),
        footer=FooterInfo(offset=12, checksum=0x12345678, end_offset=8),
        acp_checksum=0x12345678,
        acp_checksum_matches=acp_checksum_matches,
        gzip_member=GzipMemberInfo(offset=0, consumed_length=8, decompressed=b"login"),
        decompressed_sha256=sha256_hex(b"login"),
        login=LoginInfo(classification=classification, offset=0, length=5, sha256=sha256_hex(b"login"), match_count=1),
        kernel_identity_match=True,
        kernel_identity_detail="matched",
        bank_check_failures=(),
        patch=patch,
        patch_error=patch_error,
    )


def make_patch(bank: BankAnalysis) -> PatchBuildInfo:
    return PatchBuildInfo(
        target_bank_sha256=bank.sha256,
        patched_image_sha256=sha256_hex(b"patched"),
        patched_gzip_length=7,
        compression_method="test",
        changed_range_start=0,
        changed_range_end=7,
        footer_checksum=0x11111111,
        target_bank=b"patched",
    )


def make_inspection(
    *,
    primary: BankAnalysis | None = None,
    secondary: BankAnalysis | None = None,
    primary_backup_valid: bool = True,
    secondary_backup_valid: bool = True,
    primary_passes_bank_checks: bool = True,
    secondary_passes_bank_checks: bool = False,
    boot: BootState = BootState.IN_SYNC,
    starts_from: str = "primary",
) -> FlashInspection:
    primary = primary or make_bank("primary", patch=make_patch(make_bank("primary")))
    secondary = secondary or make_bank("secondary")

    def inspection(bank: BankAnalysis, valid: bool, candidate: bool) -> BankInspection:
        return BankInspection(
            name=bank.name,
            device=f"/dev/{bank.name}",
            size=bank.size,
            sha256=bank.sha256,
            acp_checksum=bank.acp_checksum,
            analysis=bank,
            backup_valid=valid,
            backup_failures=() if valid else (f"bad {bank.name}",),
            passes_bank_checks=candidate,
            bank_check_failures=() if candidate else ("not active",),
            error=None,
            stored_footer_matches_data=valid,
            stored_footer_checksum=bank.footer.checksum,
        )

    return FlashInspection(
        primary=inspection(primary, primary_backup_valid, primary_passes_bank_checks),
        secondary=inspection(secondary, secondary_backup_valid, secondary_passes_bank_checks),
        boot=BootInfo(boot, None if boot is BootState.NOTHING_BOOTABLE else starts_from),
    )


def make_payload(*, expected_prefix: bytes = b"PATCHED!") -> AcpFlashPayload:
    return AcpFlashPayload(
        data=b"payload",
        expected_prefix=expected_prefix,
        expected_login_classification="already_patched",
        template_source="template",
        template_path=Path("/tmp/template.basebinary"),
        template_product_id="116",
        template_version="7.8.1",
        template_sha256=sha256_hex(b"template"),
        payload_sha256=sha256_hex(b"payload"),
        key_id="test-key",
        inner_model=116,
        inner_version=0x00070801,
        inner_payload_size=len(expected_prefix),
    )


class FlashWorkflowTests(unittest.TestCase):
    def test_require_primary_patch_ready_rejects_primary_that_is_not_active(self) -> None:
        with self.assertRaisesRegex(FlashAnalysisError, "primary is not an active firmware candidate"):
            require_primary_patch_ready(make_inspection(primary_passes_bank_checks=False))

    def test_require_primary_patch_ready_rejects_bad_backup_bank(self) -> None:
        # Only the secondary is bad, in both its reads: restore can rewrite
        # it, so say so. (The inspections built here carry no footer slot.)
        with self.assertRaises(SecondaryBankInvalidError) as invalid:
            require_primary_patch_ready(inspect_full_banks())
        self.assertEqual(invalid.exception.code, ErrorCode.SECONDARY_BANK_INVALID)
        # A bad primary is not something restore's secondary rewrite fixes.
        with self.assertRaises(FlashAnalysisError) as raised:
            require_primary_patch_ready(make_inspection(primary_backup_valid=False))
        self.assertNotIsInstance(raised.exception, SecondaryBankInvalidError)
        self.assertIn("both firmware banks must be valid backups", str(raised.exception))
        # The CLI alone can patch anyway; its next steps say how.
        self.assertEqual(raised.exception.code, ErrorCode.FLASH_PATCH_REFUSED)

    def test_require_primary_patch_ready_force_skips_selection_checks(self) -> None:
        primary = make_bank("primary", patch=make_patch(make_bank("primary")))
        inspection = make_inspection(primary=primary, secondary_backup_valid=False, primary_passes_bank_checks=False)

        self.assertIs(require_primary_patch_ready(inspection, force=True), primary)

    def test_require_primary_patch_ready_covers_login_and_patch_states(self) -> None:
        patched = make_bank("primary", classification="already_patched")
        self.assertIs(require_primary_patch_ready(make_inspection(primary=patched)), patched)

        with self.assertRaisesRegex(FlashAnalysisError, "LOGIN classification unknown"):
            require_primary_patch_ready(make_inspection(primary=make_bank("primary", classification="unknown")))

        with self.assertRaisesRegex(FlashAnalysisError, "no patch candidate: too large"):
            require_primary_patch_ready(make_inspection(primary=make_bank("primary", patch=None, patch_error="too large")))

    def test_plan_patch_primary_respects_force_warnings_and_noop(self) -> None:
        patched = make_bank("primary", classification="already_patched")
        plan = plan_patch_primary(
            make_inspection(primary=patched, secondary_backup_valid=False, primary_passes_bank_checks=False),
            force=True,
            syap="116",
            firmware_template=None,
        )

        self.assertTrue(plan.already_satisfied)
        self.assertFalse(plan.write_requested)
        self.assertEqual(plan.warnings, (
            "patch forced despite one or more invalid backup banks",
            "patch forced even though the primary bank did not pass active-candidate checks",
        ))

    def test_plan_patch_primary_builds_payload_for_stock_primary(self) -> None:
        base = make_bank("primary")
        primary = make_bank("primary", patch=make_patch(base))
        payload = make_payload()

        with mock.patch("timecapsulesmb.flash_workflow.build_patch_payload_for_bank", return_value=payload) as build:
            plan = plan_patch_primary(make_inspection(primary=primary), syap="116", firmware_template=None)

        build.assert_called_once_with(primary, syap="116", firmware_template=None, firmware_version=None, cache_dir=None)
        self.assertTrue(plan.write_requested)
        self.assertIs(plan.payload, payload)

    def test_restore_and_check_plans_cover_already_satisfied_states(self) -> None:
        payload = make_payload(expected_prefix=b"abcdefgh")
        match = AppleFirmwareMatch(True, "template", None, "116", "7.8.1", "sha", "inner", 8, "key", 116, 0x70801)

        with mock.patch("timecapsulesmb.flash_workflow.build_restore_payload_for_bank", return_value=payload):
            restore_plan = plan_restore_apple(make_inspection(), syap="116", firmware_template=None)
        with mock.patch("timecapsulesmb.flash_workflow.find_apple_firmware_match", return_value=match):
            check_plan = plan_check_apple(make_inspection(), syap="116", firmware_template=None)

        self.assertTrue(restore_plan.already_satisfied)
        self.assertFalse(restore_plan.write_requested)
        self.assertTrue(check_plan.already_satisfied)
        self.assertFalse(check_plan.write_requested)

    def test_plan_restore_writes_the_primary_whichever_bank_runs(self) -> None:
        # The bank the device starts, and the only one ACPd can write: after a
        # patch the running LOGIN can match only the secondary, and restore
        # still puts back the primary.
        payload = make_payload()
        for active in ("primary", "secondary"):
            with self.subTest(active=active):
                inspection = make_inspection(
                    secondary_passes_bank_checks=True,
                    boot=BootState.HOOK_WAITS_FOR_POWER_CYCLE,
                    starts_from=active,
                )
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
            (BootState.PRIMARY_DAMAGED, PrimaryBankDamagedError, ErrorCode.FLASH_PRIMARY_DAMAGED),
            (BootState.NOTHING_BOOTABLE, NoBootableBankError, ErrorCode.FLASH_NO_BOOTABLE_BANK),
        ]
        for state, error, code in cases:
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
                            mock.patch("timecapsulesmb.flash_workflow.build_patch_payload_for_bank") as patch_build:
                        with self.assertRaises(error) as raised:
                            plan()
                    self.assertEqual(raised.exception.code, code)
                    restore_build.assert_not_called()
                    patch_build.assert_not_called()

    def test_plans_for_a_device_waiting_for_a_restart_carry_its_boot_state(self) -> None:
        patched = make_bank("primary", classification="already_patched")
        inspection = make_inspection(primary=patched, boot=BootState.HOOK_WAITS_FOR_POWER_CYCLE)

        plan = plan_patch_primary(inspection, syap="116", firmware_template=None)

        self.assertTrue(plan.already_satisfied)
        self.assertEqual(plan.to_jsonable()["boot"],
                         {"state": "hook_waits_for_power_cycle", "needs_attention": True})

    def write_plan(self, *, payload: AcpFlashPayload | None = None, readback: bytes | None = None) -> tuple[FlashPlan, bytes]:
        active = make_bank("primary")
        payload = payload or make_payload()
        expected, _checksum = expected_bank_after_write(active, payload)
        plan = FlashPlan("patch", active, payload, None, False)
        return plan, readback if readback is not None else expected

    def test_write_and_validate_plan_rejects_missing_payload(self) -> None:
        with self.assertRaisesRegex(FlashAnalysisError, "no write payload"):
            write_and_validate_plan(
                connection=SshConnection("root@10.0.0.2", "pw", "-o test"),
                acp_host="10.0.0.2",
                plan=FlashPlan("patch", make_bank("primary"), None, None, False),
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
                plan=FlashPlan("restore", make_bank("secondary"), payload, None, False),
                os_release="4.0",
                flash_firmware_bank_func=flash,
                dump_remote_bank_func=mock.Mock(),
                get_property_int_func=mock.Mock(),
                timeout=30,
            )
        flash.assert_not_called()

    def test_write_and_validate_plan_reports_write_and_readback_failures(self) -> None:
        plan, readback = self.write_plan()
        connection = SshConnection("root@10.0.0.2", "pw", "-o test")

        with self.assertRaisesRegex(FlashAnalysisError, "ACP flash command failed"):
            write_and_validate_plan(
                connection=connection,
                acp_host="10.0.0.2",
                plan=plan,
                os_release="4.0",
                flash_firmware_bank_func=mock.Mock(side_effect=ACPError("bad write")),
                dump_remote_bank_func=mock.Mock(),
                get_property_int_func=mock.Mock(),
                timeout=30,
            )

        with self.assertRaisesRegex(FlashAnalysisError, "prefix SHA-256 mismatch"):
            write_and_validate_plan(
                connection=connection,
                acp_host="10.0.0.2",
                plan=plan,
                os_release="4.0",
                flash_firmware_bank_func=mock.Mock(return_value=ACPFlashResult(0x26, b"ok")),
                dump_remote_bank_func=mock.Mock(return_value=b"WRONG!!!" + readback[8:]),
                get_property_int_func=mock.Mock(),
                timeout=30,
            )

        with self.assertRaisesRegex(FlashAnalysisError, "firmware bank SHA-256 mismatch"):
            write_and_validate_plan(
                connection=connection,
                acp_host="10.0.0.2",
                plan=plan,
                os_release="4.0",
                flash_firmware_bank_func=mock.Mock(return_value=ACPFlashResult(0x26, b"ok")),
                dump_remote_bank_func=mock.Mock(return_value=readback + b"extra"),
                get_property_int_func=mock.Mock(),
                timeout=30,
            )

    def test_write_and_validate_plan_checks_acp_checksum_footer_and_login(self) -> None:
        plan, readback = self.write_plan()
        connection = SshConnection("root@10.0.0.2", "pw", "-o test")

        cases = [
            (mock.Mock(side_effect=ACPError("no cks")), mock.Mock(), "ACP checksum property cks1 read failed"),
            (
                mock.Mock(return_value=0x11111111),
                mock.Mock(return_value=SimpleNamespace(acp_checksum_matches=False)),
                "ACP cks1 does not match",
            ),
            (
                mock.Mock(return_value=0x11111111),
                mock.Mock(return_value=SimpleNamespace(
                    acp_checksum_matches=True,
                    login=SimpleNamespace(classification="stock"),
                    footer=SimpleNamespace(checksum=0x11111111),
                )),
                "LOGIN classification is not the expected one.\nGot stock",
            ),
        ]
        for get_property, analyze, expected_error in cases:
            with self.subTest(expected_error=expected_error):
                with mock.patch("timecapsulesmb.flash_workflow.analyze_bank", analyze):
                    with self.assertRaisesRegex(FlashAnalysisError, expected_error):
                        write_and_validate_plan(
                            connection=connection,
                            acp_host="10.0.0.2",
                            plan=plan,
                            os_release="4.0",
                            flash_firmware_bank_func=mock.Mock(return_value=ACPFlashResult(0x26, b"ok")),
                            dump_remote_bank_func=mock.Mock(return_value=readback),
                            get_property_int_func=get_property,
                            timeout=30,
                        )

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
