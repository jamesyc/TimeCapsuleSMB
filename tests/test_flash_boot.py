"""Which bank the device starts and whether it runs what that bank holds (flash_boot), and the writes that follow."""
from __future__ import annotations

import io
import plistlib
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from timecapsulesmb.apple_firmware import APPLE_FIRMWARE_CATALOG_URL
from timecapsulesmb.app import contracts
from timecapsulesmb.app.stage_policy import DESTRUCTIVE, stage_policy
from timecapsulesmb.cli.flash import print_flash_summary
from timecapsulesmb.flash import PATCHED_LOGIN_SCRIPT, STOCK_LOGIN_NETBSD4_DUMMY, hook_image, inspect_flash_banks
from timecapsulesmb.core.error_codes import ErrorCode
from timecapsulesmb.flash_boot import (
    BOOT_STATE_NOTES,
    BootInfo,
    BootState,
    FollowUp,
    after_primary_write,
    boot_info,
    follow_up,
    starts_from_text,
)
from timecapsulesmb.flash_payloads import (
    FirmwareNotPublishedError,
    FirmwareNotSelectedError,
    FirmwareUncheckedError,
    TemplateBuildError,
)
from timecapsulesmb.flash_state import BankContent
from timecapsulesmb.flash_workflow import (
    PatchChange,
    PatchedFirmwareNotPublishedError,
    ReadsDisagreeError,
    RestoreUnrecognizedError,
    plan_patch_primary,
    plan_restore_apple,
)
from timecapsulesmb.services.flash import write_stage_for_plan
from tests.flash_fixtures import (
    acpd_checksum,
    bank_checksum,
    bank_end_offset,
    firmware_template,
    inspect_banks,
    make_bank,
    patched_bank,
    with_flipped_byte,
    zopfli_available,
)
from tests.test_summaries import catalog

STOCK = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
# Another build of the same release, which Apple's catalog does not list.
FACTORY = make_bank(release=b"NetBSD 4.0_STABLE #0: factory")


class BootInfoTests(unittest.TestCase):
    def test_every_state(self) -> None:
        stock, hooked = "stock", "already_patched"
        cases = [
            # (primary reads, secondary reads, secondary erased, primary LOGIN, running LOGIN) -> state, starts from
            (("intact", "intact", False, stock, stock), BootState.IN_SYNC, "primary"),
            (("intact", "intact", False, hooked, hooked), BootState.IN_SYNC, "primary"),
            (("intact", "intact", False, hooked, stock), BootState.HOOK_WAITS_FOR_POWER_CYCLE, "primary"),
            (("intact", "intact", False, stock, hooked), BootState.UNHOOK_WAITS_FOR_RESTART, "primary"),
            (("intact", "intact", False, stock, None), BootState.UNKNOWN, "primary"),
            (("intact", "intact", False, stock, "unknown"), BootState.UNKNOWN, "primary"),
            (("intact", "intact", False, "unknown", stock), BootState.UNKNOWN, "primary"),
            (("intact", "intact", False, None, stock), BootState.UNKNOWN, "primary"),
            # The secondary does not matter while the primary starts.
            (("intact", "damaged", True, stock, stock), BootState.IN_SYNC, "primary"),
            (("intact", "mismatch", False, stock, stock), BootState.IN_SYNC, "primary"),
            (("damaged", "intact", False, stock, stock), BootState.PRIMARY_DAMAGED, "secondary"),
            (("damaged", "intact", False, None, None), BootState.PRIMARY_DAMAGED, "secondary"),
            # An erased secondary is never started, whatever its footer reads say.
            (("damaged", "damaged", True, stock, stock), BootState.NOTHING_BOOTABLE, None),
            (("damaged", "mismatch", True, stock, stock), BootState.NOTHING_BOOTABLE, None),
            # A secondary that fails its own checksum is started unchecked, but ACPd
            # will not copy it and it may not start: no bank is claimed to start.
            (("damaged", "damaged", False, stock, stock), BootState.NOTHING_BOOTABLE, None),
            # Disagreeing reads claim nothing: neither which bank starts nor what to do with it.
            (("mismatch", "intact", False, stock, stock), BootState.READS_DISAGREE, None),
            (("mismatch", "damaged", True, hooked, stock), BootState.READS_DISAGREE, None),
            (("damaged", "mismatch", False, stock, stock), BootState.READS_DISAGREE, None),
        ]
        for (primary_reads, secondary_reads, erased, primary_login, running), state, starts_from in cases:
            with self.subTest(args=(primary_reads, secondary_reads, erased, primary_login, running)):
                info = boot_info(
                    primary_reads=primary_reads,
                    secondary_reads=secondary_reads,
                    secondary_erased=erased,
                    primary_login=primary_login,
                    running_login=running,
                )
                self.assertIs(info.state, state)
                self.assertEqual(info.starts_from, starts_from)
                self.assertEqual(info.to_jsonable(), {"state": state.value, "needs_attention": state in BOOT_STATE_NOTES})

    def test_only_states_with_a_next_step_need_attention(self) -> None:
        self.assertEqual(set(BOOT_STATE_NOTES), set(BootState) - {BootState.IN_SYNC, BootState.UNKNOWN})

    def test_the_app_shows_each_note_word_for_word(self) -> None:
        # The CLI prints BOOT_STATE_NOTES; the app shows flash.warning.<state>
        # for every boot state whose payload says it needs attention.
        strings = catalog("en")
        for state, note in BOOT_STATE_NOTES.items():
            with self.subTest(state=state.value):
                self.assertEqual(strings.get(f"flash.warning.{state.value}"), note)
        for state in set(BootState) - set(BOOT_STATE_NOTES):
            with self.subTest(state=state.value):
                self.assertNotIn(f"flash.warning.{state.value}", strings)


class FollowUpTests(unittest.TestCase):
    """What follows a write: the state it leaves, and what that state needs."""

    def test_the_state_a_validated_primary_write_leaves(self) -> None:
        stock, hooked = "stock", "already_patched"
        cases = [
            # (boot script written, running boot script) -> state
            ((hooked, stock), BootState.HOOK_WAITS_FOR_POWER_CYCLE),
            ((stock, hooked), BootState.UNHOOK_WAITS_FOR_RESTART),
            # The flash then holds what the device runs.
            ((stock, stock), BootState.IN_SYNC),
            ((hooked, hooked), BootState.IN_SYNC),
            ((stock, None), BootState.UNKNOWN),
            ((hooked, "unknown"), BootState.UNKNOWN),
        ]
        for (written, running), state in cases:
            with self.subTest(written=written, running=running):
                after = after_primary_write(written_login=written, running_login=running)
                self.assertIs(after.state, state)
                self.assertEqual(after.starts_from, "primary")

    def test_a_patch_of_another_build_waits_for_the_power_cycle_whatever_runs(self) -> None:
        # The device runs the build it started with until it starts again,
        # even when it already runs the boot hook.
        for running in ("stock", "already_patched", "unknown", None):
            with self.subTest(running=running):
                after = after_primary_write(written_login="already_patched", running_login=running, replaces_build=True)
                self.assertEqual(after, BootInfo(BootState.HOOK_WAITS_FOR_POWER_CYCLE, "primary"))

    def test_what_each_state_needs(self) -> None:
        cases = [
            (BootState.IN_SYNC, FollowUp.NONE),
            (BootState.HOOK_WAITS_FOR_POWER_CYCLE, FollowUp.POWER_CYCLE),
            (BootState.UNHOOK_WAITS_FOR_RESTART, FollowUp.RESTART),
        ]
        for state, needed in cases:
            for when_unknown in FollowUp:
                with self.subTest(state=state.value, when_unknown=when_unknown.value):
                    self.assertIs(follow_up(state, when_unknown=when_unknown), needed)
        # Without the running script, the caller says what its operation needs.
        for when_unknown in FollowUp:
            self.assertIs(follow_up(BootState.UNKNOWN, when_unknown=when_unknown), when_unknown)

    def test_starts_from_in_the_clis_words(self) -> None:
        self.assertEqual(starts_from_text(BootInfo(BootState.IN_SYNC, "primary")), "primary")
        self.assertEqual(starts_from_text(BootInfo(BootState.PRIMARY_DAMAGED, "secondary")), "secondary")
        self.assertEqual(starts_from_text(BootInfo(BootState.NOTHING_BOOTABLE, None)), "no bank passes its checksum")
        self.assertEqual(starts_from_text(BootInfo(BootState.READS_DISAGREE, None)), "unknown")


class UnsafeBootStateTests(unittest.TestCase):
    def test_disagreeing_reads_refuse_every_write_even_a_forced_patch(self) -> None:
        # This read flips a bit that ACPd's read does not: which bank starts is not known.
        inspection = inspect_flash_banks(
            primary_data=with_flipped_byte(STOCK), secondary_data=FACTORY, cks1=acpd_checksum(STOCK),
            cks2=acpd_checksum(FACTORY), os_release="4.0_STABLE", live_login=STOCK_LOGIN_NETBSD4_DUMMY,
        )
        self.assertIs(inspection.boot.state, BootState.READS_DISAGREE)

        for plan in (
            lambda: plan_patch_primary(inspection, force=True, syap="113", firmware_template=None),
            lambda: plan_patch_primary(inspection, syap="113", firmware_template=None),
            lambda: plan_restore_apple(inspection, syap="113", firmware_template=None),
        ):
            with self.subTest(plan=plan), self.assertRaises(ReadsDisagreeError) as raised:
                plan()
            self.assertEqual(raised.exception.code, ErrorCode.FLASH_READS_DISAGREE)


STOCK = make_bank(release=b"NetBSD 4.0_STABLE #0: current")
# Another build of the same release, which Apple's catalog does not list.
FACTORY = make_bank(release=b"NetBSD 4.0_STABLE #0: factory")


def inspect(primary: bytes, secondary: bytes, live_login: bytes):
    return inspect_flash_banks(
        primary_data=primary,
        secondary_data=secondary,
        cks1=bank_checksum(primary),
        cks2=bank_checksum(secondary),
        os_release="4.0_STABLE",
        live_login=live_login,
    )


def printed_plan(plan) -> str:
    """What the CLI prints for this plan, after the banks."""
    output = io.StringIO()
    manifest = {"backup_dir": "/tmp/flash-backup", "operation": plan.mode, "syap": "113", "banks": [],
                "active_bank": "primary", "flash_plan": plan.to_jsonable()}
    with redirect_stdout(output):
        print_flash_summary(manifest, plan.boot)
    return output.getvalue()


class RestoreAfterPatchTests(unittest.TestCase):
    """Restore and patch right after a write, before the device restarts: the running LOGIN still differs from the primary's."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache_dir = Path(tmp.name)
        template = firmware_template(STOCK, product_id=113)
        catalog = plistlib.dumps({"firmwareUpdates": [{
            "productID": "113", "version": "7.8.1", "location": "http://example.invalid/7.8.1.basebinary",
            "sizeInBytes": len(template), "newest": True,
        }]})
        http = mock.patch("timecapsulesmb.apple_firmware.http_get",
                          side_effect=lambda url, **_: catalog if url == APPLE_FIRMWARE_CATALOG_URL else template)
        http.start()
        self.addCleanup(http.stop)

    def test_restore_writes_the_build_the_patch_came_from_into_the_primary(self) -> None:
        inspection = inspect_banks(patched_bank(STOCK), FACTORY, live_login=STOCK_LOGIN_NETBSD4_DUMMY)
        self.assertIs(inspection.boot.state, BootState.HOOK_WAITS_FOR_POWER_CYCLE)

        plan = plan_restore_apple(inspection, syap="113", firmware_template=None, cache_dir=self.cache_dir)
        payload = contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})

        # The device never started the boot hook, so the restore leaves it running what the flash holds.
        self.assertIs(plan.follow_up, FollowUp.NONE)
        self.assertEqual(payload["summary_key"], "flash.restore_write_plan_running")
        self.assertEqual(plan.target_name, "primary")
        self.assertTrue(plan.write_requested)
        self.assertEqual(plan.payload.expected_prefix, STOCK[: len(plan.payload.expected_prefix)])
        self.assertEqual(plan.payload.template_version, "7.8.1")
        # The plan says what the bank holds: the build it puts back, with the boot hook.
        self.assertFalse(plan.apple_match.matched)
        self.assertTrue(plan.apple_match.matched_with_boot_hook)
        self.assertEqual([(m.bank, m.content) for m in plan.apple_matches], [("primary", BankContent.APPLE_WITH_BOOT_HOOK)])
        text = printed_plan(plan)
        self.assertIn("Apple firmware check:\n  primary: Apple firmware 7.8.1, with the boot hook\n", text)
        self.assertNotIn("matched=", text)

    def test_restore_of_an_unbooted_restore_is_already_done_and_asks_for_a_restart(self) -> None:
        inspection = inspect_banks(STOCK, FACTORY, live_login=PATCHED_LOGIN_SCRIPT)
        self.assertIs(inspection.boot.state, BootState.UNHOOK_WAITS_FOR_RESTART)

        plan = plan_restore_apple(inspection, syap="113", firmware_template=None, cache_dir=self.cache_dir)
        payload = contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})

        self.assertTrue(plan.already_satisfied)
        self.assertEqual(payload["summary_key"], "flash.restore_satisfied_restart_pending")
        self.assertEqual([(m.bank, m.content) for m in plan.apple_matches], [("primary", BankContent.APPLE)])
        self.assertEqual(payload["apple_firmware_matches"][0]["content"], "apple")
        self.assertIn("  primary: Apple firmware 7.8.1\n", printed_plan(plan))

    def test_a_patch_before_a_restores_restart_leaves_nothing_to_restart(self) -> None:
        inspection = inspect_banks(STOCK, FACTORY, live_login=PATCHED_LOGIN_SCRIPT)
        self.assertIs(inspection.boot.state, BootState.UNHOOK_WAITS_FOR_RESTART)

        with zopfli_available():
            plan = plan_patch_primary(inspection, syap="113", firmware_template=None, cache_dir=self.cache_dir)
        payload = contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})

        self.assertTrue(plan.write_requested)
        self.assertIs(plan.follow_up, FollowUp.NONE)
        self.assertEqual(payload["summary_key"], "flash.patch_write_plan_running")
        self.assertIn("so no power cycle is needed after the write", printed_plan(plan))

    def test_a_write_from_a_device_in_sync_needs_what_the_operation_needs(self) -> None:
        with zopfli_available():
            patch = plan_patch_primary(inspect_banks(STOCK, FACTORY, live_login=STOCK_LOGIN_NETBSD4_DUMMY),
                                       syap="113", firmware_template=None, cache_dir=self.cache_dir)
        restore = plan_restore_apple(inspect_banks(patched_bank(STOCK), FACTORY, live_login=PATCHED_LOGIN_SCRIPT),
                                     syap="113", firmware_template=None, cache_dir=self.cache_dir)

        self.assertIs(patch.follow_up, FollowUp.POWER_CYCLE)
        self.assertIs(restore.follow_up, FollowUp.RESTART)
        self.assertEqual(patch.to_jsonable()["follow_up"], "power_cycle")
        self.assertEqual(contracts.flash_plan_payload({"flash_plan": restore.to_jsonable()})["summary_key"],
                         "flash.restore_write_plan_generated")

    def test_a_restart_still_pending_leads_over_nothing_in_the_catalog(self) -> None:
        # Restored from a file outside the catalog and not restarted: the restart comes first.
        inspection = inspect_banks(FACTORY, STOCK, live_login=PATCHED_LOGIN_SCRIPT)

        plan = plan_restore_apple(inspection, syap="113", firmware_template=None, cache_dir=self.cache_dir)
        payload = contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})

        self.assertTrue(plan.not_in_catalog)
        self.assertIs(plan.follow_up, FollowUp.RESTART)
        self.assertEqual(payload["summary_key"], "flash.restore_satisfied_restart_pending")

    def test_restore_of_a_bank_with_an_unrecognized_boot_script_has_nothing_to_put_back(self) -> None:
        custom = make_bank(login=b"#!/bin/sh\necho custom\nexit 0\n", release=b"NetBSD 4.0_STABLE #0: factory")
        inspection = inspect(custom, STOCK, STOCK_LOGIN_NETBSD4_DUMMY)

        with self.assertRaises(RestoreUnrecognizedError) as raised:
            plan_restore_apple(inspection, syap="113", firmware_template=None, cache_dir=self.cache_dir)

        self.assertEqual(raised.exception.code, ErrorCode.FLASH_RESTORE_UNRECOGNIZED)
        self.assertNotIn("patched into", str(raised.exception))

    def test_restore_of_a_stock_primary_apple_does_not_list_has_nothing_to_write(self) -> None:
        # Apple's boot script and a build the catalog does not list: writing
        # the catalog build would change the firmware, not put it back.
        inspection = inspect_banks(FACTORY, STOCK, live_login=STOCK_LOGIN_NETBSD4_DUMMY)

        plan = plan_restore_apple(inspection, syap="113", firmware_template=None, cache_dir=self.cache_dir)
        payload = contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})

        self.assertTrue(plan.already_satisfied)
        self.assertFalse(plan.write_requested)
        self.assertIsNone(plan.payload)
        self.assertEqual(payload["summary_key"], "flash.restore_not_needed_unpublished")

    def test_restore_refuses_a_patched_primary_whose_build_is_not_listed(self) -> None:
        inspection = inspect(patched_bank(FACTORY), STOCK, PATCHED_LOGIN_SCRIPT)

        with self.assertRaises(PatchedFirmwareNotPublishedError) as raised:
            plan_restore_apple(inspection, syap="113", firmware_template=None, cache_dir=self.cache_dir)

        self.assertEqual(raised.exception.code, ErrorCode.FLASH_PATCHED_FIRMWARE_NOT_PUBLISHED)
        self.assertNotIsInstance(raised.exception, FirmwareNotPublishedError)

    def test_restore_of_a_bank_patched_from_a_file_uses_that_file(self) -> None:
        inspection = inspect_banks(patched_bank(FACTORY), STOCK, live_login=PATCHED_LOGIN_SCRIPT)
        path = self.cache_dir / "factory.basebinary"
        path.write_bytes(firmware_template(FACTORY, product_id=113))

        plan = plan_restore_apple(inspection, syap="113", firmware_template=path)

        self.assertTrue(plan.write_requested)
        self.assertEqual(plan.payload.expected_prefix, FACTORY[: len(plan.payload.expected_prefix)])

    def test_restore_refuses_a_named_version_that_is_not_the_banks_build(self) -> None:
        inspection = inspect(FACTORY, STOCK, STOCK_LOGIN_NETBSD4_DUMMY)

        with self.assertRaises(FirmwareNotSelectedError) as raised:
            plan_restore_apple(inspection, syap="113", firmware_template=None, firmware_version="7.8.1",
                               cache_dir=self.cache_dir)

        self.assertIn("The primary firmware bank does not match Apple firmware 7.8.1", str(raised.exception))
        self.assertEqual(raised.exception.code, ErrorCode.FLASH_FIRMWARE_NOT_SELECTED)

    def test_patch_of_an_unbooted_patch_is_already_done_and_asks_for_a_power_cycle(self) -> None:
        inspection = inspect_banks(patched_bank(STOCK), FACTORY, live_login=STOCK_LOGIN_NETBSD4_DUMMY)

        plan = plan_patch_primary(inspection, syap="113", firmware_template=None, cache_dir=self.cache_dir)
        payload = contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})

        self.assertTrue(plan.already_satisfied)
        self.assertEqual(payload["summary_key"], "flash.patch_satisfied_power_cycle_pending")

    def test_a_patch_already_running_says_only_that_nothing_is_needed(self) -> None:
        inspection = inspect_banks(patched_bank(STOCK), FACTORY, live_login=PATCHED_LOGIN_SCRIPT)

        plan = plan_patch_primary(inspection, syap="113", firmware_template=None, cache_dir=self.cache_dir)
        payload = contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})

        self.assertEqual(payload["summary_key"], "flash_plan_already_satisfied")


class PatchWritesTheNewestFirmwareTests(unittest.TestCase):
    """Patch writes the catalog's newest build with the boot hook, whatever the primary held."""

    OLDER = make_bank(release=b"NetBSD 4.0_STABLE #0: older")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache_dir = Path(tmp.name)
        self.serve(("7.8.1", STOCK))

    def serve(self, *builds: tuple[str, bytes | None]) -> None:
        """Apple's catalog lists these builds for syAP 113, newest first; a None build fails its download."""
        templates = {version: None if bank is None else firmware_template(bank, product_id=113)
                     for version, bank in builds}
        catalog = plistlib.dumps({"firmwareUpdates": [
            {"productID": "113", "version": version, "location": f"http://example.invalid/{version}.basebinary",
             "sizeInBytes": len(templates[version] or b"x"), "newest": index == 0}
            for index, (version, _bank) in enumerate(builds)
        ]})

        def get(url: str, **_: object) -> bytes:
            if url == APPLE_FIRMWARE_CATALOG_URL:
                return catalog
            template = templates[url.rsplit("/", 1)[1].removesuffix(".basebinary")]
            if template is None:
                raise OSError("connection refused")
            return template

        http = mock.patch("timecapsulesmb.apple_firmware.http_get", side_effect=get)
        http.start()
        self.addCleanup(http.stop)

    def plan(self, primary: bytes, live_login: bytes = STOCK_LOGIN_NETBSD4_DUMMY):
        with zopfli_available():
            return plan_patch_primary(inspect(primary, STOCK, live_login), syap="113", firmware_template=None,
                                      cache_dir=self.cache_dir)

    @staticmethod
    def hooked(bank: bytes) -> bytes:
        with zopfli_available():
            return hook_image(bank[: bank_end_offset(bank)])

    def test_a_primary_with_a_build_apple_does_not_list_gets_the_newest_build(self) -> None:
        edited = STOCK_LOGIN_NETBSD4_DUMMY.replace(b"operational", b"customized!")
        custom = make_bank(login=edited, release=b"NetBSD 4.0_STABLE #0: factory")
        cases = [
            ("stock build Apple does not list", FACTORY, STOCK_LOGIN_NETBSD4_DUMMY, ()),
            # The device already runs a boot hook, but on a build that is not the newest.
            ("boot hook on a build Apple does not list", patched_bank(FACTORY), PATCHED_LOGIN_SCRIPT, ()),
            # It may be someone else's: the plan says patching replaces it.
            ("unrecognized boot script", custom, edited, ("flash.plan_warning.replaces_unrecognized_script",)),
        ]
        for name, primary, live_login, warnings in cases:
            with self.subTest(primary=name):
                plan = self.plan(primary, live_login)
                payload = contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})

                self.assertEqual(tuple(warning.key for warning in plan.warnings), warnings)
                self.assertTrue(plan.write_requested)
                self.assertIs(plan.patch_change, PatchChange.REPLACES_FIRMWARE)
                # Unplugging starts the new build, whatever the device runs now.
                self.assertIs(plan.follow_up, FollowUp.POWER_CYCLE)
                self.assertEqual(plan.payload.expected_prefix, self.hooked(STOCK))
                self.assertEqual(plan.payload.template_version, "7.8.1")
                self.assertEqual(payload["summary_key"], "flash.patch_update_plan")
                self.assertEqual(payload["summary_args"], ["7.8.1"])

    def test_a_primary_with_the_newest_build_only_gets_the_boot_hook(self) -> None:
        plan = self.plan(STOCK)

        self.assertIs(plan.patch_change, PatchChange.ADDS_HOOK)
        self.assertEqual(plan.payload.expected_prefix, self.hooked(STOCK))
        self.assertEqual(contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})["summary_key"],
                         "flash.patch_write_plan_generated")

    def test_a_named_older_version_is_written_instead_of_the_newest(self) -> None:
        # The primary already holds the newest build: naming 7.6.9 writes that one back.
        self.serve(("7.8.1", STOCK), ("7.6.9", self.OLDER))
        with zopfli_available():
            plan = plan_patch_primary(inspect(STOCK, FACTORY, STOCK_LOGIN_NETBSD4_DUMMY), syap="113",
                                      firmware_template=None, firmware_version="7.6.9", cache_dir=self.cache_dir)
        payload = contracts.flash_plan_payload({"flash_plan": plan.to_jsonable()})

        self.assertIs(plan.patch_change, PatchChange.REPLACES_FIRMWARE)
        self.assertEqual(plan.payload.template_version, "7.6.9")
        self.assertEqual(plan.payload.expected_prefix, self.hooked(self.OLDER))
        self.assertEqual((payload["summary_key"], payload["summary_args"]), ("flash.patch_update_plan", ["7.6.9"]))

    def test_a_build_that_does_not_run_this_kernel_is_refused(self) -> None:
        self.serve(("7.8.1", make_bank(release=b"NetBSD 6.0 #0: other")))

        with self.assertRaises(TemplateBuildError) as raised:
            self.plan(FACTORY)

        self.assertEqual(raised.exception.code, ErrorCode.FLASH_FIRMWARE_INCOMPATIBLE)
        self.assertIn("Apple firmware 7.8.1 does not run this device's kernel", str(raised.exception))

    def test_a_build_that_cannot_be_downloaded_asks_to_try_again(self) -> None:
        self.serve(("7.8.1", None))

        with self.assertRaises(FirmwareUncheckedError) as raised:
            self.plan(STOCK)

        self.assertEqual(raised.exception.code, ErrorCode.FLASH_FIRMWARE_UNCHECKED)
        self.assertIn("Apple firmware 7.8.1 for syAP 113 could not be downloaded", str(raised.exception))



class WriteStagePolicyTests(unittest.TestCase):
    """The app treats a failed write as one that may have changed the firmware once it has
    seen a destructive stage that cannot be cancelled (BootHookStore.writeMayHaveBegun)."""

    def test_only_the_stages_that_write_flash_are_destructive_and_uncancellable(self) -> None:
        refresh_plan = mock.Mock(secondary_refresh=object())
        primary_plan = mock.Mock(secondary_refresh=None)
        writes = {write_stage_for_plan(refresh_plan), write_stage_for_plan(primary_plan)}
        self.assertEqual(writes, {"write_secondary_bank", "write_primary_bank"})
        for stage in writes:
            policy = stage_policy("flash", stage)
            self.assertEqual((policy.risk, policy.cancellable), (DESTRUCTIVE, False), stage)
        for stage in ("load_config", "resolve_connection", "check_compatibility", "read_flash", "inspect_backup",
                      "analyze_flash", "plan_flash", "save_backup", "confirm_write", "pre_write_validation"):
            policy = stage_policy("flash", stage)
            self.assertFalse(policy.risk == DESTRUCTIVE and not policy.cancellable, stage)


if __name__ == "__main__":
    unittest.main()
